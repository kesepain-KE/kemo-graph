"""记录型离线 fake：内存 SQLite 执行缓存 SQL，不替代 PostgreSQL live。"""
from contextlib import closing, contextmanager
from dataclasses import replace
from inspect import signature
import sqlite3
from typing import get_protocol_members

import pytest

from core.settings import AppConfig
from core.storage.contracts import ProjectionPending, RevisionChanged, Revisions, StorageError
from core.storage.contracts.repository import Cache, CacheRepository, Cursor, Rank, Window
from core.storage.heavy_repository import cache as cache_module
from core.storage.heavy_repository.cache import HeavyCacheRepository
from core.storage.heavy_repository.common import HeavyContext
from core.storage.lite_repository.cache import LiteCacheRepository
from core.storage.paths import get_database_paths
from core.storage.schema import SEARCH_CACHE_SCHEMA
from provider.rerank_repository import RerankRepository


REV = Revisions("store", 1, 2, 3, 4)


def row(key="a", result="原文", state="v1", at="01", **kw):
    return Cache(cache_key=key, query_mode="rag", query="问题", normalized_query="问题",
                 result_json=result, state_hash=state, created_at=at, updated_at=at, **kw)


class FakeDB:
    """仅适配占位符和 PG 时间表达式；真实执行投影、窗口函数、排序与删除。"""

    def __init__(self, db):
        self.db = db
        self.calls = []
        self.write_flags = []
        self.failure = None
        db.row_factory = lambda cur, values: dict(zip((col[0] for col in cur.description), values))
        db.executescript(SEARCH_CACHE_SCHEMA)
        db.execute("CREATE TABLE kg_revision(singleton,store,sources,graph,rag,vector)")
        db.execute("INSERT INTO kg_revision VALUES (1,?,?,?,?,?)",
                   (REV.store, REV.sources, REV.graph, REV.rag, REV.vector))
        db.commit()

    @contextmanager
    def connection(self, context, *, write=False):
        self.write_flags.append(write)
        with self.db:
            self.db.execute("BEGIN")
            yield self

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split())
        self.calls.append((normalized, params))
        if self.failure and normalized.startswith(self.failure[0]):
            raise self.failure[1]
        clock = """to_char(CURRENT_TIMESTAMP AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"')"""
        return self.db.execute(normalized.replace(clock, "'03'").replace("%s", "?"), params)


@pytest.fixture
def repo(monkeypatch):
    with closing(sqlite3.connect(":memory:")) as memory:
        db = FakeDB(memory)
        context = HeavyContext(pool=None, schema="kg_" + "a" * 40, timeout=1,
                               settings=AppConfig(), identity="x")
        monkeypatch.setattr(cache_module, "connection", db.connection)
        yield HeavyCacheRepository(context, REV.store), db


def test_signatures_are_b0_compatible():
    names = get_protocol_members(CacheRepository)
    assert len(names) == 8
    for name in names:
        assert signature(getattr(HeavyCacheRepository, name), eval_str=True) == signature(
            getattr(CacheRepository, name), eval_str=True)


def test_put_get_detail_utf8_touch_and_upsert(repo):
    cache, db = repo
    original = row(result="汉", result_size=999)
    cache.put(original, 4, 20)
    cache.put(row("b"), 4, 20)
    assert db.calls[1][0].startswith("INSERT INTO search_cache")
    assert db.db.execute("SELECT result_size FROM search_cache WHERE cache_key='a'").fetchone() == {
        "result_size": 3}
    before, other = cache.detail("a"), cache.detail("b")
    assert before == replace(original, result_size=3)
    assert cache.get("a", "wrong") is None
    assert cache.get("a", "v1", touch=False) == cache.detail("a") == before
    hit = cache.get("a", "v1")
    assert hit == replace(before, hit_count=1, updated_at="03", last_hit_at="03")
    assert cache.detail("b") == other
    refreshed = row(result="新值", state="v2", at="04")
    cache.put(refreshed, 4, 20)
    assert cache.get("a", "v1") is None
    assert cache.get("a", "v2", touch=False) == cache.detail("a") == replace(
        refreshed, result_size=6, created_at="01", hit_count=1, last_hit_at="03")


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_put_requires_positive_integer_limits(repo, bad):
    cache, db = repo
    with pytest.raises(ValueError):
        cache.put(row(), bad, 10)
    with pytest.raises(ValueError):
        cache.put(row(), 1, bad)
    assert not db.write_flags


