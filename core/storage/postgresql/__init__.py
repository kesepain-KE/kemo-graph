from __future__ import annotations

from contextlib import contextmanager
import struct

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from qdrant_client import QdrantClient

from core.common.time import now_iso
from core.storage.contracts import (
    ProjectionPending, RevisionChanged, Revisions, Space, StorageError, VECTOR_KEYS,
    check_page, page,
)
from core.storage.facade import Records
from core.storage.postgresql.schema import migrate
from core.storage.qdrant import QdrantIndex


@contextmanager
def heavy_store(config, schema, dsn, url, api_key):
    timeout = config.timeout_seconds
    try:
        client = QdrantClient(url=url, api_key=api_key, timeout=timeout, check_compatibility=False)
    except Exception:
        raise StorageError("Qdrant 配置错误") from None
    try:
        try:
            client.info()
            pool = ConnectionPool(
                dsn, min_size=1, max_size=config.pool_size, open=False, timeout=timeout,
                kwargs={"row_factory": dict_row, "connect_timeout": timeout},
            )
        except Exception:
            raise StorageError("Heavy 服务配置或连接失败") from None
        with pool:
            store = PostgresStore(pool, schema, QdrantIndex(client), timeout)
            with store.connection() as db:
                migrate(db, schema)
            yield store
    finally:
        client.close()


def _versions(db):
    row = db.execute("SELECT store,sources,graph,rag,vector FROM kg_revision").fetchone()
    return Revisions(**row)


def _check_store(db, space):
    if _versions(db).store != space.store:
        raise StorageError("向量空间不属于此 Store")


class PostgresRecords(Records):
    def add_vector(self, space: Space, owner: str, vector, *, summary=None, summary_hash=None):
        _check_store(self._db, space)
        space.validate(vector)
        blob = struct.pack(f"<{space.dimensions}f", *vector)
        if space.table == "embeddings":
            columns = "chunk_id,source_id"
            values = "%s,(SELECT source_id FROM chunks WHERE chunk_id=%s)"
            params = (owner, owner)
        else:
            columns = f"{VECTOR_KEYS[space.table]},summary,summary_hash"
            values = "%s,%s,%s"
            params = (owner, summary, summary_hash)
        return self._db.execute(
            f"INSERT INTO {space.table} ({columns},vector_blob,dimensions,model_name,vector_space_id,created_at) "
            f"VALUES ({values},%s,%s,%s,%s,%s) RETURNING vector_id",
            (*params, blob, space.dimensions, space.model, space.space_id, now_iso()),
        ).fetchone()["vector_id"]

    def delete_vector(self, space, point_id):
        _check_store(self._db, space)
        return self._db.execute(
            f"DELETE FROM {space.table} WHERE vector_id=%s AND vector_space_id=%s "
            "AND model_name=%s AND dimensions=%s",
            (point_id, space.space_id, space.model, space.dimensions),
        ).rowcount


class PostgresStore:
    def __init__(self, pool, schema, index, timeout):
        self.pool = pool
        self.schema = schema
        self.index = index
        self.timeout = timeout

    @contextmanager
    def connection(self, *, snapshot=False):
        with self.pool.connection() as db:
            if snapshot:
                db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            db.execute("SELECT set_config('search_path', %s, true), set_config('TimeZone','UTC',true), "
                       "set_config('statement_timeout',%s,true), set_config('synchronous_commit','on',true)",
                       (self.schema + ", pg_temp", f"{self.timeout}s"))
            yield db

    @contextmanager
    def transaction(self, domain="graph"):
        with self.connection() as db:
            yield PostgresRecords(db)

    def revisions(self):
        with self.connection() as db:
            return _versions(db)

    def nodes(self, limit, *, after=None, offset=0, expected=None):
        with self.connection(snapshot=True) as db:
            revision = _versions(db)
            check_page(limit, offset, after, expected, revision)
            where, args = "", ()
            if after:
                where = 'WHERE (lower(keyword),node_id) > (lower(%s COLLATE "C"),%s)'
                args = (after.keyword, after.node_id)
            rows = db.execute(f"SELECT * FROM nodes {where} ORDER BY lower(keyword),node_id "
                              "LIMIT %s OFFSET %s", (*args, limit + 1, offset)).fetchall()
            return page(rows, revision, limit)

    def replay_one(self):
        """持有单点锁至确认；Qdrant 成功而 PG 提交失败时，同 ID 重放。"""
        with self.connection() as db:
            op = db.execute(
                "SELECT * FROM vector_outbox WHERE delivered < generation "
                "ORDER BY kind,space_id,model,dimensions,point_id LIMIT 1 FOR UPDATE SKIP LOCKED"
            ).fetchone()
            if not op:
                return False
            space = Space(_versions(db).store, op["kind"], op["space_id"], op["model"],
                          op["dimensions"], op["metric"], op["normalization"])
            point_id = op["point_id"]
            if op["deleted"]:
                self.index.delete(space, point_id)
            else:
                fields = "chunk_id,source_id" if space.table == "embeddings" else VECTOR_KEYS[space.table]
                row = db.execute(
                    f"SELECT vector_blob,{fields} FROM {space.table} WHERE vector_id=%s "
                    "AND vector_space_id=%s AND model_name=%s AND dimensions=%s",
                    (point_id, space.space_id, space.model, space.dimensions),
                ).fetchone()
                if not row:
                    raise StorageError("投影与权威向量不一致")
                vector = list(struct.unpack(f"<{space.dimensions}f", row.pop("vector_blob")))
                self.index.upsert(space, point_id, vector, {**row, "generation": op["generation"]})
            db.execute(
                "UPDATE vector_outbox SET delivered=generation WHERE kind=%(kind)s AND point_id=%(point_id)s "
                "AND space_id=%(space_id)s AND model=%(model)s AND dimensions=%(dimensions)s", op,
            )
            return True

    @contextmanager
    def _ready(self, space, expected):
        with self.connection(snapshot=True) as db:
            before = _versions(db)
            if before.store != space.store or (expected and expected != before):
                raise RevisionChanged(expected or space.store, before)
            pending = db.execute(
                "SELECT 1 FROM vector_outbox WHERE delivered < generation AND kind=%s "
                "AND space_id=%s AND model=%s AND dimensions=%s LIMIT 1",
                (space.table, space.space_id, space.model, space.dimensions),
            ).fetchone()
            if pending:
                raise ProjectionPending("向量尚未同步，拒绝读取旧投影")
        yield
        current = self.revisions()
        if before != current:
            raise RevisionChanged(before, current)

    def search(self, space, vector, limit, filters, *, expected=None):
        with self._ready(space, expected):
            return self.index.search(space, vector, limit, filters)

    def get_vector(self, space, point_id, *, expected=None):
        with self._ready(space, expected):
            return self.index.get(space, point_id)
