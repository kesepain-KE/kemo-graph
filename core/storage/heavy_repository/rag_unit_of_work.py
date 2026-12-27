"""Heavy PostgreSQL RAG transaction boundary."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from core.settings import AppConfig
from core.storage.contracts import digest
from core.storage.contracts.repository import JSON, UTC, Boundary, Pin, Revisions, StorageError

from .common import HeavyContext, Session, check_expected, connection, revisions
from .rag import HeavyRagRepository, projection_epochs
from .unit_of_work import _Connection, _current, _utc, _Discard


@dataclass(frozen=True)
class HeavyRagSnapshot:
    pin: Pin
    rag: HeavyRagRepository


@dataclass(frozen=True)
class HeavyRagWrite(HeavyRagSnapshot):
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


class HeavyRagUnitOfWork:
    def __init__(self, context: HeavyContext, read_only: bool = False):
        self._context, self._read_only = context, read_only

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path, read_only: bool = False) -> Iterator["HeavyRagUnitOfWork"]:
        config = settings.storage
        dsn = os.getenv("KEMO_GRAPH_PG_DSN")
        if config.backend != "postgresql" or not dsn or not dsn.strip():
            raise StorageError("需要 PostgreSQL 后端和已配置的连接")
        try:
            identity = digest(os.path.normcase(str(Path(root).expanduser().resolve())))
            pool = ConnectionPool(dsn, connection_class=_Connection, min_size=1, max_size=config.pool_size,
                                  timeout=config.timeout_seconds, max_waiting=config.pool_size, open=False,
                                  kwargs={"row_factory": dict_row,
                                          "connect_timeout": config.timeout_seconds, "autocommit": True})
        except Exception:
            raise StorageError("PostgreSQL 存储配置无效") from None
        ctx = HeavyContext(pool, "kg_" + identity[:40], config.timeout_seconds, settings, identity)
        try:
            try:
                pool.open(wait=True, timeout=ctx.timeout)
            except Exception:
                raise StorageError("PostgreSQL 连接池无法就绪") from None
            yield cls(ctx, read_only)
        finally:
            pool.close()

    def _require_write(self):
        if self._read_only:
            raise StorageError("只读 RAG 禁止初始化或写入")

    def initialized(self) -> bool:
        try:
            with connection(self._context) as db:
                row = db.execute("SELECT to_regclass(%s) IS NOT NULL AS present",
                                 (self._context.schema + ".schema_version",)).fetchone()
                return bool(row["present"] and _current(db, self._context))
        except StorageError:
            return False

    def initialize(self) -> Revisions:
        self._require_write()
        try:
            from core.storage.postgresql.schema import migrate
            with connection(self._context, write=True) as db:
                migrate(db, self._context.schema, target_version=3)
                return revisions(db)
        except (ImportError, OSError, UnicodeError):
            raise StorageError("无法加载 PostgreSQL 迁移") from None

    def revisions(self) -> Revisions:
        with self.rag_snapshot() as tx:
            return tx.pin.rev

    @contextmanager
    def _transaction(self, expected, at, deadline, *, write):
        end = self._context.end(deadline)
        discard = _Discard()
        try:
            with connection(self._context, write=write, deadline=end) as db:
                if write:
                    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (self._context.schema,))
                rev = revisions(db, lock=write)
                check_expected(expected, rev)
                if not _current(db, self._context):
                    raise StorageError("PostgreSQL schema 需要显式升级")
                session = Session(db, end, write)
                try:
                    with session.streams:
                        pin = Pin(rev=rev, at=_utc(at), boundary=Boundary(),
                                  projections=projection_epochs(session, rev.store))
                        yield pin, HeavyRagRepository(session, pin, self._context.settings, self._context), session
                    session.check(write=write)
                    if write and (session.aborted or not session.published):
                        raise discard
                finally:
                    session.closed = True
        except _Discard as exc:
            if exc is not discard:
                raise

    @contextmanager
    def rag_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                     deadline: float | None = None) -> Iterator[HeavyRagSnapshot]:
        with self._transaction(expected, at, deadline, write=False) as tx:
            yield HeavyRagSnapshot(tx[0], tx[1])

    @contextmanager
    def rag_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                  key: str | None = None, request_hash: str | None = None) -> Iterator[HeavyRagWrite]:
        self._require_write()
        if key is not None or request_hash is not None:
            raise ValueError("未启用通用回执")
        with self._transaction(expected, None, deadline, write=True) as tx:
            yield HeavyRagWrite(*tx)

