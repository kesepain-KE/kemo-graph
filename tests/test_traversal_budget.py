import sqlite3
from contextlib import closing

import pytest

from core.graph import Entity, GraphEngine, GraphIntegrityError
from core.graph.matching import _get_neighbors_batch
from core.graph import engine as graph_module
from core.retrieval.cache.keys import search_config_hash
from core.settings import AppConfig, load_config, write_config
from core.storage import connect_graph


@pytest.mark.parametrize("profile, expected", [
    ("fast", (3, 1, 10, 50, 100, 10, 2000)),
    ("standard", (8, 2, 20, 200, 500, 30, 8000)),
    ("deep", (16, 4, 50, 1000, 3000, 100, 32000)),
])
def test_profiles_roundtrip_and_cache_key(tmp_path, profile, expected):
    settings = AppConfig(graph_traversal={"profile": profile})
    budget = settings.graph_traversal.budget
    assert (budget.start_nodes, budget.max_depth, budget.per_node, budget.max_nodes,
            budget.max_edges, budget.max_paths, budget.context_tokens) == expected
    key = search_config_hash(settings)
    budget.max_edges = 7
    assert key != search_config_hash(settings)
    path = tmp_path / "budget.yaml"
    write_config(path, settings)
    assert load_config(path) == settings
    partial = AppConfig(graph_traversal={"profile": profile, profile: {"max_edges": 7}})
    assert partial == settings


def make_engine(tmp_path, **limits):
    settings = AppConfig(graph_traversal={"standard": limits})
    return GraphEngine(
        tmp_path, settings=settings,
        entity_extractor=lambda _: [Entity("Root", "concept", "Root", [], 1.0)],
    )


def star(engine, count):
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('0','Root','hub')")
        db.executemany(
            "INSERT INTO nodes(node_id,keyword,summary,weight) VALUES (?,?, 'leaf', 7)",
            ((str(i), f"N{i}") for i in range(1, count + 1)),
        )
        db.executemany(
            "INSERT INTO edges(edge_id, source_node_id, relation, target_node_id, weight) "
            "VALUES (?, '0', 'links', ?, ?)",
            ((f"e{i}", str(i), i) for i in range(1, count + 1)),
        )


@pytest.mark.parametrize("direction", ["forward", "both", "backward"])
def test_expand_from_nodes_hub_reads_bounded_index_window(tmp_path, monkeypatch, direction):
    engine = make_engine(tmp_path, max_nodes=9, max_edges=5, per_node=7)
    star(engine, 2500)
    if direction == "backward":
        with closing(connect_graph(engine.paths)) as db, db:
            db.execute("UPDATE edges SET source_node_id=target_node_id, target_node_id='0'")
    sql, rows = [], []

    def instrument(paths):
        db = connect_graph(paths)
        db.set_trace_callback(lambda stmt: sql.append(stmt) if "AS position" in stmt else None)

        def record(cursor, data):
            if cursor.description[0][0] == "position":
                rows.append(data[1])
            return sqlite3.Row(cursor, data)

        db.row_factory = record
        return db

    monkeypatch.setattr(graph_module, "connect_graph", instrument)
    result = engine.expand_from_nodes(["0", "0"], depth=2, direction=direction)
    nodes, edges = result
    assert result.stats["truncated"] and result.stats["truncation_reason"] == "max_edges"
    assert result.stats["visited_nodes"] == 6
    assert len(nodes) == len(edges) == result.stats["visited_edges"] == 5
    assert len(rows) == result.stats["candidate_edges"] == 5
    assert nodes[0]["weight"] == 7 and edges[0]["weight"] == 5
    assert sql
    with closing(connect_graph(engine.paths)) as db:
        for stmt in sql:
            plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + stmt))
            assert "LIMIT" in stmt and "SEARCH e USING INDEX idx_edges_" in plan
            assert "TEMP B-TREE" not in plan and "SCAN e" not in plan


