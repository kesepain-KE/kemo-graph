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

    connection = _connect(paths.graph_db, paths.read_only)
    if paths.read_only:
        return connection
    try:
        load_simple(connection)
    except Exception:
        connection.close()
        raise
    return connection


def connect_rag(paths: DatabasePaths) -> sqlite3.Connection:
    return _connect(paths.rag_db, paths.read_only)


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
