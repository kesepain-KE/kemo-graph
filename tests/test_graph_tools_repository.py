"""Stage 7：工具序列差分、文档暂存与发布边界。"""
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.documents.errors import DocumentContentConflictError, GraphExtractionError, IngestError
from core.ingest import Ingestor, graph_build
from core.ingest.graph_tools_repository import StagedGraph
from core.storage import connect_graph
from core.storage.contracts.repository import (
    Bindings, Counts, Node, Page, ProjectionPending, RevisionChanged, Revisions, SourceFilter, StorageError,
)
from core.storage.factory import open_factory
from core.storage.paths import get_database_paths
from test_graph_repository_ingest import (
    AT, HASH, ONE, RECORD, SOURCE, TEXT, AtomicFactory, config, embed_documents, lite, seed_graph, seed_rag,
)


def tool_sequence(*, tool_handler, settings, max_iterations, parallel_tool_calls, **kwargs):
    assert parallel_tool_calls and max_iterations == settings.graph_tool_max_iterations
    call = tool_handler
    assert not call("search_entities", dict(query="孤儿"))
    a, = call("search_entities", dict(query="旧甲"))
    assert (a["node_id"], a["ref_count"], a["weight"]) == ("a", 1, .4)
    call("update_entity", dict(node_id="a", summary="过渡", tags=["新", "新"]))
    detail = call("update_entity", dict(node_id="a", summary="摘要修改", keyword="新甲", aliases=["别名"]))
    assert detail["summary"] == "摘要修改" and detail["tags"] == ["新"] and detail["ref_count"] == 2
    assert call("get_entity", dict(node_id="a")) == detail
    assert not call("search_entities", dict(query="旧甲"))
    call("update_entity", dict(node_id="b", aliases=[]))
    support = dict(source_node_id="a", target_node_id="b", relation="支持")
    for weight in (.98, .76):
        assert call("add_relation", dict(**support, evidence_weight=weight)) == "reuse"
    add = dict(keyword="新节点", summary="描述", source_id="不可伪造", content_hash="覆盖")
    first = call("add_entity", add)
    second = call("add_entity", add)
    assert first != second
    assert {r["node_id"] for r in call("search_entities", dict(query="新节点"))} == {first, second}
    call("add_relation", dict(source_node_id="a", target_node_id=first, relation="丢弃", evidence_weight=.5))
    assert call("delete_entity", dict(node_id=first)) == {"deleted": True}
    assert call("delete_entity", dict(node_id=second)) == {"deleted": True}
    last = call("add_entity", add)
    assert last not in (first, second)
    entry, = call("search_entities", dict(query="新节点"))
    assert entry["node_id"] == last
    call("add_relation", dict(source_node_id="b", target_node_id=last, relation="关联", evidence_weight=0.))
    assert call("finish", {}) == {"finished": True}


def check_tools(tx, sid, *, legacy=False):
    source = tx.sources.get(sid)
    assert (source.graph_status, source.graph_hash, source.rag_status, source.rag_hash) == ("ready", HASH, "ready", HASH)
    assert [(s.step, s.status) for s in tx.sources.steps([sid])] == [
        (step, "completed") for step in ("read", "extract", "persist", "link")]
    graph = tx.graph
    assert not graph.nodes(["gone"], "raw") and not graph.edges(["obsolete"], "raw")
    assert not tuple(graph.groups(None, None, "raw")) and not graph.mentions(sid, "old").entities
    links = graph.by_source(sid)
    mentions = graph.mentions(sid, HASH)
    nodes = graph.nodes([r.node_id for r in links.nodes], "raw")
    edges = graph.edges([r.edge_id for r in links.edges], "raw")
    assert len(nodes) == len(mentions.entities) == len(mentions.assigned) == 3
    assert len(edges) == len(mentions.relations) == 2
    assert all(r.content_hash == HASH for r in (*links.nodes, *links.edges))
    reuse = graph.triple("a", "支持", "b")
    assert (reuse.edge_id, reuse.weight, reuse.support_count) == ("reuse", .76, 2)
    names = {n.node_id: n.keyword for n in nodes}
    assert set(names.values()) == {"新甲", "乙方", "新节点"}
    assert {n.keyword: n.ref_count for n in nodes} == {"新甲": 2, "乙方": 2, "新节点": 1}
    if not legacy:
        assert all(m.evidence_type == "document" and m.char_start is m.char_end is m.section_id is None
                   and m.evidence_text is m.confidence is None for m in (*mentions.entities, *mentions.relations))
        assert [m.owner for m in tx.rag.owners("entity_embeddings", ["a", "b", "gone"])] == ["b"]
        assert not tx.rag.owners("community_embeddings", ["g"])
        assert {n.node_id for n in nodes if n.has_entity_embedding} == {"b"}
        chunks = tx.rag.links(["doc"])
        assert {r.node_id for r in chunks} == set(names)
        assert all(r.evidence_type == "direct" and TEXT[r.char_start:r.char_end] == r.evidence_text for r in chunks)
    # 旧 SQLite 会在唯一命中名称时定位实体；Factory 按新约定使用文档级提及。
    local = {m.mention_id: names[m.local_id] for m in mentions.entities}
    triples = {e.edge_id: (names[e.source_node_id], e.relation, names[e.target_node_id]) for e in edges}
    return (
        {n.keyword: (n.summary, n.aliases, n.tags, n.weight, n.ref_count) for n in nodes},
        {triples[e.edge_id]: (e.weight, e.support_count) for e in edges},
        {local[m.mention_id]: (m.keyword, m.summary, m.aliases, m.tags, m.evidence_weight) for m in mentions.entities},
        {(local[m.source_mention_id], m.relation, local[m.target_mention_id]): m.evidence_weight
         for m in mentions.relations},
        {local[m.mention_id]: names[m.node_id] for m in mentions.assigned},
        {names[r.node_id]: r.evidence_weight for r in links.nodes},
        {triples[r.edge_id]: r.evidence_weight for r in links.edges},
    )


