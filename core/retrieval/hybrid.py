from __future__ import annotations
from contextlib import closing, contextmanager
from concurrent.futures import FIRST_EXCEPTION, TimeoutError as FuturesTimeoutError, wait
from inspect import getattr_static
from threading import BoundedSemaphore
from time import monotonic
from pathlib import Path
from typing import Any
from core.settings import AppConfig
from core.settings import load_config
from core.storage import connect_rag
from core.storage.connections import rag_evidence_columns
from core.storage.contracts.repository import Pin, ProjectionPending
from core.storage.current_graph import _instant, anchor_scope, filter_candidates, retrieval_instant
from core.storage.schema import DIRECT_LINK_SQL
from core.graph import GraphEngine
from core.rag import IndexIntegrityError, RAGEngine
from core.rag.repository import QueryFactory, query_slots, query_snapshot, verify_query
from core.retrieval.execution import HYBRID_POOL, query_capacity

class HybridConfigurationError(RuntimeError):
    """Graph 与 RAG 引擎不属于同一知识库。"""


def _result_with_timeout(future, timeout):
    try:
        return future.result(timeout=timeout)
    except FuturesTimeoutError:
        # Python 3.11+ aliases concurrent.futures.TimeoutError to the built-in
        # class; keep a worker-raised TimeoutError unchanged while normalizing
        # only the Future.result deadline expiration.
        if future.done():
            worker_error = future.exception()
            if worker_error is not None and isinstance(worker_error, TimeoutError):
                raise
        raise TimeoutError("混合检索超时") from None


