from __future__ import annotations

import ctypes
import os
import shutil
import sqlite3
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path

from core.rag.index import faiss
from core.settings import AppConfig
from core.storage.fulltext import load_simple
from core.storage.lite_snapshot import files

MIB = 1 << 20


class RebuildError(RuntimeError):
    """知识库重建未通过预检或完整性检查。"""


@dataclass(frozen=True)
class Workload:
    documents: int
    vectors: int
    text_bytes: int = 0
    existing_bytes: int = 0
    largest_document: int = 0
    incremental: bool = False
    batch_vectors: int = 0

    def __post_init__(self):
        if min(vars(self).values()) < 0:
            raise ValueError("容量参数不能为负")


def available_memory() -> int:
    if os.name == "nt":

        class Memory(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64)
                for name in (
                    "total",
                    "available",
                    "page",
                    "free_page",
                    "virtual",
                    "free_virtual",
                    "extended",
                )
            ]

        status = Memory()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            raise ctypes.WinError()
        return status.available
    try:
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, AttributeError) as exc:
        raise RebuildError("无法读取可用物理内存，拒绝重建") from exc


def estimate(work: Workload, settings: AppConfig) -> dict:
    limits = settings.maintenance
    raw = work.vectors * settings.models.embedding_dimensions * 4
    # 增量只写变更行和日志。全量代另计 SQLite、delta、compact 暂存和保留代。
    batch = settings.vector_search.flat_batch_size * settings.models.embedding_dimensions * 4
    changed = work.batch_vectors * settings.models.embedding_dimensions * 4
    projection = max(work.existing_bytes, 2 * raw + 4 * work.text_bytes + 4096 * work.documents)
    disk = 4 * changed + 4 * work.largest_document if work.incremental else 2 * projection + raw
    disk += limits.reserve_disk_mib * MIB
    # FlatFile 分块读取；嵌入响应、矩阵和验证副本可能同时存在。全库操作按保守多份峰值准入。
    memory = (
        (6 * changed if work.incremental else 3 * raw + 768 * work.vectors)
        + 4 * batch
        + settings.vector_search.flat_cache_bytes
        + work.documents * 1024
        + 32 * work.largest_document
        + (128 + limits.reserve_memory_mib) * MIB
    )
    return dict(
        documents=work.documents,
        vectors=work.vectors,
        raw_bytes=raw,
        required_disk=disk,
        peak_memory=memory,
        connections=6,
        incremental=work.incremental,
        timeout_seconds=limits.timeout_seconds,
    )


def preflight(parent: Path, work: Workload, settings: AppConfig) -> dict:
    limits = settings.maintenance
    report = estimate(work, settings)
    report.update(
        free_disk=shutil.disk_usage(parent).free,
        free_memory=available_memory(),
        max_documents=settings.max_documents,
        max_vectors=limits.vector_capacity,
        max_connections=limits.connection_limit,
        request_timeout=settings.kemo.request_timeout,
    )
    problems = []
    for name, need, available in (
        ("磁盘", "required_disk", "free_disk"),
        ("内存", "peak_memory", "free_memory"),
        ("文档", "documents", "max_documents"),
        ("向量", "vectors", "max_vectors"),
        ("连接", "connections", "max_connections"),
        ("单请求超时", "request_timeout", "timeout_seconds"),
    ):
        if report[need] > report[available]:
            problems.append(f"{name} {report[need]} > {report[available]}")
    try:
        if faiss is None or not hasattr(sqlite3.Connection, "backup"):
            raise RuntimeError("缺少 FAISS 或 SQLite backup")
        with ExitStack() as stack:
            for _ in range(report["connections"]):
                db = stack.enter_context(closing(sqlite3.connect(":memory:")))
            load_simple(db)
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize='simple')")
            faiss.IndexIDMap2(faiss.IndexFlatIP(settings.models.embedding_dimensions))
    except Exception as exc:
        problems.append(f"依赖不可用：{exc}")
    if problems:
        raise RebuildError(f"预检失败：{'; '.join(problems)}；估算（字节）：{report}")
    return report


def snapshot_preflight(paths, destination, settings):
    """新快照和恢复都需要独立空间，不能假设 WAL 已回写或 delta 已生成。"""
    parent = destination.resolve()
    while not parent.exists():
        parent = parent.parent
    sizes = {}
    for key, path in files(paths):
        wal = Path(str(path) + "-wal")
        sizes[key] = path.stat().st_size + (wal.stat().st_size if wal.is_file() else 0)
    limits = settings.maintenance
    disk = sum(sizes.values()) + 2 * sizes["rag_db"] + limits.reserve_disk_mib * MIB
    # 在线备份分页；全量检查按块验证并流式哈希，另留原生缓冲和页缓存。
    block = max(512, settings.vector_search.flat_batch_size) * settings.models.embedding_dimensions * 4
    memory = (128 + limits.reserve_memory_mib) * MIB + 6 * block
    for resource, need, available in (
        ("连接", 6, limits.connection_limit),
        ("磁盘", disk, shutil.disk_usage(parent).free),
        ("内存", memory, available_memory()),
    ):
        if need > available:
            raise RebuildError(f"快照预检失败：{resource} {need} > {available}")
