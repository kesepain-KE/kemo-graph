from __future__ import annotations

from collections import OrderedDict
from contextlib import closing
from pathlib import Path
import threading
from core.settings import AppConfig
from core.settings import load_config


from core.storage.paths import DatabasePaths, get_database_paths
from core.storage.connections import _connect
from core.storage.chunk_index import prepare_chunk_search
from core.storage.temporal_schema import migrate_facts
from core.storage.meta import default_graph_meta, default_rag_meta, write_graph_meta, write_rag_meta

_SCHEMA_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE_MAX_ENTRIES = 128
_INITIALIZED_DB_IDS: OrderedDict[str, tuple[int, int]] = OrderedDict()
_WAL_MODE_DB_IDS: OrderedDict[str, tuple[int, int]] = OrderedDict()


def _is_db_schema_initialized(path: Path) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size <= 0:
        return False
    key = str(path.resolve())
    identity = (stat.st_dev, stat.st_ino)
    with _SCHEMA_CACHE_LOCK:
        if _INITIALIZED_DB_IDS.get(key) != identity:
            return False
        _INITIALIZED_DB_IDS.move_to_end(key)
        return True


def _mark_db_schema_initialized(path: Path) -> None:
    try:
        stat = path.stat()
    except OSError:
        return
    if stat.st_size <= 0:
        return
    key = str(path.resolve())
    identity = (stat.st_dev, stat.st_ino)
    with _SCHEMA_CACHE_LOCK:
        _INITIALIZED_DB_IDS[key] = identity
        _INITIALIZED_DB_IDS.move_to_end(key)
        while len(_INITIALIZED_DB_IDS) > _SCHEMA_CACHE_MAX_ENTRIES:
            _INITIALIZED_DB_IDS.popitem(last=False)


def _is_wal_mode_initialized(path: Path) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    if stat.st_size <= 0:
        return False
    key = str(path.resolve())
    identity = (stat.st_dev, stat.st_ino)
    with _SCHEMA_CACHE_LOCK:
        if _WAL_MODE_DB_IDS.get(key) != identity:
            return False
        _WAL_MODE_DB_IDS.move_to_end(key)
        return True


def _mark_wal_mode_initialized(path: Path) -> None:
    try:
        stat = path.stat()
    except OSError:
        return
    if stat.st_size <= 0:
        return
    key = str(path.resolve())
    identity = (stat.st_dev, stat.st_ino)
    with _SCHEMA_CACHE_LOCK:
        _WAL_MODE_DB_IDS[key] = identity
        _WAL_MODE_DB_IDS.move_to_end(key)
        while len(_WAL_MODE_DB_IDS) > _SCHEMA_CACHE_MAX_ENTRIES:
            _WAL_MODE_DB_IDS.popitem(last=False)


def _ensure_wal_mode(path: Path) -> None:
    if _is_wal_mode_initialized(path):
        return
    connection = _connect(path)
    try:
        mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if mode != "wal":
            mode = str(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]).lower()
        if mode != "wal":
            raise RuntimeError(f"无法将 {path.name} 设置为 WAL，实际模式为 {mode}")
        _mark_wal_mode_initialized(path)
    finally:
        connection.close()

SOURCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS sources (
    source_id TEXT PRIMARY KEY,
    original_path TEXT NOT NULL,
    library_path TEXT,
    relative_path TEXT NOT NULL,
    path_hash TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    graph_hash TEXT,
    rag_hash TEXT,
    graph_status TEXT DEFAULT 'pending',
    rag_status TEXT DEFAULT 'pending',
    exists_status TEXT DEFAULT 'active',
    origin_hash TEXT,
    origin_size INTEGER,
    origin_modified_at TEXT,
    source_uri TEXT,
    source_type TEXT,
    source_revision TEXT,
    source_updated_at TEXT,
    source_metadata_json TEXT NOT NULL DEFAULT '{}',
    external_content_hash TEXT,
    last_synced_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_path_hash ON sources(path_hash);
CREATE INDEX IF NOT EXISTS idx_sources_graph_status ON sources(graph_status);
CREATE INDEX IF NOT EXISTS idx_sources_rag_status ON sources(rag_status);
CREATE INDEX IF NOT EXISTS idx_sources_exists_rel ON sources(exists_status, relative_path);
CREATE INDEX IF NOT EXISTS idx_sources_exists_statuses ON sources(exists_status, graph_status, rag_status);
CREATE TABLE IF NOT EXISTS source_build_steps (
    source_id TEXT NOT NULL,
    pipeline TEXT NOT NULL,
    position INTEGER NOT NULL,
    step TEXT NOT NULL,
    label TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    PRIMARY KEY (source_id, pipeline, position),
    FOREIGN KEY(source_id) REFERENCES sources(source_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS maintenance_jobs (
    job_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    progress REAL NOT NULL DEFAULT 0,
    detail TEXT NOT NULL DEFAULT '',
    result_json TEXT,
    error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS maintenance_job_events (
    event_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL,
    level TEXT NOT NULL DEFAULT 'INFO',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(job_id) REFERENCES maintenance_jobs(job_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_maintenance_jobs_updated
ON maintenance_jobs(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_maintenance_job_events_job
ON maintenance_job_events(job_id, created_at);
"""

GRAPH_SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    keyword TEXT NOT NULL,
    summary TEXT NOT NULL,
    aliases TEXT,
    tags TEXT,
    weight REAL DEFAULT 1.0,
    ref_count INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS node_sources (
    node_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    evidence_weight REAL DEFAULT 1.0,
    evidence TEXT,
    UNIQUE(node_id, source_id),
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS edges (
    edge_id TEXT PRIMARY KEY,
    source_node_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    target_node_id TEXT NOT NULL,
    weight REAL DEFAULT 0,
    support_count INTEGER DEFAULT 0,
    created_at TEXT,
    UNIQUE(source_node_id, relation, target_node_id),
    FOREIGN KEY(source_node_id) REFERENCES nodes(node_id) ON DELETE CASCADE,
    FOREIGN KEY(target_node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS edge_sources (
    edge_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    evidence_weight REAL DEFAULT 1.0,
    UNIQUE(edge_id, source_id),
    FOREIGN KEY(edge_id) REFERENCES edges(edge_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS groups (
    group_id TEXT PRIMARY KEY,
    summary TEXT NOT NULL,
    node_count INTEGER,
    edge_count INTEGER,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS group_nodes (
    group_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    UNIQUE(group_id, node_id),
    FOREIGN KEY(group_id) REFERENCES groups(group_id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS entity_mentions (
    mention_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    local_id TEXT NOT NULL,
    keyword TEXT NOT NULL,
    summary TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]',
    evidence_weight REAL NOT NULL DEFAULT 1.0,
    evidence TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(source_id, content_hash, local_id)
);

CREATE TABLE IF NOT EXISTS relation_mentions (
    mention_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    source_mention_id TEXT NOT NULL,
    relation TEXT NOT NULL,
    target_mention_id TEXT NOT NULL,
    evidence_weight REAL NOT NULL DEFAULT 1.0,
    evidence TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(source_mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    FOREIGN KEY(target_mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    UNIQUE(source_id, content_hash, source_mention_id, relation, target_mention_id)
);

CREATE TABLE IF NOT EXISTS mention_nodes (
    mention_id TEXT PRIMARY KEY,
    node_id TEXT NOT NULL,
    FOREIGN KEY(mention_id) REFERENCES entity_mentions(mention_id) ON DELETE CASCADE,
    FOREIGN KEY(node_id) REFERENCES nodes(node_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_nodes_keyword ON nodes(keyword);
CREATE INDEX IF NOT EXISTS idx_nodes_order ON nodes(keyword COLLATE NOCASE, node_id);
CREATE INDEX IF NOT EXISTS idx_edges_source_relation ON edges(source_node_id, relation, edge_id);
CREATE INDEX IF NOT EXISTS idx_edges_target_relation ON edges(target_node_id, relation, edge_id);
CREATE INDEX IF NOT EXISTS idx_node_sources_node ON node_sources(node_id);
CREATE INDEX IF NOT EXISTS idx_node_sources_source ON node_sources(source_id);
CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source_node_id);
CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target_node_id);
CREATE INDEX IF NOT EXISTS idx_edge_sources_edge ON edge_sources(edge_id);
CREATE INDEX IF NOT EXISTS idx_edge_sources_source ON edge_sources(source_id);
CREATE INDEX IF NOT EXISTS idx_group_nodes_group ON group_nodes(group_id);
CREATE INDEX IF NOT EXISTS idx_group_nodes_node ON group_nodes(node_id);
CREATE INDEX IF NOT EXISTS idx_entity_mentions_source ON entity_mentions(source_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_entity_mentions_keyword ON entity_mentions(keyword);
CREATE INDEX IF NOT EXISTS idx_relation_mentions_source ON relation_mentions(source_id, content_hash);
CREATE INDEX IF NOT EXISTS idx_mention_nodes_node ON mention_nodes(node_id);
"""

RAG_SCHEMA = """
CREATE TABLE IF NOT EXISTS chunks (
    chunk_id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL,
    content TEXT NOT NULL,
    chunk_index INTEGER,
    token_count INTEGER,
    granularity TEXT NOT NULL DEFAULT 'medium',
    parent_chunk_id TEXT,
    token_start INTEGER,
    token_end INTEGER,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS chunk_nodes (
    chunk_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    UNIQUE(chunk_id, node_id),
    FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS embeddings (
    vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
    chunk_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    vector_blob BLOB NOT NULL,
    dimensions INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    vector_space_id TEXT NOT NULL DEFAULT 'unknown',
    created_at TEXT,
    FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS entity_embeddings (
    vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
    node_id TEXT NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    summary_hash TEXT NOT NULL,
    vector_blob BLOB NOT NULL,
    dimensions INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    vector_space_id TEXT NOT NULL DEFAULT 'unknown',
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS community_embeddings (
    vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL UNIQUE,
    summary TEXT NOT NULL,
    summary_hash TEXT NOT NULL,
    vector_blob BLOB NOT NULL,
    dimensions INTEGER NOT NULL,
    model_name TEXT NOT NULL,
    vector_space_id TEXT NOT NULL DEFAULT 'unknown',
    created_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_chunks_source ON chunks(source_id);
CREATE INDEX IF NOT EXISTS idx_chunks_source_order ON chunks(source_id, chunk_index, chunk_id);
CREATE INDEX IF NOT EXISTS idx_chunk_nodes_chunk ON chunk_nodes(chunk_id);
CREATE INDEX IF NOT EXISTS idx_chunk_nodes_node ON chunk_nodes(node_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_chunk ON embeddings(chunk_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_source ON embeddings(source_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_embeddings_vector_id ON embeddings(vector_id);
CREATE INDEX IF NOT EXISTS idx_entity_embeddings_node ON entity_embeddings(node_id);
CREATE INDEX IF NOT EXISTS idx_community_embeddings_group ON community_embeddings(group_id);
"""

SEARCH_CACHE_SCHEMA = """
CREATE TABLE IF NOT EXISTS search_cache (
    cache_key TEXT PRIMARY KEY,
    query_mode TEXT NOT NULL,
    query TEXT NOT NULL,
    normalized_query TEXT NOT NULL,
    params_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL,
    result_size INTEGER NOT NULL DEFAULT 0,
    state_hash TEXT NOT NULL,
    hit_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_hit_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_search_cache_query
ON search_cache(normalized_query, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_search_cache_state
ON search_cache(state_hash);
CREATE INDEX IF NOT EXISTS idx_search_cache_recent
ON search_cache(last_hit_at DESC, updated_at DESC);
"""

def _ensure_source_origin_columns(path: Path) -> None:
    """幂等补齐绝对路径导入所需的原始文件快照元数据。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(sources)").fetchall()
        }
        additions = {
            "origin_hash": "TEXT",
            "origin_size": "INTEGER",
            "origin_modified_at": "TEXT",
            "library_path": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE sources ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_library_path "
            "ON sources(library_path) WHERE library_path IS NOT NULL"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_source_external_columns(path: Path) -> None:
    """幂等迁移旧 sources.db，补齐外部表记录的稳定身份与版本元数据。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(sources)").fetchall()
        }
        additions = {
            "source_uri": "TEXT",
            "source_type": "TEXT",
            "source_revision": "TEXT",
            "source_updated_at": "TEXT",
            "source_metadata_json": "TEXT NOT NULL DEFAULT '{}'",
            "external_content_hash": "TEXT",
            "last_synced_at": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE sources ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_sources_source_uri
            ON sources(source_uri) WHERE source_uri IS NOT NULL
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_source_type "
            "ON sources(source_type)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_exists_rel "
            "ON sources(exists_status, relative_path)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_sources_exists_statuses "
            "ON sources(exists_status, graph_status, rag_status)"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_rag_vector_space_column(path: Path) -> None:
    """幂等迁移旧 rag.db，为 embeddings 增加向量空间标识。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(embeddings)").fetchall()
        }
        if "vector_space_id" not in columns:
            connection.execute(
                """
                ALTER TABLE embeddings
                ADD COLUMN vector_space_id TEXT NOT NULL DEFAULT 'unknown'
                """
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_embeddings_source ON embeddings(source_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_embeddings_space ON embeddings(vector_space_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_source_order ON chunks(source_id, chunk_index, chunk_id)"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_rag_chunk_hierarchy_columns(path: Path) -> None:
    """幂等迁移旧 rag.db，增加分层切片元数据。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(chunks)").fetchall()
        }
        additions = {
            "granularity": "TEXT NOT NULL DEFAULT 'medium'",
            "parent_chunk_id": "TEXT",
            "token_start": "INTEGER",
            "token_end": "INTEGER",
        }
        for name, declaration in additions.items():
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE chunks ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_granularity ON chunks(granularity)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_chunks_parent ON chunks(parent_chunk_id)"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_rag_entity_community_tables(path: Path) -> None:
    """幂等创建实体/群组向量表，并补齐早期试验版缺失列。"""

    connection = _connect(path)
    try:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS entity_embeddings (
                vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
                node_id TEXT NOT NULL UNIQUE,
                summary TEXT NOT NULL,
                summary_hash TEXT NOT NULL DEFAULT '',
                vector_blob BLOB NOT NULL,
                dimensions INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                vector_space_id TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT,
                updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS community_embeddings (
                vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id TEXT NOT NULL UNIQUE,
                summary TEXT NOT NULL,
                summary_hash TEXT NOT NULL DEFAULT '',
                vector_blob BLOB NOT NULL,
                dimensions INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                vector_space_id TEXT NOT NULL DEFAULT 'unknown',
                created_at TEXT,
                updated_at TEXT
            );
            """
        )
        for table in ("entity_embeddings", "community_embeddings"):
            columns = {
                str(row[1])
                for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            additions = {
                "summary_hash": "TEXT NOT NULL DEFAULT ''",
                "vector_space_id": "TEXT NOT NULL DEFAULT 'unknown'",
                "updated_at": "TEXT",
            }
            for name, declaration in additions.items():
                if name not in columns:
                    connection.execute(
                        f"ALTER TABLE {table} ADD COLUMN {name} {declaration}"
                    )
            connection.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{table}_space ON {table}(vector_space_id)"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_entity_embeddings_node "
            "ON entity_embeddings(node_id)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_community_embeddings_group "
            "ON community_embeddings(group_id)"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_graph_phase10_columns(path: Path) -> None:
    """幂等迁移旧 graph.db，增加节点证据权重和来源证据字段。"""

    from core.storage.node_terms import upgrade_posting_order

    connection = _connect(path)
    try:
        connection.execute("BEGIN IMMEDIATE")
        upgrade_posting_order(connection)
        node_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(nodes)").fetchall()
        }
        for name, declaration in {
            "weight": "REAL DEFAULT 1.0", "aliases": "TEXT", "tags": "TEXT",
            "ref_count": "INTEGER DEFAULT 0",
        }.items():
            if name not in node_columns:
                connection.execute(f"ALTER TABLE nodes ADD COLUMN {name} {declaration}")
        source_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(node_sources)").fetchall()
        }
        if "evidence_weight" not in source_columns:
            connection.execute(
                "ALTER TABLE node_sources ADD COLUMN evidence_weight REAL DEFAULT 1.0"
            )
        if "evidence" not in source_columns:
            connection.execute("ALTER TABLE node_sources ADD COLUMN evidence TEXT")
        connection.execute(
            "UPDATE nodes SET weight = 1.0 WHERE weight IS NULL"
        )
        connection.execute(
            "UPDATE node_sources SET evidence_weight = 1.0 WHERE evidence_weight IS NULL"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_graph_entity_embedding_column(path: Path) -> None:
    """增加兼容性状态列；向量表中的新鲜度元数据仍是权威来源。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(nodes)").fetchall()
        }
        if "has_entity_embedding" not in columns:
            connection.execute(
                "ALTER TABLE nodes ADD COLUMN has_entity_embedding INTEGER DEFAULT 0"
            )
        connection.execute(
            "UPDATE nodes SET has_entity_embedding = 0 "
            "WHERE has_entity_embedding IS NULL"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def _ensure_search_cache_columns(path: Path) -> None:
    """兼容早期搜索缓存草案，并补齐历史浏览所需字段。"""

    connection = _connect(path)
    try:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(search_cache)").fetchall()
        }
        additions = {
            "query_mode": "TEXT NOT NULL DEFAULT 'hybrid'",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
            "last_hit_at": "TEXT",
        }
        for name, declaration in additions.items():
            if name not in columns:
                connection.execute(
                    f"ALTER TABLE search_cache ADD COLUMN {name} {declaration}"
                )
        connection.execute(
            "UPDATE search_cache SET updated_at = created_at WHERE updated_at = ''"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_search_cache_recent "
            "ON search_cache(last_hit_at DESC, updated_at DESC)"
        )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


# 同一条件供章节投影、候选交集和显式锚点查询使用；仅有 direct 标签不算证据。
DIRECT_LINK_SQL = """cn.evidence_type='direct' AND cn.weight=1.0
    AND cn.char_start>=0 AND cn.char_end>cn.char_start
    AND cn.evidence_text<>'' AND length(cn.evidence_text)=cn.char_end-cn.char_start"""


_EVIDENCE_COLUMNS = {
    "section_id": "TEXT",
    "char_start": "INTEGER",
    "char_end": "INTEGER",
    "evidence_text": "TEXT",
    "evidence_type": "TEXT NOT NULL DEFAULT 'legacy'",
    "confidence": "REAL",
}


def _ensure_evidence(path: Path, *, graph: bool) -> None:
    from core.storage.node_terms import migrate_terms

    db = _connect(path)
    try:
        db.execute("BEGIN IMMEDIATE")
        tables = ("entity_mentions", "relation_mentions") if graph else ("chunks", "chunk_nodes")
        for table in tables:
            fields = _EVIDENCE_COLUMNS.copy()
            if table == "chunks":
                fields.update(source_ranges="TEXT", content_hash="TEXT")
            elif table == "chunk_nodes":
                fields["weight"] = "REAL NOT NULL DEFAULT 0.1"
            columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
            for name, declaration in fields.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
        if graph:
            db.execute("""
                CREATE VIEW IF NOT EXISTS document_nodes AS
                SELECT source_id, content_hash, node_id, 'document' AS evidence_type,
                       0.1 AS weight FROM node_sources
            """)
        else:
            db.execute("""
                CREATE INDEX IF NOT EXISTS idx_chunks_section
                ON chunks(source_id, content_hash, section_id, chunk_id)
            """)
            db.execute(f"""
                CREATE VIEW IF NOT EXISTS section_nodes AS
                SELECT DISTINCT c.source_id, c.content_hash, cn.section_id, cn.node_id,
                       'section' AS evidence_type, 0.5 AS weight
                FROM chunk_nodes cn JOIN chunks c USING(chunk_id)
                WHERE {DIRECT_LINK_SQL} AND cn.section_id IS NOT NULL
            """)
        db.commit()
        if graph:
            migrate_terms(db)
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def initialize_databases(
    data_dir: Path | str | None = None,
    settings: AppConfig | None = None,
) -> DatabasePaths:
    """幂等创建目录、权威 SQLite、搜索缓存、meta 和空重排缓存。"""

    active_settings = settings or load_config()
    from core.storage.contracts import require_lite

    require_lite(active_settings)
    resolved_data_dir = data_dir or active_settings.resolve_data_dir()
    paths = get_database_paths(resolved_data_dir)

    if (
        _is_db_schema_initialized(paths.sources_db)
        and _is_db_schema_initialized(paths.graph_db)
        and _is_db_schema_initialized(paths.rag_db)
        and _is_db_schema_initialized(paths.search_cache_db)
        and paths.graph_meta.exists()
        and paths.rag_meta.exists()
        and paths.rerank_cache.exists()
    ):
        _ensure_wal_mode(paths.sources_db)
        _ensure_wal_mode(paths.search_cache_db)
        return paths

    paths.graph_dir.mkdir(parents=True, exist_ok=True)
    paths.vector_index_dir.mkdir(parents=True, exist_ok=True)

    _initialize_sqlite(paths.sources_db, SOURCES_SCHEMA)
    _ensure_wal_mode(paths.sources_db)
    _initialize_sqlite(paths.graph_db, GRAPH_SCHEMA)
    _initialize_sqlite(paths.rag_db, RAG_SCHEMA)
    initialize_search_cache(paths)
    _ensure_source_origin_columns(paths.sources_db)
    _ensure_source_external_columns(paths.sources_db)
    _ensure_rag_vector_space_column(paths.rag_db)
    _ensure_rag_chunk_hierarchy_columns(paths.rag_db)
    with closing(_connect(paths.rag_db)) as connection:
        prepare_chunk_search(connection)
    _ensure_rag_entity_community_tables(paths.rag_db)
    _ensure_graph_phase10_columns(paths.graph_db)
    _ensure_graph_entity_embedding_column(paths.graph_db)
    _ensure_evidence(paths.graph_db, graph=True)
    _ensure_evidence(paths.rag_db, graph=False)
    migrate_facts(paths.graph_db, reconcile=False)

    _mark_db_schema_initialized(paths.sources_db)
    _mark_db_schema_initialized(paths.graph_db)
    _mark_db_schema_initialized(paths.rag_db)

    if not paths.graph_meta.exists():
        write_graph_meta(paths, default_graph_meta())
    if not paths.rag_meta.exists():
        write_rag_meta(paths, default_rag_meta(active_settings))
    paths.rerank_cache.touch(exist_ok=True)

    return paths


def initialize_search_cache(paths: DatabasePaths) -> None:
    """只初始化独立搜索缓存，不触碰 Graph/RAG 权威数据。"""

    if _is_db_schema_initialized(paths.search_cache_db):
        _ensure_wal_mode(paths.search_cache_db)
        return
    _initialize_sqlite(paths.search_cache_db, SEARCH_CACHE_SCHEMA)
    _ensure_wal_mode(paths.search_cache_db)
    _ensure_search_cache_columns(paths.search_cache_db)
    _mark_db_schema_initialized(paths.search_cache_db)


def _initialize_sqlite(path: Path, schema: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = _connect(path)
    try:
        connection.executescript(schema)
        connection.commit()
    finally:
        connection.close()
