"""Lite fact repository. All comparisons use fixed-width UTC strings and half-open intervals."""
from __future__ import annotations

from datetime import datetime, timezone
import math
import re
import sqlite3

from core.common.time import parse_iso

_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                        r"(?:[.][0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
_TRANSITIONS = {
    "current": {"disputed", "invalid", "historical"},
    "disputed": {"current", "invalid"},
    "historical": {"invalid"},
    "invalid": set(),
}


def utc(value: str) -> str:
    if not isinstance(value, str) or not _TIMESTAMP.fullmatch(value):
        raise ValueError("时间必须是带时区的 ISO 8601 日期时间，最多六位小数")
    try:
        date = parse_iso(value).astimezone(timezone.utc)
    except (OverflowError, ValueError) as exc:
        raise ValueError("无效时间") from exc
    return date.isoformat(timespec="microseconds").replace("+00:00", "Z")


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def has_facts(db: sqlite3.Connection) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='fact_versions'").fetchone() is not None


def _get(db, fact_id):
    row = db.execute("SELECT * FROM fact_versions WHERE fact_id=?", (fact_id,)).fetchone()
    if row is None:
        raise LookupError("事实版本不存在")
    _binding(db, row["kind"], row["subject_id"], row["source_id"])
    return dict(row)


def _binding(db, kind, subject_id, source_id):
    if kind not in ("node", "edge"):
        raise ValueError("kind 必须是 node 或 edge")
    evidence = "evidence" if kind == "node" else "NULL AS evidence"
    row = db.execute(
        f"SELECT content_hash,evidence_weight,{evidence} FROM {kind}_sources "
        f"WHERE {kind}_id=? AND source_id=?", (subject_id, source_id),
    ).fetchone()
    if row is None:
        raise LookupError("对象与来源没有证据绑定")
    return row


def record_fact(db: sqlite3.Connection, *, kind: str, subject_id: str, source_id: str,
                valid_from: str, valid_until: str | None = None, confidence: float | None = None,
                last_verified_at: str | None = None, status: str = "current",
                supersedes: int | None = None) -> dict:
    """Call inside a write transaction. Only an explicit predecessor can retire a dated fact."""
    start = utc(valid_from)
    end = utc(valid_until) if valid_until is not None else None
    verified = utc(last_verified_at) if last_verified_at is not None else None
    now = now_utc()
    if end is not None and start > end:
        raise ValueError("valid_from 不能晚于 valid_until")
    if status not in _TRANSITIONS or (status == "historical" and (not end or end > now)):
        raise ValueError("历史事实必须有已到期的结束时间")
    if confidence is not None and (isinstance(confidence, bool) or not math.isfinite(confidence)
                                   or not 0 <= confidence <= 1):
        raise ValueError("confidence 必须在 0 到 1 之间")
    binding = _binding(db, kind, subject_id, source_id)
    latest = db.execute(
        "SELECT * FROM fact_versions WHERE kind=? AND subject_id=? AND source_id=? "
        "ORDER BY fact_id DESC LIMIT 1", (kind, subject_id, source_id),
    ).fetchone()
    if latest is None:
        raise ValueError("证据尚未迁移")
    try:
        previous = _get(db, supersedes) if supersedes is not None else None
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
    cursor = db.execute("""
        INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,
            content_hash,evidence_weight,evidence,valid_from,valid_until,recorded_at,
            recorded_basis,confidence,last_verified_at,status)
        VALUES(?,?,?,?,?,?,?,?,?,?,'assertion',?,?,?)
    """, (kind, subject_id, source_id, latest["lineage_key"], *binding, start, end, now,
          confidence, verified, status))
    fact_id = cursor.lastrowid
    if latest["valid_from"] is None:
        # The undated binding is provenance, never a claim about the past.
        db.execute("UPDATE fact_versions SET status='historical' WHERE fact_id=? AND status='current'",
                   (latest["fact_id"],))
    if previous:
        cutoff = min(previous["valid_until"] or start, start)
        old_status = previous["status"]
        if old_status == "current" and cutoff <= now:
            old_status = "historical"
        db.execute("UPDATE fact_versions SET valid_until=?,status=?,superseded_by=? WHERE fact_id=?",
                   (cutoff, old_status, fact_id, supersedes))
    return _get(db, fact_id)


