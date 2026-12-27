"""Heavy 图谱整理：只在显式维护任务中运行，事务外规划、短事务 CAS 写回。"""
from __future__ import annotations

from bisect import bisect_left, insort
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from heapq import nsmallest
import json
from typing import Any
import unicodedata

import numpy as np
from rapidfuzz import fuzz, process

from provider.engine import chat, chat_with_tools

from core.common.normalization import norm_key
from core.graph.candidates import MAX_ORGANIZER_CANDIDATES, _jaccard, _json_list
from core.graph.errors import GraphOrganizerError
from core.graph.models import MergeCandidate as Candidate
from core.graph.organizer_contract import ORGANIZER_TOOL_SCHEMAS, build_system_prompt
from core.maintenance.control import Cancelled
from core.maintenance.heavy_graph import GraphBudget, invalidate_groups, raw_rows
from core.storage.contracts.repository import Node, RevisionChanged, StorageError
from core.storage.heavy_repository.maintenance_receipts import report

FULL_LITE_NODE_LIMIT = 20_000


@dataclass(frozen=True, slots=True)
class HeavyNode:
    node_id: str
    keyword: str
    summary: str
    aliases: tuple[str, ...]
    tags: tuple[str, ...]
    weight: float
    ref_count: int

    @property
    def terms(self) -> set[str]:
        return {norm_key(self.keyword), *(norm_key(value) for value in self.aliases)}


@dataclass(frozen=True)
class MergePlan:
    keep_node_id: str
    merge_node_id: str
    keyword: str
    summary: str


def _dto(row: Node) -> HeavyNode:
    return HeavyNode(
        node_id=row.node_id, keyword=row.keyword, summary=row.summary or "",
        aliases=tuple(_json_list(row.aliases, row.node_id, "aliases")),
        tags=tuple(_json_list(row.tags, row.node_id, "tags")),
        weight=float(row.weight or 0.0), ref_count=int(row.ref_count or 0),
    )


def _neighbor_signatures(factory, rev, nodes, budget, limit):
    keywords = {node.node_id: norm_key(node.keyword) for node in nodes}
    signatures: dict[str, set[str]] = {}
    for edge in raw_rows(factory, rev, budget, limit, edges=True):
        left, right = edge.source_node_id, edge.target_node_id
        relation = norm_key(edge.relation)
        signatures.setdefault(left, set()).add(f"out:{relation}:{keywords[right]}")
        signatures.setdefault(right, set()).add(f"in:{relation}:{keywords[left]}")
    return signatures


def _sort_key(item: Candidate):
    return (-item.score, item.left_keyword, item.right_keyword, item.left_node_id, item.right_node_id)


def _exact_candidates(nodes, budget) -> list[Candidate]:
    # 输入按 node_id 升序。倒序扫描时，每个词只需保留排序最小的 200 个右端：
    # 同一左端的第 201 个右端不可能进入全局前 200。热词不展开成平方大小的集合。
    suffixes = {}
    best = []
    for left in reversed(nodes):
        budget.check()
        for term in left.terms:
            suffix = suffixes.setdefault(term, [])
            for keyword, node_id in suffix:
                key = (left.keyword, keyword, left.node_id, node_id)
                if len(best) == MAX_ORGANIZER_CANDIDATES and key >= best[-1]:
                    break
                pos = bisect_left(best, key)
                if pos == len(best) or best[pos] != key:
                    best.insert(pos, key)
                    if len(best) > MAX_ORGANIZER_CANDIDATES:
                        best.pop()
            insort(suffix, (left.keyword, left.node_id))
            if len(suffix) > MAX_ORGANIZER_CANDIDATES:
                suffix.pop()
    return [Candidate(a, b, ka, kb, 1.0, "exact_term") for ka, kb, a, b in best]


