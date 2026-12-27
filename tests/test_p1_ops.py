from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from core.ingest import Ingestor
from core.maintenance import KnowledgeBaseRebuilder, MaintenanceJobManager, RebuildError
from core.maintenance.backup import backup_lite, restore_lite
from core.maintenance.capacity import Workload, estimate, preflight
from core.maintenance.consistency import inspect_consistency
from core.maintenance.control import PERIODS, Cancelled, run_period
from core.rag import FaissIndexManager, RAGEngine
from core.rag import flat_delta
from core.rag.auxiliary_records import _summary_hash
from core.settings import AppConfig, load_config
from core.storage import connect_graph, connect_rag, get_database_paths
from core.storage.current_graph import connect_current_graph
from core.storage.facts import query_facts, record_fact
from provider.embedding import EmbeddingResult
from test_phase10_maintenance import _settings, _draft, _embedding


@pytest.fixture
def kb(tmp_path):
    settings = _settings(tmp_path)
    settings.maintenance.batch_documents = 1
    root = tmp_path / "live"
    docs = tmp_path / "md"
    docs.mkdir()
    (docs / "old.md").write_text("Old relates Target " * 80, encoding="utf-8")
    engine = Ingestor(root, docs, settings=settings, embedder=_embedding)
    with patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")):
        assert engine.ingest()["failed"] == 0
    with closing(sqlite3.connect(engine.paths.sources_db)) as db, db:
        db.execute("UPDATE sources SET source_uri='demo://old',source_revision='v1'")
    return KnowledgeBaseRebuilder(root, docs, settings=settings)


def scalar(path, sql):
    with closing(sqlite3.connect(path)) as db:
        return db.execute(sql).fetchone()[0]


def _fact_rows(paths):
    with closing(sqlite3.connect(paths.graph_db)) as db:
        return (
            db.execute("SELECT * FROM fact_versions ORDER BY fact_id").fetchall(),
            db.execute("SELECT * FROM fact_status_events ORDER BY event_id").fetchall(),
        )


@pytest.mark.parametrize("basis", ["binding", "migration"])
def test_rebuild_automatic_facts(kb, basis):
    paths = kb.paths
    if basis == "migration":
        with closing(connect_graph(paths)) as db, db:
            db.execute("UPDATE fact_versions SET recorded_basis='migration'")
    before = _fact_rows(paths)
    assert len(before[0]) == 3 and not before[1]
    source = scalar(paths.sources_db, "SELECT source_id FROM sources")
    query = [[1, 0, 0]]
    expected = RAGEngine(paths.data_dir, settings=kb.settings).search_vectors(query, 30)
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        result = kb.rebuild_all()
    assert _fact_rows(get_database_paths(result["backup_path"])) == before
    assert scalar(paths.sources_db, "SELECT source_id FROM sources") == source
    assert scalar(paths.graph_db, """SELECT count(*) FROM fact_versions
        WHERE status='current' AND recorded_basis='binding' AND valid_from IS NULL""") == 3
    assert scalar(paths.graph_db, "SELECT count(*) FROM node_terms") > 0
    assert scalar(paths.graph_db, "SELECT count(*) FROM node_terms_pending") == 0
    assert scalar(paths.rag_db, "SELECT count(*) FROM chunk_nodes WHERE evidence_type='direct'") > 0
    rebuilt = RAGEngine(paths.data_dir, settings=kb.settings)
    assert expected[0] and rebuilt.search_vectors(query, 30) == expected


@pytest.mark.parametrize("change", [
    "valid_from='2020-01-01'", "valid_until='2030-01-01'", "confidence=0",
    "last_verified_at='2020-01-01'", "recorded_basis='assertion'",
    "status='historical'", "status='disputed'", "status='invalid'",
    "content_hash='other'", "evidence_weight=NULL", "evidence=NULL",
    "subject_id='detached'", "source_id='missing'",
])
def test_rebuild_refuses_non_reproducible_facts(kb, change):
    paths = kb.paths
    with closing(connect_graph(paths)) as db, db:
        assert db.execute(f"""UPDATE fact_versions SET {change}
            WHERE fact_id=(SELECT min(fact_id) FROM fact_versions WHERE kind='node')""").rowcount == 1
    before = _fact_rows(paths)
    source = paths.sources_db.read_bytes()
    with pytest.raises(RebuildError, match="事实历史"):
        kb.rebuild_all()
    assert _fact_rows(paths) == before
    assert paths.sources_db.read_bytes() == source


def test_rebuild_refuses_superseded_edge(kb):
    with closing(connect_graph(kb.paths)) as db, db:
        edge, source = db.execute("SELECT edge_id,source_id FROM edge_sources").fetchone()
        binding = dict(kind="edge", subject_id=edge, source_id=source)
        first = record_fact(db, **binding, valid_from="2020-01-01T00:00:00Z")
        second = record_fact(db, **binding, valid_from="2021-01-01T00:00:00Z",
                             supersedes=first["fact_id"])
    assert scalar(kb.paths.graph_db, "SELECT max(superseded_by) FROM fact_versions") == second["fact_id"]
    before = _fact_rows(kb.paths)
    with pytest.raises(RebuildError, match="事实历史"):
        kb.rebuild_all()
    assert _fact_rows(kb.paths) == before


