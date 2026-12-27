"""检索允许未标时证据，公开 current/at 必须有起点；状态事件由 v2 触发器产生。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict
import math

from core.storage.contracts.repository import (
    UTC, Boundary, Fact, FactFilter, FactItem, Kind, Page, StorageError,
)
from core.storage.facts import _TRANSITIONS, utc

from .graph_views import _GraphRead


_BOUND = """
    CASE f.kind
        WHEN 'node' THEN EXISTS(SELECT 1 FROM node_sources b
            WHERE b.node_id=f.subject_id AND b.source_id=f.source_id)
        WHEN 'edge' THEN EXISTS(SELECT 1 FROM edge_sources b
            WHERE b.edge_id=f.subject_id AND b.source_id=f.source_id)
    END
"""


def read_boundary(tx, at: UTC) -> Boundary:
    instant = utc(at)
    row = tx.one("""
        SELECT (SELECT valid_from FROM fact_versions
                WHERE status='current' AND valid_from IS NOT NULL AND valid_from<=%s
                ORDER BY valid_from DESC,fact_id DESC LIMIT 1) AS start,
               (SELECT valid_until FROM fact_versions
                WHERE status='current' AND valid_until IS NOT NULL AND valid_until<=%s
                ORDER BY valid_until DESC,fact_id DESC LIMIT 1) AS "end",
               coalesce((SELECT MAX(fact_id) FROM fact_versions),0) AS fact,
               coalesce((SELECT MAX(event_id) FROM fact_status_events),0) AS event
    """, (instant, instant))
    return Boundary(**row)


def _item(row: dict) -> FactItem:
    extra = {key: row.pop(key) for key in ("changed_at", "change_type", "event_id", "old_status", "new_status")
             if key in row}
    return FactItem(fact=Fact(**row), **extra)


def _query(instant, *, mode, at, since, until, kind, subject_id, source_id, limit, offset):
    if (mode == "at") != (at is not None) or (mode == "changes") != (since is not None or until is not None):
        raise ValueError("at 模式仅接受 at，changes 模式仅接受 since 和 until")
    filters = {key: value for key, value in (("kind", kind), ("subject_id", subject_id),
                                              ("source_id", source_id)) if value is not None}
    where = f" AND {_BOUND}" + "".join(f" AND f.{key}=%({key})s" for key in filters)
    params = dict(filters, limit=limit + 1, offset=offset)
    if mode == "changes":
        if since is None or until is None or utc(since) >= utc(until):
            raise ValueError("changes 需要非空的 [since,until)")
        params.update(since=utc(since), until=utc(until))
        sql = f"""
            SELECT f.*,f.valid_from AS changed_at,'start' AS change_type,0 AS event_id,
                   NULL AS old_status,NULL AS new_status
            FROM fact_versions f WHERE f.valid_from>=%(since)s AND f.valid_from<%(until)s {where}
            UNION ALL
            SELECT f.*,f.valid_until,'end',0,NULL,NULL
            FROM fact_versions f WHERE f.valid_until>=%(since)s AND f.valid_until<%(until)s {where}
            UNION ALL
            SELECT f.*,s.changed_at,'status',s.event_id,s.old_status,s.new_status
            FROM fact_status_events s JOIN fact_versions f ON f.fact_id=s.fact_id
            WHERE s.changed_at>=%(since)s AND s.changed_at<%(until)s {where}
            ORDER BY changed_at,fact_id,change_type,event_id
        """
    else:
        if mode != "history":
            params["instant"] = instant if mode == "current" else utc(at)
            where += " AND f.valid_from<=%(instant)s AND (f.valid_until IS NULL OR %(instant)s<f.valid_until)"
            where += (" AND f.status='current'" if mode == "current"
                      else " AND f.status IN ('current','historical')")
        order = "recorded_at" if mode == "history" else "valid_from"
        sql = f"SELECT f.* FROM fact_versions f WHERE 1=1 {where} ORDER BY f.{order},f.fact_id"
    return sql + " LIMIT %(limit)s OFFSET %(offset)s", params


class _FactReads(_GraphRead):
    def facts(self, filter: FactFilter) -> Page[FactItem]:
        self._tx.check()
        limit, offset = filter.limit, filter.offset
        if (type(limit) is not int or not 1 <= limit <= 1000
                or type(offset) is not int or not 0 <= offset < 2**63):
            raise ValueError("事实分页参数无效")
        if filter.kind not in (None, "node", "edge") or filter.mode not in ("current", "at", "changes", "history"):
            raise ValueError("无效的事实类型或查询模式")
        sql, params = _query(self._pin.at, **asdict(filter))
        rows = self._tx.all(sql, params)
        items = tuple(_item(dict(r)) for r in rows[:limit])
        return Page(items=items, more=len(rows) > limit, rev=self._pin.rev)

    def latest(self, kind: Kind, subject: str) -> Sequence[Fact]:
        self._tx.check()
        if kind not in ("node", "edge"):
            raise ValueError("kind 必须是 node 或 edge")
        rows = self._tx.all(f"""
            SELECT f.* FROM fact_versions f WHERE f.fact_id IN (
                SELECT MAX(fact_id) FROM fact_versions
                WHERE kind=%s AND subject_id=%s GROUP BY source_id
            ) AND {_BOUND} ORDER BY f.source_id
        """, (kind, subject))
        return tuple(Fact(**row) for row in rows)

    def boundary(self, at: UTC) -> Boundary:
        self._tx.check()
        return read_boundary(self._tx, at)


def latest_locked(tx, kind, subject, source):
    return tx.one("""
        SELECT * FROM fact_versions WHERE kind=%s AND subject_id=%s AND source_id=%s
        ORDER BY fact_id DESC LIMIT 1 FOR UPDATE
    """, (kind, subject, source))


def _binding(tx, kind, subject, source):
    if kind not in ("node", "edge"):
        raise ValueError("kind 必须是 node 或 edge")
    evidence = "evidence" if kind == "node" else "NULL AS evidence"
    row = tx.one(f"""
        SELECT content_hash,evidence_weight,{evidence} FROM {kind}_sources
        WHERE {kind}_id=%s AND source_id=%s FOR UPDATE
    """, (subject, source))
    if not row:
        raise LookupError("对象与来源没有证据绑定")
    return row["content_hash"], row["evidence_weight"], row["evidence"]


def _get(tx, fact_id):
    row = tx.one("SELECT * FROM fact_versions WHERE fact_id=%s FOR UPDATE", (fact_id,))
    if not row:
        raise LookupError("事实版本不存在")
    _binding(tx, row["kind"], row["subject_id"], row["source_id"])
    return row


def record_fact(tx, now, *, kind, subject_id, source_id, valid_from, valid_until,
                confidence, last_verified_at, status, supersedes):
    start = utc(valid_from)
    end = utc(valid_until) if valid_until is not None else None
    verified = utc(last_verified_at) if last_verified_at is not None else None
    if end is not None and start > end:
        raise ValueError("valid_from 不能晚于 valid_until")
    if status not in _TRANSITIONS or (status == "historical" and (not end or end > now)):
        raise ValueError("历史事实必须有已到期的结束时间")
    if confidence is not None and (isinstance(confidence, bool) or not math.isfinite(confidence)
                                   or not 0 <= confidence <= 1):
        raise ValueError("confidence 必须在 0 到 1 之间")
    binding = _binding(tx, kind, subject_id, source_id)
    latest = latest_locked(tx, kind, subject_id, source_id)
    if latest is None:
        raise ValueError("证据尚未迁移")
    try:
        previous = _get(tx, supersedes) if supersedes is not None else None
    except LookupError as exc:
        raise ValueError("前序版本不存在") from exc
    if previous:
        if (previous["kind"], previous["lineage_key"], previous["source_id"]) != (
                kind, latest["lineage_key"], source_id):
            raise ValueError("不可跨事实谱系替代")
        if previous["superseded_by"] is not None or previous["valid_from"] is None:
            raise ValueError("前序版本不是可替代的已标时版本")
        if previous["valid_from"] > start or status not in ("current", "historical"):
            raise ValueError("替代版本必须按生效时间递增且不能有争议或失效")
    if latest["valid_from"] is not None and latest["fact_id"] != supersedes:
        if not latest["superseded_by"] or not latest["valid_until"] or latest["valid_until"] > start:
            raise ValueError("请指定当前绑定的前序版本 supersedes")
        if not previous:
            raise ValueError("重新启用旧目标须指定前序版本")
    row = tx.one("""
        INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,content_hash,evidence_weight,
            evidence,valid_from,valid_until,recorded_basis,confidence,last_verified_at,status)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,'assertion',%s,%s,%s) RETURNING *
    """, (kind, subject_id, source_id, latest["lineage_key"], *binding, start, end,
          confidence, verified, status), write=True)
    if not row:
        raise StorageError("事实断言写入冲突")
    if latest["valid_from"] is None and latest["status"] == "current":
        if tx.run("UPDATE fact_versions SET status='historical' WHERE fact_id=%s AND status='current'",
                  (latest["fact_id"],)) != 1:
            raise StorageError("绑定事实归档冲突")
    if previous:
        cutoff = min(previous["valid_until"] or start, start)
        state = previous["status"]
        if state == "current" and cutoff <= now:
            state = "historical"
        changed = tx.run("""
            UPDATE fact_versions SET valid_until=%s,status=%s,superseded_by=%s
            WHERE fact_id=%s AND superseded_by IS NULL
        """, (cutoff, state, row["fact_id"], supersedes))
        if changed != 1:
            raise StorageError("前序事实替代冲突")
    return Fact(**row)


def change_status(tx, now, fact_id, status):
    fact = _get(tx, fact_id)
    if status == fact["status"]:
        return Fact(**fact)
    if status not in _TRANSITIONS[fact["status"]] or fact["superseded_by"] and status == "current":
        raise ValueError("不允许的事实状态变更")
    if status == "current" and tx.one(
        "SELECT 1 FROM fact_versions WHERE kind=%s AND subject_id=%s AND source_id=%s AND fact_id>%s",
        (fact["kind"], fact["subject_id"], fact["source_id"], fact_id),
    ):
        raise ValueError("不可恢复已被新版本覆盖的证据")
    if status == "historical" and (not fact["valid_until"] or fact["valid_until"] > now):
        raise ValueError("只能归档已到期事实")
    row = tx.one("UPDATE fact_versions SET status=%s WHERE fact_id=%s AND status=%s RETURNING *",
                 (status, fact_id, fact["status"]), write=True)
    if not row:
        raise StorageError("事实状态更新冲突")
    return Fact(**row)
