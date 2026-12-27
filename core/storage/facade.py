"""可选存储入口；旧业务仍经 initialize_databases 使用 Lite。"""
from __future__ import annotations

from contextlib import closing, contextmanager
import os
from pathlib import Path
from uuid import uuid4

from core.common.time import now_iso
from core.settings import AppConfig, load_config
from core.storage.connections import _connect, connect_graph, connect_rag, connect_sources
from core.storage.contracts import TABLES, Revisions, StorageError, check_page, digest, page
from core.storage.factory import open_factory as open_factory
from core.storage.schema import initialize_databases


@contextmanager
def open_storage(settings: AppConfig | None = None, data_dir: Path | str | None = None):
    settings = settings or load_config()
    if settings.storage.backend == "sqlite":
        yield LiteStore(initialize_databases(data_dir, settings))
        return
    if settings.storage.backend != "postgresql":
        raise StorageError("未知后端")
    dsn = os.getenv("KEMO_GRAPH_PG_DSN")
    url = os.getenv("KEMO_GRAPH_QDRANT_URL")
    if not dsn or not url:
        raise StorageError("Heavy 需要 KEMO_GRAPH_PG_DSN 和 KEMO_GRAPH_QDRANT_URL")
    try:
        from core.storage.postgresql import heavy_store
    except ImportError:
        raise StorageError("Heavy 需要 requirements-heavy.txt") from None
    root = Path(data_dir or settings.resolve_data_dir()).expanduser().resolve()
    schema = "kg_" + digest(os.path.normcase(str(root)))[:40]
    with heavy_store(settings.storage, schema, dsn, url, os.getenv("KEMO_GRAPH_QDRANT_API_KEY")) as store:
        yield store


class Records:
    """仅共享三个领域对象的标准 INSERT / 按主键读取；不解析业务 SQL。"""

    def __init__(self, db, *, lite_domain=None):
        self._db = db
        self._domain = lite_domain
        self._param = "?" if lite_domain else "%s"

    def _table(self, domain):
        if self._domain and domain != self._domain:
            raise StorageError("Lite 事务不能跨文件")
        return {"sources": ("sources", "source_id"), "graph": ("nodes", "node_id"),
                "rag": ("chunks", "chunk_id")}[domain]

    def _insert(self, domain, columns, values):
        table, _ = self._table(domain)
        params = ",".join([self._param] * (len(values) + 1))
        self._db.execute(f"INSERT INTO {table} ({columns},created_at) VALUES ({params})",
                         (*values, now_iso()))

    def add_source(self, source_id, original_path, relative_path, path_hash, content_hash):
        self._insert("sources", "source_id,original_path,relative_path,path_hash,content_hash",
                     (source_id, original_path, relative_path, path_hash, content_hash))

    def add_node(self, node_id, keyword, summary):
        self._insert("graph", "node_id,keyword,summary", (node_id, keyword, summary))

    def add_chunk(self, chunk_id, source_id, content, chunk_index):
        self._insert("rag", "chunk_id,source_id,content,chunk_index",
                     (chunk_id, source_id, content, chunk_index))

    def get(self, domain, key):
        table, column = self._table(domain)
        row = self._db.execute(f"SELECT * FROM {table} WHERE {column}={self._param}", (key,)).fetchone()
        return dict(row) if row else None


class LiteStore:
    def __init__(self, paths):
        self.paths = paths
        self._files = {"sources": paths.sources_db, "graph": paths.graph_db, "rag": paths.rag_db}
        for domain, path in self._files.items():
            with closing(_connect(path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE IF NOT EXISTS kg_revision (id INTEGER PRIMARY KEY CHECK(id=1), "
                           "instance TEXT NOT NULL, version INTEGER NOT NULL, vector INTEGER NOT NULL)")
                db.execute("INSERT OR IGNORE INTO kg_revision VALUES (1,?,0,0)", (uuid4().hex,))
                tables = TABLES[domain] + (TABLES["vector"] if domain == "rag" else ())
                for table in tables:
                    extra = ", vector=vector+1" if table in TABLES["vector"] else ""
                    for event in ("INSERT", "UPDATE", "DELETE"):
                        db.execute(f"CREATE TRIGGER IF NOT EXISTS kg_{table}_{event} AFTER {event} ON {table} "
                                   f"BEGIN UPDATE kg_revision SET version=version+1{extra}; END")

    @contextmanager
    def transaction(self, domain):
        connect = {"sources": connect_sources, "graph": connect_graph, "rag": connect_rag}[domain]
        with closing(connect(self.paths)) as db, db:
            db.execute("BEGIN")
            yield Records(db, lite_domain=domain)

    @contextmanager
    def _snapshot(self):
        with closing(_connect(self.paths.graph_db, read_only=True)) as db, db:
            for name in ("sources", "rag"):
                db.execute(f"ATTACH DATABASE ? AS {name}", (self._files[name].as_uri() + "?mode=ro",))
            db.execute("BEGIN")
            rows = [db.execute(f"SELECT * FROM {schema}.kg_revision").fetchone()
                    for schema in ("sources", "main", "rag")]
            identity = digest([str(self.paths.data_dir), *(r["instance"] for r in rows)])
            yield db, Revisions(identity, *(r["version"] for r in rows), rows[-1]["vector"])

    def revisions(self):
        with self._snapshot() as (_, revision):
            return revision

    def nodes(self, limit, *, after=None, offset=0, expected=None):
        with self._snapshot() as (db, revision):
            check_page(limit, offset, after, expected, revision)
            where, params = "", ()
            if after:
                where = "WHERE keyword COLLATE NOCASE >= ? AND (keyword COLLATE NOCASE,node_id) > (?,?)"
                params = (after.keyword, after.keyword, after.node_id)
            rows = db.execute(f"SELECT * FROM nodes {where} ORDER BY keyword COLLATE NOCASE,node_id "
                              "LIMIT ? OFFSET ?", (*params, limit + 1, offset)).fetchall()
            return page(rows, revision, limit)
