"""仅在 pytest 临时根验证 B0 Lite RAG。"""
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from hashlib import sha256
from inspect import signature
import sqlite3
import struct
from typing import get_protocol_members

import pytest

from core.settings import AppConfig
from core.storage.contracts.repository import (
    Chunk, Delta, Embedding, EvidenceFilter, Link, RagRepository, RevisionChanged, Space, StorageError,
)
from core.storage.lite_repository import LiteRagRepository, LiteRagUnitOfWork
from core.storage.paths import get_database_paths
from core.storage.connections import connect_graph


@pytest.fixture
def store(tmp_path):
    config = AppConfig(models={"embedding": "synthetic", "embedding_dimensions": 2})
    with LiteRagUnitOfWork.open(config, tmp_path) as unit:
        assert not unit.initialized()
        initial = unit.initialize()
        assert unit.initialized() and unit.initialize() == initial
        yield unit


def chunk(key, source="a", **kwargs):
    return replace(Chunk(chunk_id=key, source_id=source, content="知识图谱 AbC_%", content_hash="h",
                         section_id="s", source_ranges='[ [0, 2] ]'), **kwargs)


def direct(key, node="n", **kwargs):
    return replace(Link(chunk_id=key, node_id=node, section_id="s", char_start=1, char_end=3,
                        evidence_text="图谱", evidence_type="direct", weight=1.0), **kwargs)


def space(store):
    return Space(store.revisions().store, "embeddings", "S", "synthetic", 2)


def test_contract():
    methods = get_protocol_members(RagRepository)
    assert len(methods) == 19 and "remove_owners" in methods
    for name in methods:
        assert signature(getattr(LiteRagRepository, name)) == signature(getattr(RagRepository, name))


def test_transactions(store):
    before = store.revisions()
    with store.rag_write() as tx:
        tx.rag.put_chunks([chunk("x")])
    with pytest.raises(RuntimeError, match="取消"):
        with store.rag_write() as tx:
            tx.rag.put_chunks([chunk("x")])
            tx.publish()
            raise RuntimeError("取消")
    assert store.revisions() == before
    with store.rag_write(expected=before) as tx:
        tx.rag.put_chunks([chunk("x")])
        with pytest.raises(ValueError), tx.savepoint():
            tx.rag.put_chunks([chunk("y")])
            tx.publish()
            raise ValueError()
        assert tx.rag.counts().values["chunks"] == 1
        tx.publish()
    with pytest.raises(RevisionChanged), store.rag_write(expected=before):
        pass
    with pytest.raises(ValueError), store.rag_write(key="x", request_hash="x"):
        pass
    with store.rag_snapshot() as snap:
        stream = snap.rag.by_source("a")
        assert next(stream) == chunk("x")
    with pytest.raises(StorageError):
        next(stream)
    with pytest.raises(StorageError):
        tx.rag.bind([])


def test_chunks_and_links(store):
    parent = chunk("p", chunk_index=1)
    child = chunk("c", parent_chunk_id="p")
    other = chunk("b", "b")
    with store.rag_write() as tx:
        rag = tx.rag
        rag.put_chunks([child, parent, other])
        rag.put_chunks([child])
        with pytest.raises(ValueError):
            rag.put_chunks([replace(parent, content="冲突")])
        for bad in ("p", "c", "missing", "b"):
            with pytest.raises(ValueError):
                rag.put_chunks([replace(parent, parent_chunk_id=bad)])
        assert rag.bind([direct("p"), direct("c", "z"), direct("c"), direct("b")]) == 4
        assert rag.bind([direct("p", weight=0.1)], True) == rag.bind([direct("p")]) == 0
        assert rag.links(["p", "c", "p"]) == [direct("c"), direct("c", "z"), direct("p")]
        assert rag.links(["p", "c"], ["z"]) == [direct("c", "z")]
        assert not rag.links(["p"], []) and not rag.chunks([])
        assert rag.chunks(["p", *map(str, range(401)), "p", "c"]) == [parent, child]
        assert list(rag.children(["p", "b", "p"], batch=1)) == [child]
        assert list(rag.by_source("a", "h", 1)) == [child, parent]
        assert not list(rag.by_source("a", "other"))
        with pytest.raises(ValueError):
            rag.unlink()
        assert rag.unlink("a", ["n"], ["c", "b"]) == 1
        rag.put_chunks([replace(parent, section_id="s2")])
        assert rag.links(["p", "c", "b"]) == [direct("b"), direct("c", "z")]
        tx.publish()


