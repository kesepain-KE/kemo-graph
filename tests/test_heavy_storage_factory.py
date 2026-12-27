"""Heavy 组合根离线契约：真实 UoW、Session 和仓储，脚本化池、连接与 Qdrant。"""
from contextlib import contextmanager
from dataclasses import asdict, replace
from itertools import combinations
from time import monotonic
from types import SimpleNamespace

import pytest
from psycopg.pq import TransactionStatus

from core.settings import AppConfig
from core.storage.contracts.repository import (
    Boundary, Chunk, Factory, Mentions, Pin, Plan, ProjectionPending, Read, RevisionChanged,
    Revisions, Scan, Space, StorageError, Write,
)
from core.storage.facade import open_factory
from core.storage.heavy_repository import HeavyFactory, rag_unit_of_work, unit_of_work
from core.storage.heavy_repository.cache import HeavyCacheRepository
from core.storage.heavy_repository.files import HeavyDocumentFiles
from core.storage.heavy_repository.maintenance import HeavyMaintenancePort
from core.storage.heavy_repository.vector import HeavyVectorIndex
from core.storage.portable import STORAGE_DIRECTORY_NAME

REV = Revisions("store", 1, 2, 3, 4)
AT = "2026-12-26T00:00:00.000000Z"
PIN = Pin(rev=REV, at=AT, boundary=Boundary(fact=7, event=9), projections={"embeddings": 2})
DOMAINS = ("sources", "graph", "rag")


