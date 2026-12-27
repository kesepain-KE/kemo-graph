"""复用 Stage 1 的隔离白名单与新 schema 检查；不清理实验现场。"""
from contextlib import contextmanager
from uuid import uuid4

import pytest

from core.graph import GraphEngine
from core.settings import AppConfig
from core.storage.lite_repository import LiteFactory
from core.storage.paths import get_database_paths
from test_graph_repository_query import entity, extract, outputs, put_graph
from test_heavy_storage_factory_live import CHUNK, DOMAINS, SOURCE, _authorized, _open


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


def test_live_graph_engine_uses_one_pin_and_matches_lite(tmp_path, monkeypatch):
    lite_root = tmp_path / "lite"
    lite_settings = AppConfig()
    with LiteFactory.open(lite_settings, lite_root) as lite:
        lite.initialize()
        with lite.write({"sources"}) as tx:
            tx.sources.put(SOURCE)
            lite.publish()
        with lite.write({"graph"}) as tx:
            put_graph(tx.graph)
            lite.publish()
        with lite.write({"rag"}) as tx:
            tx.rag.put_chunks([CHUNK])
            lite.publish()
        reference = GraphEngine(factory=lite, settings=lite_settings, entity_extractor=extract)
        expected = outputs(reference)
        lite_settings.entity_extraction.candidate_l4 = 2
        zero = reference.match_nodes([entity("不存在")], 0)

    root = tmp_path / uuid4().hex
    root.mkdir()
    settings = AppConfig(storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30))
    with _open(settings, root) as unit:
        with unit.write(DOMAINS) as tx:
            tx.sources.put(SOURCE)
            put_graph(tx.graph)
            tx.rag.put_chunks([CHUNK])
            unit.publish()
        revision = unit.revisions()
        with unit.snapshot(expected=revision) as read:
            assert read.sources.get("s") == SOURCE and tuple(read.rag.chunks(["c"])) == (CHUNK,)
            assert read.pin is read.graph._pin is read.rag._pin
        unit.verify(read.pin)

        snapshot, verify = unit.snapshot, unit.verify
        closed, verified = [], []

        @contextmanager
        def tracked_snapshot(self, *args, **kwargs):
            with snapshot(*args, **kwargs) as view:
                assert view.pin is view.graph._pin and view.pin.rev == revision
                yield view
            if not args and not kwargs:
                closed.append(view.pin)

        def tracked_verify(self, pin):
            assert len(closed) == len(verified) + 1 and pin is closed[-1]
            verify(pin)
            verified.append(pin)

        def forbidden(*args, **kwargs):
            pytest.fail("Heavy GraphEngine 不得打开 SQLite")

        monkeypatch.setattr(type(unit), "snapshot", tracked_snapshot)
        monkeypatch.setattr(type(unit), "verify", tracked_verify)
        for name in ("initialize_databases", "connect_graph", "connect_current_graph"):
            monkeypatch.setattr("core.graph.engine." + name, forbidden)
        engine = GraphEngine(factory=unit, settings=settings, entity_extractor=extract)
        assert outputs(engine) == expected
        settings.entity_extraction.candidate_l4 = 2
        assert engine.match_nodes([entity("不存在")], 0) == zero
        assert len(verified) == len(closed) == 10
        paths = get_database_paths(root)
        assert not any(path.exists() for path in (paths.graph_db, paths.rag_db, paths.sources_db))
