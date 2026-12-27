"""用同一份合成草稿验证旧 SQLite、单域 Lite 和 Heavy 的事务契约。"""
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import asdict, replace
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.documents.errors import DocumentContentConflictError, IngestError
from core.graph import DraftEntity, DraftRelation, GraphDraft
from core.ingest import Ingestor, graph_build
from core.ingest.graph_repository import persist_structured_graph
from core.ingest.scan import _SourceRecord
from core.settings import AppConfig
from core.storage import connect_graph
from core.storage.paths import get_database_paths
from core.storage.contracts.repository import (
    Assertion, Assignment, Chunk, Edge, EdgeLink, Embedding, EntityMention, FactFilter, Group,
    Link, Mentions, Node, NodeLink, ProjectionPending, RevisionChanged, Source, Space, StorageError, Term,
)
from core.storage.factory import open_factory
from core.storage.portable import STORAGE_DIRECTORY_NAME
from provider.embedding import EmbeddingResult

TEXT = "# 章节\n新甲支持乙方。另甲与同名以及新节点。"
HASH = sha256(TEXT.encode()).hexdigest()
AT = "2025-01-01T00:00:00.000000Z"
DRAFT = GraphDraft((
    DraftEntity("a", "新甲", "替换为更详细的摘要", ("旧甲", "别名"), ("旧", "新"), .9, "新甲支持乙方"),
    DraftEntity("a2", "另甲", "短", (), (), .3, "另甲"),
    DraftEntity("b", "乙方", "短", ("乙",), (), .8, "乙方"),
    DraftEntity("c", "同名", "需要消歧", (), (), .7, "同名"),
    DraftEntity("d", "新节点", "全新", (), (), .6, "新节点"),
), (
    DraftRelation("a", "支持", "b", .95, "新甲支持乙方"),
    DraftRelation("a2", "支持", "b", .6, ""),
    DraftRelation("a2", "自身", "a", .9, ""),
    DraftRelation("c", "关联", "d", .9, "同名以及新节点"),
))


def config(root, backend="sqlite"):
    return AppConfig(storage=dict(backend=backend, timeout_seconds=30, pool_size=1),
                     models=dict(embedding="synthetic", embedding_dimensions=3),
                     graph_build_mode="structured", graph_extract_granularity="medium",
                     log_dir=str(root / "log"))


def seed_graph(graph, sid):
    for key, name, aliases in (("a", "原甲", '["旧甲", "另甲"]'), ("b", "乙方", "[]"),
                               ("x", "甲一", '["同名"]'), ("y", "甲二", '["同名"]'),
                               ("gone", "孤儿", "[]")):
        graph.put_node(Node(node_id=key, keyword=name, summary="原摘要", aliases=aliases, tags='["旧"]',
                            created_at=AT, updated_at=AT, has_entity_embedding=int(key != "b")), create=True)
    graph.put_edge(Edge(edge_id="reuse", source_node_id="a", relation="支持", target_node_id="b"))
    graph.put_edge(Edge(edge_id="obsolete", source_node_id="a", relation="旧关系", target_node_id="gone"))
    graph.bind([NodeLink(node_id=key, source_id=source, content_hash="old", evidence_weight=.4)
                for source, keys in ((sid, ("a", "gone")), ("manual", ("a", "b", "x", "y"))) for key in keys],
               [EdgeLink(edge_id="reuse", source_id="manual", content_hash="old", evidence_weight=.2),
                EdgeLink(edge_id="obsolete", source_id=sid, content_hash="old")], "replace")
    graph.record(Assertion(kind="node", subject_id="gone", source_id=sid, valid_from=AT))
    graph.put_mentions(Mentions(
        entities=(EntityMention(mention_id="old", source_id=sid, content_hash="old", local_id="o",
                                keyword="孤儿", summary="原摘要", created_at=AT),),
        relations=(), assigned=(Assignment(mention_id="old", node_id="gone"),),
    ))
    graph.put_group(Group(group_id="g", summary="原摘要"), ["a", "gone"])


