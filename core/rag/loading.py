from __future__ import annotations

import unicodedata
from collections.abc import Callable, Iterable, Sequence
from core.storage import connect_rag, connect_sources
from core.storage.chunk_search import open_chunk_search
from core.rag.errors import IndexIntegrityError, RAGQueryError
from core.rag.models import _Candidate, _ChunkContext
from core.rag.lexical import _LEXICAL_CANDIDATE_SCORE, _LEXICAL_EDGE_PUNCTUATION, _MIN_LEXICAL_QUERY_LENGTH, _normalize_lexical_text
from core.rag.fusion import _fuse_vector_hits
from core.documents import QueryPlan

def _load_candidates(
    self,
    raw_hits: Iterable[Iterable[tuple[int, float]]],
    *,
    query_weights: Sequence[float] | None = None,
    rrf_k: int = 60,
) -> list[_Candidate]:
    hit_lists = [list(query_hits) for query_hits in raw_hits]
    weights = list(query_weights) if query_weights is not None else [1.0] * len(hit_lists)
    vector_scores = _fuse_vector_hits(hit_lists, weights, rrf_k)
    if not vector_scores:
        return []

    placeholders = ",".join("?" for _ in vector_scores)
    connection = connect_rag(self.paths)
    try:
        rows = connection.execute(
            f"""
            SELECT e.vector_id, c.chunk_id, c.source_id, c.content,
                   c.granularity, c.parent_chunk_id
            FROM embeddings e
            JOIN chunks c ON c.chunk_id = e.chunk_id
            WHERE e.vector_id IN ({placeholders})
            """,
            tuple(vector_scores),
        ).fetchall()
    finally:
        connection.close()

    found_vector_ids = {int(row["vector_id"]) for row in rows}
    missing_vector_ids = set(vector_scores).difference(found_vector_ids)
    if missing_vector_ids:
        raise IndexIntegrityError(
            f"FAISS 中的 vector_id 在 rag.db 中不存在：{sorted(missing_vector_ids)}"
        )

    return _best_by_chunk(
        _Candidate(
            vector_id=int(row["vector_id"]),
            chunk_id=row["chunk_id"],
            source_id=row["source_id"],
            content=row["content"],
            faiss_score=vector_scores[int(row["vector_id"])],
            granularity=row["granularity"],
            parent_chunk_id=row["parent_chunk_id"],
        )
        for row in rows
    )


def _best_by_chunk(candidates: Iterable[_Candidate]) -> list[_Candidate]:
    by_chunk: dict[str, _Candidate] = {}
    for candidate in candidates:
        previous = by_chunk.get(candidate.chunk_id)
        if previous is None or candidate.faiss_score > previous.faiss_score:
            by_chunk[candidate.chunk_id] = candidate
    return sorted(
        by_chunk.values(),
        key=lambda candidate: candidate.faiss_score,
        reverse=True,
    )

def _load_lexical_candidates(
    self,
    plan: QueryPlan,
    *,
    limit: int,
) -> list[_Candidate]:
    """Load a small exact-text candidate pool from ``rag.db``.

    This is deliberately a recall supplement, not a replacement for FAISS:
    terms are bounded, parameterized, and each variant is capped.  The
    returned score is only used to select the pre-rerank pool; the final
    result score still comes from rerank/lexical validation.
    """

    terms = _lexical_terms(plan, limit)
    if not terms:
        return []
    with open_chunk_search(self.paths, embedded=True) as search:
        return _lexical_pool(terms, limit, search.search)


def _lexical_terms(plan: QueryPlan, limit: int) -> list[tuple[str, float]]:
    if limit < 1:
        raise RAGQueryError("词面候选池上限必须大于等于 1")
    terms: list[tuple[str, float]] = []
    seen_terms: set[str] = set()
    for variant in plan.variants:
        raw = unicodedata.normalize("NFKC", variant.text).strip()
        raw = raw.strip(_LEXICAL_EDGE_PUNCTUATION)
        # Keep lexical fallback for compact terms and
        # planner-produced subqueries only.
        if len(raw) < _MIN_LEXICAL_QUERY_LENGTH or len(raw) > 128:
            continue
        key = _normalize_lexical_text(raw)
        if len(key) < _MIN_LEXICAL_QUERY_LENGTH or key in seen_terms:
            continue
        seen_terms.add(key)
        terms.append((raw, float(variant.weight)))
    return terms


