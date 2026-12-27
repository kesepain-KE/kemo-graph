"""查询内的时序视图。原表不被 CTE 遮蔽，所有时间比较都绑定同一个 pin。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import fields

from core.settings import EntityExtractionConfig
from core.storage.contracts.repository import Kind, Pin, View

from .common import Session


def keys(values):
    if (not isinstance(values, Sequence) or isinstance(values, (str, bytes, bytearray))
            or not all(isinstance(value, str) for value in values)):
        raise TypeError("必须提供字符串序列")
    return tuple(dict.fromkeys(values))


def columns(model, alias=""):
    return ",".join(alias + field.name for field in fields(model))


def positive(limit):
    if type(limit) is not int or not 0 < limit < 2**63:
        raise ValueError("上限必须为正整数")


def _projection(kind: Kind):
    key = kind + "_id"
    count = "ref_count" if kind == "node" else "support_count"
    names = ("o.node_id,o.keyword,o.summary,o.aliases,o.tags,o.has_entity_embedding,o.created_at,o.updated_at"
             if kind == "node" else
             "o.edge_id,o.source_node_id,o.relation,o.target_node_id,o.created_at")
    endpoints = "" if kind == "node" else """
        AND EXISTS (SELECT 1 FROM visible_nodes n WHERE n.node_id=o.source_node_id)
        AND EXISTS (SELECT 1 FROM visible_nodes n WHERE n.node_id=o.target_node_id)"""
    # 无 sources 行是合法的手工来源；存在同名文档时不得绕过其状态与哈希。
    return f"""
    visible_{kind}s AS NOT MATERIALIZED (
        SELECT {names},
            CASE WHEN a.n>0 THEN a.weight ELSE o.weight END AS weight,
            CASE WHEN a.n>0 THEN a.n ELSE o.{count} END AS {count}
        FROM {kind}s o CROSS JOIN LATERAL (
            SELECT MAX(f.evidence_weight) AS weight, COUNT(*) AS n
            FROM fact_versions f
            JOIN {kind}_sources b ON b.{key}=f.subject_id AND b.source_id=f.source_id
                AND b.content_hash=f.content_hash
            LEFT JOIN sources s ON s.source_id=b.source_id
            WHERE f.kind='{kind}' AND f.subject_id=o.{key} AND f.status='current'
              AND (s.source_id IS NULL OR (s.exists_status='active' AND s.content_hash=b.content_hash))
              AND (f.valid_from IS NULL OR f.valid_from<=%(at)s)
              AND (f.valid_until IS NULL OR %(at)s<f.valid_until)
        ) a
        WHERE (a.n>0 OR NOT EXISTS (
            SELECT 1 FROM fact_versions h WHERE h.kind='{kind}' AND h.subject_id=o.{key}
        )) {endpoints}
    )"""


CURRENT = f"""
    WITH {_projection("node")}, {_projection("edge")},
    visible_groups AS NOT MATERIALIZED (
        SELECT g.* FROM groups g WHERE NOT EXISTS (
            SELECT 1 FROM group_nodes m WHERE m.group_id=g.group_id AND (
                NOT EXISTS (SELECT 1 FROM visible_nodes n WHERE n.node_id=m.node_id)
                OR EXISTS (
                    SELECT 1 FROM edges e JOIN group_nodes t
                      ON t.group_id=m.group_id AND t.node_id=e.target_node_id
                    WHERE e.source_node_id=m.node_id
                      AND NOT EXISTS (SELECT 1 FROM visible_edges v WHERE v.edge_id=e.edge_id)
                )
            )
        )
    )
"""


class _GraphRead:
    def __init__(self, session: Session, pin: Pin, portable: bool = False, *,
                 legacy_scan_limit: int | None = None, version: int = 3):
        self._tx, self._pin, self._portable = session, pin, portable
        self._version = version
        self._legacy_scan_limit = (EntityExtractionConfig().legacy_scan_limit
                                   if legacy_scan_limit is None else legacy_scan_limit)

    def _view(self, view: View):
        self._tx.check()
        if view not in ("raw", "current"):
            raise ValueError("图视图必须为 raw 或 current")
        # 写事务内即使初始没有事实，第一次绑定也要立刻参与投影。
        if view == "current" and (self._tx.writable or self._pin.boundary.fact):
            return CURRENT, "visible_", {"at": self._pin.at}
        return "", "", {}

    @staticmethod
    def _check_limit(limit):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 之间的整数")
