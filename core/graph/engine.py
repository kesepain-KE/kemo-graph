from __future__ import annotations
from collections import Counter
from itertools import islice
from collections.abc import Callable, Iterable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3
from typing import Any
from core.settings import AppConfig
from core.settings import load_config
from core.storage import DatabasePaths
from core.storage.contracts.repository import Pin, UnitOfWork
from core.storage import connect_graph
from core.storage.current_graph import connect_current_graph
from core.storage import initialize_databases
from core.graph.entity import Entity, extract
from core.documents import QueryPlan, plan_query
from core.observability import step_status
from core.graph.matching import (
    _CONTAINS_MATCH_SCORE, _MAX_SUMMARY_FALLBACK_NODES, _SUMMARY_CONTAINS_MATCH_SCORE,
    _entities_from_query_plan, _entity_keys, _format_path, _read_neighbor_window,
    _indexed_nodes, _load_node_keywords, _matched_node_to_dict, _node_match_score,
    _validate_depth_and_direction, _validate_query_parameters, _validity_expression,
)
from core.graph.models import GraphExpansion, _MatchedNode, _TraversalState
from core.graph.errors import GraphQueryError
from core.graph.recall import candidate_rows
from core.graph.repository import GraphRead, RepositoryRows
from core.rag.repository import query_snapshot, verify_query
from core.settings.schema import EntityExtractionConfig

EntityExtractor = Callable[[list[str]], list[Entity]]

