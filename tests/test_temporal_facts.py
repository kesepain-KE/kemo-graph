"""All fixtures are synthetic. No external Store or provider."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import pytest
import yaml

from api import create_app
from core.graph import Entity, GraphEngine
from core.retrieval import HybridEngine, execution
from core.retrieval.cache.keys import compute_state_hash
from core.service import KnowledgeBaseService
from core.settings import AppConfig
from core.storage import connect_graph, connect_rag, connect_sources, initialize_databases
from core.storage.current_graph import connect_current_graph, filter_candidates
from core.storage.facts import utc
from core.storage.schema import GRAPH_SCHEMA
from core.storage.temporal_schema import migrate_facts

START = "2020-01-01T00:00:00Z"
MID = "2021-01-01T00:00:00Z"
END = "2022-01-01T00:00:00Z"
FUTURE = "2090-04-01T00:00:00Z"


@pytest.fixture
def service(tmp_path):
    settings = AppConfig(log_dir=str(tmp_path / "log"), entity_extraction={"method": "rule"},
                         query_planning={"mode": "off"})
    config = tmp_path / "test.yaml"
    config.write_text(yaml.safe_dump(settings.model_dump(mode="json")), encoding="utf-8")
    owner = KnowledgeBaseService(settings=settings, config_path=config, data_dir=tmp_path / "data",
                                 external_dir=tmp_path / "markdown")
    initialize_databases(owner.data_dir, settings)
    return owner


@pytest.fixture
def client(service):
    with TestClient(create_app(config_path=service.config_path, data_dir=service.data_dir,
                               external_dir=service.external_dir)) as http:
        yield http


def legacy(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(GRAPH_SCHEMA)
        db.execute("INSERT INTO nodes(node_id,keyword,summary,created_at) VALUES('n','电脑','原始摘要',?)", (START,))
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('m','机型','另一摘要')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES('e','n','使用','m')")
        db.execute("INSERT INTO node_sources VALUES('n','s','h',0.3,'原话')")
        db.execute("INSERT INTO edge_sources VALUES('e','s','h',0.2)")


def test_migration_replay_and_rollback_to_untouched_copy(tmp_path):
    original = tmp_path / "pre.db"
    shadow = tmp_path / "shadow.db"
    legacy(original)
    before = original.read_bytes()
    with closing(sqlite3.connect(original)) as src, closing(sqlite3.connect(shadow)) as dst:
        src.backup(dst)
    migrate_facts(shadow)
    with closing(sqlite3.connect(shadow)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute("SELECT * FROM fact_versions ORDER BY fact_id").fetchall()
        assert [(r["kind"], r["source_id"], r["content_hash"], r["evidence_weight"], r["evidence"])
                for r in rows] == [("node", "s", "h", 0.3, "原话"), ("edge", "s", "h", 0.2, None)]
        for row in rows:
            assert row["recorded_basis"] == "migration" and utc(row["recorded_at"]) == row["recorded_at"]
            assert row["recorded_at"] != utc(START)
            assert all(row[key] is None for key in ("valid_from", "valid_until", "confidence",
                                                     "last_verified_at", "superseded_by"))
        migrate_facts(shadow)
        assert rows == db.execute("SELECT * FROM fact_versions ORDER BY fact_id").fetchall()
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert original.read_bytes() == before
    with closing(sqlite3.connect(original)) as rollback:
        assert rollback.execute("SELECT evidence FROM node_sources").fetchone() == ("原话",)
        assert not rollback.execute("SELECT 1 FROM sqlite_master WHERE name='fact_versions'").fetchone()


def test_migration_failure_rolls_back_ddl_and_rows(tmp_path):
    path = tmp_path / "broken.db"
    legacy(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO edge_sources VALUES('orphan','s','h',0.7)")
    with pytest.raises(sqlite3.IntegrityError):
        migrate_facts(path)
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'fact_%'").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM node_sources").fetchone()[0] == 1
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES('orphan','m','有','n')")
    migrate_facts(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM fact_versions").fetchone()[0] == 3


def test_undated_source_is_not_validity_and_readonly_does_not_migrate(service):
    with closing(connect_sources(service.paths)) as db, db:
        db.execute("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash,
                      created_at,updated_at) VALUES('s','a','a','p','h',?,?)""", (START, MID))
    node = service.graph.create_node("偏好配置", "摘要", source_id="s", content_hash="h")
    detail = service.get_node(node["node_id"])["sources"][0]
    assert detail["source_record_created_at"] == START and detail["source_record_updated_at"] == MID
    assert detail["fact"]["valid_from"] is None and detail["fact"]["confidence"] is None
    assert service.facts.query()["items"] == service.facts.query(mode="at", at=END)["items"] == []
    assert service.graph.search_nodes("偏好配置")["total"] == 1
    service.context.paths = replace(service.paths, read_only=True)
    assert service.facts.query(mode="history")["items"] == [detail["fact"]]
    with pytest.raises(PermissionError):
        service.facts.archive_expired()


