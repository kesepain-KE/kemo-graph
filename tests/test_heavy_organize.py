"""Heavy 整理的离线仓储边界；仅 golden 使用 Lite 内存库作为对照。"""
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import sqlite3
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS

import pytest

from core.graph.candidates import _find_candidates
from core.graph.errors import GraphOrganizerError
from core.maintenance import heavy_organize as org
from core.maintenance.control import Cancelled, Control
from core.storage.contracts.repository import (
    Cursor, Edge, Node, NodeLink, Page, RevisionChanged, Revisions, StorageError,
)

REV = Revisions("store", 0, 1, 2, 3)


def node(i, keyword=None, summary=None, **kw):
    return Node(node_id=i, keyword=keyword or i, summary=summary or "摘要" + i, **kw)


def edge(i, a, b):
    return Edge(edge_id=i, source_node_id=a, target_node_id=b, relation="相关", support_count=1)


class Factory:
    def __init__(self, nodes, edges=(), *, batch=2):
        self.ctx = NS(settings=NS(maintenance=NS(batch_documents=batch), graph_organize_similarity=0.675,
                                  graph_tool_max_iterations=10))
        self.budget = Control(monotonic() + 60)
        self.rev = REV
        self.rows = {n.node_id: n for n in sorted(nodes, key=lambda n: n.node_id)}
        self.edges = sorted(edges, key=lambda e: e.edge_id)
        self.calls, self.pages, self.groups = [], [], []
        self.busy = False
        self.reject = None
        self.snapshot_count = 0

    def revisions(self):
        assert not self.busy
        return self.rev

    @contextmanager
    def snapshot(self, *, expected, deadline):
        assert not self.busy and deadline == self.budget.deadline
        if expected != self.rev:
            raise RevisionChanged(expected, self.rev)
        self.snapshot_count += 1
        self.busy = True
        try:
            yield NS(graph=self)
        finally:
            self.busy = False

    def page(self, name, rows, window):
        assert self.busy and 1 <= window.limit <= 100 and not window.offset
        start = int(window.after.keys[0]) if window.after else 0
        stop = start + window.limit
        self.pages.append((name, start))
        after = Cursor(revision=self.rev, order="id", keys=(str(stop),)) if stop < len(rows) else None
        return Page(items=rows[start:stop], more=after is not None, after=after, rev=self.rev)

    def page_nodes(self, window, order, view):
        assert (order, view) == ("id", "raw")
        return self.page("nodes", list(self.rows.values()), window)

    def page_edges(self, window, view):
        assert view == "raw"
        return self.page("edges", self.edges, window)

    def nodes(self, ids, view):
        assert self.busy and view == "raw"
        return tuple(self.rows[i] for i in ids)

    def incident(self, ids, view, batch):
        assert self.busy and view == "raw"
        return (e for e in self.edges if e.source_node_id in ids or e.target_node_id in ids)

    def bindings(self, kind, ids):
        assert self.busy and kind == "node"
        return NS(nodes=[NodeLink(node_id=ids[0], source_id="s", content_hash="h")])

    @contextmanager
    def write(self, domains, *, expected, deadline):
        assert domains == frozenset({"graph", "rag"}) and not self.busy
        assert expected == REV and deadline == self.budget.deadline
        if expected != self.rev:
            raise RevisionChanged(expected, self.rev)
        old = self.rows.copy(), self.groups.copy()
        self.calls.append("write")
        self.busy = True
        try:
            yield NS(graph=self, rag=self)
            assert self.calls[-1] == "publish"
            self.rev = replace(REV, graph=REV.graph + 1)
        except BaseException:
            self.calls.append("rollback")
            self.rows, self.groups = old
            raise
        finally:
            self.busy = False

    def remap(self, old, new):
        assert old in self.rows and new in self.rows
        self.calls.append(("remap", old, new))

    def merge(self, keep, drop):
        assert isinstance(keep, Node)
        self.calls.append(("merge", keep.node_id, drop))
        if drop == self.reject:
            raise StorageError("无法无损合并受保护的事实谱系")
        self.rows.pop(drop)
        self.rows[keep.node_id] = keep

    def invalidate_groups(self):
        self.calls.append("invalidate")
        self.groups.clear()
        return NS(groups=("old",))

    def remove_owners(self, table, ids):
        self.calls.append((table, tuple(ids)))

    def put_group(self, group, ids):
        self.groups.append((group, tuple(ids)))
        self.calls.append("group")

    def publish(self):
        assert self.busy
        self.calls.append("publish")


