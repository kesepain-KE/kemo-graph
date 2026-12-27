"""仅复用 Stage 1 的隔离白名单和新 schema；不清理临时根或远端现场。"""
from contextlib import contextmanager
from time import monotonic
from uuid import uuid4

import pytest

from core.storage.contracts import ProjectionPending
from core.storage.paths import get_database_paths
from test_heavy_storage_factory_live import DOMAINS, _authorized, _open
from test_hybrid_repository_query import (
    SOURCE, config, engine_for, forbid_sqlite, lite_reference, put_graph, put_rag,
)


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_hybrid_matches_legacy_and_lite_repository(tmp_path, monkeypatch):
    from core.storage.heavy_repository.common import connection
    from core.storage.qdrant import QdrantIndex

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
        with factory.snapshot() as read:
            pending = read.pin
        with pytest.raises(ProjectionPending):
            factory.verify(pending, spaces=spaces)

        for space, count in zip(spaces, (3, 3, 2), strict=True):
            assert not client.collection_exists(space.collection)
            QdrantIndex(client).ensure(space, create=True)
            for _ in range(count):
                assert factory.vectors.replay_one(monotonic() + 30, space)
            assert not factory.vectors.replay_one(monotonic() + 30, space)
        with factory.snapshot() as read:
            states = read.rag.spaces()
            assert [s.space for s in states] == spaces and not any(s.pending for s in states)
            ready = read.pin
        factory.verify(ready, spaces=spaces)

        pins, calls, verified = [], [], []
        snapshot, verify = factory.snapshot, factory.verify
        search, query_points = factory.vectors.search, client.query_points

        @contextmanager
        def tracked(self, expected=None, at=None, deadline=None):
            with snapshot(expected, at, deadline) as read:
                if expected is None:
                    assert not pins and deadline > monotonic() and at == read.pin.at
                    assert read.pin.rev == ready.rev and read.pin.projections == ready.projections
                    pins.append((read.pin, deadline))
                else:
                    pin, end = pins[0]
                    assert (expected, at) == (pin.rev, pin.at) and read.pin == pin
                    # HeavyFactory.verify 内部按存储超时进一步收紧截止时间。
                    assert monotonic() < deadline <= end
                yield read

        def checked(self, pin, spaces=(), deadline=None):
            assert pin is pins[0][0] and deadline == pins[0][1]
            verify(pin, spaces=spaces, deadline=deadline)
            verified.append(tuple(spaces))

        def pinned_search(space, queries, limit, filters, pin, deadline):
            assert pin is pins[0][0] and deadline == pins[0][1]
            return search(space, queries, limit, filters, pin, deadline)

        def exact(name, **kwargs):
            assert kwargs["search_params"].exact and kwargs["query_filter"] is None
            # RPC 所在线程没有占着唯一连接，另一路短事务结束后即可借用。
            with connection(ctx, deadline=monotonic() + 5) as db:
                assert db.execute("SELECT 1 AS free").fetchone()["free"] == 1
            calls.append(name)
            return query_points(name, **kwargs)

        forbid_sqlite(monkeypatch)
        engine = engine_for(settings, factory=factory)
        with monkeypatch.context() as track:
            track.setattr(type(factory), "snapshot", tracked)
            track.setattr(type(factory), "verify", checked)
            track.setattr(factory.vectors, "search", pinned_search)
            track.setattr(client, "query_points", exact)
            assert engine.query("现在", rag_top_k=3) == expected
        assert sorted(calls) == sorted(s.collection for s in spaces)
        assert verified[-1] == tuple(spaces) and all((s,) in verified for s in spaces)
        assert engine._anchor_weights({"n2", "leaf", "invalid", "n1"}) == {
            "direct": 1., "peer": .5, "outside": 1.,
        }
        paths = get_database_paths(root)
        assert not any(path.exists() for path in (
            paths.sources_db, paths.graph_db, paths.rag_db, paths.search_cache_db, paths.vector_index_dir,
        ))
    assert ctx.pool.closed and client._client.closed
