"""Factory RAG：权威数据提交与投影交付是两个可独立验证的阶段。"""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from core.documents.chunker.models import DocumentChunk
from core.documents.errors import DocumentContentConflictError, IngestError
from core.ingest import Ingestor
from core.rag.vector_repository import LiteVectorIndex
from core.storage.contracts.repository import (
    Delta, Node, NodeLink, ProjectionPending, RevisionChanged, Revisions, Space, StorageError,
)
from core.storage.lite_repository.graph import LiteGraphWriteRepository
from core.storage.lite_repository.rag import LiteRagRepository
from provider.embedding import EmbeddingResult
from test_graph_repository_ingest import HASH, ONE, RECORD, SOURCE, TEXT, config, embed_documents, lite


SUMMARY = ONE.entities[0].summary


def check_authority(read, sid):
    source = read.sources.get(sid)
    assert (source.graph_status, source.graph_hash, source.rag_status, source.rag_hash) == ("ready", HASH, "ready", HASH)
    steps = [s for s in read.sources.steps([sid]) if s.pipeline == "rag"]
    assert [s.step for s in steps] == ["read", "chunk", "embed", "persist", "index", "entities"]
    assert all(s.status == "completed" and s.content_hash == HASH for s in steps)
    chunk, = read.rag.by_source(sid, HASH)
    assert chunk.content == chunk.evidence_text == TEXT
    assert (chunk.char_start, chunk.char_end, chunk.evidence_type, chunk.confidence) == (0, len(TEXT), "direct", 1.)
    assert chunk.token_count == chunk.token_end - chunk.token_start > 0
    assert chunk.created_at and chunk.parent_chunk_id is None
    link, = read.rag.links([chunk.chunk_id])
    assert (link.weight, link.confidence, link.evidence_type) == (1., .9, "direct")
    assert TEXT[link.char_start:link.char_end] == link.evidence_text == "新甲支持乙方"
    binding, = read.graph.by_source(sid, HASH).nodes
    node, = read.graph.nodes([binding.node_id], "raw")
    assert link.node_id == node.node_id and node.has_entity_embedding == 1
    assert node.summary == SUMMARY
    doc, = read.rag.owners("embeddings", [chunk.chunk_id])
    entity, = read.rag.owners("entity_embeddings", [node.node_id])
    assert (doc.owner, doc.source_id) == (chunk.chunk_id, sid)
    assert (entity.owner, entity.summary_hash) == (node.node_id, sha256(SUMMARY.encode()).hexdigest())
    for table, meta in (("embeddings", doc), ("entity_embeddings", entity)):
        assert meta.space == Space(read.pin.rev.store, table, "S", "synthetic", 3)
        blob, = read.rag.vector_page(meta.space)
        assert blob.vector_id == meta.id
    return doc, entity