def run(f, **kw):
    return org.organize(f, f.ctx, REV, f.budget, **kw)


def pair():
    return Factory([node("a", "Abc", "短", aliases='["共同"]', ref_count=3, created_at="old"),
                    node("b", "Ｂ", "更长的摘要", aliases='["共同"]'), node("z", "XYZ")],
                   [edge("e", "b", "z")])


@pytest.mark.parametrize("size", [0, 63, 64, 65, 220])
def test_lite_golden_and_block_boundary(size, monkeypatch):
    nodes = [node(f"n{i:03}", chr(0x4e00 + i), aliases='["共享","别名"]' if size > 200 else None)
             for i in range(size)]
    edges = []
    if 0 < size <= 65:
        nodes[0] = node("n000", "abcd", "相同")
        nodes[-1] = node(nodes[-1].node_id, "abef", "相同")
        nodes[1] = node("n001", "乙", aliases='["ＡＢＣＤ"]')
        edges = [edge("1", "n000", "n002"), edge("2", nodes[-1].node_id, "n002")]
    f = Factory(nodes, edges, batch=400)
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE nodes(node_id,keyword,summary,aliases,tags,weight,ref_count)")
        db.execute("CREATE TABLE edges(source_node_id,relation,target_node_id)")
        db.executemany("INSERT INTO nodes VALUES(?,?,?,?,?,?,?)",
                       [(n.node_id, n.keyword, n.summary, n.aliases, n.tags, n.weight, n.ref_count) for n in nodes])
        db.executemany("INSERT INTO edges VALUES(?,?,?)",
                       [(e.source_node_id, e.relation, e.target_node_id) for e in edges])
        expected = _find_candidates(db, threshold=f.ctx.settings.graph_organize_similarity)
    blocks = []
    cdist = org.process.cdist

    def score(left, right, **kw):
        assert not f.busy
        blocks.append(len(left))
        return cdist(left, right, **kw)

    monkeypatch.setattr(org.process, "cdist", score)
    actual = org._full_candidates(f, f.ctx, REV, [org._dto(n) for n in nodes], f.budget)
    assert actual == expected
    if 0 < size <= 65:
        assert {x.reason for x in actual} == {"semantic_similarity", "exact_term"}
        assert len(blocks) == (size + 63) // 64
    else:
        assert not blocks and len(actual) == min(size, 200)


def test_capacity_and_explicit_exact(monkeypatch):
    f = pair()
    monkeypatch.setattr(org, "FULL_LITE_NODE_LIMIT", 2)
    monkeypatch.setattr(org, "chat_with_tools", lambda *a, **kw: pytest.fail("unexpected LLM"))
    monkeypatch.setattr(org, "chat", lambda *a, **kw: pytest.fail("unexpected synthesis"))
    result = run(f)
    assert not result.ok and result.errors == ("candidate_capacity_exceeded",)
    assert not f.calls and not result.counts.values["merged"]
    result = run(f, use_llm=False)
    assert result.ok and result.warnings == ("candidate_mode=exact_term",)
    assert result.counts.values == dict(candidates=1, planned_merges=1, merged=1, kept_separate=0, llm_calls=0)
    assert f.rows["a"].summary == "更长的摘要" and f.rows["a"].created_at == "old"
    assert f.calls == ["write", ("remap", "b", "a"), ("merge", "a", "b"),
                       ("entity_embeddings", ("b",)), "invalidate", ("community_embeddings", ("old",)), "publish"]


def test_exact_skips_semantic_and_resolves_before_ranking():
    f = Factory([node("a", "same", ref_count=2), node("b", "Same", ref_count=3),
                 node("c", "SAME", ref_count=1), node("d", "sameX")])
    assert run(f, use_llm=False).counts.values["merged"] == 2
    assert set(f.rows) == {"b", "d"} and f.calls.count("publish") == 1


