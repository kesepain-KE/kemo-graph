"""沿用 Stage 1 隔离白名单，保留新建的 schema、集合和临时根。"""
from dataclasses import replace
from time import monotonic
from uuid import uuid4

import pytest

from core.rag import RAGEngine
from core.storage.contracts import ProjectionPending, RevisionChanged
from core.storage.paths import get_database_paths
from test_heavy_storage_factory_live import DOMAINS, _authorized, _open
from test_rag_auxiliary_repository_query import (
    check_current, forbid_local, lite_reference, outputs, put_graph, put_rag,
)
from test_rag_repository_query import QUERY, SOURCE, config, embed, plan

pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_auxiliary_matches_legacy_and_lite_repository(tmp_path, monkeypatch):
    from core.storage.heavy_repository.common import connection
    from core.storage.qdrant import QdrantIndex

    monkeypatch.setattr("core.rag.query.plan_query", plan)
    expected = lite_reference(tmp_path / "lite")
    root = tmp_path / uuid4().hex
    root.mkdir()
    settings = config(root, "postgresql")
    with _open(settings, root) as factory:
        ctx, client = factory._context, factory.vectors._client
        assert ctx.pool.max_size == 1
        with factory.write(DOMAINS) as tx:
            tx.sources.put(SOURCE)
            put_graph(tx.graph)
            spaces = put_rag(tx)
            factory.publish()

        forbid_local(monkeypatch)
        engine = RAGEngine(factory=factory, settings=settings, embedder=embed)
        for search in (engine.search_entities, engine.search_communities):
            with pytest.raises(ProjectionPending):
                search(QUERY)

        for space, count in zip(spaces, (1, 2, 2), strict=True):
            assert not client.collection_exists(space.collection)
            QdrantIndex(client).ensure(space, create=True)
            for _ in range(count):
                assert factory.vectors.replay_one(monotonic() + 30, space)
            assert not factory.vectors.replay_one(monotonic() + 30, space)
        with factory.snapshot() as read:
            check_current(read)
            states = read.rag.spaces()
            assert [s.space for s in states] == spaces and not any(s.pending for s in states)
            pin = read.pin
        factory.verify(pin, spaces=spaces)
        with pytest.raises(ProjectionPending):
            factory.verify(replace(pin, projections={}), spaces=spaces[1:])
        with pytest.raises(RevisionChanged):
            factory.verify(replace(pin, rev=replace(pin.rev, vector=pin.rev.vector + 1)))

        calls, verified = [], []
        query_points, verify = client.query_points, factory.verify

        def exact(name, **kwargs):
            assert kwargs["search_params"].exact and kwargs["query_filter"] is None
            with connection(ctx, deadline=monotonic() + 2) as db:
                assert db.execute("SELECT 1 AS free").fetchone()["free"] == 1
            calls.append(name)
            return query_points(name, **kwargs)

        def checked(self, current, spaces):
            assert current.rev == pin.rev and current.projections == pin.projections
            verify(current, spaces=spaces)
            verified.append(spaces)

        monkeypatch.setattr(client, "query_points", exact)
        monkeypatch.setattr(type(factory), "verify", checked)
        assert outputs(engine) == expected
        _, entity, community = spaces
        assert calls == ([entity.collection] * 2 + [community.collection] * 2) * 2
        assert verified == [(entity,), (community,)] * 2
        paths = get_database_paths(root)
        assert not any(path.exists() for path in (
            paths.sources_db, paths.graph_db, paths.rag_db, paths.search_cache_db,
            paths.vector_index_dir, paths.faiss_index, paths.entity_faiss_index, paths.community_faiss_index,
        ))
    assert ctx.pool.closed and client._client.closed
