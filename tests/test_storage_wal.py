from __future__ import annotations

import sqlite3
from contextlib import closing

from core.settings import AppConfig
from core.storage import connect_sources, initialize_databases
from core.storage import schema


def _journal_mode(path):
    with sqlite3.connect(path) as db:
        return str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()


def test_new_databases_only_sources_and_search_cache_use_wal(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())

    assert _journal_mode(paths.sources_db) == "wal"
    assert _journal_mode(paths.search_cache_db) == "wal"
    assert _journal_mode(paths.graph_db) == "delete"
    assert _journal_mode(paths.rag_db) == "delete"


def test_existing_delete_databases_upgrade_without_changing_rows(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())
    with closing(sqlite3.connect(paths.sources_db)) as db:
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash) "
            "VALUES ('s','original','relative','path','content')"
        )
        db.commit()
    with closing(sqlite3.connect(paths.search_cache_db)) as db:
        db.execute("BEGIN")
        db.execute(
            "INSERT INTO search_cache(cache_key,query_mode,query,normalized_query,"
            "params_json,result_json,state_hash,created_at,updated_at) "
            "VALUES ('k','hybrid','query','query','{}','{}','state','t','t')"
        )
        db.commit()
    for path in (paths.sources_db, paths.search_cache_db):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"

    with schema._SCHEMA_CACHE_LOCK:
        schema._WAL_MODE_DB_IDS.clear()
    initialize_databases(tmp_path, AppConfig())

    assert _journal_mode(paths.sources_db) == "wal"
    assert _journal_mode(paths.search_cache_db) == "wal"
    with closing(sqlite3.connect(paths.sources_db)) as db:
        assert db.execute("SELECT source_id,content_hash FROM sources").fetchall() == [("s", "content")]
    with closing(sqlite3.connect(paths.search_cache_db)) as db:
        assert db.execute("SELECT cache_key,result_json FROM search_cache").fetchall() == [("k", "{}")]


def test_repeated_initialization_does_not_reopen_wal_connections(tmp_path, monkeypatch):
    paths = initialize_databases(tmp_path, AppConfig())
    with schema._SCHEMA_CACHE_LOCK:
        schema._WAL_MODE_DB_IDS.clear()
    original = schema._connect
    calls = []

    def counted(path, read_only=False):
        calls.append((path, read_only))
        return original(path, read_only)

    monkeypatch.setattr(schema, "_connect", counted)
    initialize_databases(tmp_path, AppConfig())
    first = len(calls)
    initialize_databases(tmp_path, AppConfig())
    assert first == 2
    assert len(calls) == first


def test_wal_writer_and_reader_keep_busy_timeout(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())
    writer = connect_sources(paths)
    reader = connect_sources(paths)
    try:
        assert writer.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
        writer.execute(
            "INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash) "
            "VALUES ('s','original','relative','path','content')"
        )
        writer.commit()
        assert [tuple(row) for row in reader.execute("SELECT source_id FROM sources").fetchall()] == [("s",)]
    finally:
        reader.close()
        writer.close()
