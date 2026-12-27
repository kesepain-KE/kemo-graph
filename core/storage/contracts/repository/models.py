"""存储逻辑行与命令。identity 和语句 UTC 由存储层生成，返回行须带实际值。"""
from __future__ import annotations

from collections.abc import Mapping as Map, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Generic, Literal, TypeAlias, TypeVar

from core.storage.contracts import Revisions, Space

UTC: TypeAlias = str
Instant: TypeAlias = datetime
Ids: TypeAlias = Sequence[str]
Points: TypeAlias = Sequence[int]
Vector: TypeAlias = Sequence[float]
Filters: TypeAlias = Map[str, str | int | bool]
JSON: TypeAlias = str | int | float | bool | None | list["JSON"] | dict[str, "JSON"]

Pipe = Literal["graph", "rag"]
BuildStatus = Literal["pending", "processing", "ready", "failed"]
Kind = Literal["node", "edge"]
View = Literal["raw", "current"]
Side = Literal["forward", "backward"]
Direction = Literal[Side, "both"]
Order = Literal["nocase", "binary", "id"]
Policy = Literal["replace", "max"]
Status = Literal["current", "historical", "disputed", "invalid"]
Table = Literal["embeddings", "entity_embeddings", "community_embeddings"]
Lookup = Literal["source_id", "path_hash", "relative_path", "library_path", "source_uri"]

T = TypeVar("T")


@dataclass(frozen=True, kw_only=True)
class Source:
    source_id: str
    original_path: str
    library_path: str | None = None
    relative_path: str
    path_hash: str
    content_hash: str
    graph_hash: str | None = None
    rag_hash: str | None = None
    graph_status: str | None = "pending"
    rag_status: str | None = "pending"
    exists_status: str | None = "active"
    origin_hash: str | None = None
    origin_size: int | None = None
    origin_modified_at: str | None = None
    source_uri: str | None = None
    source_type: str | None = None
    source_revision: str | None = None
    source_updated_at: str | None = None
    source_metadata_json: str = "{}"
    external_content_hash: str | None = None
    last_synced_at: str | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Step:
    source_id: str
    pipeline: str
    position: int
    step: str
    label: str
    content_hash: str
    status: str
    error: str | None = None
    started_at: str
    finished_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Job:
    job_id: str
    kind: str
    status: str
    progress: float = 0
    detail: str = ""
    result_json: str | None = None
    error: str | None = None
    created_at: str
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str


@dataclass(frozen=True, kw_only=True)
class JobEvent:
    event_id: str
    job_id: str
    level: str = "INFO"
    message: str
    created_at: str


@dataclass(frozen=True, kw_only=True)
class Node:
    node_id: str
    keyword: str
    summary: str
    aliases: str | None = None
    tags: str | None = None
    weight: float | None = 1.0
    has_entity_embedding: int | None = 0
    ref_count: int | None = 0
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class NodeLink:
    node_id: str
    source_id: str
    content_hash: str
    evidence_weight: float | None = 1.0
    evidence: str | None = None


@dataclass(frozen=True, kw_only=True)
class Edge:
    edge_id: str
    source_node_id: str
    relation: str
    target_node_id: str
    weight: float | None = 0
    support_count: int | None = 0
    created_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class EdgeLink:
    edge_id: str
    source_id: str
    content_hash: str
    evidence_weight: float | None = 1.0


@dataclass(frozen=True, kw_only=True)
class Group:
    group_id: str
    summary: str
    node_count: int | None = None
    edge_count: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Member:
    group_id: str
    node_id: str


@dataclass(frozen=True, kw_only=True)
class EntityMention:
    mention_id: str
    source_id: str
    content_hash: str
    local_id: str
    keyword: str
    summary: str
    aliases: str = "[]"
    tags: str = "[]"
    evidence_weight: float = 1.0
    evidence: str | None = None
    created_at: str
    section_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    evidence_text: str | None = None
    evidence_type: str = "legacy"
    confidence: float | None = None


@dataclass(frozen=True, kw_only=True)
class RelationMention:
    mention_id: str
    source_id: str
    content_hash: str
    source_mention_id: str
    relation: str
    target_mention_id: str
    evidence_weight: float = 1.0
    evidence: str | None = None
    created_at: str
    section_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    evidence_text: str | None = None
    evidence_type: str = "legacy"
    confidence: float | None = None


@dataclass(frozen=True, kw_only=True)
class Assignment:
    mention_id: str
    node_id: str


@dataclass(frozen=True, kw_only=True)
class Chunk:
    chunk_id: str
    source_id: str
    content: str
    chunk_index: int | None = None
    token_count: int | None = None
    granularity: str = "medium"
    parent_chunk_id: str | None = None
    token_start: int | None = None
    token_end: int | None = None
    created_at: str | None = None
    section_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    evidence_text: str | None = None
    evidence_type: str = "legacy"
    confidence: float | None = None
    source_ranges: str | None = None
    content_hash: str | None = None


