"""把快照内的 GraphRepository 读取结果转换为图查询使用的行。"""
from __future__ import annotations

from collections.abc import Iterator
import sqlite3

from core.storage.contracts.repository import GraphRepository, Ids, Node, Side, StorageError, Window


class RepositoryRows:
    def __init__(self, graph: GraphRepository):
        self.graph = graph

    def indexed(self) -> bool:
        probe = getattr(self.graph, "_candidate_indexed", None)
        return probe is None or probe()

    def exact(self, terms, limit: int):
        hits = {term: [] for term in terms}
        for row in self.graph.exact(tuple(terms), limit):
            hits[row.normalized_term].append(row.node_id)
        return hits.values()

    def prefix(self, term: str, limit: int) -> Iterator[str]:
        return (row.node_id for row in self.graph.prefix(term, limit))

    def postings(self, gram: str, descriptive: bool, limit: int) -> Ids:
        return self.graph.postings(gram, descriptive, limit)

    def pending(self, limit: int) -> Ids:
        return self.graph.pending(limit)

    def head(self, limit: int) -> Iterator[str]:
        head = getattr(self.graph, "_candidate_head", None)
        if head is not None:
            yield from head(limit)
            return
        # 纯 B0 仅在整个集合都能装入窗口时可以忽略位置，不能静默改成按 ID 截断。
        offset = 0
        while offset < limit:
            page = self.graph.page_nodes(Window(limit=min(100, limit - offset), offset=offset),
                                         order="id", view="raw")
            yield from (row.node_id for row in page.items)
            if not page.more:
                return
            if not page.items:
                break
            offset += len(page.items)
        raise StorageError("补候选需要支持原始位置读取的图仓库")

    def nodes(self, ids: Ids) -> tuple[Node, ...]:
        rows = self.graph.nodes(ids, view="current")
        return tuple(sorted(rows, key=lambda row: (row.keyword, row.node_id)))

    def groups(self, members: Ids) -> Iterator[dict]:
        # 两个仓库均按 group_id 流式返回；上下文预算用完即可停止读取。
        for group in self.graph.groups(ids=None, members=members, view="current"):
            yield vars(group)

    def window(self, anchor: str, side: Side, limit: int, after: str | None):
        page = self.graph.window(anchor, side, limit, after)
        rows = [
            ({**vars(item.node), "edge_id": item.edge.edge_id,
              "source_node_id": item.edge.source_node_id, "target_node_id": item.edge.target_node_id,
              "relation": item.edge.relation, "edge_weight": item.edge.weight,
              "support_count": item.edge.support_count, "is_current": item.current}, item.side)
            for item in page.items
        ]
        return rows, page.examined, page.after


GraphRead = sqlite3.Connection | RepositoryRows
