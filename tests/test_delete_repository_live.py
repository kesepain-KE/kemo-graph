"""仅使用已有 PG18 / Qdrant 白名单和随机隔离根。"""
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest

from core.ingest import Ingestor
from core.storage.contracts import ProjectionPending, StorageError
from test_delete_repository import assert_clean, check_projection, graph_data, rag_data
from test_graph_repository_ingest import AT, TEXT, config
from test_heavy_storage_factory_live import _authorized, _open
from test_rag_auxiliary_repository_query import forbid_local

pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_delete_atomic_rollback_and_tombstone_replay(tmp_path, monkeypatch):
    from core.storage.heavy_repository.common import connection
    from core.storage.heavy_repository.rag import HeavyRagRepository
    from core.storage.qdrant import QdrantIndex

    root = tmp_path / uuid4().hex
    md = root / "content" / "markdown"
    md.mkdir(parents=True)
    path = md / "doc.md"
    path.write_bytes(TEXT.encode())
    settings = config(root, "postgresql")
    with _open(settings, root) as factory:
        forbid_local(monkeypatch)
        monkeypatch.setattr("sqlite3.connect", lambda *a, **kw: pytest.fail("Heavy 不得打开 SQLite"))
        owner = Ingestor(settings=settings, external_dir=md, factory=factory)
        assert not hasattr(owner, "paths")
        sid, = owner.scan_sources().new_source_ids
        with factory.write({"graph", "rag"}) as tx:
            graph_data(tx.graph, sid)
            points = rag_data(tx, sid)
            factory.publish()
        for space in points:
            QdrantIndex(factory.vectors._client).ensure(space, create=True)
        check_projection(factory, factory.vectors, points, deleted=False)

        before = factory.revisions()
        with patch.object(HeavyRagRepository, "remove_chunks", side_effect=StorageError("rollback")):
            with pytest.raises(StorageError, match="rollback"):
                owner.delete_document(sid)
        assert not path.exists() and factory.revisions() == before
        with factory.snapshot() as read:
            assert read.sources.get(sid).exists_status == "active"
            assert read.graph.by_source(sid).nodes and read.rag.links(["c"])
            assert all(not s.pending and s.live == 1 for s in read.rag.spaces())

        with patch.object(factory, "write", wraps=factory.write) as writes:
            assert owner.delete_document(sid) == dict(
                deleted_source_id=sid, relative_path="doc.md", graph_deleted=True, rag_deleted=True)
            assert [call.args[0] for call in writes.call_args_list] == [{"graph", "rag"}, {"sources"}]
        pin = assert_clean(factory, sid)
        with connection(factory._context) as db:
            for table in ("chunks", "embeddings", "chunk_nodes", "nodes", "node_sources", "groups",
                          "group_nodes", "entity_mentions", "mention_nodes", "entity_embeddings",
                          "community_embeddings"):
                assert not db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone(), table
            rows = db.execute("SELECT kind, point_id FROM vector_outbox WHERE deleted AND delivered<generation")
            assert {(r["kind"], r["point_id"]) for r in rows} == {
                (space.table, point) for space, point in points.items()
            }
            assert db.execute("SELECT status FROM fact_versions WHERE subject_id='n' AND valid_from=%s",
                              (AT,)).fetchone()["status"] == "current"
        for space in points:
            with pytest.raises(ProjectionPending):
                factory.vectors.search(space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)
        check_projection(factory, factory.vectors, points, deleted=True)
        with connection(factory._context) as db:
            assert not db.execute("SELECT 1 FROM vector_outbox WHERE delivered<generation").fetchone()
