from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from hashlib import sha256
import os
from pathlib import Path
from types import SimpleNamespace
import weakref
from unittest.mock import Mock, patch

import pytest

from core.documents.errors import DocumentContentConflictError, IngestError
from core.documents.file_map import FileMapStore
from core.ingest import scan, scan_repository
from core.ingest.pipeline import Ingestor
from core.settings import AppConfig
from core.storage import connect_sources, read_graph_meta, write_graph_meta
from core.storage.contracts.repository import (
    Counts, Mapping, RevisionChanged, Scan, Source, SourceFilter, Step, StorageError,
    TransitionItem, TransitionResult,
)
from core.storage.lite_repository.factory import LiteFactory


def _owner(tmp_path: Path):
    settings = AppConfig(log_dir=str(tmp_path / "log"))
    factory = LiteFactory(settings, tmp_path / "db", external_dir=tmp_path / "markdown")
    factory.initialize()
    (tmp_path / "markdown").mkdir(parents=True, exist_ok=True)
    return settings, factory


def test_factory_scan_new_unchanged_changed_without_legacy_paths(tmp_path):
    settings, factory = _owner(tmp_path)
    path = tmp_path / "markdown" / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=path.parent, factory=factory)
    first = owner.scan_sources()
    assert len(first.new_source_ids) == 1 and not hasattr(owner, "paths")
    assert owner.scan_sources().unchanged_source_ids == first.new_source_ids
    path.write_text("changed", encoding="utf-8")
    assert owner.scan_sources().changed_source_ids == first.new_source_ids
    with factory.snapshot() as read:
        row = next(read.sources.stream(SourceFilter(status="active")))
        assert row.library_path is None and row.source_uri is None


def test_factory_scan_missing_active_source_tombstones_once(tmp_path):
    settings, factory = _owner(tmp_path)
    path = tmp_path / "markdown" / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=path.parent, factory=factory)
    sid, = owner.scan_sources().new_source_ids
    before = factory.revisions()
    path.unlink()
    assert owner.scan_sources() == scan.ScanResult([], [], [], [sid], [sid])
    after, (row,), _, _ = _snapshot(factory)
    assert after.sources > before.sources and row.exists_status == "deleted"
    assert owner.scan_sources() == scan.ScanResult([], [], [], [sid], [])
    assert factory.revisions() == after


def test_factory_scan_skips_body_hash_until_verify(tmp_path):
    settings, factory = _owner(tmp_path)
    path = tmp_path / "markdown" / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=path.parent, factory=factory)
    owner.scan_sources()
    with patch("core.ingest.scan_repository._digest", side_effect=AssertionError("unexpected hash")) as digest:
        owner.scan_sources()
    assert digest.call_count == 0
    with patch("core.ingest.scan_repository._digest", wraps=scan._digest) as digest:
        owner.scan_sources(verify_content=True)
    assert digest.call_count == 1


def test_factory_scan_normalized_conflict_is_not_missing_delete(tmp_path):
    settings, factory = _owner(tmp_path)
    path = tmp_path / "markdown" / "1.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=path.parent, factory=factory)
    owner.scan_sources()
    before = _snapshot(factory)
    with pytest.raises(IngestError, match="规范化路径发生冲突"):
        owner.scan_sources(paths=["１.md"])
    (path.parent / "１.md").write_bytes(b"another")
    with pytest.raises(IngestError, match="规范化路径发生冲突"):
        owner.scan_sources()
    assert _snapshot(factory) == before


def test_factory_status_missing_is_noop_and_ready_records_are_skipped(tmp_path):
    settings, factory = _owner(tmp_path)
    external = tmp_path / "markdown"
    external.mkdir(parents=True, exist_ok=True)
    (external / "a.md").write_text("a", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=external, factory=factory)
    owner._set_source_status("missing", "graph", "processing")
    source_id = owner.scan_sources().new_source_ids[0]
    with factory.snapshot() as read:
        content_hash = read.sources.get(source_id).content_hash
    owner._mark_source_ready(source_id, "graph", content_hash)
    result = owner.ingest(paths=["a.md"], mode="graph")
    assert result["processed"] == 0 and result["skipped"] == 1
    assert result["details"] == [{"path": "a.md", "graph": "skipped", "rag": "skipped"}]