def test_http_versions_edge_target_change_and_retrieval(client, service):
    user, old, new = [service.graph.create_node(name, name)["node_id"] for name in ("用户", "旧设备", "新设备")]
    base = dict(source_node_id=user, relation="使用", evidence_weight=0.7)
    first = client.post("/api/v1/relations", json=dict(
        **base, target_node_id=old, temporal={"valid_from": "2020-01-01T08:00:00+08:00",
                                             "confidence": 0.6, "last_verified_at": MID},
    )).json()["data"]
    one = first["fact"]
    assert one["valid_from"] == utc(START) and one["last_verified_at"] == utc(MID)
    assert one["confidence"] == 0.6 and one["evidence_weight"] == 0.7
    assert one["recorded_at"] != one["valid_from"]
    second = client.post("/api/v1/relations", json=dict(
        **base, target_node_id=new, temporal={"valid_from": MID, "supersedes": one["fact_id"]},
    )).json()["data"]
    two = second["fact"]
    prior = service.get_relation(first["edge_id"])["sources"][0]["fact"]
    assert prior["valid_until"] == utc(MID) and prior["status"] == "historical"
    assert prior["superseded_by"] == two["fact_id"]
    for instant, expected in ((START, prior), ("2020-12-31T23:59:59.999999Z", prior),
                              ("2021-01-01T08:00:00+08:00", two)):
        result = client.get("/api/v1/facts", params={"mode": "at", "at": instant}).json()
        assert result["data"]["items"] == [expected]
    assert client.get("/api/v1/facts").json()["data"]["items"] == [two]
    engine = GraphEngine(service.data_dir, settings=service.settings)
    expanded, edges = engine.expand_from_nodes([user], depth=1)
    assert [e["edge_id"] for e in edges] == [second["edge_id"]]
    assert [n["node_id"] for n in expanded] == [new]
    page = service.facts.query(mode="changes", since=MID, until=END)
    assert [(i["fact_id"], i["change_type"]) for i in page["items"]] == [
        (one["fact_id"], "end"), (two["fact_id"], "start")]


def test_dispute_invalid_archive_cache_and_fts(client, service):
    node = client.post("/api/v1/nodes", json={"keyword": "模型偏好", "summary": "选用甲",
                                             "temporal": {"valid_from": START}}).json()["data"]
    nid, fid = node["node_id"], node["fact"]["fact_id"]
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("INSERT INTO groups(group_id,summary) VALUES('g','不应泄露')")
        db.execute("INSERT INTO group_nodes VALUES('g',?)", (nid,))
    assert service.graph.search_nodes("模型偏好")["total"] == 1
    assert service.query_graph("模型偏好")["hit_nodes"]
    for status, visible in (("disputed", False), ("current", True), ("invalid", False)):
        changed = client.patch(f"/api/v1/facts/{fid}", json={"status": status})
        assert changed.json()["data"]["status"] == status
        assert bool(service.facts.query()["items"]) == visible
        assert bool(service.facts.query(mode="at", at=MID)["items"]) == visible
        assert bool(service.graph.search_nodes("模型偏好")["total"]) == visible
        assert bool(service.query_graph("模型偏好")["hit_nodes"]) == visible
        entities, groups = filter_candidates(service.paths, [{"node_id": nid}], [{"group_id": "g"}])
        assert bool(entities) == bool(groups) == visible
    assert client.patch(f"/api/v1/facts/{fid}", json={"status": "current"}).is_error
    events = service.facts.query(mode="changes", since=END, until=FUTURE)["items"]
    assert [i["new_status"] for i in events if i["fact_id"] == fid] == ["disputed", "current", "invalid"]
    expired = service.graph.create_node("过期测试", "仍可追溯", temporal={"valid_from": START, "valid_until": MID})
    assert not service.facts.query()["items"]
    assert client.post("/api/v1/facts/archive-expired").json()["data"]["archived"] == 1
    assert service.facts.archive_expired()["archived"] == 0
    assert service.get_node(expired["node_id"])["sources"][0]["fact"]["status"] == "historical"
    assert service.facts.query(mode="at", at=START)["items"][0]["fact_id"] == expired["fact"]["fact_id"]