def test_both_replay_and_rag_rebuild_repairs_flag_without_reembedding(lite, tmp_path):
    owner, factory, sid = lite
    assert not hasattr(owner, "paths")
    worker = LiteVectorIndex(owner.settings, tmp_path / "db")
    with (patch.object(owner, "_extract_graph_sections", return_value=[ONE]),
          patch.object(owner, "_embedder", side_effect=embed_documents) as embed,
          patch.object(owner, "_get_rag_engine", side_effect=AssertionError("legacy")),
          patch.object(factory, "write", wraps=factory.write) as writes):
        result = owner.ingest(mode="both")
        assert (result["graph_updated"], result["rag_updated"], result["failed"]) == (1, 1, 0), result
        assert embed.call_args_list == [call([TEXT]), call([SUMMARY])]
        domains = [c.args[0] for c in writes.call_args_list if c.args[0] != {"sources"}]
        assert domains == [{"graph"}, {"rag"}, {"rag"}, {"graph"}]
        with factory.snapshot() as read:
            old_doc, old_entity = check_authority(read, sid)
            pin = read.pin
            assert {s.space for s in read.rag.spaces() if s.pending} == {old_doc.space, old_entity.space}
        for meta in (old_doc, old_entity):
            with pytest.raises(ProjectionPending):
                factory.vectors.search(meta.space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)
            assert worker.replay_one(monotonic() + 30, meta.space)
            assert not worker.replay_one(monotonic() + 30, meta.space)
        with factory.snapshot() as read:
            pin = read.pin
            assert not any(s.pending for s in read.rag.spaces())
        for meta in (old_doc, old_entity):
            hit, = factory.vectors.search(meta.space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)[0]
            assert (hit.id, hit.payload.owner, hit.score) == (meta.id, meta.owner, 1.)

        with factory.write({"graph"}) as tx:
            node, = tx.graph.nodes([old_entity.owner], "raw")
            tx.graph.put_node(replace(node, has_entity_embedding=0), expected_summary=SUMMARY)
            factory.publish()
        embed.reset_mock()
        result = owner.ingest(["doc.md"], mode="rag", force=True)
        assert result["rag_updated"] == 1 and not result["failed"], result
        embed.assert_called_once_with([TEXT])
        with factory.snapshot() as read:
            doc, entity = check_authority(read, sid)
            assert doc.id != old_doc.id and doc.owner != old_doc.owner and old_entity.id == entity.id
            assert not read.rag.chunks([old_doc.owner]) and not read.rag.links([old_doc.owner])
            assert {s.space for s in read.rag.spaces() if s.pending} == {doc.space}
        assert worker.replay_one(monotonic() + 30, doc.space)
        with factory.snapshot() as read:
            pin = read.pin
            assert all(s.state == "ready" for s in read.rag.spaces())
        assert factory.vectors.get(doc.space, old_doc.id, pin, monotonic() + 30) is None
        assert factory.vectors.get(doc.space, doc.id, pin, monotonic() + 30).owner == doc.owner


def test_graph_hash_not_ready_skips_links_but_refreshes_entity(lite):
    owner, factory, sid = lite
    with factory.write({"graph"}) as tx:
        tx.graph.put_node(Node(node_id="n", keyword="新甲", summary=SUMMARY), create=True)
        tx.graph.bind([NodeLink(node_id="n", source_id=sid, content_hash=HASH)], [], "replace")
        factory.publish()
    with patch.object(owner, "_embedder", side_effect=embed_documents) as embed:
        result = owner.ingest(mode="rag")
        assert result["rag_updated"] == 1 and not result["failed"], result
        assert embed.call_args_list == [call([TEXT]), call([SUMMARY])]
    with factory.snapshot() as read:
        assert read.sources.get(sid).graph_hash is None
        chunk, = read.rag.by_source(sid, HASH)
        assert not read.rag.links([chunk.chunk_id])
        node, = read.graph.nodes(["n"], "raw")
        assert node.has_entity_embedding and len(read.rag.owners("entity_embeddings", ["n"])) == 1


@pytest.mark.parametrize("invalid", [RuntimeError("model offline"), EmbeddingResult([[float("nan"), 0., 0.]], "S")])
def test_model_error_marks_rag_failed(lite, invalid):
    owner, factory, sid = lite
    with patch.object(owner, "_embedder", side_effect=[invalid]):
        result = owner.ingest(mode="rag")
    assert result["failed"] == 1 and result["rag_updated"] == 0
    assert ("model offline" if isinstance(invalid, Exception) else "NaN") in result["details"][0]["rag_error"]
    with factory.snapshot() as read:
        assert read.sources.get(sid).rag_status == "failed"
        step = read.sources.steps([sid])[-1]
        assert (step.step, step.status) == ("embed", "failed")
        assert not tuple(read.rag.by_source(sid))


