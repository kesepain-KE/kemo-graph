"""同一组合成图上的 SQLite / B0 查询契约。"""
from contextlib import closing, contextmanager
import sqlite3
from unittest.mock import call, create_autospec

import pytest

from core.graph import Entity, GraphEngine, GraphIntegrityError
from core.graph import engine as module
from core.graph.matching import _entity_keys
from core.graph.recall import candidate_rows
from core.graph.repository import RepositoryRows
from core.graph.search import prepare_node_search
from core.settings import AppConfig
from core.storage import connect_graph
from core.storage.contracts.repository import (
    Boundary, Edge, EdgeLink, GraphRepository, Group, Neighbor, Neighbors, Node, Pin,
    ProjectionPending, Read, RevisionChanged, Revisions, Term,
)
from core.storage.lite_repository import LiteFactory


def entity(text, confidence=1.0):
    return Entity(text, "concept", text, [], confidence)


def extract(chunks):
    return [entity(chunks[0])]


ROOT = Node(node_id="z", keyword="Root", summary="入口", aliases='["起点"]', tags='["测试"]',
            weight=2.5, ref_count=7)
LEAF = Node(node_id="m", keyword="Alpha", summary="叶", weight=0.5)
EDGE = Edge(edge_id="e1", source_node_id="z", relation="special", target_node_id="m",
            weight=0.4, support_count=3)
GROUP = Group(group_id="ga", summary="甲", node_count=2, edge_count=1)


def put_graph(graph):
    for node in (
        ROOT, LEAF,
        Node(node_id="b", keyword="Beta", summary="Root 的摘要"),
        Node(node_id="a", keyword="Tip", summary="末端"),
        Node(node_id="p", keyword="上游", summary="入边"),
        Node(node_id="x", keyword="abcdefghij", summary="模糊"),
    ):
        graph.put_node(node, create=True)
    graph.put_edge(EDGE)
    for key, left, right, weight in (
        ("e2", "z", "b", 0.9), ("e3", "m", "a", 0.7),
        ("e4", "p", "z", 0.6), ("e5", "b", "z", 0.3), ("e6", "b", "b", 0.1),
    ):
        graph.put_edge(Edge(edge_id=key, source_node_id=left, relation="关联",
                            target_node_id=right, weight=weight, support_count=2))
    graph.put_group(Group(group_id="gb", summary="乙", edge_count=2), ["z", "b"])
    graph.put_group(GROUP, ["z", "m"])


@pytest.fixture
def pair(tmp_path):
    settings = AppConfig()
    with LiteFactory.open(settings, tmp_path) as unit:
        unit.initialize()
        sql = GraphEngine(tmp_path, settings=settings, entity_extractor=extract)
        with unit.write({"graph"}) as tx:
            put_graph(tx.graph)
            unit.publish()
        yield sql, GraphEngine(factory=unit, settings=settings, entity_extractor=extract)


def outputs(engine):
    result = engine.query("Root", depth=3)
    assert [n["node_id"] for n in result["hit_nodes"]] == ["z"]
    assert result["candidate_edges"] > result["visited_edges"] > 0
    assert result["groups"] == engine.get_groups(["z", "m", "z"])
    assert [g["group_id"] for g in result["groups"]] == ["ga", "gb"]
    reverse = engine.query("Tip", depth=2, direction="backward")
    assert reverse["paths"] == [{
        "text": "Root->[special]->Alpha->[关联]->Tip", "node_ids": ["z", "m", "a"],
        "edge_ids": ["e1", "e3"], "weight": 0.4, "depth": 2,
    }]
    expansion = engine.expand_from_nodes(["z", "z", "m"], depth=3)
    hits = []
    for term, score in (("Root", 1.0), ("起点", 0.9), ("abcdefghiX", 0.9), ("lph", 0.85)):
        match, = engine.match_nodes([entity(term)], 0.85)
        assert match["match_score"] == score
        hits.append(match)
    return result, reverse, expansion, expansion.stats, hits, engine.get_groups(["z"])


def test_all_public_results(pair):
    sql, repo = pair
    assert outputs(repo) == outputs(sql)
    for engine in pair:
        assert engine.get_groups([]) == engine.get_groups(["x"]) == []
        assert engine.expand_from_nodes([], depth=1) == ([], [])
        with pytest.raises(GraphIntegrityError, match="absent, unknown"):
            engine.expand_from_nodes(["z", "unknown", "absent"], depth=1)