@pytest.mark.parametrize("limits, reason, count", [
    ({"max_nodes": 3}, "max_nodes", 2),
    ({"per_node": 3}, "per_node", 3),
    ({"context_tokens": 1}, "context_tokens", 0),
    ({"context_tokens": 4}, "context_tokens", 0),
])
def test_query_global_limits_are_visible(tmp_path, limits, reason, count):
    engine = make_engine(tmp_path, **limits)
    star(engine, 12)
    result = engine.query("Root", direction="forward", depth=1)
    assert result["truncated"] and result["truncation_reason"] == reason
    assert len(result["edges"]) == len(result["expanded_nodes"]) == count
    assert result["context_tokens"] <= engine.settings.graph_traversal.budget.context_tokens
    assert result["visited_nodes"] == len(result["hit_nodes"]) + count
    if reason == "context_tokens":
        assert result["candidate_edges"] <= limits["context_tokens"]
    else:
        assert result["candidate_edges"] == count


def test_path_and_depth_stop_bfs_and_keep_direction(tmp_path):
    engine = make_engine(tmp_path, start_nodes=1, max_paths=1)
    star(engine, 2)
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('3','Tip','last')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                   "VALUES ('e3','2','ends','3')")
    result = engine.query("Root", direction="forward", depth=3)
    assert result["truncation_reason"] == "max_paths"
    assert [path["text"] for path in result["paths"]] == ["Root->[links]->N2->[ends]->Tip"]
    assert result["candidate_edges"] == 3
    engine._entity_extractor = lambda _: [Entity("Tip", "concept", "Tip", [], 1.0)]
    reverse = engine.query("Tip", direction="backward", depth=2)
    assert reverse["paths"] == result["paths"]
    engine.settings.graph_traversal.standard.max_depth = 1
    short = engine.expand_from_nodes(["0", "3"], direction="forward", depth=3)
    assert short.stats["truncation_reasons"] == ["start_nodes", "max_depth"]
    assert short.stats["visited_nodes"] == 3
    with pytest.raises(GraphIntegrityError, match="absent"):
        engine.expand_from_nodes(["absent"], depth=1)


def test_query_relevance_stable_and_duplicate_edges_charged(tmp_path):
    engine = make_engine(tmp_path, max_edges=4)
    star(engine, 3)
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute("UPDATE edges SET relation='special' WHERE edge_id='e1'")
    first = engine.query("Root special", depth=2)
    assert first["expanded_nodes"][0]["node_id"] == "1"
    assert first["candidate_edges"] == 4 and first["visited_edges"] == 3
    assert first == engine.query("Root special", depth=2)


def test_group_context_and_legacy_path_limit(tmp_path):
    engine = make_engine(tmp_path, context_tokens=3)
    star(engine, 0)
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute("INSERT INTO groups(group_id,summary) VALUES ('g','占用预算')")
        db.execute("INSERT INTO group_nodes(group_id,node_id) VALUES ('g','0')")
    result = engine.query("Root")
    assert result["groups"] == [] and result["truncation_reason"] == "context_tokens"
    assert result["context_tokens"] == 2
    engine.settings.graph_path_limit = 1
    engine.settings.graph_traversal.profile = "deep"
    assert engine._new_traversal().budget.max_paths == 1


@pytest.mark.parametrize("profile, hops", [("fast", 1), ("standard", 2), ("deep", 4)])
def test_profiles_cap_requested_depth(tmp_path, profile, hops):
    engine = make_engine(tmp_path)
    engine.settings.graph_traversal.profile = profile
    with closing(connect_graph(engine.paths)) as db, db:
        db.executemany(
            "INSERT INTO nodes(node_id,keyword,summary) VALUES (?,?,'x')",
            [(str(i), f"node{i}") for i in range(6)],
        )
        db.executemany(
            "INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES (?,?,'to',?)",
            [(str(i), str(i), str(i + 1)) for i in range(5)],
        )
    result = engine.expand_from_nodes(["0"], depth=5, direction="forward")
    assert [item["depth"] for item in result[0]] == list(range(1, hops + 1))
    assert result.stats["truncation_reason"] == "max_depth"
    assert result.stats["visited_paths"] == hops - 1
    assert result.stats["candidate_edges"] == hops

