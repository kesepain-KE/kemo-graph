"""B1b-R2：合成群组、真实 simple 全文索引和固定时刻的事实快照。"""
from contextlib import closing, contextmanager
from dataclasses import replace
from inspect import signature
import sqlite3

import pytest

from core.graph.search import prepare_node_search
from core.settings import AppConfig
from core.storage import connect_graph, facts
from core.storage.contracts.repository import (
    Boundary, FactFilter, GraphRepository, Group, Member, ProjectionPending, StorageError,
)
from core.storage.lite_repository.graph import LiteGraphRepository
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork
from core.storage.lite_repository.unit_of_work import _Session
from core.storage.paths import get_database_paths

from test_lite_graph_repository import AFTER, AT, BEFORE, edges, hashes, node_ids, nodes, writer

LOCAL = "2031-01-01T08:00:00.123456+08:00"
ALIASES = '[ "语义网络", "AliasOnly" ]'
TAGS = '[ "知识检索", "TagOnly" ]'
SUMMARY = "中文摘要 " + "正文 " * 70


@pytest.fixture
def root(tmp_path):
    return tmp_path / "图 R2 #%"


@pytest.fixture
def store(root):
    with LiteGraphUnitOfWork.open(AppConfig(), root) as uow:
        uow.initialize()
        yield uow


def test_read_contracts():
    original = {"nodes", "edges", "by_source", "bindings", "mentions", "incident",
                "counts", "page_nodes", "page_edges", "visible"}
    added = {"groups", "members", "top_members", "search", "tool_search", "facts", "latest", "boundary",
             "exact", "prefix", "postings", "text_ids", "pending", "legacy",
             "triple", "window", "adjacent", "induced", "patterns"}
    assert {k for k in dir(LiteGraphRepository) if not k.startswith("_")} == original | added
    for name in original | added:
        assert signature(getattr(LiteGraphRepository, name)) == signature(getattr(GraphRepository, name))


@pytest.fixture
def grouped(store, root):
    with writer(root) as db:
        keys = [f"n{i:02}" for i in range(14)]
        nodes(db, [(k, k) for k in keys])
        db.execute("UPDATE nodes SET weight=99,ref_count=99 WHERE node_id='n00'")
        db.executemany("INSERT INTO node_sources(node_id,source_id,content_hash,evidence_weight) "
                       "VALUES(?,'s','h',?)", [(k, i) for i, k in enumerate(keys)])
        db.execute("INSERT INTO node_sources VALUES('n01','extra','h',1,NULL)")
        db.execute("UPDATE fact_versions SET valid_from=? WHERE subject_id='n13'", (AFTER,))
        edges(db, [("e", "n00", "n12")])
        db.execute("INSERT INTO edge_sources VALUES('e','s','h',1)")
        db.execute("UPDATE fact_versions SET valid_until=? WHERE subject_id='e'", (AT,))
        for group, members in (("b", keys[5:13]), ("a", keys[:8]), ("empty", []),
                               ("hidden", keys[12:]), ("broken", ["n00", "n12"])):
            db.execute("INSERT INTO groups(group_id,summary,node_count) VALUES(?,?,?)",
                       (group, "群 " + group, len(members)))
            db.executemany("INSERT INTO group_nodes VALUES(?,?)", [(group, k) for k in reversed(members)])
    return store


def test_groups_members_filters_and_visibility(grouped):
    with grouped.graph_snapshot(at=AT) as snap:
        g = snap.graph

        def names(ids=None, members=None, view="current"):
            return [r.group_id for r in g.groups(ids, members, view, 1)]

        assert names(view="raw") == ["a", "b", "broken", "empty", "hidden"]
        assert names() == ["a", "b", "empty"]
        assert names(["b", "missing", "a", "b"]) == ["a", "b"]
        assert names(members=["n07", "n05", "n07"]) == ["a", "b"]
        assert names(["a", "empty", "b"], ["n12", "?"]) == ["b"]
        assert names(["a"], ["n12"]) == names([]) == names(members=[]) == []
        assert names(members=["n13"], view="raw") == ["hidden"]
        assert list(g.groups(["a"], None, "current")) == [Group(group_id="a", summary="群 a", node_count=8)]
        ids = ["hidden", "broken", "b", "a", "?", "a"]
        assert list(g.members(ids, "current", 2)) == [
            Member(group_id=group, node_id=f"n{i:02}") for group, start in (("a", 0), ("b", 5))
            for i in range(start, start + 8)
        ]
        assert len(list(g.members(ids, "raw"))) == 20
        assert not list(g.members([], "current"))
    with grouped.graph_snapshot(at=BEFORE) as snap:
        assert [r.group_id for r in snap.graph.groups(["broken"], None, "current")] == ["broken"]