def test_sqlite_and_lite_tools_business_keys(tmp_path):
    def build(root, legacy):
        md = root / "md"
        md.mkdir(parents=True)
        (md / "doc.md").write_bytes(TEXT.encode())
        settings = config(root)
        settings.graph_build_mode = "tools"
        with open_factory(settings, root / "db", external_dir=md) as factory:
            factory.initialize()
            owner = Ingestor(root / "db", md, settings=settings, factory=None if legacy else factory)
            sid, = owner.scan_sources().new_source_ids
            owner._mark_source_ready(sid, "rag", HASH)
            with factory.write({"graph"}) as tx:
                seed_graph(tx.graph, sid)
                factory.publish()
            with factory.write({"rag"}) as tx:
                seed_rag(tx, sid, vectors=not legacy)
                factory.publish()
            with (patch.object(graph_build, "chat_with_tools", side_effect=tool_sequence) as model,
                  patch.object(factory, "write", wraps=factory.write) as write,
                  patch.object(factory, "publish", wraps=factory.publish) as publish):
                result = owner.ingest(["doc.md"], mode="graph")
                assert result["graph_updated"] == 1 and not result["failed"], result
                model.assert_called_once()
                if not legacy:
                    assert [c.args[0] for c in write.call_args_list if c.args[0] != {"sources"}] == [{"graph"}, {"rag"}]
                    assert publish.call_count == write.call_count
            with closing(connect_graph(get_database_paths(root / "db"))) as db:
                assert db.execute("SELECT status FROM fact_versions WHERE subject_id='gone' AND valid_from=?",
                                  (AT,)).fetchone()[0] == "current"
            with factory.snapshot() as read:
                return check_tools(read, sid, legacy=legacy)
    assert build(tmp_path / "old", True) == build(tmp_path / "lite", False)


class ToolFactory(AtomicFactory):
    """沿用 Stage 6 的事务副本，增加短快照和工具读取端口。"""
    def __init__(self):
        super().__init__()
        self.data["owners"].clear()
        self.pages = []
        self.rows = tuple(self.data["nodes"].values())

    @contextmanager
    def snapshot(self):
        with super().snapshot() as read:
            empty = Bindings(nodes=(), edges=())
            read.graph = SimpleNamespace(
                counts=lambda: Counts(values={"node_count": len(self.rows)}),
                by_source=lambda sid: empty, bindings=lambda kind, ids: empty,
                nodes=lambda ids, view: [n for n in self.rows if n.node_id in ids],
                tool_search=lambda q, limit: [n for n in self.rows if q in n.keyword][:limit],
                page_nodes=self.page,
            )
            yield read

    def page(self, window, order, view):
        assert self.active and order == "binary" and view == "raw" and 1 <= window.limit <= 100
        start = window.after or 0
        end = start + window.limit
        self.pages.append((start, end))
        return Page(items=self.rows[start:end], more=end < len(self.rows), after=end, rev=self.rev)