def test_factory_preserves_external_identity_and_cleans_orphan_mapping(tmp_path):
    settings, factory = _owner(tmp_path)
    external = tmp_path / "markdown"
    external.mkdir(parents=True, exist_ok=True)
    path = external / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=external, factory=factory)
    source_id = owner.scan_sources().new_source_ids[0]
    with factory.snapshot() as read:
        row, pin = read.sources.get(source_id), read.pin
    remote = replace(row, original_path="remote://one", library_path="library/one.md",
                     source_uri="test://1", origin_hash="origin", origin_size=42)
    with factory.write(frozenset({"sources"}), expected=pin.rev) as tx:
        tx.sources.put(remote, previous_hash=row.content_hash)
        factory.publish()
    path.write_text("changed", encoding="utf-8")
    owner.scan_sources()
    with factory.snapshot() as read:
        current = read.sources.get(source_id)
        assert (current.origin_hash, current.origin_size) == ("origin", 42)
        assert (current.original_path, current.library_path, current.source_uri) == (
            "remote://one", "library/one.md", "test://1")

    orphan = external / "orphan.md"
    orphan.write_text("orphan", encoding="utf-8")
    factory.files.update_map([Mapping(original=str(tmp_path / "missing.txt"), relative="orphan.md")])
    assert owner.scan_sources() == scan.ScanResult([], [], [source_id], [], [])
    assert not orphan.exists() and not factory.files.mapping(relative="orphan.md")
    assert _snapshot(factory)[1] == (current,)


def test_factory_deleted_missing_is_reported_and_restore_is_changed(tmp_path):
    settings, factory = _owner(tmp_path)
    external = tmp_path / "markdown"
    external.mkdir(parents=True, exist_ok=True)
    path = external / "a.md"
    path.write_text("one", encoding="utf-8")
    owner = Ingestor(settings=settings, external_dir=external, factory=factory)
    source_id = owner.scan_sources().new_source_ids[0]
    with factory.snapshot() as read:
        row, pin = read.sources.get(source_id), read.pin
    deleted = replace(row, exists_status="deleted", graph_status="failed",
                      rag_status="ready", rag_hash=row.content_hash, source_uri="test://one")
    with factory.write(frozenset({"sources"}), expected=pin.rev) as tx:
        tx.sources.put(deleted, previous_hash=row.content_hash)
        factory.publish()
    path.unlink()
    missing = owner.scan_sources()
    assert missing.deleted_source_ids == [source_id] and not missing.newly_deleted_source_ids
    assert owner.scan_sources(paths=["a.md"]) == missing
    path.write_text("one", encoding="utf-8")
    restored = owner.scan_sources()
    assert restored.changed_source_ids == [source_id] and not restored.deleted_source_ids

    with factory.snapshot() as read:
        current = read.sources.get(source_id)
        assert (current.exists_status, current.graph_status, current.rag_status) == ("active", "pending", "pending")


def _snapshot(factory):
    with factory.snapshot() as read:
        rows = tuple(read.sources.stream(SourceFilter()))
        ids = tuple(r.source_id for r in rows)
        return read.pin.rev, rows, tuple(read.sources.scans(ids)), tuple(read.sources.steps(ids))


def _change(factory, sid, **fields):
    with factory.write(frozenset({"sources"})) as tx:
        row = tx.sources.get(sid)
        tx.sources.put(replace(row, **fields), previous_hash=row.content_hash)
        factory.publish()


def test_hash_divergence_requires_body_and_never_replays_stale_scan(tmp_path):
    settings, factory = _owner(tmp_path)
    path = tmp_path / "markdown" / "a.md"
    path.write_bytes(b"old")
    owner = Ingestor(settings=settings, external_dir=path.parent, factory=factory)
    sid, = owner.scan_sources().new_source_ids
    stamp = path.stat()
    external_hash = sha256(b"new").hexdigest()
    _change(factory, sid, content_hash=external_hash)
    before = _snapshot(factory)
    with patch.object(scan_repository, "_digest", wraps=scan._digest) as digest:
        with pytest.raises(DocumentContentConflictError, match="旧扫描版本"):
            owner.scan_sources()
        digest.assert_called_once()
    assert _snapshot(factory) == before
    path.write_bytes(b"new")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    with patch.object(scan_repository, "_digest", wraps=scan._digest) as digest:
        assert owner.scan_sources().unchanged_source_ids == [sid]
        digest.assert_called_once()
    _, (source,), (stored,), _ = _snapshot(factory)
    assert source.content_hash == stored.scanned_hash == external_hash


