"""Factory 扫描：只在快照中比较元数据，文件计划与正文读取不占用连接。"""
from __future__ import annotations

from dataclasses import dataclass, replace
from core.common.batching import batched
from pathlib import Path
from uuid import uuid4

from core.common import now_iso
from core.documents.chunker.engine import chunking_signature
from core.documents.errors import DocumentContentConflictError, IngestError
from core.documents.file_map import FileMapStore
from core.documents.library import _is_link
from core.documents.paths import _hash_relative_path, _path_key, _safe_source_path
from core.storage.contracts.repository import Scan, Source, SourceFilter

from .scan import (
    ScanResult, _digest, _library_path, _missing_original, _snapshot, _walk_markdown,
)


@dataclass(slots=True)
class _Plan:
    relative: str
    key: str
    stamp: tuple[int, int, str] | None
    original: str
    library: str | None
    mapped: bool
    source_id: str | None = None
    previous_hash: str | None = None
    digest: str | None = None
    stale_digest: str | None = None
    restored: bool = False
    metadata_changed: bool = False
    scan_changed: bool = False
    graph_changed: bool = False
    rag_changed: bool = False

    @property
    def changed(self):
        return (self.restored or self.previous_hash != self.digest
                or self.graph_changed or self.rag_changed)


def _capacity(owner, count):
    limit = owner.settings.max_documents
    if count > limit:
        raise IngestError(f"Markdown 文档数 {count} 超过配置上限 max_documents={limit}")
    if count >= limit * owner.settings.scan_warn_ratio:
        owner._log_event("scan_capacity", f"documents={count}, max_documents={limit}", level="WARNING")


def _deletion(reason):
    raise IngestError(f"Heavy 删除链路尚未迁移；{reason}，未执行任何写入")


def _files(owner, requested):
    root = owner.external_dir
    if requested is None:
        paths = []
        for name in _walk_markdown(root):
            paths.append(name)
            if len(paths) > owner.settings.max_documents:
                _capacity(owner, len(paths))
        _capacity(owner, len(paths))
        keys = None
    else:
        paths = requested
        keys = {_path_key(name) for name in paths}

    mappings = {}
    for item in FileMapStore.load_existing(root / "file_map.json"):
        key = _path_key(item.markdown_path)
        if keys is not None and key not in keys:
            continue
        mappings[key] = item.original_path

    plans = {}
    for name in sorted(paths, key=str.casefold):
        key = _hash_relative_path(name)
        if key in plans:
            raise IngestError(f"规范化路径发生冲突：{name}")
        path = root / name
        if requested is not None:
            _safe_source_path(root, name)
            parent = path.parent
            while parent != root:
                if parent.exists() and _is_link(parent):
                    raise IngestError(f"Markdown 目录不支持链接：{parent}")
                parent = parent.parent
        try:
            stamp = _snapshot(path)
        except FileNotFoundError:
            if requested is None:
                raise
            stamp = None
        mapping = mappings.pop(_path_key(name), None)
        if mapping is not None and _missing_original(owner, None, mapping):
            _deletion("发现孤儿 file_map 映射")
        original = mapping or str(path)
        plans[key] = _Plan(name, key, stamp, original, _library_path(owner, original), mapping is not None)
    # 全库枚举不会返回已消失的 Markdown，仍须核对剩余映射。
    for name, original in mappings.items():
        if _hash_relative_path(name) in plans:
            raise IngestError(f"规范化路径发生冲突：{name}")
        if _missing_original(owner, None, original):
            _deletion("发现孤儿 file_map 映射")
    return plans


def _batches(sources, plans):
    for batch in batched(plans, 400):
        rows = {r.path_hash: r for r in sources.lookup("path_hash", tuple(p.key for p in batch))}
        ids = tuple(r.source_id for r in rows.values())
        scans = {s.source_id: s for s in sources.scans(ids)} if ids else {}
        yield batch, rows, scans


def _compare(plan, row, scan, graph, rag):
    """只保留差异和 CAS 键；不跨批持有 Source/Scan 或来源的大段元数据。"""
    if row is not None:
        if _path_key(row.relative_path) != _path_key(plan.relative):
            raise IngestError(f"规范化路径发生冲突：{plan.relative}")
        plan.source_id = row.source_id
        plan.previous_hash = row.content_hash
        plan.restored = row.exists_status != "active"
        if not plan.mapped and (row.source_uri is not None or row.library_path is not None):
            plan.original, plan.library = row.original_path, row.library_path
        plan.metadata_changed = (row.original_path != plan.original or row.library_path != plan.library
                                 or row.relative_path != plan.relative)
        plan.graph_changed = row.graph_hash is not None and (scan is None or scan.graph_signature != graph)
        plan.rag_changed = row.rag_hash is not None and (scan is None or scan.rag_signature != rag)
    same_stamp = scan is not None and plan.stamp == (scan.size_bytes, scan.mtime_ns, scan.file_id)
    cached = same_stamp and bool(scan.scanned_hash) and scan.scanned_hash == plan.previous_hash
    if same_stamp and not cached and not plan.restored:
        plan.stale_digest = scan.scanned_hash
    plan.scan_changed = not cached or scan.graph_signature != graph or scan.rag_signature != rag
    return cached and not plan.restored