def test_candidate_order_pending_fts_and_raw_query(pair, caplog):
    sql, repo = pair
    with closing(sqlite3.connect(sql.paths.graph_db)) as raw, raw:
        raw.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('outside','外部','外写')")
    with closing(connect_graph(sql.paths)) as db:
        prepare_node_search(db)
    terms = [entity("外部"), entity("起点"), entity("lph")]
    args = (list(map(_entity_keys, terms)), "Beta", sql.settings.entity_extraction, ["x"])
    with closing(connect_graph(sql.paths)) as db, repo._factory.snapshot() as read:
        expected = [(r["keyword"], r["node_id"]) for r in candidate_rows(db, *args)]
        rows = candidate_rows(RepositoryRows(read.graph), *args)
        assert [(r.keyword, r.node_id) for r in rows] == expected == sorted(expected)
        assert read.graph.pending(10) == ("outside",)
    caplog.clear()
    matches = repo.match_nodes(terms)
    assert "未重放" in caplog.text
    assert matches == sql.match_nodes(terms) and any(r["node_id"] == "outside" for r in matches)
    sql._entity_extractor = repo._entity_extractor = lambda _: []
    result = repo.query("Root special")
    assert result == sql.query("Root special")
    assert result["hit_nodes"][0]["node_id"] == "z"
    assert result["edges"][0]["edge_id"] == "e1"


def test_zero_threshold_uses_insertion_order_before_keyword_sort(pair):
    sql, repo = pair
    sql.settings.entity_extraction.candidate_l4 = 2
    expected = sql.match_nodes([entity("不存在")], 0)
    assert [r["node_id"] for r in expected] == ["m", "z"]
    assert repo.match_nodes([entity("不存在")], 0) == expected


def test_heavy_position_probe_without_server():
    pytest.importorskip("psycopg")
    pytest.importorskip("psycopg_pool")
    from test_heavy_graph_repository import Script
    from core.storage.contracts.repository import StorageError

    db = Script()
    rows = RepositoryRows(db.graph())
    db.expect("to_regclass", {"present": True})
    db.expect("SELECT node_id FROM node_order ORDER BY pos LIMIT %s", [{"node_id": "z"}, {"node_id": "m"}])
    assert rows.indexed() and tuple(rows.head(2)) == ("z", "m")
    assert [params for _, params in db.calls] == [("node_terms",), (2,)]
    with pytest.raises(StorageError, match="v3"):
        tuple(RepositoryRows(db.graph(version=2)).head(2))


def test_read_only_legacy_uses_bounded_alias_fallback(pair, caplog):
    sql, _ = pair
    sql.settings.entity_extraction.legacy_scan_limit = 2
    with closing(sqlite3.connect(sql.paths.graph_db)) as db, db:
        db.execute("UPDATE nodes SET aliases='[]' WHERE aliases IS NULL")
        db.execute("ALTER TABLE node_terms RENAME TO old_terms")
    expected = sql.match_nodes([entity("起点")])
    assert [row["node_id"] for row in expected] == ["z"]
    caplog.clear()
    before = sql.paths.graph_db.read_bytes()
    with LiteFactory.open(sql.settings, sql.paths.data_dir, read_only=True) as unit:
        engine = GraphEngine(settings=sql.settings, factory=unit)
        assert engine.match_nodes([entity("起点")]) == expected
    assert "degraded" in caplog.text and "limit=2 truncated=True" in caplog.text
    assert sql.paths.graph_db.read_bytes() == before


def test_summary_limit_confidence_and_group_budget(pair):
    sql, repo = pair
    with closing(connect_graph(sql.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary,ref_count) VALUES(?,?,?,?)",
                       [(f"s{i}", f"name{i}", "深海探索", i) for i in range(26)])
    matches = repo.match_nodes([entity("深海")], 0.7)
    assert len(matches) == 20 and matches == sql.match_nodes([entity("深海")], 0.7)
    assert repo.match_nodes([entity("深海", 0.5)], 0.7) == []
    assert repo.match_nodes([entity("起点", 0.1)], 0.85) == sql.match_nodes([entity("起点")], 0.85)
    budget = sql.settings.graph_traversal.budget
    budget.start_nodes = 1
    budget.max_nodes = 1
    budget.context_tokens = sql.query("Root")["context_tokens"] - 1
    result = repo.query("Root")
    assert result == sql.query("Root") and len(result["groups"]) == 1
    assert result["truncation_reasons"] == ["max_nodes", "context_tokens"]


