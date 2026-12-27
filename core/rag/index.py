from __future__ import annotations

from collections import OrderedDict
from contextlib import closing, contextmanager
from dataclasses import replace
import os
import sqlite3
from functools import lru_cache
from pathlib import Path
import threading
from typing import Sequence
from uuid import uuid4

import numpy as np

from core.common.cache import database_revision, file_revision
from core.rag import flat_delta as delta, vector_journal as journal
from core.rag.errors import FaissUnavailableError, IndexIntegrityError
from core.rag.flat_file import FlatFile, digest
from core.storage import connect_rag, get_knowledge_base_lock

try:
    import faiss
except ImportError:  # pragma: no cover
    faiss = None


_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE = OrderedDict()


@lru_cache(maxsize=128)
def _verified_digest(path, revision):
    return digest(path)


def _block(key, codes, dimensions, budget):
    """Cache immutable FlatIP blocks only, never managers or Python ID sets."""
    with _INDEX_CACHE_LOCK:
        used = sum(size for _, size in _INDEX_CACHE.values())
        while used > budget:
            used -= _INDEX_CACHE.popitem(last=False)[1][1]
        if key is not None and key in _INDEX_CACHE:
            _INDEX_CACHE.move_to_end(key)
            return _INDEX_CACHE[key][0]
        index = faiss.IndexFlatIP(dimensions)
        index.add(np.frombuffer(codes, "<f4").reshape(-1, dimensions))
        size = len(codes) + 512
        if key is not None and size <= budget:
            while used + size > budget:
                used -= _INDEX_CACHE.popitem(last=False)[1][1]
            _INDEX_CACHE[key] = index, size
        return index


