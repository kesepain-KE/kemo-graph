"""Heavy VectorIndex：短快照围住 Qdrant 精确读；只读双向对账。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import contextmanager
import math
import struct

from core.storage.contracts.repository import (
    Counts, Filters, Payload, Pin, ProjectionPending, Report, RevisionChanged, Scored,
    Space, StorageError, Vector,
)

from .common import check_expected
from .vector_worker import RPC, VectorWorker, _FAMILY, encode, expected, family, payload, positive


def _report(checked, errors, cursor=None, warnings=()):
    return Report(ok=not errors and not warnings, counts=Counts(values={"checked": checked}),
                  errors=tuple(errors), warnings=warnings, next=cursor)


def _scored(hit):
    if (not positive(hit["id"]) or type(hit["score"]) not in (int, float)
            or not math.isfinite(hit["score"])):
        raise StorageError("Qdrant 命中 ID 或得分异常")
    return Scored(id=hit["id"], score=hit["score"], payload=payload(hit["payload"]))


class HeavyVectorIndex(VectorWorker):
    """由组合根传入 HeavyContext 与有超时的同步 QdrantClient，二者均由调用方关闭。"""

    def _fence(self, tx, rev, space, pin=None):
        route = self._route(tx, rev, space)
        if pin is not None:
            epoch = pin.projections.get(space.table, 0)
            if type(epoch) is not int or epoch != (route.epoch if route else 0):
                raise ProjectionPending("投影物理代已变化")
        if route:
            keys = family(space)
            state = tx.one(f"""SELECT
                EXISTS (SELECT 1 FROM vector_outbox WHERE {_FAMILY} AND delivered<generation) AS queued,
                EXISTS (SELECT 1 FROM vector_dispatch WHERE {_FAMILY}
                    AND epoch=%s AND finished_at IS NULL) AS outstanding""", (*keys, *keys, route.epoch))
            if state["queued"] or state["outstanding"]:
                raise ProjectionPending("向量投影尚未确认或已冻结")
        return route

    @contextmanager
    def _read(self, space, pin, rpc, previous=None):
        with self._tx(rpc.end, pin=pin) as (tx, rev):
            route = self._fence(tx, rev, space, pin)
            if previous is not None and previous != route:
                raise ProjectionPending("读取期间物理集合切换")
            live = bool(route and tx.one(f"SELECT 1 FROM {space.table} LIMIT 1"))
        if route:
            rpc.index.ensure(space, collection=route.name)
            points, _ = rpc.scroll(route.name, limit=1, with_payload=False, with_vectors=False)
        with self._tx(rpc.end, pin=pin) as (tx, rev):
            if route != self._fence(tx, rev, space, pin):
                raise ProjectionPending("读取期间物理集合切换")
            if route and bool(points) != live:
                raise ProjectionPending("投影与权威空间空状态不一致")
            yield route, tx, rev

    def ready(self, space: Space, pin: Pin, deadline: float) -> None:
        rpc = RPC(self._client, self._context.end(deadline))
        with self._read(space, pin, rpc):
            pass

    def get(self, space: Space, id: int, pin: Pin, deadline: float) -> Payload | None:
        if not positive(id):
            raise ValueError("无效向量 ID")
        rpc = RPC(self._client, self._context.end(deadline))
        with self._read(space, pin, rpc) as (route, _, _):
            if not route:
                return None
        point = rpc.index.get(space, id, collection=route.name)
        with self._read(space, pin, rpc, route) as (_, tx, rev):
            metas = self._rag(tx, rev).metadata(space, [id])
            result = payload(point) if point is not None else None
            if result != (expected(metas[0]) if metas else None):
                raise ProjectionPending("投影点与权威向量不符")
            return result

    def search(
        self, space: Space, queries: Sequence[Vector], limit: int, filters: Filters, pin: Pin,
        deadline: float,
    ) -> Sequence[Sequence[Scored]]:
        rpc = RPC(self._client, self._context.end(deadline))
        if not positive(limit):
            raise ValueError("limit 必须为正整数")
        if not isinstance(filters, Mapping) or any(
                k not in ("owner", "source_id") or type(v) not in (str, int, bool)
                for k, v in filters.items()):
            raise ValueError("仅支持 owner、source_id 标量等值过滤")
        filters = dict(filters)
        if not queries:
            return ()
        vectors = [list(struct.unpack(f"<{space.dimensions}f", encode(space, q))) for q in queries]
        with self._read(space, pin, rpc) as (route, _, _):
            if not route:
                return tuple(() for _ in vectors)
        hits = [rpc.index.search(space, q, limit, filters, collection=route.name) for q in vectors]
        with self._read(space, pin, rpc, route) as (_, tx, rev):
            groups = tuple(tuple(_scored(h) for h in group) for group in hits)
            ids = tuple(dict.fromkeys(p.id for group in groups for p in group))
            metas = {m.id: expected(m) for m in self._rag(tx, rev).metadata(space, ids)}
            for group in groups:
                if len(group) > limit or len({p.id for p in group}) != len(group):
                    raise StorageError("投影命中重复或超限")
                for p in group:
                    if (p.payload != metas.get(p.id)
                            or any(getattr(p.payload, k) != v for k, v in filters.items())):
                        raise ProjectionPending("投影命中与权威元数据不符")
            # 仅在无过滤且未达到 limit 时探测第 n+1 个活点，不做全表 count。
            shortest = min(map(len, groups))
            if not filters and shortest < limit and tx.one(
                    f"SELECT 1 FROM {space.table} LIMIT 1 OFFSET %s", (shortest,)):
                raise ProjectionPending("精确投影漏点")
            return groups

    def _page(self, space, after, limit, end, anchor=None):
        with self._tx(end) as (tx, rev):
            route = self._fence(tx, rev, space)
            if anchor is not None and anchor != (rev, route):
                raise ProjectionPending("跨页期间投影变化")
            rag = self._rag(tx, rev)
            blobs = {b.vector_id: b.vector_blob for b in rag.vector_page(space, after, limit + 1)}
            metas = {m.id: expected(m) for m in rag.metadata(space, tuple(blobs))}
        if not route:
            return _report(0, ()), (rev, route)

        rpc = RPC(self._client, end)
        rpc.index.ensure(space, collection=route.name)
        rows, more = rpc.scroll(route.name, offset=after + 1 if after else None, limit=limit + 1,
                                with_payload=False, with_vectors=False)
        ids = [row.id for row in rows]
        if (any(not positive(i) or i <= after for i in ids) or ids != sorted(set(ids))
                or (more is not None and len(ids) < limit + 1)):
            raise StorageError("投影游标或 ID 异常")
        # 两边共用最后一个已核验 ID，不能用稀疏 BLOB 页的末端跳过多余点。
        union = sorted(blobs.keys() | set(ids))
        page = union[:limit]
        cursor = str(page[-1]) if len(union) > limit else None
        wanted = [i for i in page if i in blobs]
        points = {p.id: p for p in rpc.retrieve(route.name, wanted, with_payload=True,
                                                with_vectors=True)} if wanted else {}
        errors = []
        projected = set(ids)
        for i in page:
            if i not in blobs:
                errors.append(f"extra:{i}")
            elif i not in points or i not in projected:
                errors.append(f"missing:{i}")
            else:
                try:
                    match = (payload(points[i].payload) == metas.get(i)
                             and encode(space, points[i].vector) == blobs[i])
                except (StorageError, ValueError):
                    match = False
                if not match:
                    errors.append(f"mismatch:{i}")
        rpc.index.ensure(space, collection=route.name)
        with self._tx(end) as (tx, current):
            check_expected(rev, current)
            if route != self._fence(tx, current, space):
                raise ProjectionPending("对账期间物理集合切换")
        return _report(len(page), errors, cursor), (rev, route)

    def _audit(self, space, after, limit, batches, warnings=()):
        checked, errors, anchor = 0, [], None
        cursor = None
        end = self._context.end(None)
        for _ in range(batches):
            try:
                page, anchor = self._page(space, after, limit, end, anchor)
            except (ProjectionPending, RevisionChanged):
                errors.append("projection_pending")
                break
            except StorageError:
                errors.append("projection_integrity_error")
                break
            checked += page.counts.values["checked"]
            errors.extend(page.errors)
            cursor = page.next
            if cursor is None:
                break
            after = int(cursor)
        return _report(checked, errors, cursor, warnings)

    def reconcile(self, space: Space, after: int, limit: int) -> Report:
        if type(after) is not int or not 0 <= after < 2**63 or not positive(limit):
            raise ValueError("对账游标或批量无效")
        return self._audit(space, after, limit, 1)

    def compact(self, space: Space, force: bool = False, max_batches: int | None = None) -> Report:
        if type(force) is not bool or (max_batches is not None and not positive(max_batches)):
            raise ValueError("无效核验选项")
        return self._audit(space, 0, 400, max_batches or 1, ("qdrant_exact_no_compaction",))
