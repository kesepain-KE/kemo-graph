"""Lite B0 组合根，只使用临时知识库。"""
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic
from typing import get_protocol_members

import pytest

from core.documents.file_repository import LiteDocumentFiles
from core.maintenance.repository import LiteMaintenancePort
from core.rag.vector_repository import LiteVectorReader
from core.settings import AppConfig
from core.storage.contracts.repository import (
    Chunk, Embedding, Factory, Node, ProjectionPending, Rank, Read, RevisionChanged,
    Source, Space, StorageError, UnitOfWork, Write,
)
from core.storage.facade import open_factory
from core.storage.lite_repository import LiteFactory, LiteRagUnitOfWork, LiteSourceUnitOfWork
from core.storage.lite_repository.cache import LiteCacheRepository
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork
from core.storage.paths import get_database_paths
from core.storage.portable import STORAGE_DIRECTORY_NAME


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.delenv("KEMO_GRAPH_EXTERNAL_DIR", raising=False)
    return AppConfig(external_dir=str(tmp_path / "external" / "markdown"),
                     models={"embedding": "synthetic", "embedding_dimensions": 2})


@pytest.fixture
def store(tmp_path, settings):
    with open_factory(settings, tmp_path) as unit:
        unit.initialize()
        yield unit


def test_default_backend_has_no_heavy_imports(tmp_path):
    script = """
import sys
from pathlib import Path

class BlockHeavy:
    def find_spec(self, fullname, path, target=None):
        if fullname.startswith(("psycopg", "qdrant", "core.storage.heavy_repository",
                                "core.storage.postgresql", "core.storage.qdrant")):
            raise AssertionError(fullname)

sys.meta_path.insert(0, BlockHeavy())
from core.settings import AppConfig
from core.storage.factory import open_factory
from core.storage.contracts import StorageError
from core.storage.portable import STORAGE_DIRECTORY_NAME
with open_factory(AppConfig(), Path(sys.argv[1])) as unit:
    unit.initialize()
    assert unit.cache and unit.files and unit.maintenance and unit.vectors
    with unit.snapshot() as view:
        assert view.pin.rev
heavy = AppConfig(storage={"backend": "postgresql"})
with open_factory(heavy, Path(sys.argv[1]) / STORAGE_DIRECTORY_NAME) as unit:
    assert unit.read_only and not unit.initialized()
try:
    open_factory(heavy, Path(sys.argv[1]))
except StorageError:
    pass
else:
    raise AssertionError("Heavy 未拒绝")
"""
    subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)], check=True,
                   cwd=Path(__file__).resolve().parents[1], timeout=60)


@pytest.mark.parametrize("backend", ["postgresql", "unknown", ""])
def test_no_fallback(tmp_path, settings, backend):
    invalid = settings.model_copy(update={"storage": settings.storage.model_copy(update={"backend": backend})})
    with pytest.raises(StorageError, match="sqlite"), open_factory(invalid, tmp_path / "db"):
        pass
    assert not list(tmp_path.iterdir())


def test_probe_and_explicit_migration(tmp_path, settings):
    root = tmp_path / "db"
    paths = get_database_paths(root)
    with open_factory(settings, root) as unit:
        assert isinstance(unit, LiteFactory) and isinstance(unit, Factory)
        assert all(callable(getattr(unit, name)) for name in get_protocol_members(UnitOfWork))
        assert not unit.initialized()
        assert isinstance(unit.files, LiteDocumentFiles)
        assert not list(tmp_path.iterdir())
        initial = unit.initialize()
        with closing(sqlite3.connect(paths.sources_db)) as db, db:
            db.execute("DROP INDEX idx_sources_page")
        assert unit.initialized()
        with closing(sqlite3.connect(paths.sources_db)) as db:
            assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='idx_sources_page'").fetchone()
        assert unit.initialize() == initial
        with closing(sqlite3.connect(paths.sources_db)) as db:
            assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='idx_sources_page'").fetchone()
        assert not settings.resolve_external_dir().exists()


