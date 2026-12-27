"""B1b-R1：只用合成三库及其临时副本。"""
from contextlib import closing, contextmanager
from dataclasses import fields, replace
import hashlib
from inspect import signature
from pathlib import Path
import shutil
import sqlite3
from time import monotonic

import pytest

from core.settings import AppConfig
from core.storage import facts
from core.storage.contracts.repository import (
    Assignment, Cursor, Edge, EdgeLink, GraphRepository, NodeLink, RevisionChanged,
    StorageError, Visibility, Window,
)
from core.storage.lite_repository import graph_unit_of_work
from core.storage.lite_repository.graph import LiteGraphRepository
from core.storage.lite_repository.graph_unit_of_work import LiteGraphSnapshot, LiteGraphUnitOfWork
from core.storage.paths import get_database_paths

BEFORE = "2031-01-01T00:00:00.123455Z"
AT = "2031-01-01T00:00:00.123456Z"
AFTER = "2031-01-01T00:00:00.123457Z"
ALIASES = '[ "原文",  "A" ]'
TAGS = '[ "标签" ]'


@pytest.fixture
def root(tmp_path):
    return tmp_path / "图 #1 %"


@pytest.fixture
def store(root):
    with LiteGraphUnitOfWork.open(AppConfig(), root) as uow:
        uow.initialize()
        yield uow