def _read_plan(read, plans, full, verify, graph, rag, result):
    if full:
        for row in read.sources.stream(SourceFilter()):
            if row.path_hash not in plans:
                if row.exists_status != "deleted":
                    _deletion("全库扫描发现缺失来源")
                result.deleted_source_ids.append(row.source_id)

    activated = set()
    has_graph = has_rag = False
    for batch, rows, scans in _batches(read.sources, plans.values()):
        for plan in batch:
            row = rows.get(plan.key)
            scan = scans.get(row.source_id) if row else None
            cached = _compare(plan, row, scan, graph, rag)
            if plan.stamp is None:
                if row is not None:
                    if row.exists_status != "deleted":
                        _deletion("定向扫描发现缺失来源")
                    result.deleted_source_ids.append(row.source_id)
                continue
            if row is None:
                plan.source_id = str(uuid4())
            if not full and (row is None or plan.restored):
                activated.add(plan.source_id)
            if cached and not verify:
                plan.digest = row.content_hash
            if scan is not None:
                has_graph |= bool(scan.graph_signature)
                has_rag |= bool(scan.rag_signature)

    # 仅全库无签名时，才用已有派生数据判断是否整体失效。
    reset_graph = full and not has_graph and any(read.graph.counts().values.values())
    reset_rag = full and not has_rag and any(read.rag.counts().values.values())
    count = read.sources.count(SourceFilter(status="active")) + len(activated) if activated else None
    return count, reset_graph, reset_rag


def _source(plan, row, now):
    if row is None:
        return Source(
            source_id=plan.source_id, original_path=plan.original, relative_path=plan.relative,
            path_hash=plan.key, content_hash=plan.digest, created_at=now, updated_at=now,
            library_path=plan.library,
        )
    graph, rag = row.graph_status, row.rag_status
    if row.content_hash != plan.digest or plan.restored:
        graph = "pending" if plan.restored or plan.digest != row.graph_hash else "ready"
        rag = "pending" if plan.restored or plan.digest != row.rag_hash else "ready"
    return replace(
        row, original_path=plan.original, relative_path=plan.relative, library_path=plan.library,
        content_hash=plan.digest, updated_at=now, exists_status="active",
        graph_status="pending" if plan.graph_changed else graph,
        rag_status="pending" if plan.rag_changed else rag,
    )


def _publish(factory, pin, pending, graph, rag, reset_graph, reset_rag):
    now = now_iso()
    with factory.write(frozenset({"sources"}), expected=pin.rev) as tx:
        for batch, rows, scans in _batches(tx.sources, pending):
            updates = []
            for plan in batch:
                row = rows.get(plan.key)
                if ((row is None) != (plan.previous_hash is None)
                        or row and (row.source_id != plan.source_id or row.content_hash != plan.previous_hash)):
                    raise DocumentContentConflictError("扫描期间来源已变化，拒绝覆盖")
                scan = scans.get(plan.source_id)
                _compare(plan, row, scan, graph, rag)
                plan.graph_changed |= reset_graph
                plan.rag_changed |= reset_rag
                if plan.changed or plan.metadata_changed:
                    tx.sources.put(_source(plan, row, now), previous_hash=plan.previous_hash)
                if plan.scan_changed or scan.scanned_hash != plan.digest:
                    size, mtime, file_id = plan.stamp
                    updates.append(Scan(
                        source_id=plan.source_id, size_bytes=size, mtime_ns=mtime, file_id=file_id,
                        scanned_hash=plan.digest, graph_signature=graph, rag_signature=rag,
                        original_stamp=scan.original_stamp if scan else None,
                        original_digest=scan.original_digest if scan else None,
                    ))
            if updates:
                tx.sources.put_scans(updates)
        factory.publish()


def scan_repository(owner, requested: set[str] | None, verify: bool) -> tuple[ScanResult, int]:
    factory, settings = owner._factory, owner.settings
    with factory.snapshot() as read:
        pin = read.pin
    plans = _files(owner, requested)
    graph, rag = settings.graph_extraction_signature(), chunking_signature(settings)
    result = ScanResult([], [], [], [], [])
    with factory.snapshot(expected=pin.rev) as read:
        count, reset_graph, reset_rag = _read_plan(
            read, plans, requested is None, verify, graph, rag, result,
        )
    if count is not None:
        _capacity(owner, count)

    hashed_bytes = 0
    pending = []
    for plan in plans.values():
        if plan.stamp is None:
            continue
        if plan.digest is None:
            hashed_bytes += plan.stamp[0]
            budget = settings.scan_max_hash_bytes
            if budget is not None and hashed_bytes > budget:
                raise IngestError(f"扫描哈希字节数 {hashed_bytes} 超过预算 scan_max_hash_bytes={budget}")
            plan.digest = _digest(owner.external_dir / plan.relative, plan.stamp, settings.scan_hash_block_bytes)
            # 只有 Source 被外部更新，正文和 stat 均停留在旧 Scan 时，不能回写旧版本。
            if plan.digest == plan.stale_digest:
                raise DocumentContentConflictError(f"正文仍为旧扫描版本，拒绝覆盖来源：{plan.relative}")
        plan.graph_changed |= reset_graph
        plan.rag_changed |= reset_rag
        if plan.previous_hash is None:
            result.new_source_ids.append(plan.source_id)
        elif plan.changed:
            result.changed_source_ids.append(plan.source_id)
        else:
            result.unchanged_source_ids.append(plan.source_id)
        if plan.changed or plan.metadata_changed or plan.scan_changed:
            pending.append(plan)
    if pending:
        _publish(factory, pin, pending, graph, rag, reset_graph, reset_rag)
    return result, hashed_bytes