def _lexical_pool(terms: list[tuple[str, float]], limit: int, search: Callable) -> list[_Candidate]:
    if not terms:
        return []

    by_chunk: dict[str, _Candidate] = {}
    # Keep the total lexical supplement bounded even when the planner emits
    # several rewrites; each term receives a fair share of the pool.
    per_term_limit = max(1, (limit + len(terms) - 1) // len(terms))
    for term, weight in terms:
        rows = search(term, limit=per_term_limit)
        # Keep lexical candidates ahead of semantically similar but
        # unrelated chunks.  This score is internal to candidate
        # ordering and is intentionally not exposed as final relevance.
        lexical_score = _LEXICAL_CANDIDATE_SCORE + max(0.0, weight) * 0.01
        for row in rows:
            candidate = _Candidate(
                vector_id=int(row.vector_id),
                chunk_id=str(row.chunk_id),
                source_id=str(row.source_id),
                content=str(row.content),
                faiss_score=lexical_score,
                granularity=str(row.granularity),
                parent_chunk_id=row.parent_chunk_id,
            )
            previous = by_chunk.get(candidate.chunk_id)
            if previous is None or candidate.faiss_score > previous.faiss_score:
                by_chunk[candidate.chunk_id] = candidate
    return sorted(
        by_chunk.values(),
        key=lambda candidate: (-candidate.faiss_score, candidate.chunk_id),
    )

def _load_chunk_hierarchy(
    self,
    candidates: Sequence[_Candidate],
) -> dict[str, _ChunkContext]:
    def parents(pending):
        placeholders = ",".join("?" for _ in pending)
        rows = connection.execute(
            f"""
            SELECT chunk_id, content, granularity, parent_chunk_id
            FROM chunks
            WHERE chunk_id IN ({placeholders})
            """,
            tuple(sorted(pending)),
        ).fetchall()
        return (_ChunkContext(**row) for row in rows)

    connection = connect_rag(self.paths)
    try:
        return _hierarchy(candidates, parents)
    finally:
        connection.close()


def _hierarchy(
    candidates: Sequence[_Candidate],
    parents: Callable[[set[str]], Iterable[_ChunkContext]],
) -> dict[str, _ChunkContext]:
    hierarchy = {
        candidate.chunk_id: _ChunkContext(
            chunk_id=candidate.chunk_id,
            content=candidate.content,
            granularity=candidate.granularity,
            parent_chunk_id=candidate.parent_chunk_id,
        )
        for candidate in candidates
    }
    frontier = {
        candidate.parent_chunk_id
        for candidate in candidates
        if candidate.parent_chunk_id is not None
    }
    while pending := frontier.difference(hierarchy):
        rows = {row.chunk_id: row for row in parents(pending)}
        missing = pending.difference(rows)
        if missing:
            raise IndexIntegrityError(f"分层 chunk 的 parent_chunk_id 不存在：{sorted(missing)}")
        hierarchy.update(rows)
        frontier = {row.parent_chunk_id for row in rows.values() if row.parent_chunk_id is not None}
    return hierarchy


def _source_path(original: str, library: str | None, uri: str | None) -> dict[str, str | None]:
    return {
        "relative_path": library or original,
        "original_path": original,
        "source_path": library,
        "source_uri": uri,
    }


def _load_source_paths(self, source_ids: set[str]) -> dict[str, dict[str, str | None]]:
    if not source_ids:
        return {}
    placeholders = ",".join("?" for _ in source_ids)
    connection = connect_sources(self.paths)
    try:
        rows = connection.execute(
            f"""
            SELECT source_id, original_path, library_path, source_uri
            FROM sources
            WHERE source_id IN ({placeholders})
            """,
            tuple(source_ids),
        ).fetchall()
    finally:
        connection.close()
    paths = {
        row["source_id"]: _source_path(row["original_path"], row["library_path"], row["source_uri"])
        for row in rows
    }
    missing_source_ids = source_ids.difference(paths)
    if missing_source_ids:
        raise IndexIntegrityError(
            f"chunk 对应的 source_id 在 sources.db 中不存在：{sorted(missing_source_ids)}"
        )
    return paths