def test_future_successor_and_cache_boundary_without_writes(service):
    node = service.graph.create_node("定时切换", "摘要", temporal={"valid_from": START})
    old = node["fact"]
    new = service.facts.record(kind="node", subject_id=node["node_id"], source_id="manual",
                               valid_from=FUTURE, supersedes=old["fact_id"])
    assert [i["fact_id"] for i in service.facts.query()["items"]] == [old["fact_id"]]
    assert service.facts.query(mode="at", at=FUTURE)["items"][0]["fact_id"] == new["fact_id"]
    before = compute_state_hash(service.paths, service.settings)
    with patch("core.retrieval.cache.keys.now_utc", return_value=utc(FUTURE)):
        assert compute_state_hash(service.paths, service.settings) != before


def test_cross_lineage_and_rollback(service, client):
    first = service.graph.create_node("第一节点", "旧", temporal={"valid_from": START})["fact"]
    other = service.graph.create_node("第二节点", "新", temporal={"valid_from": MID})["fact"]
    invalid = dict(kind="node", subject_id=other["subject_id"], source_id="manual",
                   valid_from=END, supersedes=first["fact_id"])
    assert client.post("/api/v1/facts", json=invalid).is_error
    before = service.facts.query(mode="history")
    with pytest.raises(ValueError, match="谱系"):
        service.graph.create_node("不应提交", "失败", temporal={"valid_from": END, "supersedes": first["fact_id"]})
    assert service.graph.search_nodes("不应提交")["total"] == 0
    with closing(connect_graph(service.paths)) as db, db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE fact_versions SET superseded_by=? WHERE fact_id=?",
                       (other["fact_id"], first["fact_id"]))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE fact_versions SET valid_until=? WHERE fact_id=?", (utc(START), other["fact_id"]))
    assert service.facts.query(mode="history") == before
    assert client.post("/api/v1/facts", json={**invalid, "source_id": "none"}).status_code == 404


@pytest.mark.parametrize("period", [
    {"valid_from": END, "valid_until": MID}, {"valid_from": None}, {"valid_from": "2020-01-01T00:00:00"},
    {"valid_from": "2020-02-30T00:00:00Z"}, {"valid_from": START, "confidence": 1.1},
    {"valid_from": START, "status": "historical"}, {"valid_from": START, "recorded_at": END},
    {"valid_from": START, "supersedes": 9876},
    {"valid_from": START, "last_verified_at": "bad"}, {"valid_from": START, "superseded_by": 99},
])
def test_invalid_create_is_atomic(client, service, period):
    response = client.post("/api/v1/nodes", json={"keyword": "测试", "summary": "失败", "temporal": period})
    assert 400 <= response.status_code < 500
    assert service.facts.query(mode="history")["items"] == []
    assert service.get_full_graph()["nodes"] == []