def change_status(db: sqlite3.Connection, fact_id: int, status: str) -> dict:
    fact = _get(db, fact_id)
    if status == fact["status"]:
        return fact
    if status not in _TRANSITIONS[fact["status"]] or fact["superseded_by"] and status == "current":
        raise ValueError("不允许的事实状态变更")
    if status == "current" and db.execute(
        "SELECT 1 FROM fact_versions WHERE kind=? AND subject_id=? AND source_id=? AND fact_id>?",
        (fact["kind"], fact["subject_id"], fact["source_id"], fact_id),
    ).fetchone():
        raise ValueError("不可恢复已被新版本覆盖的证据")
    if status == "historical" and (not fact["valid_until"] or fact["valid_until"] > now_utc()):
        raise ValueError("只能归档已到期事实")
    db.execute("UPDATE fact_versions SET status=? WHERE fact_id=?", (status, fact_id))
    return _get(db, fact_id)


def archive_expired(db: sqlite3.Connection) -> dict:
    cursor = db.execute("UPDATE fact_versions SET status='historical' "
                        "WHERE status='current' AND valid_until<=?", (now_utc(),))
    return {"archived": cursor.rowcount}


def query_facts(db: sqlite3.Connection, *, mode: str = "current", at: str | None = None,
                since: str | None = None, until: str | None = None, kind: str | None = None,
                subject_id: str | None = None, source_id: str | None = None,
                limit: int = 50, offset: int = 0) -> dict:
    if not 1 <= limit <= 1000 or not 0 <= offset < 2**63:
        raise ValueError("分页参数无效")
    if kind not in (None, "node", "edge") or mode not in ("current", "at", "changes", "history"):
        raise ValueError("无效的事实类型或查询模式")
    if (mode == "at") != (at is not None) or (mode == "changes") != (since is not None or until is not None):
        raise ValueError("at 模式仅接受 at，changes 模式仅接受 since 和 until")
    filters = {key: value for key, value in (("kind", kind), ("subject_id", subject_id),
                                              ("source_id", source_id)) if value is not None}
    # A detached snapshot is retained for reconciliation, not exposed as live evidence.
    # CASE keeps SQLite from scanning both kind prefixes and sorting instead of seeking by time.
    where = """ AND CASE f.kind
        WHEN 'node' THEN EXISTS(SELECT 1 FROM node_sources b
            WHERE b.node_id=f.subject_id AND b.source_id=f.source_id)
        WHEN 'edge' THEN EXISTS(SELECT 1 FROM edge_sources b
            WHERE b.edge_id=f.subject_id AND b.source_id=f.source_id)
    END"""
    where += "".join(f" AND f.{key}=:{key}" for key in filters)
    params = dict(filters, limit=limit + 1, offset=offset)
    if mode == "changes":
        if since is None or until is None or utc(since) >= utc(until):
            raise ValueError("changes 需要非空的 [since,until)")
        params.update(since=utc(since), until=utc(until))
        sql = f"""
            SELECT f.*,f.valid_from AS changed_at,'start' AS change_type,0 AS event_id,
                   NULL AS old_status,NULL AS new_status
            FROM fact_versions f WHERE f.valid_from>=:since AND f.valid_from<:until {where}
            UNION ALL
            SELECT f.*,f.valid_until,'end',0,NULL,NULL
            FROM fact_versions f WHERE f.valid_until>=:since AND f.valid_until<:until {where}
            UNION ALL
            SELECT f.*,s.changed_at,'status',s.event_id,s.old_status,s.new_status
            FROM fact_status_events s JOIN fact_versions f ON f.fact_id=s.fact_id
            WHERE s.changed_at>=:since AND s.changed_at<:until {where}
            ORDER BY changed_at,fact_id,change_type,event_id
        """
    else:
        if mode != "history":
            params["instant"] = now_utc() if mode == "current" else utc(at)
            where += " AND f.valid_from<=:instant AND (f.valid_until IS NULL OR :instant<f.valid_until)"
            where += (" AND f.status='current'" if mode == "current"
                      else " AND f.status IN ('current','historical')")
        order = "recorded_at" if mode == "history" else "valid_from"
        sql = f"SELECT f.* FROM fact_versions f WHERE 1=1 {where} ORDER BY f.{order},f.fact_id"
    rows = db.execute(sql + " LIMIT :limit OFFSET :offset", params).fetchall()
    return {"mode": mode, "items": [dict(row) for row in rows[:limit]], "limit": limit,
            "offset": offset, "has_more": len(rows) > limit}


def binding_facts(db, kind, subject_id):
    if not has_facts(db):
        return {}
    return {row["source_id"]: dict(row) for row in db.execute("""
        SELECT * FROM fact_versions WHERE fact_id IN (
            SELECT MAX(fact_id) FROM fact_versions WHERE kind=? AND subject_id=? GROUP BY source_id
        )
    """, (kind, subject_id))}
