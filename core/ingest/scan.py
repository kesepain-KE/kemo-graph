from __future__ import annotations
import hashlib
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4
from core.documents.chunker.engine import chunking_signature
from core.storage import connect_rag, connect_sources
from core.storage import read_graph_meta, read_rag_meta
from core.documents.errors import IngestError
from core.documents.library import _is_link, resolve_path
from core.common import elapsed_ms as _elapsed_ms, now_iso as _now_iso
from core.documents.paths import _hash_relative_path, _path_key, _safe_source_path

@dataclass(frozen=True)
class ScanResult:
    new_source_ids: list[str]
    changed_source_ids: list[str]
    unchanged_source_ids: list[str]
    deleted_source_ids: list[str]
    newly_deleted_source_ids: list[str]

@dataclass(frozen=True)
class _SourceRecord:
    source_id: str
    relative_path: str
    content_hash: str
    graph_hash: str | None
    rag_hash: str | None
    graph_status: str
    rag_status: str

def _cleanup_rows(owner):
    if owner._factory is not None:
        from core.storage.contracts.repository import SourceFilter
        from .graph_repository import validate_factory

        validate_factory(owner._factory, owner.settings)
        with owner._factory.snapshot() as read:
            return [dict(source_id=r.source_id, relative_path=r.relative_path, original_path=r.original_path,
                         library_path=r.library_path, source_uri=r.source_uri, exists_status=r.exists_status)
                    for r in read.sources.stream(SourceFilter())]
    with closing(connect_sources(owner.paths)) as connection:
        return connection.execute("""
            SELECT source_id, relative_path, original_path, library_path,
                   source_uri, exists_status FROM sources
        """).fetchall()


def _mappings(owner):
    if owner._factory is not None:
        from core.documents.file_map import FileMapStore
        return FileMapStore.load_existing(owner.external_dir / "file_map.json")
    return owner.file_map.list()


def cleanup_orphaned_sources(
    self, *, remove_unmapped: bool = False,
) -> tuple[list[str], list[str]]:
    """Remove derived files whose original source no longer exists."""

    with self._write_lock:
        rows = _cleanup_rows(self)
        mapped_paths = {_path_key(item.markdown_path) for item in _mappings(self)}
        newly_deleted_ids: list[str] = []
        removed_paths: list[str] = []
        for row in rows:
            # Synced records have an upstream authority instead of a local file.
            if row["source_uri"] is not None:
                continue
            original = (
                resolve_path(self, row["library_path"], must_exist=False)
                if row["library_path"] is not None
                else Path(row["original_path"])
            )
            if original.is_file():
                continue
            if row["exists_status"] == "active":
                self.delete_document(row["source_id"])
                newly_deleted_ids.append(row["source_id"])
                removed_paths.append(row["library_path"] or row["relative_path"])
            elif (
                _path_key(row["relative_path"]) in mapped_paths
                or _safe_source_path(self.external_dir, row["relative_path"]).is_file()
            ):
                self._delete_source_file(row["relative_path"])
                self._delete_source_data(row["source_id"])
                removed_paths.append(row["library_path"] or row["relative_path"])

        mappings = _mappings(self)
        for mapping in mappings:
            original = mapping.original_path
            # Source sync writes its URI mapping before registering metadata.
            if "://" in original and not original.startswith("upload://"):
                continue
            if Path(original).is_file():
                continue
            self._delete_source_file(mapping.markdown_path)
            if self._factory is not None:
                from .delete_repository import remove_map
                remove_map(self._factory, mapping.markdown_path)
            else:
                self.file_map.delete_by_markdown(mapping.markdown_path)
            removed_paths.append(mapping.markdown_path)

        if remove_unmapped:
            tracked = {_path_key(item.markdown_path) for item in (_mappings(self) if removed_paths else mappings)}
            tracked.update(
                _path_key(row["relative_path"]) for row in rows
                if row["exists_status"] == "active" and row["source_id"] not in newly_deleted_ids
            )
            candidates = _walk_markdown(self.external_dir) if self._factory is not None else (
                path.relative_to(self.external_dir).as_posix() for path in self.external_dir.rglob("*")
                if path.is_file() and path.suffix.casefold() == ".md"
            )
            for relative in candidates:
                if _path_key(relative) not in tracked:
                    self._delete_source_file(relative)
                    removed_paths.append(relative)
        return newly_deleted_ids, removed_paths

_SCAN_SCHEMA = """
    CREATE TABLE IF NOT EXISTS source_scan (
        source_id TEXT PRIMARY KEY REFERENCES sources(source_id) ON DELETE CASCADE,
        size_bytes INTEGER, mtime_ns INTEGER, file_id TEXT,
        scanned_hash TEXT, graph_signature TEXT, rag_signature TEXT,
        original_stamp TEXT, original_digest TEXT
    ) WITHOUT ROWID
"""