def test_paging_ties_zero_length_and_query_validation(client, service):
    for label in ("设备甲", "设备乙", "设备丙"):
        node = service.graph.create_node(label, "摘要")
        response = client.post("/api/v1/facts", json={
            "kind": "node", "subject_id": node["node_id"], "source_id": "manual",
            "valid_from": MID, "valid_until": MID if label == "设备丙" else None,
        })
        assert response.status_code == 200
    assert len(service.facts.query(mode="at", at=MID)["items"]) == 2
    for args in ({}, {"mode": "at", "at": MID}, {"mode": "changes", "since": MID, "until": END},
                 {"mode": "history"}):
        whole = service.facts.query(**args)["items"]
        assert len(whole) >= 2
        for index, item in enumerate(whole):
            page = client.get("/api/v1/facts", params=dict(**args, limit=1, offset=index)).json()["data"]
            assert page["items"] == [item] and page["has_more"] == (index + 1 < len(whole))
    assert len(service.facts.query(mode="changes", since=START, until=MID)["items"]) == 0
    for args in ({"mode": "at"}, {"at": MID}, {"mode": "history", "since": START},
                 {"mode": "changes", "since": START}, {"mode": "changes", "since": MID, "until": MID}):
        assert client.get("/api/v1/facts", params=args).is_error


def test_current_weights_follow_effective_version_not_latest_binding(service):
    user, device = [service.graph.create_node(name, name)["node_id"] for name in ("用户", "设备")]
    args = dict(source_node_id=user, target_node_id=device, relation="使用")
    old = service.graph.create_relation(**args, evidence_weight=0.2, temporal={"valid_from": START})
    service.graph.create_relation(**args, evidence_weight=0.9, content_hash="next",
                                  temporal={"valid_from": FUTURE, "supersedes": old["fact"]["fact_id"]})
    service.graph.create_relation(**args, evidence_weight=1, source_id="disputed",
                                  temporal={"valid_from": START, "status": "disputed"})
    engine = GraphEngine(service.data_dir, settings=service.settings)
    _, edges = engine.expand_from_nodes([user], depth=1)
    assert edges[0]["weight"] == 0.2 and edges[0]["support_count"] == 1
    with patch("core.storage.current_graph.now_utc", return_value=utc(FUTURE)):
        assert engine.expand_from_nodes([user], depth=1)[1][0]["weight"] == 0.9


def test_null_weight_does_not_inherit_future_binding(service):
    root, leaf = [service.graph.create_node(name, name)["node_id"] for name in ("Root", "Leaf")]
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES('e',?,'to',?)",
                   (root, leaf))
        db.execute("INSERT INTO edge_sources VALUES('e','manual','old',NULL)")
    prior = service.facts.record(kind="edge", subject_id="e", source_id="manual", valid_from=START)
    service.graph.create_relation(root, "to", leaf, 0.9, content_hash="new",
                                  temporal={"valid_from": FUTURE, "supersedes": prior["fact_id"]})
    with closing(connect_current_graph(service.paths)) as db:
        assert db.execute("SELECT weight FROM main.edges").fetchone()[0] == 0.9
        assert tuple(db.execute("SELECT weight,support_count FROM temp.edges").fetchone()) == (None, 1)


def test_detached_binding_is_not_recalled_and_undated_dispute_cannot_revive(service):
    node = service.graph.create_node("设备型号", "测试")
    implicit = service.facts.query(mode="history")["items"][0]
    service.facts.change_status(implicit["fact_id"], "disputed")
    service.facts.record(kind="node", subject_id=node["node_id"], source_id="manual", valid_from=START)
    with pytest.raises(ValueError):
        service.facts.change_status(implicit["fact_id"], "current")
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('m','另一节点','摘要')")
        db.execute("UPDATE node_sources SET node_id='m',source_id='other' WHERE node_id=?", (node["node_id"],))
        assert db.execute("SELECT count(*) FROM fact_versions WHERE source_id='manual'").fetchone()[0] == 2
    assert service.facts.query()["items"] == []
    assert service.facts.query(mode="history", source_id="manual")["items"] == []
    assert not service.graph.search_nodes("设备型号")["nodes"]
    assert service.facts.query(mode="history")["items"][0]["source_id"] == "other"


def test_cached_graph_expires_without_writes(service):
    service.graph.create_node("临时设备", "短期使用", temporal={"valid_from": START, "valid_until": FUTURE})
    assert service.query_graph("临时设备")["hit_nodes"]
    with patch("core.retrieval.cache.keys.now_utc", return_value=utc(FUTURE)), patch(
        "core.storage.current_graph.now_utc", return_value=utc(FUTURE)
    ):
        assert not service.query_graph("临时设备")["hit_nodes"]