def test_mapping_only_changes_source_and_loads_once(tmp_path):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    for name in ("a.md", "b.md"):
        (root / name).write_bytes(b"hello")
    ids = owner.scan_sources().new_source_ids
    original = tmp_path / "originals" / "a.txt"
    original.parent.mkdir()
    original.write_bytes(b"hello")
    factory.files.update_map([Mapping(original=str(original), relative="a.md")])
    before = _snapshot(factory)
    with (patch.object(FileMapStore, "_load_payload", autospec=True, side_effect=FileMapStore._load_payload) as load,
          patch.object(scan_repository, "_digest", side_effect=AssertionError)):
        assert owner.scan_sources().unchanged_source_ids == ids
        load.assert_called_once()
    rev, (a, b), scans, _ = _snapshot(factory)
    assert (a.original_path, a.library_path) == (str(original), "a.txt")
    assert rev != before[0] and b == before[1][1] and scans == before[2]


@pytest.mark.parametrize("present", [False, True])
@pytest.mark.parametrize("paths", [None, ["orphan.md"]])
def test_orphans_with_or_without_markdown_are_scoped_and_atomic(tmp_path, present, paths):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    factory.files.update_map([Mapping(original=str(tmp_path / "missing.txt"), relative="orphan.md")])
    (root / "a.md").write_bytes(b"safe")
    owner.scan_sources(paths=["a.md"])
    before = _snapshot(factory)
    data = (root / "file_map.json").read_bytes()
    (root / "a.md").write_bytes(b"different")
    orphan = root / "orphan.md"
    if present:
        orphan.write_bytes(b"orphan")
    with patch.object(factory, "write", side_effect=StorageError("publish")):
        with pytest.raises(StorageError, match="publish"):
            owner.scan_sources()
    assert _snapshot(factory) == before
    assert (root / "file_map.json").read_bytes() == data
    assert orphan.exists() == present
    if present:
        assert orphan.read_bytes() == b"orphan"
    result = owner.scan_sources(paths=paths)
    changed = [before[1][0].source_id] if paths is None else []
    assert result == scan.ScanResult([], changed, [], [], [])
    assert not orphan.exists() and not factory.files.mapping(relative="orphan.md")
    assert (root / "a.md").read_bytes() == b"different"
    if paths is not None:
        assert _snapshot(factory) == before


def test_restored_counts_toward_targeted_capacity_and_external_missing_deleted(tmp_path):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    for name in ("a.md", "b.md"):
        (root / name).write_bytes(b"x")
    a, b = owner.scan_sources().new_source_ids
    _change(factory, a, exists_status="deleted", graph_status="failed")
    _change(factory, b, source_uri="test://b", original_path="remote://b")
    before = _snapshot(factory)
    owner.settings = settings.model_copy(update={"max_documents": 1})
    with pytest.raises(IngestError, match="max_documents"):
        owner.scan_sources(paths=["a.md", "a.md"])
    assert _snapshot(factory) == before
    owner.settings = settings
    (root / "b.md").rename(root / "b.bak")
    assert owner.scan_sources(paths=["b.md"]) == scan.ScanResult([], [], [], [b], [b])
    assert owner.scan_sources() == scan.ScanResult([], [a], [], [b], [])
    with factory.snapshot() as read:
        assert read.sources.get(b).exists_status == "deleted"
        assert read.sources.get(b).source_uri == "test://b"
        assert read.sources.get(a).exists_status == "active"
    assert (root / "b.bak").read_bytes() == b"x"


def test_same_relative_path_different_hash_selection_and_missing(tmp_path):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    for name in ("a.md", "b.md"):
        (root / name).write_bytes(b"x")
    a, b = owner.scan_sources().new_source_ids
    with factory.write(frozenset({"sources"})) as tx:
        tx.sources.put(replace(tx.sources.get(a), source_id="zzz", path_hash="other-key"))
        factory.publish()
    requested = owner._normalize_requested_paths(["b.md", "a.md", "missing.md"])
    assert [r.source_id for r in owner._select_active_sources(requested, "both", allow_missing=True)] == [b, a]
    with pytest.raises(IngestError, match="missing.md"):
        owner._select_active_sources(requested, "both")
    factory.files.update_map([Mapping(original=str(root / "a.md"), relative="a.md")])
    assert owner.scan_sources() == scan.ScanResult([], [], [a, b], ["zzz"], ["zzz"])
    with factory.snapshot() as read:
        assert read.sources.get("zzz").exists_status == "deleted"
        assert read.sources.get(a).exists_status == "active"
    assert (root / "a.md").read_bytes() == b"x"
    assert factory.files.mapping(relative="a.md")[0].original == str(root / "a.md")


