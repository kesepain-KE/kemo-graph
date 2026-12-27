"""Lite RAG：切片、证据和权威向量。物理投影只由提交后的 worker 发布。"""
from __future__ import annotations

from collections.abc import Iterator, Mapping as Map, Sequence
from dataclasses import fields, replace
from functools import lru_cache
from hashlib import sha256
from heapq import merge
from itertools import groupby
from core.common.batching import batched
import json
from operator import itemgetter
import struct
from uuid import uuid4

from core.common.time import now_iso
from core.settings import AppConfig
from core.storage import chunk_search
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Blob, Boost, Chunk, ChunkBlob, CommunityBlob, Counts, Delta, Embedding, EntityBlob,
    EvidenceFilter, Hit, Ids, Link, Meta, Pin, Points, RevisionChanged, Space, SpaceState,
    StorageError, Table,
)
from core.storage.fulltext import load_simple
from core.storage.paths import DatabasePaths
from core.storage.schema import DIRECT_LINK_SQL

from .graph import _Stream, _columns
from .revision import connection
from .unit_of_work import _Session

_BLOBS = dict(zip(VECTOR_KEYS, (ChunkBlob, EntityBlob, CommunityBlob), strict=True))
_INDEX = dict(zip(VECTOR_KEYS, ("faiss_index", "entity_faiss_index", "community_faiss_index"), strict=True))


def _marks(keys):
    return ",".join("?" for _ in keys)


def _batches(ids, size=400):
    return batched(dict.fromkeys(ids), min(400, size))


def _batch(size):
    if type(size) is not int or size < 1:
        raise ValueError("batch 必须是正整数")


def _key(table):
    if table not in VECTOR_KEYS:
        raise ValueError("未知向量表")
    return VECTOR_KEYS[table]


def projection_epochs(tx: _Session) -> dict[str, int]:
    if not tx.one("SELECT 1 FROM sqlite_schema WHERE name='flat_manifest_v1'"):
        return {}
    return {kind: int(epoch, 16) for kind, epoch in tx.all("SELECT kind,epoch FROM flat_manifest_v1")}


def _journal(tx, space, live):
    """首次写入安装既有 Flat v1 SQL 格式。空 sha 必须经 worker 检验基座才可发布。"""
    table = space.table
    _key(table)
    tx.run("""CREATE TABLE IF NOT EXISTS flat_manifest_v1(
        kind TEXT PRIMARY KEY, version INTEGER, epoch TEXT, revision INTEGER,
        model TEXT, dimensions INTEGER, space TEXT, live INTEGER,
        base INTEGER, sha TEXT, checkpoint TEXT)""")
    tx.run("""CREATE TABLE IF NOT EXISTS flat_outbox_v1(
        kind TEXT, id INTEGER, revision INTEGER, was_in_base INTEGER,
        PRIMARY KEY(kind,id)) WITHOUT ROWID""")
    tx.run("CREATE INDEX IF NOT EXISTS flat_replay_v1 ON flat_outbox_v1(kind,revision)")
    for event, refs in (("INSERT", ("NEW",)), ("DELETE", ("OLD",)), ("UPDATE", ("OLD", "NEW"))):
        steps = []
        for ref in refs:
            change = 1 if ref == "NEW" else -1
            identity = ("CASE WHEN live=0 THEN NEW.vector_space_id ELSE space END" if change > 0
                        else "CASE WHEN live=1 THEN NULL ELSE space END")
            steps.append(f"""
                UPDATE flat_manifest_v1 SET revision=revision+1,live=live+({change}),
                    space={identity},checkpoint=NULL WHERE kind='{table}';
                INSERT INTO flat_outbox_v1 SELECT kind,{ref}.vector_id,revision,{int(change < 0)}
                    FROM flat_manifest_v1 WHERE kind='{table}'
                    ON CONFLICT(kind,id) DO UPDATE SET revision=excluded.revision;
            """)
        tx.run(f"""CREATE TRIGGER IF NOT EXISTS flat_{table}_{event}_v1
            AFTER {event} ON {table} BEGIN {"".join(steps)} END""")
    tx.run("INSERT INTO flat_manifest_v1 VALUES(?,1,?,0,?,?,?,?,?,'',NULL)",
           (table, uuid4().hex, space.model, space.dimensions, space.space_id, live, live))


