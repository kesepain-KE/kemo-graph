"""只在临时根运行的 Lite 来源仓储契约与故障注入。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
import hashlib
from pathlib import Path
import shutil
import sqlite3
from time import monotonic
from typing import get_protocol_members

import pytest

from core.settings import AppConfig
from core.storage.contracts import TABLES
from core.storage.contracts.repository import (
    Boundary, Change, Cursor, Job, JobEvent, RevisionChanged, Scan, Source, SourceFilter,
    SourceRepository, Space, Step, StorageError, TransitionResult, Window,
)
from core.storage.facade import LiteStore
from core.storage.lite_repository import LiteSourceRepository, LiteSourceUnitOfWork
from core.storage.lite_repository import revision, sources, unit_of_work
from core.storage.locks import get_knowledge_base_lock
from core.storage.paths import get_database_paths
from core.storage.schema import initialize_databases

AT = "2026-12-26T00:00:00.123456Z"
ALL = SourceFilter()
ACTIVE = SourceFilter(status="active")


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(unit_of_work, "now_iso", lambda: AT)
    monkeypatch.setattr(sources, "now_iso", lambda: AT)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "合成 #1 %"


@pytest.fixture
def store(root):
    with LiteSourceUnitOfWork.open(AppConfig(), root) as uow:
        uow.initialize()
        yield uow


def source(id, **changes):
    return replace(Source(source_id=id, original_path=f"原件/{id}.txt", library_path=f"{id}.txt",
                          relative_path=f"{id}.md", path_hash=f"path:{id}", content_hash=f"h:{id}"),
                   **changes)


def step(id="a", pipe="graph", pos=0):
    return Step(source_id=id, pipeline=pipe, position=pos, step="read", label="读取",
                content_hash=f"h:{id}", status="processing", started_at=AT)


def change(id="a", pipe="graph", **changes):
    return replace(Change(id=id, hash=f"h:{id}", pipeline=pipe, prior="processing", next="ready"),
                   **changes)


def job(id, status="running"):
    return Job(job_id=id, kind="ingest", status=status, detail="任务", created_at=AT, updated_at=AT)


def event(id, key):
    return JobEvent(job_id=id, event_id=key, message="事件", created_at=AT)


def seed(store, *rows):
    with store.source_write() as tx:
        for row in rows:
            tx.sources.put(row)
        tx.publish()


def hashes(root):
    return {path.relative_to(root): hashlib.sha256(path.read_bytes()).hexdigest()
            for pattern in ("*", "*/*", "*/*/*") for path in root.glob(pattern) if path.is_file()}


def test_lifecycle_and_scope(root):
    methods = get_protocol_members(SourceRepository)
    assert len(methods) == 18
    assert methods == {name for name in vars(LiteSourceRepository) if not name.startswith("_")}
    with pytest.raises(StorageError), LiteSourceUnitOfWork.open(AppConfig(storage={"backend": "postgresql"}), root):
        pytest.fail()
    with LiteSourceUnitOfWork.open(AppConfig(), root) as store:
        assert not store.initialized()
        with pytest.raises(StorageError):
            store.revisions()
        with pytest.raises(StorageError), store.source_write():
            pytest.fail()
        assert not root.exists()
        first = store.initialize()
        assert first == store.initialize() == store.revisions()
        assert store.initialized()
        assert not hasattr(store, "write") and not hasattr(store, "snapshot")
    paths = get_database_paths(root)
    assert LiteStore(paths).revisions() == first
    with LiteSourceUnitOfWork.open(AppConfig(), root) as reopened:
        assert reopened.revisions() == first
        with closing(sqlite3.connect(paths.sources_db)) as db:
            assert {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")} == (
                set(TABLES["sources"]) | {"kg_revision"}
            )
        with closing(sqlite3.connect(paths.graph_db)) as db, db:
            db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('n','k','s')")
        with closing(sqlite3.connect(paths.rag_db)) as db, db:
            db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('c','s','text')")
            db.execute("INSERT INTO embeddings(chunk_id,source_id,vector_blob,dimensions,model_name,"
                       "vector_space_id) VALUES('c','s',x'00000000',1,'test','local')")
        current = reopened.revisions()
        assert current == LiteStore(paths).revisions()
        assert current.graph > first.graph and current.rag > first.rag and current.vector > first.vector
        assert current.sources == first.sources and current.store == first.store


@pytest.mark.parametrize("file,sql", [
    ("sources.db", "ALTER TABLE maintenance_jobs RENAME TO missing"),
    ("Graph/graph.db", "DELETE FROM kg_revision"),
    ("RAG/rag.db", "ALTER TABLE embeddings RENAME TO missing"),
])
def test_incomplete_database(store, root, file, sql):
    with closing(sqlite3.connect(root / file)) as db, db:
        db.execute(sql)
    before = hashes(root)
    assert not store.initialized()
    assert hashes(root) == before


def test_legacy_probe_does_not_migrate(root):
    initialize_databases(root, AppConfig())
    before = hashes(root)
    with LiteSourceUnitOfWork.open(AppConfig(), root, read_only=True) as ro:
        assert not ro.initialized()
        with pytest.raises(StorageError):
            ro.revisions()
    assert hashes(root) == before


def _wal_writer(stack, path):
    db = stack.enter_context(closing(sqlite3.connect(path)))
    assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    db.execute("UPDATE kg_revision SET version=version+1 WHERE id=1")
    db.commit()
    assert Path(str(path) + "-wal").stat().st_size > 0
    assert Path(str(path) + "-shm").is_file()
    return db


def test_initialized_reads_live_wal_without_file_changes(store, root):
    old = store.revisions()
    paths = get_database_paths(root)
    with ExitStack() as stack:
        for path in (paths.sources_db, paths.graph_db, paths.rag_db):
            _wal_writer(stack, path)
        before = hashes(root)
        assert store.initialized()
        assert hashes(root) == before
        assert store.revisions() == replace(old, sources=old.sources + 1, graph=old.graph + 1,
                                            rag=old.rag + 1)
        assert hashes(root) == before


def test_portable_rejects_nonempty_wal_without_file_changes(store, root):
    with ExitStack() as stack, LiteSourceUnitOfWork.open(AppConfig(), root, read_only=True) as ro:
        _wal_writer(stack, root / "RAG/rag.db")
        before = hashes(root)
        assert not ro.initialized()
        with pytest.raises(StorageError, match="日志"):
            ro.revisions()
        with pytest.raises(StorageError, match="日志"), ro.source_snapshot():
            pytest.fail()
        assert hashes(root) == before


def test_probe_rejects_wal_without_shm_without_creating_files(store, root, tmp_path):
    copy = tmp_path / "缺失共享内存"
    with ExitStack() as stack:
        _wal_writer(stack, root / "sources.db")
        shutil.copytree(root, copy, ignore=shutil.ignore_patterns("*-shm"))
    before = hashes(copy)
    assert Path("sources.db-wal") in before and Path("sources.db-shm") not in before
    with LiteSourceUnitOfWork.open(AppConfig(), copy) as probe:
        assert not probe.initialized()
        with pytest.raises(StorageError):
            probe.revisions()
    assert hashes(copy) == before


def test_portable_and_pin(store, root):
    with store.source_write() as tx:
        tx.sources.put(source("a", graph_status="processing"))
        tx.sources.put_job(job("j"))
        tx.sources.progress(step())
        tx.publish()
    with closing(sqlite3.connect(root / "sources.db")) as db:
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
    before = hashes(root)
    with LiteSourceUnitOfWork.open(AppConfig(), root, read_only=True) as ro:
        assert ro.initialized()
        rev = ro.revisions()
        with ro.source_snapshot(rev, "2026-12-26T08:00:00+08:00") as snap:
            assert snap.pin.at == "2026-12-26T00:00:00.000000Z"
            assert snap.pin.boundary == Boundary() and snap.pin.projections == {} and snap.pin.gate == 0
            assert snap.sources.job("j") == job("j")
            assert snap.sources.page(ACTIVE, Window(limit=10)).builds == (step(),)
            assert snap.sources.processing(frozenset({"graph"}))
            assert snap.sources.scans(["a"]) == ()
            with pytest.raises(StorageError):
                snap.sources.put_scans([Scan(source_id="a")])
            assert hashes(root) == before
        ro.verify(snap.pin)
        with pytest.raises(ValueError):
            ro.verify(snap.pin, (Space(rev.store, "embeddings", "v", "m", 1),))
        with pytest.raises(StorageError):
            ro.initialize()
        with pytest.raises(StorageError), ro.source_write():
            pytest.fail()
    assert hashes(root) == before


def test_snapshot_is_anchored_and_stale_pin_rejected(store, root):
    seed(store, source("a"), source("b"))
    with closing(sqlite3.connect(root / "sources.db")) as db:
        db.execute("PRAGMA journal_mode=WAL")
        with store.source_snapshot(at=AT) as old:
            assert old.pin.at == AT
            seed(store, source("c"))
            assert old.sources.count(ALL) == 2
            cursor = old.sources.page(ALL, Window(limit=1)).page.after
            with pytest.raises(StorageError):
                old.sources.put(source("d"))
        with pytest.raises(RevisionChanged) as caught:
            store.verify(old.pin)
        assert caught.value.current == store.revisions() and caught.value.expected == old.pin.rev
        for cm in (store.source_write, store.source_snapshot):
            with pytest.raises(RevisionChanged), cm(expected=old.pin.rev):
                pytest.fail()
        with store.source_snapshot() as current, pytest.raises(RevisionChanged):
            current.sources.page(ALL, Window(limit=1, after=cursor))


def test_deadlines_and_lock(store, root, monkeypatch):
    for cm in (store.source_write, store.source_snapshot):
        with pytest.raises(StorageError), cm(deadline=monotonic() - 1):
            pytest.fail()

    def blocked():
        with pytest.raises(StorageError), store.source_write(deadline=monotonic() + .05):
            pytest.fail()

    with ThreadPoolExecutor(max_workers=1) as pool, get_knowledge_base_lock(root):
        pool.submit(blocked).result(timeout=3)
    with closing(sqlite3.connect(root / "sources.db")) as db:
        db.execute("BEGIN IMMEDIATE")
        blocked()
        db.rollback()
    seed(store, source("a"), source("b"))
    with store.source_snapshot() as snap:
        iterator = snap.sources.stream(ALL, batch=1)
        assert next(iterator) == source("a")
        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(StorageError):
            pool.submit(snap.sources.get, "a").result(timeout=3)
        with ThreadPoolExecutor(max_workers=1) as pool, pytest.raises(StorageError):
            pool.submit(next, iterator).result(timeout=3)
        db = snap.sources._tx.db
    assert list(iterator) == []
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute("SELECT 1")
    with pytest.raises(StorageError):
        snap.sources.get("a")
    with store.source_write() as tx:
        with monkeypatch.context() as clock:
            clock.setattr(revision, "monotonic", lambda: float("inf"))
            with pytest.raises(StorageError):
                tx.sources.put_scans([Scan(source_id="a")])
            with pytest.raises(StorageError):
                tx.sources.lookup("source_id", ["a"])


def test_expired_publication_and_failed_savepoint_marker(store, monkeypatch):
    before = store.revisions()
    with monkeypatch.context() as clock, pytest.raises(StorageError), store.source_write() as tx:
        tx.sources.put(source("a"))
        tx.publish()
        clock.setattr(revision, "monotonic", lambda: float("inf"))
    with store.source_write() as tx:
        tx.sources.put(source("b"))
        with pytest.raises(ValueError), tx.savepoint():
            tx.publish()
            raise ValueError()
    assert store.revisions() == before


def test_publication_and_nested_savepoints(store):
    rev = store.revisions()
    with store.source_write(expected=rev) as tx:
        tx.sources.put(source("no"))
    with pytest.raises(RuntimeError, match="cancel"), store.source_write() as tx:
        tx.sources.put(source("cancel"))
        tx.publish()
        raise RuntimeError("cancel")
    with store.source_write() as tx:
        with tx.savepoint():
            tx.sources.put(source("inner"))
    assert store.revisions() == rev
    with store.source_write(expected=rev) as tx:
        tx.sources.put(source("a"))
        with pytest.raises(ValueError), tx.savepoint():
            tx.sources.put(source("b"))
            with tx.savepoint():
                tx.sources.put(source("c"))
            raise ValueError()
        assert tx.sources.get("b") is tx.sources.get("c") is None
        with tx.savepoint():
            with pytest.raises(StorageError), tx.savepoint():
                tx.sources.put(source("a"))
            tx.sources.put(source("d"))
        tx.publish()
    with store.source_snapshot() as snap:
        assert tuple(snap.sources.stream(ALL, 1)) == (source("a"), source("d"))
    with pytest.raises(StorageError):
        tx.publish()
    for kw in ({"key": "id"}, {"request_hash": "x"}):
        with pytest.raises(ValueError), store.source_write(**kw):
            pytest.fail()
    with pytest.raises(ValueError), store.source_write() as tx:
        tx.publish({"ok": True})


def test_source_roundtrip_conflicts_and_lookup(store):
    row = source("a", graph_hash="g", rag_hash="r", graph_status=None, rag_status="ready",
                 original_path="  原始/../x  ", origin_hash="o", origin_size=2**60+1,
                 origin_modified_at=" raw ", source_uri="test://A", source_type="文档",
                 source_revision="01", source_updated_at="y", source_metadata_json=" {原样  ",
                 external_content_hash="e", last_synced_at="旧时间", created_at="c", updated_at="u")
    b = source("b", source_uri="test://B")
    seed(store, b, row)
    with store.source_write() as tx:
        repo = tx.sources
        assert repo.get("missing") is None and repo.get("a") == row
        for field in ("source_id", "library_path", "path_hash", "relative_path", "source_uri"):
            key = getattr(row, field)
            assert repo.lookup(field, [key, "missing", getattr(b, field), key]) == (row, b)
            assert repo.lookup(field, []) == ()
            if field != "relative_path":
                with pytest.raises(StorageError):
                    repo.put(replace(source("c"), **{field: key}))
        with pytest.raises(ValueError):
            repo.lookup("original_path", [])
        for bad in (None, "", "old"):
            with pytest.raises(StorageError):
                repo.put(replace(row, content_hash="new"), previous_hash=bad)
        with pytest.raises(StorageError):
            repo.put(source("missing"), previous_hash="h:missing")
        with pytest.raises(StorageError):
            repo.put(replace(row, source_uri=b.source_uri), previous_hash=row.content_hash)
        assert repo.get("a") == row
        new = replace(row, content_hash="new", updated_at="raw time")
        assert repo.put(new, row.content_hash) == new
        tx.publish()
    with store.source_snapshot() as snap:
        assert snap.sources.get("a") == new


def test_filters_order_cursor_summary_and_steps(store, root):
    a = source("a", library_path="A%_/one_.txt", relative_path="目录/k.md",
               graph_status="ready", rag_status="failed", source_uri="test://a")
    b = source("b", library_path="ABC/one1.txt", relative_path="目录/k.md",
               graph_status="processing", rag_status="ready")
    c = source("c", library_path=None, original_path="unique.txt", relative_path="flat.md")
    d = source("d", library_path="root.txt", relative_path="sub/doc.md", exists_status="deleted",
               rag_status="processing")
    seed(store, d, c, b, a)
    with store.source_write() as tx:
        tx.sources.progress(step("a"))
        tx.publish()
    with store.source_snapshot() as snap:
        repo = snap.sources
        f = SourceFilter(status="active", directory="A%_/", search=" ONE_ ", graph_status="ready",
                         rag_status="failed", failed_only=True, external=True, paths=("目录/k.md",))
        result = repo.page(f, Window(limit=1), True)
        assert result.page.items == (a,) and result.page.total == 1 and not result.page.more
        assert result.page.rev == snap.pin.rev and result.builds == (step(),)
        assert result.summary.values == dict(total_active=3, pending_documents=1, needs_rebuild_documents=2,
            graph_pending=1, graph_processing=1, graph_ready=1, graph_failed=0,
            rag_pending=1, rag_processing=0, rag_ready=1, rag_failed=1)
        for opts, rows in [
            ({}, (c, a, b, d)), (dict(directory=""), (d,)), (dict(directory="A%_"), (a,)),
            (dict(search="one_"), (a,)), (dict(search="unique"), (c,)), (dict(search="目录"), ()),
            (dict(status="pending"), (c,)), (dict(paths=()), ()), (dict(external=False), (c, b, d)),
            (dict(paths=["目录/k.md"]), (a, b)), (dict(failed_only=True), (a,)),
            (dict(graph_status="all", rag_status="ready"), (b,)),
        ]:
            query = SourceFilter(**opts)
            assert repo.count(query) == len(rows)
            assert tuple(repo.stream(query, batch=2)) == rows
            assert repo.page(query, Window(limit=5)).page.items == rows
        assert not repo.processing(frozenset())
        assert not repo.processing(frozenset({"rag"}))
        assert repo.processing(frozenset({"graph", "rag"}))
        assert repo.count(SourceFilter(paths=["目录/k.md", *map(str, range(40_000))])) == 2
        for query, keys in [(ALL, ("active", "目录/k.md", "a")), (ACTIVE, ("目录/k.md", "a"))]:
            page = repo.page(query, Window(limit=2)).page
            assert page.items == (c, a) and page.more
            assert page.after == Cursor(revision=snap.pin.rev, order="binary", keys=keys)
            nxt = repo.page(query, Window(limit=2, after=page.after)).page
            assert nxt == repo.page(query, Window(limit=2, offset=2)).page
            assert nxt.total == page.total and not nxt.more and nxt.after is None
        for window in [Window(limit=0), Window(limit=True), Window(limit=101), Window(limit=1, offset=-1),
                       Window(limit=1, offset=1, after=page.after), Window(limit=2, after=page.after)]:
            with pytest.raises(ValueError):
                repo.page(ALL, window)
        for query in [SourceFilter(status="x"), SourceFilter(directory="../bad"), SourceFilter(rag_status="x")]:
            with pytest.raises(ValueError):
                repo.count(query)
        with pytest.raises(ValueError):
            repo.stream(ALL, 0)
    with LiteSourceUnitOfWork.open(AppConfig(), root, True) as ro, ro.source_snapshot() as snap:
        assert tuple(snap.sources.stream(SourceFilter(directory=""))) == (c,)
        assert snap.sources.count(SourceFilter(search="目录")) == 2
        assert snap.sources.count(SourceFilter(search="one_")) == 1
        assert snap.sources.count(SourceFilter(search="unique")) == 0


def test_legacy_null_order_and_empty_summary(store):
    a, b = source("a", exists_status=None), source("b", exists_status=None)
    c = source("c", exists_status="deleted")
    seed(store, c, b, a)
    with store.source_snapshot() as snap:
        repo = snap.sources
        first = repo.page(ALL, Window(limit=1), True)
        assert first.page.items == (a,)
        assert set(first.summary.values.values()) == {0}
        assert repo.page(ALL, Window(limit=2, after=first.page.after)).page.items == (b, c)


def test_scans_schema_merge_and_native_revision(store, root):
    seed(store, source("a"), source("b"))
    original = Scan(source_id="a", mtime_ns=2**60+1, file_id="file", size_bytes=123,
                    graph_signature="g", rag_signature="r", original_stamp=" 原样:123 ",
                    original_digest="d", scanned_hash="h")
    old = store.revisions()
    with store.source_write() as tx:
        assert tx.sources.put_scans([]) == 0
        assert tx.sources.scans(["a"]) == ()
        assert tx.sources.put_scans([original]) == 1
    assert store.revisions() == old
    with closing(sqlite3.connect(root / "sources.db")) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='source_scan'").fetchone()
    other = Scan(source_id="b", original_stamp="stamp")
    with store.source_write() as tx:
        assert tx.sources.put_scans([original, other]) == 2
        tx.publish()
    inserted = store.revisions()
    assert inserted.sources > old.sources
    with store.source_write() as tx:
        assert tx.sources.put_scans([Scan(source_id="a", graph_signature="g2", size_bytes=0)]) == 1
        tx.publish()
    updated = store.revisions()
    assert updated.sources > inserted.sources
    with store.source_snapshot() as snap:
        assert snap.sources.scans([]) == ()
        assert snap.sources.scans(["b", "absent", "a", "b"]) == (
            other, replace(original, graph_signature="g2", size_bytes=0))
    with closing(sqlite3.connect(root / "sources.db")) as db, db:
        assert {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")} == (
            set(TABLES["sources"]) | {"kg_revision", "source_scan"})
        db.execute("DELETE FROM source_scan WHERE source_id='b'")
    assert store.revisions().sources > updated.sources


def test_existing_scan_gets_triggers_at_initialization(root):
    from core.ingest.scan import _SCAN_SCHEMA
    paths = initialize_databases(root, AppConfig())
    with closing(sqlite3.connect(paths.sources_db)) as db, db:
        db.execute(_SCAN_SCHEMA)
    with LiteSourceUnitOfWork.open(AppConfig(), root) as store:
        store.initialize()
        seed(store, source("a"))
        old = store.revisions()
        with closing(sqlite3.connect(paths.sources_db)) as db, db:
            db.execute("INSERT INTO source_scan(source_id) VALUES('a')")
        assert store.revisions().sources > old.sources


def test_transition_validation_no_dml_and_success(store):
    seed(store, source("b", graph_status="processing", rag_status="processing"),
         source("a", graph_status=None, rag_status="processing"))
    with store.source_write() as tx:
        repo = tx.sources
        log = []
        tx._session.db.set_trace_callback(log.append)
        assert repo.transition([]) == TransitionResult(updated_ids=(), conflict_ids=(), items=())
        for changes in [[change(), change()], [change(pipe="bad")], [change(prior="unknown")],
                        [change(next=None)], [change(next="done")]]:
            with pytest.raises(ValueError):
                repo.transition(changes)
        assert log == []
        tx._session.db.set_trace_callback(None)
        repo.put_scans([Scan(source_id="b", graph_signature="g", rag_signature="r")])
        batch = [change("b", signature="g"), change("a", "rag"), change("b", "rag", signature="r")]
        result = repo.transition(batch)
        assert result.updated_ids == ("b", "a") and result.conflict_ids == ()
        assert [(i.id, i.pipeline, i.prior, i.next, i.actual, i.reason) for i in result.items] == [
            (c.id, c.pipeline, c.prior, c.next, c.prior, None) for c in batch]
        assert repo.transition([change("b", prior="ready")]).updated_ids == ("b",)
        assert repo.transition([change("a", prior=None, next="processing")]).updated_ids == ("a",)
        tx.publish()
    with store.source_snapshot() as snap:
        a, b = snap.sources.lookup("source_id", ["a", "b"])
        assert a.rag_hash == a.content_hash and a.graph_hash is None and a.graph_status == "processing"
        assert b.graph_status == b.rag_status == "ready" and b.graph_hash == b.rag_hash == b.content_hash
        assert b.updated_at == AT


def test_preconditions_poison_whole_write(store):
    seed(store, source("a", graph_status="processing"), source("b", graph_status=None),
         source("c", exists_status="deleted"), source("d"))
    before = store.revisions()
    with store.source_write() as tx:
        tx.sources.progress(step())
        tx.publish()
        with tx.savepoint():
            batch = [change(), change("b"), change("missing"), change("c", hash="old"),
                     change("d", hash="old"), change("b", "rag", prior="pending", signature="x")]
            result = tx.sources.transition(batch)
        assert result.updated_ids == () and result.conflict_ids == ("b", "missing", "c", "d")
        assert [i.reason for i in result.items] == [
            "batch_aborted", "status_mismatch", "missing", "inactive", "hash_mismatch", "signature_mismatch"]
        assert [i.actual for i in result.items] == ["processing", None, None, "pending", "pending", "pending"]
        assert tx.sources.get("a").graph_status == "processing"
        tx.publish()
    assert store.revisions() == before
    with store.source_snapshot() as snap:
        assert snap.sources.steps(["a"]) == ()
    with store.source_write() as tx:
        tx.sources.put_scans([Scan(source_id="a", graph_signature="g")])
        result = tx.sources.transition([change(signature="bad"), change("d", prior="pending", signature="x"),
                                        change("a", "rag", prior=None)])
        assert [i.reason for i in result.items] == ["signature_mismatch", "signature_mismatch", "status_mismatch"]
        tx.publish()
    assert store.revisions() == before


@pytest.mark.parametrize("trigger", [
    "BEFORE UPDATE OF rag_status ON sources WHEN NEW.source_id='b' BEGIN SELECT RAISE(IGNORE); END",
    "AFTER UPDATE OF rag_status ON sources WHEN NEW.source_id='b' BEGIN "
    "UPDATE sources SET rag_hash='wrong' WHERE source_id='b'; END",
    "BEFORE UPDATE OF rag_status ON sources WHEN NEW.source_id='b' BEGIN SELECT RAISE(ABORT,'fault'); END",
])
def test_transition_write_mismatch_and_driver_failure(store, root, trigger):
    a = source("a", rag_status="processing")
    b = source("b", graph_status="processing", rag_status="processing")
    seed(store, a, b)
    with closing(sqlite3.connect(root / "sources.db")) as db, db:
        db.execute("CREATE TRIGGER fault " + trigger)
    before = store.revisions()
    with store.source_write() as tx:
        tx.sources.progress(step())
        batch = [change("b"), change("a", "rag"), change("b", "rag")]
        if "ABORT" in trigger:
            with pytest.raises(StorageError):
                tx.sources.transition(batch)
        else:
            result = tx.sources.transition(batch)
            assert result.updated_ids == () and result.conflict_ids == ("b",)
            assert [i.reason for i in result.items] == ["batch_aborted", "batch_aborted", "write_mismatch"]
            assert result.items[-1].actual == "processing"
        assert tx.sources.lookup("source_id", ["a", "b"]) == (a, b)
        tx.publish()
    assert store.revisions() == before
    with store.source_snapshot() as snap:
        assert snap.sources.lookup("source_id", ["a", "b"]) == (a, b)
        assert not snap.sources.steps(["a"])


def test_unreliable_mismatch_recheck_raises_and_aborts(store, monkeypatch):
    seed(store, source("a", graph_status="processing"))
    before = store.revisions()
    with store.source_write() as tx:
        tx.sources.progress(step())
        repo = tx.sources
        read = repo._states
        calls = 0

        def inconsistent_read(*args):
            nonlocal calls
            calls += 1
            return {} if calls == 3 else read(*args)

        monkeypatch.setattr(repo, "_apply", lambda *args: False)
        monkeypatch.setattr(repo, "_states", inconsistent_read)
        with pytest.raises(StorageError, match="无法可靠定位"):
            repo.transition([change()])
        tx.publish()
    assert calls == 3 and store.revisions() == before


def test_progress_reset_upsert_tombstone(store):
    seed(store, source("a"), source("b"))
    with store.source_write() as tx:
        repo = tx.sources
        assert repo.steps([]) == ()
        for item in (step("a", "rag"), step("a", pos=1), step(), step("b")):
            repo.progress(item)
        finished = replace(step(), step="new", label="结束", content_hash="x", error="原文",
                           status="failed", started_at="t", finished_at=AT)
        repo.progress(finished)
        assert repo.steps(["b", "a", "b"]) == (step("b"), finished, step(pos=1), step("a", "rag"))
        repo.progress(step(), reset=True)
        assert not repo.tombstone("a", "wrong") and not repo.tombstone("missing", "h")
        assert repo.tombstone("a", "h:a") and not repo.tombstone("a", "h:a")
        tx.publish()
    with store.source_snapshot() as snap:
        assert snap.sources.steps(["a"]) == (step(), step("a", "rag"))
        assert snap.sources.get("a") == source("a", exists_status="deleted", updated_at=AT)


def test_jobs_events_cas_and_prune(store):
    with store.source_write() as tx:
        tx.sources.put_job(job("rollback"), event=event("rollback", "unused"))
    with store.source_write() as tx:
        repo = tx.sources
        assert repo.job("rollback") is None and repo.events(["rollback"]) == repo.events([]) == ()
        repo.put_job(job("a"), event=event("a", "2"))
        repo.put_job(job("a"), "running", event("a", "1"))
        done = replace(job("a", "completed"), progress=1, result_json=" {raw", finished_at=AT)
        assert repo.put_job(done, "running", replace(event("a", "0"), created_at="later")) == done
        repo.put_job(job("b", "failed"), event=event("b", "3"))
        repo.put_job(job("c"))
        repo.put_job(replace(job("d", "queued"), created_at="2001"))
        with pytest.raises(StorageError):
            repo.put_job(job("a"), "running", event("a", "bad"))
        with pytest.raises(StorageError):
            repo.put_job(job("a"))
        with pytest.raises(StorageError):
            repo.put_job(job("c", "completed"), "running", event("c", "3"))
        assert repo.job("c") == job("c")
        assert repo.jobs(1) == (job("c"),)
        assert [r.job_id for r in repo.jobs()] == ["c", "b", "a", "d"]
        assert [e.event_id for e in repo.events(["b", "missing", "a", "b"])] == ["3", "1", "2", "0"]
        for value in (True, -1, 0):
            with pytest.raises(ValueError):
                repo.jobs(value)
        with pytest.raises(ValueError):
            repo.prune_jobs(-1)
        tx.publish()
    with store.source_write() as tx:
        assert tx.sources.job("a") == done
        assert tx.sources.prune_jobs(1) == 1 and tx.sources.events(["a"]) == ()
        assert tx.sources.job("b") == job("b", "failed")
        assert tx.sources.prune_jobs(0) == 1
        tx.publish()
    with store.source_snapshot() as snap:
        assert [r.job_id for r in snap.sources.jobs()] == ["c", "d"]
        assert snap.sources.events(["b"]) == ()


def test_indexed_100k_metadata_only(store, root, monkeypatch):
    with closing(sqlite3.connect(root / "sources.db")) as db, db:
        db.executemany(
            "INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash) "
            "VALUES(?,?,?,?,?)", ((str(i), str(root / f"{i}.md"), f"{i:05}.md", f"p{i}", "h")
                                  for i in range(100_000)))
    with store.source_snapshot() as snap:
        statements = []
        db = snap.sources._tx.db
        db.set_trace_callback(statements.append)
        with monkeypatch.context() as guard:
            def no_file(*args, **kwargs):
                pytest.fail("元数据查询不得打开正文")
            guard.setattr(Path, "open", no_file)
            guard.setattr("builtins.open", no_file)
            assert snap.sources.count(ACTIVE) == 100_000
            first = snap.sources.page(ACTIVE, Window(limit=10)).page
            second = snap.sources.page(ACTIVE, Window(limit=10, after=first.after)).page
            assert first.total == second.total == 100_000 and second.items[0].source_id == "10"
            assert snap.sources.lookup("path_hash", ["p99999"])[0].source_id == "99999"
            assert snap.sources.lookup("relative_path", ["99999.md"])[0].source_id == "99999"
        db.set_trace_callback(None)
        queries = list(dict.fromkeys(sql for sql in statements if "FROM sources " in sql))
        assert len(queries) == 5
        for sql in queries:
            plan = [r[3] for r in db.execute("EXPLAIN QUERY PLAN " + sql)]
            print(sql, plan)
            assert all("SCAN sources" not in p and "TEMP B-TREE" not in p for p in plan)
            assert any("SEARCH sources" in p and "INDEX" in p for p in plan)
        print("synthetic_sources=100000 body_opens=0")