def test_replace_rollback_space_mismatch_and_storage_error(lite):
    owner, factory, sid = lite
    with patch.object(owner, "_embedder", side_effect=embed_documents):
        assert owner.ingest(mode="rag")["rag_updated"] == 1
    with factory.snapshot() as read:
        before = read.pin.rev
        original, = read.rag.by_source(sid)
        point, = read.rag.owners("embeddings", [original.chunk_id])
    with patch.object(owner, "_embedder", return_value=EmbeddingResult([[1., 0., 0.]], "other")):
        result = owner.ingest(["doc.md"], mode="rag", force=True)
        assert result["failed"] == 1 and "向量空间不匹配" in result["details"][0]["rag_error"]

    failure = StorageError("中断发布")
    write_vectors = LiteRagRepository.replace

    def interrupt(rag, space, remove, add):
        assert remove == (point.id,) and space == point.space
        assert write_vectors(rag, space, remove, add).added
        raise failure

    with (patch.object(owner, "_embedder", side_effect=embed_documents),
          patch.object(LiteRagRepository, "replace", interrupt),
          pytest.raises(StorageError) as caught):
        owner.ingest(["doc.md"], mode="rag", force=True)
    assert caught.value is failure
    with factory.snapshot() as read:
        assert replace(read.pin.rev, sources=before.sources) == before
        assert tuple(read.rag.by_source(sid)) == (original,)
        assert tuple(read.rag.owners("embeddings", [original.chunk_id])) == (point,)
        assert read.sources.get(sid).rag_status == read.sources.steps([sid])[-1].status == "processing"


@pytest.mark.parametrize("failure", [ProjectionPending("pending"), RevisionChanged(1, 2),
                                     DocumentContentConflictError("stale"), RuntimeError("finish")])
def test_uncertain_rag_and_post_ready_failure(lite, failure):
    owner, factory, sid = lite
    finish = type(failure) is RuntimeError
    with (patch.object(owner, "_embedder", side_effect=embed_documents if finish else failure),
          patch.object(owner, "_finish_build", side_effect=failure) as complete,
          pytest.raises(type(failure)) as caught):
        owner.ingest(mode="rag")
    assert caught.value is failure
    assert complete.call_args_list == ([call(sid, "rag")] if finish else [])
    with factory.snapshot() as read:
        row = read.sources.get(sid)
        assert (row.rag_status, row.rag_hash) == (("ready", HASH) if finish else ("processing", None))
        assert read.sources.steps([sid])[-1].status == "processing"


def test_rag_identity_before_scan_or_model(tmp_path):
    factory = Mock(read_only=False)
    owner = Ingestor(settings=config(tmp_path), external_dir=tmp_path, factory=factory)
    with (patch.object(owner, "scan_sources", side_effect=AssertionError),
          patch.object(owner, "_embedder", side_effect=AssertionError)):
        with pytest.raises(IngestError, match="后端"):
            owner.ingest(mode="rag")
        with pytest.raises(IngestError, match="后端"):
            owner._update_rag_for_source(None, TEXT)
    factory.snapshot.assert_not_called()
    factory.write.assert_not_called()


def test_lite_flag_write_failure_is_repairable(lite):
    owner, factory, sid = lite
    failure = StorageError("flag CAS")
    with (patch.object(owner, "_extract_graph_sections", return_value=[ONE]),
          patch.object(owner, "_embedder", side_effect=embed_documents) as embed):
        assert owner.ingest(mode="graph")["graph_updated"] == 1
        with (patch.object(LiteGraphWriteRepository, "put_node", side_effect=failure),
              pytest.raises(StorageError) as caught):
            owner.ingest(mode="rag")
        assert caught.value is failure
        with factory.snapshot() as read:
            row = read.sources.get(sid)
            assert (row.rag_status, row.rag_hash) == ("processing", None)
            chunk, = read.rag.by_source(sid, HASH)
            link, = read.rag.links([chunk.chunk_id])
            entity, = read.rag.owners("entity_embeddings", [link.node_id])
            node, = read.graph.nodes([link.node_id], "raw")
            assert not node.has_entity_embedding
        embed.reset_mock()
        result = owner.ingest(["doc.md"], mode="rag", force=True)
        assert result["rag_updated"] == 1 and not result["failed"], result
        embed.assert_called_once_with([TEXT])
        with factory.snapshot() as read:
            _, repaired = check_authority(read, sid)
            assert repaired.id == entity.id


