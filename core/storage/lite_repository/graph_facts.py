"""时序事实详情与时钟边界；检索投影允许无起点，公开 current 不允许。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
import sqlite3
from typing import TYPE_CHECKING

from core.storage.contracts.repository import (
    UTC, Boundary, Fact, FactFilter, FactItem, Kind, Page, StorageError,
)
from core.storage.facts import query_facts, utc

from .graph_views import _GraphRead

if TYPE_CHECKING:
    from .unit_of_work import _Session


_BOUND = """
    CASE f.kind
        WHEN 'node' THEN EXISTS(SELECT 1 FROM node_sources b
            WHERE b.node_id=f.subject_id AND b.source_id=f.source_id)
        WHEN 'edge' THEN EXISTS(SELECT 1 FROM edge_sources b
            WHERE b.edge_id=f.subject_id AND b.source_id=f.source_id)
    END
"""


def read_boundary(tx: _Session, at: UTC) -> Boundary:
    instant = utc(at)
    tables = tx.all("SELECT name FROM sqlite_schema WHERE type='table' "
                    "AND name IN ('fact_versions','fact_status_events')")
    if len(tables) != 2:
        return Boundary()
    row = tx.one("""
        SELECT (SELECT MAX(valid_from) FROM fact_versions
                WHERE status='current' AND valid_from<=:at) AS start,
               (SELECT MAX(valid_until) FROM fact_versions
                WHERE status='current' AND valid_until<=:at) AS end,
               coalesce((SELECT MAX(fact_id) FROM fact_versions),0) AS fact,
               coalesce((SELECT MAX(event_id) FROM fact_status_events),0) AS event
    """, {"at": instant})
    return Boundary(**row)


def _item(row: dict) -> FactItem:
    extra = {key: row.pop(key) for key in ("changed_at", "change_type", "event_id", "old_status", "new_status")
             if key in row}
    return FactItem(fact=Fact(**row), **extra)


class _FactReads(_GraphRead):
    def facts(self, filter: FactFilter) -> Page[FactItem]:
        self._tx.check()
        limit, offset = filter.limit, filter.offset
        if (type(limit) is not int or not 1 <= limit <= 1000
                or type(offset) is not int or not 0 <= offset < 2**63):
            raise ValueError("事实分页参数无效")
        if filter.kind not in (None, "node", "edge") or filter.mode not in ("current", "at", "changes", "history"):
            raise ValueError("无效的事实类型或查询模式")
        if filter.mode == "current":
            if any(t is not None for t in (filter.at, filter.since, filter.until)):
                raise ValueError("current 只使用快照时钟")
            filters = {key: getattr(filter, key) for key in ("kind", "subject_id", "source_id")
                       if getattr(filter, key) is not None}
            where = "".join(f" AND f.{key}=:{key}" for key in filters)
            rows = self._tx.all(f"""
                SELECT f.* FROM fact_versions f
                WHERE f.status='current' AND f.valid_from<=:at
                  AND (f.valid_until IS NULL OR :at<f.valid_until) AND {_BOUND} {where}
                ORDER BY f.valid_from,f.fact_id LIMIT :limit OFFSET :offset
            """, dict(filters, at=self._pin.at, limit=limit + 1, offset=offset))
            items = tuple(FactItem(fact=Fact(**row)) for row in rows[:limit])
            more = len(rows) > limit
        else:
            # 旧入口仅 current 会读墙钟；其余三种模式直接复用其绑定校验、排序和分页。
            try:
                result = query_facts(self._tx.db, **asdict(filter))
            except sqlite3.Error as exc:
                raise StorageError("图事实查询失败") from exc
            self._tx.check()
            items = tuple(_item(row) for row in result["items"])
            more = result["has_more"]
        return Page(items=items, more=more, rev=self._pin.rev)

    def latest(self, kind: Kind, subject: str) -> Sequence[Fact]:
        self._tx.check()
        if kind not in ("node", "edge"):
            raise ValueError("kind 必须是 node 或 edge")
        if not self._current:
            return ()
        rows = self._tx.all(f"""
            SELECT f.* FROM fact_versions f WHERE f.fact_id IN (
                SELECT MAX(fact_id) FROM fact_versions
                WHERE kind=? AND subject_id=? GROUP BY source_id
            ) AND {_BOUND} ORDER BY f.source_id
        """, (kind, subject))
        return tuple(Fact(**row) for row in rows)

    def boundary(self, at: UTC) -> Boundary:
        self._tx.check()
        return read_boundary(self._tx, at)
