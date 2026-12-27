"""chunk、实体和群组查询。两次短快照之间执行向量查询，不跨 RPC 持有 Read。"""
from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from threading import BoundedSemaphore
from time import monotonic
from typing import Any, Protocol

from core.observability import step_status
from core.rag.auxiliary import _auxiliary_limit, _rank_auxiliary
from core.rag.auxiliary_records import _summary_hash
from core.rag.errors import IndexIntegrityError, RAGQueryError
from core.rag.fusion import _chunk_family_id, _fuse_vector_hits, _merge_candidates
from core.rag.loading import _best_by_chunk, _hierarchy, _lexical_pool, _lexical_terms, _source_path
from core.rag.models import PreparedQuery, _Candidate, _ChunkContext
from core.settings import AppConfig
from core.storage.contracts.repository import (
    CacheRepository, Meta, Pin, ProjectionPending, RagRepository, Rank, Read, RevisionChanged,
    Scored, Space, SpaceState, StorageError, UnitOfWork, VectorReader,
)
from provider.rerank_repository import request_key


class QueryFactory(UnitOfWork, Protocol):
    @property
    def read_only(self) -> bool: ...

    @property
    def vectors(self) -> VectorReader: ...

    @property
    def cache(self) -> CacheRepository: ...


_budget: ContextVar[tuple[BoundedSemaphore, float] | None] = ContextVar("query_budget", default=None)


@contextmanager
def query_slots(slots: BoundedSemaphore | None, deadline: float) -> Iterator[None]:
    # 混合子任务复制上下文。只限制存储调用，不在等待其他任务时占用名额。
    token = _budget.set((slots, deadline) if slots is not None else None)
    try:
        yield
    finally:
        _budget.reset(token)


@contextmanager
def _operation() -> Iterator[None]:
    budget = _budget.get()
    if budget is None:
        yield
        return
    slots, deadline = budget
    remaining = deadline - monotonic()
    if remaining <= 0 or not slots.acquire(timeout=remaining):
        raise TimeoutError("等待混合检索存储额度超时")
    try:
        yield
    finally:
        slots.release()


@contextmanager
def query_snapshot(factory: UnitOfWork, pin: Pin | None, deadline: float | None, *,
                   at: str | None = None) -> Iterator[Read]:
    options: dict[str, Any] = {} if deadline is None else {"deadline": deadline}
    if pin is not None:
        options.update(expected=pin.rev, at=pin.at)
    elif at is not None:
        options["at"] = at
    with _operation(), factory.snapshot(**options) as read:
        if pin is not None:
            _check_pin(read, pin)
        yield read


def verify_query(factory: UnitOfWork, pin: Pin, deadline: float | None,
                 spaces: Sequence[Space] | None = None) -> None:
    with _operation():
        if deadline is not None:
            factory.verify(pin, spaces=spaces or (), deadline=deadline)
        elif spaces is None:
            factory.verify(pin)
        else:
            factory.verify(pin, spaces=spaces)


@dataclass(frozen=True)
class Recall:
    pin: Pin
    space: Space | None
    candidates: list[_Candidate]
    hierarchy: dict[str, _ChunkContext]
    paths: dict[str, dict[str, str | None]]


def _query_space(read: Read, prepared: PreparedQuery, settings: AppConfig, kind: str) -> SpaceState | None:
    table = {"chunk": "embeddings", "entity": "entity_embeddings", "community": "community_embeddings"}[kind]
    states = [s for s in read.rag.spaces() if s.space.table == table]
    if not states:
        return None
    if len(states) != 1:
        raise IndexIntegrityError(f"存在混合 {kind} 向量空间")
    state = states[0]
    if state.pending or state.state != "ready":
        raise ProjectionPending(f"{kind} 向量投影尚未就绪")
    space = state.space
    if (space.store != read.pin.rev.store or space.model != settings.models.embedding
            or space.dimensions != settings.models.embedding_dimensions
            or space.space_id != prepared.embedding.vector_space_id
            or any(len(v) != space.dimensions for v in prepared.embedding.vectors)):
        raise RAGQueryError(f"查询向量空间与 {kind} 索引不一致")
    return state


