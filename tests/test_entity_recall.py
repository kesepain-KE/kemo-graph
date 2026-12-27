"""Pinned full-read shadow vs indexed Lite candidate generation."""

from contextlib import closing
import json
import sqlite3
import subprocess
import sys
from types import ModuleType
from unittest.mock import patch

import pytest

from core.graph import GraphEngine, Entity
from core.graph.matching import _entity_keys
from core.graph.recall import candidate_rows
from core.settings import AppConfig
from core.storage import connect_graph
from core.storage.node_terms import migrate_terms
from core.storage.schema import GRAPH_SCHEMA
from core.retrieval.hybrid import HybridEngine
from core.rag import RAGEngine
from test_phase10 import _embedding, _settings


@pytest.fixture(scope="module")
def baseline():
    rev = "543d31c0ec1079f2dee2e021331b7f93d3ace2bf"
    source = subprocess.check_output(["git", "show", rev + ":core/graph/engine.py"])
    module = ModuleType("baseline_engine")
    # Heavy removed the old traversal helpers imported by the pinned engine.
    matching = ModuleType("core.graph.matching")
    original = subprocess.check_output(["git", "show", rev + ":core/graph/matching.py"])
    exec(compile(original, rev, "exec"), matching.__dict__)
    with patch.dict(sys.modules, {"core.graph.matching": matching}):
        exec(compile(source, rev, "exec"), module.__dict__)
    return module.GraphEngine


def entity(term):
    return Entity(term, "concept", term, [], 1.0)


