"""Synthetic-only contracts for Lite's persisted Flat projections."""

from contextlib import closing
import json
import os
import sqlite3
import subprocess
import sys
from unittest.mock import patch

import faiss
import numpy as np
import pytest

from core.rag import FaissIndexManager, IndexIntegrityError, RAGEngine
from core.rag import flat_delta, index
from core.rag.flat_file import FlatFile, digest
from core.settings import AppConfig
from core.storage import connect_graph, connect_rag, initialize_databases
from provider.embedding import EmbeddingResult


def fingerprint(path):
    return digest(path), path.stat().st_mtime_ns


def delta_rows(manager):
    with flat_delta.reader(manager.delta_path) as db:
        return dict(db.execute("SELECT id,code FROM delta"))


def insert(db, i, code):
    db.execute(
        "INSERT INTO chunks(chunk_id,source_id,content) VALUES(?,?,'doc')",
        (str(i), str(i)),
    )
    db.execute(
        """INSERT INTO embeddings(vector_id,chunk_id,source_id,vector_blob,
               dimensions,model_name,vector_space_id) VALUES(?,?,?,?,3,'synthetic','S')""",
        (i, str(i), str(i), np.array(code, "f").tobytes()),
    )


def build(root, *, legacy=False, n=9):
    settings = AppConfig(
        log_dir=str(root / "logs"),
        models={"embedding_dimensions": 3, "embedding": "synthetic"},
        vector_search={"flat_batch_size": 3, "flat_cache_bytes": 1120},
    )
    paths = initialize_databases(root, settings)
    with closing(connect_rag(paths)) as db, db:
        for i in range(1, n + 1):
            insert(db, i, [i, 1, -i])
    if legacy:
        for path in (
            paths.faiss_index,
            paths.entity_faiss_index,
            paths.community_faiss_index,
        ):
            native = faiss.IndexIDMap2(faiss.IndexFlatIP(3))
            if path == paths.faiss_index:
                ids = np.arange(n, 0, -1, dtype=np.int64)
                native.add_with_ids(np.array([[i, 1, -i] for i in ids], "f"), ids)
            faiss.write_index(native, str(path))
    return RAGEngine(root, settings=settings)


def truth(engine, queries, k):
    with closing(connect_rag(engine.paths)) as db:
        rows = list(
            db.execute(
                "SELECT vector_id,vector_blob FROM embeddings ORDER BY vector_id"
            )
        )
    native = faiss.IndexIDMap2(faiss.IndexFlatIP(3))
    native.add_with_ids(
        np.stack([np.frombuffer(row[1], "f") for row in rows]),
        np.array([row[0] for row in rows], "int64"),
    )
    scores, labels = native.search(np.array(queries, "f"), min(k, len(rows)))
    hits = engine.search_vectors(queries, k)
    for result, expected, values in zip(hits, labels, scores, strict=True):
        assert [i for i, _ in result] == expected.tolist()
        np.testing.assert_allclose([s for _, s in result], values, atol=1e-6)


def test_update_cost_tombstones_shadowing_exact_topk(tmp_path):
    engine = build(tmp_path)
    observer = RAGEngine(tmp_path, settings=engine.settings)
    main = engine.paths.faiss_index
    before = fingerprint(main)
    with (
        patch.object(faiss, "clone_index") as clone,
        patch.object(faiss, "write_index") as write,
        patch.object(faiss, "read_index") as read,
        patch.object(index, "digest") as check,
        patch.object(FlatFile, "blocks") as blocks,
    ):
        with closing(connect_rag(engine.paths)) as db, db:
            db.execute("DELETE FROM chunks WHERE chunk_id='9'")
            insert(db, 10, [100, 1, 1])
        assert engine.replace_vectors([9], [10], [[100, 1, 1]]) == 1
        for operation in (clone, read, write, check, blocks):
            operation.assert_not_called()
    assert fingerprint(main) == before
    assert delta_rows(engine.index) == {
        9: None,
        10: np.array([100, 1, 1], "f").tobytes(),
    }
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("DELETE FROM chunks WHERE chunk_id IN ('7','8','10')")
        db.execute(
            "UPDATE embeddings SET vector_blob=? WHERE vector_id=6",
            (np.array([-20, 3, 1], "f").tobytes(),),
        )
    assert engine.delete_vectors([7, 8, 10, 300]) == 3
    assert engine.delete_vectors([10]) == 0
    assert observer.index.ids == set(range(1, 7))
    assert {i for i, v in delta_rows(engine.index).items() if v is None} == {
        7,
        8,
        9,
        10,
    }
    queries = [[1, 0, 0], [-1, 0, 0]]
    for k in (1, 4, 30):
        truth(observer, queries, k)
    assert sum(size for _, size in index._INDEX_CACHE.values()) <= 1120
    assert fingerprint(main) == before
    assert engine.maintain_vector_indexes()["chunk"] == 6
    assert fingerprint(main) != before
    assert delta_rows(engine.index) == {}
    assert digest(main.with_suffix(".previous-v1.faiss")) == before[0]
    assert faiss.read_index(str(main)).ntotal == 6
    truth(observer, queries, 6)


