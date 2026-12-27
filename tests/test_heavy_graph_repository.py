"""离线脚本连接：使用真实 Session 和事务上下文，不执行 PostgreSQL，不替换驱动。"""
from __future__ import annotations

from asyncio import CancelledError
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict, replace
from inspect import getmembers, isfunction, signature
import re
import sqlite3
from time import monotonic
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus

from core.settings import AppConfig
from core.storage import node_terms
from core.storage.contracts.repository import (
    Assertion, Assignment, Boundary, Cursor, Edge, EdgeLink, EntityMention, Fact, FactFilter,
    GraphRepository, Group, Mentions, Node, NodeLink, Pin, ProjectionPending, RelationMention,
    RevisionChanged, Revisions, StorageError, Window,
)
from core.storage.heavy_repository import (
    HeavyContext, HeavyGraphRepository, HeavyGraphUnitOfWork, HeavyGraphWriteRepository,
)
from core.storage.heavy_repository.common import Session

AT = "2026-12-26T00:00:00.000000Z"
NEXT = "2026-12-26T00:00:00.000001Z"
REV = Revisions("store", 1, 2, 3, 4)
PIN = Pin(rev=REV, at=AT, boundary=Boundary(fact=2), projections={})
A = Node(node_id="a", keyword="ÄBCß", summary="知识图谱", aliases='["青山"]', tags='["标签"]')
B = replace(A, node_id="b")
E = Edge(edge_id="e", source_node_id="a", relation='关联"词', target_node_id="b")
LINK = NodeLink(node_id="a", source_id="manual", content_hash="h", evidence_weight=0.8)
EDGE_LINK = EdgeLink(edge_id="e", source_id="another", content_hash="h")
FACT = Fact(fact_id=1, kind="node", subject_id="a", source_id="manual", lineage_key="a",
            content_hash="h", evidence_weight=0.8, recorded_at=AT, recorded_basis="binding")
ASSERTION = Assertion(kind="node", subject_id="a", source_id="manual", valid_from=AT)
BINDING = dict(content_hash="h", evidence_weight=0.8, evidence=None)


class Rows:
    def __init__(self, db):
        self.db = db
        self.closed = False

    def execute(self, sql, params=()):
        result = self.db.dispatch(sql, params)
        if isinstance(result, dict):
            result = [result]
        self.rowcount = result if isinstance(result, int) else len(result)
        self.data = deque(() if isinstance(result, int) else result)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def fetchone(self):
        return self.data.popleft() if self.data else None

    def fetchmany(self, size):
        return [self.data.popleft() for _ in range(min(size, len(self.data)))]

    def fetchall(self):
        return list(self)

    def __iter__(self):
        while self.data:
            yield self.data.popleft()


class Script:
    """每条语句消费一个有序期望值，并校验传给驱动的占位符集合。"""

    def __init__(self):
        self.pending = deque()
        self.calls = []
        self.named = []
        self.events = []
        self.info = SimpleNamespace(transaction_status=TransactionStatus.INTRANS)

    def expect(self, sql, result=1):
        self.pending.append((sql, result))

    def dispatch(self, sql, params):
        sql = " ".join(sql.split())
        self.calls.append((sql, params))
        expected, result = self.pending.popleft()
        assert expected in sql, (expected, sql)
        markers = sql.replace("%%", "")
        names = re.findall(r"%\((\w+)\)s", markers)
        if isinstance(params, dict):
            assert set(names) == set(params) and "%s" not in markers
        else:
            assert not names and markers.count("%s") == len(params)
        if isinstance(result, BaseException):
            raise result
        return result

    def execute(self, sql, params=()):
        return Rows(self).execute(sql, params)

    def cursor(self, *, name):
        assert name.startswith("kg_graph_")
        self.named.append(Rows(self))
        return self.named[-1]

    @contextmanager
    def transaction(self):
        outer = self.info.transaction_status == TransactionStatus.IDLE
        self.info.transaction_status = TransactionStatus.INTRANS
        self.events.append("begin" if outer else "savepoint")
        try:
            yield
        except BaseException:
            self.events.append("rollback" if outer else "rollback-to")
            raise
        else:
            self.events.append("commit" if outer else "release")
        finally:
            if outer:
                self.info.transaction_status = TransactionStatus.IDLE

    @contextmanager
    def connection(self, timeout):
        assert 0 < timeout <= 10
        self.events.append("borrow")
        try:
            yield self
        finally:
            assert self.info.transaction_status == TransactionStatus.IDLE
            self.events.append("return")

    def graph(self, *, write=False, pin=PIN, **options):
        session = Session(self, monotonic() + 30, write)
        cls = HeavyGraphWriteRepository if write else HeavyGraphRepository
        return cls(session, pin, **options)

    def uow(self, *, write=True, mismatch=False, version=3):
        self.info.transaction_status = TransactionStatus.IDLE
        self.expect("READ COMMITTED READ WRITE" if write else "REPEATABLE READ READ ONLY")
        self.expect("SET LOCAL search_path")
        self.expect("TIME ZONE 'UTC'")
        self.expect("statement_timeout")
        if write:
            self.expect("pg_advisory_xact_lock")
        self.expect("kg_revision WHERE singleton" + (" FOR UPDATE" if write else ""), asdict(REV))
        if not mismatch:
            self.expect("schema_version", dict(version=version))
            if version == 3 or not write:
                self.expect("MAX(event_id)", asdict(Boundary()))
        return HeavyGraphUnitOfWork(HeavyContext(self, "kg_" + "1" * 40, 10, AppConfig(), "fixture"))


@pytest.fixture
def db():
    script = Script()
    yield script
    assert not script.pending


def public(cls):
    return {k: signature(v) for k, v in getmembers(cls, isfunction) if not k.startswith("_")}


def test_actual_public_sets_and_signatures():
    contract = public(GraphRepository)
    writes = set("put_node put_edge bind unbind put_mentions remove_mentions recalc remove_node remove_edge "
                 "merge put_group invalidate_groups refresh_terms record status archive".split())
    assert len(contract) == 45 and len(writes) == 16
    assert public(HeavyGraphWriteRepository) == contract
    assert public(HeavyGraphRepository) == {k: v for k, v in contract.items() if k not in writes}
    assert len(public(HeavyGraphRepository)) == 29


@pytest.mark.parametrize("error", [RuntimeError("business"), ValueError("input"),
                                    StorageError("storage"), CancelledError()])
def test_exception_escapes_even_after_publish(db, error):
    with pytest.raises(type(error)) as caught:
        with db.uow().graph_write(expected=REV) as tx:
            assert type(tx.graph) is HeavyGraphWriteRepository
            tx.publish()
            raise error
    assert caught.value is error
    assert db.events == ["borrow", "begin", "rollback", "return"]