def legacy_graph(path, indexes):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE nodes(
            node_id TEXT PRIMARY KEY, keyword TEXT, summary TEXT, aliases TEXT,
            tags TEXT, weight REAL DEFAULT 1, ref_count INTEGER DEFAULT 0)""")
        db.executescript(indexes)
        db.executemany("INSERT INTO nodes(node_id,keyword) VALUES(?,?)",
                       ((f"n{i:03}", f"填充{i}") for i in range(150)))
        db.execute("""INSERT INTO nodes(node_id,keyword,aliases)
                      VALUES('zzz','Alpha','["Straße","中文别名","abcdefghij"]')""")


@pytest.mark.parametrize("indexes", ["", "CREATE INDEX idx_nodes_keyword ON nodes(keyword)"])
@pytest.mark.parametrize("query,score", [
    ("alpha", 1.0), ("ＳＴＲＡＳＳＥ", 0.9), ("中文别名", 0.9), ("abcdefghiX", 0.9),
])
def test_read_only_legacy_beyond_l4(tmp_path, baseline, caplog, indexes, query, score):
    path = tmp_path / "legacy.db"
    legacy_graph(path, indexes)
    before = path.read_bytes()
    engine = GraphEngine(tmp_path / "new", settings=AppConfig())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        args = db, [entity(query)], 0.89
        expected = baseline._match_nodes(engine, *args)
        actual = engine._match_nodes(*args)
        assert actual == expected and len(actual) == 1
        assert (actual[0].node.node_id, actual[0].match_score) == ("zzz", score)
        assert "degraded" in caplog.text
        assert not db.total_changes and not db.in_transaction
    assert path.read_bytes() == before


def test_legacy_nocase_seek_outside_scan_and_degraded_diagnostic(tmp_path, caplog):
    path = tmp_path / "legacy.db"
    legacy_graph(path, """
        CREATE INDEX idx_nodes_keyword ON nodes(keyword);
        CREATE INDEX other_name ON nodes(keyword COLLATE NOCASE, node_id);
        CREATE INDEX incomplete ON nodes(keyword COLLATE NOCASE) WHERE node_id < 'z';
    """)
    config = AppConfig(entity_extraction={"legacy_scan_limit": 12})
    engine = GraphEngine(tmp_path / "new", settings=config)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        trace = []
        db.set_trace_callback(trace.append)
        hit, = engine._match_nodes(db, [entity("alpha")], 1.0)
        assert hit.node.node_id == "zzz"
        seek = next(sql for sql in trace if "COLLATE NOCASE" in sql)
        plan = db.execute("EXPLAIN QUERY PLAN " + seek).fetchall()
        assert any("SEARCH nodes" in row[3] and "other_name" in row[3] for row in plan)
        assert not engine._match_nodes(db, [entity("中文别名")], 0.89)
        assert "degraded" in caplog.text and "limit=12" in caplog.text
        assert "truncated=True" in caplog.text and not db.total_changes


def test_pending_drains_on_node_writes_not_on_reads(tmp_path, caplog):
    engine = GraphEngine(tmp_path, settings=AppConfig())
    with closing(sqlite3.connect(engine.paths.graph_db)) as raw, raw:
        raw.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')",
                        ((str(i), f"外部{i}") for i in range(17)))
        raw.execute("UPDATE nodes SET keyword='After' WHERE node_id='0'")
    with closing(connect_graph(engine.paths)) as db:
        def pending():
            return db.execute("SELECT COUNT(*) FROM node_terms_pending").fetchone()[0]

        assert engine._match_nodes(db, [entity("after")], 1.0)[0].node.node_id == "0"
        assert pending() == 17 and not db.total_changes and "degraded" in caplog.text
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('local','Mine','')")
        assert pending() == 9
        with pytest.raises(ValueError, match="独立事务"):
            migrate_terms(db)
        assert db.in_transaction
        db.rollback()
        assert pending() == 17 and not db.execute("SELECT 1 FROM node_terms").fetchone()
        with db:
            db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('local','Mine','')")
            assert pending() == 9
            db.execute("UPDATE nodes SET keyword='New' WHERE node_id='local'")
            assert pending() == 1
            db.execute("UPDATE nodes SET aliases='[\"alias\"]' WHERE node_id='local'")
            assert pending() == 0
        for _ in range(2):
            migrate_terms(db)
        assert db.execute("SELECT count(*) FROM node_terms").fetchone()[0] == 19
        assert dict(db.execute("SELECT normalized_term,node_id FROM node_terms"))["after"] == "0"


def test_offline_legacy_backfill_resumes_after_second_batch_failure(tmp_path):
    path = tmp_path / "graph.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(GRAPH_SCHEMA)
        with db:
            db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')",
                           ((f"n{i:04}", f"Test{i}") for i in range(510)))
        db.execute("""
            CREATE TEMP TRIGGER fail_batch BEFORE INSERT ON main.nodes
            BEGIN SELECT RAISE(ABORT, 'unexpected node rewrite'); END
        """)
        from core.storage import node_terms
        original = node_terms._terms

        def fail(keyword, aliases):
            if keyword == "Test505":
                raise RuntimeError("interrupted")
            return original(keyword, aliases)

        with patch.object(node_terms, "_terms", fail), pytest.raises(sqlite3.OperationalError):
            migrate_terms(db)
        assert not db.in_transaction
        assert db.execute("SELECT count(*) FROM node_terms").fetchone()[0] == 500
        assert db.execute("SELECT count(*) FROM node_terms_pending").fetchone()[0] == 10
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        migrate_terms(db)
        assert not db.execute("SELECT 1 FROM node_terms_pending").fetchone()
        assert db.execute("SELECT count(*) FROM node_terms").fetchone()[0] == 510
        assert db.execute("SELECT count(DISTINCT node_id) FROM node_grams").fetchone()[0] == 510


def populate(db):
    with db:
        db.executemany("""
            INSERT INTO nodes(node_id,keyword,summary,aliases,tags,ref_count)
            VALUES(?,?,?,?,?,?)
        """, [
            ("a", "知识图谱", "图数据库", '["语义网络"]', "[]", 1),
            ("b", "知识图谱", "知识节点", "[]", "[]", 2),
            ("c", "Straße", "别名", '["SQLite FTS5"]', "[]", 1),
            ("d", "abcdefghij", "介绍", "[]", '["冷门标签"]', 2),
            ("e", "编译原理", "这里讲词法分析", "[]", "[]", 1),
            ("f", "图", "单字", "[]", "[]", 1),
            *((f"k{i}", f"设备{i}", "共用简介", "[]", "[]", i) for i in range(28)),
            *((f"z{i:04}", f"编号{i}", f"说明{i}", "[]", "[]", 1) for i in range(500)),
        ])


def test_shadow_recall_and_order(tmp_path, baseline):
    engine = GraphEngine(tmp_path, settings=AppConfig())
    with closing(connect_graph(engine.paths)) as db:
        populate(db)
        cases = [
            "知识图谱", "语义网络", "图谱", "这是一张知识图谱", "abcdefghiX",
            "词法分析", "冷门标签", "ＳＴＲＡＳＳＥ", "SQLITE\tfts5", "图", "共用简介",
        ]
        expected_count = actual_count = 0
        for text in cases:
            args = (db, [entity(text)], 0.7)
            expected = baseline._match_nodes(engine, *args)
            actual = engine._match_nodes(*args)
            assert actual == expected and expected, text
            expected_count += len(expected)
            actual_count += len(actual)
        assert engine._match_nodes(db, [], 0.7, raw_query="查询语义网络") == baseline._match_nodes(
            engine, db, [], 0.7, raw_query="查询语义网络")
        print(f"shadow queries={len(cases)} hit recall={actual_count}/{expected_count}")


def test_transactional_index_and_truncation(tmp_path, baseline):
    config = AppConfig(entity_extraction={
        "candidate_l1": 2, "candidate_l2": 3, "candidate_l3": 1, "candidate_l4": 4,
    })
    engine = GraphEngine(tmp_path, settings=config)
    with closing(connect_graph(engine.paths)) as db:
        with db:
            db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,'Alpha','')",
                           [(str(i),) for i in range(12)])
        item = entity("Alpha")
        expected = baseline._match_nodes(engine, db, [item], 0.9)
        observed = engine._match_nodes(db, [item], 0.9)
        assert 2 <= len(observed) <= 4 < len(expected)
        assert expected[:len(observed)] == observed
        print(f"collision recall={len(observed)}/{len(expected)}")
        with db:
            db.execute("UPDATE nodes SET aliases=? WHERE node_id='9'", (json.dumps(["唯一"]),))
        db.execute("UPDATE nodes SET keyword='Different',aliases='[]' WHERE node_id='9'")
        assert not engine._match_nodes(db, [entity("唯一")], 0.85)
        db.rollback()
        assert engine._match_nodes(db, [entity("唯一")], 0.85)[0].node.node_id == "9"
        db.execute("DELETE FROM nodes WHERE node_id='9'")
        for table in ("node_terms", "node_grams"):
            assert not db.execute(f"SELECT 1 FROM {table} WHERE node_id='9'").fetchone()


def test_vector_candidates_are_bounded_and_not_a_score_override(tmp_path):
    config = AppConfig(entity_extraction={"candidate_l2": 1, "candidate_l3": 1, "candidate_l4": 2})
    engine = GraphEngine(tmp_path, settings=config)
    with closing(connect_graph(engine.paths)) as db:
        with db:
            db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')",
                           [("a", "abc"), ("b", "abcdefghij"), ("c", "无关")])
        item = entity("abcdefghiX")
        result = candidate_rows(db, [_entity_keys(item)], None, config.entity_extraction, ["b", "c"])
        assert {r["node_id"] for r in result} == {"a", "b"}
        assert not engine._match_nodes(db, [item], 0.89, vector_ids=["c"])
        hit, = engine._match_nodes(db, [item], 0.89, vector_ids=["b"])
        assert hit.node.node_id == "b" and hit.match_score == 0.9


def test_hybrid_reuses_existing_semantic_hits_once(tmp_path):
    config = _settings(tmp_path, query_planning={"mode": "off"},
                       entity_extraction={"candidate_l2": 1, "candidate_l3": 1})
    graph = GraphEngine(tmp_path, settings=config, entity_extractor=lambda _: [entity("abcdefghiX")])
    with closing(connect_graph(graph.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,?)",
                       [("a", "abc", "first"), ("b", "abcdefghij", "second")])
    rag = RAGEngine(tmp_path, settings=config, embedder=_embedding)
    rag.sync_entity_vectors([("b", "second")])
    hybrid = HybridEngine(tmp_path, settings=config, graph_engine=graph, rag_engine=rag)
    with (
        patch.object(rag, "search_entities", wraps=rag.search_entities) as search,
        patch.object(rag, "_embed_texts", wraps=rag._embed_texts) as embed,
        patch.object(rag.entity_index, "search", wraps=rag.entity_index.search) as faiss_search,
    ):
        result = hybrid.query("abcdefghiX", graph_confidence=0.89)
        assert search.call_count == embed.call_count == faiss_search.call_count == 1
        assert result["entities"][0]["node_id"] == "b"
        assert result["graph"]["hit_nodes"][0]["node_id"] == "b"


def test_popular_summary_prioritizes_global_fallback_order(tmp_path, baseline):
    engine = GraphEngine(tmp_path, settings=AppConfig())
    with closing(connect_graph(engine.paths)) as db:
        with db:
            db.executemany("""
                INSERT INTO nodes(node_id,keyword,summary,ref_count) VALUES(?,?,?,?)
            """, ((f"n{i:04}", f"设备{i}", "共同主题", i) for i in range(1200)))
        args = (db, [entity("共同主题")], 0.7)
        for iteration in range(2):
            expected = baseline._match_nodes(engine, *args)
            actual = engine._match_nodes(*args)
            assert len(expected) == 20 and expected == actual
            if not iteration:
                with db:
                    db.execute("UPDATE nodes SET ref_count=1500 WHERE node_id='n0000'")
        assert "n0000" in {item.node.node_id for item in actual}
        args = (db, [entity("设备11")], 0.7)
        expected = baseline._match_nodes(engine, *args)
        actual = engine._match_nodes(*args)
        assert len(expected) == 129 and len(actual) == 100
        assert set(actual).issubset(expected)
        assert actual[0] == expected[0]
        print(f"popular prefix recall={len(actual)}/{len(expected)}")


def test_vector_seeds_obey_traversal_limits_and_diagnostics(tmp_path):
    config = AppConfig(
        query_planning={"mode": "off"},
        entity_extraction={"candidate_l2": 1, "candidate_l3": 2},
        graph_traversal={"standard": {"start_nodes": 1, "max_depth": 1, "max_edges": 1}},
    )
    engine = GraphEngine(tmp_path, settings=config, entity_extractor=lambda _: [entity("abcdefghiX")])
    with closing(connect_graph(engine.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')", [
            ("a", "abc"), ("b", "abcdefghij"), ("c", "abcdefghik"), ("d", "Leaf"),
        ])
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES('e','b','to','d')")

    def ids():
        yield "b"
        yield "c"
        pytest.fail("超出 L3 预算")

    result = engine.query("abcdefghiX", confidence=0.89, depth=3, vector_candidates=ids)
    assert [n["node_id"] for n in result["hit_nodes"]] == ["b"]
    assert result["truncated"] and result["truncation_reasons"] == ["start_nodes", "max_edges"]
    assert result["truncation_reason"] == "max_edges" and result["neighbor_window_full"]
    assert (result["requested_depth"], result["effective_depth"]) == (3, 1)
    assert result["visited_nodes"] == 2 and result["visited_paths"] == 0
    assert result["visited_edges"] == result["candidate_edges"] == 1
    assert 0 < result["context_tokens"] <= config.graph_traversal.budget.context_tokens
    assert result["budget_profile"] == "standard"
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute("UPDATE nodes SET summary='明确超过一个词元的起点摘要' WHERE node_id IN ('b','c')")
    config.graph_traversal.standard.context_tokens = 1
    blocked = engine.query("abcdefghiX", confidence=0.89, depth=3, vector_candidates=ids)
    assert blocked["truncated"] and blocked["truncation_reasons"] == ["context_tokens"]
    assert blocked["context_tokens"] == blocked["visited_nodes"] == 0
    assert blocked["candidate_edges"] == blocked["visited_edges"] == blocked["visited_paths"] == 0
    assert not blocked["neighbor_window_full"]
