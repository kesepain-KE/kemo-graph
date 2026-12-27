"""显式图维护，隔离 PG18 + Qdrant；仅替换外部模型请求。"""
from uuid import uuid4

import pytest

from core.maintenance import heavy_binding, heavy_groups, heavy_organize
from core.rag.auxiliary_records import _summary_hash
from core.settings import AppConfig
from core.storage.contracts.repository import (
    Edge, EdgeLink, Embedding, Group, Link, Node, NodeLink, RevisionChanged, Space, StorageError,
)
from provider.embedding import EmbeddingResult
from test_heavy_storage_factory_live import CHUNK, SOURCE, _authorized, _open


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")
VECTOR = [1.0] + [0.0] * 4095


@pytest.fixture
def scratch(tmp_path):
    root = tmp_path / uuid4().hex
    root.mkdir()
    return AppConfig(storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30),
                     models=dict(embedding="synthetic", embedding_dimensions=4096)), root


@pytest.fixture
def live(scratch):
    with _open(*scratch) as factory:
        yield heavy_binding.bind_heavy(factory)


def _seed_merge(factory):
    with factory.write(frozenset({"sources", "graph", "rag"})) as tx:
        tx.sources.put(SOURCE)
        tx.graph.put_node(Node(node_id="keep", keyword="实体甲", summary="甲"), create=True)
        tx.graph.put_node(Node(node_id="drop", keyword="甲的别名", aliases='["实体甲"]',
                               summary="别名摘要", has_entity_embedding=1), create=True)
        tx.graph.put_node(Node(node_id="peer", keyword="乙", summary="乙"), create=True)
        tx.graph.put_edge(Edge(edge_id="e", source_node_id="peer", relation="引用", target_node_id="drop"))
        tx.graph.bind(
            [NodeLink(node_id="keep", source_id="manual", content_hash="v"),
             NodeLink(node_id="drop", source_id=SOURCE.source_id, content_hash=SOURCE.content_hash),
             NodeLink(node_id="peer", source_id=SOURCE.source_id, content_hash=SOURCE.content_hash)],
            [EdgeLink(edge_id="e", source_id=SOURCE.source_id, content_hash=SOURCE.content_hash)], "replace")
        tx.rag.put_chunks((CHUNK,))
        tx.rag.bind([Link(chunk_id=CHUNK.chunk_id, node_id="keep", weight=0.1),
                     Link(chunk_id=CHUNK.chunk_id, node_id="drop", weight=1.0, char_start=0, char_end=2,
                          evidence_text=CHUNK.content, evidence_type="direct", confidence=0.9)])
        tx.graph.put_group(Group(group_id="old", summary="旧群"), ("keep", "drop"))
        for table, owner, summary in (("entity_embeddings", "drop", "别名摘要"),
                                      ("community_embeddings", "old", "旧群")):
            space = Space(tx.pin.rev.store, table, "synthetic", "synthetic", 4096)
            tx.rag.replace(space, (), [Embedding(owner=owner, vector=VECTOR, summary=summary,
                                                 summary_hash=_summary_hash(summary))])
        factory.publish()


def _plan(system, user, schemas, handle, **kwargs):
    handle("get_entity", {"node_id": "keep"})
    state = handle("get_entity", {"node_id": "drop"})
    assert state["sources"][0]["source_id"] == SOURCE.source_id
    assert state["relations"][0]["source_keyword"] == "乙"
    handle("merge_entities", dict(keep_node_id="keep", merge_node_id="drop", keyword=None, summary="合成摘要"))
    handle("finish", {"note": "完成"})


