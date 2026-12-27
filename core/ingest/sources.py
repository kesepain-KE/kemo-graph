from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import replace
from core.common.batching import batched
from pathlib import Path
from core.documents.evidence import source_text
from core.settings import PROJECT_ROOT
from core.storage import connect_sources
from core.storage.contracts.repository import SourceFilter
from core.ingest.scan import _SourceRecord, _source_record_from_row
from core.common import now_iso as _now_iso
from core.documents.errors import DocumentContentConflictError, IngestError, SourceChangedDuringIngest
from core.documents.paths import _hash_relative_path, _path_key, _safe_source_path


class _OrderedPathSet(set[str]):
    def __init__(self, values=()):
        self.order = tuple(dict.fromkeys(values))
        super().__init__(self.order)

    def __iter__(self):
        return iter(self.order)


def _normalize_requested_paths(
    self, paths: Sequence[Path | str] | None
) -> set[str] | None:
    if paths is None:
        return None
    normalized: list[str] = []
    for value in paths:
        path = Path(value)
        if ".." in path.parts:
            raise IngestError(f"非法 Markdown 相对路径：{path}")
        if path.is_absolute():
            try:
                path = path.relative_to(self.external_dir)
            except ValueError as exc:
                raise IngestError(f"路径不在 Markdown 目录内：{path}") from exc
        elif (PROJECT_ROOT / path).is_relative_to(self.external_dir):
            path = (PROJECT_ROOT / path).relative_to(self.external_dir)
        if path.anchor or path.suffix.casefold() != ".md":
            raise IngestError(f"非法 Markdown 相对路径：{path}")
        value = path.as_posix()
        normalized.append(value)
    return _OrderedPathSet(normalized)


_ACTIVE = """
    SELECT source_id, relative_path, content_hash,
           graph_hash, rag_hash, graph_status, rag_status
    FROM sources WHERE exists_status = 'active'
"""


def _select_active_sources(
    self,
    requested_paths: set[str] | None,
    mode: str,
    *,
    include_failed: bool = False,
    allow_missing: bool = False,
) -> list[_SourceRecord]:
    if self._factory is not None:
        with self._factory.snapshot() as read:
            if requested_paths is not None:
                rows, missing = [], []
                for batch in batched(requested_paths, 400):
                    hashes = tuple(map(_hash_relative_path, batch))
                    by_hash = {r.path_hash: r for r in read.sources.lookup("path_hash", hashes)}
                    for path, key in zip(batch, hashes):
                        row = by_hash.get(key)
                        if (row is None or row.exists_status != "active"
                                or _path_key(row.relative_path) != _path_key(path)):
                            missing.append(path)
                        else:
                            rows.append(row)
                if missing and not allow_missing:
                    raise IngestError(f"请求的 Markdown 文档不存在：{missing}")
            else:
                wanted = {"pending", "failed"} if include_failed else {"pending"}
                rows = (r for r in read.sources.stream(SourceFilter(status="active")) if any(
                    getattr(r, f"{pipe}_status") in wanted
                    for pipe in ("graph", "rag") if mode in {pipe, "both"}
                ))
            return [_SourceRecord(r.source_id, r.relative_path, r.content_hash,
                                  r.graph_hash, r.rag_hash, r.graph_status, r.rag_status)
                    for r in rows]
    connection = connect_sources(self.paths)
    try:
        if requested_paths is not None:
            records = []
            missing = []
            for path in sorted(requested_paths):
                row = connection.execute(
                    _ACTIVE + " AND path_hash = ?", (_hash_relative_path(path),)
                ).fetchone()
                if row is None or row["relative_path"] != path:
                    missing.append(path)
                else:
                    records.append(_source_record_from_row(row))
            if missing and not allow_missing:
                raise IngestError(f"请求的 Markdown 文档不存在：{missing}")
            return records

        statuses = "('pending', 'failed')" if include_failed else "('pending')"
        conditions = " OR ".join(
            f"{pipeline}_status IN {statuses}"
            for pipeline in ("graph", "rag") if mode in {pipeline, "both"}
        )
        rows = connection.execute(_ACTIVE + f" AND ({conditions}) ORDER BY relative_path")
        return [_source_record_from_row(row) for row in rows]
    finally:
        connection.close()


def failed_sources(self, requested_paths: set[str] | None, mode: str) -> list[_SourceRecord]:
    return [
        row for row in _select_active_sources(
            self, requested_paths, mode, include_failed=True, allow_missing=True
        )
        if row.graph_status == "failed" or row.rag_status == "failed"
    ]


def _read_source_text(self, record: _SourceRecord) -> str:
    path = _safe_source_path(self.external_dir, record.relative_path)
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IngestError(
            f"无法读取 UTF-8 Markdown：{record.relative_path}: {exc}"
        ) from exc
    actual_hash = hashlib.sha256(raw).hexdigest()
    if actual_hash != record.content_hash:
        self._register_concurrent_change(record.source_id, actual_hash, expected_hash=record.content_hash)
        raise SourceChangedDuringIngest(
            f"文档在扫描后再次变化，已保持 pending：{record.relative_path}"
        )
    return source_text(text)

def _register_concurrent_change(self, source_id: str, content_hash: str, *, expected_hash: str | None = None) -> None:
    if self._factory is not None:
        with self._factory.snapshot() as read:
            row = read.sources.get(source_id)
            if row is None:
                return
            expected = row.content_hash if expected_hash is None else expected_hash
            pin = read.pin
        with self._factory.write(frozenset({"sources"}), expected=pin.rev) as tx:
            current = tx.sources.get(source_id)
            if current is None:
                return
            if current.content_hash != expected:
                raise DocumentContentConflictError("文档内容已变化，拒绝覆盖")
            updated = replace(current, content_hash=content_hash, graph_status="pending",
                              rag_status="pending", updated_at=_now_iso())
            tx.sources.put(updated, previous_hash=expected)
            self._factory.publish()
        return
    connection = connect_sources(self.paths)
    try:
        connection.execute(
            """
                UPDATE sources
                SET content_hash = ?, graph_status = 'pending',
                    rag_status = 'pending', updated_at = ?
                WHERE source_id = ?
                """,
            (content_hash, _now_iso(), source_id),
        )
        connection.commit()
    finally:
        connection.close()

def _source_relative_path(self, source_id: str) -> str:
    if self._factory is not None:
        with self._factory.snapshot() as read:
            row = read.sources.get(source_id)
            return row.relative_path if row is not None else source_id
    connection = connect_sources(self.paths)
    try:
        row = connection.execute(
            "SELECT relative_path FROM sources WHERE source_id = ?", (source_id,)
        ).fetchone()
    finally:
        connection.close()
    return row["relative_path"] if row is not None else source_id