@contextmanager
def writer(root):
    with closing(sqlite3.connect(get_database_paths(root).graph_db)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        yield db


def hashes(root: Path):
    return {p.relative_to(root): hashlib.sha256(p.read_bytes()).hexdigest()
            for pattern in ("*", "*/*", "*/*/*") for p in root.glob(pattern) if p.is_file()}


def nodes(db, rows):
    db.executemany("INSERT INTO nodes(node_id,keyword,summary,aliases,tags) VALUES(?,?,'摘要',?,?)",
                   ((key, name, ALIASES, TAGS) for key, name in rows))


def edges(db, rows):
    db.executemany("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id,weight,support_count) "
                   "VALUES(?,?,'关联',?,9,8)", rows)


def node_ids(rows):
    return tuple(r.node_id for r in rows)


def edge_ids(rows):
    return tuple(r.edge_id for r in rows)


@pytest.fixture
def timed(store, root):
    with writer(root) as db:
        nodes(db, ((k, k) for k in ("a", "b", "d", "lost", "p", "u", "x", "y")))
        db.execute("UPDATE nodes SET weight=9,ref_count=8 WHERE node_id='a'")
        db.execute("UPDATE nodes SET weight=1,ref_count=1 WHERE node_id='b'")
        db.executemany("INSERT INTO node_sources VALUES(?,?,?,?,'证据')", [
            ("a", "s", "h", 0.2), ("a", "other", "old", 8),
            ("b", "s", "h", 0.6), ("b", "other", "old", 0.7),
            ("d", "s", "h", 1), ("lost", "s", "h", 1), ("p", "s", "h", 1),
            ("x", "s", "h", 1), ("y", "s", "h", 1),
        ])
        db.execute("DELETE FROM node_sources WHERE node_id='lost'")
        db.execute("UPDATE fact_versions SET status='disputed' WHERE subject_id='d'")
        db.execute("UPDATE fact_versions SET valid_from=? WHERE subject_id='y'", (AT,))
        db.execute("UPDATE fact_versions SET valid_until=? WHERE subject_id='x'", (AT,))
        db.execute("UPDATE fact_versions SET valid_until=? WHERE subject_id='p' "
                   "OR (subject_id='a' AND source_id='other')", (BEFORE,))
        edges(db, [("e0", "d", "a"), ("e1", "a", "b"), ("e2", "b", "d"), ("e3", "a", "u"),
                   ("e4", "a", "y"), ("e5", "x", "b"), ("e6", "b", "b")])
        db.executemany("INSERT INTO edge_sources VALUES(?,?,?,?)", [
            ("e1", "s", "h", 0.3), ("e1", "other", "old", 0.9), ("e3", "s", "h", 1),
        ])
        db.execute("UPDATE fact_versions SET valid_until=? WHERE kind='edge' "
                   "AND (subject_id='e3' OR source_id='other')", (AT,))
        db.executemany("INSERT INTO groups(group_id,summary) VALUES(?,'群')",
                       [(k,) for k in ("ok", "member", "internal", "single")])
        db.executemany("INSERT INTO group_nodes VALUES(?,?)", [
            ("ok", "a"), ("ok", "b"), ("member", "d"), ("member", "u"),
            ("internal", "a"), ("internal", "u"), ("single", "a"),
        ])
    return store


def test_b0_signatures_and_scope():
    methods = {"nodes", "edges", "by_source", "bindings", "mentions", "incident",
               "counts", "page_nodes", "page_edges", "visible"}
    assert {k for k in vars(LiteGraphRepository) if not k.startswith("_")} == methods
    for name in methods:
        assert signature(getattr(LiteGraphRepository, name)) == signature(getattr(GraphRepository, name))
    assert [f.name for f in fields(LiteGraphSnapshot)] == ["pin", "graph"]
    assert {k for k in vars(LiteGraphUnitOfWork) if not k.startswith("_")} == {
        "open", "initialized", "initialize", "revisions", "graph_snapshot",
    }


def test_initialize_missing_and_empty(root):
    with pytest.raises(StorageError), LiteGraphUnitOfWork.open(AppConfig(storage={"backend": "postgresql"}), root):
        pytest.fail()
    with LiteGraphUnitOfWork.open(AppConfig(), root) as uow:
        assert not uow.initialized()
        with pytest.raises(StorageError), uow.graph_snapshot():
            pytest.fail()
        assert not root.exists()
        rev = uow.initialize()
        assert rev == uow.initialize() == uow.revisions()
        paths = get_database_paths(root)
        assert all(p.is_file() for p in (paths.sources_db, paths.graph_db, paths.rag_db))
        before = hashes(root)
        assert uow.initialized()
        assert hashes(root) == before
        with uow.graph_snapshot(expected=rev) as snap:
            assert snap.pin.rev == rev and facts.utc(snap.pin.at) == snap.pin.at
            g = snap.graph
            assert g.counts().values == {"node_count": 0, "edge_count": 0, "group_count": 0}
            assert not g.nodes([], "current") and not g.edges([], "raw")
            assert not list(g.incident([], "current"))
            assert g.visible([], []) == Visibility(nodes=(), groups=(), missing_nodes=(), missing_groups=())
            for page in (g.page_nodes(Window(limit=2), "id", "raw"), g.page_edges(Window(limit=2), "current")):
                assert not page.items and page.total == 0 and not page.more and page.after is None


def test_partial_store_and_legacy_fallback(store, root, tmp_path):
    partial = tmp_path / "partial"
    partial.mkdir()
    shutil.copy2(get_database_paths(root).sources_db, partial)
    before = hashes(partial)
    with LiteGraphUnitOfWork.open(AppConfig(), partial) as old:
        assert not old.initialized()
        with pytest.raises(StorageError):
            old.revisions()
    assert hashes(partial) == before
    with writer(root) as db:
        nodes(db, [("a", "旧库")])
        edges(db, [("e", "a", "a")])
        db.execute("DROP TABLE fact_versions")
    before = hashes(root)
    with LiteGraphUnitOfWork.open(AppConfig(), root, read_only=True) as old:
        assert not old.initialized()
        with old.graph_snapshot(at=AT) as snap:
            g = snap.graph
            assert g.nodes(["a"], "raw") == g.nodes(["a"], "current") != ()
            assert g.edges(["e"], "current")[0].weight == 9
            assert g.visible(["a"], []).nodes == ("a",)
    assert hashes(root) == before


def test_current_clock_and_effective_values(timed, monkeypatch):
    monkeypatch.setattr(facts, "now_utc", lambda: pytest.fail("不应再次读取墙钟"))
    ids = ["a", "b", "d", "lost", "p", "u", "x", "y"]
    rev = timed.revisions()
    for at, active in ((BEFORE, "x"), ("2031-01-01T08:00:00.123456+08:00", "y"), (AFTER, "y")):
        with timed.graph_snapshot(expected=rev, at=at) as snap:
            assert snap.pin.at == facts.utc(at)
            g = snap.graph
            raw = g.nodes(ids, "raw")
            assert node_ids(raw) == tuple(ids)
            current = g.nodes(ids, "current")
            assert node_ids(current) == ("a", "b", "u", active)
            assert [(n.weight, n.ref_count) for n in raw[:2]] == [(9, 8), (1, 1)]
            assert [(n.weight, n.ref_count) for n in current[:2]] == [(0.2, 1), (0.7, 2)]
            assert current[2] == raw[5] and current[2].aliases == ALIASES and current[2].tags == TAGS
            assert g.nodes(ids, "current") == current
            e = g.edges(["e1"], "current")[0]
            assert (e.weight, e.support_count) == ((0.9, 2) if active == "x" else (0.3, 1))
            assert g.edges(["e1"], "raw")[0] == Edge(edge_id="e1", source_node_id="a", relation="关联",
                                                    target_node_id="b", weight=9, support_count=8)


def test_endpoints_groups_and_missing(timed):
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        ids = [f"e{i}" for i in range(7)]
        assert edge_ids(g.edges(ids, "raw")) == tuple(ids)
        assert edge_ids(g.edges(ids, "current")) == ("e1", "e4", "e6")
        assert edge_ids(g.incident(["a", "b"], "current", 1)) == ("e1", "e4", "e6")
        assert g.counts().values == {"node_count": 8, "edge_count": 7, "group_count": 4}
        assert g.visible(["x", "y", "d", "?", "a", "y", "?", "lost"],
                         ["single", "member", "!", "internal", "ok", "single"]) == Visibility(
            nodes=("y", "a"), groups=("single", "ok"), missing_nodes=("?",), missing_groups=("!",),
        )
    with timed.graph_snapshot(at=BEFORE) as snap:
        assert snap.graph.visible([], ["internal"]).groups == ("internal",)


def test_raw_evidence_and_assignments(timed, root):
    with writer(root) as db:
        db.executemany("INSERT INTO entity_mentions(mention_id,source_id,content_hash,local_id,keyword,summary,"
                       "aliases,tags,created_at,evidence_text) VALUES(?,?,?,'id'||?,'词','文',?,?,?,'证据')",
                       [(i, s, h, i, ALIASES, TAGS, AT) for i, s, h in
                        [("2", "s", "h"), ("1", "s", "h"), ("3", "s", "old"), ("4", "t", "h")]])
        db.executemany("INSERT INTO mention_nodes VALUES(?,?)", [("1", "d"), ("3", "a"), ("4", "b")])
        db.execute("INSERT INTO relation_mentions(mention_id,source_id,content_hash,source_mention_id,"
                   "relation,target_mention_id,created_at) VALUES('r','s','h','1','关联','2',?)", (AT,))
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.bindings("node", ["d", "?", "a", "d"]).nodes == (
            NodeLink(node_id="d", source_id="s", content_hash="h", evidence_weight=1, evidence="证据"),
            NodeLink(node_id="a", source_id="other", content_hash="old", evidence_weight=8, evidence="证据"),
            NodeLink(node_id="a", source_id="s", content_hash="h", evidence_weight=0.2, evidence="证据"),
        )
        assert not g.bindings("node", ["a"]).edges and not g.bindings("edge", ["e1"]).nodes
        assert g.bindings("edge", ["e3", "e3"]).edges == (
            EdgeLink(edge_id="e3", source_id="s", content_hash="h", evidence_weight=1),
        )
        assert g.by_source("s") == g.by_source("s", "h")
        assert "d" in node_ids(g.by_source("s").nodes)
        assert edge_ids(g.by_source("s").edges) == ("e1", "e3")
        assert not g.by_source("s", "").nodes and not g.by_source("s' OR 1=1 --").edges
        mentions = g.mentions("s", "h")
        assert [m.mention_id for m in mentions.entities] == ["1", "2"]
        assert mentions.entities[0].aliases == ALIASES and mentions.entities[0].evidence_text == "证据"
        assert [r.mention_id for r in mentions.relations] == ["r"]
        assert mentions.assigned == (Assignment(mention_id="1", node_id="d"),)
        assert not g.mentions("s", "?").entities


def test_bulk_and_incident_order(store, root):
    ids = [f"n{i:03}" for i in range(805)]
    links = [f"e{i:03}" for i in range(len(ids))]
    with writer(root) as db:
        nodes(db, [(k, k) for k in ids])
        edges(db, zip(links, ids, ids[1:] + ids[:1]))
        edges(db, [("m", ids[0], ids[0]), ("a", ids[0], ids[-1])])
        db.executemany("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES(?,'s','h')",
                       [(k,) for k in ids])
    with store.graph_snapshot(at=AT) as snap:
        g = snap.graph
        keys = ids[::-1] + ["?", ids[0], ids[-1]]
        assert node_ids(g.nodes(keys, "current")) == tuple(reversed(ids))
        assert node_ids(g.bindings("node", keys).nodes) == tuple(reversed(ids))
        assert g.visible(keys, []).nodes == tuple(reversed(ids))
        assert edge_ids(g.edges(links[::-1] + ["?", links[0]], "raw")) == tuple(reversed(links))
        assert edge_ids(g.incident(keys, "raw")) == ("a", *links, "m")
        assert edge_ids(g.incident([ids[0], ids[-1], ids[0]], "current", 1)) == (
            "a", "e000", "e803", "e804", "m",
        )


def test_sort_orders_offset_and_keyset(store, root):
    with writer(root) as db:
        nodes(db, [("2", "A"), ("1", "a"), ("0", "Z"), ("3", "A"), ("5", "中"),
                   ("4", "é"), ("6", "É")])
    with store.graph_snapshot(at=AT) as snap:
        g = snap.graph
        for order, expected in (("nocase", "1230645"), ("binary", "2301645"), ("id", "0123456")):
            after = None
            for i, key in enumerate(expected):
                page = g.page_nodes(Window(limit=1, after=after), order, "current")
                assert page.total == 7 and page.rev == snap.pin.rev and node_ids(page.items) == (key,)
                assert page.more == (i < 6)
                after = page.after
                keys = (key,) if order == "id" else (page.items[0].keyword, key)
                assert after == (Cursor(revision=page.rev, order=order, keys=keys) if page.more else None)
            offset = g.page_nodes(Window(limit=2, offset=2), order, "raw")
            assert node_ids(offset.items) == tuple(expected[2:4])
            assert offset.total == 7 and offset.more
            assert not g.page_nodes(Window(limit=2, offset=8), order, "raw").items


def test_project_before_count_and_page(timed):
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        for fetch, extract, expected, raw_total in (
            (lambda w, v: g.page_nodes(w, "nocase", v), node_ids, ("a", "b", "u", "y"), 8),
            (g.page_edges, edge_ids, ("e1", "e4", "e6"), 7),
        ):
            first = fetch(Window(limit=2), "current")
            assert first.total == len(expected) and first.more and first.after is not None
            assert extract(first.items) == expected[:2]
            raw = fetch(Window(limit=2), "raw")
            assert raw.total == raw_total and raw.more
            assert raw.items[0].weight == 9 and first.items[0].weight in (0.2, 0.3)
            last = fetch(Window(limit=2, after=first.after), "current")
            assert last.total == len(expected) and not last.more and last.after is None
            assert extract(last.items) == expected[2:]
            assert last == fetch(Window(limit=2, offset=2), "current")


def test_bad_windows_views_and_revision(timed):
    rev = timed.revisions()
    stale = replace(rev, rag=rev.rag + 1)
    with pytest.raises(RevisionChanged), timed.graph_snapshot(expected=stale):
        pytest.fail()
    with pytest.raises(ValueError), timed.graph_snapshot(at="2031-01-01T00:00:00"):
        pytest.fail()
    with pytest.raises(StorageError), timed.graph_snapshot(deadline=monotonic() - 1):
        pytest.fail()
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        cursor = Cursor(revision=rev, order="id", keys=("a",))
        for fetch in (lambda w: g.page_nodes(w, "id", "raw"), lambda w: g.page_edges(w, "current")):
            with pytest.raises(RevisionChanged):
                fetch(Window(limit=1, after=replace(cursor, revision=stale)))
            for w in (Window(limit=0), Window(limit=True), Window(limit=1, offset=-1),
                      Window(limit=1, offset=1, after=cursor), Window(limit=1, after=replace(cursor, keys=())),
                      Window(limit=1, after=replace(cursor, order="binary"))):
                with pytest.raises(ValueError):
                    fetch(w)
        for method in (g.nodes, g.edges, g.incident):
            with pytest.raises(ValueError):
                method([], "bad")
            with pytest.raises(TypeError):
                method([])
        for bad in (0, -1, True):
            with pytest.raises(ValueError):
                g.incident([], "raw", bad)
        with pytest.raises(ValueError):
            g.bindings("bad", [])
        with pytest.raises(ValueError):
            g.page_nodes(Window(limit=1), "bad", "raw")
        with pytest.raises(ValueError):
            g.page_edges(Window(limit=1), "bad")


def test_repository_and_stream_lifetime(timed):
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        started = g.incident(["a", "b"], "current", 1)
        pending = g.incident(["a"], "raw")
        detached = next(started)
    assert detached.edge_id == "e1"
    for action in (lambda: next(started), lambda: next(pending), g.counts, lambda: g.visible([], []),
                   lambda: g.nodes([], "raw"), lambda: g.incident([], "raw"), lambda: g.bindings("node", [])):
        with pytest.raises(StorageError):
            action()


def test_probe_to_begin_race(store, root, monkeypatch):
    original = graph_unit_of_work.probe_revisions

    def interleave(*args, **kwargs):
        rev = original(*args, **kwargs)
        with writer(root) as db:
            nodes(db, [("new", "探测后提交")])
        return rev

    monkeypatch.setattr(graph_unit_of_work, "probe_revisions", interleave)
    with pytest.raises(RevisionChanged), store.graph_snapshot():
        pytest.fail()


def test_live_wal_snapshot(store, root):
    with writer(root) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        nodes(db, [("a", "先")])
        db.commit()
        before = hashes(root)
        assert store.initialized() and hashes(root) == before
        with store.graph_snapshot() as snap:
            nodes(db, [("b", "后")])
            db.commit()
            assert node_ids(snap.graph.nodes(["a", "b"], "raw")) == ("a",)
        with pytest.raises(RevisionChanged), store.graph_snapshot(expected=snap.pin.rev):
            pytest.fail()
        with store.graph_snapshot() as newer:
            assert newer.graph.counts().values["node_count"] == 2


def test_static_portable_no_writes(timed, root, tmp_path, monkeypatch):
    with writer(root) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    copy = tmp_path / "只读副本"
    shutil.copytree(root, copy)
    before = hashes(copy)
    connect = sqlite3.connect
    statements = []

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    for portable in (True, False):
        with LiteGraphUnitOfWork.open(AppConfig(), copy, read_only=portable) as uow:
            if portable:
                with pytest.raises(StorageError):
                    uow.initialize()
            assert uow.initialized()
            assert hashes(copy) == before
            with uow.graph_snapshot(expected=uow.revisions(), at=AT) as snap:
                g = snap.graph
                assert edge_ids(g.incident(["a"], "current")) == ("e1", "e4")
                assert g.visible(["x"], ["ok"]).groups == ("ok",)
                assert g.page_nodes(Window(limit=1), "id", "current").total == 4
                assert g.counts().values["node_count"] == 8
                if portable:
                    assert hashes(copy) == before
        if portable:
            assert hashes(copy) == before
    verbs = {s.split()[0].upper() for s in statements}
    assert {"SELECT", "WITH", "BEGIN", "ROLLBACK"} <= verbs <= {"SELECT", "WITH", "BEGIN", "ROLLBACK", "PRAGMA"}


def test_hot_portable_refused_without_sidecars(store, root, tmp_path):
    with writer(root) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        nodes(db, [("a", "WAL")])
        db.commit()
        copy = tmp_path / "带日志"
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns("*-shm"))
    graph = get_database_paths(copy).graph_db
    assert Path(str(graph) + "-wal").stat().st_size > 0 and not Path(str(graph) + "-shm").exists()
    Path(str(get_database_paths(root).graph_db) + "-journal").write_bytes(b"unverified")
    for location in (copy, root):
        before = hashes(location)
        with LiteGraphUnitOfWork.open(AppConfig(), location, read_only=True) as uow:
            assert not uow.initialized()
            with pytest.raises(StorageError, match="日志"):
                uow.revisions()
            with pytest.raises(StorageError, match="日志"), uow.graph_snapshot():
                pytest.fail()
        assert hashes(location) == before