_LOOKUP = """
    SELECT s.source_id, s.relative_path, s.original_path, s.library_path, s.source_uri,
           s.content_hash, s.graph_hash, s.rag_hash, s.graph_status, s.rag_status,
           s.exists_status, m.size_bytes, m.mtime_ns, m.file_id, m.scanned_hash,
           m.graph_signature, m.rag_signature
    FROM sources AS s LEFT JOIN source_scan AS m ON m.source_id = s.source_id
    WHERE s.path_hash = ?
"""


def _walk_markdown(root: Path) -> Iterator[str]:
    def fail(error: OSError) -> None:
        raise error

    # rglob 在部分 Python 版本中吞掉目录读取错误，不能用不完整清单判定缺失。
    for folder, dirs, files in os.walk(root, onerror=fail):
        base = Path(folder)
        for name in dirs:
            if _is_link(base / name):
                raise IngestError(f"Markdown 目录不支持链接：{base / name}")
        for name in files:
            if Path(name).suffix.casefold() == ".md":
                yield (base / name).relative_to(root).as_posix()


def original_stamp(info: os.stat_result) -> str:
    """记录库内副本的实际元数据，不覆盖导入时的来源时间。"""
    return f"{info.st_size}:{info.st_mtime_ns}:{info.st_dev}:{info.st_ino}"


def save_original_stamps(db: sqlite3.Connection, stamps: list[tuple[str, str, str]]) -> None:
    db.execute(_SCAN_SCHEMA)
    db.executemany(
        """
        INSERT INTO source_scan (original_stamp, original_digest, source_id) VALUES (?, ?, ?)
        ON CONFLICT(source_id) DO UPDATE SET
            original_stamp = excluded.original_stamp, original_digest = excluded.original_digest
        """,
        stamps,
    )


def _snapshot(path: Path) -> tuple[int, int, str]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise IngestError(f"Markdown 不是普通文件：{path}")
    return info.st_size, info.st_mtime_ns, f"{info.st_dev}:{info.st_ino}"


def _digest(path: Path, snapshot: tuple[int, int, str], block_size: int) -> str:
    digest = hashlib.sha256()
    remaining = snapshot[0]
    with path.open("rb") as stream:
        while remaining:
            block = stream.read(min(block_size, remaining))
            if not block:
                raise IngestError(f"扫描期间文件被截短：{path}")
            remaining -= len(block)
            digest.update(block)
    if _snapshot(path) != snapshot:
        raise IngestError(f"扫描期间文件发生变化：{path}")
    return digest.hexdigest()


def _missing_original(owner, row, mapping: str | None) -> bool:
    if row is not None and row["source_uri"] is not None:
        return False
    if row is not None and row["library_path"] is not None and mapping in (None, row["original_path"]):
        original = resolve_path(owner, row["library_path"], must_exist=False)
    elif mapping is not None:
        original = mapping
    elif row is not None and row["original_path"].startswith("upload://"):
        return True
    else:
        return False
    if isinstance(original, str) and "://" in original:
        return original.startswith("upload://")
    try:
        return not stat.S_ISREG(Path(original).stat().st_mode)
    except FileNotFoundError:
        return True


