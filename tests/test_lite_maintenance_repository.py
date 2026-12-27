from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import pytest

from core.maintenance.repository import LiteMaintenancePort
from core.maintenance import control
from core.maintenance.control import Cancelled, Control, PERIODS
from core.maintenance import rebuild
from core.maintenance.capacity import RebuildError
from core.settings import AppConfig
from core.storage import connect_rag, get_database_paths
from core.storage.chunk_index import _short_terms, short_token
from core.storage.chunk_search import open_chunk_search
from core.storage.contracts import Space, StorageError
from core.storage.contracts.repository import Counts, Pin, Plan, Report, Revisions
from core.storage.lite_repository.unit_of_work import LiteSourceUnitOfWork
from core.ingest import Ingestor
from provider.embedding import EmbeddingResult


def _settings(root: Path) -> AppConfig:
    return AppConfig(
        graph_build_mode="structured", chunking_mode="fixed", chunk_size=128,
        chunk_overlap=16, log_dir=str(root / "log"), kemo={"api_key": "test-key"},
        models={"llm": "test-llm", "embedding": "test-embedding",
                "embedding_dimensions": 3, "rerank": "test-rerank"},
    )


def _embedding(texts, **_):
    return EmbeddingResult([[0.5, 0.25, 0.75] for _ in texts], "test-vector-space")


@pytest.fixture
def kb(tmp_path):
    root, docs = tmp_path / "store", tmp_path / "docs"
    docs.mkdir()
    settings = _settings(tmp_path)
    settings.external_dir = str(docs)
    (docs / "one.md").write_text("Old relates Target " * 20, encoding="utf-8")
    LiteSourceUnitOfWork(settings, root).initialize()
    with patch("core.ingest.graph_build.chat_structured", return_value={
        "schema_version": "1.0", "entities": [], "relations": []
    }), patch("core.ingest.pipeline.embed", side_effect=_embedding):
        Ingestor(root, docs, settings=settings, embedder=_embedding).ingest()
    paths = get_database_paths(root)
    rev = LiteSourceUnitOfWork(settings, root).revisions()
    return root, docs, settings, paths, rev


def test_signature_and_constructor_are_side_effect_free(tmp_path):
    root = tmp_path / "missing"
    paths = get_database_paths(root)
    rev = Revisions("store", 0, 0, 0, 0)
    port = LiteMaintenancePort(paths, _settings(tmp_path), rev)
    assert [name for name in ("preflight", "audit", "backup", "restore", "shadow",
                              "activate", "refresh_meta", "bootstrap", "repair", "run_period")
            if callable(getattr(port, name))] == ["preflight", "audit", "backup", "restore", "shadow",
                                                    "activate", "refresh_meta", "bootstrap", "repair", "run_period"]
    assert not root.exists()


def test_portable_rejects_all_writes(kb):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev, read_only=True)
    pin = Pin(rev=rev, at="2026-12-26T00:00:00Z", boundary=object(), projections={})
    for call in (
        lambda: port.backup(str(root.parent / "b"), pin),
        lambda: port.restore(None, str(root.parent / "r")),
        lambda: port.refresh_meta(frozenset({"graph"})),
        lambda: port.repair("fts", ["x"]),
        lambda: port.run_period("weekly", "2026-W52", lambda key: {"key": key}),
    ):
        with pytest.raises((StorageError, AttributeError, TypeError)):
            call()


def test_backup_restore_receipt_and_delta_scope(kb, tmp_path, monkeypatch):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    pin = Pin(rev=rev, at="2026-12-26T00:00:00Z", boundary=object(), projections={})
    backup = port.backup(str(tmp_path / "backup"), pin)
    assert Path(backup.target, "maintenance-receipt.json").is_file()
    payload = json.loads(Path(backup.target, "maintenance-receipt.json").read_text(encoding="utf-8"))
    assert payload["format"] == 1 and payload["kind"] == "backup"
    monkeypatch.setattr(
        LiteSourceUnitOfWork,
        "initialize",
        lambda *_args, **_kwargs: pytest.fail("restore must not reinitialize scratch"),
    )
    restored = port.restore(backup, str(tmp_path / "scratch"))
    assert Path(restored.target, "maintenance-receipt.json").is_file()
    assert Path(restored.target).is_dir() and Path(restored.target) != root
    assert restored.rev.store != rev.store


