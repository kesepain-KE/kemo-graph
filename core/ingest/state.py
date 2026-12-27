from __future__ import annotations

from core.storage import connect_graph, connect_sources
from core.storage import read_graph_meta, write_graph_meta
from core.common import now_iso as _now_iso
from core.documents.errors import DocumentContentConflictError, IngestError
from core.storage.contracts.repository import Change

def _refresh_graph_meta(self, *, changed: bool) -> None:
    if self._factory is not None:
        raise IngestError("Heavy graph 元数据刷新尚未迁移")
    connection = connect_graph(self.paths)
    try:
        counts = connection.execute(
            """
                SELECT
                    (SELECT COUNT(*) FROM nodes) AS total_nodes,
                    (SELECT COUNT(*) FROM edges) AS total_edges,
                    (SELECT COUNT(*) FROM groups) AS total_groups
                """
        ).fetchone()
    finally:
        connection.close()
    meta = read_graph_meta(self.paths)
    meta.update(
        {
            "total_nodes": int(counts["total_nodes"]),
            "total_edges": int(counts["total_edges"]),
            "total_groups": int(counts["total_groups"]),
            "extraction_signature": self.settings.graph_extraction_signature(),
        }
    )
    if changed:
        meta["changed_since_summary"] = (
            int(meta.get("changed_since_summary", 0)) + 1
        )
    write_graph_meta(self.paths, meta)

def _transition(factory, source_id, target, status, content_hash=None):
    with factory.snapshot() as read:
        row = read.sources.get(source_id)
        if row is None:
            return
        pin = read.pin
    change = Change(
        id=source_id, hash=row.content_hash if content_hash is None else content_hash,
        pipeline=target, prior=getattr(row, f"{target}_status"), next=status,
    )
    with factory.write(frozenset({"sources"}), expected=pin.rev) as tx:
        result = tx.sources.transition([change])
        if (tuple(result.updated_ids) != (source_id,) or result.conflict_ids
                or len(result.items) != 1 or result.items[0].reason is not None
                or (result.items[0].id, result.items[0].pipeline) != (source_id, target)):
            raise DocumentContentConflictError("来源内容或状态已变化，拒绝覆盖")
        factory.publish()


def _set_source_status(self, source_id: str, target: str, status: str) -> None:
    if target not in {"graph", "rag"} or status not in {
        "pending",
        "processing",
        "ready",
        "failed",
    }:
        raise ValueError("无效的 source 状态更新")
    if self._factory is not None:
        return _transition(self._factory, source_id, target, status)
    connection = connect_sources(self.paths)
    try:
        connection.execute(
            f"UPDATE sources SET {target}_status = ?, updated_at = ? WHERE source_id = ?",
            (status, _now_iso(), source_id),
        )
        connection.commit()
    finally:
        connection.close()

def _mark_source_ready(
    self,
    source_id: str,
    target: str,
    content_hash: str,
) -> None:
    if target not in {"graph", "rag"}:
        raise ValueError("target 必须是 graph 或 rag")
    if self._factory is not None:
        return _transition(self._factory, source_id, target, "ready", content_hash)
    connection = connect_sources(self.paths)
    try:
        connection.execute(
            f"""
                UPDATE sources
                SET {target}_hash = ?, {target}_status = 'ready', updated_at = ?
                WHERE source_id = ?
                """,
            (content_hash, _now_iso(), source_id),
        )
        connection.commit()
    finally:
        connection.close()