def heavy(tmp_path):
    settings = config(tmp_path, "postgresql")
    settings.graph_build_mode = "tools"
    return Ingestor(settings=settings, external_dir=tmp_path, factory=ToolFactory())


@pytest.mark.parametrize("failure", [None, StorageError("late failure"), ProjectionPending("projection")])
def test_model_outside_snapshots_and_atomic_heavy_write(tmp_path, monkeypatch, failure):
    owner = heavy(tmp_path)
    factory = owner._factory
    before = deepcopy(factory.data)
    factory.failure = failure

    def model(tool_handler, **kw):
        assert not factory.active
        factory.events.append("model")
        key = tool_handler("add_entity", dict(keyword="新甲", summary="说明"))
        assert tool_handler("get_entity", dict(node_id=key))["ref_count"] == 1
        assert not factory.active
        assert tool_handler("search_entities", dict(query="新甲"))[0]["node_id"] == key
        assert not factory.active
        assert len(tool_handler("list_entities", {})["items"]) == 2
        assert not factory.active
        factory.events.append("finish")
        tool_handler("finish", {})

    monkeypatch.setattr(graph_build, "chat_with_tools", model)
    monkeypatch.setattr(graph_build, "connect_graph", lambda *_: pytest.fail("不得回退 SQLite"))
    if failure:
        with pytest.raises(type(failure)) as caught:
            owner._update_graph_for_source(RECORD, TEXT)
        assert caught.value is failure and factory.data == before
    else:
        owner._update_graph_for_source(RECORD, TEXT)
        assert len(factory.data["evidence"]) == 401 and len(factory.data["links"]) == 1
    assert not factory.active
    assert factory.events == ["snapshot", "model", "snapshot", "snapshot", "snapshot", "finish", "write"] + (
        [] if failure else ["publish"])


@pytest.mark.parametrize("current", [None, replace(SOURCE, exists_status="deleted"), replace(SOURCE, content_hash="new")])
@pytest.mark.parametrize("inside", [False, True])
def test_source_snapshot_and_transaction_checks(tmp_path, current, inside):
    owner = heavy(tmp_path)
    factory = owner._factory
    if inside:
        factory.current = current
    else:
        factory.source = current
    with (patch.object(graph_build, "chat_with_tools") as model, pytest.raises(DocumentContentConflictError)):
        owner._update_graph_for_source(RECORD, TEXT)
    assert model.call_count == int(inside)
    assert factory.events == (["snapshot", "write"] if inside else ["snapshot"])


def test_bounded_pages_warning_and_overlay(tmp_path):
    owner = heavy(tmp_path)
    factory = owner._factory
    factory.rows = tuple(Node(node_id=str(i), keyword=f"词{i:03}", summary="摘要") for i in range(501))
    log = Mock()
    stage = StagedGraph(factory, RECORD, owner.settings, log)
    page = stage.list_entities()
    assert page["truncated"] and len(page["items"]) == 100
    assert factory.pages == [(0, 100)]
    factory.pages.clear()
    page = stage.list_entities(900)
    assert page["truncated"] and len(page["items"]) == 500 and len(factory.pages) == 5
    assert [r["keyword"] for r in page["items"]] == [n.keyword for n in factory.rows[:500]]
    factory.rows = factory.rows[:1]
    stage.add_entity("AA", "开头")
    page = stage.list_entities(2)
    assert not page["truncated"] and [r["keyword"] for r in page["items"]] == ["AA", "词000"]
    log.assert_called_once()
    assert log.call_args.kwargs["level"] == "WARNING"