def test_read_only_touch_and_writes_do_not_change_database(repo):
    cache, db = repo
    cache.put(row(), 4, 20)
    expected = cache.detail("a")
    ro = HeavyCacheRepository(cache._context, REV.store, read_only=True)
    before = db.db.total_changes
    db.calls.clear()
    db.write_flags.clear()
    assert ro.get("a", "v1") == expected
    assert len(db.calls) == 2 and "FROM kg_revision" in db.calls[0][0]
    assert db.calls[1][0].startswith("SELECT * FROM search_cache")
    for action in (lambda: ro.put(row("b"), 4, 20), ro.clear,
                   lambda: ro.save_ranks("k", ["d"], ()), lambda: ro.invalidate(REV.store)):
        with pytest.raises(StorageError, match="只读"):
            action()
    assert db.write_flags == [False] and db.db.total_changes == before
    assert cache.detail("a") == expected


def test_lru_row_limit_tie_then_last_hit(repo):
    cache, _ = repo
    for key in ("b", "a", "c"):
        cache.put(row(key), 2, 100)
    assert cache.detail("a") is None
    assert cache.get("b", "v1").last_hit_at == "03"
    cache.put(row("d", at="02"), 2, 100)
    assert [item.cache_key for item in cache.list(Window(limit=10)).items] == ["b", "d"]


def test_lru_byte_limit_shortest_prefix_and_oversized_current_row(repo):
    cache, _ = repo
    for key in ("a", "b", "c"):
        cache.put(row(key, result="x"), 10, 4)
    cache.put(row("d", result="汉", at="02"), 10, 4)
    assert [item.cache_key for item in cache.list(Window(limit=10)).items] == ["d", "c"]
    # 旧前缀只能回收 4 字节，需要回收 6 字节，故当前行也必须删除。
    cache.put(row("current", result="汉汉", at="03"), 10, 4)
    assert cache.list(Window(limit=10)).total == 0


def test_list_metadata_total_limit_plus_one_and_cursor(repo):
    cache, db = repo
    for entry in (row("b", at="02"), row("c"), row("a", last_hit_at="02")):
        cache.put(entry, 10, 100)
    first = cache.list(Window(limit=1))
    sql, params = db.calls[-1]
    assert "result_json" not in sql and params == (2, 0)
    assert first.total == 3 and first.more and first.rev == REV
    assert first.items == (replace(row("a", last_hit_at="02"), result_size=6, result_json=""),)
    assert first.after == Cursor(revision=REV, order="binary", keys=("02", "a"))
    second = cache.list(Window(limit=2, after=first.after))
    assert db.calls[-1][1] == ("02", "02", "a", 3, 0)
    assert [item.cache_key for item in second.items] == ["b", "c"]
    assert second.total == 3 and not second.more and second.after is None
    assert second == cache.list(Window(limit=2, offset=1))


def test_cursor_fallback_matches_lite_even_for_empty_updated_at(repo, tmp_path):
    cache, _ = repo
    lite = LiteCacheRepository(get_database_paths(tmp_path), AppConfig(), REV)
    for target in (cache, lite):
        for key in ("a", "b"):
            target.put(replace(row(key), updated_at=""), 10, 100)
        # SQL COALESCE 对空串不会回退到 created_at="01"。
        assert target.list(Window(limit=1)).after.keys == ("", "a")


def test_list_rejects_bad_window_cursor_and_changed_revision(repo):
    cache, _ = repo
    after = Cursor(revision=REV, order="binary", keys=("02", "a"))
    for invalid in (Window(limit=101), Window(limit=0), Window(limit=1, offset=-1),
                    Window(limit=1, offset=1, after=after),
                    Window(limit=1, after=replace(after, order="recent"))):
        with pytest.raises(ValueError):
            cache.list(invalid)
    for keys in ("ab", b"ab", ("a",), ("a", "b", "c"), ("a", 1), (1, "a"), {"a", "b"}):
        with pytest.raises(ValueError):
            cache.list(Window(limit=1, after=replace(after, keys=keys)))
    with pytest.raises(RevisionChanged):
        cache.list(Window(limit=1, after=replace(after, revision=replace(REV, graph=99))))