def test_audit_unknown_and_period_deduplicate(kb):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    with pytest.raises(ValueError):
        port.audit(["not-a-check"])
    calls = []
    action = lambda key: calls.append(key) or {"key": key}
    assert port.run_period("weekly", "2026-W52", action) == {"key": "weekly:2026-W52"}
    assert port.run_period("weekly", "2026-W52", action) == {"key": "weekly:2026-W52"}
    assert calls == ["weekly:2026-W52"]


def test_run_period_supports_dual_action_with_same_control(kb, monkeypatch):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    seen = {}

    def action(key, control):
        seen["key"] = key
        seen["control"] = control
        control.check()
        return {"key": key, "deadline": control.deadline}

    result = port.run_period("daily", "2026-12-26", action, deadline=monotonic() + 5)
    assert result["key"] == "daily:2026-12-26"
    assert seen["control"].deadline == result["deadline"]

    cancelled = Event()
    cancelled.set()
    supplied = Control(monotonic() + 5, cancelled)
    original_run_period = control.run_period

    def fake_run_period(_ledger, _settings, _period, _bucket, callback, **_kwargs):
        return callback("daily:cancelled", supplied)

    monkeypatch.setattr("core.maintenance.repository.control.run_period", fake_run_period)
    with pytest.raises(Cancelled):
        port.run_period("daily", "cancelled", action)
    monkeypatch.setattr("core.maintenance.repository.control.run_period", original_run_period)

    attempts = []

    def retryable(key):
        attempts.append(key)
        if len(attempts) == 1:
            raise RuntimeError("transient maintenance failure")
        return {"key": key, "attempt": len(attempts)}

    with pytest.raises(RuntimeError, match="transient"):
        port.run_period("hourly", "retry", retryable)
    assert port.run_period("hourly", "retry", retryable)["attempt"] == 2
    assert attempts == ["hourly:retry", "hourly:retry"]


def _search_ids(paths, query, source_id=None):
    with open_chunk_search(paths) as search:
        return [hit.chunk_id for hit in search.search(query, limit=20, source_id=source_id)]


def test_fts_repair_is_scoped_to_selected_sources(kb):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    with closing(connect_rag(paths)) as db, db:
        selected = db.execute("SELECT source_id,chunk_id,content,rowid FROM chunks LIMIT 1").fetchone()
        db.execute(
            "INSERT INTO chunks(chunk_id,source_id,chunk_index,content) VALUES(?,?,?,?)",
            ("fts-other", "other-source", 0, "untouched posting token"),
        )
    selected_source, selected_id, selected_content, selected_rowid = selected
    before_other = _search_ids(paths, "untouched", "other-source")
    with closing(connect_rag(paths)) as db, db:
        db.create_function("short_terms", 1, _short_terms, deterministic=True)
        for table, content in (
            ("chunk_trigram", selected_content),
            ("chunk_simple", selected_content),
            ("chunk_short", _short_terms(selected_content)),
        ):
            db.execute(
                f"INSERT INTO {table}({table},rowid,content) VALUES('delete',?,?)",
                (selected_rowid, content),
            )
    assert _search_ids(paths, selected_content[:6], selected_source) == []
    report = port.repair("fts", [selected_source, selected_source], batch=1)
    assert report.ok and report.counts.values["repaired"] == 1
    assert selected_id in _search_ids(paths, selected_content[:6], selected_source)
    assert _search_ids(paths, "untouched", "other-source") == before_other


def _postings(db):
    result = {}
    for table in ("chunk_trigram", "chunk_simple", "chunk_short"):
        db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS temp.inspect_{table} "
                   f"USING fts5vocab(main, {table}, 'instance')")
        result[table] = [tuple(row) for row in db.execute(
            f"SELECT doc,offset,term FROM temp.inspect_{table} ORDER BY doc,offset,term"
        )]
    return result


def _matches(db, word):
    return {
        table: [row[0] for row in db.execute(
            f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY rowid", (term,)
        )]
        for table, term in (("chunk_trigram", word), ("chunk_simple", word),
                            ("chunk_short", short_token(word[:2])))
    }