def test_rebuild_requires_one_fact_per_binding(kb):
    from core.maintenance.rebuild import _rebuildable_facts

    with closing(sqlite3.connect(":memory:", uri=True)) as db:
        db.execute("ATTACH DATABASE ':memory:' AS g")
        db.execute("ATTACH DATABASE ? AS original", (kb.paths.graph_db.as_uri() + "?mode=ro",))
        db.executescript("""
            CREATE TABLE g.node_sources AS SELECT * FROM original.node_sources;
            CREATE TABLE g.edge_sources AS SELECT * FROM original.edge_sources;
        """)
        assert _rebuildable_facts(db)
        db.execute("CREATE TABLE g.fact_versions AS SELECT * FROM original.fact_versions LIMIT 0")
        assert _rebuildable_facts(db)
        db.execute("INSERT INTO g.fact_versions SELECT * FROM original.fact_versions WHERE kind='node'")
        assert not _rebuildable_facts(db)
        db.execute("SAVEPOINT missing_edge")
        db.execute("INSERT INTO g.fact_versions SELECT * FROM g.fact_versions LIMIT 1")
        assert not _rebuildable_facts(db)  # 总数相同，但重复节点不能顶替缺失的边。
        db.execute("INSERT INTO g.fact_versions SELECT * FROM original.fact_versions WHERE kind='edge'")
        assert not _rebuildable_facts(db)
        db.execute("ROLLBACK TO missing_edge")
        db.execute("RELEASE missing_edge")
        db.execute("INSERT INTO g.fact_versions SELECT * FROM original.fact_versions WHERE kind='edge'")
        assert _rebuildable_facts(db)
        db.execute("UPDATE g.fact_versions SET superseded_by=99 WHERE kind='edge'")
        assert not _rebuildable_facts(db)


def test_orphan_fact_blocks_backup(kb, tmp_path):
    with closing(connect_graph(kb.paths)) as db, db:
        db.execute("UPDATE fact_versions SET source_id='missing' WHERE kind='edge'")
    report = inspect_consistency(kb.paths, kb.settings)
    assert report["status"] == report["checks"]["orphan_facts"]["status"] == "error"
    assert report["checks"]["orphan_facts"]["count"] == 1
    assert report["checks"]["detached_facts"]["count"] == 0
    with pytest.raises(ValueError, match="orphan_facts"):
        backup_lite(kb.paths, tmp_path / "bad", kb.settings)
    assert not (tmp_path / "bad/lite-backup.json").exists()


def test_rebuild_rechecks_events_before_switch(kb):
    def dispute_and_restore(progress, _):
        if progress == 0.93:
            with closing(connect_graph(kb.paths)) as db, db:
                db.execute("UPDATE fact_versions SET status='disputed' WHERE kind='edge'")
                db.execute("UPDATE fact_versions SET status='current' WHERE kind='edge'")

    before, events = _fact_rows(kb.paths)
    assert not events
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
        pytest.raises(RebuildError, match="事实历史"),
    ):
        kb.rebuild_all(progress=dispute_and_restore)
    after, events = _fact_rows(kb.paths)
    assert after == before and len(events) == 2


def test_preflight_config_and_target(tmp_path):
    config = tmp_path / "ops.yaml"
    config.write_text("maintenance:\n  vector_capacity: 7\n  connection_limit: 2\n", encoding="utf-8")
    settings = load_config(config)
    target = Workload(200_000, 3_000_000)
    report = estimate(target, settings)
    assert report["raw_bytes"] == 49_152_000_000
    assert report["peak_memory"] > 32 * (1 << 30)
    with pytest.raises(RebuildError, match="向量.*连接.*raw_bytes"):
        preflight(tmp_path, target, settings)
    with patch("core.maintenance.capacity.faiss", None), pytest.raises(RebuildError, match="依赖"):
        preflight(tmp_path, Workload(0, 0), AppConfig())


@pytest.mark.parametrize("kind", ["磁盘", "内存"])
def test_preflight_stops_before_shadow(kb, kind):
    with (
        patch("core.maintenance.capacity.shutil.disk_usage") as disk,
        patch(
            "core.maintenance.capacity.available_memory", return_value=0 if kind == "内存" else 1 << 40
        ),
    ):
        disk.return_value.free = 0 if kind == "磁盘" else 1 << 40
        with pytest.raises(RebuildError, match=f"{kind}.*估算"):
            kb.rebuild_all()
    assert not list(kb.paths.data_dir.parent.glob(".live.rebuild-*"))


