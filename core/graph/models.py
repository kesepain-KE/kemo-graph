from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from core.documents.chunker import estimate_token_count
from core.settings.schema import TraversalBudget

@dataclass(frozen=True)
class _Node:
    node_id: str
    keyword: str
    summary: str
    aliases: tuple[str, ...]
    tags: tuple[str, ...]
    weight: float
    ref_count: int

@dataclass(frozen=True)
class _NodeKeys:
    keyword: str
    aliases: frozenset[str]
    descriptive: frozenset[str]
    terms: frozenset[str]

@dataclass(frozen=True)
class _EntityKeys:
    primary: str
    alternate: frozenset[str]
    terms: frozenset[str]

@dataclass(frozen=True)
class _MatchedNode:
    node: _Node
    match_score: float


@dataclass(frozen=True)
class MergeCandidate:
    left_node_id: str
    right_node_id: str
    left_keyword: str
    right_keyword: str
    score: float
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "left_node_id": self.left_node_id,
            "right_node_id": self.right_node_id,
            "left_keyword": self.left_keyword,
            "right_keyword": self.right_keyword,
            "score": round(self.score, 6),
            "reason": self.reason,
        }


class GraphExpansion(tuple):
    """保留 expanded, edges = expand_from_nodes(...) 解包方式。"""

    stats: dict[str, Any]

    def __new__(cls, expanded: list, edges: list, stats: dict[str, Any]):
        result = super().__new__(cls, (expanded, edges))
        result.stats = stats
        return result

    def __getnewargs__(self):
        return self[0], self[1], self.stats


@dataclass
class _TraversalState:
    budget: TraversalBudget
    profile: str
    keywords: dict[str, str] = field(default_factory=dict)
    expanded: list[dict[str, Any]] = field(default_factory=list)
    edges: dict[str, dict[str, Any]] = field(default_factory=dict)
    relations: list[dict[str, Any]] = field(default_factory=list)
    paths: list[dict[str, Any]] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    requested_depth: int = 0
    neighbor_window_full: bool = False
    candidate_edges: int = 0
    context_tokens: int = 0

    def truncate(self, reason: str) -> None:
        if reason not in self.reasons:
            self.reasons.append(reason)

    def charge(self, *texts: str) -> bool:
        cost = sum(estimate_token_count(text) for text in texts)
        if self.context_tokens + cost > self.budget.context_tokens:
            self.truncate("context_tokens")
            return False
        self.context_tokens += cost
        return True

    def remaining(self, depth: int) -> int:
        limits = {
            "max_nodes": self.budget.max_nodes - len(self.keywords),
            "max_edges": self.budget.max_edges - self.candidate_edges,
            "context_tokens": self.budget.context_tokens - self.context_tokens,
        }
        if depth > 1:
            limits["max_paths"] = self.budget.max_paths - len(self.paths)
        for reason, left in limits.items():
            if left <= 0:
                self.truncate(reason)
                return 0
        return min(self.budget.per_node, *limits.values())

    def stats(self) -> dict[str, Any]:
        return {
            "budget_profile": self.profile,
            "requested_depth": self.requested_depth,
            "effective_depth": min(self.requested_depth, self.budget.max_depth),
            "neighbor_window_full": self.neighbor_window_full,
            "truncated": bool(self.reasons),
            "truncation_reason": self.reasons[-1] if self.reasons else None,
            "truncation_reasons": self.reasons.copy(),
            "visited_nodes": len(self.keywords),
            "visited_edges": len(self.edges),
            "visited_paths": len(self.paths),
            "candidate_edges": self.candidate_edges,
            "context_tokens": self.context_tokens,
        }