def test_empty_clear_stale_and_actual_rowcount(repo):
    cache, _ = repo
    assert cache.get("missing", "state") is cache.detail("missing") is None
    assert cache.list(Window(limit=1)).total == cache.clear() == 0
    for key in "abc":
        cache.put(row(key, state="fresh" if key == "a" else "stale"), 10, 100)
    assert cache.clear("fresh") == 2
    assert cache.detail("a").state_hash == "fresh" and cache.detail("b") is None
    assert cache.clear("fresh") == 0
    assert cache.clear() == 1 and cache.clear() == 0


def test_all_operations_check_store_before_using_cache(repo, tmp_path):
    cache, db = repo
    ranks = RerankRepository(tmp_path / "ranks.tsv", REV.store, "model")
    cache = HeavyCacheRepository(cache._context, REV.store, ranks=ranks)
    db.db.execute("UPDATE kg_revision SET store='other'")
    db.db.commit()
    for action in (lambda: cache.get("a", "v1"), lambda: cache.put(row(), 10, 100),
                   lambda: cache.list(Window(limit=1)), cache.clear, lambda: cache.detail("a"),
                   lambda: cache.rerank("k", ["d"]), lambda: cache.save_ranks("k", ["d"], ()),
                   lambda: cache.invalidate(REV.store)):
        with pytest.raises(StorageError, match="知识库已变化"):
            action()
    assert len(db.calls) == 8 and all("FROM kg_revision" in sql for sql, _ in db.calls)
    assert not list(tmp_path.iterdir())


def test_prune_io_failure_rolls_back_and_projection_error_is_preserved(repo):
    cache, db = repo
    cache.put(row(), 1, 100)
    db.failure = ("WITH ranked", OSError("fake I/O failure"))
    with pytest.raises(StorageError, match="缓存存储操作失败"):
        cache.put(row("b", at="02"), 1, 100)
    assert cache.detail("a") and cache.detail("b") is None
    db.failure = ("SELECT *", ProjectionPending("pending"))
    with pytest.raises(ProjectionPending):
        cache.detail("a")


def test_real_ranks_delegation_identity_read_only_and_invalidation(repo, tmp_path):
    cache, _ = repo
    path = tmp_path / "ranks.tsv"
    ranks = RerankRepository(path, REV.store, "model")
    other = RerankRepository(path, "other", "model")
    with pytest.raises(ValueError):
        HeavyCacheRepository(cache._context, REV.store, ranks=other)
    cache = HeavyCacheRepository(cache._context, REV.store, ranks=ranks)
    docs = ("d1", "d2")
    key = ranks.key_for("问题", 1, docs, ["甲", "乙"], 1)
    result = (Rank(index=1, score=0.5),)
    cache.put(row(), 10, 100)
    other.save_ranks(key, docs, result)
    assert cache.rerank(key, docs) is None
    cache.save_ranks(key, docs, result)
    assert ranks.rerank(key, docs) == cache.rerank(key, docs) == result
    assert cache.rerank(key, docs[::-1]) is None
    assert cache.rerank(ranks.key_for("问题", 1, docs, ["甲", "丙"], 1), docs) is None
    before = path.read_bytes()
    ro = HeavyCacheRepository(cache._context, REV.store, read_only=True, ranks=ranks)
    assert ro.rerank(key, docs) == result
    with pytest.raises(StorageError, match="只读"):
        ro.save_ranks(key, docs, ())
    with pytest.raises(StorageError, match="只读"):
        ro.invalidate(REV.store)
    with pytest.raises(ValueError):
        cache.invalidate("other")
    locked = RerankRepository(path, REV.store, "model", read_only=True)
    with pytest.raises(StorageError, match="重排缓存只读"):
        HeavyCacheRepository(cache._context, REV.store, ranks=locked).invalidate(REV.store)
    assert path.read_bytes() == before and cache.detail("a") is not None
    cache.invalidate(REV.store)
    assert cache.detail("a") is cache.rerank(key, docs) is None
    assert other.rerank(key, docs) == result
