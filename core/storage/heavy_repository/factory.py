"""Heavy B0 组合根。事务只覆盖 PostgreSQL；Qdrant 投影独立确认。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import os
from pathlib import Path
from threading import local
from typing import ContextManager

from core.settings import AppConfig
from core.storage.contracts.repository import (
    JSON, UTC, Domain, Factory, Pin, ProjectionPending, Read, RevisionChanged, Revisions,
    Space, StorageError, Write,
)
from core.storage.paths import get_database_paths
from provider.rerank_repository import RerankRepository

from .cache import HeavyCacheRepository
from .common import HeavyContext, Session, connection
from .files import HeavyDocumentFiles
from .graph_facts import read_boundary
from .graph_reads import HeavyGraphRepository
from .graph_unit_of_work import HeavyGraphUnitOfWork
from .graph_writes import HeavyGraphWriteRepository
from .maintenance import HeavyMaintenancePort
from .rag import HeavyRagRepository, projection_epochs
from .rag_unit_of_work import HeavyRagUnitOfWork
from .sources import HeavySourceRepository
from .unit_of_work import HeavySourceUnitOfWork, HeavySourceWrite, _current
from .vector import HeavyVectorIndex

_DOMAINS = frozenset({"sources", "graph", "rag"})


def _probe(ctx: HeavyContext) -> bool:
    # 区分待初始化/升级和驱动失败、未知版本；后两者不能当作空库。
    with connection(ctx) as db:
        if not 180000 <= db.info.server_version < 190000:
            raise StorageError("Heavy 需要 PostgreSQL 18")
        row = db.execute("SELECT to_regclass(%s) IS NOT NULL AS present",
                         (ctx.schema + ".schema_version",)).fetchone()
        return bool(row["present"] and _current(db, ctx))


def _open_client(resources: ExitStack, url: str, timeout: float):
    from qdrant_client import QdrantClient

    try:
        client = QdrantClient(url=url, api_key=os.getenv("KEMO_GRAPH_QDRANT_API_KEY"),
                              timeout=timeout, check_compatibility=False)
        resources.callback(client.close)
        version = client.info().version
    except Exception:
        raise StorageError("Qdrant 配置或连接失败") from None
    if version != "1.21.0":
        raise StorageError("Heavy 需要 Qdrant 1.21.0")
    return client


class _ReadOnlyVectorIndex(HeavyVectorIndex):
    def _deny(self, *args, **kwargs):
        raise StorageError("Heavy 只读，禁止投影写入")

    upsert = delete = replay_one = compact = _deny


class HeavyFactory(Factory):
    def __init__(self, resources: ExitStack, sources: HeavySourceUnitOfWork, client,
                 root: Path, external: Path):
        self._resources = resources
        self._closed = False
        self._active = local()
        self._sources = sources
        self._context = ctx = sources._context
        self._graph = HeavyGraphUnitOfWork(ctx, self.read_only)
        self._rag = HeavyRagUnitOfWork(ctx, self.read_only)
        self._root = root
        index = _ReadOnlyVectorIndex if self.read_only else HeavyVectorIndex
        self._vectors = index(ctx, client)
        self._files = HeavyDocumentFiles(external, read_only=self.read_only)
        self._maintenance = HeavyMaintenancePort(ctx, client, root, read_only=self.read_only)
        self._cache = None

    def __repr__(self) -> str:
        return f"HeavyFactory(closed={self._closed})"

    @classmethod
    @contextmanager
    def open(cls, settings: AppConfig, root: Path, read_only: bool = False, *,
             external_dir: Path | str | None = None) -> Iterator[HeavyFactory]:
        url = os.getenv("KEMO_GRAPH_QDRANT_URL", "").strip()
        if not url:
            raise StorageError("Heavy 需要 KEMO_GRAPH_QDRANT_URL")
        root = Path(root).expanduser().resolve()
        external = (settings.resolve_external_dir() if external_dir is None
                    else Path(external_dir).expanduser().absolute())
        with ExitStack() as resources:
            owner = resources.enter_context(HeavySourceUnitOfWork.open(settings, root, read_only))
            _probe(owner._context)
            client = _open_client(resources, url, owner._context.timeout)
            factory = cls(resources, owner, client, root, external)
            try:
                yield factory
            finally:
                factory.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._resources.close()

    def _check_open(self) -> None:
        if self._closed:
            raise StorageError("Heavy Factory 已关闭")

    @property
    def read_only(self) -> bool:
        self._check_open()
        return self._sources._read_only

    @property
    def vectors(self) -> HeavyVectorIndex:
        self._check_open()
        return self._vectors

    @property
    def files(self) -> HeavyDocumentFiles:
        self._check_open()
        return self._files

    @property
    def maintenance(self) -> HeavyMaintenancePort:
        self._check_open()
        return self._maintenance

    def bind_maintenance(self, *, ingest=None, refresh_page=None, organize=None, summarize=None) -> None:
        self._check_open()
        self._maintenance.bind(ingest=ingest, refresh_page=refresh_page,
                               organize=organize, summarize=summarize)

    @property
    def cache(self) -> HeavyCacheRepository:
        self._check_open()
        if self._cache is None:
            store = self.revisions().store
            ranks = RerankRepository(get_database_paths(self._root).rerank_cache, store,
                                     self._context.settings.models.rerank, read_only=self.read_only)
            self._cache = HeavyCacheRepository(self._context, store, read_only=self.read_only, ranks=ranks)
        return self._cache

    def initialized(self) -> bool:
        self._check_open()
        return _probe(self._context)

    def initialize(self) -> Revisions:
        self._check_open()
        return self._sources.initialize()

    def revisions(self) -> Revisions:
        self._check_open()
        return self._sources.revisions()

    @contextmanager
    def _transaction(self, domains, expected, at, deadline):
        # 来源事务独占连接，负责加锁、版本校验、流释放及未发布回滚。
        with self._sources._transaction(expected, at, deadline, write=bool(domains)) as (base, sources, tx):
            pin = replace(base, boundary=read_boundary(tx, base.at),
                          projections=projection_epochs(tx, base.rev.store))
            reader = tx
            if domains and domains != _DOMAINS:
                # 同一连接上的受限执行器，不开第二个快照或事务。
                reader = Session(tx.db, tx.deadline, writable=False)
                tx.streams.callback(setattr, reader, "closed", True)
                tx.streams.enter_context(reader.streams)
                if "sources" not in domains:
                    sources = HeavySourceRepository(reader, pin.rev, self.read_only)
            graph_type = HeavyGraphWriteRepository if "graph" in domains else HeavyGraphRepository
            graph = graph_type(tx if "graph" in domains else reader, pin, self.read_only,
                               legacy_scan_limit=self._graph._context.settings.entity_extraction.legacy_scan_limit)
            rag = HeavyRagRepository(tx if "rag" in domains else reader, pin,
                                     self._rag._context.settings, self._rag._context)
            if domains:
                self._active.writer = HeavySourceWrite(pin, sources, tx)
                try:
                    yield Write(pin=pin, sources=sources, graph=graph, rag=rag)
                finally:
                    del self._active.writer
            else:
                yield Read(pin=pin, sources=sources, graph=graph, rag=rag)
            self._check_open()

    @contextmanager
    def snapshot(self, expected: Revisions | None = None, at: UTC | None = None,
                 deadline: float | None = None) -> Iterator[Read]:
        self._check_open()
        with self._transaction(frozenset(), expected, at, deadline) as view:
            yield view

    def verify(self, pin: Pin, spaces: Sequence[Space] = (), deadline: float | None = None) -> None:
        self._check_open()
        end = self._context.end(deadline)
        with self.snapshot(pin.rev, pin.at, end) as view:
            if view.pin.boundary != pin.boundary:
                raise RevisionChanged(pin.boundary, view.pin.boundary)
            if view.pin.projections != pin.projections:
                raise ProjectionPending("向量投影代次已变化")
        # ready 自带短事务，调用前归还快照连接，允许单连接池。
        for space in spaces:
            self.vectors.ready(space, pin, end)

    @contextmanager
    def write(self, domains: frozenset[Domain], key: str | None = None, request_hash: str | None = None,
              expected: Revisions | None = None, deadline: float | None = None) -> Iterator[Write]:
        self._check_open()
        self._sources._require_write()
        if key is not None or request_hash is not None:
            raise ValueError("未启用通用回执")
        if not isinstance(domains, (set, frozenset)) or not domains or not domains <= _DOMAINS:
            raise StorageError("必须显式指定 sources、graph、rag 的非空子集")
        if getattr(self._active, "writer", None) is not None:
            raise StorageError("不支持嵌套写入，请使用 savepoint")
        with self._transaction(frozenset(domains), expected, None, deadline) as tx:
            yield tx

    def _writer(self) -> HeavySourceWrite:
        self._check_open()
        writer = getattr(self._active, "writer", None)
        if writer is None:
            raise StorageError("当前没有写事务")
        return writer

    def savepoint(self) -> ContextManager[None]:
        return self._writer().savepoint()

    def publish(self, result: JSON | None = None) -> None:
        self._writer().publish(result)