def test_sqlite_factory_differential_scan_and_budget(tmp_path):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    legacy = Ingestor(tmp_path / "legacy", root, settings=settings)
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    a, b = root / "a.md", root / "b.md"
    a.write_bytes(b"aaaa")
    b.write_bytes(b"bbbbbbbb")

    def compare(**kwargs):
        left, right = legacy.scan_sources(**kwargs), owner.scan_sources(**kwargs)
        with closing(connect_sources(legacy.paths)) as db:
            rows = [dict(row) for row in db.execute("SELECT * FROM sources ORDER BY relative_path")]
            scans = {r["source_id"]: dict(r) for r in db.execute("SELECT * FROM source_scan")}
        _, current, stored, _ = _snapshot(factory)
        names = {r["source_id"]: r["relative_path"] for r in rows}
        actual = {r.source_id: r.relative_path for r in current}
        for group, ids in asdict(left).items():
            assert [names[i] for i in ids] == [actual[i] for i in getattr(right, group)]
        for row, source in zip(rows, current, strict=True):
            for key, value in asdict(source).items():
                if key not in {"source_id", "created_at", "updated_at"}:
                    assert row[key] == value, key
        assert {names[k]: {**v, "source_id": None} for k, v in scans.items()} == {
            actual[s.source_id]: {**asdict(s), "source_id": None} for s in stored
        }
        return rows, current

    compare()
    before = factory.revisions()
    with (patch.object(scan_repository, "_digest", wraps=scan._digest) as digest,
          patch.object(owner, "_log_event") as log):
        compare()
        assert not digest.called and "hashed_bytes=0" in log.call_args.args[1]
        compare(verify_content=True)
        assert digest.call_count == 2 and factory.revisions() == before
        digest.reset_mock()
        legacy.settings = owner.settings = settings.model_copy(update={"scan_max_hash_bytes": 5})
        a.write_bytes(b"fresh")
        compare()
        assert [call.args[0] for call in digest.call_args_list] == [a]
        assert "hashed_bytes=5" in log.call_args.args[1]
    before = _snapshot(factory)
    for obj in (legacy, owner):
        with pytest.raises(IngestError, match="scan_max_hash_bytes"):
            obj.scan_sources(verify_content=True)
        obj.settings = settings.model_copy(update={"max_documents": 1})
        with pytest.raises(IngestError, match="max_documents"):
            obj.scan_sources()
        obj.settings = settings
    assert _snapshot(factory) == before
    rows, current = compare(paths=["b.md"])
    for row, source in zip(rows, current, strict=True):
        legacy._mark_source_ready(row["source_id"], "graph", row["content_hash"])
        owner._mark_source_ready(source.source_id, "graph", source.content_hash)
    meta = read_graph_meta(legacy.paths)
    meta["extraction_signature"] = settings.graph_extraction_signature()
    write_graph_meta(legacy.paths, meta)
    legacy.settings = owner.settings = settings.model_copy(
        update={"graph_tool_max_iterations": settings.graph_tool_max_iterations + 1})
    _, partial = compare(paths=["a.md"])
    assert [r.graph_status for r in partial] == ["pending", "ready"]
    _, full = compare()
    assert [r.graph_status for r in full] == ["pending", "pending"]


