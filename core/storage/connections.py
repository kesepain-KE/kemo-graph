from __future__ import annotations

import sqlite3
from pathlib import Path


from core.storage.paths import DatabasePaths

def connect_sources(paths: DatabasePaths) -> sqlite3.Connection:
    return _connect(paths.sources_db, paths.read_only)


def connect_search_cache(paths: DatabasePaths) -> sqlite3.Connection:
    return _connect(paths.search_cache_db, paths.read_only)


def connect_graph(paths: DatabasePaths) -> sqlite3.Connection:
    from core.storage.fulltext import load_simple
    from core.storage.node_terms import enable_term_writes

    connection = _connect(paths.graph_db, paths.read_only)
    if paths.read_only:
        return connection
    try:
        load_simple(connection)
        enable_term_writes(connection)
    except Exception:
        connection.close()
        raise
    return connection


def connect_rag(paths: DatabasePaths, *, file_temp_store: bool = False) -> sqlite3.Connection:
    from core.storage.chunk_index import register_chunk_writer

    connection = _connect(paths.rag_db, paths.read_only)
    try:
        # After FTS creates TEMP triggers, a transaction cannot switch temp_store.
        if file_temp_store:
            connection.execute("PRAGMA temp_store = FILE")
        if not paths.read_only:
            register_chunk_writer(connection)
        return connection
    except Exception:
        connection.close()
        raise


def rag_evidence_columns(db: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """旧只读快照的两张表可能分别升级，不依赖 PRAGMA 权限。"""
    chunks = db.execute("SELECT * FROM chunks LIMIT 0").description
    links = db.execute("SELECT * FROM chunk_nodes LIMIT 0").description
    return {c[0] for c in chunks}, {c[0] for c in links}


def _connect(path: Path, read_only: bool = False) -> sqlite3.Connection:
    connection = (
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        if read_only else sqlite3.connect(path)
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA temp_store = MEMORY")
    connection.execute("PRAGMA cache_size = -16384")
    connection.execute("PRAGMA mmap_size = 67108864")
    return connection