def test_missing_seed_rejects_mixed_input_and_keeps_empty_request(tmp_path):
    engine = make_engine(tmp_path)
    star(engine, 1)
    assert engine.expand_from_nodes([], depth=1) == ([], [])
    with pytest.raises(GraphIntegrityError, match="absent, unknown"):
        engine.expand_from_nodes(["0", "unknown", "absent"], depth=1)


def test_default_path_limit_and_legacy_config(tmp_path):
    assert AppConfig().graph_path_limit == 50
    path = tmp_path / "old.yaml"
    path.write_text("default_confidence: 0.8", encoding="utf-8")
    old = load_config(path)
    assert old.graph_path_limit == 50 and old.federation.route_limit is None
    engine = make_engine(tmp_path)
    engine.settings.graph_traversal.profile = "deep"
    assert engine.settings.graph_traversal.budget.max_paths == 100
    assert engine._new_traversal().budget.max_paths == 50


def test_default_depth_caps_only_when_frontier_remains(tmp_path):
    engine = make_engine(tmp_path)
    star(engine, 1)
    shallow = engine.query("Root", direction="forward")
    assert (shallow["requested_depth"], shallow["effective_depth"]) == (3, 2)
    assert not shallow["truncated"]
    with closing(connect_graph(engine.paths)) as db, db:
        db.executemany(
            "INSERT INTO nodes(node_id,keyword,summary) VALUES (?,?, 'leaf')",
            [("2", "two"), ("3", "three")],
        )
        db.executemany(
            "INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES (?,?,'to',?)",
            [("e2", "1", "2"), ("e3", "2", "3")],
        )
    result = engine.query("Root")
    assert (result["requested_depth"], result["effective_depth"]) == (3, 2)
    assert result["truncated"] and result["truncation_reason"] == "max_depth"
    assert [node["node_id"] for node in result["expanded_nodes"]] == ["1", "2"]
    assert not engine.query("Root", depth=2)["truncated"]


@pytest.mark.parametrize("degree, saturated", [(2, False), (3, True), (4, True)])
def test_neighbor_window_is_conservative_not_global_top_k(tmp_path, degree, saturated):
    engine = make_engine(tmp_path, per_node=3)
    star(engine, degree)
    if degree > 3:
        with closing(connect_graph(engine.paths)) as db, db:
            db.execute("UPDATE edges SET relation='special',weight=9999 WHERE edge_id='e4'")
    result = engine.query("Root special", depth=1, direction="forward")
    assert result["neighbor_window_full"] is saturated
    assert result["truncated"] is saturated
    assert result["truncation_reasons"] == (["per_node"] if saturated else [])
    assert result["candidate_edges"] == min(3, degree)
    assert [e["edge_id"] for e in result["edges"]] == [
        f"e{i}" for i in range(min(3, degree), 0, -1)
    ]
    if degree > 3:
        engine.settings.graph_traversal.standard.per_node = 4
        wide = engine.query("Root special", depth=1, direction="forward")
        assert wide["edges"][0]["edge_id"] == "e4"


def test_legacy_batch_signature_still_bounded(tmp_path):
    engine = make_engine(tmp_path)
    star(engine, 200)
    with closing(connect_graph(engine.paths)) as db:
        batch = _get_neighbors_batch(db, node_ids=["0", "1"], direction="both")
        assert len(batch["0"]) == AppConfig().graph_traversal.standard.per_node
        assert batch["1"][0][2] == "backward"
        assert _get_neighbors_batch(db, [], "both") == {}