@pytest.mark.parametrize("fail", [False, True])
def test_heavy_models_outside_one_joint_write(tmp_path, fail):
    factory = Mock(read_only=False, active=False)
    rev = Revisions("store", 1, 2, 3, 4)
    source = replace(SOURCE, graph_hash=HASH)
    node = Node(node_id="n", keyword="新甲", summary=SUMMARY)
    tx = Mock(pin=SimpleNamespace(rev=rev))
    tx.sources.get.return_value = source
    tx.graph.by_source.return_value = SimpleNamespace(nodes=[NodeLink(node_id="n", source_id="s", content_hash=HASH)])
    tx.graph.nodes.return_value = [node]
    tx.graph.mentions.return_value = SimpleNamespace(assigned=[], entities=[])
    tx.rag.owners.side_effect = [[SimpleNamespace(owner="n", summary_hash="old")], [SimpleNamespace(owner="n")]]
    tx.rag.remove_chunks.return_value = Delta(removed=(5,), added=())
    tx.rag.replace.side_effect = [Delta(added=(6, 7), removed=()), Delta(added=(8,), removed=(4,))]
    failure = StorageError("flag")
    if fail:
        tx.graph.put_node.side_effect = failure
    events = []

    @contextmanager
    def transaction(name):
        assert not factory.active
        factory.active = True
        events.append(name)
        try:
            yield tx
        finally:
            factory.active = False

    factory.snapshot.side_effect = lambda: transaction("snapshot")
    factory.write.side_effect = lambda *a, **kw: transaction("write")
    factory.publish.side_effect = lambda: events.append("publish")

    def chunks(text, *, settings):
        assert not factory.active
        events.append("chunk")
        return [DocumentChunk(text, "large", 0, 0, 20, char_start=0, char_end=len(text)),
                DocumentChunk("新甲", "small", 1, 3, 5, parent_index=0, source_ranges=((0, 2, 5, "s"),))]

    def embed(texts, *, settings, input_type):
        assert not factory.active and input_type == "document"
        events.append(texts)
        return embed_documents(texts)

    def progress(*args):
        assert not factory.active

    owner = Ingestor(settings=config(tmp_path, "postgresql"), external_dir=tmp_path, factory=factory)
    with (patch("sqlite3.connect", side_effect=AssertionError("SQLite")),
          patch("core.ingest.rag_build.document_chunks", side_effect=chunks),
          patch("core.ingest.pipeline.embed", side_effect=embed),
          patch.object(owner, "_advance_build_step", side_effect=progress)):
        if fail:
            with pytest.raises(StorageError) as caught:
                owner._update_rag_for_source(RECORD, TEXT)
            assert caught.value is failure
            factory.publish.assert_not_called()
        else:
            owner._update_rag_for_source(RECORD, TEXT)
            factory.publish.assert_called_once_with()
    assert events == ["chunk", [TEXT, "新甲"], "snapshot", [SUMMARY], "write"] + ([] if fail else ["publish"])
    factory.write.assert_called_once_with({"graph", "rag"}, expected=rev)
    tx.graph.put_node.assert_called_once_with(replace(node, has_entity_embedding=1), expected_summary=SUMMARY)
    parent, child = tx.rag.put_chunks.call_args.args[0]
    assert (child.parent_chunk_id, child.token_count, child.evidence_type) == (parent.chunk_id, 2, "fragmented")
    assert child.evidence_text is child.confidence is None and json.loads(child.source_ranges) == [[0, 2, 5, "s"]]
    doc, entity = tx.rag.replace.call_args_list
    assert doc.args[:2] == (Space("store", "embeddings", "S", "synthetic", 3), (5,))
    assert [r.owner for r in doc.args[2]] == [parent.chunk_id, child.chunk_id]
    assert entity.args[:2] == (Space("store", "entity_embeddings", "S", "synthetic", 3), ())
    row, = entity.args[2]
    assert (row.owner, row.summary, row.summary_hash) == ("n", SUMMARY, sha256(SUMMARY.encode()).hexdigest())