class _Factory:
    """只记录 sources 事务；异常退出或没有 publish 时丢弃写入。"""

    def __init__(self):
        self.rows, self.scans = {}, {}
        self.rev = 0
        self.active = False
        self.publish = Mock()
        self.lookups = []
        self.transition = Mock()
        self.steps = Mock(return_value=())
        self.progress = Mock()
        self.fail_on = None
        self.counts = Mock(return_value=Counts(values={"n": 0}))

    def _view(self, rows, scans, writing):
        def lookup(by, keys):
            assert self.active and by == "path_hash" and len(keys) <= 400
            self.lookups.append((writing, len(keys)))
            return [r for r in rows.values() if r.path_hash in keys]

        def put(row, previous_hash=None):
            assert writing
            old = rows.get(row.source_id)
            assert previous_hash == (old.content_hash if old else None)
            if row.relative_path == self.fail_on:
                raise StorageError("CAS")
            rows[row.source_id] = row

        sources = SimpleNamespace(
            lookup=lookup, get=rows.get, stream=self.stream, put=put,
            scans=lambda ids: [scans[i] for i in ids if i in scans],
            put_scans=lambda items: scans.update((s.source_id, s) for s in items),
            steps=self.steps, progress=self.progress, transition=self.transition,
            count=lambda f: sum(r.exists_status == f.status for r in rows.values()),
        )
        return SimpleNamespace(pin=SimpleNamespace(rev=self.rev), sources=sources, graph=self, rag=self)

    def stream(self, query):
        for row in self.rows.values():
            assert self.active
            if query.status in ("all", row.exists_status):
                yield row

    @contextmanager
    def snapshot(self, expected=None):
        assert not self.active and expected in (None, self.rev)
        self.active = True
        try:
            yield self._view(self.rows, self.scans, False)
        finally:
            self.active = False

    @contextmanager
    def write(self, domains, expected=None):
        assert not self.active and domains == {"sources"}
        if expected is not None and expected != self.rev:
            raise RevisionChanged(expected, self.rev)
        rows, scans = self.rows.copy(), self.scans.copy()
        publishes = self.publish.call_count
        self.active = True
        try:
            yield self._view(rows, scans, True)
            assert self.publish.call_count == publishes + 1
            self.rows, self.scans = rows, scans
            self.rev += 1
        finally:
            self.active = False


def _fake(tmp_path):
    factory = _Factory()
    owner = Ingestor(settings=AppConfig(log_dir=str(tmp_path / "log")),
                     external_dir=tmp_path / "md", factory=factory)
    return owner, factory


def test_fake_files_outside_connections_publish_rev_and_cas_rollback(tmp_path):
    with (patch("core.ingest.pipeline.initialize_databases", side_effect=AssertionError),
          patch("sqlite3.connect", side_effect=AssertionError),
          patch("core.rag.index.faiss", spec_set=[]),
          patch("core.ingest.pipeline.RAGEngine", side_effect=AssertionError)):
        owner, factory = _fake(tmp_path)
        root = owner.external_dir
        assert FileMapStore.load_existing(root / "file_map.json") == []
        assert not root.exists() and not hasattr(owner, "paths") and not hasattr(owner, "file_map")
        with pytest.raises(IngestError, match="external_dir"):
            Ingestor(settings=owner.settings, factory=factory)
        with pytest.raises(IngestError, match="同一个"):
            Ingestor(settings=owner.settings, factory=factory, external_dir=root, rag_engine=object())
        root.mkdir()
        for name in ("a.md", "b.md"):
            (root / name).write_bytes(b"hello")

        def outside(fn):
            def call(*args):
                assert not factory.active
                return fn(*args)
            return call

        with (patch.object(scan_repository, "_digest", outside(scan._digest)),
              patch.object(scan_repository, "_snapshot", outside(scan._snapshot)),
              patch.object(factory, "write", wraps=factory.write) as write):
            first = owner.scan_sources()
            write.assert_called_once_with(frozenset({"sources"}), expected=0)
            assert factory.lookups == [(False, 2), (True, 2)]
            assert owner.scan_sources().unchanged_source_ids == first.new_source_ids
            assert len(owner._select_active_sources(None, "both")) == 2
            with pytest.raises(IngestError, match="构建链路尚未迁移"):
                owner.ingest()
            assert write.call_count == 1
            assert sorted(p.name for p in root.iterdir()) == ["a.md", "b.md"]
            for name in ("a.md", "b.md"):
                (root / name).write_bytes(b"new")
            before = factory.rows.copy(), factory.scans.copy()
            factory.fail_on = "b.md"
            with pytest.raises(StorageError, match="CAS"):
                owner.scan_sources()
            assert (factory.rows, factory.scans) == before and factory.rev == 1
            factory.publish.assert_called_once()
            assert write.call_args.kwargs == {"expected": 1}
        with patch.object(factory, "write", side_effect=RevisionChanged(1, 2)):
            with pytest.raises(RevisionChanged):
                owner.scan_sources()
        assert (factory.rows, factory.scans) == before


