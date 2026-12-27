"""三类向量的真实 FlatIP、SQLite 侧车与故障恢复。"""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from inspect import signature
import sqlite3
from time import monotonic
from typing import get_protocol_members
from unittest.mock import patch

import faiss
import numpy as np
import pytest

from core.rag import flat_delta, vector_repository
from core.rag.flat_file import digest
from core.rag.vector_repository import LiteVectorIndex, LiteVectorReader
from core.settings import AppConfig
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Chunk, Embedding, Payload, ProjectionPending, RevisionChanged, Space, StorageError, Ticket,
    VectorIndex, VectorReader,
)
from core.storage.lite_repository import LiteRagUnitOfWork
from core.storage.paths import get_database_paths


def deadline():
    return monotonic() + 15


def pin(unit):
    with unit.rag_snapshot() as snap:
        return snap.pin


def fingerprint(path):
    return digest(path), path.stat().st_mtime_ns


def setup_store(root, table="embeddings", dim=3):
    config = AppConfig(models={"embedding": "synthetic", "embedding_dimensions": dim},
                       vector_search={"flat_batch_size": 2})
    unit = LiteRagUnitOfWork(config, root)
    rev = unit.initialize()
    space = Space(rev.store, table, "S", "synthetic", dim)
    return unit, LiteVectorIndex(config, root), space


def item(space, key, first):
    args = {} if space.table == "embeddings" else dict(summary=key, summary_hash=sha256(key.encode()).hexdigest())
    return Embedding(owner=key, vector=[first, 2.] + [0.] * (space.dimensions - 2), **args)


def write(unit, space, keys):
    with unit.rag_write() as tx:
        if space.table == "embeddings":
            tx.rag.put_chunks([Chunk(chunk_id=k, source_id=k, content=k) for k in keys])
        result = tx.rag.replace(space, [], [item(space, k, v) for k, v in keys.items()])
        tx.publish()
    return result


def ticket(unit, space, point, deleted=False):
    with unit.rag_snapshot() as snap:
        generation = snap.rag._tx.one("SELECT revision FROM flat_outbox_v1 WHERE kind=? AND id=?",
                                      (space.table, point))[0]
        return Ticket(space=space, id=point, generation=generation, deleted=deleted,
                      epoch=snap.pin.projections[space.table], attempt="local")


def test_contract():
    for protocol, impl, n in ((VectorReader, LiteVectorReader, 3), (VectorIndex, LiteVectorIndex, 8)):
        names = get_protocol_members(protocol)
        assert len(names) == n
        for name in names:
            assert signature(getattr(impl, name)) == signature(getattr(protocol, name))


@pytest.mark.parametrize("table", VECTOR_KEYS)
def test_exact_filtered_delta_tombstones_and_compaction(tmp_path, table):
    unit, index, s = setup_store(tmp_path, table, 4096)
    q = [2., 1.] + [0.] * 4094
    manager = index._manager(table)
    assert index.search(s, [q], 1, {}, pin(unit), deadline()) == [[]]
    assert write(unit, s, {"a": 1, "b": 20, "c": -3}).added == (1, 2, 3)
    old = pin(unit)
    with pytest.raises(ProjectionPending):
        index.ready(s, old, deadline())
    assert not manager.index_path.exists()
    assert index.replay_one(deadline())
    assert not index.replay_one(deadline(), s)
    index.ready(s, old, deadline())
    with unit.rag_snapshot() as snap:
        state, = snap.rag.spaces()
        assert not state.pending and state.live == 3 and state.epoch == old.projections[table]
        trace = []
        snap.rag._tx.db.set_trace_callback(trace.append)
        rows = snap.rag.owners(table, ["b", "a", "b", "missing"])
        assert rows == snap.rag.metadata(s, [2, 1])
        assert not any("vector_blob" in sql.lower() for sql in trace)
        if table != "embeddings":
            assert rows[0].summary_hash == sha256(b"b").hexdigest()
    assert index.compact(s, force=True).ok
    with pytest.raises(ProjectionPending):
        index.get(s, 1, old, deadline())
    before = fingerprint(manager.index_path)
    assert faiss.read_index(str(manager.index_path)).ntotal == 3
    current = pin(unit)
    hits, = index.search(s, [q], 3, {}, current, deadline())
    assert [(h.id, h.score) for h in hits] == [(2, 42.), (1, 4.), (3, -4.)]
    filters = {"source_id" if table == "embeddings" else "owner": "a", "generation": current.rev.vector}
    with patch.object(vector_repository, "_block", wraps=vector_repository._block) as block:
        filtered, = index.search(s, [q], 1, filters, current, deadline())
        assert filtered == [hits[1]]
        assert sum(len(c.args[1]) for c in block.call_args_list) == 4 * s.dimensions
    assert index.get(s, 2, current, deadline()) == hits[0].payload
    with pytest.raises(ValueError):
        index.search(s, [q], 1, {"bad": 1}, current, deadline())
    with pytest.raises(ValueError):
        index.ready(replace(s, model="other"), current, deadline())
    with pytest.raises(StorageError):
        index.ready(s, current, monotonic() - 1)
    change = write(unit, s, {"b": -9})
    assert change.removed == (2,) and change.added == (4,)
    with pytest.raises(RevisionChanged):
        index.search(s, [q], 2, {}, current, deadline())
    current = pin(unit)
    with pytest.raises(ProjectionPending):
        index.get(s, 2, current, deadline())
    index.delete(ticket(unit, s, 2, True), deadline())
    assert fingerprint(manager.index_path) == before
    with flat_delta.reader(manager.delta_path) as side:
        assert dict(side.execute("SELECT id,code IS NULL FROM delta")) == {2: 1, 4: 0}
    assert index.get(s, 2, current, deadline()) is None
    hits, = index.search(s, [q], 3, {}, current, deadline())
    assert [(h.id, h.score) for h in hits] == [(1, 4.), (3, -4.), (4, -16.)]
    report = index.reconcile(s, 0, 2)
    assert report.ok and report.next == "3" and report.counts.values["checked"] == 2
    assert index.reconcile(s, 3, 2).counts.values["checked"] == 1
    assert not index.compact(s, force=True, max_batches=1).ok
    assert fingerprint(manager.index_path) == before
    index.ready(s, current, deadline())
    assert index.compact(s, force=True).ok
    assert fingerprint(manager.index_path) != before
    with unit.rag_write() as tx:
        assert tx.rag.remove_owners(table, ["a", "b", "c"]).removed == (1, 4, 3)
        tx.publish()
    assert index.replay_one(deadline())
    with flat_delta.reader(manager.delta_path) as side:
        assert dict(side.execute("SELECT id,code FROM delta")) == {1: None, 3: None, 4: None}
    assert index.search(s, [q], 1, {}, pin(unit), deadline()) == [[]]


