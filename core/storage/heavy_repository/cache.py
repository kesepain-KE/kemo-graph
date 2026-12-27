"""PostgreSQL 搜索缓存端口。

缓存是非权威派生数据：每个方法都只开启一个短事务，并在事务内重新
读取 ``kg_revision``，以便在知识库身份变化时立即拒绝继续使用旧实例。
"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import asdict
from typing import Protocol

from core.storage.contracts import RevisionChanged, Revisions, StorageError
from core.storage.contracts.repository import Cache, Cursor, Ids, Page, Rank, Window
from provider.rerank_repository import RerankRepository

from .common import HeavyContext, connection, revisions


class _Ranks(Protocol):
    store: str
    read_only: bool

    def rerank(self, key: str, documents: Ids) -> Sequence[Rank] | None: ...
    def save_ranks(self, key: str, documents: Ids, ranks: Sequence[Rank]) -> None: ...
    def invalidate(self, store: str) -> None: ...


_RECENT = "COALESCE(last_hit_at, updated_at, created_at)"


def _nonempty(*values: str) -> None:
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise ValueError("缓存身份不能为空")


def _row(value) -> Cache:
    if isinstance(value, Cache):
        return value
    return Cache(**dict(value))


def _column(value, name: str, index: int):
    try:
        return value[name]
    except (KeyError, TypeError, IndexError):
        return value[index]


class HeavyCacheRepository:
    """Heavy PostgreSQL ``search_cache`` 的 8 个契约方法。"""

    def __init__(self, context: HeavyContext, store: str, *, read_only: bool = False,
                 ranks: RerankRepository | None = None):
        if not isinstance(context, HeavyContext):
            raise TypeError("需要 HeavyContext")
        _nonempty(store)
        if ranks is not None and ranks.store != store:
            raise ValueError("重排缓存不属于当前知识库")
        self._context = context
        self._store = store
        self._read_only = bool(read_only)
        self._ranks = ranks

    @contextmanager
    def _transaction(self, *, write: bool = False):
        """开启短事务并核对当前知识库身份。"""
        try:
            with connection(self._context, write=write) as db:
                rev = revisions(db)
                if rev.store != self._store:
                    raise StorageError("缓存所属知识库已变化")
                yield db, rev
        except OSError as exc:
            raise StorageError("PostgreSQL 缓存存储操作失败") from exc

    def _writable(self) -> None:
        if self._read_only:
            raise StorageError("只读知识库不允许修改缓存")

    @staticmethod
    def _limits(max_rows: int, max_bytes: int) -> None:
        if any(type(value) is not int or value < 1 for value in (max_rows, max_bytes)):
            raise ValueError("缓存条数和字节上限必须是正整数")

    @staticmethod
    def _prune(db, max_rows: int, max_bytes: int) -> None:
        summary = db.execute("SELECT COUNT(*) AS n, COALESCE(SUM(result_size),0) AS bytes "
                             "FROM search_cache").fetchone()
        count = int(_column(summary, "n", 0))
        size = int(_column(summary, "bytes", 1))
        if count <= max_rows and size <= max_bytes:
            return
        need_rows = max(0, count - max_rows)
        need_bytes = max(0, size - max_bytes)
        db.execute(f"""
            WITH ranked AS (
                SELECT cache_key, result_size,
                       ROW_NUMBER() OVER (ORDER BY {_RECENT}, cache_key) AS pos,
                       COALESCE(SUM(result_size) OVER (
                           ORDER BY {_RECENT}, cache_key
                           ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                       ), 0) AS before_bytes
                FROM search_cache
            ), doomed AS (
                SELECT cache_key FROM ranked
                WHERE pos <= %s OR before_bytes < %s
            )
            DELETE FROM search_cache WHERE cache_key IN (SELECT cache_key FROM doomed)
        """, (need_rows, need_bytes))

    def get(self, key: str, state: str, touch: bool = True) -> Cache | None:
        _nonempty(key, state)
        with self._transaction(write=touch and not self._read_only) as (db, _):
            if touch and not self._read_only:
                db.execute(
                    "UPDATE search_cache SET hit_count=hit_count+1,"
                    "last_hit_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC',"
                    "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'),"
                    "updated_at=to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC',"
                    "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') "
                    "WHERE cache_key=%s AND state_hash=%s", (key, state))
            row = db.execute("SELECT * FROM search_cache WHERE cache_key=%s AND state_hash=%s",
                             (key, state)).fetchone()
            return _row(row) if row else None

    def put(self, row: Cache, max_rows: int, max_bytes: int) -> None:
        self._writable()
        if not isinstance(row, Cache):
            raise TypeError("需要 Cache 行")
        _nonempty(row.cache_key, row.state_hash)
        self._limits(max_rows, max_bytes)
        values = asdict(row)
        values["result_size"] = len(row.result_json.encode("utf-8"))
        with self._transaction(write=True) as (db, _):
            db.execute("""
                INSERT INTO search_cache (
                    cache_key, query_mode, query, normalized_query, params_json, result_json,
                    result_size, state_hash, hit_count, created_at, updated_at, last_hit_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (cache_key) DO UPDATE SET
                    query_mode=EXCLUDED.query_mode, query=EXCLUDED.query,
                    normalized_query=EXCLUDED.normalized_query, params_json=EXCLUDED.params_json,
                    result_json=EXCLUDED.result_json, result_size=EXCLUDED.result_size,
                    state_hash=EXCLUDED.state_hash, updated_at=EXCLUDED.updated_at
            """, tuple(values[name] for name in (
                "cache_key", "query_mode", "query", "normalized_query", "params_json",
                "result_json", "result_size", "state_hash", "hit_count", "created_at",
                "updated_at", "last_hit_at")))
            self._prune(db, max_rows, max_bytes)

    def list(self, window: Window) -> Page[Cache]:
        limit, offset, after = window.limit, window.offset, window.after
        if type(limit) is not int or limit < 1 or type(offset) is not int or offset < 0:
            raise ValueError("分页参数无效")
        if after is not None and offset:
            raise ValueError("分页游标不能与 offset 混用")
        if after is not None and not isinstance(after, Cursor):
            raise ValueError("缓存游标无效")
        if limit > 100:
            raise ValueError("缓存分页上限为 100")
        with self._transaction() as (db, rev):
            where, params = "", []
            if after is not None:
                if after.revision != rev:
                    raise RevisionChanged(after.revision, rev)
                keys = after.keys
                if (after.order != "binary" or not isinstance(keys, Sequence)
                        or isinstance(keys, (str, bytes)) or len(keys) != 2
                        or not all(isinstance(value, str) for value in keys)):
                    raise ValueError("缓存游标无效")
                recent, key = keys
                _nonempty(recent, key)
                where = f"WHERE {_RECENT} < %s OR ({_RECENT} = %s AND cache_key > %s)"
                params.extend((recent, recent, key))
            total_row = db.execute("SELECT COUNT(*) AS n FROM search_cache").fetchone()
            total = int(_column(total_row, "n", 0))
            rows = db.execute(
                f"SELECT cache_key,query_mode,query,normalized_query,params_json,result_size,"
                f"state_hash,hit_count,created_at,updated_at,last_hit_at FROM search_cache {where} "
                "ORDER BY " + _RECENT + " DESC, cache_key LIMIT %s OFFSET %s",
                (*params, limit + 1, offset)).fetchall()
            items = tuple(Cache(**dict(row), result_json="") for row in rows[:limit])
            cursor = None
            if len(rows) > limit:
                last = items[-1]
                cursor = Cursor(revision=rev, order="binary",
                                keys=(last.last_hit_at or last.updated_at,
                                      last.cache_key))
            return Page(items=items, total=total, more=cursor is not None, after=cursor, rev=rev)

    def clear(self, stale_against: str | None = None) -> int:
        self._writable()
        with self._transaction(write=True) as (db, _):
            if stale_against is None:
                cur = db.execute("DELETE FROM search_cache")
            else:
                cur = db.execute("DELETE FROM search_cache WHERE state_hash <> %s", (stale_against,))
            return int(cur.rowcount)

    def detail(self, key: str) -> Cache | None:
        _nonempty(key)
        with self._transaction() as (db, _):
            row = db.execute("SELECT * FROM search_cache WHERE cache_key=%s", (key,)).fetchone()
            return _row(row) if row else None

    def _rank_cache(self) -> _Ranks:
        with self._transaction():
            pass
        if self._ranks is None:
            raise StorageError("未绑定重排缓存")
        return self._ranks

    def rerank(self, key: str, documents: Ids) -> Sequence[Rank] | None:
        return self._rank_cache().rerank(key, documents)

    def save_ranks(self, key: str, documents: Ids, ranks: Sequence[Rank]) -> None:
        self._writable()
        self._rank_cache().save_ranks(key, documents, ranks)

    def invalidate(self, store: str) -> None:
        self._writable()
        if store != self._store:
            raise ValueError("只能清理当前知识库")
        if self._ranks is not None and self._ranks.read_only:
            raise StorageError("重排缓存只读")
        self.clear()
        if self._ranks is not None:
            self._ranks.invalidate(store)


CacheRepository = HeavyCacheRepository