def test_snapshot_order_and_exit_recheck(store, tmp_path, monkeypatch):
    events = []

    def record(cls, name):
        original = getattr(cls, name)

        @contextmanager
        def tracked(*args, **kwargs):
            with original(*args, **kwargs) as handle:
                events.append((name, handle.pin))
                yield handle

        monkeypatch.setattr(cls, name, tracked)

    record(LiteSourceUnitOfWork, "source_snapshot")
    record(LiteGraphUnitOfWork, "graph_snapshot")
    record(LiteRagUnitOfWork, "rag_snapshot")
    before = store.revisions()
    with pytest.raises(RevisionChanged) as error:
        with store.snapshot(before, "2026-12-26T08:00:00+08:00") as view:
            assert isinstance(view, Read) and view.pin is events[-1][1]
            assert [name for name, _ in events] == ["source_snapshot", "graph_snapshot", "rag_snapshot"]
            assert all(pin.rev == before and pin.at == "2026-12-26T00:00:00.000000Z" for _, pin in events)
            assert view.sources.get("x") is None and not view.graph.nodes(["x"], "raw")
            assert not view.rag.chunks(["x"])
            with closing(sqlite3.connect(get_database_paths(tmp_path).sources_db)) as db, db:
                db.execute("UPDATE kg_revision SET version=version+1 WHERE id=1")
    assert error.value.expected == before and error.value.current == replace(before, sources=before.sources + 1)
    with pytest.raises(StorageError):
        view.sources.get("x")
    with pytest.raises(RevisionChanged):
        store.verify(view.pin)
    with pytest.raises(RevisionChanged), store.snapshot(expected=before):
        pass
    with pytest.raises(StorageError), store.snapshot(deadline=monotonic() - 1):
        pass


def put(tx, domain, key):
    if domain == "sources":
        tx.sources.put(Source(source_id=key, original_path=key, relative_path=key + ".md",
                              path_hash=key, content_hash="hash"))
    elif domain == "graph":
        tx.graph.put_node(Node(node_id=key, keyword=key, summary="摘要"), create=True)
    else:
        tx.rag.put_chunks([Chunk(chunk_id=key, source_id="s", content=key)])


@pytest.mark.parametrize("domain", ["sources", "graph", "rag"])
def test_single_domain_transactions(store, domain):
    domains = frozenset({domain})
    before = store.revisions()
    with store.write(domains) as tx:
        put(tx, domain, "unpublished")
    with pytest.raises(RuntimeError, match="取消"), store.write(domains) as tx:
        put(tx, domain, "aborted")
        store.publish()
        raise RuntimeError("取消")
    assert store.revisions() == before
    with store.write(domains, expected=before) as tx:
        assert isinstance(tx, Write) and tx.pin.rev == before
        for other in {"sources", "rag"} - domains:
            with pytest.raises(StorageError):
                put(tx, other, "forbidden")
        if domain != "graph":
            assert not hasattr(tx.graph, "put_node")
        put(tx, domain, "saved")
        with pytest.raises(ValueError, match="撤销"), store.savepoint():
            put(tx, domain, "discarded")
            store.publish()
            raise ValueError("撤销")
        with pytest.raises(StorageError), store.write(domains):
            pass
        store.publish()
    assert store.revisions() == replace(before, **{domain: getattr(before, domain) + 1})
    with store.snapshot() as view:
        assert bool(view.sources.get("saved")) == (domain == "sources")
        assert bool(view.graph.nodes(["saved"], "raw")) == (domain == "graph")
        assert bool(view.rag.chunks(["saved"])) == (domain == "rag")
    with pytest.raises(RevisionChanged), store.write(domains, expected=before):
        pass
    with pytest.raises(ValueError), store.write(domains, key="not-supported", request_hash="hash"):
        pass
    with pytest.raises(StorageError):
        store.publish()
    with pytest.raises(StorageError), store.savepoint():
        pass


@pytest.mark.parametrize("domains", [set(), {"graph", "rag"}, {"sources", "graph", "rag"}, {"vector"}])
def test_reject_invalid_domains(settings, tmp_path, domains):
    with open_factory(settings, tmp_path) as unit:
        with pytest.raises(StorageError, match="单域"), unit.write(frozenset(domains)):
            pass
    assert not list(tmp_path.iterdir())


def test_pin_and_projection_verification(store):
    space = Space(store.revisions().store, "embeddings", "S", "synthetic", 2)
    with store.write({"rag"}) as tx:
        put(tx, "rag", "c")
        tx.rag.replace(space, [], [Embedding(owner="c", vector=[1, 2])])
        store.publish()
    with store.snapshot() as view:
        pin = view.pin
        assert pin.projections["embeddings"] == view.rag.spaces()[0].epoch
    assert pin.rev == store.revisions() and pin.rev.vector > 0
    store.verify(pin)
    with pytest.raises(ProjectionPending):
        store.verify(pin, [space])
    with pytest.raises(ProjectionPending, match="代次"):
        store.verify(replace(pin, projections={"embeddings": -1}), [space])


