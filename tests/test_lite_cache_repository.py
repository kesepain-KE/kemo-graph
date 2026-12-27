from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import hashlib
from inspect import signature
import sqlite3
from typing import get_protocol_members

import pytest

from core.documents.file_repository import LiteDocumentFiles
from core.service.federation import initialize_store
from core.settings import AppConfig
from core.storage.contracts.repository import (
    Cache, CacheRepository, Mapping, Rank, RevisionChanged, Revisions, StorageError, Window,
)
from core.storage.lite_repository.cache import LiteCacheRepository
from core.storage.paths import get_database_paths
from core.storage.portable import resolve_store_paths
from provider.rerank_repository import RerankRepository
from compat import sqlite_snapshot

REV = Revisions("store", 1, 2, 3, 4)


def entry(key, time="01", result="原文", state="v1"):
    return Cache(cache_key=key, query_mode="rag", query="问题", normalized_query="问题",
                 result_json=result, state_hash=state, created_at=time, updated_at=time)


@pytest.fixture
def cache(tmp_path):
    return LiteCacheRepository(get_database_paths(tmp_path), AppConfig(), REV)


def test_signatures():
    names = get_protocol_members(CacheRepository)
    assert len(names) == 8
    for name in names:
        assert signature(getattr(LiteCacheRepository, name), eval_str=True) == signature(
            getattr(CacheRepository, name), eval_str=True)


def test_no_eager_creation_or_empty_portable(tmp_path):
    paths = get_database_paths(tmp_path / "空库")
    repo = LiteCacheRepository(paths, AppConfig(), REV)
    assert repo.get("a", "v") is repo.detail("a") is None
    assert repo.list(Window(limit=1)).total == repo.clear() == 0
    ranks = RerankRepository(paths.rerank_cache, REV.store, "model", read_only=True)
    ro = LiteCacheRepository(paths, AppConfig(), REV, read_only=True, ranks=ranks)
    assert ro.rerank("请求", ["1"]) is None
    with pytest.raises(StorageError):
        ro.put(entry("a"), 1, 1)
    assert not paths.data_dir.exists()


@pytest.mark.parametrize("bad", ["", " ", None, 0])
def test_get_invalid(cache, bad):
    with pytest.raises(ValueError):
        cache.get(bad, "v")
    with pytest.raises(ValueError):
        cache.get("a", bad)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_limits(cache, bad):
    with pytest.raises(ValueError):
        cache.put(entry("a"), bad, 1)
    with pytest.raises(ValueError):
        cache.put(entry("a"), 1, bad)


def test_hits_and_refresh(cache):
    cache.put(entry("a", result="{"), 2, 100)
    before = cache.detail("a")
    assert cache.get("a", "wrong") is None
    assert cache.get("a", "v1", False) == cache.detail("a") == before
    assert before.result_json == "{" and before.hit_count == 0
    with ThreadPoolExecutor(max_workers=4) as pool:
        hits = list(pool.map(lambda _: cache.get("a", "v1"), range(12)))
    assert sorted(r.hit_count for r in hits) == list(range(1, 13))
    touched = cache.detail("a")
    assert touched.updated_at == touched.last_hit_at != before.updated_at
    cache.put(entry("a", "02", state="v2"), 2, 100)
    assert cache.get("a", "v1") is None
    assert cache.detail("a") == replace(entry("a", "02", state="v2"), hit_count=12,
                                        created_at="01", last_hit_at=touched.last_hit_at, result_size=6)


def test_lru_count_bytes_and_stale(cache):
    for key in ("b", "a", "c"):
        cache.put(entry(key), 2, 100)
    assert cache.detail("a") is None
    cache.get("b", "v1")
    cache.put(entry("d", "03", "汉", "v2"), 10, 9)
    assert cache.detail("c") is None
    assert cache.clear("v2") == 1 and cache.detail("d").result_size == 3
    assert cache.clear() == 1
    for key in "abcd":
        cache.put(entry(key, result="x"), 5, 4)
    cache.put(entry("e", "04", "汉"), 3, 4)
    assert [row.cache_key for row in cache.list(Window(limit=10)).items] == ["e", "d"]
    cache.put(entry("f", "05"), 10, 2)
    assert cache.clear() == 0


def test_failure_rolls_back_and_clear_raises(cache, tmp_path):
    cache.put(entry("a"), 1, 100)
    with closing(sqlite3.connect(tmp_path / "search_cache.db")) as db:
        db.execute("""CREATE TRIGGER refuse BEFORE DELETE ON search_cache
                      BEGIN SELECT RAISE(ABORT,'locked'); END""")
    with pytest.raises(StorageError):
        cache.put(entry("b", "02"), 1, 100)
    with pytest.raises(StorageError):
        cache.clear()
    assert cache.detail("a") and cache.detail("b") is None


