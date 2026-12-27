"""B1b-R4：合成图的单侧窗口、邻接、诱导边与证据读取。"""
from contextlib import contextmanager
from inspect import signature
import shutil
import sqlite3

import pytest

from core.settings import AppConfig
from core.storage.contracts.repository import (
    Edge, GraphRepository, Neighbor, Neighbors, Pattern, ProjectionPending, StorageError,
)
from core.storage.lite_repository import revision
from core.storage.lite_repository.graph import LiteGraphRepository
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork
from core.storage.lite_repository.unit_of_work import _Session

from test_lite_graph_repository import (
    ALIASES, AT, BEFORE, edge_ids, edges, hashes, nodes, root, store, timed, writer,
)


INDEXES = {
    "idx_edges_source_target": ("source_node_id", "target_node_id", "edge_id"),
    "idx_edges_target_source": ("target_node_id", "source_node_id", "edge_id"),
    "idx_edges_source_id_target": ("source_node_id", "edge_id", "target_node_id"),
}
MAX = 2**63 - 1


def test_adjacency_contracts():
    public = {name for name in dir(LiteGraphRepository) if not name.startswith("_")}
    assert len(public) == 29
    for name in ("triple", "window", "adjacent", "induced", "patterns"):
        assert name in public
        assert signature(getattr(LiteGraphRepository, name)) == signature(getattr(GraphRepository, name))


def test_triple_exact_raw(timed, root):
    relation = " %_别名' OR 1=1 -- "
    with writer(root) as db:
        db.execute("INSERT INTO edges VALUES('special','a',?,'b',NULL,NULL,?)", (relation, AT))
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.triple("a", relation, "b") == Edge(
            edge_id="special", source_node_id="a", relation=relation, target_node_id="b",
            weight=None, support_count=None, created_at=AT,
        )
        assert g.triple("a", relation.strip(), "b") is None
        assert g.triple("b", relation, "a") is None
        assert g.triple("' OR 1=1 --", "关联", "a") is None
        assert not g.edges(["e0", "e3"], "current")
        assert g.triple("d", "关联", "a").edge_id == "e0"
        assert g.triple("a", "关联", "u").edge_id == "e3"


def test_window_raw_positions_and_current_values(timed, root):
    with writer(root) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("INSERT INTO edges(rowid,edge_id,source_node_id,relation,target_node_id) "
                   "VALUES(30,'dangling','a','断开','missing')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                   "VALUES('a0','a','平行','b')")
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        first = g.window("a", "forward", 2)
        assert first == g.window("a", "forward", 2, "0") == Neighbors(items=(
            Neighbor(edge=g.edges(["e1"], "current")[0], node=g.nodes(["b"], "current")[0],
                     side="forward", current=True),
        ), examined=2, after="4")
        assert (first.items[0].edge.weight, first.items[0].node.ref_count) == (0.3, 2)
        assert g.window("a", "forward", 1, "2") == Neighbors(items=(), examined=1, after="4")
        second = g.window("a", "forward", 2, first.after)
        assert (second.examined, second.after) == (2, "30")
        assert [i.edge.edge_id for i in second.items] == ["e4"]
        last = g.window("a", "forward", 2, second.after)
        assert (last.examined, last.after, last.items[0].edge.edge_id) == (1, "31", "a0")
        assert g.window("a", "forward", 1, last.after) == Neighbors(items=(), examined=0)
        assert [i.edge.edge_id for i in g.window("a", "forward", MAX).items] == ["e1", "e4", "a0"]
        back = g.window("b", "backward", 3)
        assert (back.examined, back.after) == (3, "7")
        assert [(i.edge.edge_id, i.node.node_id, i.side, i.current) for i in back.items] == [
            ("e1", "a", "backward", True), ("e6", "b", "backward", True),
        ]
        assert g.window("b", "forward", 1) == Neighbors(items=(), examined=1, after="3")
    with timed.graph_snapshot(at=BEFORE) as snap:
        assert [i.edge.edge_id for i in snap.graph.window("a", "forward", 3).items] == ["e1", "e3"]


def test_window_anchor_errors(timed, root):
    with timed.graph_snapshot(at=AT) as snap:
        with pytest.raises(StorageError, match="不存在") as absent:
            snap.graph.window("missing", "forward", 1)
        assert not isinstance(absent.value, ProjectionPending)
        with pytest.raises(ProjectionPending) as hidden:
            snap.graph.window("d", "backward", 1)
        assert str(root) not in str(hidden.value) and "graph.db" not in str(hidden.value)


@pytest.mark.parametrize("legacy", [False, True])
def test_window_without_facts(store, root, legacy):
    with writer(root) as db:
        nodes(db, [("a", "甲")])
        edges(db, [("loop", "a", "a")])
        if legacy:
            db.execute("DROP TABLE fact_versions")
    before = hashes(root)
    with LiteGraphUnitOfWork.open(AppConfig(), root, True) as portable, portable.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.window("a", "forward", 10) == Neighbors(items=(
            Neighbor(edge=g.edges(["loop"], "raw")[0], node=g.nodes(["a"], "raw")[0],
                     side="forward", current=True),
        ), examined=1, after="1")
    assert hashes(root) == before


def test_adjacent_binary_keyset_and_raw(timed, root):
    with writer(root) as db:
        nodes(db, [(k, k) for k in ("A", "é", "É", "中", "𠮷", "")])
        edges(db, [("l", "a", "a"), ("s", "a", "A"), ("r", "A", "a"), ("m", "a", "中"),
                   ("n", "é", "a"), ("o", "a", "É"), ("p", "𠮷", "a"), ("q", "", "a")])
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                   "VALUES('parallel','a','平行','b')")
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.adjacent("a", "forward", None, MAX) == ("A", "a", "b", "u", "y", "É", "中")
        assert g.adjacent("a", "backward", None, 20) == ("", "A", "a", "d", "é", "𠮷")
        expected = ("", "A", "a", "b", "d", "u", "y", "É", "é", "中", "𠮷")
        assert g.adjacent("a", "both", None, 20) == expected
        for i in range(len(expected) + 1):
            after = expected[i - 1] if i else None
            assert g.adjacent("a", "both", after, 3) == expected[i:i + 3]
        assert g.adjacent("missing", "both", None, 1) == ()
        assert g.adjacent("d", "both", None, 2) == ("a", "b")


