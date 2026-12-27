"""B1b-R5：只操作 pytest 的隔离合成库。"""
from asyncio import CancelledError
from contextlib import closing
from dataclasses import replace
from inspect import signature
from time import monotonic

import pytest

from core.graph.search import prepare_node_search
from core.settings import AppConfig
from core.storage import connect_graph, facts
from core.storage.contracts.repository import (
    Assertion, Assignment, Bindings, Edge, EdgeLink, EntityMention, Fact, FactFilter, GraphRepository,
    Group, Mentions, Node, NodeLink, RelationMention, RevisionChanged, StorageError, Window,
)
from core.storage.lite_repository import revision
from core.storage.lite_repository.graph import LiteGraphRepository, LiteGraphWriteRepository
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork, LiteGraphWrite
from core.storage.lite_repository.graph_write_helpers import insert
from core.storage.paths import get_database_paths

from test_lite_graph_repository import AFTER, AT, BEFORE, hashes, writer


@pytest.fixture
def root(tmp_path):
    return tmp_path / "R5 图 #%" / "临时"


@pytest.fixture
def store(root):
    with LiteGraphUnitOfWork.open(AppConfig(), root) as uow:
        uow.initialize()
        yield uow


def node(key):
    return Node(node_id=key, keyword="实体" + key, summary="旧摘要", aliases='["别名' + key + '"]')


def edge(key="e", left="a", right="b"):
    return Edge(edge_id=key, source_node_id=left, target_node_id=right, relation="关联")


def nl(key="a", source="s", weight=0.5):
    return NodeLink(node_id=key, source_id=source, content_hash="h", evidence_weight=weight, evidence="证据")


def el(key="e", source="s", weight=0.6):
    return EdgeLink(edge_id=key, source_id=source, content_hash="h", evidence_weight=weight)


def mentions(version="h", source="s", left="a", right="b"):
    def entity(key):
        return EntityMention(mention_id=source + version + key, source_id=source, content_hash=version,
                             local_id=key, keyword="测试" + key, summary="提及摘要", created_at=AT,
                             evidence_weight=0.5)
    a, b = entity("1"), entity("2")
    r = RelationMention(mention_id=source + version + "r", source_id=source, content_hash=version,
                        source_mention_id=a.mention_id, relation="关联", target_mention_id=b.mention_id,
                        created_at=AT, evidence_weight=0.6)
    return Mentions(entities=(a, b), relations=(r,), assigned=(
        Assignment(mention_id=a.mention_id, node_id=left), Assignment(mention_id=b.mention_id, node_id=right)))


def seed(g):
    for k in "abc":
        g.put_node(node(k), create=True)
    g.put_edge(edge())
    g.bind([nl("b"), nl()], [el()], "replace")


def test_signatures_and_write_guards(store):
    writes = set("put_node put_edge bind unbind put_mentions remove_mentions recalc remove_node remove_edge "
                 "merge put_group invalidate_groups refresh_terms record status archive".split())
    ports = {name for name in vars(GraphRepository) if not name.startswith("_")}
    reads = {name for name in dir(LiteGraphRepository) if not name.startswith("_")}
    assert ports - reads == writes and len(writes) == 16 and len(reads) == 29
    with store.graph_write() as tx:
        assert isinstance(tx, LiteGraphWrite) and isinstance(tx.graph, LiteGraphWriteRepository)
        for name in ports:
            assert signature(getattr(type(tx.graph), name)) == signature(getattr(GraphRepository, name))
    for name in writes:
        args = [None for p in signature(getattr(tx.graph, name)).parameters.values() if p.default is p.empty]
        with pytest.raises(StorageError):
            getattr(tx.graph, name)(*args)
    with store.graph_snapshot() as snap:
        assert not snap.graph._tx.one("SELECT 1 FROM sqlite_temp_schema WHERE type='trigger'")
        guarded = LiteGraphWriteRepository(snap.graph._tx, snap.pin)
        with pytest.raises(StorageError):
            guarded.refresh_terms([])


