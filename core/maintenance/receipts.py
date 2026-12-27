"""Lite 维护产物：只信任调用方持有的摘要，绝不沿清单中的路径访问文件。"""
from __future__ import annotations

from dataclasses import asdict
import json
from pathlib import Path
import time

from core.common import write_bytes_atomic
from core.maintenance.backup import MANIFEST
from core.maintenance.control import Control
from core.storage import get_database_paths
from core.storage.contracts.repository import Receipt, Report, Revisions
from core.storage.lite_snapshot import file_hash, files, snapshot_hashes

RECEIPT = "maintenance-receipt.json"
CHECKPOINT = "maintenance-checkpoint.json"
MANAGED = "maintenance-manifest.json"


def absolute(value: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("维护路径必须是非空字符串")
    path = Path(value)
    if (not path.is_absolute() or ".." in path.parts or path.resolve() != path
            or any(":" in part or part.endswith((" ", ".")) for part in path.parts[1:])):
        raise ValueError("维护路径必须是规范的绝对路径，不能经过链接")
    return path.resolve()


def independent(target: Path, *roots: Path) -> None:
    if any(target.is_relative_to(root) or root.is_relative_to(target) for root in roots):
        raise ValueError("目标必须独立于源库、输入和维护目录")


def check_layout(root: Path) -> None:
    """新副本只允许固定投影层级；拒绝链接、硬链接和可覆盖主库的 SQLite 日志。"""
    paths = get_database_paths(root)
    folders = (root, paths.graph_dir, paths.rag_dir, paths.vector_index_dir)
    for folder in folders:
        if not folder.exists():
            continue
        for item in folder.iterdir():
            if item.resolve() != item or item.is_symlink():
                raise ValueError("副本存在链接")
            if item in folders:
                if not item.is_dir():
                    raise ValueError("副本目录异常")
            elif (not item.is_file() or item.stat().st_nlink != 1
                  or item.name.endswith(("-wal", "-shm", "-journal"))):
                raise ValueError("副本存在非独立文件、日志或未知目录")


def _hashes(root: Path, kind: str, control: Control) -> dict:
    check_layout(root)
    paths = get_database_paths(root)
    hashes = snapshot_hashes(paths, control.check)
    if kind == "shadow":
        for path in (root / CHECKPOINT, paths.rerank_cache, root / "file_map.json"):
            if path.exists():
                hashes[path.name] = file_hash(path, control.check)
        # 普通库整目录切换，不允许把未列入清单的文件带进正式目录。
        allowed = {path.resolve() for folder in (root, paths.graph_dir, paths.rag_dir, paths.vector_index_dir)
                   if folder.is_dir() for path in folder.iterdir() if path.is_file()}
        listed = {path.resolve() for _, path in files(paths)}
        listed.add(paths.rerank_cache.resolve())
        listed.update({(root / CHECKPOINT).resolve(), (root / RECEIPT).resolve(), (root / MANAGED).resolve()})
        if allowed - listed:
            raise ValueError("影子文件集合含未知文件")
    return hashes


def _write(path: Path, data: dict) -> None:
    write_bytes_atomic(path, json.dumps(data, ensure_ascii=False, sort_keys=True,
                                        allow_nan=False, indent=2).encode())


def _payload(kind: str, source: Path, target: Path, rev: Revisions, report: Report,
             files: dict, created_at: float, **extra) -> dict:
    return dict(format=1, kind=kind, source=str(source), target=str(target), rev=asdict(rev),
                created_at=created_at, files=files, report=asdict(report), **extra)


def publish(kind: str, source: Path, target: Path, rev: Revisions, report: Report,
            control: Control, *, backup: dict | None = None, **extra) -> Receipt:
    files = _hashes(target, kind, control)
    if backup is not None:
        if files != backup["files"]:
            raise ValueError("备份文件 SHA-256 已变化")
        manifest = target / MANIFEST
        created = backup["created_at"]
    else:
        manifest = target / MANAGED
        created = time.time()
    data = _payload(kind, source, target, rev, report, files, created, **extra)
    if backup is None:
        _write(manifest, data)
    sha = file_hash(manifest, control.check)
    control.check()
    _write(target / RECEIPT, dict(data, manifest_hash=sha))
    return Receipt(target=str(target), baseline=str(source), rev=rev, report=report, manifest_hash=sha)


def verify(kind: str, source: Path, receipt: Receipt, control: Control) -> dict:
    root = absolute(receipt.target)
    independent(root, source)
    if receipt.baseline != str(source) or not receipt.report.ok or receipt.report.errors:
        raise ValueError("维护回执来源或验证状态不符")
    check_layout(root)
    path = root / (MANIFEST if kind == "backup" else MANAGED)
    if file_hash(path, control.check) != receipt.manifest_hash:
        raise ValueError("清单 SHA-256 不符")
    manifest = json.loads(path.read_text(encoding="utf-8"))
    files = _hashes(root, kind, control)
    if (not isinstance(manifest, dict) or manifest.get("format") != 1
            or manifest.get("source") != str(source) or manifest.get("files") != files):
        raise ValueError("清单来源、版本或文件 SHA-256 不符")
    extra = {}
    if kind == "shadow":
        extra = {key: manifest.get(key) for key in ("fingerprint", "shadow", "backup_path", "generation")}
    data = _payload(kind, source, root, receipt.rev, receipt.report, files,
                    manifest.get("created_at"), **extra)
    saved = json.loads((root / RECEIPT).read_text(encoding="utf-8"))
    expected = json.loads(json.dumps(data))
    # backup_lite 的原始清单保留 evidence；maintenance receipt 是权威的操作回执。
    if kind == "shadow" and expected != manifest:
        raise ValueError("影子维护清单不匹配")
    if saved != dict(expected, manifest_hash=receipt.manifest_hash):
        raise ValueError("维护回执不匹配")
    return manifest