def test_publish_savepoint_discard_and_expected(db):
    with db.uow().graph_write() as tx:
        with pytest.raises(ValueError):
            with tx.savepoint():
                tx.publish()
                raise ValueError("inner")
        with tx.savepoint():
            pass
    assert db.events == ["borrow", "begin", "savepoint", "rollback-to", "savepoint", "release",
                         "rollback", "return"]
    assert db.calls[4][1] == ("kg_" + "1" * 40,)
    with db.uow().graph_write() as tx:
        with pytest.raises(ValueError):
            tx.publish({"not": "enabled"})
        tx.publish()
    assert db.events[-2:] == ["commit", "return"]
    with pytest.raises(RevisionChanged):
        with db.uow(mismatch=True).graph_write(expected=replace(REV, graph=12)):
            pytest.fail("不应进入业务")
    assert db.events[-2:] == ["rollback", "return"]
    with pytest.raises(StorageError):
        tx.publish()


def test_read_only_no_write_or_implicit_upgrade(db):
    ro = HeavyGraphUnitOfWork(HeavyContext(db, "kg_" + "2" * 40, 10, AppConfig(), "fixture"), True)
    with pytest.raises(StorageError):
        ro.initialize()
    with pytest.raises(StorageError), ro.graph_write():
        pass
    with pytest.raises(ValueError), HeavyGraphUnitOfWork(ro._context).graph_write(key="k"):
        pass
    assert not db.calls
    with pytest.raises(StorageError), db.uow(version=2).graph_write():
        pass
    with db.uow(write=False, version=2).graph_snapshot(at="2026-12-26T08:00:00+08:00") as tx:
        assert type(tx.graph) is HeavyGraphRepository
        assert tx.pin == replace(PIN, boundary=Boundary())
        db.expect("FROM nodes WHERE node_id", [asdict(A)])
        assert tx.graph.nodes(["a"], "current") == (A,)
        assert db.calls[-1][1] == {"ids": ["a"]}
        assert db.calls[-2][1] == (AT, AT)
    assert not any("CREATE " in sql for sql, _ in db.calls)


def test_every_public_call_checks_closed_session_and_stream_consumption(db):
    with db.uow().graph_write() as tx:
        g = tx.graph
        streams = [g.incident([], "raw"), g.members([], "raw"), g.groups(None, None, "raw")]
        db.expect("FROM groups", [dict(group_id=x, summary="") for x in "ab"])
        assert next(streams[-1]).group_id == "a"
    assert db.named[0].closed
    for stream in streams:
        with pytest.raises(StorageError):
            next(stream)
    for name, sig in public(type(g)).items():
        args = [() for p in list(sig.parameters.values())[1:] if p.default is p.empty]
        with pytest.raises(StorageError):
            getattr(g, name)(*args)


def test_projection_and_ordered_lookup(db):
    g = db.graph()
    db.expect("FROM visible_nodes WHERE", [asdict(B), asdict(A)])
    assert g.nodes(["a", "missing", "b", "b"], "current") == (A, B)
    sql, params = db.calls[-1]
    assert AT not in sql and params == dict(at=AT, ids=["a", "missing", "b"])
    for token in ("b.content_hash=f.content_hash", "LEFT JOIN sources", "s.source_id IS NULL",
                  "s.exists_status='active'", "s.content_hash=b.content_hash", "f.status='current'",
                  "f.valid_from<=%(at)s", "%(at)s<f.valid_until", "COUNT(*) AS n",
                  "MAX(f.evidence_weight)", "ELSE o.weight", "OR NOT EXISTS"):
        assert sql.count(token) >= 2
    assert "visible_nodes n WHERE n.node_id=o.source_node_id" in sql
    assert "visible_nodes n WHERE n.node_id=o.target_node_id" in sql
    db.expect("FROM edges WHERE", [asdict(E)])
    assert g.edges(["e"], "raw") == (E,)
    assert "fact_versions" not in db.calls[-1][0]
    with pytest.raises(ValueError):
        g.nodes([], "other")


def test_incident_stream_merge_and_cap(db):
    loop = replace(E, target_node_id="a")
    db.expect("FROM visible_edges WHERE", [asdict(replace(loop, edge_id=k)) for k in "aaeezz"])
    g = db.graph()
    result = tuple(g.incident([str(i) for i in range(805)] + ["1"], "current", batch=1000))
    assert [r.edge_id for r in result] == ["a", "e", "z"]
    assert len(db.named) == 1
    assert db.calls[-1][1]["ids"] == [str(i) for i in range(805)]
    assert all(c.closed for c in db.named)


@pytest.mark.parametrize("order,sort,values", [
    ("nocase", "lower(keyword),node_id", (A.keyword, "a")),
    ("binary", 'keyword COLLATE "C",node_id', (A.keyword, "a")),
    ("id", "node_id", ("a",)),
])
def test_page_seek_total_and_unicode_cursor(db, order, sort, values):
    g = db.graph()
    db.expect("COUNT(*) AS total FROM visible_nodes", dict(total=3))
    db.expect("ORDER BY " + sort, [asdict(A), asdict(B)])
    first = g.page_nodes(Window(limit=1), order, "current")
    assert first.items == (A,) and first.total == 3 and first.more
    assert first.after == Cursor(revision=REV, order=order, keys=values)
    assert db.calls[-1][1] == dict(at=AT, limit=2, offset=0)
    db.expect("COUNT(*) AS total FROM visible_nodes", dict(total=3))
    db.expect("WHERE (" + sort + ") >", [asdict(B)])
    last = g.page_nodes(Window(limit=1, after=first.after), order, "current")
    assert not last.more and last.after is None and last.total == 3
    assert db.calls[-2][1] == dict(at=AT)
    if order == "nocase":
        assert 'lower(%(keyword)s::text COLLATE "C")' in db.calls[-1][0]
        assert db.calls[-1][1]["keyword"] == "ÄBCß" != A.keyword.casefold()


def test_cursor_guards_and_edge_page(db):
    g = db.graph()
    cursor = Cursor(revision=REV, order="id", keys=("a",))
    for bad in [None, (), "a", (None,), (4,), ("a", "b")]:
        with pytest.raises(ValueError):
            g.page_nodes(Window(limit=10, after=replace(cursor, keys=bad)), "id", "raw")
    for window in [Window(limit=1, offset=1, after=cursor), Window(limit=True), Window(limit=101)]:
        with pytest.raises(ValueError):
            g.page_edges(window, "raw")
    with pytest.raises(ValueError):
        g.page_nodes(Window(limit=1, after=cursor), "binary", "raw")
    for rev in [None, replace(REV, sources=8)]:
        with pytest.raises(RevisionChanged):
            g.page_edges(Window(limit=1, after=replace(cursor, revision=rev)), "raw")
    db.expect("COUNT(*) AS total FROM edges", dict(total=1))
    db.expect("ORDER BY edge_id", [asdict(E)])
    assert g.page_edges(Window(limit=1), "raw").items == (E,)