def test_induced_membership_before_limit_and_global_order(timed, root):
    with writer(root) as db:
        edges(db, [("00", "a", "d"), ("01", "a", "x"), ("02", "d", "b"),
                   ("Z", "a", "a"), ("A", "b", "a")])
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                   "VALUES('中','b','平行','a')")
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        ids = ["a", "?", "a", "b"]
        expected = ("A", "Z", "e1", "e6", "中")
        assert g.induced(ids, MAX) == g.edges(expected, "raw")
        assert edge_ids(g.induced(ids, 2)) == expected[:2]
        assert edge_ids(g.induced(["a"], 1)) == ("Z",)
        assert edge_ids(g.induced(["a", "u"], 3)) == ("Z", "e3")
        assert g.induced([], 1) == g.induced(["?"], 1) == ()


def test_induced_batch_merge_and_cursor_bound(store, root, monkeypatch):
    ids = [f"n{i:03}" for i in range(405)]
    with writer(root) as db:
        nodes(db, [(k, k) for k in ids])
        edges(db, [("f", ids[0], ids[-1]), ("b", ids[1], ids[1]), ("e", ids[200], ids[0]),
                   ("c", ids[399], ids[400]), ("a", ids[404], ids[2]), ("d", ids[401], ids[0])])
    original = _Session.cursor
    opened = []
    active = peak = 0

    @contextmanager
    def measured(self, sql, params=()):
        nonlocal active, peak
        with original(self, sql, params) as cursor:
            if "INDEXED BY idx_edges_source_id_target" not in sql:
                yield cursor
                return
            opened.append(params["source"])
            active += 1
            peak = max(peak, active)
            try:
                yield cursor
            finally:
                active -= 1

    with store.graph_snapshot(at=AT) as snap:
        monkeypatch.setattr(_Session, "cursor", measured)
        assert edge_ids(snap.graph.induced(ids + ids[:3], 4)) == ("a", "b", "c", "d")
        assert opened == ids and 0 < peak <= 200 and active == 0


@pytest.fixture
def hub(store, root):
    ids = [f"n{i:04}" for i in range(4000)]
    with writer(root) as db:
        nodes(db, [(k, k) for k in ["hub", *ids]])
        edges(db, (("out" + k, "hub", k) for k in ids))
        edges(db, (("in" + k, k, "hub") for k in ids))
    return store