def test_pagination_and_revision(tmp_path):
    rev = REV
    cache = LiteCacheRepository(get_database_paths(tmp_path), AppConfig(), lambda: rev)
    for key, time in (("b", "02"), ("c", "01"), ("a", "02")):
        cache.put(entry(key, time, "x" * 500000), 10, 2000000)
    first = cache.list(Window(limit=1))
    assert first.total == 3 and first.more and first.rev == rev
    assert first.items[0].cache_key == "a" and first.items[0].result_json == ""
    after = first.after
    end = cache.list(Window(limit=2, after=after))
    assert end == cache.list(Window(limit=2, offset=1))
    assert [x.cache_key for x in end.items] == ["b", "c"] and not end.more and end.total == 3
    for invalid in (Window(limit=101), Window(limit=0), Window(limit=True), Window(limit=1, offset=-1),
                    Window(limit=1, after=after, offset=1), Window(limit=1, after=replace(after, order="id")),
                    Window(limit=1, after=replace(after, keys="ab")),
                    Window(limit=1, after=replace(after, keys=("a",)))):
        with pytest.raises(ValueError):
            cache.list(invalid)
    rev = replace(REV, graph=9)
    with pytest.raises(RevisionChanged):
        cache.list(Window(limit=1, after=after))
    assert cache.list(Window(limit=1)).rev == rev
    rev = replace(REV, store="other")
    with pytest.raises(StorageError):
        cache.invalidate(REV.store)


def snapshot(root):
    state = {}
    sidecars = set()
    for depth in range(1, 7):
        for path in sorted(root.glob("/".join(["*"] * depth))):
            if path in sidecars:
                continue
            key = path.relative_to(root)
            if not path.is_file():
                state[key] = None
                continue
            data = path.read_bytes()
            state[key] = hashlib.sha256(data).digest()
            if data.startswith(b"SQLite format 3\0"):
                sidecars.update(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))
                # chunk_short 不支持 iterdump 全表扫描；通过 SQLite 导出含已提交 WAL 的可见页。
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                    state[key] = (state[key], hashlib.sha256(sqlite_snapshot(db)).digest())
    return state


def test_snapshot_detects_committed_wal_before_checkpoint(tmp_path, cache):
    cache.put(entry("a"), 1, 100)
    path = tmp_path / "search_cache.db"
    key = path.relative_to(tmp_path)
    with closing(sqlite3.connect(path)) as writer:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        writer.execute("PRAGMA wal_autocheckpoint=0")
        before = snapshot(tmp_path)
        main = path.read_bytes()
        writer.execute("UPDATE search_cache SET hit_count=1 WHERE cache_key='a'")
        assert snapshot(tmp_path) == before
        writer.commit()
        assert path.read_bytes() == main
        assert snapshot(tmp_path)[key] != before[key]


def test_portable_and_store_binding(tmp_path):
    settings = AppConfig(log_dir=str(tmp_path / "log"), portable_stores={"enabled": True})
    root = tmp_path / "portable"
    manifest = initialize_store(root, scope="memory.permanent", settings=settings)["manifest"]
    layout = resolve_store_paths(root, settings=settings, require_initialized=True)
    rev = replace(REV, store=manifest["store_id"])
    paths = layout.databases
    ranks = RerankRepository(paths.rerank_cache, rev.store, "model")
    cache = LiteCacheRepository(paths, settings, rev, ranks=ranks)
    docs = LiteDocumentFiles(layout.external_dir)
    stamp = docs.stage("a.md", b"abc")
    mapping = Mapping(original="a", relative="a.md")
    docs.update_map([mapping])
    cache.put(entry("a"), 1, 10)
    key = ranks.key_for("q", 1, ["a"], ["text"], 1)
    result = (Rank(index=0, score=0.5),)
    cache.save_ranks(key, ["a"], result)
    before = snapshot(root)
    ro = LiteCacheRepository(replace(paths, read_only=True), settings, rev,
                             ranks=RerankRepository(paths.rerank_cache, rev.store, "model", read_only=True))
    files = LiteDocumentFiles(layout.external_dir, read_only=True)
    assert ro.get("a", "v1") == ro.detail("a") == cache.detail("a")
    assert ro.list(Window(limit=1)).items[0].hit_count == 0
    assert ro.rerank(key, ["a"]) == result
    assert files.stat("a.md") == stamp and files.read("a.md") == b"abc"
    assert files.mapping(original="a") == (mapping,)
    for action in (lambda: ro.put(entry("b"), 2, 100), ro.clear, lambda: ro.invalidate(rev.store),
                   lambda: ro.save_ranks(key, ["a"], []), lambda: files.stage("dir/b", b""),
                   lambda: files.finalize("cmd", "delete", ["a.md"]), lambda: files.update_map([], ["a.md"])):
        with pytest.raises(StorageError):
            action()
    with pytest.raises(ValueError):
        cache.invalidate("other")
    with pytest.raises(ValueError):
        LiteCacheRepository(paths, settings, REV, ranks=ranks)
    assert snapshot(root) == before
    cache.invalidate(rev.store)
    assert cache.detail("a") is None and cache.rerank(key, ["a"]) is None
