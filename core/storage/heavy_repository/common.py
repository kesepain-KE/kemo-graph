"""PostgreSQL 事务边界。池由组合入口持有，不在仓储之间共享连接生命周期。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
import math
import re
from threading import get_ident
from time import monotonic

import psycopg
from psycopg.pq import TransactionStatus
from psycopg_pool import ConnectionPool, PoolTimeout

from core.settings import AppConfig
from core.common.batching import batched as _batched
from core.storage.contracts import RevisionChanged, Revisions, StorageError
from core.storage.contracts.repository import Job, JobEvent, Scan, Source, Step

_MODEL_COLUMNS = {
    Source: ("source_id", "original_path", "library_path", "relative_path", "path_hash",
             "content_hash", "graph_hash", "rag_hash", "graph_status", "rag_status",
             "exists_status", "origin_hash", "origin_size", "origin_modified_at", "source_uri",
             "source_type", "source_revision", "source_updated_at", "source_metadata_json",
             "external_content_hash", "last_synced_at", "created_at", "updated_at"),
    Scan: ("source_id", "size_bytes", "mtime_ns", "file_id", "scanned_hash", "graph_signature",
           "rag_signature", "original_stamp", "original_digest"),
    Step: ("source_id", "pipeline", "position", "step", "label", "content_hash", "status",
           "error", "started_at", "finished_at"),
    Job: ("job_id", "kind", "status", "progress", "detail", "result_json", "error", "created_at",
          "started_at", "finished_at", "updated_at"),
    JobEvent: ("event_id", "job_id", "level", "message", "created_at"),
}


def model_columns(model):
    try:
        return _MODEL_COLUMNS[model]
    except KeyError:
        raise ValueError("不支持的 Heavy DTO") from None


def model_values(row):
    return tuple(getattr(row, name) for name in model_columns(type(row)))


@dataclass(frozen=True)
class HeavyContext:
    pool: ConnectionPool = field(repr=False)
    schema: str
    timeout: float
    settings: AppConfig = field(repr=False)
    identity: str

    def __post_init__(self):
        if not re.fullmatch("kg_[a-f0-9]{40}", self.schema):
            raise ValueError("未识别的 schema")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("无效的存储超时")

    def end(self, deadline: float | None) -> float:
        limit = monotonic() + self.timeout
        return limit if deadline is None else min(deadline, limit)


def remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if not seconds > 0:
        raise StorageError("PostgreSQL 操作超时")
    return seconds


def batched(values, size=400):
    return _batched(values, size)


def check_expected(expected: Revisions | None, current: Revisions) -> None:
    if expected is not None and expected != current:
        raise RevisionChanged(expected, current)


@contextmanager
def driver_errors():
    try:
        yield
    except psycopg.Error:
        raise StorageError("PostgreSQL 存储操作失败") from None
    except PoolTimeout:
        raise StorageError("PostgreSQL 连接池等待超时") from None


def _idle(db):
    status = getattr(getattr(db, "info", None), "transaction_status", TransactionStatus.IDLE)
    if status != TransactionStatus.IDLE:
        # 不能在已有事务中只开一个保存点，也不把状态未知的连接交给下一位。
        db.close()
        raise StorageError("PostgreSQL 连接未回到空闲状态")


@contextmanager
def connection(context: HeavyContext, *, write=False, deadline=None) -> Iterator[psycopg.Connection]:
    end = context.end(deadline)
    with driver_errors(), context.pool.connection(timeout=remaining(end)) as db:
        _idle(db)
        try:
            with db.transaction():
                mode = "READ COMMITTED READ WRITE" if write else "REPEATABLE READ READ ONLY"
                db.execute(f"SET TRANSACTION ISOLATION LEVEL {mode}")
                db.execute(f'SET LOCAL search_path TO "{context.schema}", pg_temp')
                db.execute("SET LOCAL TIME ZONE 'UTC'")
                ms = max(1, min(2147483647, int(remaining(end) * 1000)))
                db.execute("SELECT set_config('statement_timeout',%s,true),"
                           "set_config('lock_timeout',%s,true),set_config('synchronous_commit','on',true)",
                           (f"{ms}ms", f"{ms}ms"))
                yield db
                remaining(end)
                if db.info.transaction_status != TransactionStatus.INTRANS:
                    raise StorageError("PostgreSQL 事务已失效")
        finally:
            _idle(db)


def revisions(db, *, lock=False) -> Revisions:
    sql = "SELECT store,sources,graph,rag,vector FROM kg_revision WHERE singleton"
    with driver_errors():
        row = db.execute(sql + (" FOR UPDATE" if lock else "")).fetchone()
    if (not row or not isinstance(row.get("store"), str) or not row["store"].strip()
            or any(type(row.get(k)) is not int or not 0 <= row[k] < 2**63
                   for k in ("sources", "graph", "rag", "vector"))):
        raise StorageError("PostgreSQL 版本记录缺失或无效")
    return Revisions(**row)


class Session:
    """一个短事务内的执行器；不向业务公开连接或游标。"""

    def __init__(self, db, deadline: float, writable: bool):
        self.db = db
        self.deadline = deadline
        self.writable = writable
        self.owner = get_ident()
        self.streams = ExitStack()
        self.closed = self.published = self.aborted = False

    def check(self, *, write=False):
        status = getattr(getattr(self.db, "info", None), "transaction_status", TransactionStatus.INTRANS)
        if self.closed or self.owner != get_ident() or status != TransactionStatus.INTRANS:
            raise StorageError("事务已关闭、失效或不属于当前线程")
        if write and not self.writable:
            raise StorageError("只读快照禁止写入")
        remaining(self.deadline)

    @contextmanager
    def cursor(self, sql, params=(), *, write=False):
        self.check(write=write)
        with driver_errors(), self.db.execute(sql, params) as cur:
            yield cur
        remaining(self.deadline)

    def one(self, sql, params=(), *, write=False):
        with self.cursor(sql, params, write=write) as cur:
            return cur.fetchone()

    def all(self, sql, params=(), *, write=False):
        with self.cursor(sql, params, write=write) as cur:
            return cur.fetchall()

    def run(self, sql, params=()):
        with self.cursor(sql, params, write=True) as cur:
            return cur.rowcount

    @contextmanager
    def savepoint(self):
        self.check(write=True)
        published = self.published
        try:
            with driver_errors(), self.db.transaction():
                yield
                self.check(write=True)
        except BaseException:
            self.published = published
            status = getattr(getattr(self.db, "info", None), "transaction_status", TransactionStatus.INTRANS)
            if status != TransactionStatus.INTRANS:
                self.aborted = True
            raise
