"""RAG 单文件事务；目录和图只经各自的只读快照访问。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from time import monotonic

from core.settings import AppConfig
from core.storage.chunk_index import register_chunk_writer
from core.storage.contracts import require_lite
from core.storage.contracts.repository import (
    JSON, UTC, Boundary, Pin, RevisionChanged, Revisions, StorageError,
)
from core.storage.facade import LiteStore
from core.storage.paths import get_database_paths
from core.storage.schema import initialize_databases

from .rag import LiteRagRepository, projection_epochs
from .revision import busy_timeout, connection, probe_revisions
from .unit_of_work import _Session, _locked, _utc


@dataclass(frozen=True)
class LiteRagSnapshot:
    pin: Pin
    rag: LiteRagRepository


@dataclass(frozen=True)
class LiteRagWrite(LiteRagSnapshot):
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


class LiteRagUnitOfWork:
    def __init__(self, settings: AppConfig, root: Path, read_only: bool = False):
        require_lite(settings)
        self._settings = settings
        self._paths = replace(get_database_paths(root), read_only=read_only)

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path,
             read_only: bool = False) -> Iterator[LiteRagUnitOfWork]:
        yield cls(settings, root, read_only)

    def _deadline(self, deadline: float | None = None) -> float:
        limit = monotonic() + self._settings.storage.timeout_seconds
        return limit if deadline is None else min(deadline, limit)

    def _require_write(self) -> None:
        if self._paths.read_only:
            raise StorageError("Portable 只读，禁止初始化或写入")
        require_lite(self._settings)

    def initialized(self) -> bool:
        try:
            probe_revisions(self._paths, self._deadline(), check_tables=True)
            return True
        except (OSError, StorageError):
            return False

    def initialize(self) -> Revisions:
        self._require_write()
        end = self._deadline()
        with _locked(self._paths.data_dir, end):
            LiteStore(initialize_databases(self._paths.data_dir, self._settings))
            return probe_revisions(self._paths, end)

    def revisions(self) -> Revisions:
        return probe_revisions(self._paths, self._deadline())

    @contextmanager
    def _transaction(self, expected, at, end, *, write):
        paths = self._paths
        rev = probe_revisions(paths, end)
        if expected is not None and expected != rev:
            raise RevisionChanged(expected, rev)
        with connection(paths.rag_db, end, write=write, portable=paths.read_only) as db:
            tx = _Session(db, end, write)
            try:
                row = tx.one("SELECT version,vector FROM kg_revision WHERE id=1")
                if row is None:
                    raise StorageError("RAG 版本记录缺失")
                actual = replace(rev, rag=row["version"], vector=row["vector"])
                if actual != rev:
                    raise RevisionChanged(rev, actual)
                if write:
                    register_chunk_writer(db)
                else:
                    db.execute("PRAGMA query_only=ON").close()
                pin = Pin(rev=rev, at=_utc(at), boundary=Boundary(), projections=projection_epochs(tx))
                with tx.streams:
                    yield pin, LiteRagRepository(tx, pin, paths, self._settings), tx
                if write and tx.published and not tx.aborted:
                    tx.check(write=True)
                    busy_timeout(db, end)
                    db.commit()
            finally:
                tx.closed = True

    @contextmanager
    def rag_snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                     deadline: float | None = None) -> Iterator[LiteRagSnapshot]:
        with self._transaction(expected, at, self._deadline(deadline), write=False) as (pin, rag, _):
            yield LiteRagSnapshot(pin, rag)

    @contextmanager
    def rag_write(self, expected: Revisions | None = None, deadline: float | None = None, *,
                  key: str | None = None, request_hash: str | None = None) -> Iterator[LiteRagWrite]:
        self._require_write()
        if key is not None or request_hash is not None:
            raise ValueError("未启用通用回执")
        end = self._deadline(deadline)
        with _locked(self._paths.data_dir, end), self._transaction(expected, None, end, write=True) as tx:
            yield LiteRagWrite(*tx)
