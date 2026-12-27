from __future__ import annotations

from benchmarks.traversal import TraversalBudgets, budgeted_traversal


class FakeCursor:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return list(self._rows)


class FakeConnection:
    def __init__(self, edges):
        self.edges = edges

    def execute(self, sql, params):
        node_id, limit = params
        if "source_node_id" in sql and "target_node_id=%s" not in sql:
            rows = [
                edge
                for edge in self.edges
                if edge[1] == node_id
            ]
        elif "target_node_id=%s" in sql:
            rows = [
                edge
                for edge in self.edges
                if edge[3] == node_id
            ]
        else:
            rows = []
        rows.sort(key=lambda edge: (edge[2], edge[0]))
        return FakeCursor(rows[: int(limit)])


def _hub_edges():
    edges = []
    for index in range(60):
        edges.append(
            (
                f"e{index}",
                "hub",
                f"rel-{index % 3}",
                f"n{index}",
            )
        )
    return edges


def test_traversal_strictly_respects_all_budgets():
    conn = FakeConnection(_hub_edges())
    result = budgeted_traversal(
        conn,
        "hub",
        budgets=TraversalBudgets(
            node_budget=10,
            edge_budget=12,
            path_budget=8,
            max_depth=2,
            per_node_expansion_budget=20,
        ),
    )
    assert result["visited_nodes"] <= 10
    assert result["visited_edges"] <= 12
    assert result["visited_paths"] <= 8
    assert result["budget_violations"] == []
    assert result["truncated"] is True
    assert result["truncation_reason"] in {
        "node_budget",
        "edge_budget",
        "path_budget",
        "per_node_expansion_budget",
    }
    assert result["edge_rows_fetched"] <= 12 + 1


def test_traversal_normal_node_with_generous_budget_is_not_truncated():
    edges = [
        ("e1", "hub", "r", "a"),
        ("e2", "a", "r", "b"),
    ]
    conn = FakeConnection(edges)
    result = budgeted_traversal(
        conn,
        "a",
        budgets=TraversalBudgets(
            node_budget=10, edge_budget=10, path_budget=10, max_depth=2
        ),
    )
    assert result["truncated"] is False
    assert result["visited_nodes"] == 3
    assert result["visited_edges"] == 2
    assert result["budget_violations"] == []


def test_traversal_per_node_expansion_budget_truncates():
    conn = FakeConnection(_hub_edges())
    result = budgeted_traversal(
        conn,
        "hub",
        budgets=TraversalBudgets(
            node_budget=100,
            edge_budget=100,
            path_budget=100,
            max_depth=1,
            per_node_expansion_budget=4,
        ),
    )
    assert result["visited_edges"] <= 4
    assert result["truncated"] is True
    assert result["truncation_reason"] == "per_node_expansion_budget"
    assert result["budget_violations"] == []