def test_hub_bounded_reads_and_real_plans(hub):
    with hub.graph_snapshot(at=AT) as snap:
        g = snap.graph
        db = g._tx.db
        statements = []
        db.set_trace_callback(statements.append)
        # 任一路先扫描完整超级节点都会超过这一指令上限。
        db.set_progress_handler(lambda: 1, 5000)
        try:
            assert g.adjacent("hub", "both", "n3900", 3) == ("n3901", "n3902", "n3903")
            assert g.adjacent("hub", "both", None, 2) == ("n0000", "n0001")
            assert edge_ids(g.induced(["hub", "n0000", "n0001"], 1)) == ("inn0000",)
            for side in ("forward", "backward"):
                assert g.window("hub", side, 2).examined == 2
        finally:
            db.set_progress_handler(None, 0)
            db.set_trace_callback(None)
        indexes = set()
        for sql in statements:
            assert "UNION" not in sql.upper()
            if "INDEXED BY" not in sql:
                continue
            index = sql.split("INDEXED BY ")[1].split()[0]
            indexes.add(index)
            plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
            assert any("SEARCH" in p and f"INDEX {index} (" in p for p in plan), plan
            assert not any("TEMP B-TREE" in p or "SCAN main.edges" in p for p in plan), plan
            if "n3900" in sql:
                assert any("AND" in p and ">?" in p for p in plan), plan
        assert indexes == set(INDEXES) | {"idx_edges_source", "idx_edges_target"}


def test_induced_deadline_interrupts_sparse_hub(hub, monkeypatch):
    with hub.graph_snapshot(at=AT) as snap:
        g = snap.graph
        statements = []
        g._tx.db.set_trace_callback(statements.append)
        now = revision.monotonic
        monkeypatch.setattr(revision, "monotonic", lambda: (
            float("inf") if statements and "INDEXED BY idx_edges_source_id_target" in statements[-1] else now()
        ))
        with pytest.raises(StorageError, match="超时") as failure:
            g.induced(["hub", "n3999"], 1)
        cause = failure.value.__cause__
        assert isinstance(cause, sqlite3.OperationalError)
        if hasattr(sqlite3, "SQLITE_INTERRUPT"):
            assert cause.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT
        else:
            assert cause.args == ("interrupted",)


def test_patterns_mentions_fallback_and_scope(timed, root):
    with writer(root) as db:
        db.execute("UPDATE nodes SET aliases=NULL WHERE node_id='b'")
        db.executemany("""
            INSERT INTO entity_mentions(mention_id,source_id,content_hash,local_id,keyword,summary,
                                        aliases,evidence_text,char_start,confidence,created_at)
            VALUES(?,?,?,'id'||?,?,'摘要',?,?,?,?,?)
        """, [(m, s, h, m, "提及" + m, '[ "别名" ]', "证据" + m, i, i / 10, AT)
              for i, (m, s, h) in enumerate([("z", "s", "h"), ("B", "s", "h"),
                                             ("x", "other", "h"), ("y", "s", "old")])])
        db.executemany("INSERT INTO mention_nodes VALUES(?,?)",
                       [("z", "d"), ("B", "d"), ("x", "a"), ("y", "b")])
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert not g.nodes(["d"], "current")
        expected = (
            Pattern(node_id="a", keyword="a", aliases=ALIASES),
            Pattern(node_id="b", keyword="b"),
            Pattern(node_id="d", keyword="提及B", aliases='[ "别名" ]', evidence_text="证据B",
                    char_start=1, confidence=0.1),
            Pattern(node_id="d", keyword="提及z", aliases='[ "别名" ]', evidence_text="证据z",
                    char_start=0, confidence=0.0),
        )
        assert g.patterns("s", "h", ["d", "a", "?", "d", "b"]) == expected
        all_rows = g.patterns("s", "h")
        assert all_rows == g.patterns("s", "h", None) == expected + tuple(
            Pattern(node_id=k, keyword=k, aliases=ALIASES) for k in ("p", "x", "y")
        )
        assert g.patterns("s", "h", []) == g.patterns("s", "old") == g.patterns("other", "h") == ()
        assert g.patterns("", "h") == g.patterns("s", "") == g.patterns("s' OR 1=1 --", "h") == ()


