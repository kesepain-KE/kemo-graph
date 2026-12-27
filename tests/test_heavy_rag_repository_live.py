"""只允许显式 opt-in 的本机 PG18 scratch；不连接 Qdrant，不输出连接配置。"""
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from math import fsum
import os
import struct
from uuid import uuid4

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
import pytest

from core.settings import AppConfig
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Chunk, Embedding, EvidenceFilter, Link, ProjectionPending, RevisionChanged, Space, StorageError,
)
from core.storage.heavy_repository import HeavyRagUnitOfWork
from core.storage.heavy_repository.common import connection

START = "2026-01-01T00:00:00.000000Z"
END = "2026-01-02T00:00:00.000000Z"


def _authorized():
    if os.getenv("KG_TEST_LIVE") != "1":
        return False
    try:
        target = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"])
    except (KeyError, ValueError, psycopg.Error):
        return False
    return target == dict(host="127.0.0.1", port="55433", dbname="kemo_graph_test", user="kemo_test")


pytestmark = pytest.mark.skipif(not _authorized(), reason="仅显式授权的本机 PG18 scratch")


@pytest.fixture
def live(tmp_path):
    settings = AppConfig(storage=dict(backend="postgresql", pool_size=2, timeout_seconds=10),
                         models=dict(embedding="synthetic", embedding_dimensions=4096))
    with HeavyRagUnitOfWork.open(settings, tmp_path / uuid4().hex) as unit:
        with connection(unit._context) as db:
            assert 180000 <= db.info.server_version < 190000
            assert db.execute("""SELECT current_database()='kemo_graph_test'
                              AND current_user='kemo_test' AS allowed""").fetchone()["allowed"]
        assert not unit.initialized()
        unit.initialize()
        assert unit.initialized()
        with connection(unit._context, write=True) as db:
            db.execute("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash,
                rag_status,rag_hash,source_updated_at,origin_modified_at)
                VALUES ('a','a','a','a','h','ready','h','invalid',%s),
                       ('b','b','b','b','h','ready','h',%s,%s),
                       ('u','u','u','u','h','ready','h','2026-01-01T00:00:00',NULL)""",
                       (START, END, START))
            db.execute("INSERT INTO graph_origins(source_id) VALUES ('a')")
            db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('n','n','摘要'),('m','m','摘要')")
            db.execute("INSERT INTO groups(group_id,summary) VALUES ('g','摘要'),('j','摘要')")
            db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('n','a','h')")
            db.execute("""INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,content_hash,
                       recorded_basis,valid_from,valid_until) VALUES ('node','n','a','n','h','binding',%s,%s)""",
                       (START, END))
        yield unit


def chunk(key, source="a", **kw):
    return replace(Chunk(chunk_id=key, source_id=source, content="Ä AbC_% 图😀", content_hash="h",
                         section_id="s"), **kw)


def test_pg18_parent_evidence_time_window_and_weak_paths(live):
    parent = chunk("p", chunk_index=1)
    child = chunk("c", section_id=None, parent_chunk_id="p")
    direct = Link(chunk_id="c", node_id="n", section_id="s", char_start=2, char_end=4,
                  evidence_text="图😀", weight=1, evidence_type="direct")
    with live.rag_write() as tx:
        tx.rag.put_chunks([child, parent, chunk("doc", section_id="t", chunk_index=3),
                           chunk("b", "b"), chunk("u", "u")])
        for bad in ("p", "b", "c", "absent"):
            with pytest.raises(ValueError):
                tx.rag.put_chunks([replace(parent, parent_chunk_id=bad)])
        assert tx.rag.bind([direct]) == 1
        assert tx.rag.bind([direct]) == tx.rag.bind([replace(direct, weight=.5)], True) == 0
        assert tx.rag.bind([replace(direct, confidence=.8)]) == 1
        tx.publish()
    with live.rag_snapshot(at=START) as tx:
        assert list(tx.rag.children(["p"], batch=1)) == [child]
        assert tx.rag.anchors(["c", "p", "doc"], ["n"]) == {"c": 1, "p": .5}
        assert [(b.chunk_id, b.weight) for b in tx.rag.all_anchors(["n"], 1)] == [
            ("c", 1), ("doc", .1), ("p", .5)]
        window = EvidenceFilter(since=datetime.fromisoformat(START), until=datetime.fromisoformat(END))
        hits = tx.rag.lexical("abc_%", 3, evidence=window)
        assert [(r.chunk_id, r.time_basis, r.source_time) for r in hits] == [
            ("c", "origin_modified_at", window.since), ("u", "unknown", None)]
        assert tx.rag.lexical("图", 1, 1, evidence=window) == hits[1:]
        assert tx.rag.lexical("图", 3, evidence=replace(window, include_unknown=False)) == hits[:1]
        assert not tx.rag.lexical("ä", 8) and not tx.rag.lexical("a\0", 1)
        assert len(tx.rag.lexical("图", 8, source="a")) == 3
    with live.rag_snapshot(at=END) as tx:
        assert not tx.rag.anchors(["p", "c"], ["n"]) and not list(tx.rag.all_anchors(["n"]))
    with live.rag_write() as tx:
        assert tx.rag.remap("n", "m") == 1 and tx.rag.remap("n", "m") == 0
        assert tx.rag.links(["c"]) == [replace(direct, node_id="m", confidence=.8)]
        tx.rag.put_chunks([replace(child, section_id="changed")])
        assert not tx.rag.links(["c"])
        tx.publish()


def _point(owner, scale, aux):
    vector = tuple(scale * ((i % 11) - 5) / 8 for i in range(4096))
    summary = " 摘要 " if aux else None
    return Embedding(owner=owner, vector=vector, summary=summary,
                     summary_hash=sha256(summary.encode()).hexdigest() if aux else None)


def _events(tx, kind):
    return [tuple(r.values()) for r in tx.rag._tx.all("""
        SELECT point_id,generation,delivered,deleted FROM vector_outbox
        WHERE kind=%s ORDER BY point_id""", (kind,))]


def test_pg18_three_kinds_4096_exact_blob_and_trigger_generations(live):
    spaces = [Space(live.revisions().store, t, "space", "synthetic", 4096) for t in VECTOR_KEYS]
    owners = [("c", "p"), ("n", "m"), ("g", "j")]
    with live.rag_write() as tx:
        tx.rag.put_chunks([chunk("c"), chunk("p", "b")])
        for space, keys in zip(spaces, owners, strict=True):
            points = [_point(k, i, space.table != "embeddings") for i, k in enumerate(keys, 1)]
            assert tx.rag.replace(space, [], points).added == (1, 2)
            assert not tx.rag.replace(space, [1, 2], points).added
            assert _events(tx, space.table) == [(1, 1, 0, False), (2, 1, 0, False)]
        tx.publish()
    query = _point("q", 3, False).vector
    with live.rag_snapshot() as tx:
        assert tx.pin.projections == dict.fromkeys(VECTOR_KEYS, 1)
        assert [(s.space, s.live, s.pending) for s in tx.rag.spaces()] == [(s, 2, True) for s in spaces]
        for space, keys in zip(spaces, owners, strict=True):
            metas = tx.rag.metadata(space, [2, 1])
            assert [(m.owner, m.generation) for m in metas] == [(keys[1], 1), (keys[0], 1)]
            scores = {}
            for blob in tx.rag.vector_page(space):
                vector = struct.unpack("<4096f", blob.vector_blob)
                expected = _point("ref", blob.vector_id, False).vector
                scores[blob.vector_id] = fsum(x * y for x, y in zip(vector, query, strict=True))
                assert vector == expected
                assert scores[blob.vector_id] == fsum(x * y for x, y in zip(expected, query, strict=True))
            assert scores[2] > scores[1] > 1
            assert [b.vector_id for b in tx.rag.vector_page(space, after=1)] == [2]
        assert [m.owner for m in tx.rag.owners("embeddings", ["c", "p"]) if m.source_id == "a"] == ["c"]
    with live.rag_write() as tx:
        delta = tx.rag.replace(spaces[0], [], [_point("c", 3, False)])
        assert delta.removed == (1,) and delta.added == (3,)
        assert tx.rag.remove_chunks("a", ["c", "p"]).removed == (3,)
        assert tx.rag.remove_owners("entity_embeddings", ["n"]).removed == (1,)
        assert tx.rag.remove_owners("community_embeddings", ["j"]).removed == (2,)
        tx.publish()
    with live.rag_snapshot() as tx:
        assert _events(tx, "embeddings") == [(1, 2, 0, True), (2, 1, 0, False), (3, 2, 0, True)]
        assert _events(tx, "entity_embeddings") == [(1, 2, 0, True), (2, 1, 0, False)]
        assert _events(tx, "community_embeddings") == [(1, 1, 0, False), (2, 2, 0, True)]


def test_pg18_mixed_space_and_rollback(live):
    space = Space(live.revisions().store, "embeddings", "space", "synthetic", 4096)
    with live.rag_write() as tx:
        tx.rag.put_chunks([chunk("c"), chunk("p")])
        tx.rag.replace(space, [], [_point("c", 1, False), _point("p", 2, False)])
        tx._session.run("UPDATE embeddings SET vector_space_id='drift' WHERE chunk_id='c'")
        with pytest.raises(StorageError):
            tx.rag.spaces()
        with pytest.raises(StorageError):
            tx.rag.metadata(space, [1])
        tx._session.run("UPDATE vector_space_state SET state='blocked'")
        with pytest.raises(ProjectionPending):
            tx.rag.replace(space, [], [])
    with live.rag_snapshot() as snap:
        assert not snap.rag.spaces() and not _events(snap, "embeddings")


def test_pg18_locks_rr_snapshot_and_pool_release(live):
    ctx = live._context
    before = live.revisions()
    lock = "SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS acquired"
    with live.rag_write(expected=before) as tx:
        with connection(ctx, write=True) as other:
            assert not other.execute(lock, (ctx.schema,)).fetchone()["acquired"]
            assert not other.execute("SELECT store FROM kg_revision FOR UPDATE SKIP LOCKED").fetchone()
        tx.rag.put_chunks([chunk("c"), chunk("p")])
        tx.publish()
    with pytest.raises(RevisionChanged), live.rag_write(expected=before):
        pytest.fail("stale revision")
    with live.rag_snapshot() as snap:
        assert snap.rag._tx.one("SHOW transaction_isolation")["transaction_isolation"] == "repeatable read"
        rows = snap.rag.by_source("a", batch=1)
        assert next(rows).chunk_id == "c"
        with live.rag_write() as tx:
            tx.rag.remove_chunks("a")
            tx.publish()
        assert len(snap.rag.chunks(["c", "p"])) == 2
    with pytest.raises(StorageError):
        next(rows)
    with ctx.pool.connection(timeout=2) as first, ctx.pool.connection(timeout=2) as second:
        assert all(db.info.transaction_status == TransactionStatus.IDLE for db in (first, second))
    with connection(ctx, write=True) as other:
        assert other.execute(lock, (ctx.schema,)).fetchone()["acquired"]
        assert other.execute("SELECT store FROM kg_revision FOR UPDATE NOWAIT").fetchone()