def seed_rag(tx, sid, *, vectors=True):
    tx.rag.put_chunks([Chunk(chunk_id="doc", source_id=sid, content_hash=HASH, content=TEXT, char_start=0,
                             char_end=len(TEXT), section_id="h:0")])
    tx.rag.bind([Link(chunk_id="doc", node_id=key) for key in ("x", "gone")])
    points = {}
    if vectors:
        for table, keys in (("entity_embeddings", ("a", "b", "gone")), ("community_embeddings", ("g",))):
            space = Space(tx.pin.rev.store, table, "S", "synthetic", 3)
            rows = [Embedding(owner=k, vector=[1., 0., 0.], summary="原摘要",
                              summary_hash=sha256("原摘要".encode()).hexdigest()) for k in keys]
            points[space] = dict(zip(keys, tx.rag.replace(space, (), rows).added, strict=True))
    return points


def check_result(tx, sid, *, vectors=True):
    source = tx.sources.get(sid)
    assert (source.graph_status, source.graph_hash, source.rag_status, source.rag_hash) == ("ready", HASH, "ready", HASH)
    graph = tx.graph
    links = graph.by_source(sid, HASH)
    mentions = graph.mentions(sid, HASH)
    nodes = {n.node_id: n for n in graph.nodes([r.node_id for r in links.nodes], "raw")}
    edges = graph.edges([r.edge_id for r in links.edges], "raw")
    assert len(nodes) == 4 and len(edges) == 2
    assert not graph.nodes(["gone"], "raw") and not graph.edges(["obsolete"], "raw")
    assert not tuple(graph.groups(None, None, "raw"))
    assert not graph.mentions(sid, "old").entities
    # B0 history 和 latest 均隐藏已解绑的历史；在各自的存储侧另查保留的事实。
    assert not graph.facts(FactFilter(mode="history", subject_id="gone", kind="node")).items
    assert any(f.content_hash == HASH for f in graph.latest("node", "a"))
    assert any(f.content_hash == HASH for f in graph.latest("edge", "reuse"))
    assert nodes["a"].keyword == "原甲" and nodes["a"].created_at == AT
    assert nodes["a"].summary == "替换为更详细的摘要" and nodes["b"].summary == "原摘要"
    assert json.loads(nodes["a"].aliases) == ["旧甲", "另甲", "别名", "新甲"]
    assert json.loads(nodes["a"].tags) == ["旧", "新"]
    assert nodes["a"].has_entity_embedding == 0 and nodes["b"].has_entity_embedding == int(vectors)
    assert set(nodes).isdisjoint({"x", "y"}) and len(graph.nodes(["x", "y"], "raw")) == 2
    edge = graph.triple("a", "支持", "b")
    assert (edge.edge_id, edge.weight, edge.support_count) == ("reuse", .95, 2)
    assert len(mentions.entities) == len(mentions.assigned) == 5 and len(mentions.relations) == 3
    assert all(r.source_node_id != r.target_node_id for r in edges)
    assert [m.owner for m in tx.rag.owners("entity_embeddings", ["a", "b", "gone"])] == (["b"] if vectors else [])
    assert not tx.rag.owners("community_embeddings", ["g"])
    direct = tx.rag.links(["doc"])
    assert {r.node_id for r in direct} == set(nodes)
    assert all(r.evidence_type == "direct" and r.weight == 1 and
               TEXT[r.char_start:r.char_end] == r.evidence_text for r in direct)
    assert next(r for r in direct if r.node_id == "a").evidence_text == "新甲支持乙方"

    # 消除来源、时间及随机标识，只保留业务键、提及端点、位置与证据字段。
    names = {key: row.keyword for key, row in nodes.items()}
    local = {m.mention_id: m.local_id for m in mentions.entities}
    triples = {e.edge_id: (names[e.source_node_id], e.relation, names[e.target_node_id]) for e in edges}
    def fields(row, *skip):
        return {k: v for k, v in vars(row).items() if k not in (*skip, "source_id", "created_at", "updated_at")}
    return (
        {n.keyword: fields(n, "node_id", "has_entity_embedding") for n in nodes.values()},
        {triples[e.edge_id]: (e.support_count, e.weight) for e in edges},
        {m.local_id: fields(m, "mention_id") for m in mentions.entities},
        {(local[m.source_mention_id], m.relation, local[m.target_mention_id]):
         fields(m, "mention_id", "source_mention_id", "target_mention_id") for m in mentions.relations},
        {local[m.mention_id]: names[m.node_id] for m in mentions.assigned},
        {names[r.node_id]: fields(r, "node_id") for r in links.nodes},
        {triples[r.edge_id]: fields(r, "edge_id") for r in links.edges},
        {names[r.node_id]: fields(r, "node_id") for r in direct},
    )