def test_bind_updates_only_changed_links(store):
    original = direct("x")
    changed = replace(original, weight=.25)
    weak = Link(chunk_id="x", node_id="n", evidence_type="document", weight=.25)
    with store.rag_write() as tx:
        rag = tx.rag
        rag.put_chunks([chunk("x")])
        assert rag.bind([original], missing_only=True) == 1
        assert rag.bind([changed], missing_only=True) == 0
        assert rag.links(["x"]) == [original]
        assert rag.bind([changed], missing_only=False) == 1
        assert rag.links(["x"]) == [changed]
        assert rag.bind([changed]) == 0
        assert rag.bind([weak, weak]) == 1
        assert rag.links(["x"]) == [weak]
        assert rag.bind([replace(weak, confidence=.8)]) == 1
        assert rag.bind([weak]) == 1
        tx.publish()
    before = store.revisions()
    with store.rag_write() as tx:
        assert tx.rag.links(["x"]) == [weak]
        assert tx.rag.bind([weak]) == 0
        tx.publish()
    assert store.revisions() == before


def test_anchors_and_remap(store, tmp_path):
    with closing(connect_graph(get_database_paths(tmp_path))) as graph, graph:
        graph.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('n','词','摘要')")
        graph.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES('n','a','h')")
    with store.rag_write() as tx:
        rag = tx.rag
        rag.put_chunks([chunk("p"), chunk("cross", section_id=None), chunk("other", section_id="t"),
                        chunk("bad", content_hash="old"), chunk("weak", "b")])
        rag.bind([direct("cross"), direct("bad", evidence_text="短"), Link(chunk_id="weak", node_id="n"),
                  Link(chunk_id="weak", node_id="legacy")])
        ids = ["p", "bad", "other", "weak", *map(str, range(201)), "cross"]
        assert rag.anchors(ids, [*map(str, range(205)), "n"]) == {"cross": 1, "p": .5}
        assert not rag.anchors(ids, []) and not rag.anchors([], ["n"])
        assert "weak" not in {b.chunk_id for b in rag.all_anchors(["n"])}
        boosts = [(b.chunk_id, b.weight) for b in rag.all_anchors(["n", "n", "legacy"], batch=1)]
        assert boosts == [("cross", 1), ("other", .1), ("p", .5), ("weak", .1)]
        rag.bind([direct("p", "old"), direct("cross", "old", confidence=.8),
                  direct("bad", "old", evidence_text="图谱"), direct("weak", "old", weight=.05)])
        assert rag.anchors(["p"], ["n", *map(str, range(200)), "old"]) == {"p": 1}
        for target in ("old", "missing"):
            with pytest.raises(ValueError):
                rag.remap("old", target)
        assert rag.remap("old", "n") == 4
        assert rag.remap("old", "n") == 0
        assert rag.links(["p", "cross", "bad", "weak"], ["n", "old"]) == [
            direct("bad"), direct("cross", confidence=.8), direct("p"), Link(chunk_id="weak", node_id="n")]
        tx.publish()