@dataclass(frozen=True, kw_only=True)
class Link:
    chunk_id: str
    node_id: str
    section_id: str | None = None
    char_start: int | None = None
    char_end: int | None = None
    evidence_text: str | None = None
    evidence_type: str = "legacy"
    confidence: float | None = None
    weight: float = 0.1


@dataclass(frozen=True, kw_only=True)
class ChunkBlob:
    vector_id: int
    chunk_id: str
    source_id: str
    vector_blob: bytes
    dimensions: int
    model_name: str
    vector_space_id: str
    created_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class EntityBlob:
    vector_id: int
    node_id: str
    summary: str
    summary_hash: str
    vector_blob: bytes
    dimensions: int
    model_name: str
    vector_space_id: str
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class CommunityBlob:
    vector_id: int
    group_id: str
    summary: str
    summary_hash: str
    vector_blob: bytes
    dimensions: int
    model_name: str
    vector_space_id: str
    created_at: str | None = None
    updated_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Cache:
    cache_key: str
    query_mode: str
    query: str
    normalized_query: str
    params_json: str = "{}"
    result_json: str
    result_size: int = 0
    state_hash: str
    hit_count: int = 0
    created_at: str
    updated_at: str
    last_hit_at: str | None = None


@dataclass(frozen=True, kw_only=True)
class Scan:
    source_id: str
    size_bytes: int | None = None
    mtime_ns: int | None = None
    file_id: str | None = None
    scanned_hash: str | None = None
    graph_signature: str | None = None
    rag_signature: str | None = None
    original_stamp: str | None = None
    original_digest: str | None = None


@dataclass(frozen=True, kw_only=True)
class Term:
    normalized_term: str
    node_id: str
    term_type: str
    weight: float


@dataclass(frozen=True, kw_only=True)
class Gram:
    gram: str
    descriptive: int
    node_id: str
    refs: int
    priority: float
    sort_name: str


@dataclass(frozen=True, kw_only=True)
class Pending:
    node_id: str


@dataclass(frozen=True, kw_only=True)
class Fact:
    fact_id: int
    kind: str
    subject_id: str
    source_id: str
    lineage_key: str
    content_hash: str
    evidence_weight: float | None = None
    evidence: str | None = None
    valid_from: str | None = None
    valid_until: str | None = None
    recorded_at: str
    recorded_basis: str
    superseded_by: int | None = None
    confidence: float | None = None
    last_verified_at: str | None = None
    status: str = "current"


@dataclass(frozen=True, kw_only=True)
class FactEvent:
    event_id: int
    fact_id: int
    changed_at: str
    old_status: str
    new_status: str


@dataclass(frozen=True, kw_only=True)
class Boundary:
    start: UTC | None = None
    end: UTC | None = None
    fact: int = 0
    event: int = 0


@dataclass(frozen=True, kw_only=True)
class Pin:
    rev: Revisions
    at: UTC
    boundary: Boundary
    projections: Map[str, int]
    gate: int = 0


@dataclass(frozen=True, kw_only=True)
class Intent:
    key: str
    kind: str
    scope: Ids
    step: str
    expected: Revisions
    hashes: Map[str, str]
    paths: Ids = ()
    error: str | None = None


@dataclass(frozen=True, kw_only=True)
class Cursor:
    revision: Revisions
    order: Order
    keys: Ids


@dataclass(frozen=True, kw_only=True)
class Window:
    limit: int
    offset: int = 0
    after: Cursor | None = None


@dataclass(frozen=True, kw_only=True)
class Page(Generic[T]):
    items: Sequence[T]
    total: int | None = None
    more: bool
    after: Cursor | None = None
    rev: Revisions


@dataclass(frozen=True, kw_only=True)
class SourceFilter:
    status: str = "all"
    directory: str | None = None
    search: str | None = None
    graph_status: str | None = None
    rag_status: str | None = None
    paths: Ids | None = None
    external: bool | None = None
    failed_only: bool = False


@dataclass(frozen=True, kw_only=True)
class SourcePage:
    page: Page[Source]
    builds: Sequence[Step]
    summary: Counts | None = None


@dataclass(frozen=True, kw_only=True)
class Change:
    id: str
    hash: str
    pipeline: Pipe
    prior: BuildStatus | None
    next: BuildStatus
    signature: str | None = None


@dataclass(frozen=True, kw_only=True)
class TransitionItem:
    """成功时 reason 为 None，直接冲突为 missing、inactive、hash_mismatch、
    status_mismatch、signature_mismatch 或 write_mismatch，其余回滚项为 batch_aborted。
    """

    id: str
    pipeline: Pipe
    prior: BuildStatus | None
    next: BuildStatus
    actual: BuildStatus | None
    reason: str | None = None


@dataclass(frozen=True, kw_only=True)
class TransitionResult:
    updated_ids: Ids
    conflict_ids: Ids
    items: Sequence[TransitionItem]


