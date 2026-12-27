"""Heavy Maintenance 业务绑定的正式 PG18/Qdrant 验收；默认不运行。"""
from __future__ import annotations

from uuid import uuid4

import pytest

from core.maintenance.heavy_binding import bind_heavy
from core.ingest import Ingestor
from core.rag.auxiliary_records import _summary_hash
from core.settings import AppConfig
from core.storage.contracts.repository import Group, Node, Plan, StorageError
from provider.embedding import EmbeddingResult
from test_graph_repository_ingest import ONE
from test_heavy_storage_factory_live import _authorized, _open


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


@pytest.fixture
def scratch(tmp_path):
    root = tmp_path / uuid4().hex
    root.mkdir()
    return AppConfig(
        storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30),
        models=dict(embedding="synthetic", embedding_dimensions=4096),
        graph_build_mode="structured",
    ), root


@pytest.fixture
def live(scratch):
    with _open(*scratch) as factory:
        yield factory


def test_live_refresh_meta_rag_converges(live, monkeypatch):
    bind_heavy(live)

    node_id, blank_id, group_id = "dirty-node", "blank-node", "dirty-group"
    node_summary = "实体甲的摘要"
    group_summary = "社区甲的摘要"
    with live.write(frozenset({"graph", "rag"})) as tx:
        tx.graph.put_node(Node(node_id=node_id, keyword="实体甲", summary=node_summary), create=True)
        tx.graph.put_node(Node(node_id=blank_id, keyword="空白", summary="   "), create=True)
        tx.graph.put_group(Group(group_id=group_id, summary=group_summary), (node_id,))
        live.publish()

    calls = []

    def fake_embed(texts, *, settings, input_type):
        assert settings.models.embedding == "synthetic"
        assert input_type == "document"
        calls.append(tuple(texts))
        vector = [1.0] + [0.0] * 4095
        return EmbeddingResult(vectors=[vector[:] for _ in texts], vector_space_id="synthetic")

    monkeypatch.setattr("core.maintenance.heavy_binding.embed", fake_embed)
    before = live.revisions()
    live.maintenance.refresh_meta(frozenset({"rag"}))
    after = live.revisions()
    assert after.rag > before.rag
    assert len(calls) == 2
    assert {texts for texts in calls} == {(node_summary,), (group_summary,)}
    assert blank_id not in {text for texts in calls for text in texts}

    with live.snapshot() as view:
        nodes = tuple(view.graph.nodes((node_id, blank_id), "raw"))
        entity = tuple(view.rag.owners("entity_embeddings", (node_id,)))
        community = tuple(view.rag.owners("community_embeddings", (group_id,)))
    by_id = {node.node_id: node for node in nodes}
    assert by_id[node_id].has_entity_embedding == 1
    assert by_id[blank_id].has_entity_embedding == 0
    assert len(entity) == len(community) == 1
    assert entity[0].summary_hash == _summary_hash(node_summary)
    assert community[0].summary_hash == _summary_hash(group_summary)

    stable = live.revisions()
    live.maintenance.refresh_meta(frozenset({"rag"}))
    assert live.revisions() == stable
    assert len(calls) == 2


def test_live_rebuild_changed_returns_report(scratch, monkeypatch):
    settings, root = scratch
    markdown = root / "content" / "markdown"
    markdown.mkdir(parents=True)
    (markdown / "incremental.md").write_text(
        "# 测试\n\n实体甲 与 实体乙 的关系。\n", encoding="utf-8"
    )

    calls = []

    def fake_embed(texts, *, settings, input_type):
        assert settings.models.embedding == "synthetic"
        assert input_type == "document"
        calls.append(tuple(texts))
        vector = [1.0] + [0.0] * 4095
        return EmbeddingResult(vectors=[vector[:] for _ in texts], vector_space_id="synthetic")

    monkeypatch.setattr("core.maintenance.heavy_binding.embed", fake_embed)
    monkeypatch.setattr(Ingestor, "_extract_graph_sections", lambda self, record, sections: [ONE])
    with _open(settings, root) as factory:
        bind_heavy(factory)
        report = factory.maintenance.bootstrap(
            Plan(kind="rebuild_changed", target=str(root), expected=factory.revisions(), batch=1, options={})
        )
        assert report.ok
        assert report.counts.values["processed"] >= 1
        assert calls
        with factory.snapshot() as view:
            sources = tuple(view.sources.lookup("relative_path", ("incremental.md",)))
            assert len(sources) == 1
            source = sources[0]
            assert source.graph_status == "ready"
            assert source.rag_status == "ready"
            bindings = view.graph.by_source(source.source_id, source.content_hash)
            assert bindings.nodes
            assert tuple(view.graph.nodes(tuple(row.node_id for row in bindings.nodes), "raw"))


def test_live_read_only_rejects_binding(scratch):
    settings, root = scratch
    with _open(settings, root):
        pass
    with _open(settings, root, read_only=True) as factory:
        with pytest.raises(StorageError, match="只读"):
            bind_heavy(factory)
