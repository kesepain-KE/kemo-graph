"""只持有 sources 的短事务；没有跨域 Factory 或投影端口。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import count
from pathlib import Path
import sqlite3
from threading import get_ident
from time import monotonic

from core.common.time import now_iso
from core.settings import AppConfig
from core.storage.contracts import require_lite
from core.storage.contracts.repository import (
    JSON, UTC, Boundary, Pin, RevisionChanged, Revisions, Space, StorageError,
)
from core.storage.facade import LiteStore
from core.storage.locks import get_knowledge_base_lock
from core.storage.paths import get_database_paths
from core.storage.schema import initialize_databases

from .revision import busy_timeout, connection, install_scan_triggers, probe_revisions, read_revisions, remaining
from .sources import LiteSourceRepository


def _utc(at: UTC | None) -> UTC:
    instant = datetime.fromisoformat(now_iso() if at is None else at)
    if instant.tzinfo is None:
        raise ValueError("at 必须包含时区")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


class _Session:
    def __init__(self, db: sqlite3.Connection, deadline: float, writable: bool):
        self.db = db
        self.deadline = deadline
        self.writable = writable
        self.owner = get_ident()
        self.streams = ExitStack()
        self.names = count()
        self.closed = self.published = self.aborted = False

    def check(self, *, write: bool = False) -> None:
        if self.closed or get_ident() != self.owner or not self.db.in_transaction:
            raise StorageError("来源事务已关闭或不属于当前线程")
        if write and not self.writable:
            raise StorageError("来源快照只读")
        remaining(self.deadline)

    @contextmanager
    def cursor(self, sql: str, params=(), *, write: bool = False) -> Iterator[sqlite3.Cursor]:
        self.check(write=write)
        try:
            with closing(self.db.execute(sql, params)) as cursor:
                yield cursor
            remaining(self.deadline)
        except sqlite3.Error as exc:
            raise StorageError("来源 SQL 执行失败") from exc

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        with self.cursor(sql, params) as cur:
            return cur.fetchone()

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.cursor(sql, params) as cur:
            return cur.fetchall()

    def run(self, sql: str, params=()) -> int:
        with self.cursor(sql, params, write=True) as cur:
            return cur.rowcount

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        name = f"source_{next(self.names)}"
        published = self.published
        self.run(f"SAVEPOINT {name}")
        try:
            yield
            self.run(f"RELEASE {name}")
        except BaseException:
            self.published = published
            try:
                if self.db.in_transaction:
                    self.db.execute(f"ROLLBACK TO {name}").close()
                    self.db.execute(f"RELEASE {name}").close()
            except sqlite3.Error as exc:
                self.aborted = True
                raise StorageError("来源保存点回滚失败") from exc
            raise


@dataclass(frozen=True)
class SourceSnapshot:
    pin: Pin
    sources: LiteSourceRepository


@dataclass(frozen=True)
class SourceWrite(SourceSnapshot):
    _session: _Session

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        with self._session.savepoint():
            yield

    def publish(self, result: JSON | None = None) -> None:
        self._session.check(write=True)
        if result is not None:
            raise ValueError("未启用通用回执")
        self._session.published = True


@contextmanager
def _locked(root: Path, deadline: float) -> Iterator[None]:
    lock = get_knowledge_base_lock(root)
    if not lock.acquire(timeout=remaining(deadline)):
        raise StorageError("等待知识库写锁超时")
    try:
        yield
    finally:
        lock.release()


class LiteSourceUnitOfWork:
    def __init__(self, settings: AppConfig, root: Path, read_only: bool = False):
        require_lite(settings)
        self._settings = settings
        self._paths = replace(get_database_paths(root), read_only=read_only)

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path,
             read_only: bool = False) -> Iterator[LiteSourceUnitOfWork]:
        yield cls(settings, root, read_only)

    def _deadline(self, deadline: float | None = None) -> float:
        limit = monotonic() + self._settings.storage.timeout_seconds
        return limit if deadline is None else min(deadline, limit)

    def _require_write(self) -> None:
        if self._paths.read_only:
            raise StorageError("Portable 只读，禁止初始化或写入")
        require_lite(self._settings)

    def initialized(self) -> bool:
        deadline = self._deadline()
        try:
            probe_revisions(self._paths, deadline, check_tables=True)
            return True
        except (OSError, StorageError):
            return False

    def initialize(self) -> Revisions:
        self._require_write()
        deadline = self._deadline()
        with _locked(self._paths.data_dir, deadline):
            paths = initialize_databases(self._paths.data_dir, self._settings)
            LiteStore(paths)
            with connection(paths.sources_db, deadline, write=True) as db:
                db.execute("CREATE INDEX IF NOT EXISTS idx_sources_page "
                           "ON sources(exists_status,relative_path,source_id)").close()
                db.execute("CREATE INDEX IF NOT EXISTS idx_sources_relative_id "
                           "ON sources(relative_path,source_id)").close()
                with closing(db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='source_scan'")) as cur:
                    if cur.fetchone():
                        install_scan_triggers(db)
                db.commit()
            return self.revisions()

    def revisions(self) -> Revisions:
        return probe_revisions(self._paths, self._deadline())

    def verify(self, pin: Pin, spaces: Sequence[Space] = (), deadline: float | None = None) -> None:
        if spaces:
            raise ValueError("来源切片不支持投影校验")
        with self.source_snapshot(expected=pin.rev, deadline=deadline):
            pass

    @contextmanager
    def _transaction(self, expected: Revisions | None, at: UTC | None, deadline: float,
                     *, write: bool) -> Iterator[tuple[Pin, LiteSourceRepository, _Session]]:
        paths = self._paths
        with connection(paths.sources_db, deadline, write=write, portable=paths.read_only) as db:
            rev = read_revisions(paths, db, deadline)
            if expected is not None and expected != rev:
                raise RevisionChanged(expected, rev)
            pin = Pin(rev=rev, at=_utc(at), boundary=Boundary(), projections={})
            session = _Session(db, deadline, write)
            sources = LiteSourceRepository(session, rev, paths.read_only)
            try:
                with session.streams:
                    yield pin, sources, session
                if write and session.published and not session.aborted:
                    session.check(write=True)
                    busy_timeout(db, deadline)
                    db.commit()
            finally:
                session.closed = True

    @contextmanager
    def source_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                        deadline: float | None = None) -> Iterator[SourceSnapshot]:
        with self._transaction(expected, at, self._deadline(deadline), write=False) as (pin, sources, _):
            yield SourceSnapshot(pin, sources)

    @contextmanager
    def source_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                     key: str | None = None, request_hash: str | None = None) -> Iterator[SourceWrite]:
        self._require_write()
        if key or request_hash:
            raise ValueError("未启用通用回执")
        end = self._deadline(deadline)
        with _locked(self._paths.data_dir, end), self._transaction(expected, None, end, write=True) as tx:
            yield SourceWrite(*tx)