class FaissIndexManager:
    """Immutable IDMap2(FlatIP) base plus a row-addressable exact Flat delta."""

    def __init__(
        self,
        index_path: Path | str,
        dimensions: int,
        *,
        autoload=True,
        paths=None,
        settings=None,
    ):
        if faiss is None:
            raise FaissUnavailableError("缺少 faiss-cpu，请先安装 requirements.txt")
        if dimensions < 1:
            raise ValueError("dimensions 必须大于等于 1")
        self.index_path = Path(index_path)
        self.dimensions = dimensions
        self.flat = FlatFile(self.index_path, dimensions)
        self.delta_path = self.index_path.with_suffix(".delta-v1.sqlite")
        self.paths = paths
        self.table = journal.TABLES.get(self.index_path.name)
        self.model = settings.models.embedding if settings else None
        self.options = settings.vector_search if settings else None
        self._lock = get_knowledge_base_lock(self.index_path.parent)
        self._known = self._base = self._legacy = self._legacy_db = None
        self._empty = not autoload or not self.index_path.exists()
        if not self._empty:
            self.load()

    def _hash(self):
        rev = file_revision(self.index_path)
        if self._base is None or self._base[0] != rev:
            self._base = rev, _verified_digest(self.index_path, rev)
        return self._base[1]

    def _check(self, db):
        current = journal.state(db, self.table)
        if not self.index_path.exists():
            return False
        if current is None:
            rev = file_revision(self.index_path)
            db_rev = database_revision(self.paths.rag_db)
            if (
                self._legacy is None
                or self._legacy[0] != rev
                or db_rev is None
                or db_rev != self._legacy_db
            ):
                space = journal.first_space(db, self.table)
                try:
                    journal.verify_base(
                        db,
                        self.table,
                        self.model,
                        self.flat,
                        space,
                        self.options.flat_batch_size,
                        ordered=False,
                    )
                except IndexIntegrityError:
                    return False
                self._legacy = rev, self.flat.count(), space, self._hash()
                self._legacy_db = db_rev
                self._known = None
            return True
        if current["model"] != self.model or current["dimensions"] != self.dimensions:
            if current["live"]:
                raise IndexIntegrityError(
                    "向量模型或维度与当前配置不一致，需重新 embedding"
                )
            return False
        if current["version"] != journal.VERSION or self._hash() != current["sha"]:
            return False
        self._legacy = None
        self._known = delta.synchronize(db, self.delta_path, current, self._known)
        return True

    def ensure(self):
        """Return True when SQLite required a base rebuild or delta repair."""
        # Legacy verification needs a fresh TEMP schema; delta writes use a separate file.
        paths = replace(self.paths, read_only=True)
        with self._lock, closing(connect_rag(paths)) as db:
            before = file_revision(self.delta_path)
            db.execute("BEGIN")
            ok = self._check(db)
            db.rollback()
            if not ok:
                self.compact(force=True)
            self._empty = False
            return not ok or before != file_revision(self.delta_path)

    def prepare(self, db):
        """Called inside BEGIN IMMEDIATE, before the first legacy Store write."""
        current = journal.state(db, self.table)
        if current is not None:
            if (
                current["model"] != self.model
                or current["dimensions"] != self.dimensions
                or current["version"] != journal.VERSION
            ):
                raise IndexIntegrityError("向量写入前配置或版本已变化")
        else:
            if self._legacy is None or self._legacy[0] != file_revision(
                self.index_path
            ):
                raise IndexIntegrityError("旧 FAISS 索引尚未校验")
            _, count, space, sha = self._legacy
            journal.initialize(db, self.table, self.model, self.flat, sha, count, space)

    def retained_space(self, db):
        """Space of surviving rows after the transaction's deletes."""
        return journal.state(db, self.table)["space"]

    def compact(self, *, force=False, stop=None, max_batches=None):
        """Explicit low-traffic task. None means suspended, not published."""
        if max_batches is not None and max_batches < 1:
            raise ValueError("max_batches 必须大于零")
        with self._lock, closing(connect_rag(self.paths, file_temp_store=True)) as db:
            opts = self.options
            if not force:
                self.ensure()
                current = journal.state(db, self.table)
                if current is None:
                    return self._legacy[1]
                with delta.reader(self.delta_path) as side:
                    total, added = side.execute(
                        "SELECT COUNT(*),COUNT(code) FROM delta"
                    ).fetchone()
                base = max(1, current["base"])
                if (
                    not current["checkpoint"]
                    and added < opts.flat_delta_entries
                    and added / base < opts.flat_delta_ratio
                    and (total - added) / base < opts.flat_tombstone_ratio
                ):
                    return current["live"]
            count = journal.merge(
                db,
                self.table,
                self.model,
                self.flat,
                opts.flat_batch_size,
                stop,
                max_batches,
            )
            if count is not None:
                self._legacy = None
                self._empty = False
                db.execute("BEGIN")
                if not self._check(db):
                    raise IndexIntegrityError("FAISS 发布后版本不一致")
            return count

    def _check_detached(self, side, meta):
        # Health checks and standalone consumers must never use an outdated
        # Store projection during the SQL commit -> sidecar publish window.
        rag = self.index_path.parent.parent / "rag.db"
        if (
            not self.table
            or self.index_path.parent.name != "vector_index"
            or not rag.exists()
        ):
            return
        with delta.reader(rag) as db:
            db.row_factory = sqlite3.Row
            current = journal.state(db, self.table)
            if current is None:
                if meta is None:
                    return
            elif meta == delta.projection(current) and delta.matches(db, side, meta):
                return
        raise IndexIntegrityError("向量投影待恢复，请先执行 ensure_index_consistency")

    @contextmanager
    def _snapshot(self, *, verify_end=False):
        with self._lock:
            if self.paths:
                self.ensure()
                if self._legacy and self._known is None:
                    yield None, self._legacy[1], self._legacy[2]
                    if verify_end:
                        self._verify_end(None)
                    return
            elif self._empty:
                yield None, 0, None
                return
            if not self.delta_path.exists():
                if self.paths:
                    raise IndexIntegrityError("向量增量文件缺失")
                self._check_detached(None, None)
                yield None, self.flat.count(), None
                return
            with delta.reader(self.delta_path) as side:
                meta = delta.manifest(side)
                if meta["dimensions"] != self.dimensions or self._hash() != meta["sha"]:
                    raise IndexIntegrityError("主索引与增量清单不匹配")
                if self.paths and self._known[1] != meta:
                    raise IndexIntegrityError("检索期间向量版本已变化")
                if not self.paths:
                    self._check_detached(side, meta)
                yield side, meta["live"], meta["space"]
                if verify_end:
                    if self.paths:
                        self._verify_end(meta)
                    else:
                        self._check_detached(side, meta)

    def _verify_end(self, expected):
        # A SQLite writer can commit while the native Flat search releases the GIL.
        with closing(connect_rag(self.paths)) as db:
            state = journal.state(db, self.table)
            actual = delta.projection(state) if state is not None else None
            if actual != expected:
                raise IndexIntegrityError(
                    "GRAPH_CHANGED: 检索期间向量版本已变化，请重试"
                )

    @property
    def count(self):
        with self._snapshot() as (_, count, _):
            return count

    @property
    def space(self):
        with self._snapshot() as (_, _, space):
            return space

    @property
    def ids(self):
        with self._snapshot() as (side, count, _):
            if not count and self._empty:
                return set()
            ids = set()
            for batch, _ in self.flat.blocks(1024, ids_only=True):
                ids.update(map(int, batch))
            if side:
                for value, deleted in side.execute("SELECT id,code IS NULL FROM delta"):
                    (ids.discard if deleted else ids.add)(value)
            if len(ids) != count:
                raise IndexIntegrityError("FAISS ID 数量不一致")
            return ids

    def load(self):
        self._empty = False
        if self.paths:
            self.ensure()
        else:
            self.flat.count()
            with self._snapshot():
                pass

    def create(self, *, persist=False):
        if persist:
            self.rebuild([], [])
        else:
            self._empty = True

    def save(self):
        if self._empty:
            self.create(persist=True)

    def add(self, vector_ids, vectors):
        self.replace([], vector_ids, vectors)

    def delete(self, vector_ids):
        return self.replace(vector_ids, [], [])

    def replace(self, remove_ids, add_ids, vectors):
        old = set(_validate_vector_ids(remove_ids))
        new = _validate_vector_ids(add_ids)
        matrix = _as_float32_matrix(vectors, self.dimensions)
        if len(new) != len(matrix):
            raise ValueError("add_ids 数量必须与 vectors 数量一致")
        if len(set(new)) != len(new):
            raise IndexIntegrityError("同一批次包含重复的新 vector_id")
        if not old and not new:
            return 0
        with self._lock:
            if not self.paths:
                return self._standalone(old, new, matrix)
            with closing(connect_rag(self.paths)) as db:
                db.execute("BEGIN IMMEDIATE")
                current = journal.state(db, self.table)
                if current is None:
                    # Legacy callers may have committed SQL before invoking this API.
                    self.prepare(db)
                    for value in old.union(new):
                        db.execute(
                            "UPDATE flat_manifest_v1 SET revision=revision+1 WHERE kind=?",
                            (self.table,),
                        )
                        db.execute(
                            """INSERT INTO flat_outbox_v1 SELECT kind,?,revision,?
                            FROM flat_manifest_v1 WHERE kind=?""",
                            (value, int(value in old), self.table),
                        )
                    db.execute(
                        "UPDATE flat_manifest_v1 SET space=? WHERE kind=?",
                        (journal.first_space(db, self.table), self.table),
                    )
                for value, vector in zip(new, matrix, strict=True):
                    row = db.execute(
                        f"SELECT vector_blob FROM {self.table} WHERE vector_id=?",
                        (value,),
                    ).fetchone()
                    if not row or row[0] != vector.tobytes():
                        raise IndexIntegrityError("新增向量必须先提交到 SQLite")
                for value in old.difference(new):
                    if db.execute(
                        f"SELECT 1 FROM {self.table} WHERE vector_id=?", (value,)
                    ).fetchone():
                        raise IndexIntegrityError("删除向量必须先提交到 SQLite")
                if current is None:
                    db.execute(
                        f"""UPDATE flat_manifest_v1 SET live=(SELECT COUNT(*) FROM {self.table})
                                WHERE kind=?""",
                        (self.table,),
                    )
                    db.commit()
                    db.execute("BEGIN")
                removed = self._removed(db, old)
                if not self._check(db):
                    raise IndexIntegrityError("主索引失效，需从 SQLite 恢复")
                return removed

    def _removed(self, db, old):
        if not old:
            return 0
        previous = {}
        if self.delta_path.exists():
            try:
                with delta.reader(self.delta_path) as side:
                    for value in old:
                        row = side.execute(
                            "SELECT code IS NOT NULL FROM delta WHERE id=?", (value,)
                        ).fetchone()
                        if row:
                            previous[value] = row[0]
            except sqlite3.DatabaseError:
                # A damaged projection will be regenerated by _check.
                previous.clear()
        for value in old.difference(previous):
            row = db.execute(
                "SELECT was_in_base FROM flat_outbox_v1 WHERE kind=? AND id=?",
                (self.table, value),
            ).fetchone()
            previous[value] = row[0] if row else 0
        return sum(previous.values())

    def _standalone(self, old, new, matrix):
        if self._empty:
            self.rebuild(new, matrix)
            return 0
        affected = old.union(new)
        found = set()
        with self._snapshot() as (side, count, _):
            for ids, _ in self.flat.blocks(1024, ids_only=True):
                found.update(affected.intersection(map(int, ids)))
            if side:
                for value in affected:
                    row = side.execute(
                        "SELECT code IS NULL FROM delta WHERE id=?", (value,)
                    ).fetchone()
                    if row:
                        (found.discard if row[0] else found.add)(value)
                meta = delta.manifest(side)
            else:
                meta = self._metadata(count)
        if found.difference(old).intersection(new):
            raise IndexIntegrityError("FAISS 中已存在 vector_id")
        removed = len(found.intersection(old))
        meta.update(live=count - removed + len(new), revision=meta["revision"] + 1)
        changes = dict.fromkeys(old.intersection(found))
        changes.update((i, v.tobytes()) for i, v in zip(new, matrix, strict=True))
        delta.write(self.delta_path, meta, changes.items(), reset=side is None)
        return removed

    def _metadata(self, count):
        return dict(
            version=1,
            epoch=uuid4().hex,
            dimensions=self.dimensions,
            sha=self._hash(),
            live=count,
            revision=0,
            space=None,
            metric="IP",
            normalization="as_stored",
        )

    def rebuild(self, vector_ids, vectors):
        ids = _validate_vector_ids(vector_ids)
        matrix = _as_float32_matrix(vectors, self.dimensions)
        if len(ids) != len(matrix) or len(set(ids)) != len(ids):
            raise IndexIntegrityError("重建数据 ID 重复或数量不一致")
        with self._lock:
            if self.paths:
                self.compact(force=True)
                return
            stage = FlatFile(
                self.index_path.with_suffix(".build-v1.tmp"), self.dimensions
            )
            stage.start(len(ids))
            stage.append(len(ids), 0, ids, matrix.tobytes())
            stage.count()
            os.replace(stage.path, self.index_path)
            self._empty = False
            if self.delta_path.exists():
                delta.write(self.delta_path, self._metadata(len(ids)), [], reset=True)

    def search(self, vectors, top_k, *, expected_space=None):
        if top_k < 1:
            raise ValueError("top_k 必须大于等于 1")
        matrix = _as_float32_matrix(vectors, self.dimensions)
        results = [[] for _ in matrix]
        if not results:
            return results
        batch = self.options.flat_batch_size if self.options else 512
        budget = self.options.flat_cache_bytes if self.options else 0

        def collect(ids, codes, hidden, key=None):
            index = _block(key, codes, self.dimensions, budget)
            limit = min(top_k + len(hidden), len(ids))
            if not limit or len(hidden) == len(ids):
                return
            scores, labels = index.search(matrix, limit)
            for hits, row, distances in zip(results, labels, scores, strict=True):
                for pos, score in zip(row, distances, strict=True):
                    if pos >= 0 and int(ids[pos]) not in hidden:
                        hits.append((int(ids[pos]), float(score)))
                hits.sort(key=lambda hit: -hit[1])
                del hits[top_k:]

        with self._snapshot(verify_end=True) as (side, count, space):
            if expected_space and space and space != expected_space:
                raise IndexIntegrityError("检索期间向量空间已变化")
            if not count:
                return results
            rev = file_revision(self.index_path)
            for part, (ids, codes) in enumerate(self.flat.blocks(batch)):
                hidden = set()
                if side:
                    params = ",".join("?" for _ in ids)
                    hidden = {
                        r[0]
                        for r in side.execute(
                            f"SELECT id FROM delta WHERE id IN ({params})",
                            tuple(map(int, ids)),
                        )
                    }
                collect(
                    ids,
                    codes,
                    hidden,
                    (rev, self.model, space, self.dimensions, batch, part),
                )
            if side:
                cursor = side.execute(
                    "SELECT id,code FROM delta WHERE code IS NOT NULL ORDER BY id"
                )
                while rows := cursor.fetchmany(batch):
                    collect([r[0] for r in rows], b"".join(r[1] for r in rows), set())
        return results


def _validate_vector_ids(vector_ids: Sequence[int]) -> list[int]:
    ids = list(vector_ids)
    if any(not isinstance(value, (int, np.integer)) or int(value) < 0 for value in ids):
        raise ValueError("vector_id 必须是非负整数")
    return [int(value) for value in ids]


def _as_float32_matrix(
    vectors: Sequence[Sequence[float]] | np.ndarray,
    dimensions: int,
) -> np.ndarray:
    try:
        matrix = np.asarray(vectors, dtype=np.float32)
    except (TypeError, ValueError) as exc:
        raise ValueError("vectors 必须是规则的二维数值数组") from exc
    if matrix.size == 0:
        return np.empty((0, dimensions), dtype=np.float32)
    if matrix.ndim != 2 or matrix.shape[1] != dimensions:
        raise ValueError(f"向量维度错误：期望 (*, {dimensions})，实际 {matrix.shape}")
    if not np.isfinite(matrix).all():
        raise ValueError("向量包含 NaN 或 Infinity")
    return np.ascontiguousarray(matrix)