def test_sqlite_and_lite_business_keys(tmp_path):
    def build(root, legacy):
        md = root / "md"
        md.mkdir(parents=True)
        (md / "doc.md").write_bytes(TEXT.encode())
        settings = config(root)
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
            with patch.object(owner, "_extract_graph_sections", return_value=[DRAFT]):
                result = owner.ingest(["doc.md"], mode="graph")
            assert result == dict(processed=1, graph_updated=1, rag_updated=0, skipped=0, failed=0,
                                  details=[dict(path="doc.md", graph="updated", rag="skipped")])
            if not legacy:
                assert not hasattr(owner, "paths")
                assert owner.ingest(["doc.md"], mode="both")["skipped"] == 1
            with closing(connect_graph(get_database_paths(root / "db"))) as db:
                assert db.execute("SELECT status FROM fact_versions WHERE subject_id='gone' AND valid_from=?",
                                  (AT,)).fetchone()[0] == "current"
            with factory.snapshot() as tx:
                assert [(s.step, s.status) for s in tx.sources.steps([sid])] == [
                    (step, "completed") for step in ("read", "extract", "persist", "link")]
                return check_result(tx, sid, vectors=not legacy)
    assert build(tmp_path / "old", True) == build(tmp_path / "lite", False)


@pytest.fixture
def lite(tmp_path):
    md = tmp_path / "md"
    md.mkdir()
    (md / "doc.md").write_bytes(TEXT.encode())
    settings = config(tmp_path)
    with open_factory(settings, tmp_path / "db", external_dir=md) as factory:
        factory.initialize()
        owner = Ingestor(settings=settings, external_dir=md, factory=factory)
        sid, = owner.scan_sources().new_source_ids
        yield owner, factory, sid


def test_model_failure_retry_and_stale_rag(lite, monkeypatch):
    owner, factory, sid = lite
    with factory.write({"graph"}) as tx:
        seed_graph(tx.graph, sid)
        factory.publish()
    with factory.write({"rag"}) as tx:
        seed_rag(tx, sid)
        factory.publish()
    before = factory.revisions()
    with patch.object(graph_build, "chat_structured", side_effect=RuntimeError("model failed")):
        result = owner.ingest(mode="graph")
    assert result["failed"] == 1 and result["details"][0]["graph_error"] == "model failed"
    with factory.snapshot() as read:
        assert read.sources.get(sid).graph_status == "failed"
        assert read.sources.steps([sid])[-1].status == "failed"
        assert replace(read.pin.rev, sources=before.sources) == before
    monkeypatch.setattr(owner, "_extract_graph_sections", lambda *_: [DRAFT])
    assert owner.ingest(mode="graph", failed_only=True)["graph_updated"] == 1
    with factory.snapshot() as read:
        row = read.sources.get(sid)
        assert (row.graph_status, row.rag_status, row.rag_hash) == ("ready", "pending", None)
        assert list(read.rag.links(["doc"])) == [Link(chunk_id="doc", node_id="x")]


