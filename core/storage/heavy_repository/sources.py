"""PostgreSQL sources/maintenance repository. SQL is parameterised and identifiers fixed."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import fields
from pathlib import Path
from typing import get_args
from uuid import uuid4

from core.common import escape_like, now_iso
from core.storage.contracts.repository import (
    BuildStatus, Change, Counts, Cursor, Ids, Job, JobEvent, Lookup, Pipe, Revisions, Scan,
    Source, SourceFilter, SourcePage, Step, TransitionItem, TransitionResult, Window,
)
from core.storage.contracts import RevisionChanged, StorageError
from .common import Session, batched, driver_errors, model_columns, model_values

_PIPES = get_args(Pipe)
_STATUSES = get_args(BuildStatus)
_LOOKUPS = get_args(Lookup)
_SOURCE_COLUMNS = model_columns(Source)
_SCAN_COLUMNS = model_columns(Scan)
_STEP_COLUMNS = model_columns(Step)
_JOB_COLUMNS = model_columns(Job)
_EVENT_COLUMNS = model_columns(JobEvent)
_SOURCE_SQL = ",".join(_SOURCE_COLUMNS)
_SCAN_SQL = ",".join(_SCAN_COLUMNS)
_STEP_SQL = ",".join(_STEP_COLUMNS)
_JOB_SQL = ",".join(_JOB_COLUMNS)
_EVENT_SQL = ",".join(_EVENT_COLUMNS)
_JOB_ORDER = "ORDER BY created_at DESC, job_id DESC"
_SUMMARY_BUCKETS = ", ".join(
    f"COUNT(*) FILTER (WHERE {p}_status=%s) AS {p}_{s}" for p in _PIPES for s in _STATUSES
)
_SUMMARY_ARGS = tuple(s for p in _PIPES for s in _STATUSES)


class _WriteMismatch(Exception):
    """保存点内写后重查无法匹配输入键集。"""


def _where(clauses):
    return " WHERE " + " AND ".join(clauses) if clauses else ""


def _filters(f: SourceFilter, portable=False):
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
            clauses.append(f"{path} LIKE %s ESCAPE '\\'")
            args.append(escape_like(directory.rstrip("/")) + "/%")
        else:
            clauses.append(f"{path} NOT LIKE %s ESCAPE '\\'")
            args.append("%/%")
    if f.search is not None and not isinstance(f.search, str):
        raise ValueError("search 必须为字符串")
    if f.search and f.search.strip():
        field = "relative_path || ' ' || COALESCE(library_path,'')" if portable else "COALESCE(library_path,original_path)"
        clauses.append(f"LOWER({field}) LIKE %s ESCAPE '\\'")
        args.append("%" + escape_like(f.search.strip().casefold()) + "%")
    for pipe in _PIPES:
        status = getattr(f, pipe + "_status")
        if status in (None, "", "all"):
            continue
        if status not in _STATUSES:
            raise ValueError("无效的构建状态")
        clauses.append(f"{pipe}_status=%s")
        args.append(status)
    if f.failed_only:
        clauses.append("(graph_status='failed' OR rag_status='failed')")
    if f.external is not None:
        clauses.append("source_uri IS NOT NULL" if f.external else "source_uri IS NULL")
    if f.paths is not None:
        paths = tuple(dict.fromkeys(f.paths))
        if len(paths) > 400:
            clauses.append("relative_path = ANY(%s)")
            args.append(list(paths))
        elif paths:
            clauses.append(f"relative_path IN ({','.join('%s' for _ in paths)})")
            args.extend(paths)
        else:
            clauses.append("FALSE")
    return clauses, args


def _order(f):
    return ("relative_path", "source_id") if (
        f.status in ("active", "pending") or f.directory is not None or f.search
    ) else ("exists_status", "relative_path", "source_id")


class HeavySourceRepository:
    def __init__(self, session: Session, revision: Revisions, portable=False):
        self._tx, self._rev, self._portable = session, revision, portable

    def _grouped(self, table, model, key, ids, order=""):
        self._tx.check()
        values = tuple(dict.fromkeys(ids))
        if not values:
            return ()
        result = []
        names = tuple(f.name for f in fields(model))
        for part in batched(values, 400):
            part = tuple(part)
            sql = (f"SELECT {','.join(names)} FROM {table} WHERE {key} = ANY(%s) {order}")
            rows = self._tx.all(sql, (list(part),))
            groups = defaultdict(list)
            for row in rows:
                groups[row[key]].append(model(**row))
            for value in part:
                result.extend(groups[value])
        return tuple(result)

    def get(self, id: str) -> Source | None:
        row = self._tx.one(f"SELECT {_SOURCE_SQL} FROM sources WHERE source_id=%s", (id,))
        return Source(**row) if row else None

    def lookup(self, by: Lookup, keys: Sequence[str]) -> Sequence[Source]:
        if by not in _LOOKUPS:
            raise ValueError("无效的来源查询键")
        order = "ORDER BY relative_path,source_id" if by == "relative_path" else ""
        return self._grouped("sources", Source, by, keys, order)

    def _count(self, clauses, params):
        row = self._tx.one("SELECT COUNT(*) AS n FROM sources" + _where(clauses), params)
        return int(row["n"])

    def page(self, filter: SourceFilter, window: Window, summary: bool = False) -> SourcePage:
        if type(summary) is not bool:
            raise ValueError("summary 必须为布尔值")
        limit, offset, after = window.limit, window.offset, window.after
        if type(limit) is not int or not 1 <= limit <= 100 or type(offset) is not int or offset < 0:
            raise ValueError("分页参数无效")
        if after is not None and offset:
            raise ValueError("分页游标不能与 offset 混用")
        clauses, params = _filters(filter, self._portable)
        order = _order(filter)
        if after:
            if after.revision != self._rev:
                raise RevisionChanged(after.revision, self._rev)
            if (isinstance(after.keys, str) or after.order != "binary" or len(after.keys) != len(order)
                    or not all(isinstance(k, str) for k in after.keys)):
                raise ValueError("来源游标与排序不匹配")
            if (len(order) == 3 and not after.keys[0]
                    and self._tx.one(
                        "SELECT 1 FROM sources WHERE source_id=%s AND exists_status IS NULL",
                        (after.keys[-1],))):
                clauses.append("(exists_status IS NOT NULL OR (relative_path,source_id)>(%s,%s))")
                params.extend(after.keys[1:])
            else:
                clauses.append("(" + ",".join(order) + ") > (" + ",".join("%s" for _ in order) + ")")
                params.extend(after.keys)
        total = self._count(*_filters(filter, self._portable))
        rows = self._tx.all(
            f"SELECT {_SOURCE_SQL} FROM sources{_where(clauses)} "
            f"ORDER BY {','.join(order)} LIMIT %s OFFSET %s", (*params, limit + 1, offset))
        items = tuple(Source(**r) for r in rows[:limit])
        cursor = None
        if len(rows) > limit:
            keys = tuple(rows[limit - 1][k] or "" for k in order)
            cursor = Cursor(revision=self._rev, order="binary", keys=keys)
        from core.storage.contracts.repository import Page
        page = Page(items=items, total=total, more=cursor is not None, after=cursor, rev=self._rev)
        builds = self.steps(tuple(s.source_id for s in items))
        counts = None
        if summary:
            row = self._tx.one(
                "SELECT COUNT(*) FILTER (WHERE exists_status='active') AS total_active,"
                "COUNT(*) FILTER (WHERE exists_status='active' AND (graph_status='pending' OR rag_status='pending')) AS pending_documents,"
                "COUNT(*) FILTER (WHERE exists_status='active' AND (graph_status IN ('pending','failed') OR rag_status IN ('pending','failed'))) AS needs_rebuild_documents,"
                + _SUMMARY_BUCKETS + " FROM sources WHERE exists_status='active'", _SUMMARY_ARGS)
            counts = Counts(values=dict(row))
        return SourcePage(page=page, builds=builds, summary=counts)

    def stream(self, filter: SourceFilter, batch: int = 400) -> Iterator[Source]:
        if type(batch) is not int or batch <= 0:
            raise ValueError("batch 必须为正整数")
        clauses, params = _filters(filter, self._portable)
        order = _order(filter)
        query = f"SELECT {_SOURCE_SQL} FROM sources{_where(clauses)} ORDER BY {','.join(order)}"
        # named cursor is transaction-bound and therefore cannot escape this UoW.
        cur = None
        closed = False

        def close_cursor():
            nonlocal closed
            if cur is not None and not closed:
                cur.close()
                closed = True

        try:
            with driver_errors():
                cur = self._tx.db.cursor(name=f"heavy_sources_stream_{uuid4().hex}")
                cur.execute(query, params)
                self._tx.streams.callback(close_cursor)
                while True:
                    self._tx.check()
                    rows = cur.fetchmany(batch)
                    if not rows:
                        break
                    for row in rows:
                        yield Source(**row)
        finally:
            close_cursor()

    def count(self, filter: SourceFilter) -> int:
        return self._count(*_filters(filter, self._portable))

    def processing(self, targets: frozenset[Pipe]) -> bool:
        if not targets:
            return False
        if any(p not in _PIPES for p in targets):
            raise ValueError("无效的管线")
        cond = " OR ".join(f"{p}_status='processing'" for p in sorted(targets))
        row = self._tx.one(f"SELECT EXISTS(SELECT 1 FROM sources WHERE exists_status='active' AND ({cond})) AS ok")
        return bool(row["ok"])

    def scans(self, ids: Ids) -> Sequence[Scan]:
        if not ids:
            return ()
        return self._grouped("source_scan", Scan, "source_id", ids, "ORDER BY source_id")

    def steps(self, ids: Ids) -> Sequence[Step]:
        return self._grouped("source_build_steps", Step, "source_id", ids,
                             "ORDER BY source_id,pipeline,position")

    def put(self, row: Source, previous_hash: str | None = None) -> Source:
        self._tx.check(write=True)
        for name in ("library_path", "source_uri"):
            value = getattr(row, name)
            if value is not None and (not isinstance(value, str) or not value.strip()):
                raise ValueError(f"{name} 非 NULL 时必须为非空字符串")
        vals = model_values(row)
        if previous_hash is None:
            placeholders = ",".join("%s" for _ in vals)
            self._tx.run(f"INSERT INTO sources ({_SOURCE_SQL}) VALUES ({placeholders})", vals)
        else:
            assigns = ",".join(f"{n}=%s" for n in _SOURCE_COLUMNS[1:])
            if self._tx.run(f"UPDATE sources SET {assigns} WHERE source_id=%s AND content_hash=%s",
                            (*vals[1:], row.source_id, previous_hash)) != 1:
                raise StorageError("来源不存在或内容已变化")
        result = self.get(row.source_id)
        if not result:
            raise StorageError("来源写入后无法读取")
        if previous_hash is None:
            self._tx.run("INSERT INTO graph_origins(source_id) VALUES(%s) ON CONFLICT DO NOTHING",
                         (row.source_id,))
        return result

    def put_scans(self, rows: Sequence[Scan]) -> int:
        self._tx.check(write=True)
        if not rows:
            return 0
        names = _SCAN_COLUMNS
        for row in rows:
            vals = model_values(row)
            updates = ",".join(f"{n}=COALESCE(EXCLUDED.{n},source_scan.{n})" for n in names[1:])
            sql = (f"INSERT INTO source_scan ({','.join(names)}) VALUES ({','.join('%s' for _ in vals)}) "
                   f"ON CONFLICT(source_id) DO UPDATE SET {updates}")
            self._tx.run(sql, vals)
        return len(rows)

    def _states(self, ids, signatures=False, lock=False):
        if not ids:
            return {}
        sig = ",sc.graph_signature,sc.rag_signature" if signatures else ",NULL AS graph_signature,NULL AS rag_signature"
        values = tuple(dict.fromkeys(ids))
        query_values = tuple(sorted(values))
        states = {}
        for part in batched(query_values, 400):
            part = tuple(part)
            rows = self._tx.all(
                "SELECT s.source_id,s.exists_status,s.content_hash,s.graph_status,s.rag_status,"
                "s.graph_hash,s.rag_hash" + sig + " FROM sources s LEFT JOIN source_scan sc USING(source_id) "
                "WHERE s.source_id = ANY(%s) ORDER BY s.source_id" + (" FOR UPDATE OF s" if lock else ""),
                (list(part),))
            states.update((r["source_id"], r) for r in rows)
        return {source_id: states[source_id] for source_id in values if source_id in states}

    @staticmethod
    def _conflict(row, change, written=False):
        if row is None: return "missing"
        if row["exists_status"] != "active": return "inactive"
        if row["content_hash"] != change.hash: return "hash_mismatch"
        if row[change.pipeline + "_status"] != (change.next if written else change.prior): return "status_mismatch"
        if change.signature is not None and row[change.pipeline + "_signature"] != change.signature: return "signature_mismatch"
        if written and change.next == "ready" and row[change.pipeline + "_hash"] != change.hash: return "write_mismatch"
        return None

    def transition(self, changes: Sequence[Change]) -> TransitionResult:
        self._tx.check(write=True)
        if not changes:
            return TransitionResult(updated_ids=(), conflict_ids=(), items=())
        commands = {}
        for c in changes:
            if c.pipeline not in _PIPES or c.next not in _STATUSES or (c.prior is not None and c.prior not in _STATUSES):
                raise ValueError("无效的管线或构建状态")
            key = (c.id, c.pipeline)
            if key in commands: raise ValueError("重复的来源管线")
            commands[key] = c
        ids = tuple(dict.fromkeys(c.id for c in changes))
        ordered = tuple(sorted(ids))
        signed = any(c.signature is not None for c in changes)
        before = self._states(ordered, signed, lock=True)
        failures = {k:self._conflict(before.get(c.id), c) for k,c in commands.items()}
        failures = {k:v for k,v in failures.items() if v}
        if failures:
            self._tx.aborted = True
            conflicts = tuple(i for i in ids if any(k[0] == i for k in failures))
            return TransitionResult(updated_ids=(), conflict_ids=conflicts, items=tuple(
                TransitionItem(id=c.id,pipeline=c.pipeline,prior=c.prior,next=c.next,
                    actual=before.get(c.id,{}).get(c.pipeline+"_status") if before.get(c.id) else None,
                    reason=failures.get(k,"batch_aborted")) for k,c in commands.items()))
        now = now_iso()
        returned = set()
        observed_after = {}
        write_failures = {}
        try:
            with self._tx.savepoint():
                for k in sorted(commands):
                    c = commands[k]
                    p = c.pipeline
                    assigns = f"{p}_status=%s,updated_at=%s" + (f",{p}_hash=content_hash" if c.next=="ready" else "")
                    sql = (f"UPDATE sources SET {assigns} WHERE source_id=%s AND exists_status='active' "
                           f"AND content_hash=%s AND {p}_status IS NOT DISTINCT FROM %s")
                    args = [c.next,now,c.id,c.hash,c.prior]
                    if c.signature is not None:
                        sql += f" AND EXISTS(SELECT 1 FROM source_scan WHERE source_id=sources.source_id AND {p}_signature=%s)"
                        args.append(c.signature)
                    sql += " RETURNING source_id"
                    row = self._tx.one(sql,args,write=True)
                    if row: returned.add(k)
                after = self._states(ordered, signed)
                observed_after = after
                for k, c in commands.items():
                    if k not in returned or self._conflict(after.get(c.id), c, written=True):
                        write_failures[k] = "write_mismatch"
                if write_failures:
                    raise _WriteMismatch
        except _WriteMismatch:
            self._tx.aborted = True
            conflicts = tuple(i for i in ids if any(k[0] == i for k in write_failures))
            return TransitionResult(updated_ids=(), conflict_ids=conflicts, items=tuple(
                TransitionItem(id=c.id,pipeline=c.pipeline,prior=c.prior,next=c.next,
                    actual=observed_after.get(c.id,{}).get(c.pipeline+"_status")
                    if observed_after.get(c.id) else None,
                    reason=write_failures.get(k,"batch_aborted")) for k,c in commands.items()))
        items = tuple(TransitionItem(id=c.id,pipeline=c.pipeline,prior=c.prior,next=c.next,
                                     actual=c.prior,reason=None) for c in changes)
        return TransitionResult(updated_ids=ids, conflict_ids=(), items=items)

    def progress(self, step: Step, reset: bool = False) -> None:
        self._tx.check(write=True)
        with self._tx.savepoint():
            if reset:
                self._tx.run("DELETE FROM source_build_steps WHERE source_id=%s AND pipeline=%s",
                             (step.source_id, step.pipeline))
            vals = model_values(step)
            updates = ",".join(f"{n}=EXCLUDED.{n}" for n in _STEP_COLUMNS[3:])
            self._tx.run(f"INSERT INTO source_build_steps ({_STEP_SQL}) VALUES ({','.join('%s' for _ in vals)}) "
                         f"ON CONFLICT(source_id,pipeline,position) DO UPDATE SET {updates}", vals)

    def tombstone(self, id: str, hash: str) -> bool:
        self._tx.check(write=True)
        row = self._tx.one("UPDATE sources SET exists_status='deleted',updated_at=%s "
                           "WHERE source_id=%s AND content_hash=%s AND exists_status='active' RETURNING source_id",
                           (now_iso(),id,hash),write=True)
        return bool(row)

    def jobs(self, limit: int | None = None) -> Sequence[Job]:
        if limit is not None and (type(limit) is not int or limit < 1): raise ValueError("limit 必须为正整数")
        sql = f"SELECT {_JOB_SQL} FROM maintenance_jobs {_JOB_ORDER}"
        params = ()
        if limit is not None: sql += " LIMIT %s"; params=(limit,)
        return tuple(Job(**r) for r in self._tx.all(sql,params))

    def job(self, id: str) -> Job | None:
        row=self._tx.one(f"SELECT {_JOB_SQL} FROM maintenance_jobs WHERE job_id=%s",(id,))
        return Job(**row) if row else None

    def events(self, ids: Ids) -> Sequence[JobEvent]:
        return self._grouped("maintenance_job_events",JobEvent,"job_id",ids,"ORDER BY job_id,created_at,event_id")

    def put_job(self, row: Job, expected_status: str | None = None,
                event: JobEvent | None = None) -> Job:
        self._tx.check(write=True)
        if event is not None and event.job_id != row.job_id: raise ValueError("事件与任务不匹配")
        vals=model_values(row)
        with self._tx.savepoint():
            if expected_status is None:
                self._tx.run(f"INSERT INTO maintenance_jobs ({_JOB_SQL}) VALUES ({','.join('%s' for _ in vals)})",vals)
            elif self._tx.run(
                f"UPDATE maintenance_jobs SET {','.join(f'{n}=%s' for n in _JOB_COLUMNS[1:])} "
                "WHERE job_id=%s AND status=%s",(*vals[1:],row.job_id,expected_status)) != 1:
                raise StorageError("任务不存在或状态已变化")
            if event is not None:
                ev=model_values(event)
                self._tx.run(f"INSERT INTO maintenance_job_events ({_EVENT_SQL}) VALUES ({','.join('%s' for _ in ev)})",ev)
        actual=self.job(row.job_id)
        if not actual: raise StorageError("任务写入后无法读取")
        return actual

    def prune_jobs(self, keep: int) -> int:
        if type(keep) is not int or keep < 0: raise ValueError("keep 必须为非负整数")
        return self._tx.run(
            "DELETE FROM maintenance_jobs WHERE job_id IN (SELECT job_id FROM maintenance_jobs "
            "WHERE status IN ('completed','failed') ORDER BY created_at DESC,job_id DESC OFFSET %s)",(keep,))