def _full_candidates(factory, ctx, rev, nodes, budget) -> list[Candidate]:
    settings = ctx.settings
    exact = _exact_candidates(nodes, budget)
    if len(exact) == MAX_ORGANIZER_CANDIDATES:
        return exact
    keys = [node.terms for node in nodes]
    summaries = [norm_key(node.summary)[:800] for node in nodes]
    terms: list[str] = []
    owners: list[int] = []
    offsets = [0]
    for index, words in enumerate(keys):
        for term in sorted(words):
            terms.append(term)
            owners.append(index)
        offsets.append(len(terms))
    if not terms:
        return exact
    neighbors = _neighbor_signatures(factory, rev, nodes, budget, settings.maintenance.batch_documents)
    term_owners = np.asarray(owners, dtype=np.intp)
    minimum_lexical = max(0.0, min(settings.graph_organize_similarity,
                                   (settings.graph_organize_similarity - 0.35) / 0.65))
    floor = max(0.0, minimum_lexical * 100.0 - 1e-10)
    exact_pairs = {(item.left_node_id, item.right_node_id) for item in exact}
    candidates = exact
    for block_start in range(0, len(nodes), 64):
        budget.check()
        block_end = min(block_start + 64, len(nodes))
        first = offsets[block_start]
        upper = process.cdist(terms[first:offsets[block_end]], terms, scorer=fuzz.ratio,
                              score_cutoff=floor, dtype=np.float64, workers=-1)
        for left_index in range(block_start, block_end):
            budget.check()
            node = nodes[left_index]
            start, end = offsets[left_index] - first, offsets[left_index + 1] - first
            lexical_upper = upper[start:end].max(axis=0)
            for position, right_index in enumerate(np.unique(term_owners[lexical_upper >= floor])):
                if position % 256 == 0:
                    budget.check()
                right_index = int(right_index)
                if right_index <= left_index:
                    continue
                right = nodes[right_index]
                pair = (node.node_id, right.node_id)
                if pair in exact_pairs:
                    continue
                lexical = max((SequenceMatcher(None, a, b).ratio()
                               for a in keys[left_index] for b in keys[right_index]), default=0.0)
                if max(lexical, lexical * 0.65 + 0.35) + 1e-12 < settings.graph_organize_similarity:
                    continue
                summary = SequenceMatcher(None, summaries[left_index], summaries[right_index]).ratio()
                adjacency = _jaccard(neighbors.get(node.node_id, set()), neighbors.get(right.node_id, set()))
                score = max(lexical, lexical * 0.65 + summary * 0.2 + adjacency * 0.15)
                if score >= settings.graph_organize_similarity:
                    candidates.append(Candidate(node.node_id, right.node_id, node.keyword, right.keyword,
                                                score, "semantic_similarity"))
            candidates = nsmallest(MAX_ORGANIZER_CANDIDATES, candidates, key=_sort_key)
    return candidates


def _required_text(value, name):
    if not isinstance(value, str) or not value.strip():
        raise GraphOrganizerError(f"{name} 必须是非空字符串")
    return " ".join(unicodedata.normalize("NFKC", value).split())


def _entity(factory, rev, node_id, budget) -> dict[str, Any]:
    with factory.snapshot(expected=rev, deadline=budget.deadline) as read:
        rows = tuple(read.graph.nodes((node_id,), "raw"))
        if not rows:
            raise GraphOrganizerError(f"节点不存在：{node_id}")
        node = rows[0]
        links = read.graph.bindings("node", (node_id,)).nodes
        edges = []
        endpoints = {node_id}
        for edge in read.graph.incident((node_id,), "raw", batch=400):
            if len(edges) % 400 == 0:
                budget.check()
            edges.append(edge)
            endpoints.update((edge.source_node_id, edge.target_node_id))
        names = {item.node_id: item.keyword for item in read.graph.nodes(tuple(endpoints), "raw")}
    budget.check()
    sources = [dict(source_id=link.source_id, content_hash=link.content_hash,
                    evidence_weight=link.evidence_weight, evidence=link.evidence) for link in links]
    relations = [
        dict(edge_id=e.edge_id, source_node_id=e.source_node_id, source_keyword=names[e.source_node_id],
             relation=e.relation, target_node_id=e.target_node_id, target_keyword=names[e.target_node_id],
             weight=e.weight, support_count=e.support_count) for e in edges
    ]
    return dict(node_id=node.node_id, keyword=node.keyword, summary=node.summary,
                aliases=_json_list(node.aliases, node.node_id, "aliases"),
                tags=_json_list(node.tags, node.node_id, "tags"),
                weight=float(node.weight or 0.0), ref_count=int(node.ref_count or 0),
                sources=sources, relations=relations)


