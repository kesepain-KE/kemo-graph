"""独立的 Lite 历史缓存；重排文件由组合根注入，不依赖检索或 provider。"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import asdict
import sqlite3
from time import monotonic
from typing import Protocol

from core.common import now_iso
from core.settings import AppConfig
from core.storage.contracts import check_page, require_lite
from core.storage.contracts.repository import (
    Cache, Cursor, Ids, Page, Rank, RevisionChanged, Revisions, StorageError, Window,
)
from core.storage.paths import DatabasePaths
from core.storage.schema import initialize_search_cache

from .revision import connection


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


def _prune(db: sqlite3.Connection, max_rows: int, max_bytes: int) -> None:
    count, size = db.execute("SELECT COUNT(*), COALESCE(SUM(result_size),0) FROM search_cache").fetchone()
    if count <= max_rows and size <= max_bytes:
        return
    # 只删除最短的旧记录前缀；当前行之前回收的字节仍不足时也要删掉当前行。
    db.execute(f"""
        DELETE FROM search_cache WHERE cache_key IN (
            SELECT cache_key FROM (
                SELECT cache_key, result_size, ROW_NUMBER() OVER oldest AS pos,
                       SUM(result_size) OVER oldest AS reclaimed
                FROM search_cache WINDOW oldest AS (ORDER BY {_RECENT}, cache_key)
            ) WHERE pos <= ? OR reclaimed - result_size < ?
        )
    """, (count - max_rows, size - max_bytes))


class LiteCacheRepository:
    def __init__(self, paths: DatabasePaths, settings: AppConfig,
                 revisions: Revisions | Callable[[], Revisions], *, read_only: bool = False,
                 ranks: _Ranks | None = None):
        require_lite(settings)
        self._paths = paths
        self._timeout = settings.storage.timeout_seconds
        self._read_only = paths.read_only or read_only
        self._revisions = revisions
        self._store = self._current().store
        _nonempty(self._store)
        if ranks is not None and ranks.store != self._store:
            raise ValueError("重排缓存不属于当前知识库")
        self._ranks = ranks

    def _current(self) -> Revisions:
        return self._revisions() if callable(self._revisions) else self._revisions

    def _revision(self) -> Revisions:
        rev = self._current()
        if rev.store != self._store:
            raise StorageError("缓存所属知识库已变化")
        return rev

    def _writable(self) -> None:
        if self._read_only:
            raise StorageError("只读知识库不允许修改缓存")

    def _exists(self) -> bool:
        try:
            self._paths.search_cache_db.stat()
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise StorageError("无法检查缓存库") from exc
        return True

    def _connect(self, write: bool = False):
        return connection(self._paths.search_cache_db, monotonic() + self._timeout,
                          write=write, portable=self._read_only)

    def get(self, key: str, state: str, touch: bool = True) -> Cache | None:
        _nonempty(key, state)
        self._revision()
        if not self._exists():
            return None
        write = touch and not self._read_only
        with self._connect(write) as db:
            if write:
                now = now_iso()
                db.execute("""
                    UPDATE search_cache SET hit_count=hit_count+1, last_hit_at=?, updated_at=?
                    WHERE cache_key=? AND state_hash=?
                """, (now, now, key, state))
            row = db.execute("SELECT * FROM search_cache WHERE cache_key=? AND state_hash=?",
                             (key, state)).fetchone()
            if write:
                db.commit()
            return Cache(**row) if row else None

    def put(self, row: Cache, max_rows: int, max_bytes: int) -> None:
        self._writable()
        _nonempty(row.cache_key, row.state_hash)
        if any(type(n) is not int or n < 1 for n in (max_rows, max_bytes)):
            raise ValueError("缓存条数和字节上限必须是正整数")
        self._revision()
        values = asdict(row)
        values["result_size"] = len(row.result_json.encode("utf-8"))
        if not self._exists():
            try:
                initialize_search_cache(self._paths)
            except (sqlite3.Error, OSError) as exc:
                raise StorageError("无法创建搜索缓存") from exc
        with self._connect(write=True) as db:
            db.execute("""
                INSERT INTO search_cache (
                    cache_key, query_mode, query, normalized_query, params_json, result_json,
                    result_size, state_hash, hit_count, created_at, updated_at, last_hit_at
                ) VALUES (
                    :cache_key, :query_mode, :query, :normalized_query, :params_json, :result_json,
                    :result_size, :state_hash, :hit_count, :created_at, :updated_at, :last_hit_at
                ) ON CONFLICT(cache_key) DO UPDATE SET
                    query_mode=excluded.query_mode, query=excluded.query,
                    normalized_query=excluded.normalized_query, params_json=excluded.params_json,
                    result_json=excluded.result_json, result_size=excluded.result_size,
                    state_hash=excluded.state_hash, updated_at=excluded.updated_at
            """, values)
            _prune(db, max_rows, max_bytes)
            db.commit()

    def list(self, window: Window) -> Page[Cache]:
        """仅查元数据。result_json 为空串占位，历史原文须从 detail 读取。"""
        rev = self._revision()
        limit, offset, after = window.limit, window.offset, window.after
        if after is not None and not isinstance(after, Cursor):
            raise ValueError("缓存游标无效")
        check_page(limit, offset, after, None, rev)
        if limit > 100:
            raise ValueError("缓存分页上限为 100")
        where, params = "", ()
        if after is not None:
            if after.revision is None:
                raise RevisionChanged(after.revision, rev)
            if (after.order != "binary" or not isinstance(after.keys, Sequence)
                    or isinstance(after.keys, str) or len(after.keys) != 2):
                raise ValueError("缓存游标无效")
            recent, key = after.keys
            _nonempty(recent, key)
            where = f"WHERE {_RECENT} < ? OR ({_RECENT} = ? AND cache_key > ?)"
            params = (recent, recent, key)
        if not self._exists():
            return Page(items=(), total=0, more=False, rev=rev)
        with self._connect() as db:
            total = db.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0]
            rows = db.execute(f"""
                SELECT cache_key, query_mode, query, normalized_query, params_json, result_size,
                       state_hash, hit_count, created_at, updated_at, last_hit_at
                FROM search_cache {where} ORDER BY {_RECENT} DESC, cache_key LIMIT ? OFFSET ?
            """, (*params, limit + 1, offset)).fetchall()
        items = tuple(Cache(**row, result_json="") for row in rows[:limit])
        cursor = None
        if len(rows) > limit:
            last = items[-1]
            cursor = Cursor(revision=rev, order="binary",
                            keys=(last.last_hit_at or last.updated_at, last.cache_key))
        return Page(items=items, total=total, more=cursor is not None, after=cursor, rev=rev)

    def clear(self, stale_against: str | None = None) -> int:
        self._writable()
        self._revision()
        if not self._exists():
            return 0
        with self._connect(write=True) as db:
            if stale_against is None:
                count = db.execute("DELETE FROM search_cache").rowcount
            else:
                count = db.execute("DELETE FROM search_cache WHERE state_hash != ?", (stale_against,)).rowcount
            db.commit()
            return count

    def detail(self, key: str) -> Cache | None:
        _nonempty(key)
        self._revision()
        if not self._exists():
            return None
        with self._connect() as db:
            row = db.execute("SELECT * FROM search_cache WHERE cache_key=?", (key,)).fetchone()
            return Cache(**row) if row else None

    def _rank_cache(self) -> _Ranks:
        self._revision()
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