@pytest.mark.parametrize("prefix", ["", "同一前缀 ABC ABC "], ids=["different", "shared-prefix"])
def test_fts_repair_replaces_stale_postings_only_for_selected_source(tmp_path, prefix):
    settings = _settings(tmp_path)
    paths = get_database_paths(tmp_path / "store")
    unit = LiteSourceUnitOfWork(settings, paths.data_dir)
    unit.initialize()
    old, new = prefix + "oldterm alpha", prefix + "newterm beta"
    with closing(connect_rag(paths)) as db, db:
        db.executemany("INSERT INTO chunks(rowid,chunk_id,source_id,content) VALUES(?,?,?,?)",
                       [(1, "a", "s1", new), (2, "b", "s2", "oldterm untouched")])
        expected = _postings(db)
        # 保留权威正文、触发器和 pending，仅把选中行的三套 posting 换为旧版本。
        for table in expected:
            encode = _short_terms if table == "chunk_short" else str
            db.execute(f"INSERT INTO {table}({table},rowid,content) VALUES('delete',1,?)",
                       (encode(new),))
            db.execute(f"INSERT INTO {table}(rowid,content) VALUES(1,?)", (encode(old),))
        assert db.execute("SELECT pending FROM chunk_fts_v1").fetchone()[0] == 0
        assert _matches(db, "oldterm") == dict.fromkeys(expected, [1, 2])
        assert _matches(db, "newterm") == dict.fromkeys(expected, [])

    port = LiteMaintenancePort(paths, settings, unit.revisions())
    report = port.repair("fts", ["s1"], batch=1)
    assert report.ok and report.counts.values["repaired"] == 1
    with closing(connect_rag(paths)) as db:
        assert _matches(db, "oldterm") == dict.fromkeys(expected, [2])
        assert _matches(db, "newterm") == dict.fromkeys(expected, [1])
        assert _postings(db) == expected
        for table in ("chunk_trigram", "chunk_simple"):
            db.execute(f"INSERT INTO {table}({table},rank) VALUES('integrity-check',1)")


def test_fts_repair_ambiguous_positions_roll_back_until_explicit_rebuild(kb):
    _, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    with closing(connect_rag(paths)) as db, db:
        rowid, source = db.execute("SELECT rowid,source_id FROM chunks LIMIT 1").fetchone()
        expected = _postings(db)
        # 同一位置出现两个不同的 simple 词项，无法唯一还原旧分词序列。
        db.execute("INSERT INTO chunk_simple(rowid,content) VALUES(?,'ambiguous')", (rowid,))
    with closing(connect_rag(paths)) as db:
        damaged = _postings(db)
        assert damaged != expected
    before = paths.rag_db.read_bytes()
    with pytest.raises(StorageError, match=r"ids=\[\]"):
        port.repair("fts", [source])
    assert paths.rag_db.read_bytes() == before
    with closing(connect_rag(paths)) as db:
        assert _postings(db) == damaged
    assert port.repair("fts", []).ok
    with closing(connect_rag(paths)) as db:
        assert _postings(db) == expected