@pytest.mark.parametrize("stage, failure", [
    ("extract", StorageError("driver outcome unknown")),
    ("extract", RevisionChanged(1, 2)),
    ("extract", ProjectionPending("pending")),
    ("ready", StorageError("ready outcome unknown")),
    ("ready_ack", StorageError("ready acknowledgement lost")),
    ("finish", StorageError("progress outcome unknown")),
    ("finish", RuntimeError("progress interrupted")),
])
def test_uncertain_graph_outcome_never_records_failure(lite, stage, failure):
    owner, factory, sid = lite
    mark_ready = owner._mark_source_ready

    def ready(*args):
        if stage == "ready":
            raise failure
        mark_ready(*args)
        if stage == "ready_ack":
            raise failure

    with (patch.object(owner, "_extract_graph_sections", return_value=[ONE]),
          patch.object(owner, "_mark_source_ready", side_effect=ready),
          patch.object(owner, "_finish_build", side_effect=failure if stage == "finish" else None) as finish,
          patch.object(owner, "_extract_graph_structured", wraps=owner._extract_graph_structured,
                       side_effect=failure if stage == "extract" else None),
          pytest.raises(type(failure)) as caught):
        owner.ingest(mode="graph")
    assert caught.value is failure
    with factory.snapshot() as read:
        source = read.sources.get(sid)
        expected = ("ready", HASH) if stage in ("finish", "ready_ack") else ("processing", None)
        assert (source.graph_status, source.graph_hash) == expected
        current = read.sources.steps([sid])[-1]
        assert current.step == ("extract" if stage == "extract" else "link")
        assert (current.status, current.error, current.finished_at) == ("processing", None, None)
    if stage == "finish":
        finish.assert_called_once_with(sid, "graph")
    else:
        finish.assert_not_called()


def test_invalid_draft_still_fails_graph_and_progress(lite):
    owner, factory, sid = lite
    before = factory.revisions()
    with patch.object(graph_build, "chat_structured", return_value={}):
        result = owner.ingest(mode="graph")
    assert result["failed"] == 1 and "schema_version" in result["details"][0]["graph_error"]
    with factory.snapshot() as read:
        assert read.sources.get(sid).graph_status == "failed"
        step = read.sources.steps([sid])[-1]
        assert (step.step, step.status, step.error) == ("extract", "failed", result["details"][0]["graph_error"])
        assert replace(read.pin.rev, sources=before.sources) == before


def _source_state(factory, sid):
    with factory.snapshot() as read:
        return (read.pin.rev, read.sources.get(sid), tuple(read.sources.scans([sid])),
                tuple(read.sources.steps([sid])))


@pytest.mark.parametrize("case", ["read_only", "portable", "lite_pg", "heavy_sqlite"])
def test_factory_identity_rejected_before_scan_and_direct_write(lite, tmp_path, case):
    owner, factory, sid = lite
    before = _source_state(factory, sid)
    # 如果意外进入扫描，内容变化会改写 Source、Scan 和版本。
    (owner.external_dir / "doc.md").write_bytes(b"changed")
    settings = config(tmp_path, "postgresql" if case in ("portable", "lite_pg") else "sqlite")
    message = "只读" if case in ("read_only", "portable") else "后端"

    def check(candidate):
        target = Ingestor(settings=settings, external_dir=owner.external_dir, factory=candidate)
        with (patch.object(candidate, "snapshot", side_effect=AssertionError("unexpected snapshot")),
              patch.object(candidate, "write", side_effect=AssertionError("unexpected write"))):
            for mode in ("graph", "both", "rag"):
                with pytest.raises(IngestError, match=message):
                    target.ingest(mode=mode)
            with pytest.raises(IngestError, match=message):
                persist_structured_graph(candidate, RECORD, ONE, settings, text=TEXT)

    if case == "portable":
        with open_factory(settings, tmp_path / STORAGE_DIRECTORY_NAME) as portable:
            check(portable)
    elif case == "read_only":
        with open_factory(settings, tmp_path / "db", read_only=True) as reader:
            check(reader)
    elif case == "heavy_sqlite":
        check(Mock(wraps=factory, read_only=False))
    else:
        check(factory)
    assert _source_state(factory, sid) == before


