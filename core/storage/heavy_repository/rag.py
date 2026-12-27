"""Heavy RAG：PG 权威切片、证据与 BLOB；投影投递不属于仓储事务。"""
from __future__ import annotations

from collections.abc import Iterator, Mapping as Map, Sequence
from contextlib import ExitStack, closing
from dataclasses import fields
from hashlib import sha256
from heapq import merge
from itertools import groupby, product
from core.common.batching import batched
import math
from operator import itemgetter
import re
import string
import struct
from uuid import uuid4

from core.common.time import now_iso
from core.settings import AppConfig
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Blob, Boost, Boundary, Chunk, ChunkBlob, CommunityBlob, Counts, Delta, Embedding,
    EntityBlob, EvidenceFilter, Hit, Ids, Link, Meta, Pin, Points, ProjectionPending,
    RevisionChanged, Space, SpaceState, StorageError, Table,
)

from .common import HeavyContext, Session, connection, driver_errors, revisions

_BLOBS = dict(zip(VECTOR_KEYS, (ChunkBlob, EntityBlob, CommunityBlob), strict=True))
LEXICAL_ENGINE = "postgresql-literal"
_FOLD = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
_READY = """s.exists_status='active' AND s.rag_status='ready'
            AND s.rag_hash<>'' AND s.rag_hash=s.content_hash"""
_DIRECT = """cn.evidence_type='direct' AND cn.weight=1.0
    AND cn.char_start>=0 AND cn.char_end>cn.char_start AND cn.evidence_text<>''
    AND char_length(cn.evidence_text)=cn.char_end-cn.char_start"""
# 未纳入时序的节点保留旧资格；已纳入的节点必须仍有同源同版本绑定。
_SCOPE = """(NOT EXISTS (SELECT 1 FROM fact_versions f
                         WHERE f.kind='node' AND f.subject_id=cn.node_id)
    OR EXISTS (SELECT 1 FROM fact_versions f JOIN node_sources b
                 ON b.node_id=f.subject_id AND b.source_id=f.source_id AND b.content_hash=f.content_hash
               WHERE f.kind='node' AND f.subject_id=cn.node_id AND f.source_id=c.source_id
                 AND f.content_hash=c.content_hash AND f.status='current'
                 AND (f.valid_from IS NULL OR f.valid_from<=clock.at_time)
                 AND (f.valid_until IS NULL OR clock.at_time<f.valid_until)))"""
# PG v3 没有 Lite 的 document_nodes 视图，其定义直接来自 node_sources。
_DOCUMENTS = f"""SELECT c.chunk_id,0.1 FROM node_sources cn
    JOIN wanted w ON w.id=cn.node_id
    JOIN chunks c ON c.source_id=cn.source_id AND c.content_hash=cn.content_hash
    JOIN sources s ON s.source_id=c.source_id AND s.content_hash=c.content_hash
    CROSS JOIN clock WHERE {_READY} AND {_SCOPE}"""


def _columns(model, prefix=""):
    return ",".join(prefix + f.name for f in fields(model))


def _marks(values):
    return ",".join("%s" for _ in values)


def _batches(ids, size=400):
    return batched(dict.fromkeys(ids), min(400, size))


def _batch(size):
    if type(size) is not int or size < 1:
        raise ValueError("batch 必须是正整数")


def _key(table):
    if table not in VECTOR_KEYS:
        raise ValueError("未知向量表")
    return VECTOR_KEYS[table]


