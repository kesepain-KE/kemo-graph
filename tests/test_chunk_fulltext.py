from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import sqlite3
from types import SimpleNamespace

import pytest

from core.documents.query_planner import QueryPlan, QueryVariant
from core.rag.loading import _load_lexical_candidates
from core.service.views import evidence
from core.settings import AppConfig
from core.storage import connect_rag, connect_sources, get_database_paths, initialize_databases
from core.storage.chunk_index import index_state, prepare_chunk_search, short_token
from core.storage.chunk_search import EvidenceFilter, open_chunk_search


INSERT = "INSERT INTO chunks(chunk_id,source_id,chunk_index,content) VALUES(?,?,?,?)"
ROWS = [
    ("d", "b", 1, '知识图谱：COM21-A_1 a"b 100% C++ "OR"'),
    ("a", "a", 0, "知识 与 图谱 com2199 c# ÉCOLE"),
    ("c", "b", 1, "我的知识图谱以及xCoM21-a_1和中文。"),
    ("e", "c", None, 'foo.bar C++ a"b """ * OR NOT %_! 😀️ 😀😀😀'),
    ("b", "a", 2, "école embedded-id\0COM21 和如何 abc  DEF"),
    ("f", "d", 2, "知识图谱COM21 已过期"),
]


@pytest.fixture
def paths(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())
    with closing(connect_rag(paths)) as db, db:
        db.executemany(INSERT, ROWS)
        db.execute("""INSERT INTO embeddings(chunk_id,source_id,vector_blob,dimensions,model_name)
                      SELECT chunk_id,source_id,x'00',1,'test' FROM chunks WHERE chunk_id<>'a'""")
    with closing(connect_sources(paths)) as db, db:
        db.executemany("""INSERT INTO sources
            (source_id,original_path,relative_path,path_hash,content_hash,rag_hash,rag_status,source_updated_at)
            VALUES (?,'orig',?,?,'v1',?,'ready',?)""", [
            ("a","a.md","a","v1","2024-01-01T00:00:00Z"),
            ("b","b.md","b","v1","2026-01-01T08:00:00+08:00"),
            ("c","c.md","c","v1",None),
            ("d","d.md","d","v0",None),
        ])
    return paths


def ids(search, query, **kwargs):
    return [hit.chunk_id for hit in search.search(query, **kwargs)]


@pytest.mark.parametrize("read_only", [True, False])
def test_literal_pages_equal_reference(paths, read_only):
    terms = ["知识图谱", "知识图", "和如何", "com21", "M21-A_", "CoM21-A_1", "xCOM21",
             'a"b', '"""', '"OR"', "* OR NOT", "École", "éCOLE", "abc  DEF", "C++", "foo.bar",
             "中", "中文", "C#", "a", "%", "%_", "%_!", "😀😀😀", "😀", "d\0C", "COM22"]
    with closing(connect_rag(paths)) as db, open_chunk_search(replace(paths, read_only=read_only)) as search:
        for query in terms:
            expected = [r[0] for r in db.execute("""
                SELECT chunk_id FROM chunks WHERE instr(content,?) OR instr(lower(content),lower(?))
                ORDER BY source_id,chunk_index,chunk_id""", (query, query))]
            assert ids(search, query, limit=30) == expected, query
            assert ids(search, query, offset=1, limit=2) == expected[1:3], query
        assert ids(search, "知识图谱", limit=1) == ["c"]
        assert ids(search, "com21", source_id="b", limit=10) == ["c","d"]
        assert ids(search, "com21", limit=0) == []
        assert ids(search, "", limit=3) == ids(search, "  ", limit=3) == []
        with pytest.raises(ValueError):
            search.search("com21", limit=-1)