class Cursor:
    def __init__(self, *rows):
        self.rows = rows
        self.rowcount = len(rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Connection:
    def __init__(self, server):
        self.server = server
        self.info = SimpleNamespace(server_version=server.pg, transaction_status=TransactionStatus.IDLE)
        self.log = []

    @contextmanager
    def transaction(self):
        previous = self.info.transaction_status
        outer = previous == TransactionStatus.IDLE
        self.info.transaction_status = TransactionStatus.INTRANS
        self.log.append("BEGIN" if outer else "SAVEPOINT")
        before = self.server.rows.copy()
        try:
            yield
        except BaseException:
            self.server.rows = before
            self.log.append("ROLLBACK" if outer else "ROLLBACK TO")
            raise
        else:
            self.log.append("COMMIT" if outer else "RELEASE")
        finally:
            self.info.transaction_status = previous

    def execute(self, sql, params=()):
        assert self.info.transaction_status == TransactionStatus.INTRANS
        sql = " ".join(sql.split())
        self.log.append(sql)
        server = self.server
        if sql.startswith(("SET ", "SELECT set_config", "SELECT pg_advisory_xact_lock")):
            return Cursor()
        if "to_regclass" in sql:
            return Cursor(dict(present=server.schema is not None))
        if "schema_version" in sql:
            return Cursor(dict(version=server.schema))
        if "FROM kg_revision" in sql:
            return Cursor(asdict(server.rev))
        if "FROM fact_versions" in sql:
            assert params[0] == params[1]
            self.instant = params[0]
            return Cursor(asdict(server.boundary))
        if "FROM vector_space_state" in sql:
            assert params == (server.rev.store,)
            return Cursor(dict(store=server.rev.store, kind="embeddings", space_id="main",
                               model="model", dimensions=2, metric="Dot", normalization="none",
                               physical_collection="second", epoch=server.epoch))
        if sql.startswith("SELECT id FROM (SELECT source_id"):
            return Cursor(dict(id="doc"))
        if sql.startswith("SELECT ") and any("FROM " + table in sql for table in (
                "entity_embeddings", "community_embeddings", "sources", "nodes", "chunks")):
            return Cursor()
        if sql.startswith(("INSERT INTO source_scan", "INSERT INTO chunks")):
            server.rows.append(params[0])
            return Cursor({})
        raise AssertionError(sql)


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("KEMO_GRAPH_PG_DSN", "fake-dsn")
    monkeypatch.setenv("KEMO_GRAPH_QDRANT_URL", "http://fake.invalid")
    settings = AppConfig(storage={"backend": "postgresql", "pool_size": 1})
    state = SimpleNamespace(settings=settings, root=tmp_path / "db", pools=[], clients=[], dbs=[],
                            pg=180007, qdrant="1.21.0", schema=3, rev=REV, boundary=PIN.boundary,
                            epoch=2, rows=[], closed=[], fail_pool=False, fail_close=False)

    class Pool:
        def __init__(self, dsn, **kwargs):
            assert dsn == "fake-dsn" and kwargs["max_size"] == 1
            state.pools.append(self)
            self.busy = self.closed = False

        def open(self, *, wait, timeout):
            if state.fail_pool:
                raise OSError("fake-dsn")

        @contextmanager
        def connection(self, timeout):
            assert not self.closed and not self.busy and timeout > 0
            self.busy = True
            db = Connection(state)
            state.dbs.append(db)
            try:
                yield db
            finally:
                self.busy = False

        def close(self):
            self.closed = True
            state.closed.append("pool")

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["url"] == "http://fake.invalid" and kwargs["timeout"] > 0
            state.clients.append(self)

        def info(self):
            if not state.qdrant:
                raise OSError("fake-secret")
            return SimpleNamespace(version=state.qdrant)

        def close(self):
            state.closed.append("client")
            if state.fail_close:
                raise RuntimeError("关闭失败")

    monkeypatch.setattr(unit_of_work, "ConnectionPool", Pool)
    monkeypatch.setattr(rag_unit_of_work, "ConnectionPool", Pool)
    monkeypatch.setattr("qdrant_client.QdrantClient", Client)
    return state


@pytest.mark.parametrize("name", ["KEMO_GRAPH_PG_DSN", "KEMO_GRAPH_QDRANT_URL"])
def test_missing_configuration_never_opens_storage(server, monkeypatch, name):
    monkeypatch.setenv(name, "  ")
    with pytest.raises(StorageError, match=name), open_factory(server.settings, server.root):
        pytest.fail("不允许回退")
    assert not server.pools and not server.clients and not server.root.exists()


@pytest.mark.parametrize(("key", "value", "message"), [
    ("fail_pool", True, "PostgreSQL"), ("pg", 170008, "PostgreSQL"),
    ("schema", 4, "版本"), ("qdrant", None, "Qdrant"), ("qdrant", "1.20.0", "Qdrant"),
])
def test_open_fails_closed(server, key, value, message):
    setattr(server, key, value)
    with pytest.raises(StorageError, match=message) as error, open_factory(server.settings, server.root):
        pytest.fail("连接或版本错误不能返回工厂")
    assert "fake-" not in str(error.value)
    assert all(pool.closed for pool in server.pools)
    assert server.closed.count("client") == len(server.clients)
    assert not server.root.exists()


@pytest.mark.parametrize("version", [None, 2])
def test_only_explicit_initialize_migrates(server, monkeypatch, version):
    server.schema = version
    calls = []

    def migrate(db, schema, target_version):
        assert "READ COMMITTED READ WRITE" in db.log[1]
        calls.append((schema, target_version))
        server.schema = target_version

    monkeypatch.setattr("core.storage.postgresql.schema.migrate", migrate)
    with open_factory(server.settings, server.root) as unit:
        assert not unit.initialized() and not calls and not server.root.exists()
        assert all("REPEATABLE READ READ ONLY" in db.log[1] for db in server.dbs)
        assert unit.initialize() == REV and unit.initialized()
        assert calls == [(unit._sources._context.schema, 3)]
        server.schema = 4
        with pytest.raises(StorageError, match="版本"):
            unit.initialized()


def test_one_owner_ports_and_unbound_maintenance(server):
    external = server.root / "external" / "markdown"
    with open_factory(server.settings, server.root, external_dir=external) as unit:
        assert isinstance(unit, HeavyFactory) and isinstance(unit, Factory) and not unit.read_only
        ctx = unit._sources._context
        assert ctx is unit._graph._context is unit._rag._context
        assert server.pools == [ctx.pool]
        assert isinstance(unit.files, HeavyDocumentFiles) and unit.files._root == external
        assert isinstance(unit.cache, HeavyCacheRepository) and unit.cache._context is ctx
        assert unit.cache._ranks.store == unit.cache._store == REV.store
        assert unit.cache._ranks._path == server.root / "RAG" / "rerank_cache.txt"
        assert isinstance(unit.vectors, HeavyVectorIndex) and unit.vectors._context is ctx
        port = unit.maintenance
        assert isinstance(port, HeavyMaintenancePort) and port._ctx is ctx
        assert server.clients == [unit.vectors._client] == [port._client]
        assert port._refresh_page is port._ingest is None
        with pytest.raises(StorageError, match="共享元数据"):
            port.refresh_meta(frozenset({"sources"}))
        with pytest.raises(StorageError, match="ingest"):
            port.bootstrap(Plan(kind="rebuild_changed", target=str(server.root), expected=REV,
                                batch=1, options={}))
        assert not server.root.exists()
    assert server.closed == ["client", "pool"]


def test_snapshot_one_connection_one_pin(server):
    with open_factory(server.settings, server.root) as unit:
        assert unit.files._root == server.settings.resolve_external_dir()
        server.dbs.clear()
        with unit.snapshot(REV, "2026-12-26T08:00:00+08:00") as view:
            db, = server.dbs
            assert isinstance(view, Read) and view.pin == PIN and db.instant == AT
            assert db.log[1].endswith("REPEATABLE READ READ ONLY")
            assert view.graph._pin is view.rag._pin is view.pin
            assert view.sources._rev is view.pin.rev
            assert all(repo._tx.db is db for repo in (view.sources, view.graph, view.rag))
            assert not view.sources.get("x") and not view.graph.nodes(["x"], "raw")
            assert not view.rag.chunks(["x"])
            with pytest.raises(StorageError):
                view.sources.put_scans([])
            with pytest.raises(StorageError):
                view.rag.put_chunks([])
        assert len(server.dbs) == 1 and db.log[-1] == "COMMIT"
        assert sum("FROM kg_revision" in sql for sql in db.log) == 1
        with pytest.raises(StorageError):
            view.rag.chunks([])
        with pytest.raises(RevisionChanged), unit.snapshot(replace(REV, sources=0)):
            pass
        with pytest.raises(StorageError), unit.snapshot(deadline=monotonic() - 1):
            pass


@pytest.mark.parametrize("domains", [frozenset(ds) for n in (1, 2, 3) for ds in combinations(DOMAINS, n)])
def test_domain_permissions_and_lock_order(server, domains):
    with open_factory(server.settings, server.root) as unit:
        server.dbs.clear()
        with unit.write(domains, expected=REV) as tx:
            assert isinstance(tx, Write) and tx.pin.rev == REV
            db, = server.dbs
            assert all(repo._tx.db is db for repo in (tx.sources, tx.graph, tx.rag))
            assert db.log[1].endswith("READ COMMITTED READ WRITE")
            if "sources" in domains:
                tx.sources.put_scans([Scan(source_id="s")])
            else:
                with pytest.raises(StorageError):
                    tx.sources.put_scans([])
            if "graph" in domains:
                tx.graph.put_mentions(Mentions(entities=(), relations=(), assigned=()))
            else:
                assert not hasattr(tx.graph, "put_node")
            if "rag" in domains:
                tx.rag.put_chunks([Chunk(chunk_id="c", source_id="s", content="text")])
            else:
                with pytest.raises(StorageError):
                    tx.rag.put_chunks([])
            with unit.savepoint():
                pass
            with pytest.raises(StorageError), unit.write(domains):
                pass
            unit.publish()
            assert "COMMIT" not in db.log
        assert len(server.dbs) == 1 and db.log[-1] == "COMMIT"
        advisory, = [i for i, sql in enumerate(db.log) if "pg_advisory_xact_lock" in sql]
        lock, = [i for i, sql in enumerate(db.log) if "FROM kg_revision" in sql and sql.endswith("FOR UPDATE")]
        assert advisory < lock < min(i for i, sql in enumerate(db.log)
                                    if "fact_versions" in sql or sql.startswith(("INSERT", "SAVEPOINT")))
        assert server.rows == [key for domain, key in (("sources", "s"), ("rag", "c")) if domain in domains]
        with pytest.raises(StorageError):
            tx.sources.get("s")


def test_publish_and_savepoint_rollback(server):
    with open_factory(server.settings, server.root) as unit:
        with unit.write({"sources"}) as tx:
            tx.sources.put_scans([Scan(source_id="unpublished")])
            with pytest.raises(ValueError), unit.savepoint():
                unit.publish()
                raise ValueError
        assert server.dbs[-1].log[-1] == "ROLLBACK" and not server.rows
        with pytest.raises(RuntimeError, match="取消"), unit.write({"sources"}) as tx:
            tx.sources.put_scans([Scan(source_id="aborted")])
            unit.publish()
            raise RuntimeError("取消")
        assert not server.rows and server.dbs[-1].log[-1] == "ROLLBACK"
        with unit.write({"sources", "rag"}) as tx:
            tx.sources.put_scans([Scan(source_id="kept")])
            unit.publish()
            with pytest.raises(ValueError), unit.savepoint():
                tx.rag.put_chunks([Chunk(chunk_id="lost", source_id="kept", content="text")])
                raise ValueError
        assert server.rows == ["kept"] and "ROLLBACK TO" in server.dbs[-1].log
        with pytest.raises(StorageError):
            unit.publish()
        with pytest.raises(StorageError), unit.savepoint():
            pass
        with pytest.raises(RevisionChanged), unit.write({"rag"}, expected=replace(REV, rag=0)):
            pass
        for domains in (set(), {"unknown"}, {"sources", "bad"}, "graph"):
            with pytest.raises(StorageError), unit.write(domains):
                pass
        for args in ({"key": ""}, {"request_hash": "h"}):
            with pytest.raises(ValueError), unit.write({"rag"}, **args):
                pass


def test_verify_checks_new_pin_before_vector_readiness(server, monkeypatch):
    spaces = [Space("store", table, "main", "model", 2) for table in ("embeddings", "entity_embeddings")]
    calls = []

    def ready(reader, space, pin, deadline):
        assert not server.pools[0].busy and pin is PIN and deadline > monotonic()
        calls.append(space)
        if space == spaces[1]:
            raise ProjectionPending("队列")

    monkeypatch.setattr(HeavyVectorIndex, "ready", ready)
    with open_factory(server.settings, server.root) as unit:
        server.dbs.clear()
        with pytest.raises(ProjectionPending, match="队列"):
            unit.verify(PIN, spaces)
        assert calls == spaces and len(server.dbs) == 1 and server.dbs[0].instant == AT
        with pytest.raises(RevisionChanged):
            unit.verify(replace(PIN, rev=replace(REV, vector=0)), spaces)
        with pytest.raises(RevisionChanged):
            unit.verify(replace(PIN, boundary=Boundary()), spaces)
        with pytest.raises(ProjectionPending):
            unit.verify(replace(PIN, projections={}), spaces)
        assert calls == spaces


def test_verify_propagates_late_revision_change(server, monkeypatch):
    changed = replace(REV, vector=REV.vector + 1)

    def ready(reader, space, pin, deadline):
        raise RevisionChanged(pin.rev, changed)

    monkeypatch.setattr(HeavyVectorIndex, "ready", ready)
    with open_factory(server.settings, server.root) as unit:
        unit.verify(PIN)
        with pytest.raises(RevisionChanged) as error:
            unit.verify(PIN, [Space("store", "embeddings", "main", "model", 2)])
        assert error.value.expected == REV and error.value.current == changed


def test_manifest_alone_keeps_heavy_writable(server):
    root = server.root
    root.mkdir()
    (root / "manifest.json").write_text("{}", encoding="utf-8")
    with open_factory(server.settings, root) as unit:
        assert isinstance(unit, HeavyFactory) and not unit.read_only
        with unit.write({"sources"}) as tx:
            tx.sources.put_scans([Scan(source_id="saved")])
            unit.publish()
    assert server.rows == ["saved"] and server.closed == ["client", "pool"]


def test_direct_heavy_open_does_not_infer_portable(server):
    with HeavyFactory.open(server.settings, server.root / STORAGE_DIRECTORY_NAME) as unit:
        assert not unit.read_only


def test_read_only_guards_all_writes(server):
    root = server.root
    with open_factory(server.settings, root, read_only=True, external_dir=root / "docs") as unit:
        assert isinstance(unit, HeavyFactory)
        assert unit.read_only and unit.initialized() and unit.cache._ranks.read_only
        with unit.snapshot() as view:
            assert view.pin.rev == REV
        with pytest.raises(StorageError), unit.write({"graph"}):
            pass
        with pytest.raises(StorageError):
            unit.initialize()
        with pytest.raises(StorageError):
            unit.files.stage("a.md", b"x")
        with pytest.raises(StorageError):
            unit.cache.clear()
        with pytest.raises(StorageError):
            unit.maintenance.refresh_meta(frozenset({"graph"}))
        with pytest.raises(StorageError, match="只读"):
            unit.vectors.replay_one(monotonic() + 1)
        assert not (root / "docs").exists()


def test_close_and_exception_cleanup(server):
    with pytest.raises(ValueError, match="取消"), open_factory(server.settings, server.root) as unit:
        assert unit.files and unit.cache and unit.maintenance and unit.vectors
        raise ValueError("取消")
    unit.close()
    assert server.closed == ["client", "pool"]
    with open_factory(server.settings, server.root) as unit:
        unit.close()
        unit.close()
        assert server.closed == ["client", "pool"] * 2
    for name in ("read_only", "files", "cache", "maintenance", "vectors"):
        with pytest.raises(StorageError, match="关闭"):
            getattr(unit, name)
    for call in (unit.initialized, unit.initialize, unit.revisions, unit.publish, lambda: unit.verify(PIN)):
        with pytest.raises(StorageError, match="关闭"):
            call()
    with pytest.raises(StorageError, match="关闭"), unit.snapshot():
        pass
    with pytest.raises(StorageError, match="关闭"), unit.write({"rag"}):
        pass
    assert server.closed == ["client", "pool"] * 2


def test_client_close_error_still_releases_pool(server):
    server.fail_close = True
    with pytest.raises(RuntimeError, match="关闭失败"), open_factory(server.settings, server.root) as unit:
        pass
    unit.close()
    assert server.closed == ["client", "pool"]