def _search(factory: QueryFactory, settings: AppConfig, prepared: PreparedQuery,
            space: Space, pin: Pin, limit: int,
            deadline: float | None) -> tuple[Sequence[Sequence[Scored]], dict[int, float]]:
    if deadline is None:
        deadline = monotonic() + settings.storage.timeout_seconds
    with _operation():
        hits = factory.vectors.search(space, prepared.embedding.vectors, limit, {}, pin, deadline)
    scores = _fuse_vector_hits(
        [[(hit.id, hit.score) for hit in group] for group in hits],
        prepared.plan.weights, settings.query_planning.rrf_k,
    )
    return hits, scores


def _check_pin(read: Read, pin: Pin) -> None:
    if read.pin.projections != pin.projections:
        raise ProjectionPending("查询期间投影代次已变化")
    if read.pin != pin:
        raise RevisionChanged(pin, read.pin)


def _metadata(rag: RagRepository, space: Space, hits: Sequence[Sequence[Scored]],
              scores: dict[int, float]) -> dict[int, Meta]:
    if not scores:
        return {}
    rows = rag.metadata(space, sorted(scores))
    metadata = {m.id: m for m in rows}
    if len(metadata) != len(rows) or metadata.keys() - scores.keys():
        raise IndexIntegrityError("回表返回了重复或未请求的 vector_id")
    missing = scores.keys() - metadata.keys()
    if missing:
        raise IndexIntegrityError(f"命中 vector_id 缺少权威记录：{sorted(missing)}")
    for group in hits:
        for hit in group:
            meta, payload = metadata[hit.id], hit.payload
            if (meta.space != space or meta.owner != payload.owner
                    or meta.source_id != payload.source_id or meta.generation != payload.generation
                    or getattr(payload, "summary_hash", None) is not None):
                raise IndexIntegrityError(f"vector_id={hit.id} 的投影与权威元数据不一致")
            if space.table == "embeddings":
                if meta.summary_hash is not None:
                    raise IndexIntegrityError(f"vector_id={hit.id} 的 chunk 不应带摘要哈希")
            elif meta.source_id is not None or not meta.summary_hash:
                raise IndexIntegrityError(f"vector_id={hit.id} 的辅助向量来源或摘要哈希无效")
    return metadata


def _semantic(rag: RagRepository, space: Space, hits: Sequence[Sequence[Scored]],
              scores: dict[int, float]) -> list[_Candidate]:
    metadata = _metadata(rag, space, hits, scores)
    if not metadata:
        return []
    ids = sorted(metadata)
    owners = tuple(dict.fromkeys(metadata[i].owner for i in ids))
    chunks = {c.chunk_id: c for c in rag.chunks(owners)}
    candidates = []
    for i in ids:
        meta = metadata[i]
        chunk = chunks.get(meta.owner)
        if chunk is None or chunk.source_id != meta.source_id:
            raise IndexIntegrityError(f"vector_id={i} 的 chunk 缺失或来源不一致")
        candidates.append(_Candidate(i, chunk.chunk_id, chunk.source_id, chunk.content,
                                     scores[i], chunk.granularity, chunk.parent_chunk_id))
    return _best_by_chunk(candidates)


def _paths(read: Read, candidates: Sequence[_Candidate]) -> dict[str, dict[str, str | None]]:
    paths = {}
    for key in sorted({c.source_id for c in candidates}):
        source = read.sources.get(key)
        if source is None or source.source_id != key:
            raise IndexIntegrityError(f"chunk 对应的 source_id 不存在：{key}")
        paths[key] = _source_path(source.original_path, source.library_path, source.source_uri)
    return paths