def test_lexical(store, tmp_path):
    s = space(store)
    start, end = "2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"
    with closing(sqlite3.connect(tmp_path / "sources.db")) as db, db:
        for key, updated, modified in [("a", "bad", None), ("b", "bad", start), ("c", end, start),
                                       ("d", start, None), ("e", start, None), ("f", start, None)]:
            db.execute("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash,
                rag_status,rag_hash,source_updated_at,origin_modified_at,exists_status)
                VALUES(?1,?1,?1,?1,'h',?2,?3,?4,?5,?6)""",
                       (key, "pending" if key == "d" else "ready", "x" if key == "e" else "h",
                        updated, modified, "deleted" if key == "f" else "active"))
    with store.rag_write() as tx:
        tx.rag.put_chunks([chunk("a1", chunk_index=0), chunk("a2"), *(chunk(k, k) for k in "bcdef")])
        tx.rag.replace(s, [], [Embedding(owner=k, vector=[1, 2]) for k in ("b", "a1", "a2")])
        tx.publish()
    with store.rag_snapshot() as snap:
        rag = snap.rag
        trace = []
        rag._tx.db.set_trace_callback(trace.append)
        for term in ("知识图谱", "aBC", "_%", "谱"):
            assert [h.chunk_id for h in rag.lexical(term, 2)] == ["a2", "a1"]
        assert all(any(name + " MATCH" in q for q in trace)
                   for name in ("chunk_simple", "chunk_trigram", "chunk_short"))
        assert [(h.chunk_id, h.vector_id) for h in rag.lexical("图", 3, embedded=True)] == [
            ("a2", 3), ("a1", 2), ("b", 1)]
        assert [h.chunk_id for h in rag.lexical("图", 4, source="a")] == ["a2", "a1"]
        hits = rag.lexical("图", 8, evidence=EvidenceFilter())
        assert [(h.chunk_id, h.time_basis) for h in hits] == [
            ("a2", "unknown"), ("b", "origin_modified_at"), ("c", "source_updated_at")]
        assert hits[0].source_time is None
        window = EvidenceFilter(since=datetime.fromisoformat(start), until=datetime.fromisoformat(end))
        assert rag.lexical("图", 2, evidence=window) == hits[:2]
        assert rag.lexical("图", 1, 1, evidence=window) == hits[1:2]
        assert rag.lexical("图", 3, evidence=replace(window, include_unknown=False)) == hits[1:2]
        assert rag.lexical("图", 3, evidence=EvidenceFilter(include_unknown=False)) == hits[1:]
        with pytest.raises(ValueError):
            rag.lexical("图", 1, embedded=True, evidence=window)
    with closing(sqlite3.connect(get_database_paths(tmp_path).rag_db)) as db, db:
        db.execute("UPDATE chunks SET content='变更后' WHERE chunk_id='a1'")
    with store.rag_snapshot() as snap:
        assert snap.rag.lexical("更", 1)[0].chunk_id == "a1"


def test_vectors_and_cascade(store):
    s = space(store)
    items = [Embedding(owner=k, vector=[1, -2]) for k in ("x", "y")]
    with store.rag_write() as tx:
        rag = tx.rag
        rag.put_chunks([chunk("x"), chunk("y", "b")])
        rag.bind([direct("x")])
        assert rag.replace(s, [99], items) == Delta(added=(1, 2), removed=())
        assert rag.replace(s, [], items) == Delta(added=(), removed=())
        for vector in ([1], [1, float("nan")], [1, 1e40]):
            with pytest.raises(ValueError):
                rag.replace(s, [1], [Embedding(owner="x", vector=vector)])
        for wrong in (replace(s, model="other"), replace(s, store="other"), replace(s, space_id="other")):
            with pytest.raises(ValueError):
                rag.replace(wrong, [1], [])
        tx.publish()
    with store.rag_snapshot() as snap:
        trace = []
        rag = snap.rag
        rag._tx.db.set_trace_callback(trace.append)
        meta = rag.metadata(s, [2, 1, 2, 77])
        assert [(m.owner, m.source_id, m.generation) for m in meta] == [
            ("y", "b", snap.pin.rev.vector), ("x", "a", snap.pin.rev.vector)]
        assert rag.owners(s.table, ["y", "x", "x"]) == meta
        assert all("vector_blob" not in q.lower() and "select * from embeddings" not in q.lower() for q in trace)
        assert rag.vector_page(s, 1, 1)[0].vector_blob == struct.pack("<ff", 1, -2)
        assert rag.spaces()[0].live == 2 and rag.spaces()[0].pending
        assert rag.counts().values == dict(chunks=2, chunk_nodes=1, embeddings=2,
                                           entity_embeddings=0, community_embeddings=0)
    with store.rag_write() as tx:
        assert tx.rag.remove_chunks("a", ["x", "y"]) == Delta(added=(), removed=(1,))
        assert not tx.rag.links(["x"]) and not tx.rag.metadata(s, [1])
        assert not tx.rag.remove_chunks("a").removed
        assert tx.rag.remove_owners(s.table, ["y", "y"]).removed == (2,)
        assert tx.rag.counts().values["chunks"] == 1
        assert tx.rag.spaces()[0].live == 0
        tx.publish()


def test_portable(store, tmp_path, monkeypatch):
    s = space(store)
    with store.rag_write() as tx:
        tx.rag.put_chunks([chunk("x")])
        tx.rag.replace(s, [], [Embedding(owner="x", vector=[1, 2])])
        tx.publish()

    def hashes():
        return {p: sha256(p.read_bytes()).digest() for p in tmp_path.rglob("*") if p.is_file()}

    trace = []
    before = hashes()
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace.append)
        return db
    monkeypatch.setattr(sqlite3, "connect", traced)
    with LiteRagUnitOfWork.open(store._settings, tmp_path, True) as unit:
        with pytest.raises(StorageError):
            unit.initialize()
        with pytest.raises(StorageError), unit.rag_write():
            pass
        with unit.rag_snapshot() as snap:
            rag = snap.rag
            assert rag.lexical("知识图谱", 1)[0].chunk_id == "x"
            assert not rag.lexical("谱", 1, evidence=EvidenceFilter())
            assert rag.spaces()[0].pending and rag.metadata(s, [1])
            for action in (lambda: rag.put_chunks([]), lambda: rag.remove_chunks("a", []),
                           lambda: rag.bind([]), lambda: rag.unlink(nodes=[]), lambda: rag.remap("x", "y"),
                           lambda: rag.replace(s, [], []), lambda: rag.remove_owners(s.table, [])):
                with pytest.raises(StorageError):
                    action()
    assert hashes() == before
    assert not [q for q in trace if q.lstrip().upper().startswith(
        ("INSERT", "DELETE", "UPDATE", "CREATE", "ALTER", "DROP", "REPLACE", "ATTACH"))]