def _synthesize(settings, keep: str, merged: str, budget, warnings: list[str], stats: dict[str, int]) -> str:
    if keep == merged:
        return keep
    budget.check()
    try:
        stats["llm_calls"] += 1
        system = (
            "你是知识图谱整理助手。请将以下关于同一实体的两个描述合并为一条简洁、完整的描述。\n"
            "规则：1) 保留所有关键信息 2) 去除重复 3) 输出纯文本一段"
        )
        value = chat(system, f"描述A：{keep}\n\n描述B：{merged}", settings=settings).strip()
        if not value:
            raise GraphOrganizerError("描述合成返回空文本")
    except (Cancelled, RevisionChanged):
        raise
    except Exception:
        if "summary_synthesis_failed" not in warnings:
            warnings.append("summary_synthesis_failed")
        value = max((keep, merged), key=len)
    budget.check()
    return value


def _commit(factory, rev, budget, plans):
    budget.check()
    with factory.write(frozenset({"graph", "rag"}), expected=rev, deadline=budget.deadline) as tx:
        for plan in plans:
            budget.check()
            # 链式合并必须读取本事务内的最新完整 Node，而不是候选 DTO。
            keep, = tx.graph.nodes((plan.keep_node_id,), "raw")
            # PG 的 chunk_nodes.node_id 为 ON DELETE CASCADE。merge 删除 drop 前
            # 必须先迁移证据；若事实保护拒绝合并，外层事务同时撤销 remap。
            tx.rag.remap(plan.merge_node_id, plan.keep_node_id)
            tx.graph.merge(replace(keep, keyword=plan.keyword, summary=plan.summary), plan.merge_node_id)
            tx.rag.remove_owners("entity_embeddings", (plan.merge_node_id,))
        invalidate_groups(tx)
        budget.check()
        factory.publish()