def test_plan_starts_with_match_then_rowid_recheck(paths):
    for opts in ({"embedded": True}, {"evidence": EvidenceFilter(None, None, True)}):
        with open_chunk_search(paths, **opts) as search:
            for term, index in [("COM21", "trigram"), ("知识图谱", "simple" if "embedded" in opts else "trigram"),
                                ("中", "short"), ("C#", "short")]:
                sql, params = search._statement(term, 2, 0, None)
                details = [r[3] for r in search.db.execute("EXPLAIN QUERY PLAN " + sql, params)]
                assert any(f"chunk_{index} VIRTUAL TABLE INDEX" in p and "M" in p.split(":")[-1]
                           for p in details), details
                assert any("SEARCH c USING INTEGER PRIMARY KEY" in p for p in details)
                assert not any(p.startswith(("SCAN c ", "SCAN s ", "SCAN e ")) for p in details)
                assert "instr(lower(c.content)" in sql
                assert any(("idx_embeddings_chunk" if "embedded" in opts else "SEARCH s USING") in p
                           for p in details)


def test_lexical_weights_dedup_and_embedding_filter(paths):
    def load(*terms):
        variants = tuple(QueryVariant(q, "rewrite", weight) for q, weight in terms)
        plan = QueryPlan("test", "", variants, (), "rule")
        return _load_lexical_candidates(SimpleNamespace(paths=paths), plan, limit=4)

    assert load(("中", 1), ("", 1), ("!", 1)) == []
    hits = load(("【ＣＯＭ２１】", 0.5), ("com21", 1), ("知识图谱", 1))
    assert [h.chunk_id for h in hits] == ["c","d","b"]
    assert [h.faiss_score for h in hits] == pytest.approx([0.91,0.91,0.905])
    assert hits[0].granularity == "medium" and hits[0].parent_chunk_id is None


def test_evidence_time_and_distinct_source_page(paths):
    opts = dict(query="COM21", since=None, until=None, include_unknown=True, limit=1)
    page = evidence(paths, **opts)
    assert page["has_more"] and page["items"][0]["chunk_id"] == "a"
    opts["since"] = datetime(2026,1,1,tzinfo=timezone.utc)
    page = evidence(paths, **opts)
    assert not page["has_more"] and page["items"][0]["chunk_id"] == "c"
    assert page["items"][0]["source_time"] == "2026-01-01T00:00:00+00:00"
    with open_chunk_search(paths, evidence=EvidenceFilter(None,None,True)) as s:
        assert ids(s, "COM21", limit=2, offset=1) == ["c"]
    opts["query"] = ""
    assert evidence(paths, **opts) == {"items": [], "has_more": False}


def test_update_rollback_delete_and_rowid_reuse(paths):
    with closing(connect_rag(paths)) as db:
        db.execute("UPDATE chunks SET content='已替换' WHERE chunk_id='f'")
        db.rollback()
        assert db.execute("SELECT rowid FROM chunk_trigram WHERE chunk_trigram MATCH '已过期'").fetchone()
        db.execute("UPDATE chunks SET content='已替换' WHERE chunk_id='f'")
        db.execute("DELETE FROM chunks WHERE source_id='d'")
        db.execute(INSERT, ("g","g",3,"新的设备号"))
        db.execute(INSERT.replace("INSERT", "INSERT OR REPLACE"), ("g","g",3,"第二个设备号"))
        db.commit()
        assert index_state(db) == (True, True)
        for table, term in [("chunk_simple","已替换"), ("chunk_trigram","已过期"),
                            ("chunk_short",short_token("替换")), ("chunk_short",short_token("新的"))]:
            assert not db.execute(f"SELECT rowid FROM {table} WHERE {table} MATCH ?", (term,)).fetchall()
        for table in ("chunk_trigram", "chunk_simple"):
            db.execute(f"INSERT INTO {table}({table},rank) VALUES('integrity-check',1)")
    with open_chunk_search(paths) as s:
        for q in ("替换","过期","已替换","已过期"):
            assert ids(s, q, limit=30) == []
        assert ids(s, "设备号", limit=2) == ["g"]