def _space(row, store):
    try:
        space = Space(row["store"], row["kind"], row["space_id"], row["model"],
                      row["dimensions"], row["metric"], row["normalization"])
    except ValueError:
        raise StorageError("向量空间登记无效") from None
    physical = row["physical_collection"]
    epoch = row["epoch"]
    if (space.store != store or epoch < 1 or not isinstance(physical, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}", physical)):
        raise StorageError("向量空间 Store、物理集合或代次不匹配")
    if epoch == 1 and physical != space.collection:
        raise StorageError("初始向量空间物理集合不匹配")
    if epoch > 1 and physical == space.collection:
        raise StorageError("向量空间 Store、物理集合或代次不匹配")
    return space


_ACTIVE = """SELECT store,kind,space_id,model,dimensions,metric,normalization,
                    physical_collection,epoch
             FROM vector_space_state WHERE store=%s AND state='active'"""


def projection_epochs(tx: Session, store: str | None = None) -> dict[str, int]:
    if store is None:
        store = tx.one("SELECT store FROM kg_revision WHERE singleton")["store"]
    epochs = {_space(r, store).table: r["epoch"] for r in tx.all(_ACTIVE, (store,))}
    for table in VECTOR_KEYS:
        if table not in epochs and tx.one(f"SELECT 1 FROM {table} LIMIT 1"):
            raise ProjectionPending("权威向量没有对应活动空间")
    return epochs


def _outbox_join(table):
    _key(table)
    return f"""LEFT JOIN vector_outbox o ON o.kind='{table}' AND o.point_id=v.vector_id
              AND o.space_id=v.vector_space_id AND o.model=v.model_name AND o.dimensions=v.dimensions
              AND o.metric='Dot' AND o.normalization='none' AND NOT o.deleted"""


def _verify_point(row, space):
    if (row["vector_space_id"], row["model_name"], row["dimensions"]) != (
            space.space_id, space.model, space.dimensions):
        raise StorageError("存在混合向量空间")
    if not row["generation"] or row["generation"] < 1:
        raise StorageError("权威向量缺失有效 outbox 记录")


class _Stream(Iterator):
    def __init__(self, tx, rows):
        self._tx, self._rows = tx, rows
        tx.streams.callback(rows.close)

    def __next__(self):
        self._tx.check()
        return next(self._rows)

    def close(self):
        self._rows.close()


def _wanted(nodes):
    values = ",".join("(%s)" for _ in nodes)
    return f"WITH wanted(id) AS (VALUES {values}), clock(at_time) AS (VALUES (%s))"


def _wanted_array():
    return "WITH wanted(id) AS (SELECT unnest(%s::text[])), clock(at_time) AS (VALUES (%s))"


def _timestamp(field):
    # 原始字段为 TEXT。禁用 PG 的本地时区推断、特殊日期及 24:00 进位。
    # 小数部分截到微秒，不能由 PG 四舍五入跨过半开时间窗的端点。
    pattern = (r"^[0-9]{4}-?[0-9]{2}-?[0-9]{2}[Tt ]([01][0-9]|2[0-3])"
               r"(:?[0-5][0-9](:?[0-5][0-9])?)?([.,][0-9]+)?(Z|[+-][0-9]{2}(:?[0-9]{2})?)$")
    value = f"regexp_replace(replace({field},',','.'),'([.][0-9]{{6}})[0-9]+', '\\1')"
    return f"""CASE WHEN {field} ~ '{pattern}' AND pg_input_is_valid({value},'timestamptz')
                    THEN CAST({value} AS timestamptz) END"""


class HeavyRagRepository:
    def __init__(self, tx: Session, pin: Pin, settings: AppConfig | None = None,
                 context: HeavyContext | None = None):
        if not hasattr(pin, "rev"):
            pin = Pin(rev=pin, at=now_iso(), boundary=Boundary(), projections={})
        self._tx, self._pin = tx, pin
        self._models = settings.models if settings else None
        self._context = context
        self._reader = None

    def _domain(self, *domains):
        # 所有 Heavy 域共享同一 schema。写事务已持有 advisory 与 revision 行锁，
        # 当前 revision 的 domain 数值变化只能来自本事务，必须允许读己之写；
        # 读快照则严格保持入口 pin 的 domain 版本。
        if self._context is None:
            return self._tx
        rev = revisions(self._tx.db)
        if rev.store != self._pin.rev.store:
            raise RevisionChanged(self._pin.rev, rev)
        if not self._tx.writable and any(
                getattr(rev, d) != getattr(self._pin.rev, d) for d in domains):
            raise RevisionChanged(self._pin.rev, rev)
        return self._tx

    def _stream_rows(self, sql, params, batch):
        # psycopg 的普通 cursor.fetchmany 仍会在客户端缓存完整结果。
        with driver_errors(), self._tx.db.cursor(name="rag_" + uuid4().hex) as cur:
            cur.execute(sql, params)
            while True:
                self._tx.check()
                rows = cur.fetchmany(min(batch, 400))
                if not rows:
                    return
                yield from rows

    def chunks(self, ids: Ids) -> Sequence[Chunk]:
        self._tx.check()
        result = []
        for keys in _batches(ids):
            rows = self._tx.all(f"SELECT {_columns(Chunk)} FROM chunks WHERE chunk_id IN ({_marks(keys)})", keys)
            found = {r["chunk_id"]: Chunk(**r) for r in rows}
            result.extend(found[k] for k in keys if k in found)
        return result

    def _chunks(self, sql, params, batch):
        for row in self._stream_rows(sql, params, batch):
            yield Chunk(**row)

    def by_source(self, source: str, hash: str | None = None, batch: int = 400) -> Iterator[Chunk]:
        self._tx.check()
        _batch(batch)
        where, params = ("source_id=%s", (source,)) if hash is None else (
            "source_id=%s AND content_hash=%s", (source, hash))
        sql = f"SELECT {_columns(Chunk)} FROM chunks WHERE {where} ORDER BY chunk_index NULLS FIRST,chunk_id"
        return _Stream(self._tx, self._chunks(sql, params, batch))

    def children(self, parents: Ids, batch: int = 400) -> Iterator[Chunk]:
        self._tx.check()
        _batch(batch)

        def rows():
            for keys in _batches(parents, batch):
                values = ",".join(f"(%s,{i})" for i in range(len(keys)))
                sql = f"""WITH wanted(id,pos) AS (VALUES {values})
                    SELECT {_columns(Chunk)} FROM wanted JOIN chunks ON parent_chunk_id=wanted.id
                    ORDER BY pos,chunk_index NULLS FIRST,chunk_id"""
                yield from self._chunks(sql, keys, batch)
        return _Stream(self._tx, rows())

    def links(self, chunks: Ids, nodes: Ids | None = None) -> Sequence[Link]:
        self._tx.check()
        found = []
        for keys in _batches(chunks):
            for subset in (_batches(nodes) if nodes else [()]):
                where = f"chunk_id IN ({_marks(keys)})"
                if subset:
                    where += f" AND node_id IN ({_marks(subset)})"
                rows = self._tx.all(f"SELECT {_columns(Link)} FROM chunk_nodes WHERE {where}", keys + subset)
                found.extend(Link(**r) for r in rows)
        return sorted(found, key=lambda r: (r.chunk_id, r.node_id))

    def anchors(self, chunks: Ids, nodes: Ids) -> Map[str, float]:
        self._tx.check()
        hits = {}
        if not chunks or not nodes:
            return hits
        self._domain("graph")
        wanted = f"cn.node_id IN (SELECT id FROM wanted) AND {_DIRECT} AND {_SCOPE}"
        for keys in _batches(chunks, 200):
            for subset in _batches(nodes, 200):
                sql = f"""{_wanted(subset)}
                    SELECT c.chunk_id, CASE WHEN EXISTS (
                        SELECT 1 FROM chunk_nodes cn WHERE cn.chunk_id=c.chunk_id AND {wanted}
                    ) THEN 1.0 WHEN c.section_id IS NOT NULL AND EXISTS (
                        SELECT 1 FROM chunks peer JOIN chunk_nodes cn ON cn.chunk_id=peer.chunk_id
                        WHERE peer.source_id=c.source_id AND peer.content_hash=c.content_hash
                          AND (peer.section_id=c.section_id OR peer.section_id IS NULL)
                          AND cn.section_id=c.section_id AND {wanted}
                    ) THEN 0.5 END AS weight
                    FROM chunks c CROSS JOIN clock WHERE c.chunk_id IN ({_marks(keys)})"""
                for row in self._tx.all(sql, (*subset, self._pin.at, *keys)):
                    if row["weight"]:
                        key = row["chunk_id"]
                        hits[key] = max(hits.get(key, 0), float(row["weight"]))
                keys = tuple(k for k in keys if hits.get(k) != 1)
                if not keys:
                    break
        return {k: hits[k] for k in chunks if k in hits}

    def _boosts(self, nodes, batch):
        sql = f"""{_wanted_array()}, bound AS (
            SELECT cn.chunk_id,cn.section_id,c.source_id,c.content_hash,c.section_id AS peer_section,
                   CASE WHEN {_DIRECT} THEN 1.0
                        WHEN cn.evidence_type IN ('document','legacy') AND {_READY}
                             AND s.content_hash=c.content_hash THEN 0.1 END AS weight
            FROM chunk_nodes cn JOIN wanted w ON w.id=cn.node_id JOIN chunks c USING(chunk_id)
            LEFT JOIN sources s ON s.source_id=c.source_id
            CROSS JOIN clock WHERE {_SCOPE}
        ), hits AS (
            SELECT chunk_id,weight FROM bound WHERE weight IS NOT NULL
            UNION ALL
            SELECT c.chunk_id,0.5 FROM bound b JOIN chunks c USING(source_id,content_hash,section_id)
            WHERE b.weight=1.0 AND (b.peer_section IS NULL OR b.peer_section=b.section_id)
            UNION ALL {_DOCUMENTS}
        ) SELECT chunk_id,MAX(weight) AS weight FROM hits GROUP BY chunk_id ORDER BY chunk_id"""
        return self._stream_rows(sql, (list(nodes), self._pin.at), batch)

    def all_anchors(self, nodes: Ids, batch: int = 400) -> Iterator[Boost]:
        self._tx.check()
        _batch(batch)

        def rows():
            if not nodes:
                return
            self._domain("graph", "sources")
            key = itemgetter("chunk_id")
            stream = self._boosts(tuple(dict.fromkeys(nodes)), batch)
            try:
                for chunk_id, group in groupby(stream, key):
                    yield Boost(chunk_id=chunk_id, weight=max(float(r["weight"]) for r in group))
            finally:
                stream.close()
        return _Stream(self._tx, rows())

    def lexical(
        self, text: str, limit: int, offset: int = 0, source: str | None = None,
        embedded: bool = False, evidence: EvidenceFilter | None = None,
    ) -> Sequence[Hit]:
        self._tx.check()
        if embedded and evidence is not None:
            raise ValueError("embedded 与 evidence 互斥")
        if type(limit) is not int or type(offset) is not int or limit < 0 or offset < 0:
            raise ValueError("分页参数不能为负数")
        if not text.strip() or not limit or "\0" in text:
            return []
        where = "strpos(translate(c.content,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),%s)>0"
        params = [text.translate(_FOLD)]
        if source is not None:
            where += " AND c.source_id=%s"
            params.append(source)
        order = "c.source_id,c.chunk_index NULLS FIRST,c.chunk_id"
        if evidence is None:
            extra = ",e.vector_id,c.granularity,c.parent_chunk_id" if embedded else ""
            join = "JOIN embeddings e ON e.chunk_id=c.chunk_id" if embedded else ""
            if embedded:
                order += ",e.vector_id"
            sql = f"""SELECT c.chunk_id,c.source_id,c.content{extra} FROM chunks c {join}
                      WHERE {where} ORDER BY {order} LIMIT %s OFFSET %s"""
            return [Hit(**r) for r in self._tx.all(sql, (*params, limit, offset))]

        self._domain("sources")
        window = ["stamp IS NOT NULL"]
        for op, bound in ((">=", evidence.since), ("<", evidence.until)):
            if bound is not None:
                window.append(f"stamp {op} %s")
                params.append(bound)
        accepted = " AND ".join(window)
        if evidence.include_unknown:
            accepted = f"stamp IS NULL OR ({accepted})"
        sql = f"""WITH eligible AS (
            SELECT c.chunk_id,c.source_id,c.chunk_index,s.relative_path,
                   {_timestamp('s.source_updated_at')} AS updated,
                   {_timestamp('s.origin_modified_at')} AS modified
            FROM chunks c JOIN sources s ON s.source_id=c.source_id
            WHERE {_READY} AND s.content_hash=c.content_hash AND {where}
        ), timed AS (
            SELECT *,coalesce(updated,modified) AS stamp FROM eligible
        ), ranked AS (
            SELECT *,row_number() OVER (PARTITION BY source_id
                     ORDER BY chunk_index NULLS FIRST,chunk_id) AS pos FROM timed WHERE {accepted}
        ), page AS (
            SELECT * FROM ranked WHERE pos=1 ORDER BY source_id,chunk_index NULLS FIRST,chunk_id
            LIMIT %s OFFSET %s
        ) SELECT c.chunk_id,c.source_id,c.content,p.relative_path,p.stamp AS source_time,
                 CASE WHEN p.updated IS NOT NULL THEN 'source_updated_at'
                      WHEN p.modified IS NOT NULL THEN 'origin_modified_at' ELSE 'unknown' END AS time_basis
          FROM page p JOIN chunks c ON c.chunk_id=p.chunk_id ORDER BY {order}"""
        # B0 只返回请求数量；调用方可请求多一项计算 has_more。
        rows = self._tx.all(sql, (*params, limit + 1, offset))
        return [Hit(**r) for r in rows[:limit]]


    def _current(self, table):
        _key(table)
        store = self._pin.rev.store
        row = self._tx.one(_ACTIVE + " AND kind=%s", (store, table))
        if row:
            return _space(row, store), row["epoch"]
        if self._tx.one("SELECT 1 FROM vector_space_state WHERE kind=%s LIMIT 1", (table,)):
            raise ProjectionPending("向量空间未激活或不属于当前 Store")
        if self._tx.one(f"SELECT 1 FROM {table} LIMIT 1") or self._tx.one(
                "SELECT 1 FROM vector_outbox WHERE kind=%s LIMIT 1", (table,)):
            raise StorageError("存在权威向量或投递记录，但未登记活动空间")
        return None, 0

    def _check_space(self, space):
        self._tx.check()
        _key(space.table)
        if space.store != self._pin.rev.store or (self._models and (
                space.model != self._models.embedding or space.dimensions != self._models.embedding_dimensions)):
            raise ValueError("向量空间与 Store 或模型配置不匹配")
        current, _ = self._current(space.table)
        if current and current != space:
            raise StorageError("向量空间与活动登记不匹配")
        return current

    def _meta(self, space, ids, by_owner):
        table = space.table
        owner = _key(table)
        key = owner if by_owner else "vector_id"
        extra = "source_id" if table == "embeddings" else "summary_hash"
        result = []
        for keys in _batches(ids):
            rows = self._tx.all(f"""
                SELECT v.vector_id,v.{owner},v.{extra},v.vector_space_id,v.model_name,v.dimensions,o.generation
                FROM {table} v {_outbox_join(table)}
                WHERE v.{key} IN ({_marks(keys)}) ORDER BY v.vector_id""", keys)
            found = {}
            for row in rows:
                _verify_point(row, space)
                meta = Meta(space=space, id=row["vector_id"], owner=row[owner],
                            generation=row["generation"], **{extra: row[extra]})
                found.setdefault(row[key], []).append(meta)
            result.extend(m for k in keys for m in found.get(k, ()))
        return result

    def metadata(self, space: Space, ids: Points) -> Sequence[Meta]:
        return self._meta(space, ids, False) if self._check_space(space) else []

    def owners(self, table: Table, ids: Ids) -> Sequence[Meta]:
        self._tx.check()
        space, _ = self._current(table)
        return self._meta(space, ids, True) if space else []

    def spaces(self) -> Sequence[SpaceState]:
        self._tx.check()
        result = []
        for table in VECTOR_KEYS:
            space, epoch = self._current(table)
            if not space:
                continue
            identity = (space.space_id, space.model, space.dimensions)
            row = self._tx.one(f"""
                SELECT count(*) AS live,count(*) FILTER (WHERE v.vector_space_id<>%s
                    OR v.model_name<>%s OR v.dimensions<>%s) AS mixed,
                    count(*) FILTER (WHERE o.generation IS NULL OR o.generation<1) AS missing
                FROM {table} v {_outbox_join(table)}""", identity)
            if row["mixed"]:
                raise StorageError("存在混合向量空间")
            if row["missing"]:
                raise StorageError("权威向量缺失有效 outbox 记录")
            key = (table, *identity)
            status = self._tx.one("""
                SELECT EXISTS (SELECT 1 FROM vector_outbox WHERE kind=%s AND space_id=%s
                    AND model=%s AND dimensions=%s AND delivered<generation) AS queued,
                    EXISTS (SELECT 1 FROM vector_dispatch WHERE kind=%s AND space_id=%s
                    AND model=%s AND dimensions=%s AND epoch=%s AND finished_at IS NULL) AS outstanding,
                    EXISTS (SELECT 1 FROM vector_space_state WHERE store=%s AND kind=%s
                    AND space_id=%s AND model=%s AND dimensions=%s AND epoch=%s
                    AND state='blocked') AS blocked""", (*key, *key, epoch, space.store, table,
                                                            *identity, epoch))
            pending = any(status.values())
            result.append(SpaceState(space=space, live=row["live"], pending=pending, epoch=epoch,
                                     state="blocked" if status["blocked"] else "pending" if pending else "ready"))
        return result

    def vector_page(self, space: Space, after: int = 0, limit: int = 400) -> Sequence[Blob]:
        current = self._check_space(space)
        if type(after) is not int or type(limit) is not int or after < 0 or limit < 0:
            raise ValueError("分页参数不能为负数")
        if not current or not limit:
            return []
        model = _BLOBS[space.table]
        rows = self._tx.all(f"""SELECT {_columns(model, 'v.')},o.generation
            FROM {space.table} v {_outbox_join(space.table)}
            WHERE v.vector_id>%s ORDER BY v.vector_id LIMIT %s""", (after, limit))
        result = []
        for row in rows:
            _verify_point(row, space)
            row.pop("generation")
            result.append(model(**row))
        return result

    def counts(self) -> Counts:
        self._tx.check()
        return Counts(values={table: self._tx.one(f"SELECT COUNT(*) AS n FROM {table}")["n"]
                              for table in ("chunks", "chunk_nodes", *VECTOR_KEYS)})

    def put_chunks(self, rows: Sequence[Chunk]) -> None:
        self._tx.check(write=True)
        incoming = {}
        for row in rows:
            if not row.chunk_id or not row.source_id or incoming.setdefault(row.chunk_id, row) != row:
                raise ValueError("切片标识为空或同键内容冲突")
        existing = {r.chunk_id: r for r in self.chunks(tuple(incoming))}
        pending = dict(incoming)
        checked = set()
        for row in incoming.values():
            old = existing.get(row.chunk_id)
            if old and (old.source_id, old.content) != (row.source_id, row.content):
                raise ValueError("切片同键异内容")
            chain = set()
            item = row
            while item.chunk_id not in checked:
                if item.chunk_id in chain:
                    raise ValueError("切片父链成环")
                chain.add(item.chunk_id)
                parent = item.parent_chunk_id
                if parent is None:
                    break
                if parent not in pending:
                    found = self.chunks([parent])
                    if not found:
                        raise ValueError("切片父级不存在")
                    pending[parent] = found[0]
                item = pending[parent]
                if item.source_id != row.source_id:
                    raise ValueError("禁止跨来源父级")
            checked.update(chain)

        mutable = [f.name for f in fields(Chunk)[3:]]
        evidence = ("section_id", "char_start", "char_end", "source_ranges", "content_hash",
                    "evidence_text", "evidence_type", "confidence")
        with self._tx.savepoint():
            for key, row in incoming.items():
                old = existing.get(key)
                if old == row:
                    continue
                if old:
                    if any(getattr(row, n) != getattr(old, n) for n in evidence):
                        self.unlink(chunks=[key])
                    sets = ",".join(f"{n}=%s" for n in mutable)
                    self._tx.run(f"UPDATE chunks SET {sets} WHERE chunk_id=%s",
                                 (*[getattr(row, n) for n in mutable], key))
                else:
                    self._tx.run(f"INSERT INTO chunks({_columns(Chunk)}) VALUES ({_marks(fields(Chunk))})",
                                 tuple(vars(row).values()))

    def remove_chunks(self, source: str, ids: Ids | None = None) -> Delta:
        self._tx.check(write=True)
        if not source or not source.strip():
            raise ValueError("必须指定来源")
        removed = []
        with self._tx.savepoint():
            for keys in ([()] if ids is None else _batches(ids)):
                where = "source_id=%s" + (f" AND chunk_id IN ({_marks(keys)})" if keys else "")
                params = (source, *keys)
                rows = self._tx.all(f"""SELECT vector_id FROM embeddings WHERE chunk_id IN
                    (SELECT chunk_id FROM chunks WHERE {where}) ORDER BY vector_id""", params)
                if rows:
                    points = [r["vector_id"] for r in rows]
                    space, _ = self._current("embeddings")
                    if not space or len(self._meta(space, points, False)) != len(points):
                        raise StorageError("待删除向量身份不完整")
                    removed.extend(points)
                # ON DELETE CASCADE 同步删除 link、BLOB；project_vector 写墓碑。
                self._tx.run(f"DELETE FROM chunks WHERE {where}", params)
        return Delta(added=(), removed=tuple(sorted(removed)))

    def bind(self, rows: Sequence[Link], missing_only: bool = False) -> int:
        self._tx.check(write=True)
        sql = (f"INSERT INTO chunk_nodes({_columns(Link)}) VALUES ({_marks(fields(Link))}) "
               "ON CONFLICT(chunk_id,node_id) DO ")
        if missing_only:
            sql += "NOTHING"
        else:
            rest = [f.name for f in fields(Link)[2:]]
            sets = ",".join(f"{n}=EXCLUDED.{n}" for n in rest)
            changed = " OR ".join(f"chunk_nodes.{n} IS DISTINCT FROM EXCLUDED.{n}" for n in rest)
            sql += f"UPDATE SET {sets} WHERE {changed}"
        with self._tx.savepoint():
            return sum(self._tx.run(sql, tuple(vars(r).values())) for r in rows)

    def unlink(
        self, source: str | None = None, nodes: Ids | None = None, chunks: Ids | None = None,
    ) -> int:
        self._tx.check(write=True)
        if source is None and nodes is None and chunks is None:
            raise ValueError("必须指定解绑范围")
        if (nodes is not None and not nodes) or (chunks is not None and not chunks):
            return 0
        total = 0
        with self._tx.savepoint():
            for ns, cs in product([()] if nodes is None else _batches(nodes),
                                  [()] if chunks is None else _batches(chunks)):
                clauses, params = [], []
                if source is not None:
                    clauses.append("chunk_id IN (SELECT chunk_id FROM chunks WHERE source_id=%s)")
                    params.append(source)
                for field, keys in (("node_id", ns), ("chunk_id", cs)):
                    if keys:
                        clauses.append(f"{field} IN ({_marks(keys)})")
                        params.extend(keys)
                total += self._tx.run("DELETE FROM chunk_nodes WHERE " + " AND ".join(clauses), tuple(params))
        return total

    def remap(self, old: str, new: str) -> int:
        self._tx.check(write=True)
        if not old or not new or old == new:
            raise ValueError("需要两个不同节点")
        if not self._domain("graph").one("SELECT 1 FROM nodes WHERE node_id=%s", (new,)):
            raise ValueError("目标节点不存在")

        def rank(a):
            return f"""({a}.weight,CASE WHEN {a}.char_start>=0 AND {a}.char_end>{a}.char_start
                AND {a}.evidence_text<>'' AND char_length({a}.evidence_text)={a}.char_end-{a}.char_start
                THEN 1 ELSE 0 END,COALESCE({a}.confidence,-1))"""

        rest = [f.name for f in fields(Link)[2:]]
        sets = ",".join(f"{n}=EXCLUDED.{n}" for n in rest)
        with self._tx.savepoint():
            self._tx.run(f"""INSERT INTO chunk_nodes({_columns(Link)})
                SELECT chunk_id,%s,{','.join(rest)} FROM chunk_nodes WHERE node_id=%s
                ON CONFLICT(chunk_id,node_id) DO UPDATE SET {sets}
                WHERE {rank('EXCLUDED')}>{rank('chunk_nodes')}""", (new, old))
            return self._tx.run("DELETE FROM chunk_nodes WHERE node_id=%s", (old,))

    def replace(self, space: Space, remove: Points, add: Sequence[Embedding]) -> Delta:
        self._tx.check(write=True)
        current = self._check_space(space)
        table, key = space.table, _key(space.table)
        codes = {}
        for row in add:
            if not row.owner or not row.owner.strip() or row.owner in codes:
                raise ValueError("向量 owner 为空或重复")
            try:
                space.validate(row.vector)
                code = struct.pack(f"<{space.dimensions}f", *row.vector)
            except (OverflowError, struct.error) as exc:
                raise ValueError("向量超出 float32 范围") from exc
            if not all(math.isfinite(x) for (x,) in struct.iter_unpack("<f", code)):
                raise ValueError("非有限 float32")
            if table != "embeddings" and (row.summary is None or
                    sha256(row.summary.encode()).hexdigest() != row.summary_hash):
                raise ValueError("辅助向量摘要或哈希不匹配")
            codes[row.owner] = code

        sources = {}
        if table == "embeddings":
            for keys in _batches(codes):
                rows = self._tx.all(f"SELECT chunk_id,source_id FROM chunks WHERE chunk_id IN ({_marks(keys)})", keys)
                sources.update((r["chunk_id"], r["source_id"]) for r in rows)
            if len(sources) != len(codes):
                raise ValueError("切片不存在")

        deletes = dict.fromkeys(m.id for m in self._meta(space, remove, False))
        additions = {r.owner: r for r in add}
        for meta in self._meta(space, tuple(codes), True):
            item = additions.get(meta.owner)
            if item and meta.source_id == sources.get(meta.owner) and meta.summary_hash == item.summary_hash:
                old = self._tx.one(f"SELECT vector_blob FROM {table} WHERE vector_id=%s", (meta.id,))
                if old and old["vector_blob"] == codes[meta.owner]:
                    additions.pop(meta.owner)
                    deletes.pop(meta.id, None)
                    continue
            deletes[meta.id] = None
        if not deletes and not additions:
            return Delta(added=(), removed=())

        added = {}
        with self._tx.savepoint():
            if current is None:
                self._tx.run("""INSERT INTO vector_space_state(
                    store,kind,space_id,model,dimensions,metric,normalization,physical_collection,epoch,state)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,1,'active')""",
                             (space.store, table, space.space_id, space.model, space.dimensions,
                              space.metric, space.normalization, space.collection))
            for keys in _batches(deletes):
                if self._tx.run(f"DELETE FROM {table} WHERE vector_id IN ({_marks(keys)})", keys) != len(keys):
                    raise StorageError("向量删除数量不一致")
            stamp = now_iso()
            for owners in _batches(additions):
                data = []
                for owner in owners:
                    row = additions[owner]
                    point = {key: owner, "vector_blob": codes[owner], "dimensions": space.dimensions,
                             "model_name": space.model, "vector_space_id": space.space_id, "created_at": stamp}
                    if table == "embeddings":
                        point.update(source_id=sources[owner])
                    else:
                        point.update(summary=row.summary, summary_hash=row.summary_hash, updated_at=stamp)
                    data.append(point)
                values = ",".join(f"({_marks(point)})" for point in data)
                rows = self._tx.all(f"INSERT INTO {table}({','.join(data[0])}) VALUES {values} "
                                    f"RETURNING {key},vector_id",
                                    tuple(v for point in data for v in point.values()), write=True)
                ids = {r[key]: r["vector_id"] for r in rows}
                if len(rows) != len(owners) or ids.keys() != set(owners):
                    raise StorageError("新增向量与 owner 不匹配")
                added.update(ids)
        return Delta(added=tuple(added[k] for k in additions), removed=tuple(deletes))

    def remove_owners(self, table: Table, ids: Ids) -> Delta:
        self._tx.check(write=True)
        _key(table)
        rows = self.owners(table, ids) if ids else ()
        if not rows:
            return Delta(added=(), removed=())
        return self.replace(rows[0].space, [r.id for r in rows], ())


RagRepository = HeavyRagRepository