def test_rebuild_resume_and_idempotency(kb):
    (kb.external_dir / "new.md").write_text("Old relates Target", encoding="utf-8")
    cancel = Event()

    def stop(_, text):
        if text.startswith("已确认"):
            assert scalar(kb.paths.sources_db, "SELECT count(*) FROM sources") == 1
            assert scalar(kb.paths.graph_db, "SELECT count(*) FROM edges") == 1
            cancel.set()

    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")) as graph,
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        with pytest.raises(Cancelled):
            kb.rebuild_all(request_id="once", progress=stop, cancel=cancel)
        assert graph.call_count == 1
        new = KnowledgeBaseRebuilder(kb.paths.data_dir, kb.external_dir, settings=kb.settings)
        result = new.rebuild_all(request_id="once")
        assert result["resumed"] and result["batches"] == 2
        assert new.rebuild_all(request_id="once") == result
        assert graph.call_count == 2
    assert scalar(kb.paths.graph_db, "SELECT count(*) FROM node_terms_pending") == 0
    assert scalar(kb.paths.rag_db, "SELECT count(DISTINCT source_id) FROM chunks JOIN chunk_nodes "
                  "USING(chunk_id) WHERE chunk_nodes.evidence_type='direct'") == 2
    assert (
        scalar(kb.paths.sources_db, "SELECT source_revision FROM sources WHERE source_uri='demo://old'")
        == "v1"
    )
    assert scalar(kb.paths.sources_db, "SELECT count(*) FROM sources") == 2
    assert scalar(Path(result["backup_path"]) / "sources.db", "SELECT count(*) FROM sources") == 1
    assert json.loads(Path(result["checkpoint"]).read_text(encoding="utf-8"))["phase"] == "done"


def test_partial_batch_failure_reuses_confirmed_pipeline(kb):
    with patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")) as graph:
        with patch("core.ingest.pipeline.embed", side_effect=RuntimeError("offline")):
            with pytest.raises(RebuildError, match="offline"):
                kb.rebuild_all()
        with patch("core.ingest.pipeline.embed", side_effect=_embedding):
            assert kb.rebuild_all()["resumed"]
        assert graph.call_count == 1


def test_rebuild_mutated_input_and_switch_failure(kb):
    from core.maintenance import rebuild

    real = rebuild._replace_with_retry

    def broken(src, dst):
        if ".rebuild-" in src.name:
            raise RebuildError("switch failed")
        real(src, dst)

    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        with patch.object(rebuild, "_replace_with_retry", side_effect=broken):
            with pytest.raises(RebuildError, match="switch failed"):
                kb.rebuild_all(request_id="swap")
        assert scalar(kb.paths.graph_db, "SELECT count(*) FROM edges") == 1

        def mutate(value, _):
            if value == 0.93:
                (kb.external_dir / "late.md").write_text("late", encoding="utf-8")

        with pytest.raises(RebuildError, match="来源或配置变化"):
            kb.rebuild_all(request_id="swap", progress=mutate)
        with pytest.raises(RebuildError, match="续跑输入"):
            kb.rebuild_all(request_id="swap")
    assert scalar(kb.paths.sources_db, "SELECT count(*) FROM sources") == 1


def test_backup_restore_wal_and_consistency(kb, tmp_path):
    backup = tmp_path / "backup"
    scratch = tmp_path / "restored"
    with closing(sqlite3.connect(kb.paths.sources_db)) as live:
        assert live.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        live.execute("PRAGMA wal_autocheckpoint=0")
        live.execute("UPDATE sources SET source_revision='committed-in-wal'")
        live.commit()
        assert Path(str(kb.paths.sources_db) + "-wal").stat().st_size > 0
        manifest = backup_lite(kb.paths, backup, kb.settings)
        live.execute("UPDATE sources SET source_revision='after'")
        live.commit()
    evidence = restore_lite(backup, scratch, kb.settings)
    assert evidence == manifest["evidence"]
    assert evidence["tables"]["g.edges"]["count"] == 1
    assert evidence["tables"]["g.edge_sources"]["count"] == 1
    assert len(evidence["indexes"]["embeddings"]["ranking"]) > 1
    assert evidence["space"]["vector_space_id"] == "test-vector-space"
    assert scalar(scratch / "sources.db", "SELECT source_revision FROM sources") == "committed-in-wal"
    assert scalar(kb.paths.sources_db, "SELECT source_revision FROM sources") == "after"
    before = inspect_consistency(kb.paths, kb.settings, backup=backup)
    assert before["status"] == "healthy", before
    with pytest.raises(FileExistsError):
        restore_lite(backup, scratch, kb.settings)
    with pytest.raises(FileExistsError):
        backup_lite(kb.paths, backup, kb.settings)
    with (backup / "RAG/rag_meta.json").open("a", encoding="utf-8") as f:
        f.write(" ")
    with pytest.raises(ValueError, match="SHA-256"):
        restore_lite(backup, tmp_path / "bad", kb.settings)


def test_consistency_evidence_no_cleanup(kb, tmp_path):
    backup = tmp_path / "snapshot"
    backup_lite(kb.paths, backup, kb.settings)
    with closing(sqlite3.connect(kb.paths.sources_db)) as db, db:
        db.execute("UPDATE sources SET rag_status='failed'")
    with closing(sqlite3.connect(kb.paths.search_cache_db)) as db, db:
        db.execute("""INSERT INTO search_cache
            (cache_key,query_mode,query,normalized_query,result_json,state_hash,created_at,updated_at)
            VALUES ('a','test','x','x','{}','obsolete','x','x')""")
    with patch("core.maintenance.consistency.time.time", return_value=time.time() + 72 * 3600):
        warning = inspect_consistency(kb.paths, kb.settings, backup=backup)
    assert warning["status"] == "warning"
    for key in ("cache_version", "index_backlog", "index_failures", "backup_freshness"):
        assert warning["checks"][key]["status"] == "warning"
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('ghost',' OLD ','ghost')")
        db.execute("UPDATE edges SET target_node_id='absent'")
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('ghost','absent','x')")
        db.execute("UPDATE entity_embeddings SET vector_space_id='alien'")
    error = inspect_consistency(kb.paths, kb.settings, backup=backup)
    assert error["status"] == "error"
    for key in ("orphan_nodes", "orphan_edges", "orphan_chunks", "duplicate_entities", "vector_lag"):
        assert error["checks"][key]["count"] and error["checks"][key]["sample"]
    assert error["checks"]["projection"]["status"] == "error"
    assert scalar(kb.paths.graph_db, "SELECT count(*) FROM nodes WHERE node_id='ghost'") == 1