def test_group_projection_visibility_and_union(db):
    g = db.graph()
    db.expect("FROM visible_groups WHERE", [])
    assert tuple(g.groups([], ["a"], "current")) == ()
    sql, p = db.calls[-1]
    assert not p["ids"] and "FROM edges e JOIN group_nodes" in sql
    assert "NOT EXISTS (SELECT 1 FROM visible_edges" in sql
    db.expect("JOIN visible_groups g", [])
    assert tuple(g.members(["hidden"], "current")) == ()
    db.expect("FROM nodes r", [dict(node_id="a", present=True), dict(node_id="b", present=False)])
    db.expect("FROM groups r", [dict(group_id="hidden", present=False)])
    visible = g.visible(["b", "a", "x"], ["hidden", "y"])
    assert (visible.nodes, visible.groups, visible.missing_nodes, visible.missing_groups) == (("a",), (), ("x",), ("y",))
    db.expect("FROM visible_groups g", {"missing": 1})
    with pytest.raises(ProjectionPending):
        g.top_members(["hidden"])
    db.expect("FROM visible_groups g", [])
    db.expect("ORDER BY ref_count DESC NULLS LAST,weight DESC NULLS LAST,keyword,node_id", [asdict(A)])
    assert g.top_members(["g", "h", "g"], 1) == (A,)
    assert "node_id IN ( SELECT node_id FROM group_nodes" in db.calls[-1][0]
    assert db.calls[-1][1]["ids"] == ["g", "h"]


def test_literal_search_and_ascii_tool(db):
    g = db.graph()
    assert not g.search(" ").page.items and not db.calls
    db.expect("COUNT(*) AS total FROM visible_nodes", dict(total=2))
    db.expect("FROM visible_nodes n WHERE strpos", [asdict(replace(A, summary="字"*170)), asdict(B)])
    result = g.search("a%_", 1)
    assert result.engine == "postgresql-literal" and result.page.more
    assert result.page.items[0].snippet == "字"*160 and result.page.items[0].rank == 0
    assert db.calls[-1][1]["limit"] == 2 and db.calls[-1][1]["query"] == "a%_"
    db.expect("ORDER BY CASE WHEN lower(keyword)", [asdict(A)])
    assert g.tool_search("ÄA%_\\", None) == (A,)
    sql, p = db.calls[-1]
    assert p == dict(query="Äa%_\\", pattern="%Äa\\%\\_\\\\%", limit=10)
    assert "visible_nodes" not in sql and "coalesce(aliases" in sql
    with pytest.raises(ValueError):
        g.tool_search("a", True)


def test_window_counts_raw_slots_including_missing_hidden_and_self(db):
    g = db.graph()
    db.expect("SELECT 1 FROM nodes", [])
    with pytest.raises(StorageError, match="不存在"):
        g.window("x", "forward", 2)
    db.expect("SELECT 1 FROM nodes", {"raw": 1})
    db.expect("SELECT 1 FROM visible_nodes WHERE", [])
    with pytest.raises(ProjectionPending):
        g.window("b", "forward", 2)
    db.expect("SELECT 1 FROM nodes", {"raw": 1})
    db.expect("SELECT 1 FROM visible_nodes WHERE", {"visible": 1})
    loop = replace(E, target_node_id="a", weight=0.3)
    joined = {"e_" + k: v for k, v in asdict(loop).items()}
    joined.update({"n_" + k: v for k, v in asdict(A).items()})
    db.expect("FROM edge_order WHERE dst=", [dict(pos=9, e_edge_id=None, n_node_id=None),
                                           dict(pos=12, e_edge_id="e", n_node_id=None),
                                           dict(pos=29, **joined)])
    window = g.window("a", "backward", 3, "0008")
    assert window.examined == 3 and window.after == "29"
    assert [(r.node, r.edge) for r in window.items] == [(A, loop)]
    sql, params = db.calls[-1]
    assert params == dict(anchor="a", limit=3, after=8, at=AT)
    assert sql.index("ORDER BY pos LIMIT") < sql.index("LEFT JOIN visible_edges")
    assert "n.node_id=e.source_node_id" in sql
    for value in ("-1", "１", "1.2", "", str(2**63)):
        with pytest.raises(ValueError):
            g.window("a", "forward", 1, value)


def test_adjacent_interleaves_and_induced_filters_before_each_limit(db):
    g = db.graph()
    db.expect("SELECT 1 FROM nodes", dict(node_id="a"))
    for col, seq in (("target", "bd黄"), ("source", "bcz")):
        db.expect(f'DISTINCT {col}_node_id COLLATE "C"', [dict(neighbor=x) for x in seq])
    assert g.adjacent("a", "both", "a", 3) == ("b", "c", "d")
    for sql, p in db.calls[1:]:
        assert 'COLLATE "C">%s ORDER BY neighbor LIMIT %s' in sql and p == ("a", "a", 3)
    ids = [str(i) for i in range(401)]
    for key in "zca":
        db.expect("AND target_node_id=ANY(%s) ORDER BY edge_id LIMIT %s", [asdict(replace(E, edge_id=key))])
    assert [e.edge_id for e in g.induced(ids + ["1"], 2)] == ["a", "c"]
    assert [len(p[0]) for _, p in db.calls[-3:]] == [200, 200, 1]
    assert all(p[1:] == (ids, 2) for _, p in db.calls[-3:])


def test_patterns_by_source_mentions_and_counts(db):
    g = db.graph()
    db.expect("coalesce(m.keyword,n.keyword)", [dict(node_id="a", keyword="词", aliases='[ "原文" ]')])
    assert g.patterns("s", "h", ["a", "a"])[0].aliases == '[ "原文" ]'
    sql, p = db.calls[-1]
    assert p == dict(source="s", hash="h", ids=["a"])
    assert sql.count("%(hash)s") == 2 and sql.count("%(source)s") == 2
    assert 'ORDER BY n.node_id COLLATE "C",m.mention_id IS NULL,m.mention_id COLLATE "C"' in sql
    db.expect("FROM node_sources WHERE source_id=%s AND content_hash=%s", asdict(LINK))
    db.expect("FROM edge_sources", [])
    assert g.by_source("manual", "h").nodes == (LINK,)
    for table in ("entity_mentions", "relation_mentions", "mention_nodes"):
        db.expect("FROM " + table, [])
    assert g.mentions("s", "h") == Mentions(entities=(), relations=(), assigned=())
    db.expect("AS node_count", dict(node_count=2, edge_count=1, group_count=0))
    assert g.counts().values["edge_count"] == 1


