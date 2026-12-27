"""来源切片，不提供跨域 Factory 或投影端口。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from core.common.time import now_iso
from core.settings import AppConfig
from core.storage.contracts import digest
from core.storage.contracts.repository import JSON, UTC, Boundary, Pin, Revisions, Space, StorageError

from .common import HeavyContext, Session, check_expected, connection, driver_errors, revisions
from .sources import HeavySourceRepository

_VERSION = 3


class _Connection(psycopg.Connection):
    @classmethod
    def connect(cls, *args, **kwargs):
        # pool 的后台重连日志会直接格式化驱动异常。
        try:
            return super().connect(*args, **kwargs)
        except (psycopg.Error, OSError, ValueError):
            raise psycopg.OperationalError("PostgreSQL 连接失败") from None


class _Discard(Exception):
    """正常离开但未授权提交，通知最外层 transaction 回滚。"""


def _utc(at: UTC | None) -> UTC:
    instant = datetime.fromisoformat(now_iso() if at is None else at)
    if instant.tzinfo is None:
        raise ValueError("at 必须包含时区")
    return instant.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _current(db, context: HeavyContext) -> bool:
    row = db.execute(f'SELECT version FROM "{context.schema}".schema_version WHERE singleton').fetchone()
    if not row or type(row["version"]) is not int or not 1 <= row["version"] <= _VERSION:
        raise StorageError("PostgreSQL schema 版本无效或不受支持")
    return row["version"] == _VERSION


@dataclass(frozen=True)
class HeavySourceSnapshot:
    pin: Pin
    sources: HeavySourceRepository


@dataclass(frozen=True)
class HeavySourceWrite(HeavySourceSnapshot):
    _session: Session

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        with self._session.savepoint():
            yield

    def publish(self, result: JSON | None = None) -> None:
        self._session.check(write=True)
        if result is not None:
            raise ValueError("未启用通用回执")
        self._session.published = True


class HeavySourceUnitOfWork:
    def __init__(self, context: HeavyContext, read_only: bool = False):
        self._context = context
        self._read_only = read_only

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path,
             read_only: bool = False) -> Iterator[HeavySourceUnitOfWork]:
        config = settings.storage
        dsn = os.getenv("KEMO_GRAPH_PG_DSN")
        if config.backend != "postgresql" or not dsn or not dsn.strip():
            raise StorageError("需要 PostgreSQL 后端和已配置的连接")
        try:
            identity = digest(os.path.normcase(str(Path(root).expanduser().resolve())))
            pool = ConnectionPool(
                dsn, connection_class=_Connection, min_size=1, max_size=config.pool_size,
                timeout=config.timeout_seconds, max_waiting=config.pool_size, open=False,
                kwargs={"row_factory": dict_row, "connect_timeout": config.timeout_seconds,
                        "autocommit": True},
            )
        except (OSError, RuntimeError, ValueError, psycopg.Error):
            raise StorageError("PostgreSQL 存储配置无效") from None
        context = HeavyContext(pool, "kg_" + identity[:40], config.timeout_seconds, settings, identity)
        try:
            try:
                with driver_errors():
                    pool.open(wait=True, timeout=context.timeout)
            except Exception:
                pool.close()
                raise StorageError("PostgreSQL 连接池无法就绪") from None
            yield cls(context, read_only)
        finally:
            with driver_errors():
                pool.close()

    def _require_write(self) -> None:
        if self._read_only:
            raise StorageError("只读来源禁止初始化或写入")

    def initialized(self) -> bool:
        ctx = self._context
        try:
            with connection(ctx) as db:
                row = db.execute("SELECT to_regclass(%s) IS NOT NULL AS present",
                                 (ctx.schema + ".schema_version",)).fetchone()
                return bool(row["present"] and _current(db, ctx))
        except StorageError:
            return False

    def initialize(self) -> Revisions:
        self._require_write()
        try:
            from core.storage.postgresql.schema import migrate
            with connection(self._context, write=True) as db:
                migrate(db, self._context.schema, target_version=_VERSION)
                return revisions(db)
        except (ImportError, OSError, UnicodeError):
            raise StorageError("无法加载 PostgreSQL 迁移") from None

    def revisions(self) -> Revisions:
        with self.source_snapshot() as tx:
            return tx.pin.rev

    def verify(self, pin: Pin, spaces: Sequence[Space] = (), deadline: float | None = None) -> None:
        if spaces:
            raise ValueError("来源切片不支持投影校验")
        with self.source_snapshot(expected=pin.rev, deadline=deadline):
            pass

    @contextmanager
    def _transaction(self, expected, at, deadline, *, write):
        ctx = self._context
        end = ctx.end(deadline)
        try:
            with connection(ctx, write=write, deadline=end) as db:
                if write:
                    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ctx.schema,))
                rev = revisions(db, lock=write)
                check_expected(expected, rev)
                if not _current(db, ctx):
                    raise StorageError("PostgreSQL schema 需要显式升级")
                pin = Pin(rev=rev, at=_utc(at), boundary=Boundary(), projections={})
                session = Session(db, end, write)
                try:
                    with session.streams:
                        yield pin, HeavySourceRepository(session, rev, self._read_only), session
                    session.check(write=write)
                    if write and (session.aborted or not session.published):
                        raise _Discard
                finally:
                    session.closed = True
        except _Discard:
            pass

    @contextmanager
    def source_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                        deadline: float | None = None) -> Iterator[HeavySourceSnapshot]:
        with self._transaction(expected, at, deadline, write=False) as (pin, sources, _):
            yield HeavySourceSnapshot(pin, sources)

    @contextmanager
    def source_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                     key: str | None = None, request_hash: str | None = None) -> Iterator[HeavySourceWrite]:
        self._require_write()
        if key or request_hash:
            raise ValueError("未启用通用回执")
        with self._transaction(expected, None, deadline, write=True) as tx:
            yield HeavySourceWrite(*tx)
