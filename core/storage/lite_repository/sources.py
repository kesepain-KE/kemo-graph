"""B0 来源行、文档列表与维护作业到单个 SQLite 事务的映射。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import fields
from importlib import import_module
from core.common.batching import batched
import json
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING, get_args

from core.common import escape_like, now_iso
from core.storage.contracts import check_page
from core.storage.contracts.repository import (
    BuildStatus, Change, Counts, Cursor, Ids, Job, JobEvent, Lookup, Page, Pipe, Revisions,
    Scan, Source, SourceFilter, SourcePage, Step, StorageError, TransitionItem, TransitionResult, Window,
)
from .revision import install_scan_triggers

if TYPE_CHECKING:
    from .unit_of_work import _Session

_PIPES = get_args(Pipe)
_STATUSES = get_args(BuildStatus)
_JOB_ORDER = "ORDER BY created_at DESC, job_id DESC"


def _columns(model) -> tuple[str, ...]:
    return tuple(f.name for f in fields(model))


def _values(row) -> tuple:
    return tuple(getattr(row, name) for name in _columns(row))


def _insert(table: str, model) -> str:
    columns = _columns(model)
    return f"INSERT INTO {table} ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})"


def _update(table: str, model, condition: str) -> str:
    key, *rest = _columns(model)
    assigns = ",".join(f"{field}=?" for field in rest)
    return f"UPDATE {table} SET {assigns} WHERE {key}=? AND {condition}=?"


_SOURCE = ",".join(_columns(Source))
_SCAN_UPSERT = _insert("source_scan", Scan) + " ON CONFLICT(source_id) DO UPDATE SET " + ",".join(
    f"{col}=COALESCE(excluded.{col},source_scan.{col})" for col in _columns(Scan)[1:]
)
_STEP_UPSERT = _insert("source_build_steps", Step) + (
    " ON CONFLICT(source_id,pipeline,position) DO UPDATE SET "
) + ",".join(f"{col}=excluded.{col}" for col in _columns(Step)[3:])

_BUCKETS = ", ".join(
    f"COUNT(*) FILTER (WHERE {pipe}_status='{status}') AS {pipe}_{status}"
    for pipe in _PIPES for status in _STATUSES
)
_SUMMARY = f"""
    SELECT COUNT(*) AS total_active,
           COUNT(*) FILTER (WHERE graph_status='pending' OR rag_status='pending') AS pending_documents,
           COUNT(*) FILTER (WHERE graph_status IN ('pending','failed')
                               OR rag_status IN ('pending','failed')) AS needs_rebuild_documents,
           {_BUCKETS}
    FROM sources WHERE exists_status='active'