def test_reinsert_updates_undated_evidence_without_replay_duplicates(service):
    node = service.graph.create_node("设备证据", "原来", source_id="s", content_hash="old")
    with closing(connect_graph(service.paths)) as db, db:
        for _ in range(2):
            db.execute("INSERT OR REPLACE INTO node_sources VALUES(?, 's', 'new', 0.8, '更正')",
                       (node["node_id"],))
    items = service.facts.query(mode="history", source_id="s")["items"]
    assert [(row["content_hash"], row["status"], row["evidence"]) for row in items] == [
        ("old", "historical", None), ("new", "current", "更正")]
    assert all(row["valid_from"] is None and row["confidence"] is None for row in items)
    migrate_facts(service.paths.graph_db)
    assert service.facts.query(mode="history", source_id="s")["items"] == items


def test_only_undated_snapshot_is_hidden_after_unbinding(service):
    node = service.graph.create_node("孤立设备", "旧记录")
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("DELETE FROM node_sources WHERE node_id=?", (node["node_id"],))
        assert db.execute("SELECT count(*) FROM fact_versions").fetchone()[0] == 1
    assert not service.facts.query(mode="history")["items"]
    assert not service.graph.search_nodes("孤立设备")["nodes"]
    assert not service.query_graph("孤立设备")["hit_nodes"]
    assert filter_candidates(service.paths, [node], []) == ([], [])


def test_temporal_neighbor_window_charges_hidden_edges_and_preserves_order(service):
    root, a, b, c, d = [service.graph.create_node(k, k)["node_id"] for k in ("Root", "AA", "BB", "CC", "DD")]
    old = service.graph.create_relation(root, "使用", a, 0.2, temporal={"valid_from": START})
    service.graph.create_relation(root, "使用", a, 0.99, content_hash="next",
                                  temporal={"valid_from": FUTURE, "supersedes": old["fact"]["fact_id"]})
    service.graph.create_relation(root, "使用", b, 1, temporal={"valid_from": FUTURE})
    service.graph.create_relation(root, "使用", c, 0.6)
    service.graph.create_relation(root, "使用", d, 1)
    with closing(connect_current_graph(service.paths)) as db:
        edges = db.execute("""
            SELECT e.rowid, v.rowid FROM main.edges e LEFT JOIN temp.edges v ON e.edge_id=v.edge_id
            ORDER BY e.rowid
        """).fetchall()
        assert len(edges) == 4
        assert [row[1] for row in edges] == [edges[0][0], None, edges[2][0], edges[3][0]]
    budget = service.settings.graph_traversal.budget
    budget.max_edges, budget.per_node = 3, 3
    engine = GraphEngine(service.data_dir, settings=service.settings)
    result = engine.query("Root", depth=3, direction="both")
    assert result["truncated"] and result["neighbor_window_full"]
    assert result["truncation_reasons"] == ["per_node", "max_edges"]
    assert result["truncation_reason"] == "max_edges"
    assert (result["requested_depth"], result["effective_depth"]) == (3, 2)
    assert (result["visited_nodes"], result["visited_edges"], result["candidate_edges"]) == (3, 2, 3)
    assert [(e["target_node_id"], e["weight"], e["support_count"]) for e in result["edges"]] == [
        (c, 0.6, 1), (a, 0.2, 1)]
    assert result["context_tokens"] <= budget.context_tokens
    with patch("core.storage.current_graph.now_utc", return_value=utc(FUTURE)):
        later = engine.expand_from_nodes([root], depth=1, direction="forward")
    assert [edge["target_node_id"] for edge in later[1]] == [b, a, c]
    assert later[1][1]["weight"] == 0.99 and later[1][1]["support_count"] == 1


