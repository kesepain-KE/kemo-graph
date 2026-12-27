"""B0 重排缓存。key 是调用方完整的请求身份，不是旧版 query/top_n 键。"""
from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
import math
from pathlib import Path

from core.common import write_bytes_atomic
from core.common.time import parse_iso
from core.storage.contracts import digest
from core.storage.contracts.repository import Ids, Rank, StorageError

from .rerank import CACHE_MAX_AGE, _CACHE_LOCK


def _documents(documents: Ids) -> tuple[str, ...]:
    if not isinstance(documents, Sequence) or isinstance(documents, (str, bytes)) or not documents:
        raise ValueError("重排文档不能为空")
    ids = tuple(documents)
    if any(not isinstance(doc, str) or not doc.strip() or "\t" in doc or doc.splitlines() != [doc]
           for doc in ids) or len(set(ids)) != len(ids):
        raise ValueError("重排文档标识无效或重复")
    return ids


def _ordered(scores: dict[int, float]) -> tuple[Rank, ...]:
    return tuple(Rank(index=i, score=scores[i]) for i in sorted(scores, key=lambda i: (-scores[i], i)))


def request_key(store: str, model_config: str, query: str, top_n: int, documents: Ids,
                texts: Sequence[str], generation: str | int) -> str:
    ids = _documents(documents)
    if (not isinstance(query, str) or not query.strip() or type(top_n) is not int or top_n < 1
            or not isinstance(texts, Sequence) or isinstance(texts, str) or len(texts) != len(ids)
            or not all(isinstance(text, str) for text in texts)
            or not (type(generation) is int or isinstance(generation, str) and generation.strip())):
        raise ValueError("重排请求身份不完整")
    return digest([store, model_config, query, top_n, ids, digest(tuple(texts)), generation])


class RerankRepository:
    def __init__(self, rerank_cache: Path, store: str, model_config: str, *, read_only: bool = False):
        if not all(isinstance(s, str) and s.strip() for s in (store, model_config)):
            raise ValueError("需要知识库和模型配置身份")
        self.store = store
        self.read_only = read_only
        self._path = Path(rerank_cache)
        self._model_config = model_config
        self._prefix = f"b1:{digest(store)}:"

    def key_for(self, query: str, top_n: int, documents: Ids, texts: Sequence[str],
                generation: str | int) -> str:
        """供调用方在确定实际送排文本和代次后生成完整 key。"""
        return request_key(self.store, self._model_config, query, top_n, documents, texts, generation)

    def _key(self, key: str, ids: tuple[str, ...]) -> bytes:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("需要完整的重排请求身份")
        # top_n 可能小于候选数，不能用 TSV 中出现的 ID 子集推断候选集。
        return (self._prefix + digest([self._model_config, key, ids]) + "\t").encode()

    def _lines(self) -> list[bytes]:
        try:
            return self._path.read_bytes().splitlines(keepends=True)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise StorageError("无法读取重排缓存") from exc

    def rerank(self, key: str, documents: Ids) -> Sequence[Rank] | None:
        ids = _documents(documents)
        prefix = self._key(key, ids)
        positions = {doc: i for i, doc in enumerate(ids)}
        scores = {}
        with _CACHE_LOCK:
            lines = self._lines()
        now = datetime.now(timezone.utc)
        for line in lines:
            if not line.startswith(prefix):
                continue
            try:
                _, doc, score_text, timestamp = line.decode().rstrip("\r\n").split("\t")
                score = float(score_text)
                when = parse_iso(timestamp)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                age = now - when
            except (ValueError, OverflowError):
                continue
            if not math.isfinite(score) or not timedelta(0) <= age <= CACHE_MAX_AGE:
                continue
            if doc not in positions:
                return None
            index = positions[doc]
            scores[index] = max(scores.get(index, score), score)
        return _ordered(scores) or None

    def _writable(self) -> None:
        if self.read_only:
            raise StorageError("重排缓存只读")

    def _replace(self, prefix: bytes, records: bytes) -> None:
        # 只改指定分区；连其他 Store 的损坏行、换行格式也原样保留。
        with _CACHE_LOCK:
            lines = self._lines()
            kept = [line for line in lines if not line.startswith(prefix)]
            if not records and len(kept) == len(lines):
                return
            if records and kept and not kept[-1].endswith(b"\n"):
                kept.append(b"\n")
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                write_bytes_atomic(self._path, b"".join(kept) + records)
            except OSError as exc:
                raise StorageError("无法更新重排缓存") from exc

    def save_ranks(self, key: str, documents: Ids, ranks: Sequence[Rank]) -> None:
        self._writable()
        ids = _documents(documents)
        prefix = self._key(key, ids)
        scores = {}
        for rank in ranks:
            index, score = rank.index, rank.score
            if (type(index) is not int or not 0 <= index < len(ids)
                    or type(score) not in (int, float) or not math.isfinite(score)):
                raise ValueError("重排位置或分数无效")
            scores[index] = max(scores.get(index, score), score)
        timestamp = datetime.now(timezone.utc).isoformat()
        records = b"".join(prefix + f"{ids[r.index]}\t{r.score:.17g}\t{timestamp}\n".encode()
                           for r in _ordered(scores))
        self._replace(prefix, records)

    def invalidate(self, store: str) -> None:
        self._writable()
        if store != self.store:
            raise ValueError("只能清理当前知识库")
        self._replace(self._prefix.encode(), b"")