class HybridEngine:
    """并行召回候选与有限图节点，只增强交集内的候选。"""

    _factory: QueryFactory | None = None

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        settings: AppConfig | None = None,
        graph_engine: GraphEngine | None = None,
        rag_engine: RAGEngine | None = None,
        factory: QueryFactory | None = None,
    ) -> None:
        self.settings = (
            settings
            or (graph_engine.settings if graph_engine is not None else None)
            or (rag_engine.settings if rag_engine is not None else None)
            or load_config()
        )
        supplied = [getattr_static(engine, "_factory", None)
                    for engine in (graph_engine, rag_engine) if engine is not None]
        if factory is None and supplied:
            factory = supplied[0]
        if any(bound is not factory for bound in supplied):
            raise HybridConfigurationError("GraphEngine 与 RAGEngine 必须使用同一个 Factory，禁止混用 SQLite")
        self._factory = factory
        self._slots = None
        if factory is not None:
            self.graph_engine = graph_engine or GraphEngine(settings=self.settings, factory=factory)
            self.rag_engine = rag_engine or RAGEngine(settings=self.settings, factory=factory)
            # Heavy 的单连接池仅允许一个排队者，第三个并发存储调用会直接被拒绝。
            if self.settings.storage.backend == "postgresql" and self.settings.storage.pool_size == 1:
                self._slots = BoundedSemaphore(2)
            return
        selected_data_dir = _select_data_dir(data_dir, graph_engine, rag_engine)
        self.graph_engine = graph_engine or GraphEngine(
            selected_data_dir,
            settings=self.settings,
        )
        self.rag_engine = rag_engine or RAGEngine(
            selected_data_dir,
            settings=self.settings,
        )
        if self.graph_engine.paths.data_dir != self.rag_engine.paths.data_dir:
            raise HybridConfigurationError(
                "GraphEngine 与 RAGEngine 必须使用同一个知识库目录"
            )

    def query(
        self,
        query: str,
        *,
        graph_depth: int = 3,
        rag_top_k: int | None = None,
        graph_confidence: float | None = None,
        rag_threshold: float | None = None,
        direction: str = "both",
    ) -> dict[str, Any]:
        """执行图谱锚定 RAG，并补充实体与群组两路语义结果。"""

        deadline = monotonic() + self.settings.hybrid_timeout_seconds
        with (query_capacity(self.settings, deadline) as lease, retrieval_instant(),
              query_slots(self._slots, min(deadline, lease.deadline))):
            deadline = min(deadline, lease.deadline)
            submitted = []
            factory = self._factory
            pinned = {}
            if factory is not None:
                with query_snapshot(factory, None, deadline, at=_instant.get()) as read:
                    pin = read.pin
                pinned = dict(pin=pin, deadline=deadline)

            def remaining() -> float:
                return max(0.0, deadline - monotonic())

            def submit(fn, **kwargs):
                if not remaining():
                    raise TimeoutError("混合检索超时")
                future = HYBRID_POOL.submit(fn, query, **kwargs)
                submitted.append(future)
                lease.children.append(future)
                return future

            try:
                prepared = _result_with_timeout(
                    submit(self.rag_engine.prepare_query), remaining())
                # 只等待先提交的任务：实体 → 图 → 候选加权，共用同一截止时间。
                def search_entities(text):
                    hits = self.rag_engine.search_entities(text, prepared_query=prepared, **pinned)
                    if factory is not None:
                        return self._visible(hits, "node_id", **pinned)
                    return filter_candidates(self.graph_engine.paths, hits, [])[0]

                def search_communities(text):
                    hits = self.rag_engine.search_communities(text, prepared_query=prepared, **pinned)
                    if factory is not None:
                        return self._visible(hits, "group_id", **pinned)
                    return filter_candidates(self.graph_engine.paths, [], hits)[1]

                entities = submit(search_entities)

                def vector_candidates():
                    for hit in _result_with_timeout(entities, remaining()):
                        yield hit["node_id"]

                graph = submit(
                    self.graph_engine.query, depth=graph_depth, direction=direction,
                    confidence=graph_confidence, query_plan=prepared.plan,
                    vector_candidates=vector_candidates if self.settings.entity_extraction.candidate_l3 else None,
                    **pinned,
                )

                def weights(candidates: set[str]) -> dict[str, float]:
                    result = _result_with_timeout(graph, remaining())
                    nodes = {
                        node["node_id"]
                        for field in ("hit_nodes", "expanded_nodes")
                        for node in result[field]
                    }
                    anchors = self._candidate_anchors(candidates, nodes, **pinned)
                    delta = self.settings.hybrid_enhancement_factor - 1.0
                    return {
                        chunk_id: 1.0 + delta * weight
                        for chunk_id, weight in anchors.items()
                    }

                futures = {
                    "graph": graph,
                    "rag": submit(
                        self.rag_engine.query, top_k=rag_top_k, threshold=rag_threshold,
                        score_multipliers=weights, prepared_query=prepared, **pinned,
                    ),
                    "entities": entities,
                    "communities": submit(search_communities),
                }
                done, pending = wait(futures.values(), timeout=remaining(), return_when=FIRST_EXCEPTION)
                # 单库混合结果必须完整才可缓存；保留原始异常类别供上层隔离。
                for future in futures.values():
                    if future in done:
                        future.result()
                if pending:
                    names = ", ".join(key for key, value in futures.items() if value in pending)
                    raise TimeoutError(f"混合检索超时：{names}")
                if factory is not None:
                    # 最早完成的辅助空间也要在交付前复核；不是跨存储原子事务。
                    with query_snapshot(factory, pin, deadline) as read:
                        states = read.rag.spaces()
                        if any(state.pending or state.state != "ready" for state in states):
                            raise ProjectionPending("混合检索向量投影尚未就绪")
                        spaces = tuple(state.space for state in states)
                    verify_query(factory, pin, deadline, spaces)
                    if not remaining():
                        raise TimeoutError("混合检索超时")
                return {key: future.result() for key, future in futures.items()}
            finally:
                for future in submitted:
                    future.cancel()

    def _visible(self, hits: list, key: str, *, pin: Pin, deadline: float) -> list:
        if not hits:
            return hits
        ids = tuple(dict.fromkeys(hit[key] for hit in hits))
        with query_snapshot(self._factory, pin, deadline) as read:
            view = read.graph.visible(ids, ()) if key == "node_id" else read.graph.visible((), ids)
        if view.missing_nodes or view.missing_groups:
            missing = [*view.missing_nodes, *view.missing_groups]
            raise IndexIntegrityError(f"辅助向量引用了不存在的图谱对象：{missing}")
        visible = set(view.nodes if key == "node_id" else view.groups)
        return [hit for hit in hits if hit[key] in visible]

    def _candidate_anchors(self, candidates: set[str], nodes: set[str], *,
                           pin: Pin | None = None, deadline: float | None = None) -> dict[str, float]:
        if not candidates or not nodes:
            return {}
        chunk_ids, node_ids = sorted(candidates), sorted(nodes)
        if self._factory is not None:
            with query_snapshot(self._factory, pin, deadline) as read:
                anchors = read.rag.anchors(chunk_ids, node_ids)
                hits = {key: weight for key, weight in anchors.items() if key in candidates}
            if pin is None:
                verify_query(self._factory, read.pin, deadline)
            return hits
        hits = {}
        with _anchor_query(self.rag_engine.paths) as (db, scope):
            if scope is None:
                return {}
            # 每条 SQL 总计最多 400 个参数。同批 direct 优先，跨批只保留最大值。
            for start in range(0, len(chunk_ids), 200):
                batch = chunk_ids[start:start + 200]
                for offset in range(0, len(node_ids), 200):
                    subset = node_ids[offset:offset + 200]
                    values = ",".join("(?)" for _ in batch)
                    wanted = ",".join("(?)" for _ in subset)
                    rows = db.execute(f"""
                        WITH candidates(id) AS (VALUES {values}), wanted(id) AS (VALUES {wanted})
                        SELECT c.chunk_id, CASE
                            WHEN EXISTS (
                                SELECT 1 FROM chunk_nodes cn
                                WHERE cn.chunk_id=c.chunk_id AND {DIRECT_LINK_SQL}
                                  AND cn.node_id IN (SELECT id FROM wanted){scope}
                            ) THEN 1.0
                            WHEN c.section_id IS NOT NULL AND EXISTS (
                                -- 跨章切片本身无章节，具体证据仍有章节；分两次索引定位。
                                SELECT 1 FROM (SELECT c.section_id AS id UNION ALL SELECT NULL) scope
                                CROSS JOIN chunks peer CROSS JOIN chunk_nodes cn
                                WHERE peer.source_id=c.source_id AND peer.content_hash=c.content_hash
                                  AND peer.section_id IS scope.id
                                  AND cn.chunk_id=peer.chunk_id AND cn.section_id=c.section_id
                                  AND {DIRECT_LINK_SQL} AND cn.node_id IN (SELECT id FROM wanted){scope}
                            ) THEN 0.5
                        END
                        FROM candidates CROSS JOIN chunks c WHERE c.chunk_id=candidates.id
                    """, (*batch, *subset))
                    for chunk_id, weight in rows:
                        if weight is not None:
                            hits[chunk_id] = max(hits.get(chunk_id, 0.0), weight)
                    batch = [key for key in batch if hits.get(key) != 1.0]
                    if not batch:
                        break
        return hits

    def get_anchored_chunk_ids(self, node_ids: set[str]) -> set[str]:
        """兼容显式全量锚点请求；混合查询只调用候选交集入口。"""
        return set(self._anchor_weights(node_ids))

    def _anchor_weights(self, node_ids: set[str]) -> dict[str, float]:
        if not node_ids:
            return {}
        ids = sorted(node_ids)
        hits = {}
        if self._factory is not None:
            with self._factory.snapshot() as read:
                for boost in read.rag.all_anchors(ids):
                    hits[boost.chunk_id] = max(hits.get(boost.chunk_id, 0.0), boost.weight)
            self._factory.verify(read.pin)
            return hits
        with _anchor_query(self.rag_engine.paths) as (db, scope):
            if scope is None:
                return {}
            for start in range(0, len(ids), 400):
                batch = ids[start:start + 400]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(f"""
                    WITH direct AS (
                        SELECT cn.chunk_id, cn.section_id, c.source_id, c.content_hash
                        FROM chunk_nodes cn JOIN chunks c USING(chunk_id)
                        WHERE cn.node_id IN ({placeholders}) AND {DIRECT_LINK_SQL}{scope}
                    ), sections AS (
                        SELECT DISTINCT source_id, content_hash, section_id
                        FROM direct WHERE section_id IS NOT NULL
                    )
                    SELECT chunk_id, 1.0 FROM direct
                    UNION ALL
                    SELECT c.chunk_id, 0.5 FROM sections s
                    JOIN chunks c USING(source_id, content_hash, section_id)
                """, batch)
                for chunk_id, weight in rows:
                    hits[chunk_id] = max(hits.get(chunk_id, 0.0), weight)
        return hits