def test_legacy_no_sidecar_and_first_write(tmp_path):
    engine = build(tmp_path, legacy=True)
    path = engine.paths.faiss_index
    before = fingerprint(path)
    assert not engine.index.delta_path.exists()
    assert FaissIndexManager(path, 3).ids == engine.index.ids
    truth(engine, [[1, 0, 0]], 3)
    with closing(connect_rag(engine.paths)) as db, db:
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'flat_%'"
        ).fetchone()
        db.execute("BEGIN IMMEDIATE")
        engine.index.prepare(db)
        insert(db, 10, [10, 1, -10])
    engine.add_vectors([10], [[10, 1, -10]])
    assert fingerprint(path) == before
    assert set(delta_rows(engine.index)) == {10}
    truth(RAGEngine(tmp_path, settings=engine.settings), [[1, 0, 0]], 10)


def test_legacy_force_compact_with_fts_writer(tmp_path):
    engine = build(tmp_path, legacy=True)
    with patch.object(index, "connect_rag", wraps=connect_rag) as opened:
        assert engine.index.ensure() is False
        assert opened.call_args.args[0].read_only
    with closing(connect_rag(engine.paths)) as db:
        assert db.execute("PRAGMA temp_store").fetchone()[0] == 2
        assert db.execute(
            "SELECT 1 FROM sqlite_temp_master WHERE name='chunk_writer_insert'"
        ).fetchone()
    with closing(connect_rag(engine.paths, file_temp_store=True)) as db, db:
        assert db.execute("PRAGMA temp_store").fetchone()[0] == 1
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE chunks SET content='temporal-marker' WHERE chunk_id='1'")
        assert db.execute("SELECT pending FROM chunk_fts_v1").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM chunk_simple WHERE chunk_simple MATCH 'temporal'").fetchone()[0] == 1
    with patch.object(index, "connect_rag", wraps=connect_rag) as opened:
        assert engine.index.compact(force=True) == 9
        assert any(call.kwargs.get("file_temp_store") for call in opened.call_args_list)
    truth(engine, [[1, 0, 0]], 9)