@pytest.mark.parametrize("mode,kwargs,order", [
    ("current", {}, "f.valid_from,f.fact_id"),
    ("at", dict(at="2026-12-26T08:00:00+08:00"), "f.valid_from,f.fact_id"),
    ("history", {}, "f.recorded_at,f.fact_id"),
    ("changes", dict(since=AT, until=NEXT), "changed_at,fact_id,change_type,event_id"),
])
def test_fact_modes_pagination_binding_and_event(db, mode, kwargs, order):
    g = db.graph()
    row = asdict(replace(FACT, valid_from=AT))
    if mode == "changes":
        row.update(changed_at=AT, change_type="status", event_id=11, old_status="current", new_status="invalid")
    db.expect("ORDER BY " + order, [row, row])
    page = g.facts(FactFilter(mode=mode, subject_id="a", limit=1, offset=3, **kwargs))
    assert len(page.items) == 1 and page.more and page.rev == REV
    assert page.total is page.after is None
    sql, p = db.calls[0]
    assert "node_sources b" in sql and "edge_sources b" in sql
    assert p["subject_id"] == "a" and p["limit"] == 2 and p["offset"] == 3
    if mode == "changes":
        assert sql.count("UNION ALL") == 2 and sql.count("<%(until)s") == 3
        assert page.items[0].event_id == 11 and page.items[0].new_status == "invalid"
    elif mode != "history":
        assert p["instant"] == AT and "f.valid_from<=%(instant)s" in sql
        assert ("'historical'" in sql) == (mode == "at")


def test_latest_boundary_and_invalid_filters(db):
    g = db.graph()
    db.expect("GROUP BY source_id", [asdict(FACT)])
    assert g.latest("node", "a") == (FACT,)
    assert "MAX(fact_id)" in db.calls[-1][0] and "CASE f.kind" in db.calls[-1][0]
    db.expect("MAX(event_id)", dict(start=AT, end=AT, fact=8, event=11))
    assert g.boundary("2026-12-26T08:00:00+08:00") == Boundary(start=AT, end=AT, fact=8, event=11)
    sql, p = db.calls[-1]
    assert p == (AT, AT) and "MAX(fact_id)" in sql
    for col in ("valid_from", "valid_until"):
        assert f"status='current' AND {col} IS NOT NULL AND {col}<=%s ORDER BY {col} DESC,fact_id DESC LIMIT 1" in sql
    for f in [FactFilter(at=AT), FactFilter(mode="at"), FactFilter(mode="changes", since=AT, until=AT),
              FactFilter(limit=1001), FactFilter(limit=False), FactFilter(mode="history", until=AT)]:
        with pytest.raises(ValueError):
            g.facts(f)


def test_candidates_limit_per_key_strict_prefix_postings_and_pending(db):
    g = db.graph()
    term = dict(normalized_term="ab", node_id="a", term_type="keyword", weight=1.0)
    for value in ("ab", "c"):
        db.expect("ORDER BY weight DESC,node_id LIMIT %s", [dict(term, normalized_term=value)])
    assert [t.normalized_term for t in g.exact(["ＡＢ", "ab", "C"], 1)] == ["ab", "c"]
    assert [p for _, p in db.calls] == [("ab", 1), ("c", 1)]
    assert not g.prefix("a", 3)
    db.expect("normalized_term>%s ORDER BY normalized_term,weight DESC,node_id",
              [dict(term, normalized_term="abc"), dict(term, normalized_term="ac")])
    assert [t.normalized_term for t in g.prefix("AB", 3)] == ["abc"]
    db.expect("ORDER BY refs DESC,priority DESC,sort_name,node_id", [dict(node_id=i) for i in "aab"])
    assert g.postings("ab", True, 3) == ("a", "b")
    assert type(db.calls[-1][1][1]) is int
    db.expect("to_regclass", dict(present=True))
    db.expect("FROM node_terms_pending ORDER BY node_id", [dict(node_id="b")])
    assert g.pending(2) == ("b",)
    db.expect("to_regclass", dict(present=False))
    assert not g.text_ids("word", 4)
    db.expect("to_regclass", dict(present=True))
    db.expect("FROM node_terms WHERE normalized_term=", [term])
    assert g.text_ids("AB", 4) == ("a",)
    db.expect("to_regclass", dict(present=True))
    assert not g.legacy(["ab"], 1, 1, 2).truncated


@pytest.mark.parametrize("cap,configured", [(2, 10), (20, 2)])
def test_legacy_truncates_at_actual_cap_without_parsing_probe(db, cap, configured):
    g = db.graph(legacy_scan_limit=configured)
    db.expect("to_regclass", dict(present=False))
    db.expect("WHERE lower(keyword)", [])
    db.expect("to_regclass", dict(present=True))
    db.expect("ORDER BY o.pos LIMIT", [dict(node_id="x", keyword="y", aliases='["ＡＢ"]'),
                                     dict(node_id="z", keyword="abc", aliases="[]"),
                                     dict(node_id="bad", keyword="ab", aliases="broken")])
    result = g.legacy(["ab"], 3, 3, cap)
    assert result.truncated and result.exact == ("x",) and result.partial == ("z",)
    assert db.calls[-1][1] == (3,)


def test_creation_order_cas_and_atomic_failure(db):
    g = db.graph(write=True)
    db.expect("FROM nodes WHERE node_id=%s FOR UPDATE", [])
    with pytest.raises(StorageError):
        g.put_node(A)
    db.expect("FROM nodes WHERE node_id=%s FOR UPDATE", [])
    db.expect("INSERT INTO graph_origins")
    db.expect("INSERT INTO nodes")
    db.expect("INSERT INTO node_order")
    db.expect("DELETE FROM node_terms")
    db.expect("DELETE FROM node_grams")
    db.expect("FROM nodes WHERE node_id=ANY", [])
    db.expect("DELETE FROM node_terms_pending")
    db.expect("FROM nodes WHERE node_id=ANY", asdict(A))
    assert g.put_node(A, create=True) == A
    assert db.calls[2][1] == ("a",)
    db.expect("FOR UPDATE", asdict(A))
    db.expect("AND summary=%(expected)s", 0)
    with pytest.raises(StorageError, match="冲突"):
        g.put_node(replace(A, summary="new"), expected_summary=A.summary)
    assert db.calls[-1][1]["expected"] == A.summary and db.events[-1] == "rollback-to"


def test_put_edge_locks_both_and_checks_natural_key(db):
    g = db.graph(write=True)
    db.expect("ORDER BY node_id FOR UPDATE", [dict(node_id="a")])
    with pytest.raises(StorageError):
        g.put_edge(E)
    for existing, conflict in [(False, False), (True, False), (True, True)]:
        db.expect("FOR UPDATE", [dict(node_id=i) for i in "ab"])
        db.expect("AND relation=%s", asdict(E) if existing else [])
        if not existing:
            db.expect("INSERT INTO graph_origins")
            db.expect("ON CONFLICT(source_node_id,relation,target_node_id)", asdict(E))
            db.expect("INSERT INTO edge_order")
            assert g.put_edge(E) == E
            assert db.calls[-1][1] == ("e", "a", "b")
        elif conflict:
            with pytest.raises(StorageError):
                g.put_edge(replace(E, weight=7))
        else:
            assert g.put_edge(replace(E, edge_id="new")) == E