def test_bounded_matching_keeps_late_exact_and_fts_alias(service):
    from core.graph import engine as graph_module

    service.settings.graph_traversal.budget.max_nodes = 5
    with closing(connect_graph(service.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'x')",
                       ((str(i), f"noise{i}") for i in range(500)))
    target = service.graph.create_node("Zeta", "x", aliases=["RareAlias"], temporal={"valid_from": START})
    engine = GraphEngine(service.data_dir, settings=service.settings)
    with patch.object(graph_module, "_indexed_nodes", wraps=graph_module._indexed_nodes) as index:
        assert engine.query("Zeta")["hit_nodes"][0]["node_id"] == target["node_id"]
        assert service.graph.search_nodes("RareAlias")["total"] == 1
        assert engine.query("RareAlias")["hit_nodes"][0]["node_id"] == target["node_id"]
        assert all(len(call.args[0]) <= 5 for call in index.call_args_list)
    service.facts.change_status(target["fact"]["fact_id"], "invalid")
    assert not engine.query("RareAlias")["hit_nodes"]


def test_hybrid_filters_inside_shared_tasks_and_checks_candidate_source(service):
    root = service.graph.create_node("Alpha", "a", source_id="live", content_hash="h", temporal={"valid_from": START})["node_id"]
    hidden = service.graph.create_node("Beta", "b", temporal={"valid_from": FUTURE})["node_id"]
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES(?,'old','h')", (root,))
        db.execute("INSERT INTO groups(group_id,summary) VALUES('g','masked')")
        db.execute("INSERT INTO group_nodes VALUES('g',?)", (hidden,))
    service.facts.record(kind="node", subject_id=root, source_id="old", valid_from=START, valid_until=MID)
    with closing(connect_rag(service.paths)) as db, db:
        db.executemany("INSERT INTO chunks(chunk_id,source_id,content_hash,section_id,content) "
                       "VALUES(?,?,'h','chapter','x')",
                       [("hit", "live"), ("past", "old"), ("outside", "live"),
                        ("peer", "live"), ("past-peer", "old")])
        db.executemany("""
            INSERT INTO chunk_nodes(chunk_id,node_id,section_id,evidence_type,weight,char_start,char_end,evidence_text)
            VALUES(?,?,'chapter','direct',1,0,1,'x')
        """, [(key, root) for key in ("hit", "past", "outside")])
    graph = GraphEngine(service.data_dir, settings=service.settings,
                        entity_extractor=lambda _: [Entity("Alpha", "concept", "Alpha", [], 1.0)])
    rag = Mock(paths=service.paths)
    rag.prepare_query.return_value.plan = None
    rag.search_entities.return_value = [{"node_id": root}, {"node_id": hidden}]
    rag.search_communities.return_value = [{"group_id": "g"}]
    rag.query.side_effect = lambda text, **kw: kw["score_multipliers"]({"hit", "past", "peer", "past-peer"})
    engine = HybridEngine(settings=service.settings, graph_engine=graph, rag_engine=rag)
    with (
        patch.object(execution.HYBRID_POOL, "submit", wraps=execution.HYBRID_POOL.submit) as submitted,
        patch.object(engine, "get_anchored_chunk_ids", side_effect=AssertionError("全量锚点")),
        patch("core.storage.current_graph.now_utc", side_effect=[utc(END)]) as clock,
    ):
        result = engine.query("Alpha")
    assert submitted.call_count == 5
    clock.assert_called_once()
    for call in (rag.prepare_query, rag.query, rag.search_entities, rag.search_communities):
        call.assert_called_once()
    factor = service.settings.hybrid_enhancement_factor
    assert result["rag"] == {"hit": factor, "peer": 1 + (factor - 1) * 0.5}
    assert engine._anchor_weights({root}) == {"hit": 1, "outside": 1, "peer": 0.5}
    assert result["entities"] == [{"node_id": root}] and not result["communities"]


def test_legacy_portable_hash_and_graph_do_not_migrate(tmp_path):
    from core.storage import get_database_paths

    paths = replace(get_database_paths(tmp_path), read_only=True)
    paths.graph_dir.mkdir()
    legacy(paths.graph_db)
    original = paths.graph_db.read_bytes()
    assert compute_state_hash(paths, AppConfig())
    with closing(connect_current_graph(paths)) as db:
        assert db.execute("SELECT count(*) FROM nodes").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='fact_versions'").fetchone()
    assert paths.graph_db.read_bytes() == original