def test_full_stream_does_not_retain_source_dtos(tmp_path):
    owner, factory = _fake(tmp_path)
    owner.external_dir.mkdir()
    seen = weakref.WeakSet()

    def stream(query):
        assert query == SourceFilter()
        for i in range(1200):
            assert factory.active and len(seen) <= 1
            row = Source(source_id=str(i), original_path="gone", relative_path="gone.md",
                         path_hash=str(i), content_hash="hash", exists_status="deleted")
            seen.add(row)
            yield row

    factory.stream = stream
    result = owner.scan_sources()
    assert len(result.deleted_source_ids) == 1200 and not result.newly_deleted_source_ids
    factory.publish.assert_not_called()


def test_status_transition_keys_and_concurrent_change_errors(tmp_path):
    owner, factory = _fake(tmp_path)
    owner.external_dir.mkdir()
    (owner.external_dir / "a.md").write_bytes(b"old")
    sid, = owner.scan_sources().new_source_ids
    row = factory.rows[sid]
    owner._mark_source_ready("missing", "graph", "x")
    owner._set_source_status("missing", "rag", "failed")
    owner._register_concurrent_change("missing", "x")
    item = TransitionItem(id=sid, pipeline="graph", prior="pending", next="ready", actual="pending")
    ok = TransitionResult(updated_ids=(sid,), conflict_ids=(), items=(item,))
    for result in (replace(ok, conflict_ids=(sid,)), replace(ok, updated_ids=()),
                   replace(ok, items=(replace(item, pipeline="rag"),)),
                   replace(ok, items=(replace(item, reason="hash_mismatch"),)),
                   replace(ok, items=()), replace(ok, items=(item, item))):
        factory.transition.return_value = result
        with pytest.raises(DocumentContentConflictError):
            owner._mark_source_ready(sid, "graph", row.content_hash)
        with pytest.raises(DocumentContentConflictError):
            owner._set_source_status(sid, "graph", "ready")
    with pytest.raises(DocumentContentConflictError):
        owner._register_concurrent_change(sid, "new", expected_hash="stale")
    for error in (RevisionChanged(1, 2), StorageError("driver")):
        with patch.object(factory, "write", side_effect=error):
            for fn, args in ((owner._register_concurrent_change, ("new",)),
                             (owner._set_source_status, ("rag", "failed")),
                             (owner._mark_source_ready, ("rag", row.content_hash))):
                with pytest.raises(type(error)) as exc:
                    fn(sid, *args)
                assert exc.value is error
    assert factory.rows[sid] == row and factory.rev == 1
    owner._register_concurrent_change(sid, "new", expected_hash=row.content_hash)
    assert factory.rows[sid].content_hash == "new"


def test_progress_rejects_bad_pipeline_source_hash_positions_and_processing(tmp_path):
    owner, factory = _fake(tmp_path)
    source = Source(source_id="s", original_path="a", relative_path="a.md",
                    path_hash="x", content_hash="hash")
    factory.rows["s"] = source
    for sid, pipe, digest in (("missing", "rag", "hash"), ("s", "bad", "hash"), ("s", "rag", "bad")):
        with pytest.raises(IngestError):
            owner._start_build(sid, pipe, digest)
    first = Step(source_id="s", pipeline="rag", position=0, step="read", label="read",
                 content_hash="hash", status="processing", started_at="start")
    for sid, pipe, rows in (
        ("missing", "rag", (first,)), ("s", "bad", (first,)), ("s", "graph", (first,)),
        ("s", "rag", (first, replace(first, position=1))),
        ("s", "rag", (replace(first, status="completed"), replace(first, position=2))),
        ("s", "rag", (replace(first, content_hash="stale"),)),
        ("s", "rag", (replace(first, status="completed"),)),
    ):
        factory.steps.return_value = rows
        with pytest.raises(IngestError):
            owner._advance_build_step(sid, pipe, "next", "next")
        with pytest.raises(IngestError):
            owner._finish_build(sid, pipe)
    factory.progress.assert_not_called()
    factory.publish.assert_not_called()


