"""Factory 删除：真实 Lite 文件、分域提交、人工事实及投影重放。"""
from contextlib import closing
from hashlib import sha256
from time import monotonic
from unittest.mock import MagicMock, patch

import pytest

from core.documents.errors import DocumentContentConflictError, DocumentNotFoundError
from core.ingest import Ingestor, scan_repository
from core.ingest.scan import ScanResult, cleanup_orphaned_sources
from core.rag.vector_repository import LiteVectorIndex
from core.storage import connect_graph
from core.storage.contracts import Revisions
from core.storage.contracts.repository import (
    Assertion, Assignment, Chunk, Embedding, EntityMention, Group, Link, Mapping, Mentions,
    Node, NodeLink, ProjectionPending, RevisionChanged, Space, StorageError,
)
from core.storage.lite_repository.graph import LiteGraphWriteRepository
from core.storage.lite_repository.rag import LiteRagRepository
from core.storage.lite_repository.sources import LiteSourceRepository
from core.storage.paths import get_database_paths
from test_graph_repository_ingest import AT, HASH, SOURCE, TEXT, config, lite, seed_graph, seed_rag


def graph_data(graph, sid):
    graph.put_node(Node(node_id="n", keyword="孤儿", summary="摘要", has_entity_embedding=1), create=True)
    graph.bind([NodeLink(node_id="n", source_id=sid, content_hash=HASH)], [], "replace")
    graph.put_mentions(Mentions(
        entities=(EntityMention(mention_id="m", source_id=sid, content_hash=HASH, local_id="l",
                                keyword="孤儿", summary="摘要", created_at=AT),),
        relations=(), assigned=(Assignment(mention_id="m", node_id="n"),),
    ))
    graph.record(Assertion(kind="node", subject_id="n", source_id=sid, valid_from=AT))
    graph.put_group(Group(group_id="g", summary="摘要"), ["n"])


def rag_data(tx, sid):
    tx.rag.put_chunks([Chunk(chunk_id="c", source_id=sid, content_hash=HASH, content=TEXT)])
    tx.rag.bind([Link(chunk_id="c", node_id="n")])
    points = {}
    for table, owner in (("embeddings", "c"), ("entity_embeddings", "n"), ("community_embeddings", "g")):
        space = Space(tx.pin.rev.store, table, "S", "synthetic", 3)
        kwargs = {} if table == "embeddings" else dict(summary="摘要", summary_hash=sha256("摘要".encode()).hexdigest())
        row = Embedding(owner=owner, vector=[1., 0., 0.], **kwargs)
        points[space], = tx.rag.replace(space, (), [row]).added
    return points


def assert_clean(factory, sid, status="deleted"):
    with factory.snapshot() as read:
        assert read.sources.get(sid).exists_status == status
        links = read.graph.by_source(sid)
        assert not links.nodes and not links.edges
        assert not read.graph.mentions(sid, HASH).entities
        assert not read.graph.nodes(["n"], "raw")
        assert not tuple(read.graph.groups(None, None, "raw"))
        assert not tuple(read.rag.by_source(sid)) and not read.rag.links(["c"])
        for table, key in (("embeddings", "c"), ("entity_embeddings", "n"), ("community_embeddings", "g")):
            assert not read.rag.owners(table, [key])
        assert not read.rag.lexical("新甲", 10)
        return read.pin


def check_projection(factory, worker, points, *, deleted):
    for space in points:
        assert worker.replay_one(monotonic() + 30, space)
        assert not worker.replay_one(monotonic() + 30, space)
    with factory.snapshot() as read:
        pin = read.pin
        assert not any(state.pending for state in read.rag.spaces())
    for space, point in points.items():
        hits = factory.vectors.search(space, [[1., 0., 0.]], 3, {}, pin, monotonic() + 30)[0]
        assert [hit.id for hit in hits] == ([] if deleted else [point])
        assert (factory.vectors.get(space, point, pin, monotonic() + 30) is None) == deleted