class GraphEngine:
    """执行实体抽取、节点匹配、关系扩展和群总结查询。"""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        *,
        settings: AppConfig | None = None,
        entity_extractor: EntityExtractor | None = None,
        factory: UnitOfWork | None = None,
    ) -> None:
        self.settings = settings or load_config()
        self._factory = factory
        if factory is None:
            self.paths: DatabasePaths = initialize_databases(data_dir, self.settings)
        self._entity_extractor = entity_extractor or (
            lambda chunks: extract(chunks, settings=self.settings)
        )

    @contextmanager
    def _read(self, *, pin: Pin | None = None, deadline: float | None = None) -> Iterator[GraphRead]:
        factory = self._factory
        if factory is None:
            with closing(connect_current_graph(self.paths, connect=connect_graph)) as connection:
                yield connection
            return
        with query_snapshot(factory, pin, deadline) as read:
            pin = pin or read.pin
            yield RepositoryRows(read.graph)
        verify_query(factory, pin, deadline)

    def query(
        self,
        query: str,
        *,
        depth: int = 3,
        direction: str = "both",
        confidence: float | None = None,
        query_plan: QueryPlan | None = None,
        vector_candidates: Callable[[], Iterable[str]] | None = None,
        pin: Pin | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """执行完整图谱查询并返回文档约定结构。"""

        effective_confidence = (
            confidence
            if confidence is not None
            else self.settings.default_confidence
        )
        _validate_query_parameters(
            query,
            depth,
            direction,
            effective_confidence,
            self.settings.max_query_depth,
        )
        active_plan = query_plan or plan_query(query, settings=self.settings)
        step_status("graph", "running")
        if active_plan.mode == "off":
            entities = self._entity_extractor([active_plan.original])
        else:
            entities = _entities_from_query_plan(active_plan)

        # Wait for semantic hits before opening the projection's read transaction.
        vector_ids = ()
        if vector_candidates:
            vector_ids = tuple(islice(vector_candidates(), self.settings.entity_extraction.candidate_l3))
        with self._read(pin=pin, deadline=deadline) as connection:
            matched = self._match(
                connection, entities, float(effective_confidence), raw_query=active_plan.original,
                vector_ids=vector_ids,
            )
            state = self._new_traversal()
            hits = []
            for item in matched:
                if len(hits) >= state.budget.start_nodes:
                    state.truncate("start_nodes")
                    break
                if not state.remaining(1):
                    break
                node = item.node
                if not state.charge(node.keyword, node.summary, *node.aliases, *node.tags):
                    break
                state.keywords[node.node_id] = node.keyword
                hits.append(_matched_node_to_dict(item))
            self._expand(connection, state, depth, direction, query)
            groups = self._groups(connection, set(state.keywords), state=state)

        step_status("graph", "completed")
        return {
            "query": query,
            "hit_nodes": hits,
            "expanded_nodes": state.expanded,
            "edges": list(state.edges.values()),
            "relations": state.relations,
            "paths": state.paths,
            **state.stats(),
            "groups": groups,
        }

    def match_nodes(
        self,
        entities: list[Entity],
        confidence_threshold: float | None = None,
    ) -> list[dict[str, Any]]:
        """单独执行节点匹配，供测试和上层复用。"""

        threshold = (
            confidence_threshold
            if confidence_threshold is not None
            else self.settings.default_confidence
        )
        if not isinstance(threshold, (int, float)) or isinstance(threshold, bool):
            raise GraphQueryError("confidence_threshold 必须是数字")
        if not 0.0 <= float(threshold) <= 1.0:
            raise GraphQueryError("confidence_threshold 必须在 0 到 1 之间")
        with self._read() as connection:
            matched = self._match(connection, entities, float(threshold))
        return [_matched_node_to_dict(item) for item in matched]

    def expand_from_nodes(
        self,
        start_nodes: list[str],
        *,
        depth: int,
        direction: str = "both",
    ) -> GraphExpansion:
        """从给定节点执行 BFS，返回可二元解包的结果及其 .stats。"""

        _validate_depth_and_direction(
            depth, direction, self.settings.max_query_depth
        )
        with self._read() as connection:
            state = self._new_traversal()
            seeds: dict[str, None] = {}
            for node_id in start_nodes:
                if node_id in seeds:
                    continue
                if len(seeds) >= state.budget.max_nodes:
                    state.truncate("max_nodes")
                    break
                if len(seeds) >= state.budget.start_nodes:
                    state.truncate("start_nodes")
                    break
                seeds[node_id] = None
            keywords = _load_node_keywords(connection, set(seeds))
            state.keywords = {key: keywords[key] for key in seeds}
            self._expand(connection, state, depth, direction)
            return GraphExpansion(state.expanded, list(state.edges.values()), state.stats())

    def get_groups(self, node_ids: Iterable[str]) -> list[dict[str, Any]]:
        members = set(node_ids)
        with self._read() as connection:
            return self._groups(connection, members)

    def _match_nodes(
        self,
        connection: sqlite3.Connection,
        entities: list[Entity],
        threshold: float,
        *,
        raw_query: str | None = None,
        vector_ids: Iterable[str] = (),
    ) -> list[_MatchedNode]:
        return self._match(connection, entities, threshold, raw_query=raw_query, vector_ids=vector_ids)

    def _match(
        self,
        connection: GraphRead,
        entities: list[Entity],
        threshold: float,
        *,
        raw_query: str | None = None,
        vector_ids: Iterable[str] = (),
    ) -> list[_MatchedNode]:
        if any(not isinstance(entity, Entity) for entity in entities):
            raise GraphQueryError("实体抽取器必须返回 Entity 列表")
        if any(not 0.0 <= entity.confidence <= 1.0 for entity in entities):
            raise GraphQueryError("Entity.confidence 必须在 0 到 1 之间")
        keys = [_entity_keys(entity) for entity in entities]
        settings = getattr(self, "settings", None)
        limits = settings.entity_extraction if settings else EntityExtractionConfig()
        if settings and limits.candidate_l4 > settings.graph_traversal.budget.max_nodes:
            limits = limits.model_copy(update={"candidate_l4": settings.graph_traversal.budget.max_nodes})
        # Resolve optional semantic work before taking a SQLite read lock.
        vector_ids = tuple(islice(vector_ids, limits.candidate_l3))
        # Candidate probes and payload fetches must observe one snapshot.
        own_snapshot = not isinstance(connection, RepositoryRows) and not connection.in_transaction
        if own_snapshot:
            connection.execute("BEGIN")
        try:
            rows = candidate_rows(
                connection, keys, raw_query, limits, vector_ids, include_zero=threshold == 0,
            )
        finally:
            if own_snapshot:
                connection.rollback()
        indexed, matcher = _indexed_nodes(rows)
        best_by_node: dict[str, _MatchedNode] = {}
        for entity, entity_keys in zip(entities, keys, strict=True):
            fuzzy_cutoff = min(_CONTAINS_MATCH_SCORE, threshold / entity.confidence if entity.confidence else 1.0)
            candidate_ids = set(matcher.match_terms(entity_keys.terms))
            # Fuzzy hits can also be strong; literal candidates alone are insufficient.
            candidate_ids.update(matcher.fuzzy_candidates(entity_keys.terms, cutoff=_CONTAINS_MATCH_SCORE))
            scores = {
                node_id: _node_match_score(entity_keys, indexed[node_id][1], fuzzy_cutoff=fuzzy_cutoff)
                for node_id in candidate_ids
            }
            has_strong_match = any(score >= _CONTAINS_MATCH_SCORE for score in scores.values())
            if has_strong_match:
                scored_nodes = [(indexed[node_id][0], score) for node_id, score in scores.items()]
            else:
                # Preserve descriptive fallback and its existing global 20-node cap.
                scored_nodes = [
                    (node, scores[node.node_id] if node.node_id in scores else
                     _node_match_score(entity_keys, keys, fuzzy_cutoff=fuzzy_cutoff))
                    for node, keys in indexed.values()
                ]

            if has_strong_match:
                # If the query already names a canonical keyword/alias (or a
                # containing keyword), descriptive summaries should not turn
                # every node mentioning that common word into an anchor.
                scored_nodes = [
                    (node, score)
                    for node, score in scored_nodes
                    if score >= _CONTAINS_MATCH_SCORE
                ]
            else:
                summary_fallback = [
                    (node, score)
                    for node, score in scored_nodes
                    if score == _SUMMARY_CONTAINS_MATCH_SCORE
                ]
                if len(summary_fallback) > _MAX_SUMMARY_FALLBACK_NODES:
                    summary_fallback.sort(
                        key=lambda item: (
                            -item[0].ref_count,
                            -item[0].weight,
                            item[0].keyword,
                            item[0].node_id,
                        )
                    )
                    allowed = {
                        node.node_id
                        for node, _ in summary_fallback[:_MAX_SUMMARY_FALLBACK_NODES]
                    }
                    scored_nodes = [
                        (node, score)
                        for node, score in scored_nodes
                        if score != _SUMMARY_CONTAINS_MATCH_SCORE
                        or node.node_id in allowed
                    ]

            for node, lexical_score in scored_nodes:
                # Exact/alias/contains evidence comes from the database itself;
                # do not let an LLM's conservative confidence discard a strong
                # keyword/alias/contains hit.  Confidence still gates summary
                # and fuzzy-only matches.
                match_score = (
                    lexical_score
                    if lexical_score >= _CONTAINS_MATCH_SCORE
                    else lexical_score * entity.confidence
                )
                if match_score < threshold:
                    continue
                previous = best_by_node.get(node.node_id)
                if previous is None or match_score > previous.match_score:
                    best_by_node[node.node_id] = _MatchedNode(
                        node=node,
                        match_score=match_score,
                    )
        if raw_query:
            raw_keys = _entity_keys(Entity(raw_query, "concept", raw_query, [], 1.0))
            for node_id in matcher.match_terms([raw_query], include_containing=False):
                node, keys = indexed[node_id]
                score = _node_match_score(raw_keys, keys)
                previous = best_by_node.get(node_id)
                if score >= threshold and (previous is None or score > previous.match_score):
                    best_by_node[node_id] = _MatchedNode(node, score)
        return sorted(
            best_by_node.values(),
            key=lambda item: (-item.match_score, item.node.keyword, item.node.node_id),
        )

    def _new_traversal(self) -> _TraversalState:
        config = self.settings.graph_traversal
        budget = config.budget
        return _TraversalState(
            budget.model_copy(update={"max_paths": min(budget.max_paths, self.settings.graph_path_limit)}),
            config.profile,
        )

    def _expand_graph(
        self,
        connection: sqlite3.Connection,
        state: _TraversalState,
        depth: int,
        direction: str,
        query: str = "",
    ) -> None:
        return self._expand(connection, state, depth, direction, query)

    def _expand(
        self,
        connection: GraphRead,
        state: _TraversalState,
        depth: int,
        direction: str,
        query: str = "",
    ) -> None:
        state.requested_depth = depth
        if not state.keywords or "context_tokens" in state.reasons:
            return
        frontier = {
            node_id: {"node_ids": [node_id], "edges": [], "directions": []}
            for node_id in state.keywords
        }
        degree: Counter[str] = Counter()
        validity = None if isinstance(connection, RepositoryRows) else _validity_expression(connection)
        for hop in range(1, min(depth, state.budget.max_depth) + 1):
            next_frontier = {}
            for node_id, parent in frontier.items():
                limit = state.remaining(hop)
                if not limit:
                    return
                batch, examined = _read_neighbor_window(
                    connection, node_id, direction, limit=limit, query=query,
                    degree=degree, validity=validity,
                )
                # 重复边也消耗读取预算；不以额外探测行判断是否还有下一页。
                state.candidate_edges += examined
                # 满窗仅表示无法证明完整；即使恰好用尽也不越过预算探测下一行。
                if examined == limit:
                    state.neighbor_window_full = True
                if examined == state.budget.per_node:
                    state.truncate("per_node")
                for node, edge, side in batch:
                    if edge["edge_id"] in state.edges:
                        continue
                    source, target = state.keywords[node_id], node.keyword
                    if side == "backward":
                        source, target = target, source
                    text = f"{source}->[{edge['relation']}]->{target}"
                    if node.node_id not in state.keywords:
                        trace = {
                            "node_ids": [*parent["node_ids"], node.node_id],
                            "edges": [*parent["edges"], edge],
                            "directions": [*parent["directions"], side],
                        }
                        state.keywords[node.node_id] = node.keyword
                        path = _format_path(trace, state.keywords) if hop > 1 else None
                        if not state.charge(node.keyword, node.summary, text, path["text"] if path else ""):
                            state.keywords.pop(node.node_id)
                            return
                        next_frontier[node.node_id] = trace
                        if path:
                            state.paths.append(path)
                        state.expanded.append({
                            "node_id": node.node_id, "keyword": node.keyword,
                            "summary": node.summary, "weight": node.weight,
                            "ref_count": node.ref_count, "depth": hop, "direction": side,
                        })
                    elif not state.charge(text):
                        return
                    state.edges[edge["edge_id"]] = edge
                    state.relations.append({"text": text, **edge})
                if not state.remaining(hop):
                    return
                if examined == limit < state.budget.per_node:
                    # 重复边可能挤占剩余节点/路径窗口，即便本批没有耗尽输出额度。
                    state.truncate("candidate_window")
            frontier = next_frontier
            if not frontier:
                return
        if depth > state.budget.max_depth:
            state.truncate("max_depth")

    def _get_groups(
        self,
        connection: sqlite3.Connection,
        node_ids: set[str],
        *,
        state: _TraversalState | None = None,
    ) -> list[dict[str, Any]]:
        return self._groups(connection, node_ids, state=state)

    def _groups(
        self,
        connection: GraphRead,
        node_ids: set[str],
        *,
        state: _TraversalState | None = None,
    ) -> list[dict[str, Any]]:
        if state and "context_tokens" in state.reasons:
            return []
        if not node_ids:
            return []
        if isinstance(connection, RepositoryRows):
            rows = connection.groups(sorted(node_ids))
        else:
            placeholders = ",".join("?" for _ in node_ids)
            rows = connection.execute(
                f"""
                SELECT DISTINCT g.group_id, g.summary, g.node_count, g.edge_count
                FROM group_nodes gn
                JOIN groups g ON g.group_id = gn.group_id
                WHERE gn.node_id IN ({placeholders})
                ORDER BY g.group_id
                """,
                tuple(sorted(node_ids)),
            )
        groups = []
        for row in rows:
            if state and not state.charge(row["summary"] or row["group_id"]):
                break
            groups.append({
                "group_id": row["group_id"],
                "summary": row["summary"],
                "node_count": int(row["node_count"] or 0),
                "edge_count": int(row["edge_count"] or 0),
            })
        return groups
