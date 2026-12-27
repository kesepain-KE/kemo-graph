"""单个 graph.db 的读写事务；版本向量是逐库采样，不提供跨库原子性。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic

from core.common.time import now_iso
from core.settings import AppConfig
from core.storage.contracts import require_lite
from core.storage.contracts.repository import JSON, UTC, Pin, RevisionChanged, Revisions, StorageError
from core.storage.facade import LiteStore
from core.storage.facts import utc
from core.storage.fulltext import load_simple
from core.storage.node_terms import enable_term_writes
from core.storage.paths import get_database_paths
from core.storage.schema import initialize_databases

from .graph import LiteGraphRepository, LiteGraphWriteRepository
from .graph_facts import read_boundary
from .graph_views import CURRENT
from .revision import busy_timeout, connection, probe_revisions
from .unit_of_work import _Session, _locked


@dataclass(frozen=True)
class LiteGraphSnapshot:
    pin: Pin
    graph: LiteGraphRepository


@dataclass(frozen=True)
class LiteGraphWrite(LiteGraphSnapshot):
    graph: LiteGraphWriteRepository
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


class _GraphTransactions:
    @contextmanager
    def graph_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                    key: str | None = None, request_hash: str | None = None) -> Iterator[LiteGraphWrite]:
        if self._paths.read_only:
            raise StorageError("Portable 只读，禁止图写入")
        require_lite(self._settings)
        if key or request_hash:
            raise ValueError("未启用通用回执")
        end = self._deadline(deadline)
        with _locked(self._paths.data_dir, end), self._transaction(expected, None, end, write=True) as tx:
            yield LiteGraphWrite(*tx)


class LiteGraphUnitOfWork(_GraphTransactions):
    def __init__(self, settings: AppConfig, root: Path, read_only: bool = False):
        require_lite(settings)
        self._settings = settings
        self._paths = replace(get_database_paths(root), read_only=read_only)

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path,
             read_only: bool = False) -> Iterator[LiteGraphUnitOfWork]:
        yield cls(settings, root, read_only)

    def _deadline(self, deadline: float | None = None) -> float:
        limit = monotonic() + self._settings.storage.timeout_seconds
        return limit if deadline is None else min(deadline, limit)

    def initialized(self) -> bool:
        try:
            probe_revisions(self._paths, self._deadline(), check_tables=True)
            return True
        except (OSError, StorageError):
            return False

    def initialize(self) -> Revisions:
        if self._paths.read_only:
            raise StorageError("Portable 只读，禁止初始化")
        end = self._deadline()
        with _locked(self._paths.data_dir, end):
            paths = initialize_databases(self._paths.data_dir, self._settings)
            LiteStore(paths)
            with connection(paths.graph_db, end, write=True) as db:
                db.execute("CREATE INDEX IF NOT EXISTS idx_edges_source_target "
                           "ON edges(source_node_id,target_node_id,edge_id)").close()
                db.execute("CREATE INDEX IF NOT EXISTS idx_edges_target_source "
                           "ON edges(target_node_id,source_node_id,edge_id)").close()
                db.execute("CREATE INDEX IF NOT EXISTS idx_edges_source_id_target "
                           "ON edges(source_node_id,edge_id,target_node_id)").close()
                db.commit()
            return probe_revisions(self._paths, end)

    def revisions(self) -> Revisions:
        return probe_revisions(self._paths, self._deadline())

    @contextmanager
    def graph_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                       deadline: float | None = None) -> Iterator[LiteGraphSnapshot]:
        with self._transaction(expected, at, self._deadline(deadline), write=False) as (pin, graph, _):
            yield LiteGraphSnapshot(pin=pin, graph=graph)

    @contextmanager
    def _transaction(self, expected: Revisions | None, at: UTC | None, end: float,
                     *, write: bool) -> Iterator[tuple[Pin, LiteGraphRepository, _Session]]:
        rev = probe_revisions(self._paths, end)
        if expected is not None and expected != rev:
            raise RevisionChanged(expected, rev)
        instant = utc(now_iso() if at is None else at)
        with connection(self._paths.graph_db, end, portable=self._paths.read_only, write=write) as db:
            if not write:
                db.execute("PRAGMA query_only=ON").close()
            session = _Session(db, end, writable=write)
            try:
                # BEGIN 本身不锚定 SQLite 快照；第一次读必须核对探测后的图版本。
                row = session.one("SELECT version FROM kg_revision WHERE id=1")
                if row is None:
                    raise StorageError("图版本记录缺失")
                if row["version"] != rev.graph:
                    raise RevisionChanged(rev, replace(rev, graph=row["version"]))
                pin = Pin(rev=rev, at=instant, boundary=read_boundary(session, instant), projections={})
                with session.streams:
                    repository = LiteGraphWriteRepository if write else LiteGraphRepository
                    graph = repository(
                        session, pin, self._paths.read_only,
                        legacy_scan_limit=self._settings.entity_extraction.legacy_scan_limit,
                    )
                    if write:
                        enable_term_writes(db)
                        if graph._has_table("node_text_fts"):
                            try:
                                load_simple(db)
                            except (RuntimeError, OSError) as exc:
                                raise StorageError("无法使用图全文检索扩展") from exc
                            graph._simple_loaded = True
                        # 即使打开时没有事实，第一条绑定也必须立即参与时序投影。
                        graph._current = CURRENT
                    yield pin, graph, session
                if write and session.published and not session.aborted:
                    session.check(write=True)
                    busy_timeout(db, end)
                    db.commit()
            finally:
                session.closed = True