def test_live_organize_remaps_before_cascade(live, monkeypatch):
    _seed_merge(live)
    monkeypatch.setattr(heavy_organize, "chat_with_tools", _plan)
    before = live.revisions()
    result = live.maintenance.organize(expected=before)
    assert result.ok and result.counts.values["merged"] == 1
    with live.snapshot() as read:
        assert read.pin.rev.graph > before.graph
        keep, = read.graph.nodes(("keep", "drop"), "raw")
        assert keep.node_id == "keep" and keep.summary == "合成摘要" and keep.ref_count == 2
        assert {r.source_id for r in read.graph.bindings("node", ("keep",)).nodes} == {"manual", SOURCE.source_id}
        edge, = read.graph.incident(("keep",), "raw")
        assert (edge.source_node_id, edge.relation, edge.target_node_id, edge.support_count) == ("peer", "引用", "keep", 1)
        link, = read.rag.links((CHUNK.chunk_id,))
        assert (link.node_id, link.weight, link.evidence_text, link.confidence) == ("keep", 1.0, CHUNK.content, 0.9)
        assert not tuple(read.graph.groups(None, None, "raw"))
        assert not read.rag.owners("community_embeddings", ("old",))
        assert not read.rag.owners("entity_embeddings", ("drop",))


def test_live_organize_revision_fence(live, monkeypatch):
    _seed_merge(live)
    changed = []

    def drift(*args, **kwargs):
        _plan(*args, **kwargs)
        with live.write(frozenset({"graph"})) as tx:
            tx.graph.put_node(Node(node_id="other", keyword="外部变化", summary="新"), create=True)
            live.publish()
        changed.append(live.revisions())

    monkeypatch.setattr(heavy_organize, "chat_with_tools", drift)
    with pytest.raises(RevisionChanged):
        live.maintenance.organize()
    assert changed == [live.revisions()]
    with live.snapshot() as read:
        assert len(read.graph.nodes(("keep", "drop"), "raw")) == 2
        assert len(read.rag.links((CHUNK.chunk_id,))) == 2
        assert read.rag.owners("entity_embeddings", ("drop",))
        assert read.rag.owners("community_embeddings", ("old",))


def test_live_summarize_replaces_groups_and_vectors(live, monkeypatch):
    with live.write(frozenset({"graph"})) as tx:
        for i in "abcdef":
            tx.graph.put_node(Node(node_id=i, keyword=i, summary="摘要" + i), create=True)
        for a, b in ("ab", "bc", "cd", "ef"):
            tx.graph.put_edge(Edge(edge_id=a + b, source_node_id=a, relation="相关", target_node_id=b))
        live.publish()

    calls = []

    def embed(texts, *, settings, input_type):
        calls.append(tuple(texts))
        return EmbeddingResult(vectors=[VECTOR[:] for _ in texts], vector_space_id="synthetic")

    monkeypatch.setattr(heavy_groups.runtime, "chat", lambda *a, **kw: "固定群摘要")
    monkeypatch.setattr(heavy_binding, "embed", embed)
    old_id = None
    for _ in range(2):
        before = live.revisions()
        result = live.maintenance.summarize_groups(expected=before)
        assert result.ok and not result.warnings
        assert result.counts.values == dict(components=2, qualified=1, groups=1, llm_calls=1)
        with live.snapshot() as read:
            assert read.pin.rev.graph > before.graph
            group, = read.graph.groups(None, None, "raw")
            assert (group.node_count, group.edge_count, group.summary) == (4, 3, "固定群摘要")
            assert {m.node_id for m in read.graph.members((group.group_id,), "raw")} == set("abcd")
            meta, = read.rag.owners("community_embeddings", (group.group_id,))
            assert meta.summary_hash == _summary_hash(group.summary)
            if old_id is not None:
                assert old_id != group.group_id
                assert not read.rag.owners("community_embeddings", (old_id,))
            old_id = group.group_id
    assert calls == [("固定群摘要",)] * 2


def test_live_read_only_rejects_explicit_tasks(scratch):
    with _open(*scratch):
        pass
    with _open(*scratch, read_only=True) as factory:
        for task in (factory.maintenance.organize, factory.maintenance.summarize_groups):
            with pytest.raises(StorageError, match="只读"):
                task()
