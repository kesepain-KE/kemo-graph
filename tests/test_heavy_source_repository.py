"""Heavy SourceRepository 离线契约：记录型 fake，不代表 PostgreSQL live。"""
from dataclasses import asdict
from inspect import signature

import pytest

from core.storage.contracts.repository import (
    Change, Lookup, Source, SourceFilter, Window,
)
from core.storage.heavy_repository.sources import HeavySourceRepository
from core.storage.contracts import RevisionChanged, Revisions, StorageError
from core.storage.contracts.repository import Cursor


REV = Revisions("store", 1, 2, 3, 4)


class FakeCursor:
    def __init__(self, rows=(), rowcount=0):
        self.rows = list(rows)
        self.rowcount = rowcount

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def fetchone(self): return self.rows[0] if self.rows else None
    def fetchall(self): return self.rows
    def fetchmany(self, size): out, self.rows = self.rows[:size], self.rows[size:]; return out
    def close(self): pass


class FakeTx:
    def __init__(self, rows=()):
        self.calls, self.rows, self.closed = [], list(rows), False
        self.aborted = False
        self.db = self

    def check(self, write=False): assert not self.closed
    def cursor(self, sql, params=(), write=False):
        self.calls.append((sql, params, write))
        return FakeCursor(self.rows)
    def one(self, sql, params=(), write=False):
        self.calls.append((sql, params, write))
        if "COUNT(*) AS n" in sql:
            return {"n": 2}
        return self.rows[0] if self.rows else None
    def all(self, sql, params=(), write=False):
        self.calls.append((sql, params, write))
        if "source_build_steps" in sql:
            return []
        if "SELECT s.source_id" in sql:
            return [r for r in self.rows if "exists_status" in r]
        return [r for r in self.rows if "source_id" in r]
    def run(self, sql, params=()):
        self.calls.append((sql, params, True)); return 1
    def savepoint(self):
        self.savepoint_count = getattr(self, "savepoint_count", 0) + 1
        class C:
            def __enter__(s): return None
            def __exit__(s, *a):
                if a[0] is not None:
                    self.rollback_count = getattr(self, "rollback_count", 0) + 1
                return False
        return C()
    class Streams:
        def callback(self, fn): pass
    streams = Streams()


def source(**kw):
    base = dict(source_id="s1", original_path="/a", library_path="/lib/a",
                relative_path="a.md", path_hash="p", content_hash="h")
    base.update(kw)
    return Source(**base)


def test_local_markdown_put_round_trip_and_graph_origin(tmp_path):
    class LocalTx(FakeTx):
        def run(self, sql, params=()):
            if sql.startswith("INSERT INTO sources "):
                columns = sql.partition("(")[2].partition(")")[0].split(",")
                self.rows.append(dict(zip(columns, params, strict=True)))
            return super().run(sql, params)

    row = source(original_path=str(tmp_path / "a.md"), library_path=None, source_uri=None)
    tx = LocalTx()
    repo = HeavySourceRepository(tx, REV)
    assert repo.put(row) == repo.get(row.source_id) == row
    assert [args for sql, args, write in tx.calls if write and "INSERT INTO graph_origins" in sql] == [
        (row.source_id,)
    ]


@pytest.mark.parametrize("name", ["library_path", "source_uri"])
@pytest.mark.parametrize("value", ["", "  ", 42])
def test_put_rejects_invalid_optional_paths(name, value):
    tx = FakeTx()
    with pytest.raises(ValueError, match=name):
        HeavySourceRepository(tx, REV).put(source(**{name: value}))
    assert not tx.calls


