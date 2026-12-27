"""Heavy 群摘要：离线连通分量、事务外模型调用和整批 CAS 写回。"""
from __future__ import annotations

from array import array
from collections import defaultdict
from uuid import uuid4

# service.context.chat 同样来自 provider.engine；维护层不能反向依赖 service。
from provider import engine as runtime

from core.common import now_iso
from core.common.batching import batched
from core.maintenance.control import Cancelled
from core.maintenance.heavy_graph import GraphBudget, invalidate_groups, raw_rows
from core.storage.contracts.repository import Group, RevisionChanged, StorageError
from core.storage.heavy_repository.maintenance_receipts import report


class _Components:
    """只存一份节点 ID，邻接表和并查集使用整数下标。"""

    def __init__(self):
        self.ids = []
        self.index = {}
        self.parent = array("I")
        self.size = array("I")

    def add(self, node_id):
        index = len(self.ids)
        self.index[node_id] = index
        self.ids.append(node_id)
        self.parent.append(index)
        self.size.append(1)

    def find(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, edge):
        a = self.find(self.index[edge.source_node_id])
        b = self.find(self.index[edge.target_node_id])
        if a == b:
            return
        if self.size[a] < self.size[b]:
            a, b = b, a
        self.parent[b] = a
        self.size[a] += self.size[b]


def _has_depth_three(adjacency, members, budget):
    # 连通分量内，存在起点两跳未覆盖全体，等价于 Lite 的 BFS 能到达第三层。
    # 不能只找三条边的简单路径（如四环）；存在全邻接点时直径至多为 2。
    count = len(members)
    # 先排除星形等大分量；边可有多个关系，度数不能直接当作不同邻居数。
    for i, start in enumerate(members):
        if i % 1024 == 0:
            budget.check()
        if len(adjacency[start]) >= count - 1 and len({start, *adjacency[start]}) == count:
            return False
    for start in members:
        budget.check()
        reached = {start, *adjacency[start]}
        for i, neighbor in enumerate(adjacency[start]):
            if i % 1024 == 0:
                budget.check()
            reached.update(adjacency[neighbor])
            if len(reached) == count:
                break
        else:
            return True
    return False


def _qualified(factory, rev, budget, limit):
    graph = _Components()
    for node in raw_rows(factory, rev, budget, limit):
        graph.add(node.node_id)
    for edge in raw_rows(factory, rev, budget, limit, edges=True):
        graph.union(edge)

    members = defaultdict(list)
    total = 0
    for index in range(len(graph.ids)):
        if index % 1024 == 0:
            budget.check()
        root = graph.find(index)
        if index == root:
            total += 1
        if graph.size[root] >= 3:
            members[root].append(index)
    if not members:
        return total, []

    adjacency = {}
    counts = defaultdict(int)
    samples = defaultdict(list)
    for edge in raw_rows(factory, rev, budget, limit, edges=True):
        left, right = graph.index[edge.source_node_id], graph.index[edge.target_node_id]
        root = graph.find(left)
        if root not in members or graph.find(right) != root:
            continue
        for src, dst in ((left, right), (right, left)):
            if src not in adjacency:
                adjacency[src] = array("I")
            adjacency[src].append(dst)
        counts[root] += 1
        # page_edges 按 edge_id 升序。计数保留全部关系，只有前 30 条需要保留 DTO。
        if counts[root] <= 30:
            samples[root].append(edge)

    qualified = []
    for root, indexes in members.items():
        if _has_depth_three(adjacency, indexes, budget):
            ids = tuple(sorted(graph.ids[i] for i in indexes))
            qualified.append((ids, counts[root], samples[root]))
    return total, qualified


def _component_prompt(factory, rev, budget, members, edge_count, edges):
    wanted = set(members[:20])
    for edge in edges:
        wanted.update((edge.source_node_id, edge.target_node_id))
    with factory.snapshot(expected=rev, deadline=budget.deadline) as read:
        rows = {node.node_id: node for node in read.graph.nodes(sorted(wanted), "raw")}
    nodes_info = [f"- {rows[i].keyword}: {rows[i].summary}" for i in members[:20]]
    edges_info = [
        f"- {rows[e.source_node_id].keyword} -[{e.relation}]-> {rows[e.target_node_id].keyword}"
        for e in edges
    ]
    system = (
        "你是知识图谱群组总结助手。根据给出的节点摘要和关系，"
        "用 2~3 句话总结该群组的核心主题和关键关系。"
        "要求：简洁、专业，只输出一段中文总结，不要额外解释。"
    )
    user = (
        f"节点（{len(members)} 个）：\n" + "\n".join(nodes_info)
        + f"\n\n关系（{edge_count} 条）：\n" + "\n".join(edges_info)
        + "\n\n请为该群组生成一段总结。"
    )
    return system, user


def summarize_groups(factory, ctx, rev, budget, *, refresh_page, cancel=None):
    settings = ctx.settings
    limit = settings.maintenance.batch_documents
    budget = GraphBudget(budget, cancel)
    components, qualified = _qualified(factory, rev, budget, limit)
    summaries = []
    for members, count, edges in qualified:
        budget.check()
        system, user = _component_prompt(factory, rev, budget, members, count, edges)
        budget.check()
        summary = runtime.chat(system, user, settings=settings).strip()
        budget.check()
        if not summary:
            raise StorageError("群摘要返回空文本")
        summaries.append((members, count, summary))

    # 即使新结果为空也必须撤下不再合格的旧群。
    budget.check()
    now = now_iso()
    new_ids = []
    with factory.write(frozenset({"graph", "rag"}), expected=rev, deadline=budget.deadline) as tx:
        invalidate_groups(tx)
        for members, count, summary in summaries:
            budget.check()
            group = Group(group_id=str(uuid4()), summary=summary, node_count=len(members),
                          edge_count=count, created_at=now, updated_at=now)
            tx.graph.put_group(group, members)
            new_ids.append(group.group_id)
        budget.check()
        factory.publish()

    warnings = []
    if new_ids:
        budget.check()
        updated = factory.revisions()
        for ids in batched(new_ids, limit):
            budget.check()
            try:
                updated = refresh_page("community_embeddings", ids, updated, budget)
            except (Cancelled, RevisionChanged):
                raise
            except Exception:
                # 权威群已提交；后续 refresh_meta({"rag"}) 可继续补脏向量。
                budget.check()
                warnings.append("embedding_dirty")
                break
    return report(dict(components=components, qualified=len(qualified), groups=len(new_ids),
                       llm_calls=len(summaries)), warnings)