def test_publish_savepoint_cancel_revision_and_portable(store, root):
    rev = store.revisions()
    for error in (RuntimeError, CancelledError):
        with pytest.raises(error), store.graph_write(expected=rev) as tx:
            seed(tx.graph)
            tx.publish()
            raise error()
        assert store.revisions() == rev
    with store.graph_write() as tx:
        seed(tx.graph)
        with pytest.raises(ValueError):
            tx.publish({"ignored": True})
    assert store.revisions() == rev
    with store.graph_write(expected=rev) as tx:
        assert tx.pin.rev == rev and tx.pin.boundary == tx.graph.boundary(tx.pin.at)
        tx.graph.put_node(node("a"), create=True)
        with pytest.raises(RuntimeError), tx.savepoint():
            tx.graph.put_node(node("b"), create=True)
            tx.graph.bind([nl("b")], [], "max")
            tx.publish()
            raise RuntimeError()
        assert tx.graph.nodes(["a", "b"], "raw") == (node("a"),)
        assert not tx.graph.exact(["实体b"], 2) and not tx.graph.latest("node", "b")
        assert not tx._session.published
        tx.publish()
    with store.graph_snapshot() as snap:
        assert snap.graph.nodes(["a", "b"], "raw") == (node("a"),)
    assert store.revisions().graph > rev.graph
    with pytest.raises(RevisionChanged), store.graph_write(expected=rev):
        pytest.fail()
    for params in ({"key": "k"}, {"request_hash": "h"}):
        with pytest.raises(ValueError), store.graph_write(**params):
            pytest.fail()
    with pytest.raises(StorageError), store.graph_write(deadline=monotonic() - 1):
        pytest.fail()
    before = hashes(root)
    with LiteGraphUnitOfWork.open(AppConfig(), root, read_only=True) as portable:
        with pytest.raises(StorageError, match="Portable"), portable.graph_write():
            pytest.fail()
    assert before == hashes(root)


def test_create_cas_edge_and_terms(store, root):
    with store.graph_write() as tx:
        g = tx.graph
        a = node("a")
        with pytest.raises(StorageError):
            g.put_node(a)
        assert g.put_node(a, create=True) == g.put_node(a, create=True) == a
        changed = replace(a, aliases='["新名称"]', summary="全新摘要")
        with pytest.raises(StorageError):
            g.put_node(changed, create=True)
        with pytest.raises(StorageError) as exc:
            g.put_node(changed, expected_summary=a.summary + " ")
        assert str(root) not in str(exc.value)
        assert g.put_node(changed, a.summary) == changed and a.summary == "旧摘要"
        assert g.exact(["新名称"], 2)[0].node_id == "a" and not g.exact(["别名a"], 2)
        assert g.postings("全新", True, 2) == ("a",) and not g.pending(10)
        with pytest.raises(StorageError):
            g.put_edge(edge())
        g.put_node(node("b"), create=True)
        assert g.put_edge(edge()) == g.put_edge(edge("alternate")) == edge()
        with pytest.raises(StorageError):
            g.put_edge(replace(edge(), weight=4))
        with pytest.raises(StorageError):
            g.put_edge(edge(left="b", right="a"))
        assert not g.bindings("edge", ["e"]).edges
        tx.publish()
    with writer(root) as db:
        db.execute("UPDATE nodes SET keyword='待刷新' || node_id")
    with store.graph_write() as tx:
        g = tx.graph
        assert g.pending(10) == ("a", "b")
        g.refresh_terms([])
        g.refresh_terms(["a", "a", "missing"])
        g.refresh_terms(["a"])
        assert g.pending(10) == ("b",) and g.exact(["待刷新a"], 2)[0].node_id == "a"
        assert g.postings("全新", True, 2) == ("a",)
    with store.graph_snapshot() as snap:
        assert snap.graph.pending(10) == ("a", "b")


