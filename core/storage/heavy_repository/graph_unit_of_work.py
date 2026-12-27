"""图事务独占一条连接；复用来源入口的池配置和显式迁移。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from core.settings import AppConfig
from core.storage.contracts.repository import JSON, UTC, Pin, Revisions, StorageError
from core.storage.facts import now_utc, utc

from .common import HeavyContext, Session, check_expected, connection, revisions
from .graph_facts import read_boundary
from .graph_reads import HeavyGraphRepository
from .graph_writes import HeavyGraphWriteRepository
from .unit_of_work import HeavySourceUnitOfWork


class _GraphDiscard(Exception):
    """仅用于正常离开但没有发布的事务。"""


@dataclass(frozen=True)
class HeavyGraphSnapshot:
    pin: Pin
    graph: HeavyGraphRepository


@dataclass(frozen=True)
class HeavyGraphWrite(HeavyGraphSnapshot):
    graph: HeavyGraphWriteRepository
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


class HeavyGraphUnitOfWork:
    def __init__(self, context: HeavyContext, read_only: bool = False):
        self._context = context
        self._read_only = read_only
        self._schema = HeavySourceUnitOfWork(context, read_only)

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path,
             read_only: bool = False) -> Iterator[HeavyGraphUnitOfWork]:
        with HeavySourceUnitOfWork.open(settings, root, read_only) as owner:
            yield cls(owner._context, read_only)

    def initialized(self) -> bool:
        return self._schema.initialized()

    def initialize(self) -> Revisions:
        self._require_write()
        return self._schema.initialize()

    def revisions(self) -> Revisions:
        with self.graph_snapshot() as tx:
            return tx.pin.rev

    def _require_write(self):
        if self._read_only:
            raise StorageError("Portable 只读，禁止图写入或初始化")

    @contextmanager
    def _transaction(self, expected, at, deadline, *, write):
        ctx = self._context
        end = ctx.end(deadline)
        with connection(ctx, write=write, deadline=end) as db:
            if write:
                db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (ctx.schema,))
            rev = revisions(db, lock=write)
            check_expected(expected, rev)
            tx = Session(db, end, write)
            try:
                row = tx.one(f'SELECT version FROM "{ctx.schema}".schema_version WHERE singleton')
                version = row and row["version"]
                if version not in (2, 3) or write and version != 3:
                    raise StorageError("PostgreSQL 图版本不兼容，写入要求显式升级到 v3")
                instant = now_utc() if at is None else utc(at)
                pin = Pin(rev=rev, at=instant, boundary=read_boundary(tx, instant), projections={})
                repository = HeavyGraphWriteRepository if write else HeavyGraphRepository
                with tx.streams:
                    graph = repository(tx, pin, self._read_only, version=version,
                                       legacy_scan_limit=ctx.settings.entity_extraction.legacy_scan_limit)
                    yield pin, graph, tx
                tx.check(write=write)
                if tx.aborted:
                    raise StorageError("图事务已失效，不能发布")
                if write and not tx.published:
                    raise _GraphDiscard
            finally:
                tx.closed = True

    @contextmanager
    def graph_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                       deadline: float | None = None) -> Iterator[HeavyGraphSnapshot]:
        with self._transaction(expected, at, deadline, write=False) as (pin, graph, _):
            yield HeavyGraphSnapshot(pin, graph)

    @contextmanager
    def graph_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                    key: str | None = None, request_hash: str | None = None) -> Iterator[HeavyGraphWrite]:
        self._require_write()
        if key or request_hash:
            raise ValueError("未启用通用回执")
        try:
            with self._transaction(expected, None, deadline, write=True) as tx:
                yield HeavyGraphWrite(*tx)
        except _GraphDiscard:
            pass