def test_migrate_and_rollback_scratch(kb, tmp_path):
    new = kb.settings.model_copy(deep=True)
    new.models.embedding = "next"
    new.models.embedding_dimensions = 4
    new.maintenance.model_revision = "v2"
    new.maintenance.vector_space_id = "space2"
    builder = KnowledgeBaseRebuilder(kb.paths.data_dir, kb.external_dir, settings=new)
    with pytest.raises(RebuildError, match="全量"):
        builder.rebuild_changed()
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        with pytest.raises(RebuildError, match="向量空间"):
            builder.rebuild_all()
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch(
            "core.ingest.pipeline.embed",
            side_effect=lambda texts, **kw: EmbeddingResult([[1, 0, 0, 0] for _ in texts], "space2"),
        ),
    ):
        result = builder.rebuild_all()
    assert result["validation"]["space"]["revision"] == "v2"
    old = get_database_paths(result["backup_path"])
    backup_lite(old, tmp_path / "old", kb.settings)
    with pytest.raises(ValueError, match="模型"):
        restore_lite(tmp_path / "old", tmp_path / "mixed", new)
    rollback = restore_lite(tmp_path / "old", tmp_path / "rollback", kb.settings)
    assert rollback["space"]["dimensions"] == 3
    assert rollback["space"]["vector_space_id"] == "test-vector-space"


def test_period_contract_and_deadlines(kb, tmp_path):
    assert len(PERIODS) == 7
    calls = []

    def action(key, control):
        calls.append(key)
        control.check()
        return {"ok": True}

    for _ in range(2):
        assert run_period(tmp_path / "jobs.db", kb.settings, "weekly", "2026-W52", action)["ok"]
    assert calls == ["weekly:2026-W52"]
    with pytest.raises(TimeoutError):
        kb.rebuild_all(deadline=time.monotonic() - 1)
    event = Event()
    event.set()
    with pytest.raises(Cancelled):
        backup_lite(kb.paths, tmp_path / "cancelled", kb.settings, cancel=event)
    assert not (tmp_path / "cancelled").exists()


def test_job_cancel_reaches_rebuild_before_switch(kb):
    entered, release = Event(), Event()

    class Service:
        def rebuild_all(self, *, progress):
            entered.set()
            release.wait(5)
            return kb.rebuild_all(progress=progress)

    manager = MaintenanceJobManager(Service, data_dir=kb.paths.data_dir, settings=kb.settings)
    try:
        job = manager.submit("rebuild_all")
        assert entered.wait(5)
        assert manager.cancel_rebuild(job["job_id"])
        release.set()
        end = time.monotonic() + 5
        while time.monotonic() < end:
            result = manager.get(job["job_id"])
            if result["status"] == "failed":
                break
            time.sleep(0.01)
        assert result["status"] == "failed" and "取消" in result["error"]
        assert not list(kb.paths.data_dir.parent.glob(".live.rebuild-*"))
    finally:
        release.set()
        manager.stop()


def test_consistency_does_not_repair_missing_faiss(kb):
    kb.paths.faiss_index.rename(kb.paths.faiss_index.with_suffix(".held"))
    report = inspect_consistency(kb.paths, kb.settings)
    assert report["status"] == "error" and "FAISS" in report["checks"]["projection"]["detail"]
    assert not kb.paths.faiss_index.exists()


def test_preflight_vector_limit_and_timeout(kb):
    kb.settings.maintenance.vector_capacity = 1
    with pytest.raises(RebuildError, match="向量"):
        kb.rebuild_all()
    kb.settings.maintenance.timeout_seconds = 1
    with pytest.raises(RebuildError, match="单请求超时"):
        kb.rebuild_all()


def test_graph_retry_preserves_committed_chunk_ids(kb):
    with patch("core.ingest.pipeline.embed", side_effect=_embedding):
        with patch("core.ingest.graph_build.chat_structured", side_effect=RuntimeError("offline")):
            with pytest.raises(RebuildError, match="offline"):
                kb.rebuild_all()
        shadow = next(kb.paths.data_dir.parent.glob(".live.rebuild-*"))
        query = "SELECT group_concat(chunk_id) FROM (SELECT chunk_id FROM chunks ORDER BY chunk_id)"
        ids = scalar(shadow / "RAG/rag.db", query)
        assert ids
        with patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")):
            result = kb.rebuild_all()
        assert result["validation"]["entity_vectors"] == 2
        assert scalar(kb.paths.rag_db, query) == ids


