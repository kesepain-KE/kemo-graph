"""仅在既有 PG18/Qdrant 白名单中使用随机隔离根，不清场。"""
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

import pytest

from core.ingest import Ingestor
from core.storage.contracts import ProjectionPending
from test_graph_repository_ingest import AT, DRAFT, HASH, TEXT, check_result, config, seed_graph, seed_rag
from test_heavy_storage_factory_live import _authorized, _open
from test_rag_auxiliary_repository_query import forbid_local

pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_structured_graph_and_auxiliary_tombstones(tmp_path, monkeypatch):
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
        owner = Ingestor(settings=settings, external_dir=md, factory=factory,
                         embedder=lambda _: pytest.fail("不得调用 embedding"))
        assert not hasattr(owner, "paths")
        sid, = owner.scan_sources().new_source_ids
        owner._mark_source_ready(sid, "rag", HASH)
        with factory.write({"graph", "rag"}) as tx:
            seed_graph(tx.graph, sid)
            points = seed_rag(tx, sid)
            factory.publish()

        client = factory.vectors._client
        for space, ids in points.items():
            assert not client.collection_exists(space.collection)
            QdrantIndex(client).ensure(space, create=True)
            for _ in ids:
                assert factory.vectors.replay_one(monotonic() + 30, space)
        with factory.snapshot() as read:
            pin = read.pin
            assert not any(s.pending for s in read.rag.spaces())
        entity, community = points
        assert factory.vectors.get(community, points[community]["g"], pin, monotonic() + 30).owner == "g"

        def extract(*args):
            # 唯一连接在抽取阶段必须可用。
            with connection(factory._context, deadline=monotonic() + 3) as db:
                assert db.execute("SELECT 1 AS free").fetchone()["free"] == 1
            return [DRAFT]

        with patch.object(owner, "_extract_graph_sections", side_effect=extract) as model:
            result = owner.ingest(["doc.md"], mode="graph")
            model.assert_called_once()
        assert result["graph_updated"] == 1 and not result["rag_updated"] and not result["failed"], result
        with factory.snapshot() as read:
            check_result(read, sid)
            pin = read.pin
            assert {s.space: (s.live, s.pending) for s in read.rag.spaces()} == {
                entity: (1, True), community: (0, True),
            }
            assert [s.step for s in read.sources.steps([sid]) if s.status == "completed"] == [
                "read", "extract", "persist", "link"]
        with connection(factory._context) as db:
            rows = db.execute("SELECT kind, point_id FROM vector_outbox WHERE deleted AND delivered<generation")
            assert {(r["kind"], r["point_id"]) for r in rows} == {
                (entity.table, points[entity]["a"]), (entity.table, points[entity]["gone"]),
                (community.table, points[community]["g"]),
            }
            assert db.execute("SELECT status FROM fact_versions WHERE subject_id='gone' AND valid_from=%s",
                              (AT,)).fetchone()["status"] == "current"
        for space in points:
            with pytest.raises(ProjectionPending):
                factory.vectors.search(space, [[1., 0., 0.]], 3, {}, pin, monotonic() + 30)
        for space, count in ((entity, 2), (community, 1)):
            for _ in range(count):
                assert factory.vectors.replay_one(monotonic() + 30, space)
            assert not factory.vectors.replay_one(monotonic() + 30, space)
        with factory.snapshot() as read:
            assert not any(s.pending for s in read.rag.spaces())
            pin = read.pin
        assert not factory.vectors.search(community, [[1., 0., 0.]], 3, {}, pin, monotonic() + 30)[0]
        assert factory.vectors.get(entity, points[entity]["b"], pin, monotonic() + 30).owner == "b"
        assert factory.vectors.get(entity, points[entity]["a"], pin, monotonic() + 30) is None

    assert not [p for p in root.rglob("*") if p.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".faiss"}]