def embed_documents(texts):
    return EmbeddingResult([[1., 0., 0.] for _ in texts], "S")


def test_mixed_rag_batch_then_tools_and_auto(lite, monkeypatch):
    owner, factory, sid = lite
    owner._mark_source_ready(sid, "rag", HASH)
    (owner.external_dir / "later.md").write_bytes(TEXT.encode())
    other, = owner.scan_sources().new_source_ids
    monkeypatch.setattr(owner, "_embedder", embed_documents)
    with patch.object(graph_build, "require_structured", side_effect=AssertionError("纯 RAG 不应探测图谱")):
        result = owner.ingest(["doc.md", "later.md"], mode="rag")
    assert (result["skipped"], result["rag_updated"], result["failed"]) == (1, 1, 0), result
    with factory.snapshot() as read:
        assert not read.sources.steps([sid]) and not tuple(read.rag.by_source(sid))
        assert all(read.sources.get(k).graph_status == "pending" for k in (sid, other))
        assert (read.sources.get(other).rag_status, read.sources.get(other).rag_hash) == ("ready", HASH)
        chunk, = read.rag.by_source(other, HASH)
        meta, = read.rag.owners("embeddings", [chunk.chunk_id])
        assert chunk.content == TEXT and meta.source_id == other

    # BB 始终可见。首次构建新增 AA；重建时旧 AA 在第一页被隐藏，第二页只剩 BB。
    with factory.write({"graph"}) as tx:
        tx.graph.put_node(Node(node_id="b", keyword="BB", summary="已有节点", created_at=AT, updated_at=AT),
                          create=True)
        tx.graph.bind([NodeLink(node_id="b", source_id="manual", content_hash="old")], [], "replace")
        factory.publish()

    def model(tool_handler, settings, **kwargs):
        page = tool_handler("list_entities", {"limit": 1})
        assert [item["keyword"] for item in page["items"]] == ["BB"]
        # auto 重建时第一页 more=True、末页 more=False，已有结果恰好达到上限。
        assert page["truncated"] is (settings.graph_build_mode == "auto")
        tool_handler("add_entity", {"keyword": "AA", "summary": settings.graph_build_mode})
        staged = tool_handler("list_entities", {"limit": 1})
        assert staged["truncated"] and [item["keyword"] for item in staged["items"]] == ["AA"]
        assert tool_handler("finish", {}) == {"finished": True}

    legacy = Mock(side_effect=AssertionError("Factory 不得打开旧 SQLite 工具路径"))
    monkeypatch.setattr(graph_build, "connect_graph", legacy)
    monkeypatch.setattr(owner, "_tool_provider", legacy)
    with (patch.object(graph_build, "supports_structured_output", return_value=False) as probe,
          patch.object(graph_build, "chat_with_tools", side_effect=model) as tools):
        for mode in ("tools", "auto"):
            owner.settings.graph_build_mode = mode
            result = owner.ingest(["later.md"], mode="graph")
            assert result["graph_updated"] == 1 and not result["failed"], result
            tools.assert_called_once()
            tools.reset_mock()
            assert probe.call_count == int(mode == "auto")
            with factory.snapshot() as read:
                row = read.sources.get(other)
                assert (row.graph_status, row.graph_hash) == ("ready", HASH)
                link, = read.graph.by_source(other, HASH).nodes
                node, = read.graph.nodes([link.node_id], "raw")
                assert (node.keyword, node.summary) == ("AA", mode)
    legacy.assert_not_called()

    failure = StorageError("capability probe")
    with (patch.object(graph_build, "supports_structured_output", side_effect=failure),
          pytest.raises(StorageError) as caught):
        owner._update_graph_for_source(None, TEXT)
    assert caught.value is failure
    with (patch.object(graph_build, "supports_structured_output", return_value=True),
          patch.object(graph_build, "chat_with_tools", side_effect=AssertionError) as tools,
          patch.object(owner, "_extract_graph_sections", return_value=[DRAFT]) as structured):
        assert owner.ingest(["doc.md"], mode="both")["graph_updated"] == 1
        structured.assert_called_once()
        tools.assert_not_called()