class LiteRagRepository:
    def __init__(self, tx: _Session, pin: Pin, paths: DatabasePaths, settings: AppConfig):
        self._tx = tx
        self._pin = pin
        self._paths = paths
        self._models = settings.models
        self._readers = {}
        self._scope = None
        self._simple = tx.writable

    def _reader(self, domain):
        # 不在 rag 写事务中 ATTACH；需要其他域时单独锚定只读连接。
        if domain not in self._readers:
            path = getattr(self._paths, domain + "_db")
            db = self._tx.streams.enter_context(connection(
                path, self._tx.deadline, portable=self._paths.read_only))
            db.execute("PRAGMA query_only=ON").close()
            row = db.execute("SELECT version FROM kg_revision WHERE id=1").fetchone()
            if not row:
                raise StorageError("只读域版本记录缺失")
            if row[0] != getattr(self._pin.rev, domain):
                raise RevisionChanged(self._pin.rev, replace(self._pin.rev, **{domain: row[0]}))
            self._readers[domain] = db
        return self._readers[domain]

    def chunks(self, ids: Ids) -> Sequence[Chunk]:
        self._tx.check()
        result = []
        for keys in _batches(ids):
            rows = self._tx.all(f"SELECT {_columns(Chunk)} FROM chunks WHERE chunk_id IN ({_marks(keys)})", keys)
            found = {row["chunk_id"]: Chunk(**row) for row in rows}
            result.extend(found[k] for k in keys if k in found)
        return result

    def _chunks(self, where, params, batch):
        with self._tx.cursor(f"SELECT {_columns(Chunk)} FROM chunks WHERE {where} ORDER BY chunk_index,chunk_id",
                             params) as cur:
            while rows := cur.fetchmany(batch):
                yield from (Chunk(**row) for row in rows)

    def by_source(self, source: str, hash: str | None = None, batch: int = 400) -> Iterator[Chunk]:
        self._tx.check()
        _batch(batch)
        where, params = ("source_id=?", (source,)) if hash is None else (
            "source_id=? AND content_hash=?", (source, hash))
        return _Stream(self._tx, self._chunks(where, params, batch))

    def children(self, parents: Ids, batch: int = 400) -> Iterator[Chunk]:
        self._tx.check()
        _batch(batch)

        def rows():
            for keys in _batches(parents, batch):
                values = ",".join(f"(?,{i})" for i in range(len(keys)))
                with self._tx.cursor(f"""
                    WITH wanted(id,pos) AS (VALUES {values})
                    SELECT {_columns(Chunk)} FROM wanted JOIN chunks ON parent_chunk_id=wanted.id
                    ORDER BY pos,chunk_index,chunk_id
                """, keys) as cur:
                    yield from (Chunk(**row) for row in cur)
        return _Stream(self._tx, rows())

    def links(self, chunks: Ids, nodes: Ids | None = None) -> Sequence[Link]:
        self._tx.check()
        found = []
        for keys in _batches(chunks):
            for subset in ([()] if nodes is None else _batches(nodes)):
                where = f"chunk_id IN ({_marks(keys)})"
                if subset:
                    where += f" AND node_id IN ({_marks(subset)})"
                rows = self._tx.all(f"SELECT {_columns(Link)} FROM chunk_nodes WHERE {where}", keys + subset)
                found.extend(Link(**row) for row in rows)
        return sorted(found, key=lambda row: (row.chunk_id, row.node_id))

    def _anchor_scope(self):
        if self._scope is not None:
            return self._scope
        graph = self._reader("graph")
        if (not graph.execute("SELECT 1 FROM sqlite_schema WHERE name='fact_versions'").fetchone()
                or not graph.execute("SELECT 1 FROM fact_versions LIMIT 1").fetchone()):
            self._scope = ""
            return ""

        @lru_cache(maxsize=1024)
        def eligible(node, source, hash):
            return graph.execute("""
                SELECT NOT EXISTS (SELECT 1 FROM fact_versions WHERE kind='node' AND subject_id=?1)
                    OR EXISTS (SELECT 1 FROM fact_versions f JOIN node_sources b
                      ON b.node_id=f.subject_id AND b.source_id=f.source_id
                      WHERE f.kind='node' AND f.subject_id=?1 AND f.source_id=?2 AND f.content_hash=?3
                        AND f.status='current' AND (f.valid_from IS NULL OR f.valid_from<=?4)
                        AND (f.valid_until IS NULL OR ?4<f.valid_until))
            """, (node, source, hash, self._pin.at)).fetchone()[0]

        self._tx.db.create_function("current_anchor", 3, eligible, deterministic=True)
        self._scope = " AND current_anchor(cn.node_id,c.source_id,c.content_hash)"
        return self._scope

    def anchors(self, chunks: Ids, nodes: Ids) -> Map[str, float]:
        self._tx.check()
        hits = {}
        if not chunks or not nodes:
            return hits
        scope = self._anchor_scope()
        for keys in _batches(chunks, 200):
            for subset in _batches(nodes, 200):
                wanted = f"cn.node_id IN (SELECT id FROM wanted) AND {DIRECT_LINK_SQL}{scope}"
                rows = self._tx.all(f"""
                    WITH wanted(id) AS (VALUES {','.join('(?)' for _ in subset)})
                    SELECT c.chunk_id, CASE
                      WHEN EXISTS (SELECT 1 FROM chunk_nodes cn
                        WHERE cn.chunk_id=c.chunk_id AND {wanted}) THEN 1.0
                      WHEN c.section_id IS NOT NULL AND EXISTS (
                        SELECT 1 FROM (SELECT c.section_id AS id UNION ALL SELECT NULL) s
                        CROSS JOIN chunks peer CROSS JOIN chunk_nodes cn
                        WHERE peer.source_id=c.source_id AND peer.content_hash=c.content_hash
                          AND peer.section_id IS s.id AND cn.chunk_id=peer.chunk_id
                          AND cn.section_id=c.section_id AND {wanted}) THEN 0.5 END
                    FROM chunks c WHERE c.chunk_id IN ({_marks(keys)})
                """, subset + keys)
                for key, weight in rows:
                    if weight:
                        hits[key] = max(hits.get(key, 0), weight)
                keys = tuple(k for k in keys if hits.get(k) != 1)
                if not keys:
                    break
        return {key: hits[key] for key in chunks if key in hits}

    def _boosts(self, nodes, batch):
        scope = self._anchor_scope()
        docs = json.dumps(list(self._documents(nodes)), ensure_ascii=False)
        with self._tx.cursor(f"""
            WITH bound AS (
                SELECT cn.chunk_id,cn.section_id,c.source_id,c.content_hash,
                    CASE WHEN {DIRECT_LINK_SQL} THEN 1.0
                         WHEN cn.evidence_type IN ('document','legacy') THEN 0.1 END AS weight
                FROM chunk_nodes cn JOIN chunks c USING(chunk_id)
                WHERE cn.node_id IN ({_marks(nodes)}){scope}
            ), hits AS (
                SELECT chunk_id,weight FROM bound WHERE weight IS NOT NULL
                UNION ALL
                SELECT c.chunk_id,0.5 FROM bound b JOIN chunks c USING(source_id,content_hash,section_id)
                WHERE b.weight=1.0
                UNION ALL
                SELECT c.chunk_id,0.1 FROM json_each(?) d CROSS JOIN chunks c
                WHERE c.source_id=json_extract(d.value,'$[0]') AND c.content_hash=json_extract(d.value,'$[1]')
            )
            SELECT chunk_id,MAX(weight) FROM hits GROUP BY chunk_id ORDER BY chunk_id
        """, (*nodes, docs)) as cur:
            while rows := cur.fetchmany(batch):
                yield from rows

    def _documents(self, nodes):
        graph = self._reader("graph")
        scope = self._anchor_scope()
        for row in graph.execute(f"""SELECT DISTINCT source_id,content_hash,node_id FROM document_nodes
                                      WHERE node_id IN ({_marks(nodes)})""", nodes):
            if scope and not self._tx.one("SELECT current_anchor(?,?,?)", (row[2], row[0], row[1]))[0]:
                continue
            yield row[0], row[1]

    def all_anchors(self, nodes: Ids, batch: int = 400) -> Iterator[Boost]:
        self._tx.check()
        _batch(batch)

        def rows():
            streams = [self._boosts(keys, batch) for keys in _batches(nodes)]
            for key, group in groupby(merge(*streams, key=itemgetter(0)), itemgetter(0)):
                yield Boost(chunk_id=key, weight=max(row[1] for row in group))
        return _Stream(self._tx, rows())

    def lexical(
        self, text: str, limit: int, offset: int = 0, source: str | None = None,
        embedded: bool = False, evidence: EvidenceFilter | None = None,
    ) -> Sequence[Hit]:
        self._tx.check()
        if embedded and evidence is not None:
            raise ValueError("embedded 与 evidence 互斥")
        if limit < 0 or offset < 0:
            raise ValueError("分页参数不能为负数")
        if not text.strip() or not limit:
            return []
        search = chunk_search._LiteSearch(self._tx.db, embedded=embedded, evidence=False,
                                          read_only=self._paths.read_only)
        if search.simple and not self._simple:
            load_simple(self._tx.db)
            self._simple = True
        if evidence is None:
            return [Hit(**vars(row)) for row in search.search(text, limit=limit, offset=offset, source_id=source)]

        # 在独立目录快照过滤。同一来源的资格相同，按原排序流式取首片后才计入分页。
        catalog = self._reader("sources")
        window = chunk_search.EvidenceFilter(**vars(evidence))
        hits = []
        with self._tx.cursor(*search._statement(text, -1, 0, source)) as cur:
            for key, group in groupby(cur, itemgetter("source_id")):
                row = catalog.execute("""
                    SELECT relative_path,source_updated_at,origin_modified_at FROM sources
                    WHERE source_id=? AND exists_status='active' AND rag_status='ready'
                      AND rag_hash<>'' AND rag_hash=content_hash
                """, (key,)).fetchone()
                if not row or not window.accepts(row[1], row[2]):
                    continue
                if offset:
                    offset -= 1
                    continue
                basis, stamp = chunk_search._source_time(row[1], row[2])
                hits.append(Hit(**next(group), relative_path=row[0], time_basis=basis, source_time=stamp))
                if len(hits) == limit:
                    break
        return hits

    def _manifest(self, table):
        if self._tx.one("SELECT 1 FROM sqlite_schema WHERE name='flat_manifest_v1'"):
            return self._tx.one("SELECT * FROM flat_manifest_v1 WHERE kind=?", (table,))

    def _identity(self, table, manifest):
        _key(table)
        row = self._tx.one(f"SELECT vector_space_id,model_name,dimensions FROM {table} LIMIT 1")
        if manifest and manifest["space"] is not None:
            space = Space(self._pin.rev.store, table, manifest["space"], manifest["model"], manifest["dimensions"])
            if row and tuple(row) != (space.space_id, space.model, space.dimensions):
                raise StorageError("向量空间与清单不符")
            return space
        if row:
            return Space(self._pin.rev.store, table, *row)

    def _check_space(self, space):
        self._tx.check()
        _key(space.table)
        if (space.store != self._pin.rev.store or space.model != self._models.embedding
                or space.dimensions != self._models.embedding_dimensions
                or space.metric != "Dot" or space.normalization != "none"):
            raise ValueError("向量空间与 Store 或模型配置不匹配")
        manifest = self._manifest(space.table)
        if manifest and (manifest["version"] != 1 or manifest["model"] != space.model
                         or manifest["dimensions"] != space.dimensions):
            raise StorageError("向量清单版本、模型或维度不匹配")
        current = self._identity(space.table, manifest)
        if current and current != space:
            raise ValueError("向量空间不匹配")
        return manifest

    def _meta(self, space, ids, by_owner):
        table = space.table
        owner = _key(table)
        key = owner if by_owner else "vector_id"
        extra = "source_id" if table == "embeddings" else "summary_hash"
        result = []
        for keys in _batches(ids):
            rows = self._tx.all(f"""
                SELECT vector_id,{owner},{extra},vector_space_id,model_name,dimensions
                FROM {table} WHERE {key} IN ({_marks(keys)}) ORDER BY vector_id
            """, keys)
            found = {}
            for row in rows:
                if tuple(row)[3:] != (space.space_id, space.model, space.dimensions):
                    raise StorageError("存在混合向量空间")
                meta = Meta(space=space, id=row[0], owner=row[1], generation=self._pin.rev.vector,
                            **{extra: row[2]})
                found.setdefault(row[key], []).append(meta)
            result.extend(meta for value in keys for meta in found.get(value, ()))
        return result

    def metadata(self, space: Space, ids: Points) -> Sequence[Meta]:
        self._check_space(space)
        return self._meta(space, ids, False)

    def owners(self, table: Table, ids: Ids) -> Sequence[Meta]:
        self._tx.check()
        _key(table)
        if not ids:
            return []
        space = self._identity(table, self._manifest(table))
        return self._meta(space, ids, True) if space else []

    def _pending(self, table, manifest, live):
        path = getattr(self._paths, _INDEX[table])
        if not path.is_file():
            return True
        if not manifest:
            return False
        if not manifest["sha"] or manifest["live"] != live or manifest["version"] != 1:
            return True
        side = path.with_suffix(".delta-v1.sqlite")
        if not side.is_file():
            return True
        try:
            with connection(side, self._tx.deadline, portable=True) as db:
                meta = json.loads(db.execute("SELECT value FROM manifest WHERE id=1").fetchone()[0])
                return any(meta.get(k) != manifest[k] for k in manifest.keys() if k != "checkpoint") or (
                    db.execute("SELECT COUNT(*) FROM delta").fetchone()[0] != self._tx.one(
                        "SELECT COUNT(*) FROM flat_outbox_v1 WHERE kind=?", (table,))[0])
        except (StorageError, ValueError, TypeError, AttributeError):
            self._tx.check()
            return True

    def spaces(self) -> Sequence[SpaceState]:
        self._tx.check()
        result = []
        for table in VECTOR_KEYS:
            manifest = self._manifest(table)
            space = self._identity(table, manifest)
            if space is None:
                continue
            row = self._tx.one(f"""SELECT COUNT(*),COUNT(*) FILTER (
                WHERE vector_space_id<>? OR model_name<>? OR dimensions<>?) FROM {table}""",
                               (space.space_id, space.model, space.dimensions))
            if row[1]:
                raise StorageError("存在混合向量空间")
            pending = self._pending(table, manifest, row[0])
            result.append(SpaceState(space=space, live=row[0], pending=pending,
                                     epoch=int(manifest["epoch"], 16) if manifest else 0,
                                     state="pending" if pending else "ready"))
        return result

    def vector_page(self, space: Space, after: int = 0, limit: int = 400) -> Sequence[Blob]:
        self._check_space(space)
        if after < 0 or limit < 0:
            raise ValueError("分页参数不能为负数")
        model = _BLOBS[space.table]
        rows = self._tx.all(f"SELECT {_columns(model)} FROM {space.table} "
                            "WHERE vector_id>? ORDER BY vector_id LIMIT ?", (after, limit))
        if any((r["vector_space_id"], r["model_name"], r["dimensions"]) !=
               (space.space_id, space.model, space.dimensions) for r in rows):
            raise StorageError("存在混合向量空间")
        return [model(**row) for row in rows]

    def counts(self) -> Counts:
        return Counts(values={table: self._tx.one(f"SELECT COUNT(*) FROM {table}")[0]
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
        for row in rows:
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

        with self._tx.savepoint():
            for key, row in incoming.items():
                old = existing.get(key)
                if old == row:
                    continue
                if old:
                    if (old.source_id, old.content) != (row.source_id, row.content):
                        raise ValueError("切片同键异内容")
                    if any(getattr(row, f.name) != getattr(old, f.name) for f in fields(Chunk)
                           if f.name in {"section_id", "char_start", "char_end", "source_ranges",
                                         "content_hash", "evidence_text", "evidence_type", "confidence"}):
                        self.unlink(chunks=[key])
                    sets = ",".join(f"{f.name}=:{f.name}" for f in fields(Chunk)
                                    if f.name not in ("chunk_id", "source_id", "content"))
                    self._tx.run(f"UPDATE chunks SET {sets} WHERE chunk_id=:chunk_id", vars(row))
                else:
                    self._tx.run(f"INSERT INTO chunks({_columns(Chunk)}) VALUES({_marks(fields(Chunk))})",
                                 tuple(vars(row).values()))

    def _prepare(self, space):
        manifest = self._check_space(space)
        if not manifest:
            live = self._tx.one(f"SELECT COUNT(*) FROM {space.table}")[0]
            _journal(self._tx, space, live)

    def _retain(self, space):
        # v1 触发器在最后一个 DELETE 后清空 space。墓碑仍需原身份才能重放。
        self._tx.run("UPDATE flat_manifest_v1 SET space=? WHERE kind=? AND live=0 AND space IS NULL",
                     (space.space_id, space.table))

    def remove_chunks(self, source: str, ids: Ids | None = None) -> Delta:
        self._tx.check(write=True)
        if not source or not source.strip():
            raise ValueError("必须指定来源")
        removed = []
        with self._tx.savepoint():
            space = None
            for keys in ([()] if ids is None else _batches(ids)):
                where = "source_id=?" + (f" AND chunk_id IN ({_marks(keys)})" if keys else "")
                params = (source, *keys)
                rows = self._tx.all(f"SELECT vector_id FROM embeddings WHERE chunk_id IN "
                                    f"(SELECT chunk_id FROM chunks WHERE {where}) ORDER BY vector_id", params)
                if rows and space is None:
                    space = self._identity("embeddings", self._manifest("embeddings"))
                    self._prepare(space)
                removed.extend(row[0] for row in rows)
                self._tx.run(f"DELETE FROM chunks WHERE {where}", params)
            if space:
                self._retain(space)
        return Delta(added=(), removed=tuple(sorted(removed)))

    def bind(self, rows: Sequence[Link], missing_only: bool = False) -> int:
        self._tx.check(write=True)
        sql = (f"INSERT INTO chunk_nodes({_columns(Link)}) VALUES({_marks(fields(Link))}) "
               "ON CONFLICT(chunk_id,node_id) DO ")
        if missing_only:
            sql += "NOTHING"
        else:
            columns = [f.name for f in fields(Link) if f.name not in ("chunk_id", "node_id")]
            sets = ",".join(f"{name}=excluded.{name}" for name in columns)
            changed = " OR ".join(f"chunk_nodes.{name} IS NOT excluded.{name}" for name in columns)
            sql += f"UPDATE SET {sets} WHERE {changed}"
        with self._tx.savepoint():
            return sum(self._tx.run(sql, tuple(vars(row).values())) for row in rows)

    def unlink(
        self, source: str | None = None, nodes: Ids | None = None, chunks: Ids | None = None,
    ) -> int:
        self._tx.check(write=True)
        if source is None and nodes is None and chunks is None:
            raise ValueError("必须指定解绑范围")
        clauses, params = [], []
        if source is not None:
            clauses.append("chunk_id IN (SELECT chunk_id FROM chunks WHERE source_id=?)")
            params.append(source)
        for key, values in (("node_id", nodes), ("chunk_id", chunks)):
            if values is not None:
                clauses.append(f"{key} IN (SELECT value FROM json_each(?))")
                params.append(json.dumps(list(values), ensure_ascii=False))
        return self._tx.run("DELETE FROM chunk_nodes WHERE " + " AND ".join(clauses), params)

    def remap(self, old: str, new: str) -> int:
        self._tx.check(write=True)
        if not new or not old or old == new:
            raise ValueError("需要两个不同节点")
        if not self._reader("graph").execute("SELECT 1 FROM nodes WHERE node_id=?", (new,)).fetchone():
            raise ValueError("目标节点不存在")
        def rank(alias):
            return f"""({alias}.weight,coalesce(
                {alias}.char_start>=0 AND {alias}.char_end>{alias}.char_start
                AND {alias}.evidence_text<>''
                AND length({alias}.evidence_text)={alias}.char_end-{alias}.char_start,0),
                coalesce({alias}.confidence,-1))"""

        sets = ",".join(f"{f.name}=excluded.{f.name}" for f in fields(Link)[2:])
        with self._tx.savepoint():
            self._tx.run(f"""
                INSERT INTO chunk_nodes({_columns(Link)})
                SELECT chunk_id,?,{','.join(f.name for f in fields(Link)[2:])}
                FROM chunk_nodes WHERE node_id=?
                ON CONFLICT(chunk_id,node_id) DO UPDATE SET {sets}
                WHERE {rank('excluded')}>{rank('chunk_nodes')}
            """, (new, old))
            return self._tx.run("DELETE FROM chunk_nodes WHERE node_id=?", (old,))

    def replace(self, space: Space, remove: Points, add: Sequence[Embedding]) -> Delta:
        self._tx.check(write=True)
        self._check_space(space)
        table = space.table
        key = _key(table)
        deletes = dict.fromkeys(row.id for row in self._meta(space, remove, False))
        codes = {}
        for row in add:
            if not row.owner or row.owner in codes:
                raise ValueError("向量 owner 为空或重复")
            space.validate(row.vector)
            try:
                code = struct.pack(f"<{space.dimensions}f", *row.vector)
            except (OverflowError, struct.error) as exc:
                raise ValueError("向量超出 float32 范围") from exc
            if table != "embeddings" and (row.summary is None or
                    sha256(row.summary.encode()).hexdigest() != row.summary_hash):
                raise ValueError("辅助向量摘要或哈希不匹配")
            codes[row.owner] = code

        sources = {}
        if table == "embeddings":
            for keys in _batches(codes):
                sources.update(self._tx.all(f"SELECT chunk_id,source_id FROM chunks "
                                            f"WHERE chunk_id IN ({_marks(keys)})", keys))
            if len(sources) != len(codes):
                raise ValueError("切片不存在")

        additions = {row.owner: row for row in add}
        for meta in self._meta(space, tuple(codes), True):
            item = additions.get(meta.owner)
            if item and meta.summary_hash == item.summary_hash and meta.source_id == sources.get(meta.owner):
                old = self._tx.one(f"SELECT vector_blob FROM {table} WHERE vector_id=?", (meta.id,))
                if old[0] == codes[meta.owner]:
                    additions.pop(meta.owner)
                    deletes.pop(meta.id, None)
                    continue
            deletes[meta.id] = None
        if not deletes and not additions:
            return Delta(added=(), removed=())

        added = {}
        with self._tx.savepoint():
            self._prepare(space)
            for keys in _batches(deletes):
                if self._tx.run(f"DELETE FROM {table} WHERE vector_id IN ({_marks(keys)})", keys) != len(keys):
                    raise StorageError("向量删除数量不一致")
            stamp = now_iso()
            for owner, row in additions.items():
                data = {key: owner, "vector_blob": codes[owner], "dimensions": space.dimensions,
                        "model_name": space.model, "vector_space_id": space.space_id, "created_at": stamp}
                if table == "embeddings":
                    data.update(source_id=sources[owner])
                else:
                    data.update(summary=row.summary, summary_hash=row.summary_hash, updated_at=stamp)
                with self._tx.cursor(f"INSERT INTO {table}({','.join(data)}) VALUES({_marks(data)}) "
                                     f"RETURNING {key},vector_id", tuple(data.values()), write=True) as cur:
                    name, point = cur.fetchone()
                    added[name] = point
            self._retain(space)
        return Delta(added=tuple(added[k] for k in additions), removed=tuple(deletes))

    def remove_owners(self, table: Table, ids: Ids) -> Delta:
        self._tx.check(write=True)
        rows = self.owners(table, ids)
        if not rows:
            return Delta(added=(), removed=())
        return self.replace(rows[0].space, [row.id for row in rows], ())