def _seed(factory, sid):
    with factory.write({"graph"}) as tx:
        graph_data(tx.graph, sid)
        factory.publish()
    with factory.write({"rag"}) as tx:
        points = rag_data(tx, sid)
        factory.publish()
    return points


def _map(owner, factory):
    original = owner.external_dir.parent / "originals" / "library.txt"
    original.parent.mkdir()
    original.write_bytes(b"original")
    factory.files.update_map([Mapping(original=str(original), relative="doc.md")])
    owner.scan_sources()
    return original


def test_delete_document_replay_and_history(lite, tmp_path):
    owner, factory, sid = lite
    original = _map(owner, factory)
    points = _seed(factory, sid)
    worker = LiteVectorIndex(owner.settings, tmp_path / "db")
    check_projection(factory, worker, points, deleted=False)
    before = factory.revisions()
    with (patch.object(owner, "_get_rag_engine", side_effect=AssertionError),
          patch.object(owner, "_refresh_graph_meta", side_effect=AssertionError),
          patch.object(owner, "_log_event") as log,
          patch.object(factory, "write", wraps=factory.write) as writes):
        assert owner.delete_document(f" {sid} ") == dict(
            deleted_source_id=sid, relative_path="doc.md", graph_deleted=True, rag_deleted=True)
        log.assert_called_once_with("delete_document", "doc.md: graph=True, rag=True")
        assert [c.args[0] for c in writes.call_args_list] == [{"rag"}, {"graph"}, {"sources"}]
        assert writes.call_args_list[1].kwargs["expected"].vector == before.vector + 3
    assert not original.exists() and not (owner.external_dir / "doc.md").exists()
    assert not factory.files.mapping(original=str(original)) and not factory.files.mapping(relative="doc.md")
    pin = assert_clean(factory, sid)
    with closing(connect_graph(get_database_paths(tmp_path / "db"))) as db:
        assert db.execute("SELECT status FROM fact_versions WHERE subject_id='n' AND valid_from=?",
                          (AT,)).fetchone()[0] == "current"
    for space in points:
        with pytest.raises(ProjectionPending):
            factory.vectors.search(space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)
    check_projection(factory, worker, points, deleted=True)


def test_missing_file_and_inactive_source(lite):
    owner, factory, sid = lite
    with pytest.raises(DocumentNotFoundError, match="活动文档不存在：unknown"):
        owner.delete_document("unknown")
    (owner.external_dir / "doc.md").unlink()
    assert owner.delete_document(sid) == dict(
        deleted_source_id=sid, relative_path="doc.md", graph_deleted=False, rag_deleted=False)
    before = factory.revisions()
    with pytest.raises(DocumentNotFoundError, match=f"活动文档不存在：{sid}"):
        owner.delete_document(sid)
    assert factory.revisions() == before


def test_shared_nodes_unembedded_chunks_and_external_cleanup(lite):
    owner, factory, sid = lite
    with factory.write({"graph"}) as tx:
        seed_graph(tx.graph, sid)
        factory.publish()
    with factory.write({"rag"}) as tx:
        seed_rag(tx, sid)
        tx.rag.put_chunks([Chunk(chunk_id="other", source_id="manual", content_hash="x", content="other")])
        tx.rag.bind([Link(chunk_id="other", node_id=key) for key in ("a", "gone")])
        factory.publish()
    factory.files.update_map([Mapping(original="remote://doc", relative="doc.md")])
    assert owner._delete_source_data(sid) == (True, True)
    assert owner._delete_source_data(sid) == (False, False)
    assert (owner.external_dir / "doc.md").is_file() and not factory.files.mapping(original="remote://doc")
    with factory.snapshot() as read:
        assert read.sources.get(sid).exists_status == "active"
        assert not read.graph.nodes(["gone"], "raw") and not read.graph.edges(["obsolete"], "raw")
        assert read.graph.nodes(["a"], "raw")[0].ref_count == 1
        assert read.graph.edges(["reuse"], "raw")[0].support_count == 1
        assert [m.owner for m in read.rag.owners("entity_embeddings", ["a", "gone"])] == ["a"]
        assert [link.node_id for link in read.rag.links(["other"])] == ["a"]
        assert not read.rag.links(["doc"]) and not read.rag.chunks(["doc"])