def test_tools_redirect_and_synthesis_fallback(monkeypatch):
    f = pair()

    def tools(system, user, schemas, handle, *, settings, max_iterations):
        assert not f.busy and settings is f.ctx.settings and max_iterations == 10
        assert schemas is org.ORGANIZER_TOOL_SCHEMAS and system == org.build_system_prompt()
        assert json.loads(user)["candidate_count"] == 1
        handle("get_entity", {"node_id": "a"})
        payload = handle("get_entity", {"node_id": "b"})
        assert payload["relations"][0]["target_keyword"] == "XYZ"
        assert payload["sources"] == [dict(source_id="s", content_hash="h", evidence_weight=1.0, evidence=None)]
        handle("keep_separate", dict(left_node_id="a", right_node_id="b", reason="先保留"))
        assert handle("merge_entities", dict(keep_node_id="a", merge_node_id="b",
                                             keyword="新 名", summary=None))["status"] == "planned"
        before = f.snapshot_count
        payload = handle("get_entity", {"node_id": "b"})
        assert f.snapshot_count == before + 1 and not f.busy
        assert (payload["node_id"], payload["keyword"], payload["summary"]) == ("a", "新 名", "更长的摘要")
        handle("finish", {"note": "完成"})

    def fail(*args, **kwargs):
        assert not f.busy
        raise RuntimeError("upstream")

    monkeypatch.setattr(org, "chat_with_tools", tools)
    monkeypatch.setattr(org, "chat", fail)
    result = run(f)
    assert result.warnings == ("candidate_mode=full_lite", "summary_synthesis_failed")
    assert result.counts.values == dict(candidates=1, planned_merges=1, merged=1, kept_separate=1, llm_calls=2)


@pytest.mark.parametrize("mode", ["uninspected", "unfinished", "drift", "cancel", "tool_drift"])
def test_planning_failure_never_writes(monkeypatch, mode):
    f = pair()
    event = Event()

    def tools(system, user, schemas, handle, **kwargs):
        if mode == "tool_drift":
            f.rev = replace(REV, graph=99)
            with pytest.raises(RevisionChanged):
                handle("get_entity", {"node_id": "a"})
            return
        if mode != "uninspected":
            for i in ("a", "b"):
                handle("get_entity", {"node_id": i})
        handle("merge_entities", dict(keep_node_id="a", merge_node_id="b", summary="新"))
        if mode != "unfinished":
            handle("finish", {})
        if mode == "drift":
            f.rev = replace(REV, graph=99)
        if mode == "cancel":
            event.set()

    monkeypatch.setattr(org, "chat_with_tools", tools)
    error = dict(drift=RevisionChanged, tool_drift=RevisionChanged, cancel=Cancelled).get(mode, GraphOrganizerError)
    with pytest.raises(error):
        run(f, cancel=event)
    assert not f.calls


def test_keep_separate_only_does_not_publish(monkeypatch):
    f = pair()

    def tools(system, user, schemas, handle, **kwargs):
        for i in ("a", "b"):
            handle("get_entity", {"node_id": i})
        for a, b in (("a", "b"), ("b", "a")):
            handle("keep_separate", dict(left_node_id=a, right_node_id=b, reason="异义"))
        handle("finish", {})

    monkeypatch.setattr(org, "chat_with_tools", tools)
    result = run(f)
    assert result.ok and not f.calls
    assert result.counts.values == dict(candidates=1, planned_merges=0, merged=0, kept_separate=1, llm_calls=1)


def test_synthesis_does_not_swallow_revision_or_cancel(monkeypatch):
    f = pair()

    def tools(system, user, schemas, handle, **kwargs):
        for i in ("a", "b"):
            handle("get_entity", {"node_id": i})
        handle("merge_entities", dict(keep_node_id="a", merge_node_id="b", summary=None))
        handle("finish", {})

    monkeypatch.setattr(org, "chat_with_tools", tools)
    for failure in (Cancelled(), RevisionChanged(REV, None)):
        def fail(*a, **kw):
            raise failure

        monkeypatch.setattr(org, "chat", fail)
        with pytest.raises(type(failure)):
            run(f)
        assert not f.calls


def test_protected_second_merge_rolls_back():
    f = Factory([node(i, "same") for i in "abc"])
    f.reject = "c"
    with pytest.raises(StorageError, match="受保护"):
        run(f, use_llm=False)
    assert list(f.rows) == list("abc") and f.calls[-1] == "rollback" and "publish" not in f.calls
    assert f.calls.count("write") == 1 and ("merge", "a", "b") in f.calls


def test_deadline_and_bad_json():
    f = pair()
    f.budget = Control(0)
    with pytest.raises(TimeoutError):
        run(f)
    assert not f.pages
    for field in ("aliases", "tags"):
        with pytest.raises(GraphOrganizerError, match=field):
            run(Factory([node("a", **{field: "[1]"})]))