def test_group_batches_and_lifetime(grouped, monkeypatch):
    original = _Session.cursor
    fetched = []

    @contextmanager
    def measured(self, sql, *args, **kwargs):
        with original(self, sql, *args, **kwargs) as cursor:
            class Reader:
                def fetchmany(self, size):
                    fetched.append(size)
                    return cursor.fetchmany(size)
            yield Reader()

    with grouped.graph_snapshot(at=AT) as snap:
        g = snap.graph
        monkeypatch.setattr(_Session, "cursor", measured)
        pending = []
        for method, args in ((g.groups, (None, None)), (g.members, (["a", "b"],))):
            with pytest.raises(TypeError):
                method(*args)
            with pytest.raises(ValueError):
                method(*args, "bad")
            for bad in (0, -1, True, 1.2):
                with pytest.raises(ValueError):
                    method(*args, "current", bad)
            fetched.clear()
            assert list(method(*args, "current", 2))
            assert fetched and all(0 < n <= 2 for n in fetched)
            started = method(*args, "current", 2)
            next(started)
            pending.extend((started, method(*args, "raw")))
    for it in pending:
        with pytest.raises(StorageError):
            next(it)


def test_top_members_global_projection(grouped):
    with grouped.graph_snapshot(at=AT) as snap:
        g = snap.graph
        ids = ["b", "a", "b", "empty"]
        top = g.top_members(ids)
        assert node_ids(top) == ("n01", "n12", "n11", "n10", "n09", "n08", "n07", "n06", "n05", "n04")
        assert (top[0].ref_count, top[0].weight) == (2, 1)
        assert g.top_members(ids, 2) == top[:2]
        assert len(g.top_members(ids, 100)) == 13
        assert not g.top_members(["empty"]) and not g.top_members([])
        for missing in ("hidden", "broken", "absent"):
            with pytest.raises(ProjectionPending, match="群组投影") as exc:
                g.top_members(["a", missing])
            assert missing not in str(exc.value)
        for bad in (True, 0, -1, 101, 2.0, None):
            with pytest.raises(ValueError):
                g.top_members([], bad)


@pytest.fixture
def searchable(store, root):
    with writer(root) as db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary,aliases,tags,ref_count,weight) "
                       "VALUES(?,?,?,?,?,9,9)",
                       [(key, word, SUMMARY, ALIASES, TAGS) for key, word in
                        (("a", "alpha"), ("b", "Alpha"), ("c", "ALPHA"), ("d", "Alpha"), ("e", "Alpha"))])
        db.executemany("INSERT INTO node_sources VALUES(?,'s','h',0.25,NULL)", [(k,) for k in "acde"])
        db.execute("UPDATE fact_versions SET valid_from=? WHERE subject_id='c'", (AFTER,))
        db.execute("UPDATE fact_versions SET valid_until=? WHERE subject_id='d'", (AT,))
        db.execute("UPDATE fact_versions SET status='disputed' WHERE subject_id='e'")
    return store


def prepare(root):
    with closing(connect_graph(get_database_paths(root))) as db:
        prepare_node_search(db)