def test_unmerged_backup_and_replay(kb, tmp_path):
    paths = kb.paths
    old_edge = scalar(paths.graph_db, "SELECT edge_id FROM edge_sources")
    old_fact = scalar(paths.graph_db, "SELECT fact_id FROM fact_versions WHERE kind='edge'")
    engine = RAGEngine(paths.data_dir, settings=kb.settings)
    engine.maintain_vector_indexes(force=True)
    before = engine.index.ids
    main = paths.faiss_index.read_bytes()
    (kb.external_dir / "old.md").write_text("Old relates Target changed", encoding="utf-8")
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
        patch("core.maintenance.rebuild.inventory", side_effect=AssertionError("增量不应全量哈希")),
    ):
        kb.rebuild_changed()
    assert paths.faiss_index.read_bytes() == main
    query = [[1, 0, 0]]
    expected = engine.search_vectors(query, 30)
    added = engine.index.ids
    assert added and before and added.isdisjoint(before)
    with closing(connect_graph(paths)) as db, db:
        edge, source = db.execute("SELECT edge_id,source_id FROM edge_sources").fetchone()
        assert edge != old_edge
        record_fact(db, kind="edge", subject_id=edge, source_id=source, valid_from="2020-01-01T00:00:00Z")
    facts = _fact_rows(paths)
    assert facts[1]
    report = inspect_consistency(paths, kb.settings)
    assert report["status"] == "warning" and report["checks"]["orphan_facts"]["count"] == 0
    assert report["checks"]["detached_facts"] == dict(status="warning", count=1, sample=old_fact)
    backup = tmp_path / "backup"
    manifest = backup_lite(paths, backup, kb.settings)
    assert sum(k.endswith(".delta-v1.sqlite") for k in manifest["files"]) == 3
    meta = manifest["evidence"]["space"]["manifests"]["embeddings"]
    assert meta["epoch"] and meta["revision"] > 0 and meta["space"] == "test-vector-space"
    assert meta["dimensions"] == 3 and meta["model"] == kb.settings.models.embedding
    scratch = tmp_path / "restored"
    evidence = restore_lite(backup, scratch, kb.settings)
    index = evidence["indexes"]["embeddings"]
    assert index["base"] == index["tombstones"] == len(before)
    assert index["delta"] == index["count"] == len(added)
    restored = get_database_paths(scratch)
    assert "detached_facts" in evidence["warnings"]
    for store in (paths, restored):
        assert _fact_rows(store) == facts
        with closing(connect_graph(store)) as db:
            assert [f["subject_id"] for f in query_facts(db, kind="edge")["items"]] == [edge]
            assert not query_facts(db, mode="history", kind="edge", subject_id=old_edge)["items"]
        with closing(connect_current_graph(store)) as db:
            assert [row[0] for row in db.execute("SELECT edge_id FROM temp.edges")] == [edge]
    assert restored.faiss_index.read_bytes() == main
    manager = FaissIndexManager(restored.faiss_index, 3)
    assert manager.search(query, 30) == expected and manager.ids == added
    with flat_delta.reader(manager.delta_path) as side:
        assert {v for (v,) in side.execute("SELECT id FROM delta WHERE code IS NULL")} == before
    manager.delta_path.rename(manager.delta_path.with_suffix(".held"))
    assert inspect_consistency(restored, kb.settings)["status"] == "error"
    assert not manager.delta_path.exists()
    recovered = RAGEngine(scratch, settings=kb.settings)
    recovered.ensure_index_consistency()
    assert recovered.index.ids == added and recovered.search_vectors(query, 30) == expected
    recovered.maintain_vector_indexes(force=True)
    assert recovered.index.ids == added and recovered.search_vectors(query, 30) == expected


def test_sql_commit_before_delta_publish(kb, tmp_path):
    paths = kb.paths
    engine = RAGEngine(paths.data_dir, settings=kb.settings)
    engine.maintain_vector_indexes(force=True)
    ids = engine.index.ids
    assert len(ids) > 1
    side = engine.index.delta_path
    old = side.read_bytes()
    with closing(connect_rag(paths)) as db, db:
        db.execute(
            "DELETE FROM chunks WHERE chunk_id=(SELECT chunk_id FROM embeddings WHERE vector_id=?)",
            (min(ids),),
        )
    assert inspect_consistency(paths, kb.settings)["status"] == "error"
    manifest = backup_lite(paths, tmp_path / "backup", kb.settings)
    assert manifest["evidence"]["indexes"]["embeddings"]["tombstones"] == 1
    assert side.read_bytes() == old
    restore_lite(tmp_path / "backup", tmp_path / "new", kb.settings)
    assert FaissIndexManager(get_database_paths(tmp_path / "new").faiss_index, 3).ids == ids - {
        min(ids)
    }


def test_legacy_backup_without_sidecars(kb, tmp_path):
    engine = RAGEngine(kb.paths.data_dir, settings=kb.settings)
    engine.maintain_vector_indexes(force=True)
    expected = engine.index.ids
    # 模拟迁移前的纯 IDMap2，保留原文件和旧日志供复查。
    for manager in (engine.index, engine.entity_index, engine.community_index):
        manager.delta_path.rename(manager.delta_path.with_suffix(".held"))
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        db.execute("ALTER TABLE flat_manifest_v1 RENAME TO held_manifest")
        db.execute("ALTER TABLE flat_outbox_v1 RENAME TO held_outbox")
    backup_lite(kb.paths, tmp_path / "backup", kb.settings)
    evidence = restore_lite(tmp_path / "backup", tmp_path / "new", kb.settings)
    assert evidence["space"]["manifests"] == {}
    manager = FaissIndexManager(get_database_paths(tmp_path / "new").faiss_index, 3)
    assert not manager.delta_path.exists() and manager.ids == expected