@pytest.mark.parametrize("state,start,renew", [("current", None, True), ("current", AT, False),
                                               ("disputed", None, False), ("invalid", None, False),
                                               ("historical", None, False)])
def test_binding_snapshot_max_and_no_resurrection(db, state, start, renew):
    g = db.graph(write=True)
    new = replace(LINK, evidence_weight=0.1, content_hash="updated", evidence="更长")
    combined = replace(new, evidence_weight=0.8)
    db.expect("FROM node_sources", [asdict(LINK)])
    db.expect("INSERT INTO graph_origins")
    db.expect("ON CONFLICT(node_id,source_id)")
    db.expect("ORDER BY fact_id DESC LIMIT 1 FOR UPDATE", asdict(replace(FACT, status=state, valid_from=start)))
    if renew:
        db.expect("UPDATE fact_versions SET status='historical'")
        db.expect("INSERT INTO fact_versions")
    db.expect("FROM node_sources", [asdict(combined)])
    db.expect("COUNT(b.source_id)", [dict(node_id="a", weight=0.8, ref_count=1, n=1, w=0.8)])
    assert g.bind([new], [], "max").nodes == (combined,)
    assert db.calls[1][1] == ("manual",)
    if renew:
        assert db.calls[5][1] == ("node", "a", "manual", "a", "updated", 0.8, "更长")


def test_edge_lineage_bytes_and_write_mismatch_rollback(db):
    g = db.graph(write=True)
    db.expect("FROM edge_sources", [])
    db.expect("INSERT INTO graph_origins")
    db.expect("INSERT INTO edge_sources")
    db.expect("FROM fact_versions", [])
    db.expect("SELECT source_node_id,relation", dict(source_node_id="汉", relation=E.relation))
    db.expect("INSERT INTO fact_versions")
    db.expect("FROM edge_sources", [])
    with pytest.raises(StorageError, match="绑定写入冲突"):
        g.bind([], [EDGE_LINK], "replace")
    assert db.calls[5][1][3].encode() == '["汉","关联\\"词"]'.encode()
    assert db.events[-1] == "rollback-to"


def test_unbind_scope_and_real_recalc_effects(db):
    g = db.graph(write=True)
    db.expect("DELETE FROM node_sources WHERE source_id=%s AND node_id=ANY", [asdict(LINK)])
    db.expect("MAX(b.evidence_weight)", [dict(node_id="a", ref_count=1, weight=0.8, n=0, w=None)])
    db.expect("UPDATE nodes SET ref_count")
    db.expect("UPDATE node_grams SET refs")
    assert g.unbind("manual", nodes=["a"]).nodes == (LINK,)
    assert db.calls[-2][1] == (0, 0.0, "a")
    db.expect("FROM edges o LEFT JOIN edge_sources", [dict(edge_id="e", n=0, w=None)])
    db.expect("DELETE FROM edges")
    db.expect("FROM nodes o LEFT JOIN node_sources", [dict(node_id="a", ref_count=0, weight=0, n=2, w=1.2)])
    db.expect("UPDATE nodes SET ref_count")
    db.expect("UPDATE node_grams SET refs")
    result = g.recalc(["a", "a", "missing"], ["e", "missing"])
    assert result.counts.values == {"nodes": 1, "edges": 1, "removed_edges": 1}
    assert result.edges == ("e",) and result.nodes == ("a",)


def test_unbind_managed_edge_keeps_fact_history_and_removes_graph_support(db):
    g = db.graph(write=True)
    preserved = (
        replace(FACT, fact_id=10, kind="edge", subject_id="e", valid_from=AT),
        replace(FACT, fact_id=11, kind="edge", subject_id="e", status="disputed"),
        replace(FACT, fact_id=12, kind="edge", subject_id="e", status="invalid"),
    )
    db.expect("DELETE FROM edge_sources WHERE source_id=%s AND edge_id=ANY", [asdict(EDGE_LINK)])
    db.expect("FROM edges o LEFT JOIN edge_sources", [dict(edge_id="e", support_count=1, weight=1, n=0, w=None)])
    db.expect("DELETE FROM edges", 1)
    assert g.unbind("another", edges=["e"]).edges == (EDGE_LINK,)
    assert preserved[0].valid_from == AT and tuple(f.status for f in preserved[1:]) == ("disputed", "invalid")
    assert not any("fact_versions" in sql or "fact_status_events" in sql for sql, _ in db.calls)


def test_explicit_remove_keeps_managed_fact_rows_and_hides_unbound_objects(db):
    preserved = (
        replace(FACT, fact_id=20, valid_from=AT),
        replace(FACT, fact_id=21, kind="edge", subject_id="e", status="disputed"),
        replace(FACT, fact_id=22, kind="edge", subject_id="e", status="invalid"),
    )
    g = db.graph(write=True)
    db.expect("FROM nodes WHERE", asdict(A))
    db.expect("FROM edges WHERE", [])
    db.expect("SELECT mention_id FROM mention_nodes", [])
    db.expect("SELECT group_id FROM group_nodes", [])
    db.expect("SELECT source_id FROM node_sources", [])
    db.expect("DELETE FROM node_sources", 0)
    db.expect("DELETE FROM group_nodes", 0)
    db.expect("DELETE FROM nodes", 1)
    db.expect("DELETE FROM node_terms", 1)
    db.expect("DELETE FROM node_grams", 1)
    db.expect("FROM nodes WHERE node_id=ANY", [])
    db.expect("DELETE FROM node_terms_pending", 1)
    assert g.remove_node("a").counts.values["nodes"] == 1
    db.expect("FROM visible_nodes WHERE", [])
    assert g.nodes(["a"], "current") == ()
    db.expect("FROM fact_versions", [])
    assert not g.facts(FactFilter(kind="node", subject_id="a")).items

    g = db.graph(write=True)
    db.expect("FROM edges WHERE", asdict(E))
    db.expect("DELETE FROM relation_mentions", 0)
    db.expect("SELECT source_id FROM edge_sources", [])
    db.expect("DELETE FROM edge_sources", 0)
    db.expect("DELETE FROM edges", 1)
    assert g.remove_edge("e").counts.values["edges"] == 1
    db.expect("FROM visible_edges WHERE", [])
    assert g.edges(["e"], "current") == ()
    db.expect("FROM fact_versions", [])
    assert not g.facts(FactFilter(kind="edge", subject_id="e")).items
    assert preserved[0].valid_from == AT and tuple(f.status for f in preserved[1:]) == ("disputed", "invalid")
    assert not any("DELETE FROM fact_versions" in sql or "UPDATE fact_versions" in sql
                   or "DELETE FROM fact_status_events" in sql for sql, _ in db.calls)


