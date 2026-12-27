"""与 current_graph.project_current 同口径；查询内投影，不创建 TEMP 对象。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from core.settings import EntityExtractionConfig
from core.storage.contracts.repository import Kind, Pin, View

if TYPE_CHECKING:
    from .unit_of_work import _Session


def _projection(kind: Kind) -> str:
    key = f"{kind}_id"
    count = "ref_count" if kind == "node" else "support_count"
    fields = ("o.node_id,o.keyword,o.summary,o.aliases,o.tags,o.has_entity_embedding,o.created_at,o.updated_at"
              if kind == "node" else
              "o.edge_id,o.source_node_id,o.relation,o.target_node_id,o.created_at")
    endpoints = "" if kind == "node" else """
        AND EXISTS(SELECT 1 FROM nodes n WHERE n.node_id=o.source_node_id)
        AND EXISTS(SELECT 1 FROM nodes n WHERE n.node_id=o.target_node_id)"""
    history = f"SELECT 1 FROM main.fact_versions WHERE kind='{kind}' AND subject_id=o.{key}"
    eligible = f"FROM current_{kind}_facts f WHERE f.subject_id=o.{key}"
    return f"""
    current_{kind}_facts AS NOT MATERIALIZED (
        SELECT f.subject_id,f.evidence_weight FROM main.fact_versions f
        JOIN main.{kind}_sources b ON b.{key}=f.subject_id AND b.source_id=f.source_id
        WHERE f.kind='{kind}' AND f.status='current'
          AND (f.valid_from IS NULL OR f.valid_from<=:at)
          AND (f.valid_until IS NULL OR :at<f.valid_until)
    ),
    {kind}s AS NOT MATERIALIZED (
        SELECT {fields},
               CASE WHEN EXISTS({history}) THEN (SELECT MAX(f.evidence_weight) {eligible})
                    ELSE o.weight END AS weight,
               CASE WHEN EXISTS({history}) THEN (SELECT COUNT(*) {eligible})
                    ELSE o.{count} END AS {count}
        FROM main.{kind}s o
        WHERE (NOT EXISTS({history}) OR EXISTS(SELECT 1 {eligible})) {endpoints}
    )"""


# 限定原表为 main.*，外层查询统一使用同名逻辑表。群摘要不能拆掉隐藏成员或内部边。
CURRENT = f"""
    WITH {_projection("node")}, {_projection("edge")},
    groups AS NOT MATERIALIZED (
        SELECT g.* FROM main.groups g WHERE NOT EXISTS (
            SELECT 1 FROM main.group_nodes m WHERE m.group_id=g.group_id AND (
                NOT EXISTS(SELECT 1 FROM nodes n WHERE n.node_id=m.node_id)
                OR EXISTS (
                    SELECT 1 FROM main.edges e JOIN main.group_nodes t
                      ON t.group_id=m.group_id AND t.node_id=e.target_node_id
                    WHERE e.source_node_id=m.node_id
                      AND NOT EXISTS(SELECT 1 FROM edges v WHERE v.edge_id=e.edge_id)
                )
            )
        )
    )
"""


class _GraphRead:
    """各读取方法共用的快照状态；Portable 与普通 Lite 都使用只读事务。"""

    def __init__(self, session: _Session, pin: Pin, portable: bool = False,
                 *, legacy_scan_limit: int | None = None):
        self._tx = session
        self._pin = pin
        self._portable = portable
        self._legacy_scan_limit = (EntityExtractionConfig().legacy_scan_limit
                                   if legacy_scan_limit is None else legacy_scan_limit)
        self._current = ""
        if session.one("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='fact_versions'"):
            if session.one("SELECT 1 FROM fact_versions LIMIT 1"):
                self._current = CURRENT

    def _view(self, view: View) -> str:
        self._tx.check()
        if view not in ("raw", "current"):
            raise ValueError("图视图必须为 raw 或 current")
        return self._current if view == "current" else ""

    @staticmethod
    def _check_limit(limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 之间的整数")