def test_fts_pending_evidence_and_terms(kb, tmp_path):
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        assert db.execute("SELECT count(*) FROM chunk_nodes WHERE evidence_type='direct'").fetchone()[0]
        db.executescript("""
            UPDATE chunk_nodes SET evidence_type='legacy', weight=0.1,
                char_start=NULL, char_end=NULL, evidence_text=NULL, confidence=NULL
                WHERE rowid=(SELECT min(rowid) FROM chunk_nodes);
            UPDATE chunks SET content=content WHERE rowid=(SELECT min(rowid) FROM chunks);
        """)
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("UPDATE nodes SET aliases='[]' WHERE node_id=(SELECT min(node_id) FROM nodes)")
        assert db.execute("SELECT count(*) FROM node_terms_pending").fetchone()[0] == 1
    checks = inspect_consistency(kb.paths, kb.settings)["checks"]
    assert checks["chunk_nodes_evidence"]["status"] == "healthy"
    assert checks["node_terms_pending"]["status"] == checks["chunk_fts_v1"]["status"] == "warning"
    assert checks["chunk_fts_v1"]["pending"] == 1
    backup_lite(kb.paths, tmp_path / "backup", kb.settings)
    evidence = restore_lite(tmp_path / "backup", tmp_path / "copy", kb.settings)
    assert evidence["fts"]["status"] == "warning"
    assert evidence["tables"]["g.node_terms_pending"]["count"] == 1
    assert evidence["tables"]["source_scan"]["count"] == 1
    assert evidence["tables"]["g.node_terms"]["count"] > 0
    assert evidence["tables"]["g.node_grams"]["count"] > 0
    assert "r.flat_outbox_v1" in evidence["tables"]
    for paths in (kb.paths, get_database_paths(tmp_path / "copy")):
        assert scalar(paths.graph_db, """SELECT count(*) FROM pragma_table_list
            WHERE name IN ('node_terms','node_grams','node_terms_pending') AND wr=1""") == 3
        assert scalar(paths.graph_db, "SELECT count(*) FROM node_terms_pending") == 1
        assert scalar(paths.rag_db, "SELECT pending FROM chunk_fts_v1") == 1
        assert scalar(paths.rag_db, """SELECT count(*) FROM chunk_nodes WHERE evidence_type='legacy'
            AND weight=0.1 AND char_start IS NULL AND char_end IS NULL""") == 1
    # 同构影子代可重建；旧代的未识别字段仍必须阻止有损切换。
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("ALTER TABLE node_terms ADD COLUMN future_field TEXT")
    with pytest.raises(RebuildError, match="词表"):
        kb.rebuild_all()
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        db.execute("UPDATE chunk_nodes SET char_start=9,char_end=2")
        db.execute("DROP TRIGGER chunk_native_update")
    checks = inspect_consistency(kb.paths, kb.settings)["checks"]
    assert checks["chunk_nodes_evidence"]["status"] == checks["chunk_fts_v1"]["status"] == "error"
    assert "chunk_native_update" in checks["chunk_fts_v1"]["invalid"]
    with pytest.raises(ValueError, match="chunk_native_update"):
        backup_lite(kb.paths, tmp_path / "bad", kb.settings)
    assert not (tmp_path / "bad/lite-backup.json").exists()


@pytest.fixture
def synthetic_facts(kb):
    # 仅在本用例的临时库中隔离真实表及其触发器，构造会被真实 CHECK / NOT NULL 拒绝的坏行。
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.executescript("""
            ALTER TABLE fact_status_events RENAME TO held_events;
            ALTER TABLE fact_versions RENAME TO held_versions;
            CREATE TABLE fact_versions(fact_id INTEGER PRIMARY KEY, kind, subject_id, source_id,
                lineage_key, content_hash, valid_from, valid_until, superseded_by, status);
            CREATE TABLE fact_status_events(event_id INTEGER PRIMARY KEY, fact_id, changed_at, old_status, new_status);
            INSERT INTO fact_versions SELECT 1,'node',node_id,source_id,'A',content_hash,NULL,NULL,NULL,'current'
                FROM node_sources LIMIT 1;
        """)
    return kb