@pytest.mark.parametrize("probe", [False, RuntimeError("unknown"), True])
def test_auto_and_mixed_preflight(lite, probe):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "auto"
    owner._mark_source_ready(sid, "rag", HASH)
    (owner.external_dir / "later.md").write_bytes(TEXT.encode())
    rev = factory.revisions()
    with (patch.object(graph_build, "supports_structured_output", side_effect=[probe]) as capability,
          patch.object(owner, "_extract_graph_sections", return_value=[ONE]) as structured,
          patch.object(graph_build, "chat_with_tools", side_effect=lambda tool_handler, **kw: tool_handler("finish", {})) as tools,
          patch.object(owner, "_embedder", side_effect=embed_documents)):
        invalid = Ingestor(settings=config(owner.external_dir, "postgresql"),
                           external_dir=owner.external_dir, factory=factory)
        with patch.object(factory, "write", side_effect=AssertionError("预检不得写入")):
            with pytest.raises(IngestError, match="后端"):
                invalid.ingest(["doc.md", "later.md"], mode="both")
        assert factory.revisions() == rev and not capability.called
        result = owner.ingest(["doc.md", "later.md"], mode="both")
        assert (result["graph_updated"], result["rag_updated"], result["failed"]) == (2, 1, 0), result
        with factory.snapshot() as read:
            assert not tuple(read.rag.by_source(sid))
            later, = (row for row in read.sources.stream(SourceFilter(status="active")) if row.source_id != sid)
            assert (later.graph_hash, later.rag_hash, later.rag_status) == (HASH, HASH, "ready")
            chunk, = read.rag.by_source(later.source_id, HASH)
            assert chunk.content == TEXT and len(read.rag.owners("embeddings", [chunk.chunk_id])) == 1
        assert capability.call_count == 1
        assert structured.called == (probe is True) and tools.called == (probe is not True)


def test_delete_only_unbinds_own_source(lite):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "tools"
    with factory.write({"graph"}) as tx:
        seed_graph(tx.graph, sid)
        factory.publish()

    def model(tool_handler, **kw):
        tool_handler("update_entity", dict(node_id="a", summary="修改"))
        tool_handler("add_relation", dict(source_node_id="a", target_node_id="b", relation="支持", evidence_weight=.9))
        assert tool_handler("delete_entity", dict(node_id="a")) == {"deleted": False}
        detail = tool_handler("get_entity", dict(node_id="a"))
        assert detail["ref_count"] == 1 and detail["sources"] == [dict(source_id="manual", content_hash="old")]
        assert tool_handler("delete_entity", dict(node_id="gone")) == {"deleted": True}
        tool_handler("finish", {})

    with patch.object(graph_build, "chat_with_tools", model):
        result = owner.ingest(mode="graph")
        assert result["graph_updated"] == 1, result
    with factory.snapshot() as read:
        graph = read.graph
        node, = graph.nodes(["a", "gone"], "raw")
        assert (node.node_id, node.summary, node.ref_count, node.weight) == ("a", "修改", 1, .4)
        assert not graph.by_source(sid).nodes and not graph.by_source(sid).edges
        assert graph.triple("a", "支持", "b").support_count == 1


@pytest.mark.parametrize("case, message", [
    ("model", "model error"), ("tool", "节点不存在"), ("budget", "budget_exhausted"),
    ("relation", "budget_exhausted"), ("weight", "evidence_weight"), ("unknown", "Unknown tool"),
])
def test_failure_discards_all_sections_and_finishes_progress(lite, case, message):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "tools"
    owner.settings.graph_extract_granularity = "large"
    with factory.write({"graph"}) as tx:
        seed_graph(tx.graph, sid)
        factory.publish()
    rev = factory.revisions()

    def model(tool_handler, user, **kwargs):
        key = tool_handler("add_entity", dict(keyword="新节点", summary="说明"))
        if user == "first":
            return tool_handler("finish", {})
        if case == "model":
            raise RuntimeError("model error")
        if case == "tool":
            # provider 会把工具异常转换成 tool result，不能因此提交残缺图谱。
            with pytest.raises(GraphExtractionError):
                tool_handler("get_entity", dict(node_id="missing"))
            return
        if case == "unknown":
            tool_handler("unknown", {})
        if case == "budget":
            for _ in range(12):
                tool_handler("add_entity", dict(keyword="新节点", summary="说明"))
        relation = dict(source_node_id=key, target_node_id="b", relation="支持")
        for _ in range(3):
            tool_handler("add_relation", dict(**relation, evidence_weight=1.1 if case == "weight" else .8))

    with (patch.object(graph_build, "chat_with_tools", model),
          patch.object(graph_build, "split_markdown_for_graph", return_value=["first", "second"])):
        result = owner.ingest(mode="graph")
    assert result["failed"] == 1 and message in result["details"][0]["graph_error"], result
    with factory.snapshot() as read:
        assert read.pin.rev.graph == rev.graph and read.pin.rev.rag == rev.rag
        assert read.sources.get(sid).graph_status == "failed"
        assert read.sources.steps([sid])[-1].status == "failed"
        assert read.graph.nodes(["gone"], "raw") and not read.graph.tool_search("新节点", 1)