def test_unchanged_binding_without_snapshot(db):
    g = db.graph(write=True)
    db.expect("FROM node_sources", asdict(LINK))
    db.expect("ORDER BY fact_id DESC LIMIT 1 FOR UPDATE", [])
    db.expect("INSERT INTO fact_versions")
    db.expect("FROM node_sources", asdict(LINK))
    db.expect("FROM nodes o", dict(node_id="a", ref_count=1, n=1, weight=0.8, w=0.8))
    assert g.bind([LINK], [], "replace").nodes == (LINK,)
    assert db.calls[2][1] == ("node", "a", "manual", "a", "h", 0.8, None)


M1 = EntityMention(mention_id="m", source_id="s", content_hash="h", local_id="a",
                   keyword="甲", summary="", created_at=AT)
M2 = replace(M1, local_id="b", mention_id="n")
R = RelationMention(mention_id="r", source_id="s", content_hash="h", source_mention_id="m",
                    relation="关联", target_mention_id="n", created_at=AT)


def test_mentions_replace_version_in_inverse_order_and_recalc_old_and_new(db):
    g = db.graph(write=True)
    rows = Mentions(entities=tuple(replace(m, content_hash="v2") for m in (M1, M2)),
                    assigned=(Assignment(mention_id="m", node_id="b"),),
                    relations=(replace(R, content_hash="v2"),))
    db.expect("ORDER BY node_id FOR UPDATE", dict(node_id="b"))
    db.expect("FROM entity_mentions", [asdict(M1), asdict(M2)])
    db.expect("FROM relation_mentions", asdict(R))
    db.expect("SELECT mention_id,node_id", dict(mention_id="m", node_id="a"))
    db.expect("DELETE FROM relation_mentions WHERE source_id=%s AND content_hash=%s")
    db.expect("SELECT node_id FROM mention_nodes", dict(node_id="a"))
    db.expect("DELETE FROM relation_mentions WHERE (FALSE)")
    db.expect("DELETE FROM mention_nodes")
    db.expect("DELETE FROM entity_mentions")
    db.expect("INSERT INTO entity_mentions")
    db.expect("INSERT INTO entity_mentions")
    db.expect("INSERT INTO mention_nodes")
    db.expect("INSERT INTO relation_mentions")
    db.expect("FROM nodes o", [])
    g.put_mentions(rows)
    assert db.calls[4][1] == ("s", "h", ["r"])
    assert set(db.calls[8][1]["ids"]) == {"m", "n"}
    assert db.calls[-2][1] == asdict(rows.relations[0])
    assert set(db.calls[-1][1][0]) == {"a", "b"}


def test_same_version_snapshot_removes_relation_even_when_both_entities_remain(db):
    g = db.graph(write=True)
    db.expect("FROM entity_mentions", [asdict(M1), asdict(M2), asdict(replace(M1, mention_id="x", content_hash="v0"))])
    db.expect("FROM relation_mentions", [asdict(R), asdict(replace(R, mention_id="y", content_hash="v0"))])
    db.expect("FROM mention_nodes", [])
    db.expect("DELETE FROM relation_mentions WHERE source_id=%s AND content_hash=%s")
    g.put_mentions(Mentions(entities=(M1, M2), assigned=(), relations=()))
    assert db.calls[-1][1] == ("s", "h", ["r"])


def test_mention_conflicts_before_write_and_remove_actual_counts(db):
    g = db.graph(write=True)
    db.expect("FROM entity_mentions", asdict(M1))
    with pytest.raises(StorageError, match="其他来源"):
        g.put_mentions(Mentions(entities=(replace(M1, source_id="other"), replace(M2, content_hash="v2")),
                                relations=(), assigned=()))
    db.expect("FROM entity_mentions", [asdict(M1), asdict(replace(M2, source_id="other"))])
    db.expect("FROM relation_mentions", [])
    with pytest.raises(StorageError, match="来源或版本"):
        g.put_mentions(Mentions(entities=(), relations=(R,), assigned=()))
    assert all(sql.startswith("SELECT") for sql, _ in db.calls)
    for ids, counts in [(["m"], (2, 1, 1)), (["r"], (1, 0, 0))]:
        db.expect("DELETE FROM relation_mentions WHERE (source_id=", counts[0])
        db.expect("DELETE FROM mention_nodes WHERE mention_id IN", counts[1])
        db.expect("DELETE FROM entity_mentions", counts[2])
        assert g.remove_mentions("s", ids).values == dict(zip(("relations", "assigned", "entities"), counts))
        assert all(p == dict(source="s", ids=ids) for _, p in db.calls[-3:])


@pytest.mark.parametrize("op,kind", [("merge", "edge"), ("merge", "node")])
def test_protected_lineage_blocks_destructive_writes(db, op, kind):
    g = db.graph(write=True)
    if op == "merge":
        db.expect("ORDER BY node_id FOR UPDATE", [dict(node_id=i) for i in "ab"])
    db.expect("FROM edges WHERE", asdict(E))
    db.expect("valid_from IS NOT NULL", [{}] if kind == "node" else [])
    if kind == "edge":
        db.expect("status IN ('disputed','invalid')", [{}])
    with pytest.raises(StorageError, match="谱系"):
        g.merge(A, "b")
    assert db.calls[-1][1][0] == kind
    assert all(sql.startswith("SELECT") for sql, _ in db.calls)


def test_merge_moves_binding_edges_assignments_and_recounts_groups_last(db):
    g = db.graph(write=True)
    old = replace(E, edge_id="x", source_node_id="c")
    db.expect("ORDER BY node_id FOR UPDATE", [dict(node_id=i) for i in "ab"])
    db.expect("ORDER BY edge_id", [asdict(E), asdict(old)])
    db.expect("valid_from IS NOT NULL", [])
    db.expect("valid_from IS NOT NULL", [])
    db.expect("SELECT group_id FROM group_nodes", dict(group_id="g"))
    db.expect("FROM node_sources", asdict(replace(LINK, node_id="b")))
    db.expect("AND source_id=%s", [])
    db.expect("INSERT INTO graph_origins")
    db.expect("INSERT INTO node_sources")
    db.expect("SELECT * FROM fact_versions", [])
    db.expect("INSERT INTO fact_versions")
    db.expect("FROM edge_sources", asdict(EDGE_LINK))
    db.expect("DELETE FROM edges")
    db.expect("AND relation=%s", [])
    db.expect("UPDATE edges SET source_node_id")
    db.expect("UPDATE edge_order SET src")
    db.expect("FROM edge_sources", asdict(replace(EDGE_LINK, edge_id="x")))
    db.expect("UPDATE mention_nodes SET node_id", 2)
    db.expect("INSERT INTO group_nodes")
    db.expect("SELECT * FROM nodes", asdict(A))
    db.expect("DELETE FROM nodes")
    db.expect("DELETE FROM node_terms")
    db.expect("DELETE FROM node_grams")
    db.expect("FROM nodes WHERE", [])
    db.expect("DELETE FROM node_terms_pending")
    db.expect("FROM edges o", dict(edge_id="x", support_count=1, n=1, w=1, weight=1))
    db.expect("FROM nodes o", dict(node_id="a", ref_count=0, n=1, w=0.8, weight=1))
    db.expect("UPDATE nodes SET ref_count")
    db.expect("UPDATE node_grams SET refs")
    db.expect("UPDATE groups g SET")
    result = g.merge(A, "b")
    assert db.calls[8][1] == asdict(LINK)
    assert db.calls[14][1] == db.calls[15][1] == ("c", "a", "x")
    assert result.counts.values == dict(nodes=1, edges=1, assigned=2, groups=1)
    assert result.edges == ("e", "x") and result.sources == ("another", "manual")
    assert "edge_count" not in db.calls[-1][0]