def test_initialize_indexes_idempotent(timed, root):
    rev = timed.revisions()
    assert timed.initialize() == timed.initialize() == rev
    with writer(root) as db:
        for index, expected in INDEXES.items():
            assert tuple(r[0] for r in db.execute(
                "SELECT name FROM pragma_index_info(?) ORDER BY seqno", (index,)
            )) == expected


@pytest.mark.parametrize("index", INDEXES)
def test_missing_index_fails_without_writes(timed, root, index):
    with writer(root) as db:
        db.execute(f"DROP INDEX {index}")
    before = hashes(root)
    for portable in (True, False):
        with LiteGraphUnitOfWork.open(AppConfig(), root, portable) as uow:
            if portable:
                with pytest.raises(StorageError, match="只读"):
                    uow.initialize()
            with uow.graph_snapshot(at=AT) as snap:
                g = snap.graph
                assert g.window("a", "forward", 1).items
                with pytest.raises(StorageError, match="邻接索引未准备.*可写副本") as error:
                    if index == "idx_edges_source_id_target":
                        g.induced(["a", "b"], 1)
                    else:
                        g.adjacent("a", "both", None, 1)
                assert str(root) not in str(error.value) and "graph.db" not in str(error.value)
        assert hashes(root) == before
    rev = timed.revisions()
    assert timed.initialize() == rev
    with timed.graph_snapshot(at=AT) as snap:
        assert snap.graph.adjacent("a", "both", None, 1) and snap.graph.induced(["a", "b"], 1)


def test_portable_preserves_files_and_pending(timed, root, tmp_path, monkeypatch):
    copy = tmp_path / "邻接静止副本"
    shutil.copytree(root, copy)
    before = hashes(copy)
    statements = []
    original = sqlite3.connect

    def traced(*args, **kwargs):
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    with LiteGraphUnitOfWork.open(AppConfig(), copy, True) as portable:
        with pytest.raises(StorageError):
            portable.initialize()
        with portable.graph_snapshot(at=AT) as snap:
            g = snap.graph
            pending = g.pending(100)
            assert g.triple("a", "关联", "b")
            assert g.window("a", "forward", 2).items
            assert g.adjacent("a", "both", None, 3)
            assert g.induced(["a", "b"], 2)
            assert g.patterns("s", "h", ["d"])
            assert pending and g.pending(100) == pending
            assert hashes(copy) == before
    assert hashes(copy) == before
    verbs = {sql.lstrip("- ").split()[0].upper() for sql in statements}
    assert {"BEGIN", "SELECT", "WITH", "ROLLBACK"} <= verbs <= {"BEGIN", "SELECT", "WITH", "ROLLBACK", "PRAGMA"}


def test_adjacency_validation_and_lifetime(timed):
    with timed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        for bad in (True, False, -1, 0, 1.0, "1", None, MAX + 1):
            for call in (lambda: g.window("a", "forward", bad), lambda: g.adjacent("a", "both", None, bad),
                         lambda: g.induced([], bad)):
                with pytest.raises(ValueError):
                    call()
        for bad in ("", "-1", "+1", " 1", "1 ", "1.0", "１２", "abc", str(MAX + 1), "9" * 5000):
            with pytest.raises(ValueError):
                g.window("a", "forward", 1, bad)
        assert g.window("a", "forward", 1, str(MAX)).after is None
        with pytest.raises(ValueError):
            g.window("a", "both", 1)
        with pytest.raises(ValueError):
            g.adjacent("a", "up", None, 1)
        for call in (lambda: g.triple(None, "", ""), lambda: g.triple("", 1, ""), lambda: g.triple("", "", 0),
                     lambda: g.window(0, "forward", 1), lambda: g.window("a", None, 1),
                     lambda: g.window("a", "forward", 1, 0), lambda: g.adjacent(None, "both", None, 1),
                     lambda: g.adjacent("a", True, None, 1), lambda: g.adjacent("a", "both", 0, 1),
                     lambda: g.induced("a", 1), lambda: g.induced([1], 1), lambda: g.patterns(None, "h"),
                     lambda: g.patterns("s", 0), lambda: g.patterns("s", "h", [None])):
            with pytest.raises(TypeError):
                call()
    for call in (lambda: g.triple("a", "关联", "b"), lambda: g.window("a", "forward", 1),
                 lambda: g.adjacent("a", "both", None, 1), lambda: g.induced([], 1),
                 lambda: g.patterns("", "", [])):
        with pytest.raises(StorageError):
            call()