def test_all_18_signatures_are_b0_compatible():
    expected = {
        "get": ("id",), "lookup": ("by", "keys"), "page": ("filter", "window", "summary"),
        "stream": ("filter", "batch"), "count": ("filter",), "processing": ("targets",),
        "scans": ("ids",), "steps": ("ids",), "put": ("row", "previous_hash"),
        "put_scans": ("rows",), "transition": ("changes",), "progress": ("step", "reset"),
        "tombstone": ("id", "hash"), "jobs": ("limit",), "job": ("id",), "events": ("ids",),
        "put_job": ("row", "expected_status", "event"), "prune_jobs": ("keep",),
    }
    for name, params in expected.items():
        assert tuple(signature(getattr(HeavySourceRepository, name)).parameters)[1:] == params


def test_get_lookup_and_empty_batch_bind_parameters():
    tx = FakeTx([dict(source_id="s1", original_path="/a", library_path="/lib/a",
                      relative_path="a.md", path_hash="p", content_hash="h",
                      graph_hash=None, rag_hash=None, graph_status="pending", rag_status="pending",
                      exists_status="active", origin_hash=None, origin_size=None,
                      origin_modified_at=None, source_uri=None, source_type=None,
                      source_revision=None, source_updated_at=None, source_metadata_json="{}",
                      external_content_hash=None, last_synced_at=None, created_at=None, updated_at=None)])
    repo = HeavySourceRepository(tx, REV)
    assert repo.get("s1").source_id == "s1"
    assert repo.lookup("source_id", []) == ()
    assert repo.put_scans([]) == 0
    assert all("%s" in sql or "ANY" in sql for sql, _, _ in tx.calls if "SELECT" in sql)


def test_page_limit_plus_one_cursor_and_summary():
    row = dict(source_id="s1", original_path="/a", library_path="/lib/a", relative_path="a.md",
               path_hash="p", content_hash="h", graph_hash=None, rag_hash=None,
               graph_status="pending", rag_status="ready", exists_status="active",
               origin_hash=None, origin_size=None, origin_modified_at=None, source_uri=None,
               source_type=None, source_revision=None, source_updated_at=None, source_metadata_json="{}",
               external_content_hash=None, last_synced_at=None, created_at=None, updated_at=None)
    tx = FakeTx([{"n": 2}, row, {**row, "source_id":"s2", "relative_path":"b.md"}])
    repo = HeavySourceRepository(tx, REV)
    page = repo.page(SourceFilter(status="active"), Window(limit=1), summary=False)
    assert len(page.page.items) == 1 and page.page.more
    assert page.page.after.revision == REV
    assert any("LIMIT %s OFFSET %s" in call[0] for call in tx.calls)


def test_page_summary_only_uses_active_sources():
    row = dict(source_id="s1", original_path="/a", library_path="/lib/a", relative_path="a.md",
               path_hash="p", content_hash="h", graph_hash=None, rag_hash=None,
               graph_status="pending", rag_status="ready", exists_status="active",
               origin_hash=None, origin_size=None, origin_modified_at=None, source_uri=None,
               source_type=None, source_revision=None, source_updated_at=None, source_metadata_json="{}",
               external_content_hash=None, last_synced_at=None, created_at=None, updated_at=None)

    class SummaryTx(FakeTx):
        def one(self, sql, params=(), write=False):
            if "total_active" in sql:
                self.calls.append((sql, params, write))
                return {"total_active": 1, "pending_documents": 1,
                        "needs_rebuild_documents": 1, "graph_pending": 1,
                        "graph_processing": 0, "graph_ready": 0, "graph_failed": 0,
                        "rag_pending": 0, "rag_processing": 0, "rag_ready": 1, "rag_failed": 0}
            return super().one(sql, params, write)

    tx = SummaryTx([{"n": 1}, row])
    result = HeavySourceRepository(tx, REV).page(SourceFilter(status="pending"), Window(limit=1), summary=True)
    assert result.summary.values["total_active"] == 1
    summary_sql = next(sql for sql, _, _ in tx.calls if "total_active" in sql)
    assert "FROM sources WHERE exists_status='active'" in summary_sql