def test_wal_abrupt_exit_and_failed_projection(tmp_path):
    engine = build(tmp_path)
    before = fingerprint(engine.paths.faiss_index)
    code = """
import os, sqlite3, sys
db=sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=FULL")
db.execute("PRAGMA foreign_keys=ON")
db.execute("DELETE FROM chunks WHERE chunk_id='9'")
db.commit()
os._exit(17)
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(engine.paths.rag_db)], timeout=20
    )
    assert result.returncode == 17
    assert not delta_rows(engine.index)
    with patch.object(flat_delta, "write", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            engine.search_vectors([[1, 0, 0]], 1)
    fresh = RAGEngine(tmp_path, settings=engine.settings)
    assert delta_rows(fresh.index) == {9: None}
    assert fresh.search_vectors([[1, 0, 0]], 1) == [[(8, 8)]]
    assert fingerprint(engine.paths.faiss_index) == before
    with closing(connect_rag(engine.paths)) as db:
        db.execute("DELETE FROM embeddings WHERE vector_id=8")
        db.rollback()
        assert (
            db.execute(
                "SELECT revision FROM flat_manifest_v1 WHERE kind='embeddings'"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("damage", ["delta", "version", "main", "code"])
def test_corruption_recovers_from_authority(tmp_path, damage):
    engine = build(tmp_path)
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
        insert(db, 10, [-1, 2, 3])
    engine.ensure_index_consistency()
    path = engine.index.delta_path
    if damage == "delta":
        path.write_bytes(b"bad sqlite")
    elif damage == "main":
        with engine.paths.faiss_index.open("r+b") as stream:
            stream.seek(84)
            stream.write(b"wrong")
    else:
        with closing(sqlite3.connect(path)) as side, side:
            if damage == "version":
                side.execute("UPDATE manifest SET value='{}'")
            else:
                side.execute("UPDATE delta SET code=zeroblob(12)")
    truth(engine, [[1, 0, 0]], 12)
    assert 9 not in engine.index.ids


def test_checkpoint_resume_failure_and_invalidation(tmp_path):
    engine = build(tmp_path)
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
    engine.ensure_index_consistency()
    before = fingerprint(engine.paths.faiss_index)
    assert engine.maintain_vector_indexes(max_batches=1) == {"chunk": None}
    fresh = RAGEngine(tmp_path, settings=engine.settings)
    assert fresh.maintain_vector_indexes(stop=lambda: True) == {"chunk": None}
    with closing(connect_rag(engine.paths)) as db, db:
        checkpoint = db.execute(
            "SELECT checkpoint FROM flat_manifest_v1 WHERE kind='embeddings'"
        ).fetchone()[0]
        assert json.loads(checkpoint)["offset"] == 6
        db.execute("DELETE FROM chunks WHERE chunk_id='1'")
        assert (
            db.execute(
                "SELECT checkpoint FROM flat_manifest_v1 WHERE kind='embeddings'"
            ).fetchone()[0]
            is None
        )
    fresh.ensure_index_consistency()
    with patch.object(os, "replace", side_effect=PermissionError("locked")):
        with pytest.raises(PermissionError):
            fresh.maintain_vector_indexes()
    assert fingerprint(engine.paths.faiss_index) == before
    assert delta_rows(engine.index) == {1: None, 9: None}
    assert fresh.maintain_vector_indexes()["chunk"] == 7
    truth(engine, [[1, 0, 0]], 7)


@pytest.mark.parametrize("kind", ["entity", "community"])
def test_auxiliary_replacement_delete_and_replay(tmp_path, kind):
    engine = build(tmp_path)
    engine._embedder = lambda texts: EmbeddingResult(
        [[len(t), 1, 0] for t in texts], "S"
    )
    table, column, manager = engine._auxiliary_spec(kind)
    graph_table = "nodes" if kind == "entity" else "groups"
    with closing(connect_graph(engine.paths)) as db, db:
        if kind == "entity":
            db.execute(
                "INSERT INTO nodes(node_id,keyword,summary) VALUES('a','alpha','test')"
            )
        else:
            db.execute(
                "INSERT INTO groups(group_id,summary,node_count,edge_count) VALUES('a','test',1,0)"
            )
    engine._sync_auxiliary_vectors(kind, [("a", "test")])
    assert engine._rebuild_auxiliary_index(kind) == 1
    before = fingerprint(manager.index_path)
    with closing(connect_graph(engine.paths)) as db, db:
        db.execute(f"UPDATE {graph_table} SET summary='changed' WHERE {column}='a'")
    engine._sync_auxiliary_vectors(kind, [("a", "changed")])
    assert set(delta_rows(manager)) == {1, 2}
    assert manager.search([[1, 0, 0]], 5) == [[(2, 7)]]
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute(f"DELETE FROM {table}")
    fresh = RAGEngine(tmp_path, settings=engine.settings)
    assert fresh._auxiliary_spec(kind)[2].ids == set()
    assert manager.search([[1, 0, 0]], 5) == [[]]
    assert fingerprint(manager.index_path) == before
    assert fresh.maintain_vector_indexes()[kind] == 0
    assert faiss.read_index(str(manager.index_path)).ntotal == 0


def test_mixed_space_fails_closed(tmp_path):
    engine = build(tmp_path)
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("UPDATE embeddings SET vector_space_id='other' WHERE vector_id=2")
    with pytest.raises(IndexIntegrityError, match="vector_space_id"):
        engine.search_vectors([[1, 0, 0]], 3)


def test_thresholds_do_not_compact_on_requests(tmp_path):
    engine = build(tmp_path)
    opts = engine.settings.vector_search
    opts.flat_delta_entries = 2
    opts.flat_delta_ratio = 1.0
    opts.flat_tombstone_ratio = 1.0
    before = fingerprint(engine.paths.faiss_index)
    for i in (10, 11):
        with closing(connect_rag(engine.paths)) as db, db:
            insert(db, i, [i, 0, 0])
        engine.add_vectors([i], [[i, 0, 0]])
        if i == 10:
            engine.maintain_vector_indexes()
        truth(engine, [[1, 0, 0]], 3)
        assert fingerprint(engine.paths.faiss_index) == before
    assert engine.maintain_vector_indexes()["chunk"] == 11
    assert not delta_rows(engine.index)
    opts.flat_delta_ratio = 0.05
    with closing(connect_rag(engine.paths)) as db, db:
        insert(db, 12, [12, 0, 0])
    assert engine.maintain_vector_indexes()["chunk"] == 12
    assert not delta_rows(engine.index)


def test_detached_reader_never_leaks_pending_delete(tmp_path):
    engine = build(tmp_path)
    detached = FaissIndexManager(engine.paths.faiss_index, 3)
    assert detached.count == 9
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
    with pytest.raises(IndexIntegrityError):
        detached.search([[1, 0, 0]], 1)
    engine.ensure_index_consistency()
    assert detached.search([[1, 0, 0]], 1) == [[(8, 8)]]


def test_legacy_write_rollback_and_committed_replay(tmp_path):
    engine = build(tmp_path, legacy=True)
    before = fingerprint(engine.paths.faiss_index)
    with closing(connect_rag(engine.paths)) as db:
        db.execute("BEGIN IMMEDIATE")
        engine.index.prepare(db)
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
        db.rollback()
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'flat_%'"
        ).fetchone()
        db.execute("BEGIN IMMEDIATE")
        engine.index.prepare(db)
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
        db.commit()
    fresh = RAGEngine(tmp_path, settings=engine.settings)
    assert delta_rows(fresh.index) == {9: None}
    assert fingerprint(engine.paths.faiss_index) == before
    truth(fresh, [[1, 0, 0]], 10)


def test_interrupted_publish_does_not_mix_generations(tmp_path):
    engine = build(tmp_path)
    with closing(connect_rag(engine.paths)) as db, db:
        db.execute("DELETE FROM chunks WHERE chunk_id='9'")
    engine.ensure_index_consistency()
    replace = os.replace

    def crash_after_install(source, destination):
        replace(source, destination)
        if destination == engine.paths.faiss_index:
            raise SystemExit("lost before SQL commit")

    with patch.object(os, "replace", crash_after_install), pytest.raises(SystemExit):
        engine.maintain_vector_indexes()
    fresh = RAGEngine(tmp_path, settings=engine.settings)
    truth(fresh, [[1, 0, 0]], 10)
    assert fresh.index.ids == set(range(1, 9))


def test_commit_during_search_refuses_stale_results(tmp_path):
    engine = build(tmp_path)
    original = index._block

    def commit_then_search(*args):
        with closing(connect_rag(engine.paths)) as db, db:
            db.execute("DELETE FROM chunks WHERE chunk_id='9'")
        return original(*args)

    with (
        patch.object(index, "_block", commit_then_search),
        pytest.raises(IndexIntegrityError, match="GRAPH_CHANGED"),
    ):
        engine.search_vectors([[1, 0, 0]], 1)
    assert engine.search_vectors([[1, 0, 0]], 1) == [[(8, 8)]]
