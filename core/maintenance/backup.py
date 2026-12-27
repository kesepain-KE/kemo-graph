from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from core.common import write_bytes_atomic, write_json_atomic
from core.maintenance.capacity import snapshot_preflight
from core.rag import flat_delta, vector_journal
from core.storage.contracts import require_lite
from core.maintenance.consistency import INDEXES, audit, projection
from core.maintenance.control import Control
from core.settings import AppConfig
from core.storage import DatabasePaths, get_database_paths, get_knowledge_base_lock
from core.storage.lite_snapshot import copy_projection, reserve_writers, snapshot_hashes

MANIFEST = "lite-backup.json"


def _tables(db):
    # 只摘要物理表；视图、FTS 虚表和 shadow 随 SQLite 快照保存，但不是额外事实源。
    for schema, name, kind, _, without_rowid, *_ in db.execute("PRAGMA table_list"):
        if schema not in {"main", "g", "r", "cache"} or kind != "table" or name.startswith("sqlite_"):
            continue
        quoted = '"' + name.replace('"', '""') + '"'
        order = "rowid"
        if without_rowid:
            columns = db.execute(f"PRAGMA {schema}.table_info({quoted})")
            order = ",".join(str(c[0] + 1) for c in sorted(columns, key=lambda c: c[5]) if c[5])
        key = name if schema == "main" else f"{schema}.{name}"
        yield key, f"SELECT * FROM {schema}.{quoted} ORDER BY {order}"


def _evidence(paths, settings, control):
    checks = audit(paths, settings, control, cache=False)
    errors = {k: v for k, v in checks.items() if v["status"] == "error"}
    if errors:
        raise ValueError(f"投影验证失败：{errors}")
    tables = {}
    with projection(paths, control) as db:
        for table, query in _tables(db):
            digest = hashlib.sha256()
            count = 0
            # backup API 保留 rowid，逐行比对含 ID、来源元数据、关系端点及向量 BLOB 的完整记录。
            for row in db.execute(query):
                control.check()
                data = json.dumps(
                    row,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=lambda blob: hashlib.sha256(blob).hexdigest(),
                )
                digest.update(data.encode() + b"\n")
                count += 1
            tables[table] = dict(count=count, sha256=digest.hexdigest())
    return {
        "warnings": sorted(
            k
            for k, v in checks.items()
            if v["status"] == "warning" and k != "future_current_candidates"
        ),
        "tables": tables,
        "space": checks["space"],
        "indexes": {k: checks[k] for k in INDEXES},
        "fts": checks["chunk_fts_v1"],
    }


def _new_target(source: Path, destination: Path) -> DatabasePaths:
    root = destination.resolve()
    if root.is_relative_to(source) or source.is_relative_to(root):
        raise ValueError("目标必须独立于源库")
    root.mkdir(parents=True, exist_ok=False)
    return get_database_paths(root)


def _refresh_counts(target):
    # 提交到发布之间崩溃，JSON 计数可能落后；只校正新副本的派生计数，不推测模型身份。
    with flat_delta.reader(target.rag_db) as db:
        if vector_journal.state(db, "embeddings") is None:
            return
        meta = json.loads(target.rag_meta.read_text(encoding="utf-8"))
        meta["total_chunks"] = db.execute("SELECT count(*) FROM chunks").fetchone()[0]
        meta["total_vectors"] = db.execute("SELECT count(*) FROM embeddings").fetchone()[0]
        space = vector_journal.first_space(db, "embeddings")
        if not meta.get("vector_space_id") or not space:
            meta["vector_space_id"] = space
        write_json_atomic(target.rag_meta, meta)


def backup_lite(
    paths: DatabasePaths, destination: Path, settings: AppConfig, *, cancel=None, deadline=None
) -> dict:
    """生成新投影快照，只有最后发布清单才算成功；不覆盖历史快照。"""
    require_lite(settings)
    control = Control.start(settings, cancel, deadline)

    def replay(db, path, current):
        # outbox 自上次 compact 起按 ID 合并。LEFT JOIN 权威行，缺行必须重放为 NULL 墓碑。
        meta = flat_delta.projection(current)

        def changes():
            for change in flat_delta.changes(db, meta, -1):
                control.check()
                yield change

        flat_delta.write(path, meta, changes(), reset=True)

    with (
        control.locked(get_knowledge_base_lock(paths.data_dir)),
        control.locked(get_knowledge_base_lock(paths.vector_index_dir)),
    ):
        snapshot_preflight(paths, destination, settings)
        target = _new_target(paths.data_dir, destination)
        with reserve_writers(paths, control.check):
            copy_projection(paths, target, control.check, replay=replay)
            captured = time.time()
    _refresh_counts(target)
    manifest = dict(
        format=1,
        created_at=captured,
        source=str(paths.data_dir),
        evidence=_evidence(target, settings, control),
        files=snapshot_hashes(target, control.check),
    )
    control.check()
    write_bytes_atomic(
        target.data_dir / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2).encode()
    )
    return manifest


def restore_lite(
    backup: Path, scratch: Path, settings: AppConfig, *, cancel=None, deadline=None
) -> dict:
    """仅向新的 scratch 恢复可信快照；不在此入口切换生产路径。"""
    require_lite(settings)
    control = Control.start(settings, cancel, deadline)
    control.check()
    source = get_database_paths(backup)
    manifest = json.loads((source.data_dir / MANIFEST).read_text(encoding="utf-8"))
    if manifest["format"] != 1 or snapshot_hashes(source, control.check) != manifest["files"]:
        raise ValueError("备份版本或文件 SHA-256 不符")
    origin = Path(manifest["source"]).resolve()
    if scratch.resolve().is_relative_to(origin):
        raise ValueError("scratch 不能位于原库内")
    snapshot_preflight(source, scratch, settings)
    target = _new_target(source.data_dir, scratch)
    copy_projection(source, target, control.check)
    evidence = _evidence(target, settings, control)
    if evidence != manifest["evidence"]:
        raise ValueError("恢复后表、向量空间或 FAISS 排序不同")
    control.check()
    return evidence
