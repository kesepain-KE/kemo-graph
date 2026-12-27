"""Reference budgeted neighborhood traversal against the benchmark edges table.

This is harness-side reference logic used to verify the budget contract and
index plans; it is not application code.  Every SQL fetch is bounded by the
remaining edge budget (+1 to detect truncation), and node/edge/path counters
are checked before adding a result.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TraversalBudgets:
    node_budget: int = 12
    edge_budget: int = 20
    path_budget: int = 5
    max_depth: int = 2
    per_node_expansion_budget: int | None = None


def _query_edges(
    connection: Any,
    *,
    node_id: str,
    direction: str,
    limit: int,
) -> list[tuple[str, str, str, str]]:
    rows: list[tuple[str, str, str, str]] = []
    limit = max(1, int(limit))
    if direction in ("out", "both"):
        rows.extend(
            connection.execute(
                "SELECT edge_id, source_node_id, relation, target_node_id "
                "FROM edges WHERE source_node_id=%s "
                "ORDER BY relation, edge_id LIMIT %s",
                (node_id, limit),
            ).fetchall()
        )
    if direction in ("in", "both"):
        rows.extend(
            connection.execute(
                "SELECT edge_id, source_node_id, relation, target_node_id "
                "FROM edges WHERE target_node_id=%s "
                "ORDER BY relation, edge_id LIMIT %s",
                (node_id, limit),
            ).fetchall()
        )
    return rows


def budgeted_traversal(
    connection: Any,
    start_node_id: str,
    *,
    direction: str = "both",
    budgets: TraversalBudgets | None = None,
) -> dict[str, Any]:
    budgets = budgets or TraversalBudgets()
    if direction not in {"in", "out", "both"}:
        raise ValueError("direction must be in/out/both")
    if budgets.node_budget < 1 or budgets.edge_budget < 0 or budgets.path_budget < 0:
        raise ValueError("invalid traversal budgets")

    visited_nodes: set[str] = {start_node_id}
    visited_edges: set[str] = set()
    paths: list[dict[str, Any]] = []
    frontier: list[str] = [start_node_id]
    truncated = False
    truncation_reasons: list[str] = []
    edge_rows_fetched = 0

    def mark(reason: str) -> None:
        nonlocal truncated
        truncated = True
        if reason not in truncation_reasons:
            truncation_reasons.append(reason)

    for depth in range(1, budgets.max_depth + 1):
        if not frontier or truncated:
            break
        next_frontier: list[str] = []
        for node in frontier:
            if len(visited_nodes) >= budgets.node_budget:
                mark("node_budget")
                break
            if len(visited_edges) >= budgets.edge_budget:
                mark("edge_budget")
                break
            if len(paths) >= budgets.path_budget:
                mark("path_budget")
                break
            remaining_edges = budgets.edge_budget - len(visited_edges)
            per_node = budgets.per_node_expansion_budget
            if per_node is not None and per_node <= 0:
                mark("per_node_expansion_budget")
                break
            limit = remaining_edges + 1
            if per_node is not None:
                limit = min(limit, per_node + 1)
            rows = _query_edges(
                connection, node_id=node, direction=direction, limit=limit
            )
            edge_rows_fetched += len(rows)
            if per_node is not None and len(rows) > per_node:
                mark("per_node_expansion_budget")
            if len(rows) > remaining_edges:
                mark("edge_budget")
            seen_this_node = 0
            for eid, source_id, relation, target_id in rows:
                if eid in visited_edges:
                    continue
                if len(visited_edges) >= budgets.edge_budget:
                    mark("edge_budget")
                    break
                if per_node is not None and seen_this_node >= per_node:
                    mark("per_node_expansion_budget")
                    break
                if len(paths) >= budgets.path_budget:
                    mark("path_budget")
                    break
                if direction == "out":
                    neighbor = target_id
                elif direction == "in":
                    neighbor = source_id
                else:
                    neighbor = target_id if source_id == node else source_id
                if neighbor not in visited_nodes:
                    if len(visited_nodes) >= budgets.node_budget:
                        mark("node_budget")
                        break
                    visited_nodes.add(neighbor)
                    next_frontier.append(neighbor)
                visited_edges.add(eid)
                seen_this_node += 1
                paths.append(
                    {
                        "depth": depth,
                        "edge_id": eid,
                        "source_node_id": source_id,
                        "relation": relation,
                        "target_node_id": target_id,
                        "neighbor_node_id": neighbor,
                    }
                )
            if truncated:
                break
        frontier = next_frontier
        if truncated:
            break

    violations = []
    if len(visited_nodes) > budgets.node_budget:
        violations.append("node_budget")
    if len(visited_edges) > budgets.edge_budget:
        violations.append("edge_budget")
    if len(paths) > budgets.path_budget:
        violations.append("path_budget")
    return {
        "start_node_id": start_node_id,
        "direction": direction,
        "budgets": {
            "node_budget": budgets.node_budget,
            "edge_budget": budgets.edge_budget,
            "path_budget": budgets.path_budget,
            "max_depth": budgets.max_depth,
            "per_node_expansion_budget": budgets.per_node_expansion_budget,
        },
        "visited_nodes": len(visited_nodes),
        "visited_edges": len(visited_edges),
        "visited_paths": len(paths),
        "node_ids": sorted(visited_nodes),
        "edge_ids": sorted(visited_edges),
        "paths": paths,
        "truncated": truncated,
        "truncation_reason": truncation_reasons[0] if truncation_reasons else None,
        "truncation_reasons": truncation_reasons,
        "budget_violations": violations,
        "edge_rows_fetched": edge_rows_fetched,
    }


def traversal_plan(connection: Any, direction: str = "both") -> list[str]:
    plans: list[str] = []
    if direction in ("out", "both"):
        rows = connection.execute(
            "EXPLAIN (COSTS FALSE) SELECT edge_id, source_node_id, relation, target_node_id "
            "FROM edges WHERE source_node_id=%s ORDER BY relation, edge_id LIMIT 20",
            ("00000000-0000-0000-0000-000000000000",),
        ).fetchall()
        plans.extend(row[0] for row in rows)
    if direction in ("in", "both"):
        rows = connection.execute(
            "EXPLAIN (COSTS FALSE) SELECT edge_id, source_node_id, relation, target_node_id "
            "FROM edges WHERE target_node_id=%s ORDER BY relation, edge_id LIMIT 20",
            ("00000000-0000-0000-0000-000000000000",),
        ).fetchall()
        plans.extend(row[0] for row in rows)
    return plans