"""


def _filters(f: SourceFilter, portable: bool) -> tuple[list[str], list[str]]:
    clauses, args = [], []
    if f.status not in (None, "all", "active", "pending"):
        raise ValueError("无效的来源状态")
    if f.status in ("active", "pending"):
        clauses.append("exists_status='active'")
    if f.status == "pending":
        clauses.append("(graph_status='pending' OR rag_status='pending')")
    if f.directory is not None:
        directory = f.directory
        if not isinstance(directory, str) or "\\" in directory or ".." in Path(directory).parts:
            raise ValueError("directory 必须是库内相对目录")
        path = "relative_path" if portable else "library_path"
        if directory:
            clauses.append(f"{path} LIKE ? ESCAPE '\\'")
            args.append(escape_like(directory.rstrip("/")) + "/%")
        else:
            clauses.append(f"{path} NOT LIKE '%/%'")
    if f.search is not None and not isinstance(f.search, str):
        raise ValueError("search 必须是字符串")
    if f.search and f.search.strip():
        field = ("relative_path || ' ' || COALESCE(library_path,'')" if portable
                 else "COALESCE(library_path,original_path)")
        clauses.append(f"LOWER({field}) LIKE ? ESCAPE '\\'")
        args.append("%" + escape_like(f.search.strip().casefold()) + "%")
    for pipe in _PIPES:
        status = getattr(f, pipe + "_status")
        if status in (None, "", "all"):
            continue
        if status not in _STATUSES:
            raise ValueError("无效的构建状态")
        clauses.append(f"{pipe}_status=?")
        args.append(status)
    if f.failed_only:
        clauses.append("(graph_status='failed' OR rag_status='failed')")
    if f.external is not None:
        clauses.append("source_uri IS NOT NULL" if f.external else "source_uri IS NULL")
    if f.paths is not None:
        paths = tuple(dict.fromkeys(f.paths))
        if len(paths) > 400:
            # 大范围扫描也只占一个绑定参数，避免超过 SQLite 变量上限。
            clauses.append("relative_path IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(paths, ensure_ascii=False))
        elif paths:
            clauses.append(f"relative_path IN ({','.join('?' * len(paths))})")
            args.extend(paths)
        else:
            clauses.append("0")
    return clauses, args


def _order(f: SourceFilter) -> tuple[str, ...]:
    if f.status in ("active", "pending") or f.directory is not None or f.search:
        return ("relative_path", "source_id")
    return ("exists_status", "relative_path", "source_id")


def _where(clauses: list[str]) -> str:
    return " WHERE " + " AND ".join(clauses) if clauses else ""


class _Mismatch(Exception):
    """退出批保存点后再读取实际状态。"""


class _SourceStream(Iterator[Source]):
    """先验证线程归属，避免跨线程 next 导致生成器在错误的线程关闭游标。"""

    def __init__(self, session: _Session, sql: str, params: list[str], batch: int):
        self._tx = session
        self._rows = self._read(sql, params, batch)
        session.streams.callback(self._rows.close)

    def _read(self, sql, params, batch):
        with self._tx.cursor(sql, params) as cursor:
            while rows := cursor.fetchmany(batch):
                for row in rows:
                    yield Source(**row)

    def __next__(self) -> Source:
        if self._tx.closed:
            raise StopIteration
        self._tx.check()
        return next(self._rows)

    def close(self) -> None:
        if not self._tx.closed:
            self._tx.check()
            self._rows.close()


class LiteSourceRepository:
    def __init__(self, session: _Session, revision: Revisions, portable: bool):
        self._tx = session
        self._rev = revision
        self._portable = portable

    def get(self, id: str) -> Source | None:
        row = self._tx.one(f"SELECT {_SOURCE} FROM sources WHERE source_id=?", (id,))
        return Source(**row) if row else None

    def _grouped(self, table, model, key, ids, order=""):
        self._tx.check()
        result = []
        for keys in batched(dict.fromkeys(ids), 400):
            sql = (f"SELECT {','.join(_columns(model))} FROM {table} "
                   f"WHERE {key} IN ({','.join('?' * len(keys))}) {order}")
            groups = defaultdict(list)
            for row in self._tx.all(sql, keys):
                groups[row[key]].append(model(**row))
            for value in keys:
                result.extend(groups[value])
        return tuple(result)

    def lookup(self, by: Lookup, keys: Sequence[str]) -> tuple[Source, ...]:
        if by not in get_args(Lookup):
            raise ValueError("无效的来源查询键")
        order = "ORDER BY relative_path,source_id" if by == "relative_path" else ""
        return self._grouped("sources", Source, by, keys, order)

    def page(self, filter: SourceFilter, window: Window, summary: bool = False) -> SourcePage:
        limit, offset, after = window.limit, window.offset, window.after
        check_page(limit, offset, after, None, self._rev)
        if limit > 100 or type(summary) is not bool:
            raise ValueError("分页上限为 100，summary 必须是布尔值")
        clauses, params = _filters(filter, self._portable)
        order = _order(filter)
        total = self._count(clauses, params)
        if after is not None:
            if (after.order != "binary" or len(after.keys) != len(order)
                    or not all(isinstance(k, str) for k in after.keys)):
                raise ValueError("来源游标与排序不匹配")
            # Cursor.keys 只接受字符串。空首键时按同版本主键区分旧 NULL 和空串。
            if len(order) == 3 and not after.keys[0] and self._tx.one(
                "SELECT 1 FROM sources WHERE source_id=? AND exists_status IS NULL", (after.keys[-1],)
            ):
                clauses.append("(exists_status IS NOT NULL OR (relative_path,source_id)>(?,?))")
                params.extend(after.keys[1:])
            else:
                clauses.append(f"({','.join(order)})>({','.join('?' * len(order))})")
                params.extend(after.keys)
        rows = self._tx.all(
            f"SELECT {_SOURCE} FROM sources{_where(clauses)} ORDER BY {','.join(order)} LIMIT ? OFFSET ?",
            (*params, limit + 1, offset),
        )
        items = tuple(Source(**row) for row in rows[:limit])
        cursor = None
        if len(rows) > limit:
            keys = tuple(rows[limit - 1][k] or "" for k in order)
            cursor = Cursor(revision=self._rev, order="binary", keys=keys)
        page = Page(items=items, total=total, more=cursor is not None, after=cursor, rev=self._rev)
        builds = self.steps(tuple(row.source_id for row in items))
        counts = Counts(values=dict(self._tx.one(_SUMMARY))) if summary else None
        return SourcePage(page=page, builds=builds, summary=counts)

    def stream(self, filter: SourceFilter, batch: int = 400) -> Iterator[Source]:
        self._tx.check()
        if type(batch) is not int or batch <= 0:
            raise ValueError("batch 必须为正整数")
        clauses, params = _filters(filter, self._portable)
        sql = f"SELECT {_SOURCE} FROM sources{_where(clauses)} ORDER BY {','.join(_order(filter))}"

        return _SourceStream(self._tx, sql, params, batch)

    def count(self, filter: SourceFilter) -> int:
        return self._count(*_filters(filter, self._portable))

    def _count(self, clauses: list[str], params: list[str]) -> int:
        return self._tx.one("SELECT COUNT(*) FROM sources" + _where(clauses), params)[0]

    def processing(self, targets: frozenset[Pipe]) -> bool:
        self._tx.check()
        if not targets:
            return False
        if any(pipe not in _PIPES for pipe in targets):
            raise ValueError("无效的管线")
        condition = " OR ".join(f"{pipe}_status='processing'" for pipe in sorted(targets))
        return bool(self._tx.one(
            f"SELECT EXISTS(SELECT 1 FROM sources WHERE exists_status='active' AND ({condition}))"
        )[0])

    def _has_scan(self) -> bool:
        return self._tx.one("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='source_scan'") is not None

    def scans(self, ids: Ids) -> tuple[Scan, ...]:
        self._tx.check()
        if not ids or not self._has_scan():
            return ()
        return self._grouped("source_scan", Scan, "source_id", ids)

    def steps(self, ids: Ids) -> tuple[Step, ...]:
        return self._grouped("source_build_steps", Step, "source_id", ids,
                             "ORDER BY source_id,pipeline,position")

    def put(self, row: Source, previous_hash: str | None = None) -> Source:
        values = _values(row)
        if previous_hash is None:
            # 由现有主键、path_hash 及两个部分唯一索引裁决，不能 REPLACE。
            self._tx.run(_insert("sources", Source), values)
        elif self._tx.run(_update("sources", Source, "content_hash"),
                          (*values[1:], row.source_id, previous_hash)) != 1:
            raise StorageError("来源不存在或内容已变化")
        return row

    def put_scans(self, rows: Sequence[Scan]) -> int:
        self._tx.check(write=True)
        if not rows:
            return 0
        with self._tx.savepoint():
            if not self._has_scan():
                # 旧入口仍拥有唯一的扫描表定义，首次写入时才加载。
                self._tx.run(import_module("core.ingest.scan")._SCAN_SCHEMA)
            install_scan_triggers(self._tx.db)
            for row in rows:
                self._tx.run(_SCAN_UPSERT, _values(row))
        return len(rows)

    def _states(self, ids: list[str], signatures: bool) -> dict[str, sqlite3.Row]:
        join = ""
        columns = "NULL AS graph_signature,NULL AS rag_signature"
        if signatures and self._has_scan():
            join = " LEFT JOIN source_scan USING(source_id)"
            columns = "graph_signature,rag_signature"
        states = {}
        for keys in batched(ids, 400):
            sql = (f"SELECT source_id,exists_status,content_hash,graph_status,rag_status,"
                   f"graph_hash,rag_hash,{columns} FROM sources{join} "
                   f"WHERE source_id IN ({','.join('?' * len(keys))}) ORDER BY source_id")
            states.update((row["source_id"], row) for row in self._tx.all(sql, keys))
        return states

    @staticmethod
    def _conflict(row, change: Change, *, written: bool = False) -> str | None:
        pipe = change.pipeline
        if row is None:
            return "missing"
        if row["exists_status"] != "active":
            return "inactive"
        if row["content_hash"] != change.hash:
            return "hash_mismatch"
        if row[pipe + "_status"] != (change.next if written else change.prior):
            return "status_mismatch"
        if change.signature is not None and row[pipe + "_signature"] != change.signature:
            return "signature_mismatch"
        if written and change.next == "ready" and row[pipe + "_hash"] != change.hash:
            return "write_mismatch"
        return None

    def _apply(self, change: Change, now: str) -> bool:
        pipe = change.pipeline
        assignments = f"{pipe}_status=?,updated_at=?"
        if change.next == "ready":
            assignments += f",{pipe}_hash=content_hash"
        sql = (f"UPDATE sources SET {assignments} WHERE source_id=? AND exists_status='active' "
               f"AND content_hash=? AND {pipe}_status IS ?")
        params = [change.next, now, change.id, change.hash, change.prior]
        if change.signature is not None:
            sql += (f" AND EXISTS(SELECT 1 FROM source_scan WHERE source_id=sources.source_id "
                    f"AND {pipe}_signature=?)")
            params.append(change.signature)
        with self._tx.cursor(sql + " RETURNING source_id", params, write=True) as cur:
            return [r[0] for r in cur] == [change.id]

    def transition(self, changes: Sequence[Change]) -> TransitionResult:
        self._tx.check(write=True)
        if not changes:
            return TransitionResult(updated_ids=(), conflict_ids=(), items=())
        commands = {}
        for c in changes:
            if (c.pipeline not in _PIPES or c.next not in _STATUSES
                    or (c.prior is not None and c.prior not in _STATUSES)):
                raise ValueError("无效的管线或构建状态")
            key = (c.id, c.pipeline)
            if key in commands:
                raise ValueError("重复的来源管线")
            commands[key] = c
        ids = tuple(dict.fromkeys(c.id for c in changes))
        ordered = sorted(ids)
        signed = any(c.signature is not None for c in changes)
        try:
            before = self._states(ordered, signed)
            failures = {key: reason for key, c in commands.items()
                        if (reason := self._conflict(before.get(c.id), c))}
            if not failures:
                now = now_iso()
                try:
                    with self._tx.savepoint():
                        returned = {key for key in sorted(commands) if self._apply(commands[key], now)}
                        after = self._states(ordered, signed)
                        matched = {key for key in returned
                                   if not self._conflict(after.get(key[0]), commands[key], written=True)}
                        if matched != commands.keys():
                            failures = dict.fromkeys(commands.keys() - matched, "write_mismatch")
                            raise _Mismatch
                except _Mismatch:
                    if not failures or self._states(ordered, signed) != before:
                        raise StorageError("无法可靠定位状态写入冲突")
        except BaseException:
            self._tx.aborted = True
            raise

        if failures:
            self._tx.aborted = True
        conflicts = {key[0] for key in failures}
        items = tuple(TransitionItem(
            id=c.id, pipeline=c.pipeline, prior=c.prior, next=c.next,
            actual=before[c.id][c.pipeline + "_status"] if c.id in before else None,
            reason=failures.get(key, "batch_aborted") if failures else None,
        ) for key, c in commands.items())
        return TransitionResult(updated_ids=() if failures else ids,
                                conflict_ids=tuple(id for id in ids if id in conflicts), items=items)

    def progress(self, step: Step, reset: bool = False) -> None:
        with self._tx.savepoint():
            if reset:
                self._tx.run("DELETE FROM source_build_steps WHERE source_id=? AND pipeline=?",
                             (step.source_id, step.pipeline))
            self._tx.run(_STEP_UPSERT, _values(step))

    def tombstone(self, id: str, hash: str) -> bool:
        return self._tx.run(
            "UPDATE sources SET exists_status='deleted',updated_at=? "
            "WHERE source_id=? AND content_hash=? AND exists_status='active'",
            (now_iso(), id, hash),
        ) == 1

    def jobs(self, limit: int | None = None) -> tuple[Job, ...]:
        if limit is not None and (type(limit) is not int or limit < 1):
            raise ValueError("limit 必须为正整数")
        sql = f"SELECT {','.join(_columns(Job))} FROM maintenance_jobs {_JOB_ORDER} LIMIT ?"
        return tuple(Job(**r) for r in self._tx.all(sql, (-1 if limit is None else limit,)))

    def job(self, id: str) -> Job | None:
        row = self._tx.one(f"SELECT {','.join(_columns(Job))} FROM maintenance_jobs WHERE job_id=?", (id,))
        return Job(**row) if row else None

    def events(self, ids: Ids) -> tuple[JobEvent, ...]:
        return self._grouped("maintenance_job_events", JobEvent, "job_id", ids,
                             "ORDER BY job_id,created_at,event_id")

    def put_job(self, row: Job, expected_status: str | None = None, event: JobEvent | None = None) -> Job:
        if event is not None and event.job_id != row.job_id:
            raise ValueError("事件与任务不匹配")
        values = _values(row)
        with self._tx.savepoint():
            if expected_status is None:
                self._tx.run(_insert("maintenance_jobs", Job), values)
            elif self._tx.run(_update("maintenance_jobs", Job, "status"),
                              (*values[1:], row.job_id, expected_status)) != 1:
                raise StorageError("任务不存在或状态已变化")
            if event is not None:
                self._tx.run(_insert("maintenance_job_events", JobEvent), _values(event))
        return row

    def prune_jobs(self, keep: int) -> int:
        if type(keep) is not int or keep < 0:
            raise ValueError("keep 必须为非负整数")
        return self._tx.run(
            "DELETE FROM maintenance_jobs WHERE job_id IN (SELECT job_id FROM maintenance_jobs "
            f"WHERE status IN ('completed','failed') {_JOB_ORDER} LIMIT -1 OFFSET ?)", (keep,)
        )