@pytest.mark.parametrize("stage", ["file", "rag", "graph", "map", "sources"])
def test_failure_retries_without_losing_cleanup_targets(lite, stage):
    owner, factory, sid = lite
    original = _map(owner, factory)
    _seed(factory, sid)
    obj, method = {
        "file": (factory.files, "finalize"), "rag": (LiteRagRepository, "remove_chunks"),
        "graph": (LiteGraphWriteRepository, "remove_node"), "map": (factory.files, "update_map"),
        "sources": (LiteSourceRepository, "tombstone"),
    }[stage]
    error = StorageError(stage)
    with patch.object(obj, method, side_effect=error), pytest.raises(StorageError) as exc:
        owner.delete_document(sid)
    assert exc.value is error
    assert (owner.external_dir / "doc.md").exists() == original.exists() == (stage == "file")
    assert bool(factory.files.mapping(relative="doc.md")) == (stage != "sources")
    with factory.snapshot() as read:
        assert read.sources.get(sid).exists_status == "active"
        assert bool(read.graph.by_source(sid).nodes) == (stage in {"file", "rag", "graph"})
        assert bool(read.rag.owners("entity_embeddings", ["n"])) == (stage in {"file", "rag"})
    if stage in {"sources", "map"}:
        assert_clean(factory, sid, "active")
    owner.delete_document(sid)
    assert_clean(factory, sid)
    assert not factory.files.mapping(relative="doc.md")


def test_tombstone_false_is_not_success(lite):
    owner, factory, sid = lite
    with patch.object(LiteSourceRepository, "tombstone", return_value=False) as tombstone:
        with pytest.raises(DocumentNotFoundError, match=f"活动文档不存在：{sid}"):
            owner.delete_document(sid)
        tombstone.assert_called_once_with(sid, HASH)
    with factory.snapshot() as read:
        assert read.sources.get(sid).exists_status == "active"
    owner.delete_document(sid)
    assert_clean(factory, sid)


@pytest.mark.parametrize("paths", [None, ["doc.md"]])
@pytest.mark.parametrize("missing", ["original", "markdown"])
def test_scan_missing_cleans_before_tombstone(lite, paths, missing):
    owner, factory, sid = lite
    original = _map(owner, factory)
    _seed(factory, sid)
    markdown = owner.external_dir / "doc.md"
    (original if missing == "original" else markdown).unlink()
    assert owner.scan_sources(paths=paths) == ScanResult([], [], [], [sid], [sid])
    assert owner.scan_sources(paths=paths) == ScanResult([], [], [], [sid], [])
    assert not markdown.exists() and not factory.files.mapping(relative="doc.md")
    assert original.exists() == (missing == "markdown")
    assert_clean(factory, sid)


def test_cleanup_orphans_preserves_remote_and_tracked_files(lite):
    owner, factory, sid = lite
    _map(owner, factory).unlink()
    _seed(factory, sid)
    for name in ("orphan.md", "sync.md", "untracked.md"):
        (owner.external_dir / name).write_bytes(b"text")
    factory.files.update_map([Mapping(original="remote://sync", relative="sync.md"),
                              Mapping(original="upload://gone", relative="orphan.md")])
    assert cleanup_orphaned_sources(owner) == ([sid], ["library.txt", "orphan.md"])
    assert_clean(factory, sid)
    assert not (owner.external_dir / "orphan.md").exists()
    assert not factory.files.mapping(relative="orphan.md")
    assert cleanup_orphaned_sources(owner, remove_unmapped=True) == ([], ["untracked.md"])
    assert not (owner.external_dir / "untracked.md").exists()
    assert (owner.external_dir / "sync.md").is_file() and factory.files.mapping(original="remote://sync")


