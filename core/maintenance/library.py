from __future__ import annotations

import hashlib
from contextlib import closing
from typing import Any
from core.documents.errors import DocumentNotFoundError
from core.documents import MAX_IMPORT_BYTES, SUPPORTED_IMPORT_SUFFIXES
from core.documents.library import _write_lock, original_root, resolve_path
from core.storage import connect_sources


def _scan_rows(owner: Any, path: str):
    if not owner.paths.sources_db.is_file():
        return
    with closing(connect_sources(owner.paths)) as db:
        cache = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_scan'").fetchone()
        fields = "m.original_stamp, m.original_digest" if cache else "NULL AS original_stamp, NULL AS original_digest"
        join = "LEFT JOIN source_scan AS m ON m.source_id = s.source_id" if cache else ""
        query = f"""
            SELECT s.source_id, library_path, relative_path, origin_hash, {fields}
            FROM sources AS s {join} WHERE library_path IS NOT NULL AND exists_status = 'active'
        """
        if path:
            yield from db.execute(query + " AND library_path = ?", (path,))
            # 二进制排序中以 path/ 开头的子项均位于 [path/, path0)。
            yield from db.execute(
                query + " AND library_path >= ? AND library_path < ?", (path + "/", path + "0")
            )
        else:
            yield from db.execute(query)


def refresh_library(
    owner: Any, path: str = "", *, force: bool = False, metadata_first: bool = False,
) -> dict[str, Any]:
    """Read actual files and refresh derived Markdown without model requests."""
    from core.ingest.scan import original_stamp, save_original_stamps

    with _write_lock(owner):
        original_root(owner).mkdir(parents=True, exist_ok=True)
        deleted = []
        if not path:
            from core.ingest import Ingestor
            from core.ingest.scan import cleanup_orphaned_sources

            ingestor = Ingestor(owner.data_dir, owner.external_dir, settings=owner.settings)
            _, deleted = cleanup_orphaned_sources(ingestor, remove_unmapped=True)
            if deleted:
                owner.clear_search_cache()
        root = resolve_path(owner, path, must_exist=False)
        indexed = {row["library_path"]: row for row in _scan_rows(owner, path)}
        if not root.exists() and not indexed:
            raise DocumentNotFoundError(f"文件或目录不存在：{path}")
        files = [root] if root.is_file() else [
            item for item in root.rglob("*")
            if item.is_file() and not any(part.startswith(".") for part in item.relative_to(root).parts)
        ]
        for relative, row in indexed.items():
            if not resolve_path(owner, relative, must_exist=False).is_file():
                owner.delete_document(row["source_id"])
                deleted.append(relative)
        stamps = []
        updated: list[str] = []
        errors: list[dict[str, str]] = []
        for file in files:
            relative = file.relative_to(original_root(owner)).as_posix()
            # Reject links even if they point at another file inside the library.
            resolve_path(owner, relative)
            if file.suffix.casefold() not in SUPPORTED_IMPORT_SUFFIXES:
                continue
            info = file.stat()
            if info.st_size > MAX_IMPORT_BYTES:
                errors.append({"path": relative, "message": "文件超过 50 MB 上限"})
                continue
            row = indexed.get(relative)
            if not force and row and row["origin_hash"] and (owner.external_dir / row["relative_path"]).is_file():
                stamp = original_stamp(info)
                cached = row["original_stamp"] == stamp and row["original_digest"] == row["origin_hash"]
                if metadata_first and cached:
                    continue
                if row["origin_hash"] == hashlib.sha256(file.read_bytes()).hexdigest():
                    if not cached:
                        stamps.append((stamp, row["origin_hash"], row["source_id"]))
                    continue
            try:
                owner.import_document(file, ingest_after_import=False)
                updated.append(relative)
            except Exception as exc:
                errors.append({"path": relative, "message": str(exc)})
        if stamps:
            with closing(connect_sources(owner.paths)) as db, db:
                save_original_stamps(db, stamps)
        return {"updated": updated, "deleted": deleted, "errors": errors}

def build_paths(
    owner: Any, path: str, *, reprocess: bool = False, metadata_first: bool = False,
) -> list[str]:
    result = refresh_library(owner, path, force=reprocess, metadata_first=metadata_first)
    if result["errors"]:
        raise ValueError("原文件处理失败：" + "；".join(
            f"{item['path']}: {item['message']}" for item in result["errors"]
        ))
    return [row["relative_path"] for row in _scan_rows(owner, path)]
