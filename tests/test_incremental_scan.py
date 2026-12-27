"""Lite 扫描契约。大样本用真实 SQLite 行和一份实体 Markdown。"""

import builtins
import hashlib
import io
import json
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from core.documents.paths import _hash_relative_path
from core.ingest import IngestError, Ingestor, ScanResult, scan
from core.service import KnowledgeBaseService
from core.settings import AppConfig, load_config
from core.storage import connect_sources, read_graph_meta, write_graph_meta


@pytest.fixture
def owner(tmp_path):
    return Ingestor(
        tmp_path / "data", tmp_path / "external" / "markdown",
        settings=AppConfig(log_dir=str(tmp_path / "log")),
    )


def _row(owner, name):
    with closing(connect_sources(owner.paths)) as db:
        return dict(db.execute(
            "SELECT * FROM sources WHERE path_hash = ?", (_hash_relative_path(name),)
        ).fetchone())


def _watch(monkeypatch, root):
    reads = Counter()

    def instrument(opener):
        def tracked(file, mode="r", *args, **kwargs):
            if isinstance(file, (str, Path)) and "r" in mode:
                path = Path(file)
                if path.suffix.casefold() == ".md" and path.is_relative_to(root):
                    reads[path.relative_to(root).as_posix()] += 1
            return opener(file, mode, *args, **kwargs)
        return tracked

    # Python 3.10 的 Path.open 通过 accessor 调用预先绑定的 io.open。
    accessor = getattr(Path, "_accessor", None)
    if accessor is not None and accessor.open is io.open:
        monkeypatch.setattr(accessor, "open", instrument(accessor.open))
    monkeypatch.setattr(io, "open", instrument(io.open))
    monkeypatch.setattr(builtins, "open", instrument(builtins.open))
    return reads


