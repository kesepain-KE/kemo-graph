"""P0 领域边界；不导入数据库驱动。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from typing import ContextManager, Literal, Protocol

from core.settings import AppConfig

TABLES = {
    "sources": ("sources", "source_build_steps", "maintenance_jobs", "maintenance_job_events"),
    "graph": ("nodes", "node_sources", "edges", "edge_sources", "groups", "group_nodes",
              "entity_mentions", "relation_mentions", "mention_nodes"),
    "rag": ("chunks", "chunk_nodes"),
    "vector": ("embeddings", "entity_embeddings", "community_embeddings"),
}
# Lite 的初始化触发器只使用 TABLES；source_scan 在首次扫描时才创建。
V2_REVISIONS = {
    "sources": ("source_scan",),
    "graph": ("fact_versions", "fact_status_events"),
}
HEAVY_TABLES = {
    **TABLES,
    "sources": TABLES["sources"] + V2_REVISIONS["sources"],
    "graph": TABLES["graph"] + ("node_terms", "node_grams", "node_terms_pending") + V2_REVISIONS["graph"],
}
VECTOR_KEYS = dict(zip(TABLES["vector"], ("chunk_id", "node_id", "group_id"), strict=True))
Domain = Literal["sources", "graph", "rag"]


class StorageError(RuntimeError):
    code = "STORAGE_ERROR"


class ProjectionPending(StorageError):
    code = "VECTOR_PENDING"


class RevisionChanged(StorageError):
    code = "GRAPH_CHANGED"

    def __init__(self, expected, current):
        self.expected, self.current = expected, current
        super().__init__("GRAPH_CHANGED: 存储版本已变化，请重新加载")


def require_lite(settings: AppConfig) -> None:
    if settings.storage.backend != "sqlite":
        raise StorageError("此入口仅支持 SQLite；PostgreSQL 请使用 open_storage，禁止回退")


@dataclass(frozen=True)
class Revisions:
    store: str
    sources: int
    graph: int
    rag: int
    vector: int

    def cache_key(self, space: Space | None, filters: dict) -> str:
        return digest([asdict(self), asdict(space) if space else None, filters])


def digest(data) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class Space:
    store: str
    table: str
    space_id: str
    model: str
    dimensions: int
    metric: str = "Dot"
    normalization: str = "none"

    def __post_init__(self):
        if self.table not in VECTOR_KEYS or self.metric != "Dot" or self.normalization != "none":
            raise ValueError("只支持未变换的精确内积空间")
        if type(self.dimensions) is not int or self.dimensions < 1:
            raise ValueError("向量维度无效")
        if not all(isinstance(s, str) and s.strip() for s in (self.store, self.space_id, self.model)):
            raise ValueError("向量空间身份不能为空")
        if self.space_id.strip().casefold() == "unknown":
            raise ValueError("未知向量空间不能自动迁移")

    @property
    def collection(self) -> str:
        return f"kg_{self.table}_{digest(asdict(self))}"

    def validate(self, vector):
        if len(vector) != self.dimensions or not all(math.isfinite(x) for x in vector):
            raise ValueError("向量维度或数值无效")


@dataclass(frozen=True)
class Cursor:
    revision: Revisions
    keyword: str
    node_id: str


@dataclass(frozen=True)
class Page:
    revision: Revisions
    nodes: list[dict]
    after: Cursor | None


class Records(Protocol):
    def add_source(self, source_id: str, original_path: str, relative_path: str,
                   path_hash: str, content_hash: str) -> None: ...
    def add_node(self, node_id: str, keyword: str, summary: str) -> None: ...
    def add_chunk(self, chunk_id: str, source_id: str, content: str, chunk_index: int) -> None: ...
    def get(self, domain: Domain, key: str) -> dict | None: ...


class Store(Protocol):
    def revisions(self) -> Revisions: ...
    def transaction(self, domain: Domain) -> ContextManager[Records]: ...
    def nodes(self, limit: int, *, after: Cursor | None = None, offset: int = 0,
              expected: Revisions | None = None) -> Page: ...


class VectorIndex(Protocol):
    def upsert(self, space: Space, point_id: int, vector: list[float], payload: dict) -> None: ...
    def delete(self, space: Space, point_id: int) -> None: ...
    def get(self, space: Space, point_id: int) -> dict | None: ...
    def search(self, space: Space, vector: list[float], limit: int, filters: dict) -> list[dict]: ...


def check_page(limit, offset, after, expected, revision):
    if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0 or (after and offset):
        raise ValueError("分页参数无效，游标不能与 offset 混用")
    for value in (expected, after.revision if after else None):
        if value is not None and value != revision:
            raise RevisionChanged(value, revision)


def page(rows, revision, limit):
    items = [dict(row) for row in rows[:limit]]
    after = None
    if len(rows) > limit:
        after = Cursor(revision, items[-1]["keyword"], items[-1]["node_id"])
    return Page(revision, items, after)