def recall(factory: QueryFactory, settings: AppConfig, prepared: PreparedQuery, limit: int, *,
           pin: Pin | None = None, deadline: float | None = None) -> Recall:
    with query_snapshot(factory, pin, deadline) as read:
        pin = pin or read.pin
        state = _query_space(read, prepared, settings, "chunk")
    if state is None or not state.live:
        return Recall(pin, state.space if state else None, [], {}, {})

    space = state.space
    step_status("vector", "running")
    hits, scores = _search(factory, settings, prepared, space, pin, limit, deadline)
    terms = _lexical_terms(prepared.plan, limit)
    with query_snapshot(factory, pin, deadline) as read:
        rag = read.rag
        candidates = _semantic(rag, space, hits, scores)
        step_status("vector", "completed")
        step_status("lexical", "running")
        lexical = _lexical_pool(terms, limit, partial(rag.lexical, embedded=True))
        step_status("lexical", "completed")
        if lexical:
            candidates = _merge_candidates(candidates, lexical)

        def parents(ids):
            for row in rag.chunks(sorted(ids)):
                yield _ChunkContext(row.chunk_id, row.content, row.granularity, row.parent_chunk_id)

        hierarchy = _hierarchy(candidates, parents)
        paths = _paths(read, candidates)
    # 折叠可能跳过 large，仍需检查这些候选的完整父链。
    for candidate in candidates:
        _chunk_family_id(candidate.chunk_id, hierarchy)
    return Recall(pin, space, candidates, hierarchy, paths)


def _raw_details(read: Read, kind: str, owners: Sequence[str]) -> dict[str, dict[str, Any]]:
    # 直接辅助召回与旧入口一样读取原始摘要，不在这里裁剪时序可见性。
    if not owners:
        return {}
    if kind == "entity":
        return {
            n.node_id: {"node_id": n.node_id, "keyword": n.keyword, "summary": n.summary, "source": kind}
            for n in read.graph.nodes(owners, view="raw")
        }
    return {
        g.group_id: {"group_id": g.group_id, "summary": g.summary,
                     "node_count": int(g.node_count or 0), "source": kind}
        for g in read.graph.groups(owners, members=None, view="raw")
    }


def search_auxiliary(factory: QueryFactory, settings: AppConfig, prepared: PreparedQuery,
                     kind: str, top_k: int, weight: float, *,
                     pin: Pin | None = None, deadline: float | None = None) -> list[dict[str, Any]]:
    limit = _auxiliary_limit(prepared, top_k, settings.query_planning.candidate_pool_size)
    with query_snapshot(factory, pin, deadline) as read:
        pin = pin or read.pin
        state = _query_space(read, prepared, settings, kind)
    if state is None or not state.live:
        verify_query(factory, pin, deadline)
        return []

    space = state.space
    hits, scores = _search(factory, settings, prepared, space, pin, limit, deadline)
    with query_snapshot(factory, pin, deadline) as read:
        metadata = _metadata(read.rag, space, hits, scores)
        owners = {i: meta.owner for i, meta in metadata.items()}
        details = _raw_details(read, kind, sorted(set(owners.values())))

    for i, meta in metadata.items():
        detail = details.get(meta.owner)
        if detail is None:
            raise IndexIntegrityError(f"{space.table} vector_id={i} 引用了不存在的图谱对象：{meta.owner}")
        if meta.summary_hash != _summary_hash(detail["summary"]):
            raise IndexIntegrityError(f"{space.table} vector_id={i} 与图谱对象摘要哈希不一致：{meta.owner}")
    results = _rank_auxiliary(scores, owners, details, float(weight))
    verify_query(factory, pin, deadline, (space,))
    return results[:top_k]


def cached_rerank(factory: QueryFactory, pin: Pin, model: str, query: str, top_n: int,
                  ids: list[str], texts: list[str],
                  request: Callable[[], list[tuple[int, float]]]) -> list[tuple[int, float]]:
    key = request_key(pin.rev.store, model, query, top_n, ids, texts, pin.rev.vector)
    try:
        with _operation():
            cached = factory.cache.rerank(key, ids)
    except (RevisionChanged, ProjectionPending, TimeoutError):
        raise
    except (OSError, StorageError):
        cached = None
    if cached is not None:
        return [(rank.index, rank.score) for rank in cached]

    ranked = request()
    if not factory.read_only:
        ranks = [Rank(index=i, score=float(score)) for i, score in ranked]
        try:
            with _operation():
                factory.cache.save_ranks(key, ids, ranks)
        except (RevisionChanged, ProjectionPending, TimeoutError):
            raise
        except (OSError, StorageError):
            pass
    return ranked