def organize(factory, ctx, rev, budget, *, use_llm=True, cancel=None):
    if type(use_llm) is not bool:
        raise ValueError("use_llm 必须是布尔值")
    settings = ctx.settings
    budget = GraphBudget(budget, cancel)
    nodes = []
    for row in raw_rows(factory, rev, budget, settings.maintenance.batch_documents):
        if use_llm and len(nodes) == FULL_LITE_NODE_LIMIT:
            return report(dict(candidates=0, planned_merges=0, merged=0, kept_separate=0, llm_calls=0),
                          warnings=("candidate_mode=full_lite", "semantic_candidates_not_evaluated"),
                          errors=("candidate_capacity_exceeded",))
        nodes.append(_dto(row))
    mode = "full_lite" if use_llm else "exact_term"
    candidates = (_full_candidates(factory, ctx, rev, nodes, budget) if use_llm
                  else _exact_candidates(nodes, budget))
    warnings = [f"candidate_mode={mode}"]
    redirects: dict[str, str] = {}
    inspected: set[str] = set()
    kept_pairs: set[tuple[str, str]] = set()
    virtual: dict[str, dict[str, Any]] = {}
    plans: list[MergePlan] = []
    stats = {"llm_calls": 0}
    finish_called = False

    def resolve(node_id):
        current = _required_text(node_id, "node_id")
        seen = set()
        while current in redirects and current not in seen:
            seen.add(current)
            current = redirects[current]
        return current

    def plan_merge(arguments):
        keep_id, merge_id = resolve(arguments.get("keep_node_id")), resolve(arguments.get("merge_node_id"))
        if keep_id == merge_id:
            return {"merged": False, "node_id": keep_id, "reason": "already_merged"}
        if keep_id not in inspected or merge_id not in inspected:
            raise GraphOrganizerError("merge_entities 前必须先 get_entity 检查两个节点")
        keep, merged = virtual[keep_id], virtual[merge_id]
        keyword = arguments.get("keyword")
        keyword = keep["keyword"] if keyword is None else _required_text(keyword, "keyword")
        summary = arguments.get("summary")
        if summary is not None:
            summary = _required_text(summary, "summary")
        elif use_llm:
            summary = _synthesize(settings, keep["summary"], merged["summary"], budget, warnings, stats)
        else:
            summary = max((keep["summary"], merged["summary"]), key=len)
        plan = MergePlan(keep_id, merge_id, keyword, summary)
        plans.append(plan)
        virtual[keep_id] = {**keep, "keyword": plan.keyword, "summary": plan.summary}
        redirects[merge_id] = keep_id
        inspected.add(keep_id)
        return {"merged": True, "removed_node_id": merge_id, "node_id": keep_id,
                "keyword": plan.keyword, "summary": plan.summary, "status": "planned"}

    def handler(name, arguments):
        nonlocal finish_called
        budget.check()
        if name == "get_entity":
            node_id = resolve(arguments.get("node_id"))
            payload = _entity(factory, rev, node_id, budget)
            if node_id in virtual:
                payload.update(keyword=virtual[node_id]["keyword"], summary=virtual[node_id]["summary"])
            virtual[node_id] = payload
            inspected.add(node_id)
            return payload
        if name == "merge_entities":
            return plan_merge(arguments)
        if name == "keep_separate":
            left, right = resolve(arguments.get("left_node_id")), resolve(arguments.get("right_node_id"))
            reason = _required_text(arguments.get("reason"), "reason")
            if left == right:
                return {"kept": False, "reason": "already_merged"}
            if left not in inspected or right not in inspected:
                raise GraphOrganizerError("keep_separate 前必须先 get_entity 检查两个节点")
            kept_pairs.add(tuple(sorted((left, right))))
            return {"kept": True, "left_node_id": left, "right_node_id": right, "reason": reason}
        if name == "finish":
            finish_called = True
            return {"finished": True, "note": str(arguments.get("note") or "")}
        raise GraphOrganizerError(f"未知整理工具：{name}")

    if candidates and use_llm:
        user = json.dumps({"candidate_count": len(candidates), "candidates": [item.as_dict() for item in candidates],
                           "instruction": "逐项检查；合并或保留后调用 finish。"}, ensure_ascii=False, indent=2)
        # provider 会把工具异常编码成工具结果；围栏/取消失败不能因此变成成功。
        failure = None

        def guarded_handler(name, arguments):
            nonlocal failure
            if failure is not None:
                raise failure
            try:
                return handler(name, arguments)
            except (StorageError, Cancelled, TimeoutError) as exc:
                failure = exc
                raise

        budget.check()
        stats["llm_calls"] += 1
        try:
            chat_with_tools(build_system_prompt(), user, ORGANIZER_TOOL_SCHEMAS, guarded_handler,
                            settings=settings, max_iterations=settings.graph_tool_max_iterations)
        finally:
            if failure is not None:
                raise failure
        budget.check()
        if not finish_called:
            raise GraphOrganizerError("整理智能体未调用 finish，未写入任何修改")
    elif candidates:
        by_id = {node.node_id: node for node in nodes}
        for candidate in candidates:
            budget.check()
            left, right = resolve(candidate.left_node_id), resolve(candidate.right_node_id)
            if left == right:
                continue
            keep, merge = sorted((by_id[left], by_id[right]),
                                 key=lambda n: (-n.ref_count, -n.weight, len(n.keyword), n.node_id))
            for node in (keep, merge):
                virtual.setdefault(node.node_id, dict(keyword=node.keyword, summary=node.summary))
                inspected.add(node.node_id)
            plan_merge({"keep_node_id": keep.node_id, "merge_node_id": merge.node_id})

    if plans:
        _commit(factory, rev, budget, plans)
    else:
        with factory.snapshot(expected=rev, deadline=budget.deadline):
            budget.check()
    return report(dict(candidates=len(candidates), planned_merges=len(plans), merged=len(plans),
                       kept_separate=len(kept_pairs), llm_calls=stats["llm_calls"]), warnings)