def test_page_cursor_revision_keys_and_null_exists_status():
    row = dict(source_id="s1", original_path="/a", library_path="/lib/a", relative_path="a.md",
               path_hash="p", content_hash="h", graph_hash=None, rag_hash=None,
               graph_status="pending", rag_status="ready", exists_status=None,
               origin_hash=None, origin_size=None, origin_modified_at=None, source_uri=None,
               source_type=None, source_revision=None, source_updated_at=None, source_metadata_json="{}",
               external_content_hash=None, last_synced_at=None, created_at=None, updated_at=None)
    with pytest.raises(ValueError):
        HeavySourceRepository(FakeTx([{"n": 0}]), REV).page(
            SourceFilter(), Window(limit=1, after=Cursor(revision=REV, order="binary", keys=(1, "a", "s1"))))
    with pytest.raises(RevisionChanged):
        HeavySourceRepository(FakeTx([{"n": 0}]), REV).page(
            SourceFilter(), Window(limit=1, after=Cursor(revision=Revisions("other", 1, 2, 3, 4), order="binary", keys=("", "a", "s1"))))
    tx = FakeTx([{"n": 1}, row])
    result = HeavySourceRepository(tx, REV).page(
        SourceFilter(), Window(limit=1, after=Cursor(revision=REV, order="binary", keys=("", "a.md", "s1"))))
    assert result.page.more is False
    page_sql = next(sql for sql, _, _ in tx.calls if "LIMIT %s OFFSET %s" in sql)
    assert "exists_status IS NOT NULL OR (relative_path,source_id)" in page_sql


@pytest.mark.parametrize("count,expected", [(401, [400, 1]), (801, [400, 400, 1])])
def test_states_batches_ids_and_lock_order(count, expected):
    class BatchTx(FakeTx):
        def all(self, sql, params=(), write=False):
            self.calls.append((sql, params, write))
            ids = params[0]
            assert len(ids) <= 400
            return [{"source_id": source_id} for source_id in sorted(ids)]

    ids = [f"s{i:04d}" for i in reversed(range(count))]
    tx = BatchTx()
    states = HeavySourceRepository(tx, REV)._states(ids, lock=True)
    calls = [call for call in tx.calls if "SELECT s.source_id" in call[0]]
    assert [len(call[1][0]) for call in calls] == expected
    assert all(tuple(call[1][0]) == tuple(sorted(call[1][0])) for call in calls)
    assert all("ORDER BY s.source_id FOR UPDATE OF s" in call[0] for call in calls)
    assert tuple(states) == tuple(ids)


def test_stream_uses_unique_cursor_names_and_closes_on_early_exit():
    row1 = asdict(source(source_id="s1"))
    row2 = asdict(source(source_id="s2"))

    class NamedCursor:
        def __init__(self, rows):
            self.rows = list(rows)
            self.closed = 0

        def execute(self, sql, params):
            self.sql, self.params = sql, params

        def fetchmany(self, size):
            rows, self.rows = self.rows[:size], self.rows[size:]
            return rows

        def close(self):
            self.closed += 1

    class StreamTx(FakeTx):
        def __init__(self):
            super().__init__()
            self.cursor_names, self.cursors = [], []

        def cursor(self, *args, name=None, **kwargs):
            self.cursor_names.append(name)
            cursor = NamedCursor([row1, row2])
            self.cursors.append(cursor)
            return cursor

    tx = StreamTx()
    repo = HeavySourceRepository(tx, REV)
    first, second = repo.stream(SourceFilter()), repo.stream(SourceFilter())
    assert next(first).source_id == "s1"
    assert next(second).source_id == "s1"
    assert len(set(tx.cursor_names)) == 2
    first.close()
    second.close()
    assert [cursor.closed for cursor in tx.cursors] == [1, 1]


@pytest.mark.parametrize("updated", [{"source_id": "s1"}, None])
def test_tombstone_only_active_to_deleted_returns_true(updated):
    class TombstoneTx(FakeTx):
        def one(self, sql, params=(), write=False):
            self.calls.append((sql, params, write))
            return updated

    tx = TombstoneTx()
    assert HeavySourceRepository(tx, REV).tombstone("s1", "h") is bool(updated)
    assert len(tx.calls) == 1


