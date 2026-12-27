"""只使用既有白名单与每例独立的 PG schema / Qdrant 集合。"""
from time import monotonic
from unittest.mock import call, patch
from uuid import uuid4

import pytest

from core.ingest import Ingestor
from core.storage.contracts import ProjectionPending
from test_graph_repository_ingest import ONE, TEXT, config, embed_documents
from test_heavy_storage_factory_live import _authorized, _open
from test_rag_auxiliary_repository_query import forbid_local
from test_rag_repository_ingest import SUMMARY, check_authority

pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_both_publishes_authority_before_qdrant_ack(tmp_path, monkeypatch):
    from core.storage.heavy_repository.common import connection
    from core.storage.qdrant import QdrantIndex

    root = tmp_path / uuid4().hex
    md = root / "content" / "markdown"
    md.mkdir(parents=True)
    (md / "doc.md").write_bytes(TEXT.encode())
    settings = config(root, "postgresql")
    with _open(settings, root) as factory:
        forbid_local(monkeypatch)
        monkeypatch.setattr("sqlite3.connect", lambda *a, **kw: pytest.fail("Heavy 不得打开 SQLite"))

        def embed(texts):
            # pool_size=1，文档与实体模型调用都不能占住唯一连接。
            with connection(factory._context, deadline=monotonic() + 3) as db:
                assert db.execute("SELECT 1 AS free").fetchone()["free"] == 1
            return embed_documents(texts)

        owner = Ingestor(settings=settings, external_dir=md, factory=factory, embedder=embed)
        assert not hasattr(owner, "paths")
        sid, = owner.scan_sources().new_source_ids
        with (patch.object(owner, "_extract_graph_sections", return_value=[ONE]),
              patch.object(owner, "_embedder", wraps=embed) as model):
            result = owner.ingest(["doc.md"], mode="both")
        assert (result["graph_updated"], result["rag_updated"], result["failed"]) == (1, 1, 0), result
        assert model.call_args_list == [call([TEXT]), call([SUMMARY])]
        with factory.snapshot() as read:
            points = check_authority(read, sid)
            pin = read.pin
            assert {s.space: (s.live, s.pending) for s in read.rag.spaces()} == {
                meta.space: (1, True) for meta in points
            }
        with connection(factory._context) as db:
            queued = db.execute("SELECT kind, point_id FROM vector_outbox WHERE NOT deleted AND delivered<generation")
            assert {(r["kind"], r["point_id"]) for r in queued} == {(m.space.table, m.id) for m in points}
        client = factory.vectors._client
        for meta in points:
            space = meta.space
            assert not client.collection_exists(space.collection)
            with pytest.raises(ProjectionPending):
                factory.vectors.search(space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)
            QdrantIndex(client).ensure(space, create=True)
            assert factory.vectors.replay_one(monotonic() + 30, space)
            assert not factory.vectors.replay_one(monotonic() + 30, space)
        with factory.snapshot() as read:
            pin = read.pin
            assert check_authority(read, sid) == points
            assert {s.space: (s.state, s.pending) for s in read.rag.spaces()} == {
                meta.space: ("ready", False) for meta in points
            }
        with connection(factory._context) as db:
            assert not db.execute("SELECT 1 FROM vector_outbox WHERE delivered<generation").fetchone()
        for meta in points:
            factory.vectors.ready(meta.space, pin, monotonic() + 30)
            hit, = factory.vectors.search(meta.space, [[1., 0., 0.]], 1, {}, pin, monotonic() + 30)[0]
            assert (hit.id, hit.payload.owner, hit.score) == (meta.id, meta.owner, 1.)