def test_file_temp_writer_replace_invalidates_old_evidence_and_postings(paths):
    from core.storage.connections import rag_evidence_columns

    with closing(connect_rag(paths, file_temp_store=True)) as db, db:
        chunks, links = rag_evidence_columns(db)
        assert {"source_ranges", "content_hash"} <= chunks and {"weight", "evidence_type"} <= links
        assert db.execute("PRAGMA temp_store").fetchone()[0] == 1
        assert db.execute("PRAGMA recursive_triggers").fetchone()[0] == 1
        db.execute("BEGIN IMMEDIATE")
        db.execute(INSERT, ("z", "a", 3, "旧设备号"))
        db.execute("""
            INSERT INTO chunk_nodes(chunk_id,node_id,char_start,char_end,evidence_text,evidence_type,weight)
            VALUES('z','n',0,4,'旧设备号','direct',1)
        """)
        db.execute(INSERT.replace("INSERT", "INSERT OR REPLACE"), ("z", "a", 3, "新序列号"))
        assert not db.execute("SELECT 1 FROM chunk_nodes WHERE chunk_id='z'").fetchone()
        assert index_state(db) == (True, True)
        for table, old, new in (("chunk_simple", "旧设备号", "新序列号"),
                                ("chunk_trigram", "旧设备号", "新序列号"),
                                ("chunk_short", short_token("旧设"), short_token("新序"))):
            sql = f"SELECT rowid FROM {table} WHERE {table} MATCH ?"
            assert not db.execute(sql, (old,)).fetchall()
            assert db.execute(sql, (new,)).fetchall()
    with open_chunk_search(replace(paths, read_only=True)) as search:
        assert ids(search, "新序列号", limit=2) == ["z"]
        assert ids(search, "旧设备号", limit=2) == []


def test_raw_writer_invalidates_auxiliary_until_rebuild(paths):
    with closing(sqlite3.connect(paths.rag_db)) as db, db:
        db.execute(INSERT, ("z","z",7,"设备编号ZYX-1"))
    with closing(connect_rag(paths)) as db, db:
        db.execute(INSERT, ("y","y",8,"设备编号ZYX-2"))
        assert index_state(db) == (True, False)
    with open_chunk_search(paths) as s:
        assert ids(s, "设备编号", limit=5) == ids(s, "编号", limit=5) == ["y","z"]
    with closing(connect_rag(paths)) as db:
        prepare_chunk_search(db)
        assert index_state(db) == (True, True)
        prepare_chunk_search(db, rebuild=True)
    with open_chunk_search(paths) as s:
        assert ids(s, "编号", limit=5) == ids(s, "ZYX-", limit=5) == ["y","z"]


def test_old_portable_and_interrupted_migration(tmp_path):
    paths = get_database_paths(tmp_path)
    paths.rag_dir.mkdir()
    with closing(sqlite3.connect(paths.rag_db)) as db, db:
        db.execute("CREATE TABLE chunks(chunk_id TEXT PRIMARY KEY,source_id TEXT,chunk_index INTEGER,content TEXT)")
        db.executemany(INSERT, ROWS)
    before = paths.rag_db.read_bytes()
    with open_chunk_search(replace(paths, read_only=True)) as s:
        assert ids(s, "COM21", limit=2) == ["a", "b"]
    assert paths.rag_db.read_bytes() == before
    with closing(sqlite3.connect(paths.rag_db)) as db:
        def interrupt(action, name, *args):
            if action == sqlite3.SQLITE_INSERT and name == "chunk_short":
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        db.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError, match="authorized"):
            prepare_chunk_search(db)
        # 3.10 不支持用 None 取消授权回调；后续检查在同一连接上放行。
        db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
        assert not db.in_transaction and index_state(db) == (False,False)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'chunk_trigram%'").fetchall()
    initialize_databases(tmp_path, AppConfig())
    with closing(connect_rag(paths)) as db:
        assert index_state(db) == (True,True)
        changes = db.total_changes
        prepare_chunk_search(db)
        assert db.total_changes == changes
        db.set_authorizer(interrupt)
        with pytest.raises(sqlite3.DatabaseError):
            prepare_chunk_search(db, rebuild=True)
        assert not db.in_transaction
    with open_chunk_search(paths) as s:
        for q in ("知识图谱", "XCOM21", "图谱"):
            assert ids(s, q, limit=10)