def test_progress_reset_advance_finish_matches_sqlite_and_state_cas(tmp_path):
    settings, factory = _owner(tmp_path)
    root = tmp_path / "markdown"
    (root / "a.md").write_bytes(b"one")
    owner = Ingestor(settings=settings, external_dir=root, factory=factory)
    legacy = Ingestor(tmp_path / "old", root, settings=settings)
    digest = sha256(b"one").hexdigest()
    for obj in (legacy, owner):
        sid, = obj.scan_sources().new_source_ids
        obj._start_build(sid, "graph", digest)
        obj._advance_build_step(sid, "graph", "old", "discard")
        obj._start_build(sid, "rag", digest)
        obj._start_build(sid, "graph", digest)
        obj._advance_build_step(sid, "graph", "extract", "抽取")
        obj._finish_build(sid, "graph")
        obj._finish_build(sid, "rag", "failed")
    with closing(connect_sources(legacy.paths)) as db:
        old = [dict(r) for r in db.execute("SELECT * FROM source_build_steps ORDER BY pipeline,position")]
    _, (row,), _, steps = _snapshot(factory)
    assert len(steps) == len(old) == 3
    for left, right in zip(old, steps):
        assert right.started_at and right.finished_at
        for key, value in asdict(right).items():
            if key not in {"source_id", "started_at", "finished_at"}:
                assert left[key] == value
    owner._set_source_status(sid, "graph", "processing")
    before = _snapshot(factory)
    with pytest.raises(DocumentContentConflictError):
        owner._mark_source_ready(sid, "graph", "wrong")
    assert _snapshot(factory) == before
    owner._mark_source_ready(sid, "graph", digest)
    owner._set_source_status(sid, "rag", "failed")
    _, (after,), _, _ = _snapshot(factory)
    assert after.graph_hash == digest and after.graph_status == "ready"
    assert after.rag_hash == row.rag_hash and after.rag_status == "failed"


def test_signature_invalidation_keeps_other_pipeline_and_original_scan_fields(tmp_path):
    owner, factory = _fake(tmp_path)
    owner.external_dir.mkdir()
    (owner.external_dir / "a.md").write_bytes(b"one")
    sid, = owner.scan_sources().new_source_ids
    row = factory.rows[sid]
    factory.rows[sid] = replace(row, graph_status="ready", rag_status="ready",
                                graph_hash=row.content_hash, rag_hash=row.content_hash)
    factory.scans[sid] = replace(factory.scans[sid], rag_signature=None,
                                 original_stamp="original", original_digest="digest")
    assert owner.scan_sources(paths=["a.md"]).changed_source_ids == [sid]
    updated = factory.rows[sid]
    assert (updated.graph_status, updated.rag_status) == ("ready", "pending")
    stored = factory.scans[sid]
    assert (stored.original_stamp, stored.original_digest) == ("original", "digest")
    assert stored.rag_signature and stored.graph_signature
    factory.scans.clear()
    factory.counts.return_value = Counts(values={"n": 1})
    assert owner.scan_sources().changed_source_ids == [sid]
    assert factory.rows[sid].graph_status == "pending"
    assert isinstance(factory.scans[sid], Scan)


def test_failed_scope_precedes_scan_and_unmigrated_paths_fail_closed(tmp_path):
    owner, factory = _fake(tmp_path)
    owner.external_dir.mkdir()
    assert owner.ingest() == dict(processed=0, graph_updated=0, rag_updated=0, skipped=0, failed=0, details=[])
    path = owner.external_dir / "a.md"
    path.write_bytes(b"old")
    sid, = owner.scan_sources().new_source_ids
    factory.rows[sid] = replace(factory.rows[sid], graph_status="failed")
    path.write_bytes(b"changed")
    with pytest.raises(IngestError, match="构建链路尚未迁移"):
        owner.ingest(failed_only=True)
    assert factory.rows[sid].graph_status == "pending"
    factory.transition.assert_not_called()
    factory.progress.assert_not_called()
    for name, args in (
        ("_update_graph_for_source", (None, "")), ("_update_rag_for_source", (None, "")),
        ("_build_entity_vectors_for_source", (sid, "hash")), ("_get_rag_engine", ()),
    ):
        with pytest.raises(IngestError, match="尚未迁移"):
            getattr(owner, name)(*args)
    for name in ("_delete_document", "_delete_source_data"):
        with pytest.raises(IngestError, match="仅扫描端口.*Factory 与配置后端不一致"):
            getattr(owner, name)(sid)
    for name in ("_delete_graph_for_source", "_delete_rag_for_source"):
        with pytest.raises(IngestError, match="禁止单独删除"):
            getattr(owner, name)(sid)
    assert path.read_bytes() == b"changed"
    with pytest.raises(IngestError, match="尚未迁移"):
        owner._refresh_graph_meta(changed=True)