def test_merge_source_change_creates_new_edge_lineage_like_lite(monkeypatch):
    from core.storage.heavy_repository import graph_writes as heavy_writes

    class Tx:
        writable = True
        closed = False
        deadline = monotonic() + 30

        def check(self, *, write=False):
            assert write

        @contextmanager
        def savepoint(self):
            yield

        def all(self, sql, params=()):
            assert "SELECT group_id FROM group_nodes" in sql
            return []

        def one(self, sql, params=(), *, write=False):
            if "FROM fact_versions" in sql:
                return {"fact_id": 1}
            return None

        def run(self, sql, params=()):
            return 1

    tx = Tx()
    repo = HeavyGraphWriteRepository(tx, PIN)
    edge = replace(E, edge_id="old", source_node_id="b", target_node_id="c")
    created = replace(edge, edge_id="new", source_node_id="a", target_node_id="c")
    calls = []
    monkeypatch.setattr(heavy_writes, "require_nodes", lambda *_: None)
    monkeypatch.setattr(heavy_writes, "has_managed_facts", lambda *_: False)
    monkeypatch.setattr(heavy_writes, "refresh", lambda *_: None)
    monkeypatch.setattr(repo, "incident", lambda *_: (edge,))
    monkeypatch.setattr(repo, "triple", lambda *_: None)
    monkeypatch.setattr(repo, "_merge_links", lambda *args: None)
    monkeypatch.setattr(repo, "put_edge", lambda row: calls.append(row) or created)
    monkeypatch.setattr(repo, "put_node", lambda row: row)
    monkeypatch.setattr(repo, "recalc", lambda *_: SimpleNamespace(
        counts=SimpleNamespace(values={"removed_edges": 0})))
    result = repo.merge(A, "b")
    assert len(calls) == 1 and calls[0].edge_id != "old"
    assert (calls[0].source_node_id, calls[0].target_node_id) == ("a", "c")
    assert result.edges == ("new", "old")
    lite = open("core/storage/lite_repository/graph_writes.py", encoding="utf-8").read()
    assert "if dest is None and (left == edge.source_node_id or not tx.one(" in lite


@pytest.mark.parametrize("edge_count", [9, None])
def test_group_replaces_members_and_returns_actual_invalidations(db, edge_count):
    g = db.graph(write=True)
    db.expect("ORDER BY node_id FOR UPDATE", [dict(node_id=i) for i in "ab"])
    db.expect("INSERT INTO groups")
    db.expect("DELETE FROM group_nodes")
    db.expect("INSERT INTO group_nodes", 2)
    g.put_group(Group(group_id="g", summary="", node_count=7, edge_count=edge_count), ["b", "a", "a"])
    assert db.calls[1][1]["node_count"] == 2 and db.calls[1][1]["edge_count"] == edge_count
    assert db.calls[3][1] == ("g", ["b", "a"])
    db.expect("DELETE FROM groups WHERE group_id=ANY", dict(group_id="g"))
    invalid = g.invalidate_groups(["g", "g", "missing"])
    assert invalid.groups == ("g",) and invalid.counts.values == {"groups": 1}


def test_refresh_uses_lite_terms_and_grams_and_clears_pending_last(db):
    g = db.graph(write=True)
    db.expect("DELETE FROM node_terms")
    db.expect("DELETE FROM node_grams")
    db.expect("FROM nodes WHERE", asdict(replace(A, ref_count=2, weight=0.75)))
    db.expect("INSERT INTO node_terms")
    db.expect("INSERT INTO node_grams")
    db.expect("DELETE FROM node_terms_pending")
    g.refresh_terms(["a", "a", "gone"])
    assert db.calls[3][1] == ("a", node_terms._terms(A.keyword, A.aliases))
    assert db.calls[4][1] == ("a", 2, 0.75, A.keyword, node_terms._grams(A.keyword, A.aliases, A.summary, A.tags))
    assert "CASE WHEN j->>1='1'" in db.calls[4][0]
    assert db.calls[-1][1] == (["a", "gone"],)
    assert db.events == ["savepoint", "release"]


def test_record_zero_length_validation_and_binding_snapshot(db):
    g = db.graph(write=True)
    for change in (dict(valid_from=NEXT, valid_until=AT), dict(confidence=float("nan")),
                   dict(status="historical", valid_until=NEXT)):
        with pytest.raises(ValueError):
            g.record(replace(ASSERTION, **change))
    stamped = replace(FACT, fact_id=2, recorded_basis="assertion", valid_from=AT, valid_until=AT)
    db.expect("FROM node_sources", BINDING)
    db.expect("ORDER BY fact_id DESC", asdict(FACT))
    db.expect("INSERT INTO fact_versions", asdict(stamped))
    db.expect("SET status='historical' WHERE fact_id=")
    assert g.record(replace(ASSERTION, valid_until=AT)) == stamped
    assert db.calls[-2][1][:9] == ("node", "a", "manual", "a", "h", 0.8, None, AT, AT)


def test_future_supersession_cross_lineage_and_cas(db):
    g = db.graph(write=True)
    old = replace(FACT, recorded_basis="assertion", valid_from=AT)
    new = replace(old, fact_id=2, valid_from=NEXT)
    for cross, changed in [(True, 0), (False, 0), (False, 1)]:
        db.expect("FROM node_sources", BINDING)
        db.expect("ORDER BY fact_id DESC", asdict(old))
        db.expect("WHERE fact_id=%s FOR UPDATE", asdict(replace(old, lineage_key="other") if cross else old))
        db.expect("FROM node_sources", BINDING)
        assertion = replace(ASSERTION, valid_from=NEXT, supersedes=1)
        if cross:
            with pytest.raises(ValueError, match="谱系"):
                g.record(assertion)
            continue
        db.expect("INSERT INTO fact_versions", asdict(new))
        db.expect("AND superseded_by IS NULL", changed)
        if changed:
            assert g.record(assertion) == new
        else:
            with pytest.raises(StorageError, match="替代冲突"):
                g.record(assertion)
        assert db.calls[-1][1] == (NEXT, "current", 2, 1)


