"""仅供显式授权的 PostgreSQL scratch 服务；不启动服务，不依赖 Qdrant。"""
from contextlib import contextmanager
import os
from uuid import uuid4

from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
import pytest

from core.settings import AppConfig
from core.settings.schema import StorageConfig
from core.storage.contracts import StorageError
from core.storage.contracts.repository import Cache, Window
from core.storage.heavy_repository.cache import HeavyCacheRepository
from core.storage.heavy_repository.common import connection
from core.storage.heavy_repository.unit_of_work import HeavySourceUnitOfWork


pytestmark = pytest.mark.skipif(
    os.getenv("KG_TEST_LIVE") != "1" or not os.getenv("KEMO_GRAPH_PG_DSN"),
    reason="需要显式 KG_TEST_LIVE=1 和已授权测试 DSN",
)


@contextmanager
def opened(tmp_path):
    # 与基础层的 PostgreSQL scratch 白名单相同，不接受额外连接选项。
    if conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"]) != {
        "host": "127.0.0.1", "port": "55433", "dbname": "kemo_graph_test", "user": "kemo_test",
    }:
        pytest.fail("未授权的 PostgreSQL 测试目标")
    settings = AppConfig(storage=StorageConfig(backend="postgresql", pool_size=1, timeout_seconds=10))
    with HeavySourceUnitOfWork.open(settings, tmp_path / uuid4().hex) as uow:
        context = uow._context
        with context.pool.connection(timeout=2) as db:
            assert db.execute("SELECT to_regnamespace(%s) IS NULL AS fresh",
                              (context.schema,)).fetchone()["fresh"]
        rev = uow.initialize()
        yield uow, rev, HeavyCacheRepository(context, rev.store)
        # 唯一的连接在成功和异常路径都应已归还，不能靠第二条连接掩盖泄漏。
        with context.pool.connection(timeout=2) as db:
            assert db.info.transaction_status == TransactionStatus.IDLE
    assert context.pool.closed


def row(key, result="x", state="v1", at="01"):
    return Cache(cache_key=key, query_mode="rag", query="q", normalized_query="q",
                 result_json=result, state_hash=state, created_at=at, updated_at=at)


def test_live_upsert_touch_detail_and_lru(tmp_path):
    with opened(tmp_path) as (uow, rev, cache):
        cache.put(row("a", "汉"), 3, 20)
        assert cache.detail("a").result_size == 3
        assert cache.get("a", "wrong") is None
        hit = cache.get("a", "v1")
        assert hit.hit_count == 1 and hit.updated_at == hit.last_hit_at != "01"
        cache.put(row("a", "新值", "v2", "02"), 3, 20)
        assert cache.get("a", "v1", touch=False) is None
        updated = cache.detail("a")
        assert updated.result_json == "新值" and updated.result_size == 6
        assert updated.created_at == "01" and updated.last_hit_at == hit.last_hit_at
        assert updated.hit_count == cache.get("a", "v2", touch=False).hit_count == 1
        assert cache.clear() == 1
        for key in "bac":
            cache.put(row(key), 2, 100)
        assert [item.cache_key for item in cache.list(Window(limit=10)).items] == ["b", "c"]
        cache.put(row("d", "汉", at="02"), 10, 4)
        assert [item.cache_key for item in cache.list(Window(limit=10)).items] == ["d", "c"]
        cache.put(row("e", "汉汉", at="03"), 10, 4)
        assert cache.list(Window(limit=10)).total == 0
        assert uow.revisions() == rev


def test_live_pagination_read_only_and_clear(tmp_path):
    with opened(tmp_path) as (uow, rev, cache):
        for entry in (row("b", at="02"), row("c"), row("a", state="fresh", at="02")):
            cache.put(entry, 10, 100)
        first = cache.list(Window(limit=1))
        assert first.total == 3 and first.more and first.items[0].result_json == ""
        assert first.after.keys == ("02", "a") and first.after.revision == rev
        second = cache.list(Window(limit=2, after=first.after))
        assert [item.cache_key for item in second.items] == ["b", "c"]
        assert second.total == 3 and not second.more
        assert second == cache.list(Window(limit=2, offset=1))
        ro = HeavyCacheRepository(uow._context, rev.store, read_only=True)
        before = cache.detail("a")
        assert ro.get("a", "fresh") == before
        for action in (ro.clear, lambda: ro.put(row("x"), 10, 100),
                       lambda: ro.save_ranks("k", ["d"], ()), lambda: ro.invalidate(rev.store)):
            with pytest.raises(StorageError, match="只读"):
                action()
        assert cache.detail("a") == before and cache.list(Window(limit=1)) == first
        assert cache.clear("fresh") == 2
        assert cache.clear("fresh") == 0 and cache.detail("a") == before
        assert cache.clear() == 1 and cache.clear() == 0
        assert uow.revisions() == rev


def test_live_same_key_isolated_across_stores(tmp_path):
    with opened(tmp_path) as (_, rev1, one), opened(tmp_path) as (_, rev2, two):
        assert rev1.store != rev2.store
        one.put(row("same", "first"), 10, 100)
        assert two.detail("same") is None
        two.put(row("same", "second"), 10, 100)
        assert one.detail("same").result_json == "first"
        assert one.clear() == 1
        assert two.detail("same").result_json == "second"
        assert two.clear() == 1


def test_live_store_change_rejected_and_connection_released(tmp_path):
    with opened(tmp_path) as (uow, rev, cache):
        cache.put(row("a"), 10, 100)
        new_store = str(uuid4())
        with connection(uow._context, write=True) as db:
            db.execute("UPDATE kg_revision SET store=%s WHERE singleton", (new_store,))
        with pytest.raises(StorageError, match="知识库已变化"):
            cache.detail("a")
        with pytest.raises(StorageError, match="知识库已变化"):
            cache.invalidate(rev.store)
        current = HeavyCacheRepository(uow._context, new_store)
        assert current.clear() == 1