@dataclass(frozen=True, kw_only=True)
class Counts:
    values: Map[str, int]


@dataclass(frozen=True, kw_only=True)
class Bindings:
    nodes: Sequence[NodeLink]
    edges: Sequence[EdgeLink]


@dataclass(frozen=True, kw_only=True)
class Mentions:
    entities: Sequence[EntityMention]
    relations: Sequence[RelationMention]
    assigned: Sequence[Assignment]


@dataclass(frozen=True, kw_only=True)
class Effects:
    counts: Counts
    nodes: Ids
    edges: Ids
    groups: Ids
    sources: Ids


@dataclass(frozen=True, kw_only=True)
class Pattern:
    node_id: str
    keyword: str
    aliases: str | None = None
    evidence_text: str | None = None
    char_start: int | None = None
    confidence: float | None = None


@dataclass(frozen=True, kw_only=True)
class Fallback:
    exact: Ids
    fulltext: Ids
    partial: Ids
    truncated: bool


@dataclass(frozen=True, kw_only=True)
class Neighbor:
    edge: Edge
    node: Node
    side: Side
    current: bool


@dataclass(frozen=True, kw_only=True)
class Neighbors:
    items: Sequence[Neighbor]
    examined: int
    after: str | None = None


@dataclass(frozen=True, kw_only=True)
class Visibility:
    nodes: Ids
    groups: Ids
    missing_nodes: Ids
    missing_groups: Ids


@dataclass(frozen=True, kw_only=True)
class SearchItem:
    node: Node
    rank: float
    snippet: str


@dataclass(frozen=True, kw_only=True)
class SearchPage:
    engine: str
    page: Page[SearchItem]


@dataclass(frozen=True, kw_only=True)
class Assertion:
    kind: Kind
    subject_id: str
    source_id: str
    valid_from: UTC
    valid_until: UTC | None = None
    confidence: float | None = None
    last_verified_at: UTC | None = None
    status: Status = "current"
    supersedes: int | None = None


@dataclass(frozen=True, kw_only=True)
class FactFilter:
    mode: str = "current"
    at: UTC | None = None
    since: UTC | None = None
    until: UTC | None = None
    kind: Kind | None = None
    subject_id: str | None = None
    source_id: str | None = None
    limit: int = 50
    offset: int = 0


@dataclass(frozen=True, kw_only=True)
class FactItem:
    fact: Fact
    changed_at: UTC | None = None
    change_type: str | None = None
    event_id: int | None = None
    old_status: str | None = None
    new_status: str | None = None


@dataclass(frozen=True, kw_only=True)
class EvidenceFilter:
    since: Instant | None = None
    until: Instant | None = None
    include_unknown: bool = True


@dataclass(frozen=True, kw_only=True)
class Hit:
    chunk_id: str
    source_id: str
    content: str
    vector_id: int | None = None
    granularity: str | None = None
    parent_chunk_id: str | None = None
    relative_path: str | None = None
    time_basis: str | None = None
    source_time: Instant | None = None


@dataclass(frozen=True, kw_only=True)
class Boost:
    chunk_id: str
    weight: float


@dataclass(frozen=True, kw_only=True)
class SpaceState:
    space: Space
    live: int
    pending: bool
    epoch: int
    state: str


@dataclass(frozen=True, kw_only=True)
class Embedding:
    owner: str
    vector: Vector
    summary: str | None = None
    summary_hash: str | None = None


@dataclass(frozen=True, kw_only=True)
class Meta:
    space: Space
    id: int
    owner: str
    source_id: str | None = None
    summary_hash: str | None = None
    generation: int


@dataclass(frozen=True, kw_only=True)
class Delta:
    added: Points
    removed: Points


@dataclass(frozen=True, kw_only=True)
class Ticket:
    space: Space
    id: int
    generation: int
    deleted: bool
    epoch: int
    attempt: str


@dataclass(frozen=True, kw_only=True)
class Payload:
    owner: str
    generation: int
    source_id: str | None = None


@dataclass(frozen=True, kw_only=True)
class Scored:
    id: int
    score: float
    payload: Payload


@dataclass(frozen=True, kw_only=True)
class Rank:
    index: int
    score: float


@dataclass(frozen=True, kw_only=True)
class Stamp:
    path: str
    size: int
    mtime_ns: int
    file_id: str
    digest: str | None = None


@dataclass(frozen=True, kw_only=True)
class Mapping:
    original: str
    relative: str


@dataclass(frozen=True, kw_only=True)
class Plan:
    kind: str
    target: str
    batch: int
    expected: Revisions
    options: JSON


@dataclass(frozen=True, kw_only=True)
class Report:
    ok: bool
    counts: Counts
    warnings: Ids
    errors: Ids
    next: str | None = None


@dataclass(frozen=True, kw_only=True)
class Receipt:
    target: str
    baseline: str
    rev: Revisions
    manifest_hash: str
    report: Report


Blob: TypeAlias = ChunkBlob | EntityBlob | CommunityBlob