class _Scan:
    def __init__(self, owner, db: sqlite3.Connection, requested: set[str] | None, verify: bool):
        self.owner = owner
        self.db = db
        self.requested = requested
        self.verify = verify
        self.settings = owner.settings
        self.now = _now_iso()
        self.result = ScanResult([], [], [], [], [])
        self.hashed_bytes = 0
        self.orphans: dict[str, str | None] = {}
        self.missing_local: list[str] = []
        self.graph_signature = self.settings.graph_extraction_signature()
        self.rag_signature = chunking_signature(self.settings)
        self.graph_changed = read_graph_meta(owner.paths).get("extraction_signature") != self.graph_signature
        self.rag_changed = read_rag_meta(owner.paths, self.settings).get("chunking_signature") != self.rag_signature
        if self.rag_changed:
            with closing(connect_rag(owner.paths)) as rag:
                self.rag_changed = rag.execute("SELECT 1 FROM embeddings LIMIT 1").fetchone() is not None

    def check_capacity(self, count: int) -> None:
        limit = self.settings.max_documents
        if count > limit:
            raise IngestError(f"Markdown 文档数 {count} 超过配置上限 max_documents={limit}")
        if count >= limit * self.settings.scan_warn_ratio:
            self.owner._log_event("scan_capacity", f"documents={count}, max_documents={limit}", level="WARNING")

    def run(self) -> ScanResult:
        self.db.execute("BEGIN IMMEDIATE")
        self.db.execute(_SCAN_SCHEMA)
        paths = self.requested
        if paths is None:
            paths = set()
            for name in _walk_markdown(self.owner.external_dir):
                paths.add(name)
                if len(paths) > self.settings.max_documents:
                    self.check_capacity(len(paths))
            self.check_capacity(len(paths))

        keys = None if self.requested is None else {_path_key(name) for name in paths}
        mappings = {
            _path_key(item.markdown_path): item.original_path
            for item in self.owner.file_map.list()
            if keys is None or _path_key(item.markdown_path) in keys
        }
        seen: set[str] = set()
        added = False
        for relative in sorted(paths, key=str.casefold):
            path_hash = _hash_relative_path(relative)
            if path_hash in seen:
                raise IngestError(f"规范化路径发生冲突：{relative}")
            seen.add(path_hash)
            row = self.db.execute(_LOOKUP, (path_hash,)).fetchone()
            if row and self.requested is not None and _path_key(row["relative_path"]) != _path_key(relative):
                raise IngestError(f"规范化路径发生冲突：{relative}")
            mapping = mappings.get(_path_key(relative))
            path = self.owner.external_dir / relative
            if self.requested is not None:
                _safe_source_path(self.owner.external_dir, relative)
            try:
                snapshot = _snapshot(path)
            except FileNotFoundError:
                if self.requested is None:
                    raise  # 枚举后文件消失，本轮快照不完整。
                if row:
                    self.missing(row)
                continue
            if _missing_original(self.owner, row, mapping):
                self.orphans[relative] = row["source_id"] if row else None
                if row:
                    self.missing(row)
                continue
            original = mapping or str(path)
            if row and mapping is None and (row["library_path"] or row["source_uri"]):
                original = row["original_path"]
            self.visit(row, path_hash, relative, path, original, snapshot)
            added |= row is None or row["exists_status"] != "active"

        if self.requested is None:
            rows = self.db.execute("""
                SELECT source_id, path_hash, relative_path, exists_status,
                       original_path, library_path, source_uri FROM sources
            """)
            for row in rows:
                if row["path_hash"] not in seen:
                    relative = row["relative_path"]
                    mapping = mappings.get(_path_key(relative))
                    if _missing_original(self.owner, row, mapping) and (mapping or row["exists_status"] == "active"):
                        self.orphans[relative] = row["source_id"]
                    self.missing(row)
            for relative, original in mappings.items():
                if _hash_relative_path(relative) not in seen and _missing_original(self.owner, None, original):
                    self.orphans.setdefault(Path(relative).as_posix(), None)
        self.db.executemany(
            "UPDATE sources SET exists_status = 'deleted', updated_at = ? WHERE source_id = ?",
            ((self.now, source_id) for source_id in self.result.newly_deleted_source_ids),
        )
        if self.requested is not None and added:
            count = self.db.execute("SELECT COUNT(*) FROM sources WHERE exists_status = 'active'").fetchone()[0]
            self.check_capacity(count)
        return self.result

    def missing(self, row: sqlite3.Row) -> None:
        source_id = row["source_id"]
        self.result.deleted_source_ids.append(source_id)
        if row["exists_status"] != "deleted":
            self.result.newly_deleted_source_ids.append(source_id)
            if (row["relative_path"] not in self.orphans and row["source_uri"] is None
                    and _path_key(row["original_path"]) == _path_key(self.owner.external_dir / row["relative_path"])):
                self.missing_local.append(source_id)

    def visit(self, row, path_hash, relative, path, original, snapshot) -> None:
        cached = row is not None and snapshot == (row["size_bytes"], row["mtime_ns"], row["file_id"])
        if (cached and not self.verify and row["exists_status"] == "active"
                and row["content_hash"] and row["content_hash"] == row["scanned_hash"]):
            digest = row["content_hash"]
        else:
            self.hashed_bytes += snapshot[0]
            budget = self.settings.scan_max_hash_bytes
            if budget is not None and self.hashed_bytes > budget:
                raise IngestError(f"扫描哈希字节数 {self.hashed_bytes} 超过预算 scan_max_hash_bytes={budget}")
            digest = _digest(path, snapshot, self.settings.scan_hash_block_bytes)

        if row is None:
            source_id = str(uuid4())
            self.db.execute("""
                INSERT INTO sources (
                    source_id, original_path, relative_path, path_hash, content_hash,
                    graph_status, rag_status, exists_status, created_at, updated_at, library_path
                ) VALUES (?, ?, ?, ?, ?, 'pending', 'pending', 'active', ?, ?, ?)
            """, (source_id, original, relative, path_hash, digest, self.now, self.now,
                  _library_path(self.owner, original)))
            self.result.new_source_ids.append(source_id)
        else:
            source_id = row["source_id"]
            restored = row["exists_status"] != "active"
            changed = restored or row["content_hash"] != digest
            # 局部重建可能先更新全局指纹，其他文件仍须按上次扫描的指纹失效。
            graph = row["graph_hash"] is not None and (
                (self.graph_changed and row["graph_status"] == "ready")
                or row["graph_signature"] not in (None, self.graph_signature)
            )
            rag = self.rag_changed or (
                row["rag_hash"] is not None and row["rag_signature"] not in (None, self.rag_signature)
            )
            if changed or graph or rag:
                self.result.changed_source_ids.append(source_id)
            else:
                self.result.unchanged_source_ids.append(source_id)
            if changed or graph or rag or row["original_path"] != original or row["relative_path"] != relative:
                graph_status, rag_status = row["graph_status"], row["rag_status"]
                if changed:
                    graph_status = "pending" if restored or digest != row["graph_hash"] else "ready"
                    rag_status = "pending" if restored or digest != row["rag_hash"] else "ready"
                self.db.execute("""
                    UPDATE sources SET original_path = ?, relative_path = ?, content_hash = ?,
                        graph_status = ?, rag_status = ?, exists_status = 'active',
                        updated_at = ?, library_path = ? WHERE source_id = ?
                """, (original, relative, digest, "pending" if graph else graph_status,
                      "pending" if rag else rag_status, self.now, _library_path(self.owner, original), source_id))
            if (cached and row["scanned_hash"] == digest and row["graph_signature"] == self.graph_signature
                    and row["rag_signature"] == self.rag_signature):
                return
        self.db.execute("""
            INSERT INTO source_scan (
                source_id, size_bytes, mtime_ns, file_id, scanned_hash, graph_signature, rag_signature
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id) DO UPDATE SET
                size_bytes = excluded.size_bytes, mtime_ns = excluded.mtime_ns,
                file_id = excluded.file_id, scanned_hash = excluded.scanned_hash,
                graph_signature = excluded.graph_signature, rag_signature = excluded.rag_signature
        """, (source_id, *snapshot, digest, self.graph_signature, self.rag_signature))


