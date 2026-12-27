"""只供主集成显式授权的隔离 PG18 + Qdrant；不删除 schema、集合或失败现场。"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from threading import Event
from time import monotonic
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
import pytest
from qdrant_client import QdrantClient

from core.settings import AppConfig
from core.storage.contracts.repository import Chunk, Embedding, Plan, Space, StorageError
from core.storage.heavy_repository import HeavyRagUnitOfWork
from core.storage.heavy_repository.common import connection, revisions
from core.storage.heavy_repository.maintenance import HeavyMaintenancePort
from core.storage.heavy_repository.maintenance_receipts import context_for
from core.storage.heavy_repository.vector import HeavyVectorIndex
from core.storage.qdrant import QdrantIndex


def _authorized():
    if os.getenv("KG_TEST_LIVE") != "1":
        return False
    try:
        dsn = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"])
    except (KeyError, ValueError, psycopg.Error):
        return False
    return (dsn == dict(host="127.0.0.1", port="55433", dbname="kemo_graph_test", user="kemo_test")
            and os.getenv("KEMO_GRAPH_QDRANT_URL") in ("http://172.31.242.173:56335", "http://172.31.242.173:56335/")
            and not os.getenv("KEMO_GRAPH_QDRANT_API_KEY"))


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


@pytest.fixture
def live(tmp_path):
    root = tmp_path / uuid4().hex
    (root / "content").mkdir(parents=True)
    (root / "content" / "a.md").write_bytes(b"a")
    settings = AppConfig(storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30),
                         models=dict(embedding="synthetic", embedding_dimensions=4096))
    with HeavyRagUnitOfWork.open(settings, root) as unit:
        ctx = unit._context
        with connection(ctx) as db:
            assert 180000 <= db.info.server_version < 190000
            assert db.execute("""SELECT current_database()='kemo_graph_test'
                AND current_user='kemo_test' AS allowed""").fetchone()["allowed"]
        assert not unit.initialized()
        client = QdrantClient(url=os.environ["KEMO_GRAPH_QDRANT_URL"], timeout=10,
                              check_compatibility=False, trust_env=False)
        try:
            assert client.info().version == "1.21.0"
            unit.initialize()
            yield unit, HeavyMaintenancePort(ctx, client, root), client, root
            with ctx.pool.connection(timeout=2) as db:
                assert db.info.transaction_status == TransactionStatus.IDLE
        finally:
            client.close()


def _seed(unit, client):
    with connection(unit._context, write=True) as db:
        db.execute("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash)
            VALUES ('a','a','a.md','a','h')""")
        db.execute("INSERT INTO graph_origins VALUES ('a'),('manual')")
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('n','n','摘要')")
        db.execute("INSERT INTO node_order VALUES ('n',1)")
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('n','manual','x')")
        db.execute("INSERT INTO node_terms_pending VALUES ('n')")
        db.execute("""INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,content_hash,recorded_basis)
            VALUES ('node','n','manual','n','x','binding')""")
        db.execute("UPDATE fact_versions SET status='disputed'")
    space = Space(unit.revisions().store, "embeddings", "test", "synthetic", 4096)
    assert not client.collection_exists(space.collection)
    QdrantIndex(client).ensure(space, create=True)
    with unit.rag_write() as tx:
        tx.rag.put_chunks([Chunk(chunk_id=k, source_id="a", content=k, content_hash="h") for k in ("c", "d")])
        assert tx.rag.replace(space, [], [Embedding(owner=k, vector=[0.25]*4096)
                                          for k in ("c", "d")]).added == (1, 2)
        tx.publish()
    index = HeavyVectorIndex(unit._context, client)
    assert index.replay_one(monotonic()+10, space)
    assert index.replay_one(monotonic()+10, space)
    with unit.rag_write() as tx:
        tx.rag.remove_chunks("a", ("d",))
        tx.publish()
    return space