@pytest.mark.parametrize("error", [StorageError("write"), RevisionChanged(1, 2),
                                   ProjectionPending("projection"), DocumentContentConflictError("CAS")])
def test_ingest_propagates_uncertain_cleanup(lite, error):
    owner, factory, sid = lite
    owner.delete_document(sid)
    with patch.object(owner, "_delete_source_data", side_effect=error), pytest.raises(type(error)) as exc:
        owner.ingest()
    assert exc.value is error


def test_ingest_reports_retry_failure_and_skips_only_known_deletions(lite):
    owner, factory, sid = lite
    (owner.external_dir / "doc.md").unlink()
    with patch.object(owner, "_delete_source_data", side_effect=OSError("busy")) as cleanup:
        result = owner.ingest(["doc.md"])
        cleanup.assert_called_once_with(sid)
    assert result["processed"] == result["failed"] == 1
    assert result["details"] == [dict(path="doc.md", graph="failed", rag="failed", error="busy")]
    assert owner.ingest(["doc.md"])["processed"] == 0


def test_scan_rechecks_disappearance_after_publishing_changes(lite):
    owner, factory, sid = lite
    path = owner.external_dir / "doc.md"
    path.unlink()
    (owner.external_dir / "new.md").write_bytes(b"new")
    publish = scan_repository._publish

    def restore(*args):
        publish(*args)
        path.write_bytes(b"restored")

    with patch.object(scan_repository, "_publish", restore):
        with pytest.raises(DocumentContentConflictError, match="文件已恢复"):
            owner.scan_sources()
    with factory.snapshot() as read:
        assert read.sources.get(sid).exists_status == "active"
    result = owner.scan_sources()
    assert result.changed_source_ids == [sid] and len(result.unchanged_source_ids) == 1
    assert not result.new_source_ids and not result.deleted_source_ids


def test_heavy_contract_joint_then_sources_only(tmp_path):
    factory = MagicMock(read_only=False)
    owner = Ingestor(settings=config(tmp_path, "postgresql"), external_dir=tmp_path, factory=factory)
    rev = Revisions("store", 1, 2, 3, 4)
    after = Revisions("store", 1, 9, 8, 7)
    read = factory.snapshot.return_value.__enter__.return_value
    read.pin.rev = rev
    read.sources.get.return_value = SOURCE
    factory.revisions.return_value = after
    factory.files.mapping.return_value = ()
    read.sources.lookup.return_value = ()
    joint, sources = MagicMock(), MagicMock()
    factory.write.side_effect = [joint, sources]
    tx = joint.__enter__.return_value
    tx.sources.tombstone.side_effect = AssertionError("联合事务的 sources 必须只读")
    tx.graph.by_source.return_value.nodes = [NodeLink(node_id="n", source_id="s", content_hash=HASH)]
    tx.graph.nodes.return_value = [Node(node_id="n", keyword="孤儿", summary="摘要", ref_count=0)]
    tx.graph.invalidate_groups.return_value.groups = ("g",)
    tx.rag.by_source.return_value = (value for value in ())
    tx.rag.remove_chunks.return_value.removed = (7,)
    assert owner.delete_document("s") == dict(
        deleted_source_id="s", relative_path="doc.md", graph_deleted=True, rag_deleted=True)
    assert [(c.args[0], c.kwargs["expected"]) for c in factory.write.call_args_list] == [
        ({"graph", "rag"}, rev), ({"sources"}, after)]
    assert factory.publish.call_count == 2
    tx.graph.unbind.assert_called_once_with("s")
    tx.graph.remove_mentions.assert_called_once_with("s", None)
    tx.graph.remove_node.assert_called_once_with("n")
    tx.rag.unlink.assert_called_once_with(nodes=("n",))
    assert [c.args for c in tx.rag.remove_owners.call_args_list] == [
        ("entity_embeddings", ("n",)), ("community_embeddings", ("g",))]
    sources.__enter__.return_value.sources.tombstone.assert_called_once_with("s", HASH)
    factory.vectors.replay_one.assert_not_called()
