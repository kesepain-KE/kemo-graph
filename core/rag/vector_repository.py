"""Lite 精确内积端口。读取不调用 ensure；只有 worker 可以发布 Flat 投影。"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import sqlite3

import numpy as np

from core.settings import AppConfig
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Counts, Filters, Payload, Pin, ProjectionPending, Report, Scored, Space,
    StorageError, Ticket, Vector,
)
from core.storage.lite_repository import LiteRagUnitOfWork
from core.storage.lite_repository.revision import connection, probe_revisions, remaining
from core.storage.lite_repository.unit_of_work import _locked

from . import flat_delta as delta, vector_journal as journal
from .errors import IndexIntegrityError
from .flat_file import digest
from .index import FaissIndexManager, _as_float32_matrix, _block


def _payload(meta):
    return Payload(owner=meta.owner, generation=meta.generation, source_id=meta.source_id)


def _report(counts, errors=(), warnings=(), next=None):
    return Report(ok=not errors and not warnings, counts=Counts(values=counts),
                  warnings=warnings, errors=errors, next=next)


@contextmanager
def _guard():
    try:
        yield
    except (IndexIntegrityError, sqlite3.Error, OSError) as exc:
        raise ProjectionPending("向量版本变化或投影待恢复") from exc


class LiteVectorReader:
    def __init__(self, settings: AppConfig, root: Path, read_only: bool = False):
        self._unit = LiteRagUnitOfWork(settings, root, read_only)
        self._paths = self._unit._paths
        self._settings = settings
        self._batch = settings.vector_search.flat_batch_size

    def _manager(self, table):
        if table not in VECTOR_KEYS:
            raise ValueError("未知向量表")
        name = next(name for name, kind in journal.TABLES.items() if kind == table)
        return FaissIndexManager(self._paths.vector_index_dir / name, self._settings.models.embedding_dimensions,
                                 paths=self._paths, settings=self._settings, autoload=False)

    def _verify_base(self, manager, db, space, live, end, *, adopting=False):
        # 旧 IDMap2 不保证有序。不能使用 verify_base(ordered=False) 的 TEMP 表写入 Portable。
        if manager.flat.count() != live:
            raise ProjectionPending("旧主索引数量不符")
        seen = set()
        for ids, codes in manager.flat.blocks(self._batch):
            remaining(end)
            for pos, value in enumerate(map(int, ids)):
                if value in seen:
                    raise ProjectionPending("旧主索引 ID 重复")
                seen.add(value)
                if adopting:
                    row = db.execute("SELECT was_in_base FROM flat_outbox_v1 WHERE kind=? AND id=?",
                                     (space.table, value)).fetchone()
                    if row and row[0]:
                        continue
                row = db.execute(f"SELECT * FROM {space.table} WHERE vector_id=?", (value,)).fetchone()
                start = pos * manager.flat.stride
                if not row or journal.validate(row, space.model, space.dimensions, space.space_id) != (
                        codes[start:start + manager.flat.stride]):
                    raise ProjectionPending("旧主索引与权威向量不符")

    @contextmanager
    def _view(self, manager, space, pin, end):
        with self._unit.rag_snapshot(expected=pin.rev, at=pin.at, deadline=end) as snap:
            table = space.table
            rag = snap.rag
            current = rag._check_space(space)
            if pin.projections.get(table, 0) != snap.pin.projections.get(table, 0):
                raise ProjectionPending("投影代次已变化")
            db = rag._tx.db
            live = rag._tx.one(f"SELECT COUNT(*) FROM {table}")[0]
            if current is None:
                if manager.delta_path.exists() or (live and not manager.index_path.is_file()):
                    raise ProjectionPending("旧主索引缺失或存在无主增量")
                if manager.index_path.exists():
                    self._verify_base(manager, db, space, live, end)
                yield rag, None, live, None
                return
            if (current["live"] != live or not current["sha"] or manager.flat.count() != current["base"]
                    or manager._hash() != current["sha"] or not manager.delta_path.is_file()):
                raise ProjectionPending("主索引或增量未就绪")
            meta = delta.projection(current)
            with ExitStack() as stack:
                try:
                    side = stack.enter_context(connection(manager.delta_path, end, portable=True))
                    side.row_factory = None
                    actual = delta.manifest(side)
                except (KeyError, ValueError, TypeError, StorageError) as exc:
                    raise ProjectionPending("增量文件异常") from exc
                if actual != meta or not delta.matches(db, side, meta):
                    raise ProjectionPending("增量与权威日志不符")
                diff = db.execute(f"""
                    SELECT coalesce(sum((v.vector_id IS NOT NULL)-o.was_in_base),0)
                    FROM flat_outbox_v1 o LEFT JOIN {table} v ON v.vector_id=o.id WHERE o.kind=?
                """, (table,)).fetchone()[0]
                if current["base"] + diff != live:
                    raise ProjectionPending("投影活点数量不符")
                yield rag, side, live, meta

    @contextmanager
    def _read(self, space, pin, deadline):
        end = self._unit._deadline(deadline)
        manager = self._manager(space.table)
        with _guard(), _locked(self._paths.vector_index_dir, end):
            with self._view(manager, space, pin, end) as (rag, side, live, meta):
                yield manager, rag, side, live, end
            # 必须重新锚定；在老事务中二次读看不到算分期间的并发提交。
            with self._view(manager, space, pin, end) as (_, _, count, actual):
                if actual != meta or count != live:
                    raise ProjectionPending("检索期间向量清单变化")
            remaining(end)

    def ready(self, space: Space, pin: Pin, deadline: float) -> None:
        with self._read(space, pin, deadline):
            pass

    def _blocks(self, manager, side, end, *, ids_only=False):
        if manager.index_path.exists():
            for ids, codes in manager.flat.blocks(self._batch, ids_only=ids_only):
                remaining(end)
                keys = tuple(map(int, ids))
                hidden = set()
                if side:
                    marks = ",".join("?" for _ in keys)
                    hidden = {row[0] for row in side.execute(f"SELECT id FROM delta WHERE id IN ({marks})", keys)}
                yield keys, codes, hidden
        if side:
            columns = "id" if ids_only else "id,code"
            cur = side.execute(f"SELECT {columns} FROM delta WHERE code IS NOT NULL ORDER BY id")
            while rows := cur.fetchmany(self._batch):
                remaining(end)
                yield tuple(r[0] for r in rows), None if ids_only else b"".join(r[1] for r in rows), set()

    def get(self, space: Space, id: int, pin: Pin, deadline: float) -> Payload | None:
        with self._read(space, pin, deadline) as (manager, rag, side, _, end):
            rows = rag.metadata(space, [id])
            present = any(id in ids and id not in hidden
                          for ids, _, hidden in self._blocks(manager, side, end, ids_only=True))
            if bool(rows) != present:
                raise ProjectionPending("向量 ID 与权威记录不符")
            return _payload(rows[0]) if rows else None

    def search(
        self, space: Space, queries: Sequence[Vector], limit: int, filters: Filters, pin: Pin,
        deadline: float,
    ) -> Sequence[Sequence[Scored]]:
        types = {"source_id": str, "owner": str, "generation": int}
        if any(key not in types or type(value) is not types[key] for key, value in filters.items()):
            raise ValueError("只支持 owner、source_id 和 generation 的标量等值过滤")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 必须为正整数")
        matrix = _as_float32_matrix(queries, space.dimensions)
        if len(matrix) != len(queries):
            raise ValueError("查询向量维度错误")
        results = [[] for _ in matrix]
        with self._read(space, pin, deadline) as (manager, rag, side, live, end):
            if not results or not live:
                return results
            total = 0
            for ids, codes, hidden in self._blocks(manager, side, end):
                allowed = set(ids).difference(hidden)
                total += len(allowed)
                if filters:
                    rows = rag.metadata(space, tuple(allowed))
                    if len(rows) != len(allowed):
                        raise ProjectionPending("投影点缺少权威记录")
                    allowed = {m.id for m in rows if all(getattr(m, k) == v for k, v in filters.items())}
                if not allowed:
                    continue
                if len(allowed) != len(ids):
                    positions = [i for i, point in enumerate(ids) if point in allowed]
                    ids = [ids[i] for i in positions]
                    codes = np.frombuffer(codes, "<f4").reshape(-1, space.dimensions)[positions].tobytes()
                index = _block(None, codes, space.dimensions, manager.options.flat_cache_bytes)
                scores, labels = index.search(matrix, min(limit, len(ids)))
                for hits, indices, values in zip(results, labels, scores, strict=True):
                    hits.extend((ids[i], float(score)) for i, score in zip(indices, values, strict=True) if i >= 0)
                    hits.sort(key=lambda pair: (-pair[1], pair[0]))
                    del hits[limit:]
            if total != live or (not filters and any(len(h) < min(limit, live) for h in results)):
                raise ProjectionPending("投影点数量不完整")
            points = tuple(dict.fromkeys(i for row in results for i, _ in row))
            payloads = {m.id: _payload(m) for m in rag.metadata(space, points)}
            if len(payloads) != len(points):
                raise ProjectionPending("命中点缺少权威记录")
            return [[Scored(id=i, score=score, payload=payloads[i]) for i, score in row] for row in results]


class LiteVectorIndex(LiteVectorReader):
    """一个 Lite 重放单元是一个空间的合并日志，水位与全部变更在同一侧车事务提交。"""

    @contextmanager
    def _worker(self, deadline=None):
        self._unit._require_write()
        end = self._unit._deadline(deadline)
        with _locked(self._paths.data_dir, end), _locked(self._paths.vector_index_dir, end):
            yield end

    def _bootstrap(self, manager, db, space, current, end):
        # 首次投递只发布空基座，或接管已逐点核过的旧主文件；不因增删触发全量重建。
        path = manager.index_path
        if current["sha"]:
            if not path.exists() or manager._hash() != current["sha"]:
                previous = path.with_suffix(".previous-v1.faiss")
                if not previous.exists() or digest(previous) != current["sha"]:
                    raise ProjectionPending("主文件损坏，需显式 compact")
                os.replace(previous, path)
            return current
        if not path.exists() and not current["base"]:
            FaissIndexManager(path, space.dimensions, autoload=False).create(persist=True)
        self._verify_base(manager, db, space, current["base"], end, adopting=True)
        db.execute("UPDATE flat_manifest_v1 SET sha=? WHERE kind=?", (manager._hash(), space.table))
        return journal.state(db, space.table)

    def _replay(self, space, end, ticket=None, code=None, payload=None):
        manager = self._manager(space.table)
        rev = probe_revisions(self._paths, end)
        if (space.store != rev.store or space.model != manager.model or space.dimensions != manager.dimensions):
            raise ValueError("向量 Store、模型或维度不匹配")
        with connection(self._paths.rag_db, end, write=True) as db:
            current = journal.state(db, space.table)
            if current is None:
                if ticket:
                    raise ValueError("票据没有已提交日志")
                row = db.execute(f"SELECT vector_space_id,model_name,dimensions FROM {space.table} LIMIT 1").fetchone()
                if row and tuple(row) != (space.space_id, space.model, space.dimensions):
                    raise ValueError("向量空间不匹配")
                return False
            if (current["space"] not in (None, space.space_id) or current["model"] != space.model
                    or current["dimensions"] != space.dimensions or current["version"] != journal.VERSION):
                raise ValueError("向量清单与空间不匹配")
            if ticket:
                # epoch + 该点最后一次 outbox revision 是 Lite 的稳定票号。
                row = db.execute("SELECT revision FROM flat_outbox_v1 WHERE kind=? AND id=?",
                                 (space.table, ticket.id)).fetchone()
                if (not row or row[0] != ticket.generation or int(current["epoch"], 16) != ticket.epoch
                        or not ticket.attempt):
                    raise ValueError("向量票据失效")
                item = db.execute(f"SELECT * FROM {space.table} WHERE vector_id=?", (ticket.id,)).fetchone()
                if ticket.deleted != (item is None):
                    raise ValueError("票据操作与已提交状态不符")
                if item:
                    generation = db.execute("SELECT vector FROM kg_revision WHERE id=1").fetchone()[0]
                    expected = Payload(owner=item[VECTOR_KEYS[space.table]], generation=generation,
                                       source_id=item["source_id"] if space.table == "embeddings" else None)
                    if expected != payload or code != item["vector_blob"]:
                        raise ValueError("投递内容与权威记录不符")
            if manager.delta_path.exists() and current["sha"] and manager.index_path.exists():
                try:
                    with delta.reader(manager.delta_path) as side:
                        meta = delta.manifest(side)
                        if (meta == delta.projection(current) and manager._hash() == current["sha"]
                                and delta.matches(db, side, meta)):
                            return False
                except (sqlite3.Error, IndexIntegrityError, KeyError, ValueError, TypeError):
                    pass
            self._bootstrap(manager, db, space, current, end)
            remaining(end)
            db.commit()

        # 投影只能读取已经提交的日志，不能看到前一事务未提交的主文件摘要。
        with connection(self._paths.rag_db, end) as db:
            if not manager._check(db):
                raise ProjectionPending("无法重放向量日志")
            remaining(end)
        return True

    def upsert(self, ticket: Ticket, vector: Vector, payload: Payload, deadline: float) -> None:
        with self._worker(deadline) as end:
            if ticket.deleted:
                raise ValueError("不能用删除票据投递向量")
            ticket.space.validate(vector)
            code = _as_float32_matrix([vector], ticket.space.dimensions).astype("<f4").tobytes()
            self._replay(ticket.space, end, ticket, code, payload)

    def delete(self, ticket: Ticket, deadline: float) -> None:
        with self._worker(deadline) as end:
            if not ticket.deleted:
                raise ValueError("需要删除票据")
            self._replay(ticket.space, end, ticket)

    def replay_one(self, deadline: float, space: Space | None = None) -> bool:
        with self._worker(deadline) as end:
            if space is not None:
                return self._replay(space, end)
            with self._unit.rag_snapshot(deadline=end) as snap:
                spaces = snap.rag.spaces()
            return any(self._replay(state.space, end) for state in spaces)

    def reconcile(self, space: Space, after: int, limit: int) -> Report:
        if after < 0 or limit < 1:
            raise ValueError("对账游标或批量无效")
        with self._worker() as end:
            with self._unit.rag_snapshot(deadline=end) as snap:
                pin = snap.pin
                rows = snap.rag.vector_page(space, after, limit + 1)
            expected = {row.vector_id: row.vector_blob for row in rows[:limit]}
            last = rows[limit - 1].vector_id if len(rows) > limit else None
            errors = []
            checked = 0
            try:
                with self._read(space, pin, end) as (manager, _, side, _, _):
                    for ids, codes, hidden in self._blocks(manager, side, end):
                        stride = manager.flat.stride
                        for pos, point in enumerate(ids):
                            if point in hidden or point <= after or (last is not None and point > last):
                                continue
                            checked += 1
                            if expected.pop(point, None) != codes[pos * stride:(pos + 1) * stride]:
                                errors.append(f"mismatch:{point}")
            except ProjectionPending:
                return _report({"checked": checked}, errors=("projection_pending",))
            errors.extend(f"missing:{point}" for point in expected)
            return _report({"checked": checked}, errors=tuple(errors), next=str(last) if last else None)

    def compact(self, space: Space, force: bool = False, max_batches: int | None = None) -> Report:
        with self._worker() as end:
            manager = self._manager(space.table)
            with self._unit.rag_snapshot(deadline=end) as snap:
                current = snap.rag._check_space(space)
            # 未发布的初始基座走显式、有预算的 merge，不让 ensure 忽略 max_batches。
            cold = not manager.index_path.exists() or (current is not None and not current["sha"])
            count = manager.compact(force=force or cold, max_batches=max_batches)
            if count is None:
                return _report({"completed": 0}, warnings=("suspended",))
            if not count:
                with connection(self._paths.rag_db, end, write=True) as db:
                    if journal.state(db, space.table) is not None:
                        db.execute("UPDATE flat_manifest_v1 SET space=? WHERE kind=? AND live=0",
                                   (space.space_id, space.table))
                        db.commit()
                self._replay(space, end)
            with self._unit.rag_snapshot(deadline=end) as snap:
                pin = snap.pin
            self.ready(space, pin, end)
            return _report({"live": count})