def test_real_tree_metadata_move_restore_and_replacement(owner, monkeypatch, tmp_path):
    root = owner.external_dir
    file = root / "a.md"
    file.write_bytes(b"first")
    other = root / "nested" / "b.MD"
    other.parent.mkdir()
    other.write_bytes(b"other")
    reads = _watch(monkeypatch, root)
    first, second = owner.scan_sources().new_source_ids
    assert reads == {"a.md": 1, "nested/b.MD": 1}
    reads.clear()
    assert owner.scan_sources() == ScanResult([], [], [first, second], [], [])
    assert not reads

    prior = file.stat()
    os.utime(file, ns=(prior.st_atime_ns, prior.st_mtime_ns + 2_000_000_000))
    assert owner.scan_sources().unchanged_source_ids == [first, second]
    assert reads == {"a.md": 1}
    reads.clear()
    prior = file.stat()
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"fresh")
    os.utime(replacement, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    replacement.replace(file)
    assert owner.scan_sources().changed_source_ids == [first]
    assert reads == {"a.md": 1}

    moved = file.rename(root / "moved.md")
    result = owner.scan_sources()
    new, = result.new_source_ids
    assert new != first and result.newly_deleted_source_ids == [first]
    assert owner.scan_sources() == ScanResult([], [], [new, second], [first], [])
    moved.rename(file)
    assert owner.scan_sources() == ScanResult([], [first], [second], [new], [new])
    assert _row(owner, "a.md")["graph_status"] == "pending"


def test_same_metadata_offline_reconcile_and_targeted_hash(owner, monkeypatch):
    file = owner.external_dir / "a.md"
    file.write_bytes(b"aaaa")
    source_id, = owner.scan_sources().new_source_ids
    prior = file.stat()
    file.write_bytes(b"bbbb")
    os.utime(file, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    reads = _watch(monkeypatch, owner.external_dir)
    restarted = Ingestor(owner.paths.data_dir, owner.external_dir, settings=owner.settings)
    assert restarted.scan_sources().unchanged_source_ids == [source_id]
    assert not reads
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert restarted.reconcile_sources(pool).result(timeout=10).changed_source_ids == [source_id]
    assert reads == {"a.md": 1}
    assert _row(owner, "a.md")["content_hash"] == hashlib.sha256(b"bbbb").hexdigest()
    file.write_bytes(b"cccc")
    os.utime(file, ns=(prior.st_atime_ns, prior.st_mtime_ns))
    assert owner.scan_sources(paths=["a.md"]).changed_source_ids == [source_id]


def test_targeted_missing_deleted_restored_and_empty(owner):
    root = owner.external_dir
    a, b = root / "a.md", root / "b.md"
    a.write_bytes(b"x")
    b.write_bytes(b"y")
    first, second = owner.scan_sources().new_source_ids
    a.rename(root / "a.bak")
    b.rename(root / "b.bak")
    assert owner.ingest(paths=[])["details"] == []
    assert owner.scan_sources(paths=["a.md"]) == ScanResult([], [], [], [first], [first])
    assert _row(owner, "b.md")["exists_status"] == "active"
    with pytest.raises(IngestError, match="不存在"):
        owner.ingest(paths=["missing.md"])
    (root / "a.bak").rename(a)
    assert owner.scan_sources(paths=[a]).changed_source_ids == [first]
    assert owner.scan_sources().newly_deleted_source_ids == [second]


@pytest.mark.parametrize("path", ["../outside.md", "not.txt"])
def test_invalid_paths_rejected_before_scan(owner, path):
    with patch.object(owner, "scan_sources", side_effect=AssertionError), pytest.raises(IngestError):
        owner.ingest(paths=[path])


def test_collision_with_stored_path_and_full_batch_rollback(owner):
    (owner.external_dir / "1.md").write_bytes(b"one")
    owner.scan_sources()
    original = _row(owner, "1.md")
    (owner.external_dir / "１.md").write_bytes(b"another")
    for paths in (["１.md"], None):
        with pytest.raises(IngestError, match="冲突"):
            owner.scan_sources(paths=paths)
        assert _row(owner, "1.md") == original


def test_failed_hash_rolls_back_source_metadata_and_defers_cleanup(owner, tmp_path):
    root = owner.external_dir
    for name in ["a.md", "orphan.md", "z.md"]:
        (root / name).write_bytes(b"before")
    original = tmp_path / "file.txt"
    original.write_bytes(b"text")
    owner.file_map.upsert(original, "orphan.md")
    first = owner.scan_sources()
    original.rename(tmp_path / "away.txt")
    previous = _row(owner, "a.md")
    (root / "a.md").write_bytes(b"after")
    (root / "z.md").write_bytes(b"after")
    digest = scan._digest

    def fail(path, *args):
        if path.name == "z.md":
            raise OSError("injected")
        return digest(path, *args)

    with patch.object(scan, "_digest", side_effect=fail), pytest.raises(OSError, match="injected"):
        owner.scan_sources()
    assert _row(owner, "a.md") == previous
    assert _row(owner, "orphan.md")["exists_status"] == "active"
    assert (root / "orphan.md").is_file()
    assert owner.file_map.get_by_markdown("orphan.md")
    with closing(connect_sources(owner.paths)) as db:
        assert db.execute("SELECT DISTINCT size_bytes FROM source_scan").fetchone()[0] == 6
        assert db.execute("SELECT COUNT(*) FROM source_scan WHERE size_bytes = 6").fetchone()[0] == 3
    assert owner.scan_sources().newly_deleted_source_ids == [first.new_source_ids[1]]


def test_partial_enumeration_does_not_tombstone(owner):
    (owner.external_dir / "a.md").write_bytes(b"text")
    owner.scan_sources()

    def fail(root, onerror):
        onerror(PermissionError("denied"))

    with patch.object(scan.os, "walk", fail), pytest.raises(PermissionError):
        owner.scan_sources()
    assert _row(owner, "a.md")["exists_status"] == "active"


def test_legacy_scan_cache_is_lazy_and_idempotent(owner, monkeypatch):
    name = "a.md"
    path = owner.external_dir / name
    path.write_bytes(b"first")
    with closing(connect_sources(owner.paths)) as db, db:
        db.execute("""
            INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash)
            VALUES ('legacy', ?, ?, ?, ?)
        """, (str(path), name, _hash_relative_path(name), hashlib.sha256(b"first").hexdigest()))
    reads = _watch(monkeypatch, owner.external_dir)
    for _ in range(3):
        assert owner.scan_sources().unchanged_source_ids == ["legacy"]
    assert reads == {name: 1}
    with closing(connect_sources(owner.paths)) as db:
        assert db.execute("SELECT COUNT(*) FROM source_scan").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_capacity_warning_explicit_limit_and_hash_budget(owner, tmp_path):
    assert owner.settings.max_documents >= 200_000
    config = tmp_path / "settings.yaml"
    config.write_text("max_documents: 1\nscan_warn_ratio: 1\nscan_max_hash_bytes: 6\n", encoding="utf-8")
    owner.settings = load_config(config)
    file = owner.external_dir / "a.md"
    file.write_bytes(b"before")
    with patch.object(owner, "_log_event") as log:
        owner.scan_sources()
    assert any(call.kwargs.get("level") == "WARNING" for call in log.call_args_list)
    previous = _row(owner, "a.md")
    file.write_bytes(b"changed")
    with pytest.raises(IngestError, match="scan_max_hash_bytes=6"):
        owner.scan_sources()
    assert _row(owner, "a.md") == previous
    (owner.external_dir / "b.md").write_bytes(b"x")
    for paths in (None, ["b.md"]):
        with pytest.raises(IngestError, match="max_documents=1"):
            owner.scan_sources(paths=paths)
    with closing(connect_sources(owner.paths)) as db:
        assert db.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 1


def test_local_profile_change_not_lost_after_global_signature_refresh(owner):
    for name in ["a.md", "b.md"]:
        (owner.external_dir / name).write_bytes(b"first")
    first, second = owner.scan_sources().new_source_ids
    with closing(connect_sources(owner.paths)) as db, db:
        db.execute("UPDATE sources SET graph_hash=content_hash, graph_status='ready'")
    owner.settings = owner.settings.model_copy(update={"graph_extract_granularity": "small"
        if owner.settings.graph_extract_granularity != "small" else "large"})
    assert owner.scan_sources(paths=["a.md"]).changed_source_ids == [first]
    assert _row(owner, "b.md")["graph_status"] == "ready"
    meta = read_graph_meta(owner.paths)
    meta["extraction_signature"] = owner.settings.graph_extraction_signature()
    write_graph_meta(owner.paths, meta)
    assert owner.scan_sources().changed_source_ids == [second]


def test_library_ingest_reconversion_does_not_scan_unrelated_markdown(owner, tmp_path, monkeypatch):
    service = KnowledgeBaseService(
        data_dir=owner.paths.data_dir, external_dir=owner.external_dir, settings=owner.settings,
    )
    source = tmp_path / "example.txt"
    source.write_text("before", encoding="utf-8")
    document = service.import_document(source, ingest_after_import=False)
    (owner.external_dir / "other.md").write_bytes(b"untracked")
    original = owner.external_dir.parent / "originals" / "example.txt"
    original.write_text("after", encoding="utf-8")
    reads = _watch(monkeypatch, owner.external_dir)
    with patch.object(scan, "_walk_markdown", side_effect=AssertionError), patch.object(
        Ingestor, "_update_graph_for_source"
    ) as build:
        assert service.ingest(paths=["example.txt"], mode="graph")["graph_updated"] == 1
    assert "after" in build.call_args.args[-1]
    assert set(reads) == {document["markdown_relative_path"]}


def test_service_full_ingest_does_not_reread_unchanged_original_or_markdown(owner, tmp_path, monkeypatch):
    service = KnowledgeBaseService(
        data_dir=owner.paths.data_dir, external_dir=owner.external_dir, settings=owner.settings,
    )
    source = tmp_path / "example.md"
    source.write_text("initial", encoding="utf-8")
    service.import_document(source, ingest_after_import=False)
    with patch.object(Ingestor, "_update_graph_for_source"):
        assert service.ingest(mode="graph")["graph_updated"] == 1
    meta = read_graph_meta(owner.paths)
    meta["extraction_signature"] = owner.settings.graph_extraction_signature()
    write_graph_meta(owner.paths, meta)
    reads = _watch(monkeypatch, owner.external_dir.parent)
    assert service.ingest(mode="graph")["processed"] == 0
    assert not reads


def test_sync_only_registers_batch_and_never_walks_other_markdown(owner, monkeypatch):
    service = KnowledgeBaseService(
        data_dir=owner.paths.data_dir, external_dir=owner.external_dir, settings=owner.settings,
    )
    (owner.external_dir / "unrelated.md").write_bytes(b"untracked")
    reads = _watch(monkeypatch, owner.external_dir)
    record = dict(
        source_uri="example://notes/1", source_type="notes", display_name="one.md",
        content="first", revision="1", updated_at="2026-12-01T00:00:00Z",
    )
    with patch.object(scan, "_walk_markdown", side_effect=AssertionError("full")):
        assert service.sync_sources([record])["created"] == 1
        record.update(content="other", revision="2", updated_at="2026-12-01T00:00:01Z")
        assert service.sync_sources([record])["updated"] == 1
    assert len(reads) == 1 and "unrelated.md" not in reads
    assert service.list_documents()["pagination"]["total"] == 1


def test_scan_object_change_while_hashing_is_rejected(owner):
    file = owner.external_dir / "a.md"
    file.write_bytes(b"first")
    owner.scan_sources()
    prior = _row(owner, "a.md")
    real = scan._snapshot(file)
    with patch.object(scan, "_snapshot", side_effect=[real, (*real[:2], "changed")]):
        with pytest.raises(IngestError, match="扫描期间"):
            owner.scan_sources(verify_content=True)
    assert _row(owner, "a.md") == prior


def test_100k_one_physical_target_no_other_body_reads(owner, monkeypatch):
    root = owner.external_dir
    target = root / "target.md"
    target.write_bytes(b"old")
    target_id, = owner.scan_sources().new_source_ids
    names = [f"virtual-{index:05}.md" for index in range(99_999)]
    with closing(connect_sources(owner.paths)) as db, db:
        db.executemany("""
            INSERT INTO sources (source_id, original_path, relative_path, path_hash, content_hash)
            VALUES (?, ?, ?, ?, ?)
        """, ((name, str(root / name), name, _hash_relative_path(name), hashlib.sha256(b"old").hexdigest())
              for name in names))
        db.execute("""
            INSERT INTO source_scan (
                source_id, size_bytes, mtime_ns, file_id, scanned_hash, graph_signature, rag_signature
            )
            SELECT s.source_id, 3, 123, '1:2', s.content_hash, m.graph_signature, m.rag_signature
            FROM sources AS s JOIN source_scan AS m ON m.source_id = ? WHERE s.source_id != ?
        """, (target_id, target_id))
        assert db.execute("SELECT COUNT(*) FROM sources").fetchone()[0] == 100_000
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + scan._LOOKUP, ("x",))]
        assert any("idx_sources_path_hash" in step for step in plan)

    target.write_bytes(b"updated")
    reads = _watch(monkeypatch, root)
    real_snapshot = scan._snapshot
    with (
        patch.object(owner, "scan_sources", side_effect=AssertionError("full scan")),
        patch.object(scan, "_walk_markdown", side_effect=AssertionError("enumerated")),
        patch.object(Path, "rglob", side_effect=AssertionError("rglob")),
        patch.object(scan, "_snapshot", wraps=real_snapshot) as snapshots,
        patch.object(owner, "_update_graph_for_source") as build,
    ):
        result = owner.ingest(paths=[target], mode="graph")
    assert all(call.args[0] == target for call in snapshots.call_args_list)
    assert result["processed"] == result["graph_updated"] == 1
    assert build.call_args.args[1] == "updated"
    row = _row(owner, "target.md")
    assert row["source_id"] == target_id
    assert row["content_hash"] == row["graph_hash"] == hashlib.sha256(b"updated").hexdigest()
    assert set(reads) == {"target.md"} and reads["target.md"] > 0
    print("targeted", json.dumps(dict(reads)), "other_opens=0", "plan=", plan)
    with closing(connect_sources(owner.paths)) as db:
        assert db.execute("SELECT COUNT(*) FROM sources WHERE exists_status='active'").fetchone()[0] == 100_000
        assert db.execute("SELECT COUNT(*) FROM sources WHERE graph_status='pending'").fetchone()[0] == 99_999

    # 只有全量阶段才提供虚拟目录与 stat；内容打开不作模拟。
    reads.clear()
    visits = 0

    def snapshot(path):
        nonlocal visits
        visits += 1
        return real_snapshot(path) if path == target else (3, 123, "1:2")

    meta = read_graph_meta(owner.paths)
    meta["extraction_signature"] = owner.settings.graph_extraction_signature()
    write_graph_meta(owner.paths, meta)
    with patch.object(scan, "_walk_markdown", return_value=[target.name, *names]), patch.object(
        scan, "_snapshot", snapshot
    ):
        full = owner.scan_sources()
    assert visits == len(full.unchanged_source_ids) == 100_000
    assert not full.new_source_ids and not full.changed_source_ids
    assert not full.deleted_source_ids and not full.newly_deleted_source_ids
    assert not reads
    print("full", "metadata_visits=", visits, "body_opens=", sum(reads.values()), "deleted=0")