def test_portable_empty_root_honors_external_override(settings, tmp_path):
    root = tmp_path / STORAGE_DIRECTORY_NAME
    external = tmp_path / "override"
    with open_factory(settings, str(root), external_dir=external) as unit:
        assert isinstance(unit, LiteFactory) and unit.read_only
        assert not unit.initialized() and unit.files._root == external
        with pytest.raises(StorageError):
            unit.initialize()
    assert not list(tmp_path.iterdir())


def test_portable_forces_lite_snapshot_without_heavy_config(settings, tmp_path, monkeypatch):
    for name in ("KEMO_GRAPH_PG_DSN", "KEMO_GRAPH_QDRANT_URL", "KEMO_GRAPH_QDRANT_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    root = tmp_path / STORAGE_DIRECTORY_NAME
    with LiteFactory.open(settings, root) as seed:
        seed.initialize()
        with seed.write({"sources"}) as tx:
            put(tx, "sources", "saved")
            seed.publish()
        rev = seed.revisions()
    with closing(sqlite3.connect(get_database_paths(root).sources_db)) as db, db:
        db.execute("DROP INDEX idx_sources_page")

    def contents():
        return {p: p.read_bytes() for pattern in ("*", "*/*", "*/*/*")
                for p in root.glob(pattern) if p.is_file()}

    before = contents()
    heavy = settings.model_copy(update={"storage": settings.storage.model_copy(update={"backend": "postgresql"})})
    with open_factory(heavy, root) as unit:
        assert isinstance(unit, LiteFactory) and unit.read_only and unit.initialized()
        assert unit._settings.storage.backend == "sqlite" and heavy.storage.backend == "postgresql"
        assert unit._settings.models == heavy.models
        assert unit.files._root == root / "content" / "markdown"
        assert unit.maintenance.paths.read_only
        with unit.snapshot(expected=rev) as view:
            assert view.sources.get("saved").source_id == "saved"
        with pytest.raises(StorageError):
            unit.initialize()
        with pytest.raises(StorageError), unit.write({"sources"}):
            pass
        with pytest.raises(StorageError):
            unit.cache.save_ranks("q", ["doc"], [Rank(index=0, score=0.5)])
        with pytest.raises(StorageError):
            unit.maintenance.refresh_meta(frozenset({"graph"}))
    assert contents() == before
    assert not (root / "content").exists()


def test_ports_and_explicit_read_only(store, settings, tmp_path):
    assert not store.read_only
    assert isinstance(store.vectors, LiteVectorReader)
    assert isinstance(store.cache, LiteCacheRepository)
    assert isinstance(store.files, LiteDocumentFiles)
    assert isinstance(store.maintenance, LiteMaintenancePort)
    assert store.files._root == settings.resolve_external_dir()
    ranks = [Rank(index=0, score=0.5)]
    store.cache.save_ranks("q", ["doc"], ranks)
    external = tmp_path / "override"
    with open_factory(settings, tmp_path, read_only=True, external_dir=external) as ro:
        assert ro.read_only and ro.initialized()
        assert ro.files._root == external
        assert ro.maintenance.paths.read_only
        assert list(ro.cache.rerank("q", ["doc"])) == ranks
        with ro.snapshot() as view:
            assert view.pin.rev == store.revisions()
        with pytest.raises(StorageError):
            ro.initialize()
        with pytest.raises(StorageError), ro.write({"sources"}):
            pass
        with pytest.raises(StorageError):
            ro.files.stage("a.md", b"abc")
        with pytest.raises(StorageError):
            ro.cache.clear()
        with pytest.raises(StorageError):
            ro.maintenance.refresh_meta(frozenset({"graph"}))
    assert not external.exists()


def test_close_is_idempotent(settings, tmp_path):
    with open_factory(settings, tmp_path) as unit:
        assert unit.files
    with pytest.raises(StorageError, match="关闭"):
        unit.initialized()
    unit.close()
    unit.close()
    with pytest.raises(StorageError, match="关闭"):
        _ = unit.files
    with pytest.raises(StorageError, match="关闭"), unit.snapshot():
        pass
    with pytest.raises(StorageError, match="关闭"), unit.write({"sources"}):
        pass