def test_binding_policies_snapshots_recalc_and_unbind(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        initial = g.latest("node", "a")[0]
        assert initial.recorded_basis == "binding" and initial.valid_from is initial.confidence is None
        assert initial.fact_id > g.latest("edge", "e")[0].fact_id
        assert g.latest("edge", "e")[0].lineage_key == '["a","关联"]'
        low = replace(nl(weight=0.1), evidence="更长的证据")
        result = g.bind([low], [el(weight=0.1)], "max")
        assert result == Bindings(nodes=(replace(low, evidence_weight=0.5),), edges=(el(),))
        result = g.bind([low, nl(source="other", weight=0.2)], [el(weight=0.1)], "replace")
        assert result.nodes == (nl(source="other", weight=0.2), low)
        assert g.nodes(["a"], "raw")[0].ref_count == 2
        assert g.nodes(["a"], "current")[0].weight == 0.2
        assert g.edges(["e"], "raw")[0].weight == 0.1
        assert g.latest("node", "a")[-1].evidence_weight == 0.1
        history = g.facts(FactFilter(mode="history", kind="node", subject_id="a", source_id="s"))
        assert len(history.items) == 3 and history.items[0].fact.status == "historical"
        with pytest.raises(ValueError):
            g.bind([], [], "other")
        with pytest.raises(StorageError):
            g.bind([nl("missing")], [el(weight=0.9)], "replace")
        assert g.by_source("s").edges == (el(weight=0.1),)
        with pytest.raises(ValueError):
            g.unbind("")
        assert g.unbind("s", nodes=["a", "a"]) == Bindings(nodes=(low,), edges=())
        assert g.nodes(["a"], "raw")[0].ref_count == 1
        assert g.unbind("s", edges=["e"]) == Bindings(nodes=(), edges=(el(weight=0.1),))
        assert not g.edges(["e"], "raw") and not g.latest("edge", "e")
        assert tx._session.one("SELECT COUNT(*) FROM fact_versions WHERE kind='edge'")[0] == 2
        assert g.unbind("s") == Bindings(nodes=(nl("b"),), edges=())
        assert g.nodes(["b"], "raw")[0].ref_count == 0 and not g.nodes(["b"], "current")
        g.put_edge(edge("empty"))
        changes = g.recalc(["b", "a", "a", "?"], ["empty", "?"])
        assert changes.nodes == ("a", "b") and changes.edges == ("empty",)
        assert changes.counts.values["removed_edges"] == 1 and not changes.groups and not changes.sources


def test_mentions_atomic_version_and_reverse_delete(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        first = mentions()
        g.put_mentions(first)
        before = tx._session.db.total_changes
        g.put_mentions(first)
        assert tx._session.db.total_changes == before and g.mentions("s", "h") == first
        a, b = first.entities
        r, = first.relations
        for invalid in (
            replace(first, entities=(replace(a, summary="异参"), b)),
            replace(first, relations=(replace(r, evidence="异参"),)),
            replace(first, entities=(a, b, replace(a, mention_id="different"))),
            replace(first, relations=(replace(r, target_mention_id="missing"),)),
            replace(first, assigned=(replace(first.assigned[0], node_id="c"),)),
            mentions("v2", left="missing"),
        ):
            with pytest.raises(StorageError):
                g.put_mentions(invalid)
            assert g.mentions("s", "h") == first and tx._session.db.total_changes == before
        g.put_mentions(mentions(source="other"))
        with pytest.raises(StorageError):
            g.put_mentions(replace(first, relations=(replace(r, target_mention_id="otherh2"),)))
        g.put_node(replace(node("a"), ref_count=44))
        new = mentions("v2", left="c")
        g.put_mentions(new)
        assert g.mentions("s", "v2") == new and g.mentions("s", "h") == Mentions(entities=(), assigned=(), relations=())
        assert g.nodes(["a"], "raw")[0].ref_count == 1
        with pytest.raises(ValueError):
            g.remove_mentions(None)
        trace = []
        tx._session.db.set_trace_callback(trace.append)
        removed = g.remove_mentions("s", ["sv21", "otherh1"])
        tx._session.db.set_trace_callback(None)
        assert removed.values == dict(entities=1, relations=1, assigned=1)
        deletes = [sql.strip().split()[2] for sql in trace if sql.strip().startswith("DELETE FROM")]
        assert list(dict.fromkeys(deletes)) == ["relation_mentions", "mention_nodes", "entity_mentions"]
        assert g.remove_mentions("s").values == dict(entities=1, assigned=1, relations=0)
        assert g.mentions("other", "h") == mentions(source="other")
        assert g.remove_mentions(None, ["otherhr"]).values == dict(entities=0, assigned=0, relations=1)


def test_mentions_same_hash_new_set_and_independent_id_spaces(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        first, other = mentions(), mentions(source="other")
        other = replace(other, relations=(replace(other.relations[0], mention_id=first.entities[0].mention_id),))
        g.put_mentions(first)
        g.put_mentions(other)
        entity = replace(first.entities[0], mention_id="new", local_id="3")
        incoming = Mentions(entities=(entity,), assigned=(Assignment(mention_id="new", node_id="c"),),
                            relations=())
        g.put_mentions(incoming)
        assert g.mentions("s", "h") == incoming and g.mentions("other", "h") == other
        assert not tx._session.all("PRAGMA foreign_key_check")


@pytest.mark.parametrize("replacement", [False, True], ids=["clear", "replace"])
def test_mentions_snapshot_replaces_relations_with_retained_endpoints(store, replacement):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        first = mentions()
        g.put_mentions(first)
        other = replace(first.relations[0], mention_id="second", relation="引用")
        incoming = replace(first, relations=(other,) if replacement else ())
        g.put_mentions(incoming)
        assert g.mentions("s", "h") == incoming
        before = tx._session.db.total_changes
        g.put_mentions(incoming)
        assert tx._session.db.total_changes == before
        tx.publish()
    with store.graph_snapshot() as snap:
        assert snap.graph.mentions("s", "h") == incoming


def test_mentions_snapshot_subset_preserves_unrelated_ids(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        first, other = mentions(), mentions(source="other")
        other = replace(other, relations=(replace(other.relations[0], mention_id=first.entities[1].mention_id),))
        g.put_mentions(first)
        g.put_mentions(other)
        kept = replace(first, entities=first.entities[:1], assigned=first.assigned[:1], relations=())
        g.put_mentions(kept)
        assert g.mentions("s", "h") == kept
        assert g.mentions("other", "h") == other
        assert not tx._session.one("SELECT 1 FROM mention_nodes WHERE mention_id=?", (first.entities[1].mention_id,))


def test_mentions_snapshot_isolated_from_other_hash_and_incremental_batches(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        first, parallel = mentions(), mentions("parallel")
        g.put_mentions(first)
        # 模拟已有的同源多哈希数据，不经会切换版本的写入口。
        for row in (*parallel.entities, *parallel.assigned, *parallel.relations):
            insert(tx._session, row)
        extra = replace(first.relations[0], mention_id="another", relation="引用")
        g.put_mentions(Mentions(entities=(), assigned=(), relations=(extra,)))
        g.put_mentions(Mentions(entities=(), assigned=first.assigned, relations=()))
        assert g.mentions("s", "h").relations == (extra, *first.relations)
        g.put_mentions(first)
        assert g.mentions("s", "h") == first
        assert g.mentions("s", "parallel") == parallel


def test_group_replace_invalidate_and_deletion(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        g.put_mentions(mentions())
        group = Group(group_id="g", summary="群", node_count=99)
        g.put_group(group, ["a", "b", "b"])
        g.put_group(replace(group, group_id="other"), ["b"])
        with pytest.raises(StorageError):
            g.put_group(group, ["?"])
        assert list(g.groups(["g"], None, "raw")) == [replace(group, node_count=2)]
        g.put_group(group, ["a"])
        assert [(m.group_id, m.node_id) for m in g.members(["g", "other"], "raw")] == [("g", "a"), ("other", "b")]
        deleted = g.remove_edge("e")
        assert deleted.edges == ("e",) and deleted.sources == ("s",)
        assert deleted.counts.values["relations"] == deleted.counts.values["edge_sources"] == 1
        assert not any(g.remove_edge("e").counts.values.values())
        assert g.mentions("s", "h").assigned == mentions().assigned
        g.put_edge(edge("again"))
        g.bind([], [el("again")], "replace")
        g.put_mentions(mentions())
        deleted = g.remove_node("a")
        assert (deleted.nodes, deleted.edges, deleted.groups, deleted.sources) == (("a",), ("again",), ("g",), ("s",))
        assert all(deleted.counts.values[k] == 1 for k in (
            "nodes", "edges", "assigned", "relations", "entities", "group_nodes", "edge_sources", "node_sources"))
        assert not any(g.remove_node("a").counts.values.values())
        assert not list(g.incident(["a"], "raw")) and not g.exact(["实体a"], 2)
        assert g.invalidate_groups([]).groups == ()
        assert g.invalidate_groups(["g", "g", "?"]).groups == ("g",)
        assert list(g.members(["other"], "raw"))[0].node_id == "b"
        assert g.invalidate_groups().counts.values == {"groups": 1}
        assert g.invalidate_groups().counts.values == {"groups": 0}


def test_merge_graph_only_dedup_and_evidence(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        for row in (edge("dup", "c", "b"), edge("loop", "a", "c"), edge("incoming", "b", "c"),
                    replace(edge("new", "c", "b"), relation="指向")):
            g.put_edge(row)
        weak = replace(nl("a", "weak", 0.7), evidence="原始")
        tie = replace(nl("a", "tie"), evidence="保留")
        g.bind([nl("c", "extra"), replace(nl("c"), evidence="有位置"), weak, nl("c", "weak", 0.2),
                tie, replace(nl("c", "tie"), evidence="同权重")],
               [el("dup", weight=0.4), el("dup", "extra", 0.8), el("loop"), el("incoming"), el("new")], "max")
        payload = mentions(left="c")
        positioned = replace(payload.entities[0], char_start=0, char_end=2, evidence_text="片段", confidence=0.8)
        g.put_mentions(replace(payload, entities=(positioned, payload.entities[1])))
        g.put_group(Group(group_id="g", summary="群"), ["a", "c"])
        g.put_group(Group(group_id="h", summary="群"), ["c"])
        keep = replace(node("a"), summary="合并摘要")
        for invalid in ("a", "missing"):
            with pytest.raises(StorageError):
                g.merge(keep, invalid)
        result = g.merge(keep, "c")
        assert result.nodes == ("a", "c") and result.groups == ("g", "h")
        assert not g.nodes(["c"], "raw") and g.nodes(["a"], "raw")[0].ref_count == 4
        assert g.nodes(["a"], "raw")[0].summary == "合并摘要"
        assert g.triple("a", "关联", "a") is None and not g.edges(["dup", "loop"], "raw")
        assert g.triple("a", "关联", "b") == replace(edge(), weight=0.8, support_count=2)
        assert g.triple("b", "关联", "a").edge_id == "incoming"
        new = g.triple("a", "指向", "b")
        assert g.latest("edge", new.edge_id)[0].lineage_key == '["a","指向"]'
        assert g.bindings("edge", ["e"]).edges == (el(source="extra", weight=0.8), el())
        assert g.by_source("weak").nodes == (weak,) and g.by_source("tie").nodes == (tie,)
        assert g.by_source("s").nodes[0].evidence == "有位置"
        assert g.mentions("s", "h").assigned[0].node_id == "a"
        assert [r.node_id for r in g.members(["g", "h"], "raw")] == ["a", "a"]
        assert [r.node_count for r in g.groups(None, None, "raw")] == [1, 1]
        assert not tx._session.all("PRAGMA foreign_key_check")


def test_merge_confidence_tiebreak_after_position(store):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        g.bind([replace(nl("c"), evidence="高置信")], [], "max")
        rows = mentions(right="c")
        positioned = tuple(replace(row, char_start=0, char_end=2, evidence_text="证据", confidence=score)
                           for row, score in zip(rows.entities, (0.3, 0.9)))
        g.put_mentions(replace(rows, entities=positioned, relations=()))
        g.merge(node("a"), "c")
        assert g.by_source("s").nodes[0].evidence == "高置信"


@pytest.mark.parametrize("kind,subject", [("node", "a"), ("edge", "e")])
def test_merge_dated_lineage_refuses_without_partial_update(store, kind, subject):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        fact = g.record(Assertion(kind=kind, subject_id=subject, source_id="s", valid_from=AT))
        with pytest.raises(StorageError, match="谱系"):
            g.merge(node("c"), "a")
        assert g.latest(kind, subject) == (fact,) and len(g.nodes(["a", "c"], "raw")) == 2
        assert g.triple("a", "关联", "b").edge_id == "e"
        tx.publish()


def test_fixed_archive_events_and_intervals(store, monkeypatch):
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        assertion = Assertion(kind="node", subject_id="a", source_id="s", valid_from=BEFORE,
                              valid_until=AT, confidence=0.6)
        fact = g.record(assertion)
        assert isinstance(fact, Fact) and fact.confidence == 0.6
        zero = g.record(replace(assertion, subject_id="b", valid_from=AT))
        assert zero.valid_from == zero.valid_until
        assert not g.nodes(["a", "b"], "current")
        def at(instant):
            return [item.fact for item in g.facts(FactFilter(mode="at", at=instant)).items]
        assert at(BEFORE) == [fact] and at(AT) == at(AFTER) == []
        with pytest.raises(ValueError):
            g.record(replace(assertion, subject_id="b", supersedes=fact.fact_id))
        assert g.status(fact.fact_id, "disputed").status == "disputed"
        count = g.boundary(AT).event
        g.status(fact.fact_id, "disputed")
        assert g.boundary(AT).event == count
        with pytest.raises(ValueError):
            g.status(fact.fact_id, "historical")
        assert g.status(fact.fact_id, "current") == fact
        monkeypatch.setattr(facts, "now_utc", lambda: pytest.fail("归档不读墙钟"))
        assert g.archive(BEFORE) == 0
        assert g.archive("2031-01-01T08:00:00.123456+08:00") == 2
        assert g.archive(AFTER) == 0 and g.boundary(AT).event == count + 3
        assert at(BEFORE) == [replace(fact, status="historical")]
        with pytest.raises(ValueError):
            g.status(zero.fact_id, "current")
        assert g.status(zero.fact_id, "invalid").status == "invalid"
        with pytest.raises(ValueError):
            g.status(zero.fact_id, "disputed")
        tx.publish()


def test_all_reads_see_own_writes_no_attach_or_other_files(store, root, monkeypatch):
    paths = get_database_paths(root)
    with closing(connect_graph(paths)) as db:
        prepare_node_search(db)
    before = hashes(root)
    trace = []
    connect = revision.sqlite3.connect
    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace.append)
        return db
    monkeypatch.setattr(revision.sqlite3, "connect", traced)
    with store.graph_write() as tx:
        g = tx.graph
        seed(g)
        g.put_mentions(mentions())
        g.put_group(Group(group_id="grp", summary="群"), ["a", "b"])
        current = g.put_node(replace(g.nodes(["a"], "raw")[0], keyword="nebula", summary="星云测试"))
        assert g.nodes(["a"], "current") == (current,)
        assert g.edges(["e"], "current") == (g.triple("a", "关联", "b"),)
        assert g.by_source("s").nodes == g.bindings("node", ["a", "b"]).nodes
        assert g.mentions("s", "h") == mentions()
        assert list(g.incident(["a"], "current"))[0].edge_id == "e"
        assert g.counts().values == dict(node_count=3, edge_count=1, group_count=1)
        assert g.page_nodes(Window(limit=3), "id", "current").items[0] == current
        assert g.page_edges(Window(limit=2), "current").items[0].edge_id == "e"
        assert list(g.groups(None, ["a"], "current"))[0].group_id == "grp"
        assert len(list(g.members(["grp"], "current"))) == 2
        assert current in g.top_members(["grp"])
        assert g.search("nebula").page.items[0].node == current
        assert g.tool_search("nebula") == (current,)
        assert g.exact(["nebula"], 1) == g.prefix("neb", 1) and g.prefix("neb", 1)[0].node_id == "a"
        assert g.postings("星云", True, 2) == g.text_ids("nebula", 2) == ("a",)
        assert not g.pending(10) and g.legacy(["nebula"], 2, 2, 10).exact == ("a",)
        assert g.window("a", "forward", 5).items[0].edge.edge_id == "e"
        assert g.adjacent("a", "both", None, 2) == ("b",)
        assert g.induced(["a", "b"], 2)[0].edge_id == "e"
        assert g.patterns("s", "h", ["a"])[0].keyword == "测试1"
        assert g.visible(["a"], ["grp"]).groups == ("grp",)
        assert g.facts(FactFilter(mode="history")).items and g.latest("node", "a")[0].source_id == "s"
        assert g.boundary(tx.pin.at).fact > tx.pin.boundary.fact
        tx.publish()
    assert trace and not any(sql.lstrip().upper().startswith("ATTACH") for sql in trace)
    after = hashes(root)
    assert before.keys() == after.keys()
    assert {p for p in before if before[p] != after[p]} == {paths.graph_db.relative_to(root)}