def trace(monkeypatch):
    statements = []
    original = sqlite3.connect

    def connect(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", connect)
    return statements


def assert_read_only(statements):
    verbs = {s.lstrip("- ").split()[0].upper() for s in statements}
    assert {"BEGIN", "SELECT", "WITH", "ROLLBACK"} <= verbs
    assert verbs <= {"BEGIN", "SELECT", "WITH", "ROLLBACK", "PRAGMA"}


def test_blank_search_skips_unprepared_fts(store, monkeypatch):
    statements = trace(monkeypatch)
    monkeypatch.setattr("core.storage.lite_repository.graph_search.load_simple",
                        lambda db: pytest.fail("空白搜索不应加载 simple"))
    with store.graph_snapshot(at=AT) as snap:
        statements.clear()
        for text in ("", "   ", "\t\n"):
            result = snap.graph.search(text)
            assert result.engine == "sqlite-fts5/simple"
            page = result.page
            assert page.total == 0 and page.items == () and page.more is False
            assert page.after is None and page.rev == snap.pin.rev
        with pytest.raises(ValueError):
            snap.graph.search("", limit=0)
        with pytest.raises(ValueError):
            snap.graph.search("", offset=-1)
        assert statements == []
        with pytest.raises(StorageError, match="prepare_node_search"):
            snap.graph.search("alpha")


def test_unprepared_fts_never_falls_back(searchable, root, monkeypatch):
    before = hashes(root)
    statements = trace(monkeypatch)
    with searchable.graph_snapshot(at=AT) as snap:
        with pytest.raises(StorageError, match="prepare_node_search"):
            snap.graph.search("alpha")
        assert snap.graph.tool_search("alpha")
    with LiteGraphUnitOfWork.open(AppConfig(), root, read_only=True) as portable:
        with portable.graph_snapshot(at=AT) as snap:
            assert snap.graph.search("alpha").engine == "literal"
    assert hashes(root) == before
    assert_read_only(statements)


def check_search(snap, engine):
    g = snap.graph
    for query in (" ALPHA ", "中文摘要", "语义网络", "AliasOnly", "知识检索", "TagOnly"):
        result = g.search(query)
        assert result.engine == engine
        page = result.page
        assert page.total == 2 and not page.more and page.after is None and page.rev == snap.pin.rev
        assert [r.node.node_id for r in page.items] == ["a", "b"]
        a, b = page.items
        assert a.node.aliases == ALIASES and b.node.tags == TAGS
        assert (a.node.weight, a.node.ref_count) == (0.25, 1)
        assert (b.node.weight, b.node.ref_count) == (9, 9)
        if engine == "literal":
            assert a.rank == b.rank == 0 and a.snippet == b.snippet == SUMMARY[:160]
        else:
            assert a.rank == b.rank < 0 and a.snippet
    page = g.search("Alpha", limit=1).page
    assert page.more and page.total == 2 and page.items[0].node.node_id == "a"
    if engine != "literal":
        assert page.items[0].snippet == "alpha"
    last = g.search("Alpha", limit=1, offset=1).page
    assert not last.more and last.total == 2 and last.items[0].node.node_id == "b"
    assert not g.search("Alpha", offset=2).page.items
    empty = g.search("  ")
    assert empty.engine == engine and empty.page.total == 0 and not empty.page.items and not empty.page.more


def test_simple_fts_current_rank_and_snippet(searchable, root, monkeypatch):
    prepare(root)
    statements = trace(monkeypatch)
    with searchable.graph_snapshot(at=AT) as snap:
        check_search(snap, "sqlite-fts5/simple")
        assert snap.graph.search("the and").page.total == 0
        assert "…" in snap.graph.search("正文").page.items[0].snippet
        with pytest.raises(ValueError):
            snap.graph.search("坏\0词")
    assert_read_only(statements)


def test_portable_literal_even_with_index(searchable, root, monkeypatch):
    prepare(root)
    before = hashes(root)
    statements = trace(monkeypatch)
    with LiteGraphUnitOfWork.open(AppConfig(), root, read_only=True) as portable:
        with portable.graph_snapshot(at=AT) as snap:
            check_search(snap, "literal")
            g = snap.graph
            assert g.search("alpha 中文摘要").page.total == 2
            assert g.facts(FactFilter(mode="history")).items
            assert g.latest("node", "a") and g.boundary(AT) == snap.pin.boundary
            assert not list(g.groups(None, None, "current"))
            assert not list(g.members(["x"], "current")) and not g.top_members([])
            assert g.tool_search("alpha")
            assert hashes(root) == before
    assert not any("jieba" in s.lower() for s in statements)
    assert hashes(root) == before
    assert_read_only(statements)


def test_tool_search_raw_escaping_and_validation(searchable, root):
    with writer(root) as db:
        db.executemany("INSERT INTO nodes(node_id,keyword,summary,aliases,ref_count) VALUES(?,?,'',?,?)", [
            ("p", "alpha plus", "[]", 20), ("q", "X", '[ "alpha" ]', 50),
            ("w", "100%", "[]", 1), ("u", "x_y", "[]", 1), ("slash", "a\\b", "[]", 1),
            ("nonascii", "É", "[]", 1),
        ])
    with searchable.graph_snapshot(at=AT) as snap:
        g = snap.graph
        found = g.tool_search(" ALpHa ", None)
        assert node_ids(found) == ("c", "b", "d", "e", "a", "p", "q")
        assert found[4].ref_count == 9 and found[4].weight == 9
        assert g.tool_search("alpha", 1) == found[:1]
        for text, expected in (("%", "w"), ("_", "u"), ("\\", "slash"), ('[ "alpha" ]', "q")):
            assert node_ids(g.tool_search(text)) == (expected,)
        assert not g.tool_search("é")
        with pytest.raises(ValueError):
            g.tool_search("   ")
        for bad in (True, 0, -1, 101, 1.2, "1"):
            for method in (g.search, g.tool_search):
                with pytest.raises((TypeError, ValueError)):
                    method("alpha", bad)
        for bad in (True, -1, 1.2, "1"):
            with pytest.raises(ValueError):
                g.search("alpha", offset=bad)


@pytest.fixture
def temporal(store, root, monkeypatch):
    monkeypatch.setattr(facts, "now_utc", lambda: pytest.fail("事实读取不得使用墙钟"))
    with writer(root) as db:
        nodes(db, [("a", "甲"), ("b", "乙")])
        edges(db, [("e", "a", "b")])
        db.executemany("INSERT INTO node_sources VALUES('a',?,'h',1,NULL)",
                       [(s,) for s in ("z", "a", "orphan", "legacy")])
        db.executemany("INSERT INTO edge_sources VALUES('e',?,'h',1)", [("s",), ("gone",)])
        db.execute("UPDATE fact_versions SET recorded_at=?,valid_from=? WHERE fact_id<>4", (AT, BEFORE))
        db.execute("UPDATE fact_versions SET recorded_at=? WHERE fact_id=4", (BEFORE,))
        db.execute("UPDATE fact_versions SET valid_until=? WHERE fact_id=1", (AT,))
        db.execute("UPDATE fact_versions SET valid_from=? WHERE fact_id=2", (AT,))
        db.execute("UPDATE fact_versions SET status='historical',valid_until=? WHERE fact_id=5", (AFTER,))
        db.execute("UPDATE fact_status_events SET changed_at=?", (AT,))
        db.execute("INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,content_hash,"
                   "recorded_at,recorded_basis,valid_from,status) "
                   "VALUES('node','a','z','a','h',?,'assertion',?,'current')", (AFTER, AFTER))
        db.execute("DELETE FROM node_sources WHERE source_id='orphan'")
        db.execute("DELETE FROM edge_sources WHERE source_id='gone'")
    return store


def fact_ids(page):
    return [r.fact.fact_id for r in page.items]


def test_facts_pin_history_and_orphans(temporal):
    with temporal.graph_snapshot(at=LOCAL) as snap:
        g = snap.graph
        current = g.facts(FactFilter())
        assert fact_ids(current) == [2] and current.rev == snap.pin.rev
        assert current.after is None and current.total is None and not current.more
        item = current.items[0]
        assert (item.changed_at, item.change_type, item.event_id, item.old_status, item.new_status) == (None,) * 5
        assert fact_ids(g.facts(FactFilter(mode="at", at=LOCAL))) == [5, 2]
        assert fact_ids(g.facts(FactFilter(mode="at", at=BEFORE))) == [1, 5]
        assert fact_ids(g.facts(FactFilter(mode="at", at=AFTER))) == [2, 7]
        history = FactFilter(mode="history")
        assert fact_ids(g.facts(history)) == [4, 1, 2, 5, 7]
        assert fact_ids(g.facts(replace(history, kind="edge"))) == [5]
        assert fact_ids(g.facts(replace(history, subject_id="a", source_id="z"))) == [1, 7]
        assert fact_ids(g.facts(FactFilter(kind="node", subject_id="a", source_id="a"))) == [2]
        assert not g.facts(FactFilter(kind="edge")).items
        assert not g.facts(FactFilter(offset=2**63 - 1)).items
        assert not g.facts(FactFilter(mode="at", at=AT, source_id="orphan")).items
    with temporal.graph_snapshot(at=AFTER) as snap:
        first = snap.graph.facts(FactFilter(limit=1))
        assert fact_ids(first) == [2] and first.more
        assert fact_ids(snap.graph.facts(FactFilter(limit=1, offset=1))) == [7]


def test_changes_ties_and_paging(temporal, root):
    with writer(root) as db:
        db.execute("UPDATE fact_versions SET valid_until=? WHERE fact_id=2", (AT,))
        db.execute("INSERT INTO fact_status_events(fact_id,changed_at,old_status,new_status) "
                   "VALUES(2,?,'historical','current')", (AT,))
    with temporal.graph_snapshot(at=AT) as snap:
        g = snap.graph
        f = FactFilter(mode="changes", since=LOCAL, until=AFTER)
        full = g.facts(f)
        assert [(r.fact.fact_id, r.change_type, r.event_id) for r in full.items] == [
            (1, "end", 0), (2, "end", 0), (2, "start", 0), (2, "status", 2), (5, "status", 1),
        ]
        assert all(r.changed_at == AT for r in full.items)
        assert (full.items[-1].old_status, full.items[-1].new_status) == ("current", "historical")
        pages = [g.facts(replace(f, offset=i, limit=2)) for i in (0, 2, 4)]
        assert [page.more for page in pages] == [True, True, False]
        assert all(page.after is None and page.rev == snap.pin.rev for page in pages)
        assert tuple(row for page in pages for row in page.items) == full.items
        assert fact_ids(g.facts(replace(f, since=BEFORE, until=AT))) == [1, 5]


def test_latest_and_boundary(temporal):
    with temporal.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert [(f.source_id, f.fact_id) for f in g.latest("node", "a")] == [("a", 2), ("legacy", 4), ("z", 7)]
        assert [f.fact_id for f in g.latest("edge", "e")] == [5]
        assert not g.latest("node", "absent")
        assert g.boundary(BEFORE) == Boundary(start=BEFORE, fact=7, event=1)
        assert g.boundary(LOCAL) == snap.pin.boundary == Boundary(start=AT, end=AT, fact=7, event=1)
        assert g.boundary(AFTER) == Boundary(start=AFTER, end=AT, fact=7, event=1)
        with pytest.raises(ValueError):
            g.latest("bad", "a")
        with pytest.raises(ValueError):
            g.boundary("not-a-time")
    for action in (lambda: g.latest("node", "a"), lambda: g.boundary(AT), lambda: g.facts(FactFilter()),
                   lambda: g.tool_search("a"), lambda: g.search("a"), lambda: g.top_members([])):
        with pytest.raises(StorageError):
            action()


def test_empty_and_legacy_boundary(store, root):
    with store.graph_snapshot(at=AT) as snap:
        assert snap.pin.boundary == snap.graph.boundary(AT) == Boundary()
        assert not snap.graph.facts(FactFilter()).items and not snap.graph.latest("node", "x")
    with writer(root) as db:
        db.execute("DROP TABLE fact_versions")
    before = hashes(root)
    with LiteGraphUnitOfWork.open(AppConfig(), root, read_only=True) as portable:
        with portable.graph_snapshot(at=AT) as snap:
            assert snap.pin.boundary == snap.graph.boundary(AT) == Boundary()
            assert not snap.graph.latest("edge", "e")
    assert hashes(root) == before


def test_fact_filter_validation(store):
    with store.graph_snapshot(at=AT) as snap:
        bad = [
            dict(mode="invalid"), dict(kind="other"), dict(mode="at"), dict(at=AT),
            dict(mode="at", at="2025-01-01"), dict(mode="history", since=AT),
            dict(mode="changes"), dict(mode="changes", since=AT), dict(mode="changes", until=AT),
            dict(mode="changes", since=AT, until=LOCAL), dict(mode="changes", since=AFTER, until=AT),
            dict(mode="changes", since=AT, until=AFTER, at=AT),
        ]
        bad.extend(dict(limit=n) for n in (True, 0, 1001, 1.0, "1"))
        bad.extend(dict(offset=n) for n in (False, -1, 2**63, 1.0, "1"))
        for params in bad:
            with pytest.raises(ValueError):
                snap.graph.facts(FactFilter(**params))