@contextmanager
def _anchor_query(paths):
    with closing(connect_rag(paths)) as db:
        db.execute("BEGIN")
        if not _has_evidence(db) or not paths.graph_db.is_file():
            yield db, None
            return
        with anchor_scope(paths, db) as scope:
            yield db, scope


def _has_evidence(db) -> bool:
    chunks, links = rag_evidence_columns(db)
    required = {"section_id", "evidence_type", "weight", "char_start", "char_end", "evidence_text"}
    return {"section_id", "content_hash"} <= chunks and required <= links


def _select_data_dir(
    data_dir: Path | str | None,
    graph_engine: GraphEngine | None,
    rag_engine: RAGEngine | None,
) -> Path | str | None:
    requested = Path(data_dir).expanduser().resolve() if data_dir is not None else None
    supplied_paths = [
        engine.paths.data_dir
        for engine in (graph_engine, rag_engine)
        if engine is not None
    ]
    if requested is not None and any(path != requested for path in supplied_paths):
        raise HybridConfigurationError(
            "data_dir 与传入的 GraphEngine/RAGEngine 知识库目录不一致"
        )
    if len(set(supplied_paths)) > 1:
        raise HybridConfigurationError(
            "传入的 GraphEngine 与 RAGEngine 知识库目录不一致"
        )
    return requested or (supplied_paths[0] if supplied_paths else None)
