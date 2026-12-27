"""单节点投影器。只有已知未发出或已完成的请求可以在原物理代重试。"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import math
import struct
from uuid import uuid4

from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Payload, ProjectionPending, Space, StorageError, Ticket, Vector,
)
from core.storage.qdrant import QdrantIndex

from .common import HeavyContext, Session, check_expected, connection, remaining, revisions
from .rag import HeavyRagRepository, _ACTIVE, _space
from .unit_of_work import _current


@dataclass(frozen=True)
class Route:
    epoch: int
    name: str


def positive(value):
    return type(value) is int and 0 < value < 2**63


def encode(space, vector):
    try:
        space.validate(vector)
        if any(isinstance(x, bool) for x in vector):
            raise ValueError("向量不能含布尔值")
        code = struct.pack(f"<{space.dimensions}f", *vector)
    except (OverflowError, TypeError, struct.error):
        raise ValueError("无效 float32 向量") from None
    if not all(math.isfinite(x) for (x,) in struct.iter_unpack("<f", code)):
        raise ValueError("非有限 float32")
    return code


def payload(data):
    if (not isinstance(data, dict) or not isinstance(data.get("owner"), str)
            or not data["owner"].strip() or not positive(data.get("generation"))
            or "source_id" not in data or (data["source_id"] is not None
                and (not isinstance(data["source_id"], str) or not data["source_id"].strip()))):
        raise StorageError("向量载荷损坏")
    return Payload(owner=data["owner"], generation=data["generation"], source_id=data["source_id"])


def expected(meta):
    return Payload(owner=meta.owner, generation=meta.generation, source_id=meta.source_id)


class RPC:
    """每次操作独占的轻量门面，不更改共享 client 的超时或重试设置。"""

    def __init__(self, client, end):
        self.client, self.end = client, end
        self.sending = False
        self.index = QdrantIndex(self)

    def _call(self, method, *args, **kwargs):
        seconds = remaining(self.end)
        if method not in ("get_collection", "get_collections"):
            kwargs["timeout"] = math.ceil(seconds)
        if method in ("upsert", "delete"):
            self.sending = True
        try:
            result = getattr(self.client, method)(*args, **kwargs)
        except Exception:
            raise ProjectionPending("Qdrant 请求未确认") from None
        remaining(self.end)
        return result

    def get_collection(self, name):
        # get_collection 也可解析别名；只允许真实物理集合。
        if not any(c.name == name for c in self._call("get_collections").collections):
            raise ProjectionPending("Qdrant 物理集合不存在")
        info = self._call("get_collection", name)
        cfg = info.config
        if (cfg.hnsw_config.m != 0 or cfg.params.replication_factor != 1
                or getattr(getattr(cfg.params.vectors, "hnsw_config", None), "m", None) not in (None, 0)):
            raise StorageError("需要单副本、禁用 HNSW 的精确投影")
        return info

    def upsert(self, *args, **kwargs):
        return self._call("upsert", *args, **kwargs)

    def delete(self, *args, **kwargs):
        return self._call("delete", *args, **kwargs)

    def query_points(self, *args, **kwargs):
        return self._call("query_points", *args, **kwargs)

    def retrieve(self, name, ids, **kwargs):
        rows = self._call("retrieve", name, ids, **kwargs)
        wanted = set(ids)
        for row in rows:
            if not positive(row.id) or row.id not in wanted or row.payload is None:
                raise StorageError("Qdrant 读回点不匹配")
            wanted.remove(row.id)
        return rows

    def scroll(self, name, **kwargs):
        return self._call("scroll", name, **kwargs)


_FAMILY = "kind=%s AND space_id=%s AND model=%s AND dimensions=%s"
_KEY = _FAMILY + " AND point_id=%s"
_ATTEMPT = _KEY + " AND epoch=%s AND generation=%s AND attempt=%s AND deleted=%s"
_TICKET = _ATTEMPT + " AND state='claimed'"
_DELAYS = (60, 120, 240, 480, 900)


def family(space):
    return space.table, space.space_id, space.model, space.dimensions


def _key(ticket):
    return (*family(ticket.space), ticket.id)


def _identity(ticket):
    return (*_key(ticket), ticket.epoch, ticket.generation, ticket.attempt, ticket.deleted)


def _delay(ticket, tries):
    seed = repr((*_key(ticket), ticket.epoch, ticket.generation, tries)).encode()
    return _DELAYS[tries - 1] + sha256(seed).digest()[0] % 11


class _Superseded(ProjectionPending):
    """发送前已失效，或已确认完成后发现新版本。"""


class VectorWorker:
    def __init__(self, context: HeavyContext, client):
        self._context = context
        self._client = client

    @contextmanager
    def _tx(self, end, *, write=False, pin=None):
        with connection(self._context, write=write, deadline=end) as db:
            rev = revisions(db)
            check_expected(pin.rev if pin else None, rev)
            if not _current(db, self._context):
                raise StorageError("向量投影需要 PostgreSQL schema v3")
            tx = Session(db, end, write)
            try:
                with tx.streams:
                    yield tx, rev
            finally:
                tx.closed = True

    def _route(self, tx, rev, space, *, lock=False):
        models = self._context.settings.models
        if (space.table not in VECTOR_KEYS or space.store != rev.store or space.model != models.embedding
                or space.dimensions != models.embedding_dimensions):
            raise StorageError("向量 Store 或模型配置不匹配")
        row = tx.one(_ACTIVE + " AND kind=%s" + (" FOR SHARE" if lock else ""),
                     (rev.store, space.table))
        if not row:
            if (tx.one("SELECT 1 FROM vector_space_state WHERE kind=%s LIMIT 1", (space.table,))
                    or tx.one("SELECT 1 FROM vector_outbox WHERE kind=%s LIMIT 1", (space.table,))
                    or tx.one(f"SELECT 1 FROM {space.table} LIMIT 1")):
                raise ProjectionPending("向量空间未激活")
            return None
        if _space(row, rev.store) != space:
            raise ProjectionPending("向量空间已改变")
        return Route(row["epoch"], row["physical_collection"])

    def _rag(self, tx, rev):
        return HeavyRagRepository(tx, rev, self._context.settings, self._context)

    def _claim(self, end, space, ticket=None):
        with self._tx(end, write=True) as (tx, rev):
            params = [rev.store]
            where = ""
            if space:
                if space.store != rev.store:
                    raise StorageError("向量 Store 不匹配")
                where = " AND o.kind=%s AND o.space_id=%s AND o.model=%s AND o.dimensions=%s"
                params.extend(family(space))
            if ticket:
                where += " AND o.point_id=%s AND o.generation=%s AND o.deleted=%s AND s.epoch=%s"
                params.extend((ticket.id, ticket.generation, ticket.deleted, ticket.epoch))
            row = tx.one(f"""
                SELECT s.*,o.point_id,o.generation,o.deleted FROM vector_outbox o
                JOIN vector_space_state s USING(kind,space_id,model,dimensions,metric,normalization)
                WHERE s.store=%s AND s.state='active' AND o.delivered<o.generation {where}
                AND NOT EXISTS (SELECT 1 FROM vector_dispatch d WHERE d.kind=o.kind
                    AND d.space_id=o.space_id AND d.model=o.model AND d.dimensions=o.dimensions
                    AND d.epoch=s.epoch AND d.finished_at IS NULL AND (d.state='blocked'
                        OR (d.point_id=o.point_id AND (d.state='claimed' OR
                            (d.generation=o.generation AND d.next_at>CURRENT_TIMESTAMP)))))
                ORDER BY o.kind,o.space_id,o.model,o.dimensions,o.point_id
                FOR UPDATE OF o SKIP LOCKED LIMIT 1""", tuple(params), write=True)
            if not row:
                return None
            space = _space(row, rev.store)
            route = Route(row["epoch"], row["physical_collection"])
            if self._route(tx, rev, space, lock=True) != route:
                raise ProjectionPending("派发期间物理集合切换")
            if ticket is None:
                ticket = Ticket(space=space, id=row["point_id"], epoch=route.epoch,
                                generation=row["generation"], deleted=row["deleted"], attempt=uuid4().hex)
            # RC 等到 outbox 锁后再读一次，不能沿用候选语句读到的旧 dispatch 快照。
            keys = (*_key(ticket), route.epoch)
            active = tx.all(f"""SELECT generation,deleted,attempt,state,tries,next_at<=CURRENT_TIMESTAMP AS due
                FROM vector_dispatch WHERE {_KEY} AND epoch=%s AND (finished_at IS NULL
                    OR (generation=%s AND (state='done' OR attempt=%s)))
                FOR UPDATE""", (*keys, ticket.generation, ticket.attempt), write=True)
            tries = 0
            reuse = False
            for old in active:
                if old["state"] not in ("pending", "retry"):
                    return None
                if old["generation"] == ticket.generation:
                    if old["deleted"] != ticket.deleted or not old["due"] or old["tries"] >= len(_DELAYS):
                        return None
                    tries = old["tries"]
                    reuse = old["attempt"] == ticket.attempt
            if len(active) > int(reuse):
                tx.run(f"""UPDATE vector_dispatch SET state='cancelled',finished_at=CURRENT_TIMESTAMP
                    WHERE {_KEY} AND epoch=%s AND finished_at IS NULL AND state IN ('pending','retry')
                    AND (generation<>%s OR attempt<>%s)""", (*keys, ticket.generation, ticket.attempt))
            if reuse:
                changed = tx.run(f"""UPDATE vector_dispatch SET state='claimed',tries=tries+1,
                    claimed_at=CURRENT_TIMESTAMP,error=NULL WHERE {_ATTEMPT}
                    AND state IN ('pending','retry') AND next_at<=CURRENT_TIMESTAMP
                    AND tries=%s""", (*_identity(ticket), tries))
            else:
                changed = tx.run("""INSERT INTO vector_dispatch(kind,space_id,model,dimensions,point_id,
                    epoch,generation,attempt,deleted,state,tries,claimed_at)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'claimed',%s,CURRENT_TIMESTAMP)""",
                                 (*_identity(ticket), tries + 1))
            if changed != 1:
                raise ProjectionPending("派发登记失败")
            return ticket, route, tries + 1

    def _prepare(self, ticket, route, end):
        space = ticket.space
        with self._tx(end) as (tx, rev):
            if (self._route(tx, rev, space) != route
                    or not tx.one(f"""SELECT 1 FROM vector_outbox WHERE {_KEY}
                        AND generation=%s AND deleted=%s AND delivered<generation""",
                                  (*_key(ticket), ticket.generation, ticket.deleted))):
                raise _Superseded("未发送的票据已过期")
            if not tx.one(f"SELECT 1 FROM vector_dispatch WHERE {_TICKET}", _identity(ticket)):
                raise ProjectionPending("派发票据无效")
            if tx.one(f"""SELECT 1 FROM vector_dispatch WHERE {_FAMILY}
                    AND epoch=%s AND state='blocked' LIMIT 1""", (*family(space), route.epoch)):
                raise ProjectionPending("空间已冻结")
            return self._authority(tx, rev, ticket)

    def _authority(self, tx, rev, ticket):
        space = ticket.space
        row = tx.one(f"SELECT vector_blob FROM {space.table} WHERE vector_id=%s", (ticket.id,))
        if ticket.deleted:
            if row:
                raise StorageError("墓碑仍有权威向量")
            return None, None
        metas = self._rag(tx, rev).metadata(space, [ticket.id])
        if not row or len(metas) != 1 or metas[0].generation != ticket.generation:
            raise StorageError("权威向量与票据不匹配")
        code = row["vector_blob"]
        if len(code) != space.dimensions * 4:
            raise StorageError("权威向量长度异常")
        return code, payload(asdict(expected(metas[0])))

    @staticmethod
    def _done(tx, ticket):
        return tx.one(f"""SELECT 1 FROM vector_dispatch d JOIN vector_outbox o
            USING(kind,space_id,model,dimensions,point_id,generation,deleted)
            WHERE {_ATTEMPT} AND d.state='done' AND o.delivered>=d.generation""", _identity(ticket))

    def _receipt(self, ticket, end, supplied):
        # 直接调用未领到票不等于已交付。路由、同票回执和权威内容须来自同一 RR 快照。
        with self._tx(end) as (tx, rev):
            route = self._route(tx, rev, ticket.space)
            if not route or route.epoch != ticket.epoch or not self._done(tx, ticket):
                raise ProjectionPending("票据不可派发")
            self._check_supplied(supplied, self._authority(tx, rev, ticket))

    @staticmethod
    def _check_supplied(supplied, authority):
        if supplied is not None and supplied != authority:
            raise ValueError("写入内容与权威向量不匹配")

    def _confirm(self, ticket, route, end):
        with self._tx(end, write=True) as (tx, rev):
            if self._route(tx, rev, ticket.space, lock=True) != route:
                raise _Superseded("确认时物理代已变化")
            if tx.run(f"""UPDATE vector_dispatch SET state='done',finished_at=CURRENT_TIMESTAMP
                    WHERE {_TICKET}""", _identity(ticket)) != 1:
                raise ProjectionPending("确认票据已变化")
            g = ticket.generation
            if tx.run(f"""UPDATE vector_outbox SET delivered=%s WHERE {_KEY}
                    AND generation=%s AND delivered<%s AND deleted=%s""",
                      (g, *_key(ticket), g, g, ticket.deleted)) != 1:
                if tx.one(f"SELECT 1 FROM vector_outbox WHERE {_KEY} AND generation>%s", (*_key(ticket), g)):
                    raise _Superseded("旧回执不能确认更高代")
                raise ProjectionPending("投影水位确认失败")

    def _failure(self, ticket, tries, state, error):
        # 即使调用方预算耗尽也单独限时记录；提交结果未知时绝不覆盖已 done 的票。
        with self._tx(self._context.end(None), write=True) as (tx, rev):
            if rev.store != ticket.space.store:
                raise StorageError("记录派发失败时 Store 已变化")
            if state == "retry" and tries >= len(_DELAYS):
                state = "blocked"
            changed = tx.run(f"""UPDATE vector_dispatch SET state=%s,error=%s,
                    next_at=CURRENT_TIMESTAMP+%s * INTERVAL '1 second',
                    finished_at=CASE WHEN %s THEN CURRENT_TIMESTAMP ELSE NULL END
                    WHERE {_TICKET}""",
                             (state, error, _delay(ticket, tries), state == "cancelled", *_identity(ticket)))
            if changed != 1:
                # COMMIT 应答丢失时，已完成票和水位必须同时可见；调用仍向上报告原错误。
                if not self._done(tx, ticket):
                    raise StorageError("派发失败记录无法确认")

    def _dispatch(self, claim, end, supplied=None):
        ticket, route, tries = claim
        rpc = RPC(self._client, end)
        phase = "prepare"
        try:
            code, data = self._prepare(ticket, route, end)
            self._check_supplied(supplied, (code, data))
            if not ticket.deleted:
                vector = list(struct.unpack(f"<{ticket.space.dimensions}f", code))
                if not all(math.isfinite(x) for x in vector):
                    raise StorageError("权威向量非有限")
            phase = "write"
            if ticket.deleted:
                rpc.index.delete(ticket.space, ticket.id, collection=route.name)
            else:
                rpc.index.upsert(ticket.space, ticket.id, vector, asdict(data), collection=route.name)
            # COMPLETED 已知原请求结束；读回或 PG 确认失败可以安全重放。
            rpc.sending = False
            phase = "readback"
            actual = rpc.index.get(ticket.space, ticket.id, collection=route.name)
            if (payload(actual) if actual is not None else None) != data:
                raise ProjectionPending("投影读回与权威状态不一致")
            phase = "confirm"
            self._confirm(ticket, route, end)
        except _Superseded:
            self._failure(ticket, tries, "cancelled", phase + "_superseded")
            raise
        except Exception as exc:
            state = "blocked" if rpc.sending else "retry"
            self._failure(ticket, tries, state, phase + "_" + type(exc).__name__)
            if isinstance(exc, (StorageError, ValueError)):
                raise
            raise StorageError("向量派发失败") from None

    def _direct(self, ticket, deleted, end, supplied=None):
        if (ticket.deleted is not deleted or not all(positive(x) for x in (
                ticket.id, ticket.epoch, ticket.generation))
                or not isinstance(ticket.attempt, str) or not ticket.attempt.strip()):
            raise ValueError("无效派发票据")
        claim = self._claim(end, ticket.space, ticket)
        if not claim:
            return self._receipt(ticket, end, supplied)
        self._dispatch(claim, end, supplied)

    def upsert(self, ticket: Ticket, vector: Vector, payload: Payload, deadline: float) -> None:
        end = self._context.end(deadline)
        if not isinstance(payload, Payload) or not positive(payload.generation) or payload.generation != ticket.generation:
            raise ValueError("载荷代次不匹配")
        self._direct(ticket, False, end, (encode(ticket.space, vector), payload))

    def delete(self, ticket: Ticket, deadline: float) -> None:
        self._direct(ticket, True, self._context.end(deadline))

    def replay_one(self, deadline: float, space: Space | None = None) -> bool:
        end = self._context.end(deadline)
        claim = self._claim(end, space)
        if not claim:
            return False
        self._dispatch(claim, end)
        return True