def test_fact_bindings_and_events(synthetic_facts, tmp_path):
    kb = synthetic_facts
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.executescript("""
            INSERT INTO fact_versions SELECT 2,'node','old',source_id,'A','old',NULL,NULL,NULL,'historical'
                FROM node_sources LIMIT 1;
            INSERT INTO fact_status_events VALUES(1,2,'2020-01-01','current','historical');
        """)
    backup_lite(kb.paths, tmp_path / "backup", kb.settings)
    evidence = restore_lite(tmp_path / "backup", tmp_path / "copy", kb.settings)
    assert evidence["tables"]["g.fact_versions"]["count"] == 2
    assert evidence["tables"]["g.fact_status_events"]["count"] == 1
    with pytest.raises(RebuildError, match="事实历史"):
        kb.rebuild_all()
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.executescript("""
            UPDATE fact_versions SET superseded_by=2,source_id='orphan',valid_from='2999-01-01',
                valid_until='2000-01-01' WHERE fact_id=1;
            UPDATE fact_versions SET lineage_key='B' WHERE fact_id=2;
            INSERT INTO fact_status_events VALUES(2,99,'2024-02-02','current','disputed');
        """)
    checks = inspect_consistency(kb.paths, kb.settings)["checks"]
    for name in ("orphan_facts", "fact_chain", "fact_interval", "fact_status_events"):
        assert checks[name]["status"] == "error"
    assert checks["orphan_facts"]["count"] == checks["detached_facts"]["count"] == 1
    assert checks["orphan_facts"]["sample"] == 1 and checks["detached_facts"]["sample"] == 2
    assert checks["future_current_candidates"]["status"] == "warning"


def test_exact_summary_and_auxiliary_backlog(kb):
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        node, summary = db.execute("SELECT node_id,summary FROM entity_embeddings LIMIT 1").fetchone()
        text = " " + summary + " "
        db.execute(
            "UPDATE entity_embeddings SET summary=?,summary_hash=? WHERE node_id=?",
            (text, _summary_hash(text), node),
        )
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("UPDATE nodes SET summary=? WHERE node_id=?", (text, node))
    engine = RAGEngine(kb.paths.data_dir, settings=kb.settings)
    assert scalar(kb.paths.rag_db, "SELECT count(*) FROM entity_embeddings") == 2
    assert inspect_consistency(kb.paths, kb.settings)["checks"]["entity_lag"]["count"] == 0
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("UPDATE nodes SET summary=? WHERE node_id=?", (summary, node))
    assert inspect_consistency(kb.paths, kb.settings)["checks"]["entity_lag"]["count"] == 1
    engine.refresh_auxiliary_consistency()
    checks = inspect_consistency(kb.paths, kb.settings)["checks"]
    assert checks["missing_entity_vectors"]["status"] == "warning"
    assert all(item["status"] != "error" for item in checks.values())
    assert checks["entity_flag_lag"]["count"] == 0


def test_resources_and_scan_metadata(kb, tmp_path):
    config = kb.settings
    for resource in ("磁盘", "内存", "连接"):
        with (
            patch("core.maintenance.capacity.shutil.disk_usage") as disk,
            patch(
                "core.maintenance.capacity.available_memory",
                return_value=0 if resource == "内存" else 1 << 40,
            ),
        ):
            disk.return_value.free = 0 if resource == "磁盘" else 1 << 40
            config.maintenance.connection_limit = 1 if resource == "连接" else 16
            with pytest.raises(RebuildError, match=resource):
                backup_lite(kb.paths, tmp_path / "blocked", config)
            assert not (tmp_path / "blocked").exists()
    config.maintenance.connection_limit = 16
    with closing(sqlite3.connect(kb.paths.sources_db)) as db, db:
        db.execute("UPDATE source_scan SET original_stamp='stamp',original_digest='origin'")
        db.execute("UPDATE sources SET origin_size=23,origin_hash='origin',source_metadata_json='{}'")
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        kb.rebuild_all()
    assert scalar(kb.paths.sources_db, "SELECT original_stamp FROM source_scan") == "stamp"
    assert scalar(kb.paths.sources_db, "SELECT origin_size FROM sources") == 23
    assert (
        scalar(
            kb.paths.sources_db,
            "SELECT count(*) FROM sources JOIN source_scan USING(source_id) WHERE content_hash=scanned_hash",
        )
        == 1
    )
    assert (
        estimate(Workload(1, 3000000, incremental=True, batch_vectors=3), AppConfig())["peak_memory"]
        < 1 << 30
    )


def test_duplicate_base_ids_even_with_matching_hash(kb):
    from core.rag.flat_file import digest

    engine = RAGEngine(kb.paths.data_dir, settings=kb.settings)
    engine.maintain_vector_indexes(force=True)
    index = engine.index
    ids, codes = next(index.flat.blocks(10))
    assert len(ids) >= 2
    index.flat.append(index.flat.count(), 0, [ids[0], ids[0]], codes[:2 * index.flat.stride])
    sha = digest(index.index_path)
    with closing(sqlite3.connect(kb.paths.rag_db)) as db, db:
        db.execute("UPDATE flat_manifest_v1 SET sha=? WHERE kind='embeddings'", (sha,))
    with closing(sqlite3.connect(index.delta_path)) as db, db:
        db.execute("UPDATE manifest SET value=json_set(value,'$.sha',?)", (sha,))
    assert inspect_consistency(kb.paths, kb.settings)["checks"]["projection"]["status"] == "error"