def test_tickets_recovery_and_portable(tmp_path, monkeypatch):
    unit, index, s = setup_store(tmp_path)
    write(unit, s, {"a": 5})
    current = pin(unit)
    t = ticket(unit, s, 1)
    data = Payload(owner="a", source_id="a", generation=current.rev.vector)
    for wrong in (replace(t, generation=0), replace(t, epoch=0), replace(t, id=99)):
        with pytest.raises(ValueError):
            index.upsert(wrong, [5, 2, 0], data, deadline())
    with pytest.raises(ValueError):
        index.upsert(t, [6, 2, 0], data, deadline())
    with pytest.raises(ValueError):
        index.delete(replace(t, deleted=True), deadline())
    with patch.object(flat_delta, "write", side_effect=OSError("投递中断")), pytest.raises(OSError):
        index.upsert(t, [5, 2, 0], data, deadline())
    with pytest.raises(ProjectionPending):
        index.ready(s, current, deadline())
    manager = index._manager(s.table)
    assert not manager.delta_path.exists()
    index = LiteVectorIndex(unit._settings, tmp_path)
    index.upsert(t, [5, 2, 0], data, deadline())
    index.upsert(t, [5, 2, 0], data, deadline())
    assert unit.revisions() == current.rev
    assert index.get(s, 1, current, deadline()) == data
    with closing(sqlite3.connect(manager.delta_path)) as db, db:
        db.execute("UPDATE delta SET code=NULL")
    with pytest.raises(ProjectionPending):
        index.ready(s, current, deadline())
    assert index.replay_one(deadline())
    assert index.get(s, 1, current, deadline()) == data

    def hashes():
        return {p: digest(p) for p in tmp_path.rglob("*") if p.is_file()}

    before = hashes()
    trace = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(trace.append)
        return db
    monkeypatch.setattr(sqlite3, "connect", traced)
    portable = LiteVectorIndex(unit._settings, tmp_path, True)
    portable.ready(s, current, deadline())
    assert portable.get(s, 1, current, deadline()) == data
    assert portable.search(s, [[2, 1, 0]], 1, {}, current, deadline())[0][0].score == 12.
    for call in (lambda: portable.delete(t, deadline()), lambda: portable.upsert(t, [], data, deadline()),
                 lambda: portable.replay_one(deadline()), lambda: portable.reconcile(s, 0, 1),
                 lambda: portable.compact(s)):
        with pytest.raises(StorageError):
            call()
    assert hashes() == before
    assert not [q for q in trace if q.lstrip().upper().startswith(
        ("UPDATE", "DELETE", "INSERT", "REPLACE", "CREATE", "DROP", "ALTER"))]


