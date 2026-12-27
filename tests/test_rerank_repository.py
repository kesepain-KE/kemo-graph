from datetime import datetime, timedelta, timezone
import os
from pathlib import Path

import pytest

from core.storage.contracts.repository import Rank, StorageError
from provider.rerank import _cache_key, _read_valid_cache
from provider.rerank_repository import RerankRepository

DOCS = ("甲", "b", "c")
TEXTS = ("实际文本", "text", "tail")
RANKS = (Rank(index=1, score=0.6), Rank(index=0, score=0.5))


@pytest.fixture
def path(tmp_path):
    return tmp_path / "RAG" / "rerank_cache.txt"


@pytest.fixture
def repo(path):
    return RerankRepository(path, "store", "model-v1")


@pytest.fixture
def key(repo):
    return repo.key_for("问题", 2, DOCS, TEXTS, 8)


def test_strong_identity_subset_and_four_columns(repo, key, path):
    repo.save_ranks(key, DOCS, RANKS)
    assert repo.rerank(key, DOCS) == RANKS
    assert repo.rerank(key, DOCS[:2]) is None
    assert repo.rerank(key, DOCS[::-1]) is None
    assert repo.rerank(key, ("甲", "b", "changed")) is None
    for changed in (repo.key_for("不同", 2, DOCS, TEXTS, 8), repo.key_for("问题", 1, DOCS, TEXTS, 8),
                    repo.key_for("问题", 2, DOCS, (*TEXTS[:2], "新文本"), 8),
                    repo.key_for("问题", 2, DOCS, TEXTS, 9)):
        assert changed != key and repo.rerank(changed, DOCS) is None
    assert RerankRepository(path, "store", "model-v2").rerank(key, DOCS) is None
    assert RerankRepository(path, "other", "model-v1").rerank(key, DOCS) is None
    lines, records = _read_valid_cache(path, datetime.now(timezone.utc))
    assert len(lines) == 2 and all(len(line.split("\t")) == 4 for line in lines)
    assert list(records.values()) == [[("b", 0.6), ("甲", 0.5)]]
    assert "问题" not in lines[0] and TEXTS[0] not in lines[0]
    legacy = _cache_key("问题", 2)
    path.write_text(lines[0].replace(lines[0].split("\t")[0], legacy), encoding="utf-8")
    assert repo.rerank(key, DOCS) is None and repo.rerank(legacy, DOCS) is None


def test_normalization_and_replacement(repo, key, path):
    repo.save_ranks(key, DOCS, [*RANKS, Rank(index=0, score=0.6), Rank(index=1, score=-1)])
    assert repo.rerank(key, DOCS) == (Rank(index=0, score=0.6), Rank(index=1, score=0.6))
    assert [line.split("\t")[1] for line in path.read_text(encoding="utf-8").splitlines()] == ["甲", "b"]
    repo.save_ranks(key, DOCS, RANKS[1:])
    assert repo.rerank(key, DOCS) == RANKS[1:]


def test_ttl_unknown_doc_nonfinite_and_corrupt_lines(repo, key, path):
    repo.save_ranks(key, DOCS, RANKS)
    prefix = path.read_bytes().split(b"\t")[0]
    now = datetime.now(timezone.utc)
    expired = (now - timedelta(days=7, minutes=1)).isoformat().encode()
    valid = (now - timedelta(days=6, hours=23)).isoformat().encode()
    bad = (b"broken\n\xff\n" + prefix + b"\tb\t1\t" + expired + b"\n"
           + prefix + b"\tb\tNaN\t" + valid + b"\n" + prefix + b"\tc\tinf\t" + valid + b"\n"
           + prefix + b"\tc\tbad\tbad\n" + prefix + b"\t\xff\t1\t" + valid + b"\n")
    path.write_bytes(bad)
    assert repo.rerank(key, DOCS) is None
    good = bad + prefix + b"\tb\t0.6\t" + valid + b"\n"
    path.write_bytes(good)
    ro = RerankRepository(path, "store", "model-v1", read_only=True)
    assert ro.rerank(key, DOCS) == RANKS[:1] and path.read_bytes() == good
    path.write_bytes(good + prefix + b"\tunknown\t1\t" + valid + b"\n")
    assert repo.rerank(key, DOCS) is None


@pytest.mark.parametrize("docs", [(), "ab", ("",), (" ",), ("a", "a"), ("a\tb",), ("a\nb",), (1,)])
def test_invalid_documents(repo, key, docs, path):
    with pytest.raises(ValueError):
        repo.rerank(key, docs)
    with pytest.raises(ValueError):
        repo.save_ranks(key, docs, RANKS)
    assert not path.parent.exists()


@pytest.mark.parametrize("index,score", [(-1, 1), (3, 1), (True, 1), (0, float("inf")),
                                         (1, float("-inf")), (1, float("nan")), (2, True)])
def test_invalid_rank(repo, key, path, index, score):
    with pytest.raises(ValueError):
        repo.save_ranks(key, DOCS, [*RANKS, Rank(index=index, score=score)])
    assert not path.parent.exists()


def test_invalidate_store_prefix_only(repo, key, path):
    other = RerankRepository(path, "store2", "model-v1")
    other.save_ranks(key, DOCS, RANKS)
    before = path.read_bytes() + b"old\tbroken\r\n"
    path.write_bytes(before)
    repo.save_ranks(key, DOCS, RANKS)
    RerankRepository(path, "store", "v2").save_ranks(key, DOCS, RANKS)
    with pytest.raises(ValueError):
        repo.invalidate("store2")
    assert repo.rerank(key, DOCS) == RANKS
    repo.invalidate("store")
    assert path.read_bytes() == before and other.rerank(key, DOCS) == RANKS


def test_readonly_and_atomic_failure(repo, key, path, monkeypatch):
    ro = RerankRepository(path, "store", "model-v1", read_only=True)
    assert ro.rerank(key, DOCS) is None
    with pytest.raises(StorageError):
        ro.save_ranks(key, DOCS, RANKS)
    with pytest.raises(StorageError):
        ro.invalidate("store")
    assert not path.parent.exists()
    repo.save_ranks(key, DOCS, RANKS)
    before = path.read_bytes()

    def fail(src, dst):
        assert Path(src).parent == path.parent and dst == path and path.read_bytes() == before
        raise PermissionError("busy")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(StorageError):
        repo.save_ranks(key, DOCS, RANKS[:1])
    assert path.read_bytes() == before and list(path.parent.iterdir()) == [path]
