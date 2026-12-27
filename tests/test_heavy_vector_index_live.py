"""仅显式授权的 PG18 + Qdrant 1.21 scratch。每例独立 schema 和物理集合，保留现场。"""
from dataclasses import asdict, replace
from hashlib import sha256
from math import fsum
from multiprocessing import get_context
import os
from time import monotonic
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
import pytest
from qdrant_client import QdrantClient, models as m

from core.settings import AppConfig
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Chunk, Embedding, Payload, ProjectionPending, Space, StorageError, Ticket,
)
from core.storage.heavy_repository import HeavyRagUnitOfWork
from core.storage.heavy_repository.common import Session, connection
from core.storage.heavy_repository.vector import HeavyVectorIndex
from core.storage.heavy_repository.vector_worker import RPC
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


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要授权的 PG18/Qdrant 隔离 scratch")


def _settings():
    return AppConfig(storage=dict(backend="postgresql", pool_size=1, timeout_seconds=10),
                     models=dict(embedding="synthetic", embedding_dimensions=4096))


def _end():
    return monotonic() + 10


def _pin(unit):
    with unit.rag_snapshot() as tx:
        return tx.pin


def _space(unit, table="embeddings"):
    return Space(unit.revisions().store, table, "test", "synthetic", 4096)


def _vector(scale):
    return [scale * ((i % 5) - 2) / 8 for i in range(4096)]


def _add(unit, space, owners):
    summary = None if space.table == "embeddings" else "摘要"
    rows = [Embedding(owner=owner, vector=_vector(n), summary=summary,
                      summary_hash=sha256(summary.encode()).hexdigest() if summary else None)
            for n, owner in enumerate(owners, 1)]
    with unit.rag_write() as tx:
        if not summary:
            tx.rag.put_chunks([Chunk(chunk_id=owner, source_id="a", content=owner, content_hash="h")
                               for owner in owners])
        added = tx.rag.replace(space, [], rows).added
        tx.publish()
    return added