def test_legacy_first_write_and_digest(tmp_path):
    unit, index, s = setup_store(tmp_path)
    paths = get_database_paths(tmp_path)
    values = np.array([[4, 2, 0]], dtype="f")
    with closing(sqlite3.connect(paths.rag_db)) as db, db:
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('a','a','a')")
        db.execute("""INSERT INTO embeddings(chunk_id,source_id,vector_blob,dimensions,model_name,vector_space_id)
                      VALUES('a','a',?,3,'synthetic','S')""", (values.tobytes(),))
    native = faiss.IndexIDMap2(faiss.IndexFlatIP(3))
    native.add_with_ids(values, np.array([1], dtype="int64"))
    faiss.write_index(native, str(paths.faiss_index))
    before = fingerprint(paths.faiss_index)
    ro = LiteVectorReader(unit._settings, tmp_path, True)
    assert ro.search(s, [[2, 1, 0]], 1, {}, pin(unit), deadline())[0][0].score == 10.
    assert not index._manager(s.table).delta_path.exists()
    write(unit, s, {"b": 8})
    assert index.replay_one(deadline(), s)
    assert fingerprint(paths.faiss_index) == before
    current = pin(unit)
    assert index.search(s, [[2, 1, 0]], 1, {}, current, deadline())[0][0].id == 2
    with paths.faiss_index.open("ab") as file:
        file.write(b"!")
    with pytest.raises(ProjectionPending):
        index.ready(s, current, deadline())
    assert index.compact(s, force=True).ok


def test_stale_revision_propagates_on_all_reads(tmp_path):
    unit, index, s = setup_store(tmp_path)
    write(unit, s, {"a": 4})
    assert index.replay_one(deadline())
    old = pin(unit)
    with unit.rag_write() as tx:
        tx.rag.put_chunks([Chunk(chunk_id="b", source_id="b", content="b")])
        tx.publish()
    current = pin(unit)
    assert current.projections == old.projections
    index.ready(s, current, deadline())
    for read in (lambda: index.ready(s, old, deadline()),
                 lambda: index.get(s, 1, old, deadline()),
                 lambda: index.search(s, [[1, 0, 0]], 1, {}, old, deadline())):
        with pytest.raises(RevisionChanged) as error:
            read()
        assert error.value.expected == old.rev
        assert error.value.current == current.rev


@pytest.mark.parametrize("projection", [False, True])
def test_pin_changes_during_native_search(tmp_path, projection):
    unit, index, s = setup_store(tmp_path)
    write(unit, s, {"a": 4})
    assert index.replay_one(deadline())
    current = pin(unit)
    block = vector_repository._block

    def mutate(*args):
        if projection:
            with get_database_paths(tmp_path).faiss_index.open("ab") as file:
                file.write(b"!")
        else:
            with closing(sqlite3.connect(tmp_path / "sources.db")) as db, db:
                db.execute("UPDATE kg_revision SET version=version+1")
        return block(*args)

    error = ProjectionPending if projection else RevisionChanged
    with patch.object(vector_repository, "_block", side_effect=mutate), pytest.raises(error):
        index.search(s, [[1, 0, 0]], 1, {}, current, deadline())


def test_same_point_distinct_spaces_and_rollback(tmp_path):
    unit, index, base = setup_store(tmp_path)
    spaces = [replace(base, table=table) for table in VECTOR_KEYS]
    before = pin(unit)
    with unit.rag_write() as tx:
        tx.rag.put_chunks([Chunk(chunk_id="x", source_id="a", content="x")])
        tx.rag.replace(base, [], [item(base, "x", 1)])
        assert tx.rag.spaces()[0].pending
    assert pin(unit).rev == before.rev and not pin(unit).projections
    assert not index.replay_one(deadline())
    for i, space in enumerate(spaces):
        assert write(unit, space, {str(i): i + 1}).added == (1,)
    current = pin(unit)
    for i, space in enumerate(spaces):
        assert index.replay_one(deadline())
        assert index.get(space, 1, current, deadline()).owner == str(i)
    assert not index.replay_one(deadline())
    with unit.rag_write() as tx:
        assert tx.rag.remove_chunks("0").removed == (1,)
        tx.publish()
    assert index.replay_one(deadline())
    current = pin(unit)
    assert index.get(base, 1, current, deadline()) is None
    assert index.get(spaces[1], 1, current, deadline()).owner == "1"
    assert index.get(spaces[2], 1, current, deadline()).owner == "2"


def test_failed_compact_keeps_published_main(tmp_path):
    unit, index, s = setup_store(tmp_path)
    write(unit, s, {"a": 5, "b": 2, "c": 8})
    assert index.replay_one(deadline())
    before = pin(unit)
    main = index._manager(s.table).index_path
    original = fingerprint(main)
    with patch("core.rag.vector_journal.os.replace", side_effect=OSError("发布中断")), pytest.raises(OSError):
        index.compact(s, force=True)
    assert fingerprint(main) == original
    index.ready(s, before, deadline())
    assert index.compact(s, force=True).ok
    assert index.reconcile(s, 0, 3).ok