def _assert_new(ctx, client, old):
    with connection(ctx) as db:
        rev = revisions(db)
        assert rev.store != old.store
        row = db.execute("SELECT * FROM vector_space_state WHERE state='active'").fetchone()
        assert row["store"] == rev.store and row["epoch"] > 1
        assert row["physical_collection"] != old.collection
        assert db.execute("""SELECT count(*) AS n FROM vector_outbox
            WHERE deleted AND delivered=generation AND point_id=2""").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM shadow_progress").fetchone()["n"] == 24
        assert db.execute("SELECT count(*) AS n FROM fact_status_events").fetchone()["n"] == 1
        assert db.execute("SELECT count(*) AS n FROM fact_versions").fetchone()["n"] == 1
    assert [p.id for p in client.retrieve(row["physical_collection"], [1, 2])] == [1]
    page = HeavyVectorIndex(ctx, client).reconcile(replace(old, store=rev.store), 0, 1)
    assert page.ok and page.next is None and page.counts.values["checked"] == 1
    return rev


def test_backup_pending_restore_new_epoch_and_identity(live):
    unit, port, client, root = live
    space = _seed(unit, client)
    with unit.rag_snapshot() as tx:
        pin = tx.pin
    backup = port.backup(str(root.with_name(uuid4().hex)), pin)
    assert backup.report.counts.values["pending"] == 1
    target = root.with_name(uuid4().hex)
    receipt = port.restore(backup, str(target))
    ctx = context_for(unit._context, target)
    assert _assert_new(ctx, client, space) == receipt.rev
    assert unit.revisions() == pin.rev
    assert (target / "content" / "a.md").read_bytes() == b"a"
    with connection(ctx, write=True) as db:
        for table, column, expected in (("embeddings", "vector_id", 3), ("entity_embeddings", "vector_id", 1),
                                        ("community_embeddings", "vector_id", 1), ("fact_versions", "fact_id", 2),
                                        ("fact_status_events", "event_id", 2)):
            assert db.execute("SELECT nextval(pg_get_serial_sequence(%s,%s)) AS n",
                              (table, column)).fetchone()["n"] == expected


def test_v3_shadow_activate_replay_and_ledger(live):
    unit, port, client, root = live
    space = _seed(unit, client)
    assert port.repair("vectors", ("embeddings",), 1).counts.values["replayed"] == 1
    assert port.audit(()).ok
    assert port.run_period("weekly", "1", lambda key: {"key": key}) == {"key": "weekly:1"}
    target = root.with_name(uuid4().hex)
    rev = unit.revisions()
    spec = Plan(kind="shadow", target=str(target), expected=rev, batch=1, options={})
    receipt = port.shadow(spec)
    assert port.activate(receipt, rev) == _assert_new(unit._context, client, space)
    assert port.run_period("weekly", "1", lambda key: pytest.fail("重复动作")) == {"key": "weekly:1"}
    state = json.loads((port._ops / "switch.json").read_bytes())
    assert state["phase"] == "done"
    with connection(replace(unit._context, schema=state["backup"])) as db:
        assert revisions(db) == rev
    assert client.collection_exists(space.collection)


def test_period_store_lock_pool_release_and_crash_fence(live):
    unit, port, client, root = live
    other = HeavyMaintenancePort(unit._context, client, root)
    started, release = Event(), Event()

    def action(key, budget):
        with connection(unit._context, write=True, deadline=monotonic()+2) as db:
            assert db.execute("SELECT 1 FROM kg_revision FOR UPDATE NOWAIT").fetchone()
        started.set()
        assert release.wait(5)
        budget.check()
        return {"key": key}

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(port.run_period, "daily", "b", action)
        try:
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                other.run_period("daily", "c", lambda k: {}, deadline=monotonic()+0.2)
        finally:
            release.set()
        assert first.result() == {"key": "daily:b"}
    assert other.run_period("daily", "b", lambda k: pytest.fail("重复")) == {"key": "daily:b"}
    with pytest.raises(StorageError, match="未确认"):
        port.run_period("daily", "d", lambda k: 1/0)
    with pytest.raises(StorageError, match="副作用"):
        other.run_period("daily", "d", lambda k: pytest.fail("盲重放"))