RECORD = _SourceRecord("s", "doc.md", HASH, None, HASH, "processing", "ready")
SOURCE = Source(source_id="s", original_path="doc.md", relative_path="doc.md", path_hash="path",
                content_hash=HASH, graph_status="processing", rag_status="ready", rag_hash=HASH)
ONE = GraphDraft(DRAFT.entities[:1], ())


class AtomicFactory:
    """仅暴露本用例所需端口，事务副本必须显式发布且正常退出才能可见。"""

    def __init__(self):
        self.active = False
        self.rev = object()
        self.source = self.current = SOURCE
        self.events = []
        self.data = dict(nodes={"n": Node(node_id="n", keyword="旧甲", summary="旧")},
                         links=[], owners=["n"], evidence=["previous"])
        self.failure = None

    @contextmanager
    def snapshot(self):
        assert not self.active
        self.active = True
        self.events.append("snapshot")
        try:
            yield SimpleNamespace(pin=SimpleNamespace(rev=self.rev), sources=SimpleNamespace(get=lambda _: self.source))
        finally:
            self.active = False

    @contextmanager
    def write(self, domains, *, expected):
        assert not self.active and domains == {"graph", "rag"} and expected is self.rev
        self.events.append("write")
        self.active = True
        data = deepcopy(self.data)
        nodes = data["nodes"]

        def exact(terms, limit):
            assert set(terms) == {"新甲", "旧甲", "别名"} and limit == self.limit
            return [Term(normalized_term="旧甲", node_id="n", term_type="keyword", weight=1.)]

        def put(row, *, expected_summary=None, create=False):
            if create:
                assert row.node_id not in nodes and not row.has_entity_embedding
            else:
                assert expected_summary == nodes[row.node_id].summary == "旧"
            nodes[row.node_id] = row
            if self.failure == "cas":
                raise StorageError("CAS")
            return row

        def bind(links, edges, *, policy):
            assert policy == "replace" and not edges
            data["links"] = links

        def remove(table, ids):
            assert table == "entity_embeddings"
            data["owners"] = [key for key in data["owners"] if key not in ids]

        def evidence(rows):
            data["evidence"].extend(rows)
            if isinstance(self.failure, Exception):
                assert data["links"] and data["evidence"] and not data["owners"]
                raise self.failure

        graph = SimpleNamespace(
            exact=exact, nodes=lambda ids, view: [nodes[i] for i in ids if i in nodes], put_node=put,
            by_source=lambda *args: SimpleNamespace(nodes=data["links"], edges=()),
            unbind=lambda sid: data.update(links=[]), remove_mentions=lambda *args: data.pop("mentions", None),
            put_mentions=lambda rows: data.update(mentions=rows), mentions=lambda *_: data["mentions"],
            bind=bind, groups=lambda *_: (), invalidate_groups=lambda ids: None,
        )
        rag = SimpleNamespace(
            remove_owners=remove, unlink=lambda **kw: data["evidence"].clear(), bind=evidence,
            by_source=lambda sid, digest, batch: (Chunk(chunk_id=str(i), source_id=sid, content_hash=digest,
                                                      content=TEXT, char_start=0) for i in range(batch + 1)),
        )
        try:
            yield SimpleNamespace(graph=graph, rag=rag, sources=SimpleNamespace(get=lambda _: self.current))
            assert self.events[-1] == "publish"
            self.data = data
        finally:
            self.active = False

    def publish(self):
        assert self.active and self.events[-1] == "write"
        self.events.append("publish")