def test_status_transitions_trigger_only_and_fixed_archive(db):
    g = db.graph(write=True)
    for old, state in [("invalid", "current"), ("disputed", "current"),
                       ("current", "historical"), ("current", "disputed")]:
        db.expect("WHERE fact_id=%s FOR UPDATE", asdict(replace(FACT, status=old)))
        db.expect("FROM node_sources", BINDING)
        if old == "disputed":
            db.expect("AND fact_id>%s", [{"?column?": 1}])
        if state == "disputed":
            db.expect("AND status=%s RETURNING", asdict(replace(FACT, status=state)))
            assert g.status(1, state).status == state
        else:
            with pytest.raises(ValueError):
                g.status(1, state)
    db.expect("WHERE status='current' AND valid_until<=%s", 3)
    assert g.archive("2026-12-26T08:00:00.000001+08:00") == 3
    assert db.calls[-1][1] == (NEXT,)
    assert not any("fact_status_events" in sql or "now()" in sql for sql, _ in db.calls)


def test_aborted_publish_is_not_a_normal_discard(db):
    with pytest.raises(StorageError, match="失效"):
        with db.uow().graph_write() as tx:
            tx.publish()
            tx._session.aborted = True
    assert db.events[-2:] == ["rollback", "return"]


def test_remove_edge_cleans_relations_and_returns_actual_sources(db):
    g = db.graph(write=True)
    db.expect("FROM edges WHERE", asdict(E))
    db.expect("DELETE FROM relation_mentions", [dict(source_id="s"), dict(source_id="s")])
    db.expect("SELECT source_id FROM edge_sources", dict(source_id="another"))
    db.expect("DELETE FROM edge_sources")
    db.expect("DELETE FROM edges")
    deleted = g.remove_edge("e")
    assert db.calls[1][1] == (E.relation, "a", "b")
    assert deleted.counts.values["relations"] == 2 and deleted.counts.values["edges"] == 1
    assert deleted.edges == ("e",) and deleted.sources == ("another", "s")


def test_remove_node_inverse_cleanup_and_effects(db):
    g = db.graph(write=True)
    db.expect("FROM nodes WHERE", asdict(A))
    db.expect("ORDER BY edge_id", [asdict(E)])
    db.expect("SELECT mention_id FROM mention_nodes", dict(mention_id="m"))
    db.expect("SELECT source_id FROM entity_mentions", dict(source_id="s"))
    db.expect("DELETE FROM relation_mentions WHERE (FALSE)")
    db.expect("DELETE FROM mention_nodes")
    db.expect("DELETE FROM entity_mentions")
    db.expect("SELECT group_id FROM group_nodes", dict(group_id="g"))
    db.expect("SELECT source_id FROM node_sources", dict(source_id="manual"))
    db.expect("DELETE FROM node_sources")
    db.expect("DELETE FROM group_nodes")
    db.expect("SELECT source_id FROM edge_sources", dict(source_id="another"))
    db.expect("DELETE FROM edge_sources")
    db.expect("DELETE FROM edges")
    db.expect("DELETE FROM nodes")
    db.expect("DELETE FROM node_terms")
    db.expect("DELETE FROM node_grams")
    db.expect("FROM nodes WHERE", [])
    db.expect("DELETE FROM node_terms_pending")
    db.expect("UPDATE groups g SET")
    deleted = g.remove_node("a")
    assert deleted.groups == ("g",) and deleted.sources == ("another", "manual", "s")
    assert deleted.counts.values == dict(nodes=1, edges=1, node_sources=1, edge_sources=1,
                                         entities=1, relations=1, assigned=1, group_nodes=1)
    assert "edge_count" not in db.calls[-1][0]


def test_fact_selects_against_lite_reference_in_memory(db, monkeypatch):
    """仅执行可移植 SELECT，替换参数标记；不模拟 PG 类型、触发器或隔离级别。"""
    from core.storage import facts

    monkeypatch.setattr(facts, "now_utc", lambda: AT)
    lite = sqlite3.connect(":memory:")
    lite.row_factory = sqlite3.Row
    try:
        columns = ",".join(asdict(FACT))
        lite.executescript(f"""
            CREATE TABLE fact_versions({columns});
            CREATE TABLE fact_status_events(fact_id,changed_at,event_id,old_status,new_status);
            CREATE TABLE node_sources(node_id,source_id);
            CREATE TABLE edge_sources(edge_id,source_id);
            INSERT INTO node_sources VALUES ('a','manual');
            INSERT INTO edge_sources VALUES ('e','another');
        """)
        for row in (FACT, replace(FACT, fact_id=2, valid_from=AT, valid_until=NEXT),
                    replace(FACT, fact_id=3, valid_from=AT, valid_until=AT),
                    replace(FACT, fact_id=4, valid_from=AT, status="historical", valid_until=NEXT),
                    replace(FACT, fact_id=5, valid_from=AT, source_id="orphan"),
                    replace(FACT, fact_id=6, valid_from=AT, status="invalid"),
                    replace(FACT, fact_id=7, valid_from=NEXT, status="disputed"),
                    replace(FACT, fact_id=8, valid_from=AT, kind="edge", subject_id="e", source_id="another")):
            lite.execute("INSERT INTO fact_versions VALUES (" + ",".join("?" for _ in asdict(row)) + ")",
                         tuple(asdict(row).values()))
        lite.execute("INSERT INTO fact_status_events VALUES (6,?,9,'current','invalid')", (AT,))

        def execute(sql, params):
            sql = re.sub(r"%\((\w+)\)s", r":\1", sql).replace("%s", "?")
            return [dict(row) for row in lite.execute(sql, params)]

        monkeypatch.setattr(db, "dispatch", execute)
        g = db.graph()
        assert [i.fact.fact_id for i in g.facts(FactFilter()).items] == [2, 8]
        assert [i.fact.fact_id for i in g.facts(FactFilter(mode="at", at=AT)).items] == [2, 4, 8]
        assert [f.fact_id for f in g.latest("node", "a")] == [7]
        assert g.boundary(AT) == Boundary(start=AT, end=AT, fact=8, event=9)
        for f in (FactFilter(), FactFilter(mode="at", at=NEXT), FactFilter(mode="history", offset=1, limit=3),
                  FactFilter(mode="changes", since=AT, until=NEXT)):
            expected = facts.query_facts(lite, **asdict(f))
            actual = g.facts(f)
            assert actual.more == expected["has_more"]
            assert len(actual.items) == len(expected["items"])
            for item, ref in zip(actual.items, expected["items"], strict=True):
                flat = asdict(item)
                flat.update(flat.pop("fact"))
                assert {k: flat[k] for k in ref} == ref and item.fact.source_id != "orphan"
    finally:
        lite.close()
