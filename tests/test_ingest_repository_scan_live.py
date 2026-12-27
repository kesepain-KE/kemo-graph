"""Explicit Heavy Factory live tests using the existing isolated whitelist."""
from hashlib import sha256
from uuid import uuid4

import pytest

from core.ingest.pipeline import Ingestor
from core.settings import AppConfig
from test_heavy_storage_factory_live import _authorized, _open

pytestmark = pytest.mark.skipif(
    not _authorized(), reason="需要显式 KG_TEST_LIVE=1 和隔离 PG18/Qdrant scratch"
)


@pytest.fixture
def live_root(tmp_path):
    root = tmp_path / uuid4().hex
    root.mkdir()
    settings = AppConfig(log_dir=str(root / "log"), storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30))
    with _open(settings, root) as factory:
        yield settings, root, factory


def test_live_factory_ingest_scan_state_and_progress(live_root):
    settings, root, factory = live_root
    external = root / "content" / "markdown"
    external.mkdir(parents=True, exist_ok=True)
    path = external / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=external, factory=factory)

    first = owner.scan_sources()
    assert len(first.new_source_ids) == 1
    before = factory.revisions()
    assert owner.scan_sources().unchanged_source_ids == first.new_source_ids
    assert factory.revisions() == before
    path.write_bytes(b"updated")
    changed = owner.scan_sources()
    assert changed.changed_source_ids == first.new_source_ids

    source_id = first.new_source_ids[0]
    with factory.snapshot() as read:
        row = read.sources.get(source_id)
        stored, = read.sources.scans((source_id,))
        content_hash = row.content_hash
        assert stored.scanned_hash == content_hash == sha256(b"updated").hexdigest()
        assert stored.size_bytes == 7 and stored.graph_signature and stored.rag_signature
        assert row.graph_status == row.rag_status == "pending"
    owner._set_source_status(source_id, "graph", "processing")
    owner._start_build(source_id, "graph", content_hash)
    owner._advance_build_step(source_id, "graph", "extract", "extract")
    owner._finish_build(source_id, "graph")
    owner._start_build(source_id, "graph", content_hash)
    with factory.snapshot() as read:
        reset, = read.sources.steps((source_id,))
        assert (reset.position, reset.step, reset.status) == (0, "read", "processing")
    owner._advance_build_step(source_id, "graph", "extract", "extract")
    owner._finish_build(source_id, "graph")
    owner._mark_source_ready(source_id, "graph", content_hash)
    owner._set_source_status(source_id, "rag", "processing")
    owner._start_build(source_id, "rag", content_hash)
    owner._finish_build(source_id, "rag", "injected")
    owner._set_source_status(source_id, "rag", "failed")

    with factory.snapshot() as read:
        row = read.sources.get(source_id)
        assert row.library_path is None and row.source_uri is None
        assert row.graph_status == "ready" and row.graph_hash == content_hash
        assert row.rag_status == "failed" and row.rag_hash is None
        steps = read.sources.steps((source_id,))
        assert [(s.pipeline, s.position, s.status, s.error) for s in steps] == [
            ("graph", 0, "completed", None), ("graph", 1, "completed", None),
            ("rag", 0, "failed", "injected"),
        ]

    forbidden = [p for p in root.rglob("*") if p.suffix.casefold() in {".sqlite", ".sqlite3", ".db", ".faiss"}]
    assert forbidden == []