@pytest.mark.parametrize("limit", [1, 19])
def test_heavy_model_and_log_outside_one_pinned_write(tmp_path, monkeypatch, limit):
    factory = AtomicFactory()
    factory.limit = limit
    settings = config(tmp_path, "postgresql")
    settings.entity_extraction.candidate_l4 = limit
    settings.graph_build_mode = "auto"
    warnings = []

    def model(*args, **kwargs):
        assert not factory.active and not factory.events
        item = asdict(ONE.entities[0])
        item.update(aliases=list(item["aliases"]), tags=list(item["tags"]))
        return dict(schema_version="1.0", entities=[item], relations=[])

    def log(action, detail, *args, **kwargs):
        assert not factory.active
        if kwargs.get("level") == "WARNING":
            warnings.append(detail)

    def forbidden(*args, **kwargs):
        pytest.fail("Factory 不得进入 SQLite、FAISS、工具或 embedding")

    for target in ("sqlite3.connect", "core.ingest.pipeline.initialize_databases", "core.ingest.pipeline.RAGEngine",
                   "core.ingest.graph_build.connect_graph", "core.ingest.graph_build._DraftNodeIndex",
                   "core.graph.evidence.source_patterns", "core.ingest.graph_build.chat_with_tools"):
        monkeypatch.setattr(target, forbidden)
    monkeypatch.setattr(graph_build, "chat_structured", model)
    monkeypatch.setattr(graph_build, "supports_structured_output", lambda **kw: True)
    with patch("core.rag.index.faiss", spec_set=[]):
        owner = Ingestor(settings=settings, external_dir=tmp_path, factory=factory, embedder=forbidden)
        monkeypatch.setattr(owner, "_log_event", log)
        owner._update_graph_for_source(RECORD, TEXT)
    assert not hasattr(owner, "paths")
    assert factory.events == ["snapshot", "write", "publish"] and not factory.active
    assert len(factory.data["evidence"]) == 401
    key = factory.data["links"][0].node_id
    assert all(link.node_id == key and link.evidence_type == "direct" for link in factory.data["evidence"])
    assert (key != "n") == (limit == 1)
    assert bool(warnings) == (limit == 1)
    assert factory.data["owners"] == (["n"] if limit == 1 else [])


@pytest.mark.parametrize("failure", ["cas", StorageError("unique"), ProjectionPending("pending"),
                                     RevisionChanged(1, 2), RuntimeError("driver")])
def test_heavy_graph_and_rag_rollback(tmp_path, failure):
    factory = AtomicFactory()
    settings = config(tmp_path, "postgresql")
    factory.limit = settings.entity_extraction.candidate_l4
    factory.failure = failure
    before = deepcopy(factory.data)
    with pytest.raises(StorageError if failure == "cas" else type(failure)) as caught:
        persist_structured_graph(factory, RECORD, ONE, settings, text=TEXT)
    if failure != "cas":
        assert caught.value is failure
    assert factory.events == ["snapshot", "write"] and not factory.active
    assert factory.data == before


@pytest.mark.parametrize("current", [None, replace(SOURCE, exists_status="deleted"), replace(SOURCE, content_hash="new")])
@pytest.mark.parametrize("inside", [False, True])
def test_source_checks_before_and_inside_write(tmp_path, current, inside):
    factory = AtomicFactory()
    if inside:
        factory.current = current
    else:
        factory.source = current
    with pytest.raises(DocumentContentConflictError):
        persist_structured_graph(factory, RECORD, ONE, config(tmp_path, "postgresql"), text=TEXT)
    assert factory.events == (["snapshot", "write"] if inside else ["snapshot"])


def test_missing_candidate_aborts_without_publish(tmp_path):
    factory = AtomicFactory()
    settings = config(tmp_path, "postgresql")
    factory.limit = settings.entity_extraction.candidate_l4
    factory.data["nodes"].clear()
    with pytest.raises(StorageError, match="节点不存在"):
        persist_structured_graph(factory, RECORD, ONE, settings, text=TEXT)
    assert factory.events == ["snapshot", "write"]