@pytest.fixture
def live(tmp_path):
    root = tmp_path / uuid4().hex
    with HeavyRagUnitOfWork.open(_settings(), root) as unit:
        with connection(unit._context) as db:
            assert 180000 <= db.info.server_version < 190000
            assert db.execute("""SELECT current_database()='kemo_graph_test'
                              AND current_user='kemo_test' AS allowed""").fetchone()["allowed"]
        assert not unit.initialized()
        unit.initialize()
        with connection(unit._context, write=True) as db:
            db.execute("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash)
                       VALUES ('a','a','a','a','h')""")
            db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('n','n','摘要'),('m','m','摘要')")
            db.execute("INSERT INTO groups(group_id,summary) VALUES ('g','摘要'),('j','摘要')")
        client = QdrantClient(url=os.environ["KEMO_GRAPH_QDRANT_URL"], timeout=10,
                              check_compatibility=False, trust_env=False)
        try:
            assert client.info().version == "1.21.0"
            yield unit, client, HeavyVectorIndex(unit._context, client), root
            with unit._context.pool.connection(timeout=2) as db:
                assert db.info.transaction_status == TransactionStatus.IDLE
        finally:
            client.close()


def _create(client, space, name=None):
    assert not client.collection_exists(name or space.collection)
    QdrantIndex(client).ensure(space, create=True, collection=name)


def _row(unit, sql):
    with connection(unit._context) as db:
        return db.execute(sql).fetchone()


def test_three_kinds_dot_exact_strong_and_tombstones(live, monkeypatch):
    unit, client, index, _ = live
    writes = []
    original = client.upsert

    def verify_unlocked(name, points, **kwargs):
        assert kwargs["wait"] and kwargs["ordering"] == m.WriteOrdering.STRONG
        # 池上限为 1；若仍持有 PG 连接或 outbox 锁，这里会失败。
        with connection(unit._context, write=True, deadline=monotonic() + 2) as db:
            assert db.execute("SELECT 1 FROM vector_outbox FOR UPDATE NOWAIT").fetchall()
            assert db.execute("""SELECT 1 FROM vector_dispatch WHERE state='claimed'
                               FOR UPDATE NOWAIT""").fetchone()
        writes.append(name)
        return original(name, points, **kwargs)

    monkeypatch.setattr(client, "upsert", verify_unlocked)
    for table, owners in zip(VECTOR_KEYS, (("c", "p"), ("n", "m"), ("g", "j")), strict=True):
        space = _space(unit, table)
        index.ready(space, _pin(unit), _end())
        assert _add(unit, space, owners) == (1, 2)
        _create(client, space)
        pin = _pin(unit)
        with pytest.raises(ProjectionPending):
            index.ready(space, pin, _end())
        source = "a" if table == "embeddings" else None
        data = Payload(owner=owners[0], source_id=source, generation=1)
        index.upsert(Ticket(space=space, id=1, generation=1, epoch=1, deleted=False, attempt=uuid4().hex),
                     _vector(1), data, _end())
        assert index.replay_one(_end(), space)
        assert not index.replay_one(_end(), space)
        index.ready(space, pin, _end())
        assert index.get(space, 1, pin, _end()) == data
        queries = [_vector(3), _vector(-1)]
        results = index.search(space, queries, 3, {}, pin, _end())
        for q, hits in zip(queries, results, strict=True):
            scores = {i: fsum(x * y for x, y in zip(q, _vector(i), strict=True)) for i in (1, 2)}
            assert [h.id for h in hits] == sorted(scores, key=scores.get, reverse=True)
            for hit in hits:
                assert hit.score == pytest.approx(scores[hit.id], rel=1e-5)
                assert hit.payload.owner == owners[hit.id - 1]
        assert index.search(space, queries[:1], 1, {"owner": owners[0]}, pin, _end())[0][0].id == 1
        assert index.reconcile(space, 0, 1).next == "1"
        assert index.reconcile(space, 1, 1).ok
        with unit.rag_write() as tx:
            assert tx.rag.replace(space, [1], []).removed == (1,)
            tx.publish()
        index.delete(Ticket(space=space, id=1, generation=2, deleted=True, epoch=1, attempt=uuid4().hex), _end())
        assert index.get(space, 1, _pin(unit), _end()) is None
        assert not index.compact(space, force=True).errors
    assert len(writes) == 6
    assert _row(unit, """SELECT count(*) AS n FROM vector_outbox
                     WHERE deleted AND generation=2 AND delivered=2""")["n"] == 3


def _crash(root, space, after_claim):
    if not _authorized():
        raise RuntimeError("scratch 未授权")
    with HeavyRagUnitOfWork.open(_settings(), root) as unit:
        if after_claim:
            assert HeavyVectorIndex(unit._context, None)._claim(_end(), space)
        else:
            assert _add(unit, space, ["c"]) == (1,)
        os._exit(17)


@pytest.mark.parametrize("after_claim", [False, True])
def test_process_interrupt_after_commit_or_persistent_claim(live, after_claim):
    unit, client, index, root = live
    space = _space(unit)
    _create(client, space)
    if after_claim:
        _add(unit, space, ["c"])
    child = get_context("spawn").Process(target=_crash, args=(root, space, after_claim))
    child.start()
    try:
        child.join(timeout=30)
        assert child.exitcode == 17
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=5)
        child.close()
    if after_claim:
        assert not index.replay_one(_end())
        assert _row(unit, "SELECT state FROM vector_dispatch")["state"] == "claimed"
        with pytest.raises(ProjectionPending):
            index.ready(space, _pin(unit), _end())
    else:
        assert index.replay_one(_end())
        assert index.get(space, 1, _pin(unit), _end()).owner == "c"
        assert index.reconcile(space, 0, 4).ok


def test_lost_ack_retire_and_late_old_upsert(live, monkeypatch):
    unit, client, index, _ = live
    space = _space(unit)
    _add(unit, space, ["c"])
    _create(client, space)
    original = client.upsert
    sent = []

    def lose_ack(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result.status == m.UpdateStatus.COMPLETED
        sent.append(args[0])
        raise TimeoutError("模拟已应用但 ACK 丢失")

    with monkeypatch.context() as patch:
        patch.setattr(client, "upsert", lose_ack)
        with pytest.raises(ProjectionPending):
            index.replay_one(_end())
    assert sent == [space.collection]
    assert _row(unit, "SELECT state,tries FROM vector_dispatch") == dict(state="blocked", tries=1)
    assert _row(unit, "SELECT delivered FROM vector_outbox")["delivered"] == 0
    assert QdrantIndex(client).get(space, 1)["owner"] == "c"
    with unit.rag_write() as tx:
        tx.rag.replace(space, [1], [])
        tx.publish()
    old_pin = _pin(unit)
    assert not index.replay_one(_end())
    with pytest.raises(ProjectionPending):
        index.ready(space, old_pin, _end())
    name = space.collection + "_epoch2"
    _create(client, space, name)
    with connection(unit._context, write=True) as db:
        db.execute("UPDATE vector_space_state SET state='retired' WHERE epoch=1")
        db.execute("""INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,
                   physical_collection,epoch,state)
                   SELECT store,kind,space_id,model,dimensions,%s,2,'active'
                   FROM vector_space_state WHERE epoch=1""", (name,))
    assert index.replay_one(_end(), space)
    QdrantIndex(client).upsert(space, 1, _vector(1), asdict(Payload(owner="late", source_id="a", generation=1)),
                                collection=space.collection)
    with pytest.raises(ProjectionPending):
        index.ready(space, old_pin, _end())
    pin = _pin(unit)
    assert QdrantIndex(client).get(space, 1)["owner"] == "late"
    assert index.get(space, 1, pin, _end()) is None
    assert not index.search(space, [_vector(1)], 1, {}, pin, _end())[0]
    assert index.reconcile(space, 0, 2).ok


@pytest.mark.parametrize("mode", ["replay", "upsert", "delete"])
def test_confirmation_rollback_and_due_replay(live, monkeypatch, mode):
    unit, client, index, _ = live
    space = _space(unit)
    _add(unit, space, ["c"])
    _create(client, space)
    deleted = mode == "delete"
    if deleted:
        assert index.replay_one(_end(), space)
        with unit.rag_write() as tx:
            tx.rag.replace(space, [1], [])
            tx.publish()
    ticket = Ticket(space=space, id=1, epoch=1, generation=2 if deleted else 1,
                    deleted=deleted, attempt=uuid4().hex)
    data = Payload(owner="c", generation=1, source_id="a")

    def dispatch():
        if mode == "replay":
            assert index.replay_one(_end())
        elif deleted:
            index.delete(ticket, _end())
        else:
            index.upsert(ticket, _vector(1), data, _end())

    run = Session.run

    def fail(tx, sql, params=()):
        count = run(tx, sql, params)
        if "UPDATE vector_outbox SET delivered" in sql:
            raise StorageError("确认事务回滚")
        return count

    with monkeypatch.context() as patch:
        patch.setattr(Session, "run", fail)
        with pytest.raises(StorageError, match="确认事务回滚"):
            dispatch()
    assert _row(unit, "SELECT delivered FROM vector_outbox")["delivered"] == ticket.generation - 1
    assert _row(unit, """SELECT state,tries FROM vector_dispatch WHERE finished_at IS NULL""") == dict(
        state="retry", tries=1)
    assert not index.replay_one(_end())
    if mode != "replay":
        with pytest.raises(ProjectionPending):
            dispatch()
    with connection(unit._context, write=True) as db:
        db.execute("UPDATE vector_dispatch SET next_at=CURRENT_TIMESTAMP WHERE state='retry'")
    dispatch()
    with connection(unit._context) as db:
        rows = db.execute("""SELECT attempt,state,tries FROM vector_dispatch
                           WHERE generation=%s ORDER BY tries""", (ticket.generation,)).fetchall()
    if mode == "replay":
        assert [(r["state"], r["tries"]) for r in rows] == [("cancelled", 1), ("done", 2)]
    else:
        assert rows == [dict(attempt=ticket.attempt, state="done", tries=2)]
    assert _row(unit, "SELECT delivered FROM vector_outbox")["delivered"] == ticket.generation
    assert client.count(space.collection, exact=True).count == (0 if deleted else 1)
    assert index.reconcile(space, 0, 1).ok


def _receipt_rows(unit):
    with connection(unit._context) as db:
        return db.execute("""SELECT o.generation,o.delivered,o.deleted,d.attempt,d.state,d.tries,
                          o.xmin::text AS outbox_version,d.xmin::text AS dispatch_version
                          FROM vector_outbox o JOIN vector_dispatch d
                          USING(kind,space_id,model,dimensions,point_id,generation,deleted)""").fetchall()


def test_same_ticket_receipts_are_read_only_and_reject_old_generation(live, monkeypatch):
    unit, client, index, _ = live
    space = _space(unit)
    _add(unit, space, ["c"])
    _create(client, space)
    ticket = Ticket(space=space, id=1, generation=1, deleted=False, epoch=1, attempt=uuid4().hex)
    data = Payload(owner="c", source_id="a", generation=1)
    calls = []
    call = RPC._call

    def observe(rpc, method, *args, **kwargs):
        calls.append(method)
        return call(rpc, method, *args, **kwargs)

    monkeypatch.setattr(RPC, "_call", observe)
    index.upsert(ticket, _vector(1), data, _end())
    assert calls.count("upsert") == 1
    before = _receipt_rows(unit)
    assert len(before) == 1 and before[0]["delivered"] == 1
    calls.clear()
    index.upsert(ticket, _vector(1), data, _end())
    with pytest.raises(ValueError, match="权威向量"):
        index.upsert(ticket, _vector(1), replace(data, owner="wrong"), _end())
    with pytest.raises(ValueError, match="权威向量"):
        index.upsert(ticket, _vector(2), data, _end())
    for stale in (replace(ticket, attempt=uuid4().hex), replace(ticket, epoch=2)):
        with pytest.raises(ProjectionPending):
            index.upsert(stale, _vector(1), data, _end())
    assert not calls and _receipt_rows(unit) == before
    with unit.rag_write() as tx:
        assert tx.rag.replace(space, [1], []).removed == (1,)
        tx.publish()
    with pytest.raises(ProjectionPending):
        index.upsert(ticket, _vector(1), data, _end())
    assert not calls
    assert _row(unit, "SELECT generation,delivered,deleted FROM vector_outbox") == dict(
        generation=2, delivered=1, deleted=True)
    tombstone = replace(ticket, generation=2, deleted=True, attempt=uuid4().hex)
    index.delete(tombstone, _end())
    assert calls.count("delete") == 1
    before = _receipt_rows(unit)
    assert len(before) == 1 and before[0]["delivered"] == 2
    calls.clear()
    index.delete(tombstone, _end())
    with pytest.raises(ProjectionPending):
        index.upsert(ticket, _vector(1), data, _end())
    assert not calls and _receipt_rows(unit) == before
    assert client.count(space.collection, exact=True).count == 0