@pytest.mark.parametrize("damage", ["extra_manifest", "extra_tombstone", "bad_blob"])
def test_invalid_delta_is_never_repaired_by_inspection(kb, damage):
    side = kb.paths.faiss_index.with_suffix(".delta-v1.sqlite")
    with closing(sqlite3.connect(side)) as db, db:
        if damage == "extra_manifest":
            db.execute("INSERT INTO manifest SELECT 2,value FROM manifest WHERE id=1")
        elif damage == "extra_tombstone":
            db.execute("INSERT INTO delta VALUES(99999,NULL)")
        else:
            assert db.execute("UPDATE delta SET code=x'01' WHERE code IS NOT NULL").rowcount > 0
    before = side.read_bytes()
    with (
        patch.object(FaissIndexManager, "ensure", side_effect=AssertionError),
        patch.object(FaissIndexManager, "compact", side_effect=AssertionError),
    ):
        result = inspect_consistency(kb.paths, kb.settings)
    assert side.read_bytes() == before
    assert result["status"] == "error"


def test_synthetic_fact_chain_null_successor(synthetic_facts):
    kb = synthetic_facts
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.executescript("""
            INSERT INTO fact_status_events VALUES(1,1,'2020-01-01',NULL,'current');
            INSERT INTO fact_status_events VALUES(2,1,'2020-01-02',NULL,'current');
        """)
    events = inspect_consistency(kb.paths, kb.settings)["checks"]["fact_status_events"]
    assert events["count"] == 1 and events["sample"] == 1
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        db.execute("UPDATE fact_status_events SET old_status='current' WHERE event_id=2")
    assert inspect_consistency(kb.paths, kb.settings)["checks"]["fact_status_events"]["count"] == 0


def test_missing_posting_not_hidden_by_other_rows(kb):
    with closing(sqlite3.connect(kb.paths.graph_db)) as db, db:
        assert db.execute("DELETE FROM node_grams WHERE gram=(SELECT min(gram) FROM node_grams)").rowcount
    checks = inspect_consistency(kb.paths, kb.settings)["checks"]
    assert checks["node_grams"]["status"] == "error"


def test_incremental_reads_only_changed_body(kb, monkeypatch):
    from test_incremental_scan import _watch

    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        changed = kb.external_dir / "new.md"
        changed.write_text("Old relates Target", encoding="utf-8")
        kb.rebuild_changed()
        changed.write_text("Old relates Target twice", encoding="utf-8")
        reads = _watch(monkeypatch, kb.external_dir)
        assert kb.rebuild_changed()["processed"] == 1
        assert set(reads) == {"new.md"}


def test_unpublished_deletes_and_inserts_all_indexes(kb, tmp_path):
    paths = kb.paths
    engine = RAGEngine(paths.data_dir, settings=kb.settings, embedder=_embedding)
    with closing(sqlite3.connect(paths.graph_db)) as db, db:
        db.execute("INSERT INTO groups(group_id,summary) VALUES('g','summary')")
    engine.sync_community_vectors([("g", "summary")])
    engine.maintain_vector_indexes(force=True)
    managers = (engine.index, engine.entity_index, engine.community_index)
    before = {m.table: m.ids for m in managers}
    sides = {m.table: m.delta_path.read_bytes() for m in managers}
    with closing(connect_rag(paths)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for table, ids in before.items():
            # 一次 SQL 提交，三种向量各换一个 ID，故意不发布 delta；总量完全不变。
            db.execute(f"UPDATE {table} SET vector_id=? WHERE vector_id=?", (max(ids) + 1, min(ids)))
    assert inspect_consistency(paths, kb.settings)["status"] == "error"
    backup = tmp_path / "backup"
    manifest = backup_lite(paths, backup, kb.settings)
    target = tmp_path / "copy"
    evidence = restore_lite(backup, target, kb.settings)
    assert evidence == manifest["evidence"]
    for m in managers:
        ids = before[m.table]
        stats = evidence["indexes"][m.table]
        assert stats["base"] == stats["count"] == len(ids)
        assert stats["tombstones"] == stats["delta"] == 1
        assert m.delta_path.read_bytes() == sides[m.table]
        restored = FaissIndexManager(target / m.index_path.relative_to(paths.data_dir), 3)
        assert restored.ids == (ids - {min(ids)}) | {max(ids) + 1}
        assert {i for i, _ in restored.search([[1, 0, 0]], len(ids) + 1)[0]} == restored.ids


def test_service_incremental_skips_unchanged_original_and_markdown(tmp_path, monkeypatch):
    from core.service import KnowledgeBaseService
    from test_incremental_scan import _watch

    root = tmp_path / "external"
    service = KnowledgeBaseService(
        data_dir=tmp_path / "store", external_dir=root / "markdown", settings=_settings(tmp_path)
    )
    unchanged = None
    for name in ("a.md", "b.md"):
        source = tmp_path / name
        source.write_text("Old relates Target " + name, encoding="utf-8")
        document = service.import_document(source, ingest_after_import=False)
        if name == "a.md":
            unchanged = document["markdown_relative_path"]
    with (
        patch("core.ingest.graph_build.chat_structured", return_value=_draft("Old")),
        patch("core.ingest.pipeline.embed", side_effect=_embedding),
    ):
        assert service.rebuild_knowledge_base()["processed"] == 2
        (root / "originals/b.md").write_text("Old relates Target twice", encoding="utf-8")
        reads = _watch(monkeypatch, root)
        assert service.rebuild_knowledge_base()["processed"] == 1
        assert "originals/a.md" not in reads and reads["originals/b.md"] > 0
        assert f"markdown/{unchanged}" not in reads