def test_transition_empty_is_three_empty_sequences_without_dml():
    tx = FakeTx()
    result = HeavySourceRepository(tx, REV).transition([])
    assert result == (result.__class__)(updated_ids=(), conflict_ids=(), items=())
    assert tx.calls == []


def test_transition_conflict_marks_batch_aborted_without_update():
    row = dict(source_id="s1", exists_status="active", content_hash="new",
               graph_status="pending", rag_status="pending", graph_hash=None, rag_hash=None,
               graph_signature=None, rag_signature=None)
    tx = FakeTx([row])
    repo = HeavySourceRepository(tx, REV)
    result = repo.transition([
        Change(id="s1", hash="old", pipeline="graph", prior="pending", next="processing"),
        Change(id="s2", hash="none", pipeline="rag", prior="pending", next="processing"),
    ])
    assert result.updated_ids == ()
    assert result.conflict_ids == ("s1", "s2")
    assert [x.reason for x in result.items] == ["hash_mismatch", "missing"]
    assert tx.aborted


def test_transition_write_mismatch_rolls_back_and_reports_locked_actuals():
    before = {
        "source_id": "s1", "exists_status": "active", "content_hash": "h",
        "graph_status": "pending", "rag_status": "pending", "graph_hash": None, "rag_hash": None,
        "graph_signature": None, "rag_signature": None,
    }
    after = {**before, "graph_status": "failed", "rag_status": "processing"}

    class ScriptedTx(FakeTx):
        def __init__(self):
            super().__init__([before])
            self.state_reads = 0

        def all(self, sql, params=(), write=False):
            self.calls.append((sql, params, write))
            if "SELECT s.source_id" in sql:
                self.state_reads += 1
                return [before if self.state_reads == 1 else after]
            if "source_build_steps" in sql:
                return []
            return []

        def one(self, sql, params=(), write=False):
            self.calls.append((sql, params, write))
            if sql.startswith("UPDATE sources"):
                return {"source_id": "s1"}
            return super().one(sql, params, write)

    tx = ScriptedTx()
    changes = [
        Change(id="s1", hash="h", pipeline="graph", prior="pending", next="processing"),
        Change(id="s1", hash="h", pipeline="rag", prior="pending", next="processing"),
    ]
    result = HeavySourceRepository(tx, REV).transition(changes)
    assert result.updated_ids == ()
    assert result.conflict_ids == ("s1",)
    assert [item.reason for item in result.items] == ["write_mismatch", "batch_aborted"]
    assert [item.actual for item in result.items] == ["failed", "processing"]
    assert tx.aborted and tx.savepoint_count == 1 and tx.rollback_count == 1


def test_transition_driver_failure_remains_storage_error():
    row = dict(source_id="s1", exists_status="active", content_hash="h",
               graph_status="pending", rag_status="pending", graph_hash=None, rag_hash=None,
               graph_signature=None, rag_signature=None)

    class DriverFailureTx(FakeTx):
        def one(self, sql, params=(), write=False):
            if sql.startswith("UPDATE sources"):
                raise StorageError("driver failed")
            return super().one(sql, params, write)

    tx = DriverFailureTx([row])
    with pytest.raises(StorageError, match="driver failed"):
        HeavySourceRepository(tx, REV).transition([
            Change(id="s1", hash="h", pipeline="graph", prior="pending", next="processing")
        ])


def test_invalid_inputs_rejected_before_dml():
    tx = FakeTx()
    repo = HeavySourceRepository(tx, REV)
    with pytest.raises(ValueError): repo.lookup("bad", [])
    with pytest.raises(ValueError): repo.processing(frozenset({"bad"}))
    with pytest.raises(ValueError): repo.prune_jobs(-1)
    assert tx.calls == []