@pytest.mark.parametrize("direction", ["forward", "backward", "both"])
def test_hub_windows_and_truncation(pair, direction):
    sql, repo = pair
    budget = sql.settings.graph_traversal.budget
    budget.max_edges = budget.per_node = 7
    with closing(connect_graph(sql.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')",
                       [(str(i), f"leaf{i}") for i in range(256)])
        db.executemany("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id,weight) "
                       "VALUES(?,'z','links',?,?)", [(f"h{i}", str(i), i) for i in range(256)])
    args = dict(depth=3, direction=direction)
    result = repo.query("Root", **args)
    assert result == sql.query("Root", **args)
    if direction != "backward":
        assert result["candidate_edges"] == 7
        assert result["truncation_reasons"] == ["per_node", "max_edges"]
    left, right = (engine.expand_from_nodes(["z"], **args) for engine in pair)
    assert left == right and left.stats == right.stats


def test_hidden_edge_still_consumes_window(pair):
    sql, repo = pair
    with repo._factory.write({"graph"}) as tx:
        graph = tx.graph
        graph.bind([], [EdgeLink(edge_id="e1", source_id="s", content_hash="h")], "replace")
        fact, = graph.latest("edge", "e1")
        graph.status(fact.fact_id, "invalid")
        repo._factory.publish()
    sql.settings.graph_traversal.budget.per_node = 2
    result = repo.query("Root", depth=1, direction="forward")
    assert result == sql.query("Root", depth=1, direction="forward")
    assert result["candidate_edges"] == 2 and [e["edge_id"] for e in result["edges"]] == ["e2"]
    assert [g["group_id"] for g in result["groups"]] == ["gb"]


class FakeFactory:
    def __init__(self):
        self.events = []
        self.graph = create_autospec(GraphRepository, instance=True, spec_set=True)
        self.graph.exact.return_value = [Term(normalized_term="root", node_id="z",
                                              term_type="keyword", weight=1)]
        self.graph.prefix.return_value = self.graph.postings.return_value = ()
        self.graph.text_ids.return_value = self.graph.pending.return_value = ()
        self.graph.nodes.return_value = (ROOT,)
        self.graph.groups.return_value = (GROUP,)
        self.graph.window.side_effect = self.window
        self.failure = None

    @staticmethod
    def window(anchor, side, limit, after):
        assert anchor == "z"
        if side == "backward":
            return Neighbors(items=(), examined=0)
        if after is None:
            return Neighbors(items=(), examined=2, after="opaque")
        item = Neighbor(edge=EDGE, node=LEAF, side="forward", current=True)
        return Neighbors(items=(item,), examined=1, after="next")

    @contextmanager
    def snapshot(self):
        self.events.append("open")
        self.pin = Pin(rev=Revisions("store", 1, 2, 3, 4), at="2026-01-01T00:00:00Z",
                       boundary=Boundary(), projections={})
        try:
            yield Read(pin=self.pin, graph=self.graph, sources=None, rag=None)
        finally:
            self.events.append("close")

    def verify(self, pin):
        assert self.events[-1] == "close" and pin is self.pin
        self.events.append("verify")
        if self.failure:
            raise self.failure


def test_fake_graph_payload_matches_sqlite(tmp_path):
    settings = AppConfig()
    sql = GraphEngine(tmp_path, settings=settings, entity_extractor=extract)
    with closing(connect_graph(sql.paths)) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary,aliases,tags,weight,ref_count) "
                       "VALUES(:node_id,:keyword,:summary,:aliases,:tags,:weight,:ref_count)",
                       [vars(ROOT), vars(LEAF)])
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id,weight,support_count) "
                   "VALUES(:edge_id,:source_node_id,:relation,:target_node_id,:weight,:support_count)", vars(EDGE))
        db.execute("INSERT INTO groups(group_id,summary,node_count,edge_count) "
                   "VALUES(:group_id,:summary,:node_count,:edge_count)", vars(GROUP))
        db.executemany("INSERT INTO group_nodes VALUES('ga',?)", [("z",), ("m",)])
    factory = FakeFactory()
    factory.graph.window.side_effect = None
    item = Neighbor(edge=EDGE, node=LEAF, side="forward", current=True)
    factory.graph.window.return_value = Neighbors(items=(item,), examined=1, after="one")
    repo = GraphEngine(factory=factory, settings=settings, entity_extractor=extract)
    args = dict(depth=1, direction="forward")
    assert repo.query("Root", **args) == sql.query("Root", **args)
    assert repo.match_nodes([entity("Root")]) == sql.match_nodes([entity("Root")])
    assert repo.get_groups(["z"]) == sql.get_groups(["z"])
    left, right = (engine.expand_from_nodes(["z"], **args) for engine in (sql, repo))
    assert left == right and left.stats == right.stats