def test_fts_repair_empty_ids_rebuilds_all_and_missing_index_is_rejected(kb):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    with closing(connect_rag(paths)) as db:
        count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    report = port.repair("fts", [])
    assert report.ok and report.counts.values["repaired"] == count

    with closing(connect_rag(paths)) as db, db:
        for event in ("insert", "delete", "update"):
            db.execute(f"DROP TRIGGER IF EXISTS chunk_native_{event}")
            db.execute(f"DROP TRIGGER IF EXISTS chunk_before_{event}")
        for table in ("chunk_trigram", "chunk_simple", "chunk_short", "chunk_fts_v1"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        source = db.execute("SELECT source_id FROM chunks LIMIT 1").fetchone()[0]
    with pytest.raises(StorageError, match="FTS"):
        port.repair("fts", [source])


def test_fts_repair_rolls_back_on_index_write_failure(kb, monkeypatch):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    with closing(connect_rag(paths)) as db:
        source, content, rowid = db.execute(
            "SELECT source_id,content,rowid FROM chunks LIMIT 1"
        ).fetchone()
    before = paths.rag_db.read_bytes()
    raw = connect_rag(paths, file_temp_store=True)

    def deny_short(action, name, *_args):
        if action == sqlite3.SQLITE_INSERT and name == "chunk_short":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    raw.set_authorizer(deny_short)
    monkeypatch.setattr("core.maintenance.repository.connect_rag", lambda *_args, **_kwargs: raw)
    with pytest.raises(sqlite3.DatabaseError):
        port.repair("fts", [source])
    assert paths.rag_db.read_bytes() == before


def test_shadow_does_not_switch_live_store(kb, tmp_path):
    root, docs, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    spec = Plan(kind="rebuild_all", target=str(tmp_path / "shadow"), batch=1, expected=rev, options={})
    before = hashlib.sha256(paths.sources_db.read_bytes()).hexdigest()
    with patch("core.ingest.graph_build.chat_structured", return_value={
        "schema_version": "1.0", "entities": [], "relations": []
    }), patch("core.ingest.pipeline.embed", side_effect=_embedding):
        receipt = port.shadow(spec)
    assert Path(receipt.target).is_dir()
    assert hashlib.sha256(paths.sources_db.read_bytes()).hexdigest() == before
    assert Path(receipt.target, "maintenance-receipt.json").is_file()


def _shadow(port, rev, tmp_path):
    spec = Plan(kind="rebuild_all", target=str(tmp_path / "shadow"), batch=1, expected=rev, options={})
    with patch("core.ingest.graph_build.chat_structured", return_value={
        "schema_version": "1.0", "entities": [], "relations": []
    }), patch("core.ingest.pipeline.embed", side_effect=_embedding):
        return port.shadow(spec)


def test_checkpoint_scope_and_ops_resume(kb, tmp_path):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    spec = Plan(kind="rebuild_all", target=str(tmp_path / "shadow"), batch=1, expected=rev, options={})
    outside = tmp_path / "outside" / "checkpoint.json"
    with pytest.raises(ValueError, match="ops"):
        port.shadow(spec, checkpoint=str(outside))
    assert not outside.parent.exists()
    receipt = _shadow(port, rev, tmp_path)
    checkpoint = receipt.report.next
    assert checkpoint and Path(checkpoint).is_relative_to(root.parent / f".{root.name}.ops")
    with patch("core.ingest.graph_build.chat_structured", return_value={
        "schema_version": "1.0", "entities": [], "relations": []
    }), patch("core.ingest.pipeline.embed", side_effect=_embedding):
        resumed = port.shadow(spec, checkpoint=checkpoint)
    assert Path(resumed.target).is_dir()


def _spaces(rev):
    return tuple(
        Space(rev.store, table, f"{table}-space", "test-embedding", 3)
        for table in ("embeddings", "entity_embeddings", "community_embeddings")
    )


def test_vector_repair_replays_without_compact_and_uses_store_identity(kb, monkeypatch):
    _, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    spaces = _spaces(rev)
    calls = []
    outcomes = iter((True, True, False))

    monkeypatch.setattr(port, "_vector_spaces", lambda _deadline: spaces)

    def replay(self, deadline):
        calls.append(("replay", deadline))
        return next(outcomes)

    def compact(*_args, **_kwargs):
        pytest.fail("vectors repair must not compact")

    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.replay_one", replay)
    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.compact", compact)
    report = port.repair("vectors", ["embeddings"], batch=5)
    assert report.ok and report.counts.values["replayed"] == 2
    assert report.counts.values["repaired"] == 2
    assert len(calls) == 3 and all(item[0] == "replay" for item in calls)


def test_vector_reconcile_processes_all_spaces_and_never_compacts(kb, monkeypatch):
    _, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    spaces = _spaces(rev)
    reconcile_calls = []
    pages = {}

    monkeypatch.setattr(port, "_vector_spaces", lambda _deadline: spaces)

    def reconcile(self, space, after, limit):
        reconcile_calls.append((space.store, space.table, after, limit))
        page = pages.get(space.table, 0)
        pages[space.table] = page + 1
        return Report(
            ok=True, counts=Counts(values={"checked": 1}), warnings=(), errors=(),
            next="1" if page == 0 else None,
        )

    def compact(*_args, **_kwargs):
        pytest.fail("vector_reconcile must not compact")

    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.reconcile", reconcile)
    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.compact", compact)
    report = port.repair("vector_reconcile", ["vectors"], batch=2)
    assert report.ok and report.counts.values["checked"] == 6 and report.next is None
    assert [item[1] for item in reconcile_calls] == [
        "embeddings", "embeddings", "entity_embeddings", "entity_embeddings",
        "community_embeddings", "community_embeddings",
    ]
    assert all(item[0] == rev.store for item in reconcile_calls)
    assert [item[2] for item in reconcile_calls] == [0, 1, 0, 1, 0, 1]


def test_vector_compact_processes_all_spaces_and_preserves_warnings_errors(kb, monkeypatch):
    _, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    spaces = _spaces(rev)
    compact_calls = []

    monkeypatch.setattr(port, "_vector_spaces", lambda _deadline: spaces)

    def compact(self, space, *, force, max_batches):
        compact_calls.append((space.store, space.table, force, max_batches))
        if space.table == "entity_embeddings":
            return Report(ok=True, counts=Counts(values={"live": 2}),
                          warnings=("suspended",), errors=())
        if space.table == "community_embeddings":
            return Report(ok=False, counts=Counts(values={"live": 3}),
                          warnings=("projection_warning",), errors=("projection_pending",))
        return Report(ok=True, counts=Counts(values={"live": 1}), warnings=(), errors=())

    def reconcile(*_args, **_kwargs):
        pytest.fail("vector_compact must not reconcile")

    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.compact", compact)
    monkeypatch.setattr("core.rag.vector_repository.LiteVectorIndex.reconcile", reconcile)
    report = port.repair("vector_compact", ["vectors"], batch=7)
    assert not report.ok
    assert report.counts.values["live"] == 6
    assert "suspended" in report.warnings
    assert "projection_warning" in report.warnings
    assert "projection_pending" in report.errors
    assert [item[1] for item in compact_calls] == [
        "embeddings", "entity_embeddings", "community_embeddings",
    ]
    assert all(item[0] == rev.store and item[2:] == (True, 7) for item in compact_calls)


def test_vector_repair_empty_reports_warning(kb, monkeypatch):
    _, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    monkeypatch.setattr(port, "_vector_spaces", lambda _deadline: ())
    report = port.repair("vector_reconcile", ["vectors"])
    assert report.ok and report.counts.values["repaired"] == 0
    assert "vector_empty" in report.warnings


def test_activate_success_keeps_old_backup(kb, tmp_path):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    receipt = _shadow(port, rev, tmp_path)
    activated = port.activate(receipt, rev)
    assert activated.store != rev.store
    assert Path(receipt.target).exists() is False
    backups = list(root.parent.glob(f".{Path(receipt.target).name}.backup-*"))
    assert backups and backups[0].is_dir()


def test_activate_rechecks_fingerprint_inside_lock_and_rolls_back_on_swap_error(kb, tmp_path, monkeypatch):
    root, docs, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    receipt = _shadow(port, rev, tmp_path)
    original_locked = port._locked

    @contextmanager
    def mutate_after_lock(budget, *, vectors=False):
        with original_locked(budget, vectors=vectors):
            (docs / "one.md").write_text("changed after lock", encoding="utf-8")
            yield

    monkeypatch.setattr(port, "_locked", mutate_after_lock)
    before = paths.sources_db.read_bytes()
    with pytest.raises(RebuildError, match="指纹"):
        port.activate(receipt, rev)
    assert paths.sources_db.read_bytes() == before
    assert Path(receipt.target).is_dir()


def test_activate_swap_failure_preserves_old_store(kb, tmp_path, monkeypatch):
    root, _, settings, paths, rev = kb
    port = LiteMaintenancePort(paths, settings, rev)
    receipt = _shadow(port, rev, tmp_path)
    before = paths.sources_db.read_bytes()

    def fail(*args, **kwargs):
        raise RebuildError("injected switch failure")

    monkeypatch.setattr(rebuild, "_swap_directories", fail)
    with pytest.raises(RebuildError, match="injected switch failure"):
        port.activate(receipt, rev)
    assert paths.sources_db.read_bytes() == before
    assert Path(receipt.target).is_dir()

