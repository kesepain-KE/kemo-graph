"""组合已有的 Lite 单文件事务和 B0 端口，不持有常驻数据库连接。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from functools import cached_property
from importlib import import_module
from pathlib import Path
from threading import local
from typing import ContextManager

from core.settings import AppConfig
from core.storage.contracts.repository import (
    JSON, UTC, DocumentFiles, Domain, Factory, MaintenancePort, Pin, Read, RevisionChanged,
    Revisions, Space, StorageError, VectorReader, Write,
)
from core.storage.paths import get_database_paths

from .cache import LiteCacheRepository
from .graph_unit_of_work import LiteGraphUnitOfWork
from .rag_unit_of_work import LiteRagUnitOfWork
from .revision import probe_revisions
from .unit_of_work import LiteSourceUnitOfWork


class LiteFactory(Factory):
    """B0 Factory 及 UnitOfWork。缓存和维护端口需要真实库身份，首次访问时才绑定。"""

    def __init__(self, settings: AppConfig, root: Path, read_only: bool = False, *,
                 external_dir: Path | str | None = None):
        self._settings = settings
        self._paths = replace(get_database_paths(root), read_only=read_only)
        self._external = (settings.resolve_external_dir() if external_dir is None
                          else Path(external_dir).expanduser().absolute())
        self._sources = LiteSourceUnitOfWork(settings, root, read_only)
        self._graph = LiteGraphUnitOfWork(settings, root, read_only)
        self._rag = LiteRagUnitOfWork(settings, root, read_only)
        self._active = local()
        self._closed = False

    def __repr__(self) -> str:
        # 不用 Factory 的逐字段 repr，避免打印未初始化的句柄时触发端口绑定。
        return f"LiteFactory(read_only={self.read_only}, closed={self._closed})"

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path, read_only: bool = False, *,
             external_dir: Path | str | None = None) -> Iterator[LiteFactory]:
        factory = cls(settings, root, read_only, external_dir=external_dir)
        try:
            yield factory
        finally:
            factory.close()

    def close(self) -> None:
        self._closed = True
        for name in ("cache", "maintenance", "vectors", "files"):
            self.__dict__.pop(name, None)

    def _check_open(self) -> None:
        if self._closed:
            raise StorageError("Lite Factory 已关闭")

    @property
    def read_only(self) -> bool:
        return self._paths.read_only

    @cached_property
    def vectors(self) -> VectorReader:
        self._check_open()
        reader = import_module("core.rag.vector_repository").LiteVectorReader
        return reader(self._settings, self._paths.data_dir, self.read_only)

    @cached_property
    def files(self) -> DocumentFiles:
        self._check_open()
        files = import_module("core.documents.file_repository").LiteDocumentFiles
        return files(self._external, read_only=self.read_only)

    @cached_property
    def cache(self) -> LiteCacheRepository:
        self._check_open()
        from provider.rerank_repository import RerankRepository

        ranks = RerankRepository(self._paths.rerank_cache, self.revisions().store,
                                 self._settings.models.rerank, read_only=self.read_only)
        return LiteCacheRepository(self._paths, self._settings, self.revisions, ranks=ranks)

    @cached_property
    def maintenance(self) -> MaintenancePort:
        self._check_open()
        port = import_module("core.maintenance.repository").LiteMaintenancePort
        return port(self._paths, self._settings, self.revisions)

    def initialized(self) -> bool:
        self._check_open()
        # 三个单域 initialized 都用同一份三库只读探测。
        return self._sources.initialized()

    def initialize(self) -> Revisions:
        self._check_open()
        if self.read_only:
            raise StorageError("Portable 只读，禁止初始化")
        self._sources.initialize()
        self._graph.initialize()
        return self._rag.initialize()

    def revisions(self) -> Revisions:
        self._check_open()
        return self._sources.revisions()

    @contextmanager
    def snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                 deadline: float | None = None) -> Iterator[Read]:
        """按 sources → graph → rag 锚定。Lite 不承诺跨文件原子快照，
        前后复核只能检测采样窗口内变化；退出时用新连接读取三库版本。
        """
        self._check_open()
        end = self._sources._deadline(deadline)
        with self._sources.source_snapshot(expected, at, end) as sources:
            rev, instant = sources.pin.rev, sources.pin.at
            with (self._graph.graph_snapshot(rev, instant, end) as graph,
                  self._rag.rag_snapshot(rev, instant, end) as rag):
                yield Read(pin=rag.pin, sources=sources.sources, graph=graph.graph, rag=rag.rag)
                self._check_open()
                current = probe_revisions(self._paths, end)
                if current != rev:
                    raise RevisionChanged(rev, current)

    def verify(self, pin: Pin, spaces: Sequence[Space] = (), deadline: float | None = None) -> None:
        end = self._sources._deadline(deadline)
        with self.snapshot(pin.rev, pin.at, end):
            pass
        for space in spaces:
            self.vectors.ready(space, pin, end)

    @contextmanager
    def write(self, domains: frozenset[Domain], key: str | None = None, request_hash: str | None = None,
              expected: Revisions | None = None, deadline: float | None = None) -> Iterator[Write]:
        """先获取唯一写域的锁，再以同一版本打开另外两个只读域。"""
        self._check_open()
        if self.read_only:
            raise StorageError("Portable 只读，禁止写入")
        writers = {"sources": self._sources.source_write, "graph": self._graph.graph_write,
                   "rag": self._rag.rag_write}
        if not isinstance(domains, (set, frozenset)) or len(domains) != 1 or not domains <= writers.keys():
            raise StorageError("Lite 仅支持单域写入：sources、graph 或 rag")
        if getattr(self._active, "writer", None) is not None:
            raise StorageError("不支持嵌套写入，请使用 savepoint")
        domain = next(iter(domains))
        end = self._sources._deadline(deadline)
        with writers[domain](expected, end, key=key, request_hash=request_hash) as writer, ExitStack() as stack:
            def reader(snapshot):
                return stack.enter_context(snapshot(writer.pin.rev, writer.pin.at, end))

            sources = writer if domain == "sources" else reader(self._sources.source_snapshot)
            graph = writer if domain == "graph" else reader(self._graph.graph_snapshot)
            rag = writer if domain == "rag" else reader(self._rag.rag_snapshot)
            self._active.writer = writer
            try:
                yield Write(pin=rag.pin, sources=sources.sources, graph=graph.graph, rag=rag.rag)
                self._check_open()
            finally:
                del self._active.writer

    def _writer(self):
        self._check_open()
        writer = getattr(self._active, "writer", None)
        if writer is None:
            raise StorageError("当前没有写事务")
        return writer

    def savepoint(self) -> ContextManager[None]:
        return self._writer().savepoint()

    def publish(self, result: JSON | None = None) -> None:
        self._writer().publish(result)