def test_interleave_by_term_then_by_channel():
    graph = FakeFactory().graph
    limits = AppConfig(entity_extraction={"candidate_l1": 3, "candidate_l2": 3,
                                          "candidate_l3": 1, "candidate_l4": 8}).entity_extraction
    graph.exact.return_value = [
        Term(normalized_term=key, node_id=key + str(i), term_type="alias", weight=0.9)
        for key in ("ab", "cd") for i in range(3)
    ]
    graph.text_ids.side_effect = lambda text, limit: (text + "-text",)
    graph.pending.return_value = ("pending",)
    graph.postings.side_effect = lambda gram, descriptive, limit: (
        ("long",) if gram == "ab" and not descriptive else ("short",)
    )
    keys = [_entity_keys(entity(key)) for key in ("ab", "cd")]
    candidate_rows(RepositoryRows(graph), keys, None, limits, ["vector", "ignored"])
    graph.nodes.assert_called_once_with(
        ("ab0", "cd0", "ab1", "ab-text", "pending", "vector", "cd-text", "long"),
        view="current",
    )


def test_fake_factory_order_calls_and_pin(monkeypatch, tmp_path):
    factory = FakeFactory()
    events = factory.events
    graph = factory.graph
    original = module.plan_query

    def plan(*args, **kwargs):
        events.append("plan")
        return original(*args, **kwargs)

    def entities(chunks):
        events.append("extract")
        return extract(chunks)

    def vectors():
        events.append("iterate")
        yield "m"
        pytest.fail("越过 L3")

    def forbidden(*args, **kwargs):
        pytest.fail("注入后不得初始化或打开 SQLite")

    for name in ("initialize_databases", "connect_graph", "connect_current_graph"):
        monkeypatch.setattr(module, name, forbidden)
    monkeypatch.setattr(module, "plan_query", plan)
    settings = AppConfig(graph_traversal={"standard": {"per_node": 3}},
                         entity_extraction={"candidate_l3": 1})
    root = tmp_path / "unused"
    engine = GraphEngine(root, settings=settings, factory=factory, entity_extractor=entities)
    result = engine.query("Root", depth=1, vector_candidates=vectors)
    assert events == ["plan", "extract", "iterate", "open", "close", "verify"]
    assert result["candidate_edges"] == 3 and result["visited_edges"] == 1
    graph.nodes.assert_called_once_with(("z", "m"), view="current")
    graph.groups.assert_called_once_with(ids=None, members=["m", "z"], view="current")
    assert graph.window.call_args_list == [
        call("z", "forward", 2, None), call("z", "backward", 1, None),
        call("z", "forward", 1, "opaque"),
    ]
    for probe in (graph.exact, graph.prefix, graph.postings, graph.text_ids, graph.pending):
        assert probe.called
    graph.reset_mock()
    assert engine.match_nodes([entity("Root")]) == result["hit_nodes"]
    assert graph.nodes.called and graph.exact.called
    graph.reset_mock()
    expansion = engine.expand_from_nodes(["z"], depth=1)
    assert expansion[0] == result["expanded_nodes"] and graph.window.called and graph.nodes.called
    assert engine.get_groups(["z"]) == result["groups"] and graph.groups.called
    assert events[3:] == ["open", "close", "verify"] * 4
    assert not root.exists()


@pytest.mark.parametrize("failure", [RevisionChanged(1, 2), ProjectionPending("pending")])
def test_snapshot_and_verify_errors_propagate(failure):
    factory = FakeFactory()
    engine = GraphEngine(settings=AppConfig(), factory=factory, entity_extractor=extract)
    factory.failure = failure
    with pytest.raises(type(failure)) as caught:
        engine.query("Root", depth=1)
    assert caught.value is failure and factory.events == ["open", "close", "verify"]
    factory.events.clear()
    factory.graph.nodes.side_effect = failure
    with pytest.raises(type(failure)) as caught:
        engine.expand_from_nodes(["z"], depth=1)
    assert caught.value is failure and factory.events == ["open", "close"]