def test_section_budget_reset_weak_relation_and_optional_finish(lite):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "tools"
    owner.settings.graph_extract_granularity = "large"

    def model(tool_handler, user, **kwargs):
        if user == "second":
            assert len(tool_handler("search_entities", dict(query="新节点", limit=20))) == 12
        keys = [tool_handler("add_entity", dict(keyword="新节点", summary="说明")) for _ in range(12)]
        result = tool_handler("add_relation", dict(source_node_id=keys[0], target_node_id=keys[1],
                                                   relation="共现", evidence_weight=.79))
        assert not result["ok"] and "relation_evidence_too_weak" in result["error"]
        if user == "first":
            assert tool_handler("finish", {}) == {"finished": True}

    with (patch.object(graph_build, "chat_with_tools", model),
          patch.object(graph_build, "split_markdown_for_graph", return_value=["first", "second"])):
        result = owner.ingest(mode="graph")
        assert result["graph_updated"] == 1, result
    with factory.snapshot() as read:
        links = read.graph.by_source(sid)
        assert len(links.nodes) == 24 and not links.edges


@pytest.mark.parametrize("failure", [StorageError("storage"), RevisionChanged(1, 2), ProjectionPending("projection"),
                                     DocumentContentConflictError("conflict")])
def test_tool_error_identity_survives_provider(lite, failure):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "tools"

    def model(tool_handler, **kwargs):
        tool_handler("add_entity", dict(keyword="新节点", summary="说明"))
        with patch.object(factory, "snapshot", side_effect=failure), pytest.raises(type(failure)) as caught:
            tool_handler("search_entities", dict(query="新节点"))
        assert caught.value is failure
        raise RuntimeError("later provider error")

    with patch.object(graph_build, "chat_with_tools", model), pytest.raises(type(failure)) as caught:
        owner.ingest(mode="graph")
    assert caught.value is failure
    with factory.snapshot() as read:
        assert read.sources.get(sid).graph_status == "processing"
        assert read.sources.steps([sid])[-1].status == "processing"
        assert not read.graph.by_source(sid).nodes


def test_probe_error_before_progress_and_failure_after_ready(lite):
    owner, factory, sid = lite
    owner.settings.graph_build_mode = "auto"
    failure = StorageError("probe")
    with (patch.object(graph_build, "supports_structured_output", side_effect=failure),
          pytest.raises(StorageError) as caught):
        owner.ingest(mode="graph")
    assert caught.value is failure
    with factory.snapshot() as read:
        assert not read.sources.steps([sid]) and read.sources.get(sid).graph_status == "pending"
    owner.settings.graph_build_mode = "tools"
    with (patch.object(graph_build, "chat_with_tools"), patch.object(owner, "_finish_build", side_effect=RuntimeError("end")),
          pytest.raises(RuntimeError, match="end")):
        owner.ingest(mode="graph")
    with factory.snapshot() as read:
        assert read.sources.get(sid).graph_status == "ready"


def test_progress_cannot_mask_a_concurrent_graph_change(tmp_path, monkeypatch):
    owner = heavy(tmp_path)
    factory = owner._factory
    factory.rev = Revisions("db", 0, 0, 0, 0)
    before = deepcopy(factory.data)

    def model(tool_handler, **kwargs):
        tool_handler("add_entity", dict(keyword="新实体", summary="说明"))
        factory.rev = replace(factory.rev, graph=1)

    def progress(*args):
        factory.rev = replace(factory.rev, sources=1)

    monkeypatch.setattr(graph_build, "chat_with_tools", model)
    monkeypatch.setattr(owner, "_advance_build_step", progress)
    with pytest.raises(RevisionChanged):
        owner._extract_graph_with_tools(RECORD, TEXT, track_progress=True)
    assert factory.data == before and "write" not in factory.events


@pytest.mark.parametrize("weight", [True, -1, 1.01, float("nan"), float("inf"), "0.5"])
def test_invalid_edge_weight_never_reaches_storage(tmp_path, weight):
    owner = heavy(tmp_path)

    def model(tool_handler, **kw):
        key = tool_handler("add_entity", dict(keyword="新实体", summary="说明"))
        tool_handler("add_relation", dict(source_node_id=key, target_node_id="n", relation="关联",
                                          evidence_weight=weight))

    with patch.object(graph_build, "chat_with_tools", model), pytest.raises(GraphExtractionError, match="evidence_weight"):
        owner._update_graph_for_source(RECORD, TEXT)
    assert owner._factory.events == ["snapshot"]