def test_time_boundary_plan_and_optional_evidence_fingerprint(service):
    service.graph.create_node("缓存规划", "x", temporal={"valid_from": START, "valid_until": FUTURE})
    statements = []

    def traced(paths):
        db = connect_graph(paths)
        db.set_trace_callback(statements.append)
        return db

    before = compute_state_hash(service.paths, service.settings)
    with patch("core.retrieval.cache.keys.connect_graph", traced):
        assert compute_state_hash(service.paths, service.settings) == before
    sql, = [s for s in statements if "max(valid_from)" in s]
    with closing(connect_graph(service.paths)) as db:
        plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql))
    assert "fact_current_start" in plan and "fact_current_end" in plan
    assert "SCAN fact_" not in plan
    with closing(connect_rag(service.paths)) as db, db:
        assert "char_start" in {r[1] for r in db.execute("PRAGMA table_info(chunks)")}
        assert "evidence_type" in {r[1] for r in db.execute("PRAGMA table_info(chunk_nodes)")}
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('c','s','x')")
        db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES('c','n')")
    state = compute_state_hash(service.paths, service.settings)
    for sql in ("UPDATE chunks SET char_start=4", "UPDATE chunk_nodes SET evidence_type='direct'"):
        with closing(connect_rag(service.paths)) as db, db:
            db.execute(sql)
        new = compute_state_hash(service.paths, service.settings)
        assert new != state
        state = new

def test_stale_direct_does_not_mask_current_section_or_cross_versions(service):
    first = service.graph.create_node("First", "x", source_id="s", content_hash="one",
                                      temporal={"valid_from": START})
    second = service.graph.create_node("Second", "x", source_id="s", content_hash="two",
                                       temporal={"valid_from": START})
    a, b = first["node_id"], second["node_id"]
    with closing(connect_graph(service.paths)) as db, db:
        db.execute("UPDATE node_sources SET content_hash='two' WHERE node_id=?", (a,))
    service.facts.record(kind="node", subject_id=a, source_id="s", valid_from=FUTURE,
                         supersedes=first["fact"]["fact_id"])
    with closing(connect_rag(service.paths)) as db, db:
        db.executemany("INSERT INTO chunks(chunk_id,source_id,content_hash,section_id,content) "
                       "VALUES(?,'s',?,'chapter','x')",
                       [("early", "one"), ("later", "two"), ("peer", "two")])
        db.executemany("""
            INSERT INTO chunk_nodes(chunk_id,node_id,section_id,evidence_type,weight,char_start,char_end,evidence_text)
            VALUES(?,?,'chapter','direct',1,0,1,'x')
        """, [("early", a), ("later", a), ("peer", b)])
    engine = HybridEngine(settings=service.settings, graph_engine=Mock(paths=service.paths),
                          rag_engine=Mock(paths=service.paths))
    for instant, expected in ((END, {"early": 1, "later": 0.5, "peer": 1}),
                              (FUTURE, {"later": 1, "peer": 1})):
        with patch("core.storage.current_graph.now_utc", return_value=utc(instant)):
            assert engine._candidate_anchors({"early", "later", "peer"}, {a, b}) == expected
            assert engine._anchor_weights({a, b}) == expected


def test_fts_recovers_pending_alias_outside_fallback_window(service):
    from core.graph.search import prepare_node_search
    from core.storage.fulltext import load_simple

    service.settings.entity_extraction.candidate_l2 = 1
    service.settings.graph_traversal.budget.max_nodes = 1
    # External FTS-capable writer without the application term replay triggers.
    with closing(sqlite3.connect(service.paths.graph_db)) as db, db:
        load_simple(db)
        prepare_node_search(db)
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('a','Noise','')")
        db.execute("INSERT INTO nodes(node_id,keyword,summary,aliases) VALUES('z','Target','','[\"Needle\"]')")
        db.execute("INSERT INTO node_sources VALUES('z','s','hash',1,NULL)")
        assert db.execute("SELECT count(*) FROM node_terms_pending").fetchone()[0] == 2
        assert not db.execute("SELECT 1 FROM node_terms").fetchone()
        assert not db.execute("SELECT 1 FROM node_grams").fetchone()
    engine = GraphEngine(service.data_dir, settings=service.settings)
    hit, = engine.match_nodes([Entity("Needle", "concept", "Needle", [], 1.0)])
    assert hit["node_id"] == "z"