def _scan(self, requested: set[str] | None, verify: bool) -> ScanResult:
    if self._factory is not None:
        from .scan_repository import scan_repository
        started_at = time.perf_counter()
        with self._write_lock:
            result, hashed_bytes = scan_repository(self, requested, verify)
        self._log_event(
            "scan",
            f"new={len(result.new_source_ids)}, changed={len(result.changed_source_ids)}, "
            f"unchanged={len(result.unchanged_source_ids)}, deleted={len(result.deleted_source_ids)}, "
            f"hashed_bytes={hashed_bytes}",
            _elapsed_ms(started_at),
        )
        return result
    started_at = time.perf_counter()
    with self._write_lock:
        with closing(connect_sources(self.paths)) as db, db:
            job = _Scan(self, db, requested, verify)
            result = job.run()
        # 文件和其他库不属于 sources 事务；校验或提交失败时不能提前清理。
        for source_id in job.missing_local:
            self._delete_source_data(source_id)
        for relative, source_id in job.orphans.items():
            self._delete_source_file(relative)
            if source_id:
                self._delete_source_data(source_id)
            else:
                self.file_map.delete_by_markdown(relative)
    self._log_event(
        "scan",
        f"new={len(result.new_source_ids)}, changed={len(result.changed_source_ids)}, "
        f"unchanged={len(result.unchanged_source_ids)}, deleted={len(result.deleted_source_ids)}, "
        f"hashed_bytes={job.hashed_bytes}",
        _elapsed_ms(started_at),
    )
    return result


def scan_sources(self, *, verify_content: bool = False) -> ScanResult:
    """全库扫描；后台对账时忽略元数据缓存，重新计算所有内容哈希。"""
    return _scan(self, None, verify_content)


def scan_paths(self, requested: set[str]) -> ScanResult:
    """显式路径是变更信号，即使时间戳被恢复也核验这些文件。"""
    return _scan(self, requested, True)


def _library_path(self, original_path: str) -> str | None:
    if "://" in original_path or Path(original_path).is_relative_to(self.external_dir):
        return None
    try:
        return Path(original_path).resolve().relative_to(
            (self.external_dir.parent / "originals").resolve()
        ).as_posix()
    except ValueError:
        # External synchronization has a source URI, not a local original file.
        return None

def _source_record_from_row(row: sqlite3.Row) -> _SourceRecord:
    return _SourceRecord(
        source_id=row["source_id"],
        relative_path=row["relative_path"],
        content_hash=row["content_hash"],
        graph_hash=row["graph_hash"],
        rag_hash=row["rag_hash"],
        graph_status=row["graph_status"],
        rag_status=row["rag_status"],
    )
