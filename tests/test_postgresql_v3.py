"""Offline v3: real dispatcher, SQLite DDL subset and explicit PG-only doubles. No server."""
from contextlib import closing
import hashlib
import re
import sqlite3

import pytest

from test_postgresql_v2 import Offline, PG, TABLE_ORDER, _columns, _foreign_keys, _indexes, _version
from core.storage.contracts import StorageError
from core.storage.postgresql import schema

V3 = (PG / "v3.sql").read_text(encoding="utf-8")
K = "kind,point_id,space_id,model,dimensions"
KINDS = ("embeddings", "entity_embeddings", "community_embeddings")
SIDE_TABLES = {"graph_origins", "node_order", "edge_order", "vector_space_state",
               "vector_dispatch", "maintenance_period_results"}


class OfflineV3(Offline):
    def __init__(self, db):
        super().__init__(db)
        db.create_function("octet_length", 1, lambda s: len(s.encode()) if isinstance(s, str) else len(s))
        db.execute("CREATE TEMP TABLE pg_sequences(schemaname, sequencename, last_value, max_value)")
        self.applied = []

    def execute(self, sql, args=()):
        if sql == V3:
            return self._v3()
        if isinstance(sql, str) and sql.startswith("INSERT INTO schema_version"):
            self.applied.append(args[0])
        return super().execute(sql, args)

    def _ddl(self, sql):
        super()._ddl(sql)
        if "CREATE TABLE vector_outbox" in sql:
            super()._ddl(sql[sql.index("CREATE TABLE vector_outbox"):sql.index("CREATE FUNCTION project_vector")])

    def _v3(self):
        # Execute the actual SELECTs in IF EXISTS. PostgreSQL catalog and lock syntax are static checks.
        script = re.sub(r"--[^\n]*", "", V3)
        for part in re.split(r"(DO \$\w+\$.*?\$\w+\$;)", script, flags=re.S):
            if part.startswith("DO "):
                guards = re.findall(r"IF EXISTS \((.*?)\) THEN\s+RAISE EXCEPTION '([^']+)'", part, re.S)
                assert len(guards) == (2 if "$preflight$" in part else 3)
                for query, message in guards:
                    query = query.replace("current_setting('block_size')::integer", "8192")
                    query = query.replace("current_schema", "'offline'")
                    query = query.replace("position(decode('00','hex') IN convert_to(key_text, 'UTF8'))",
                                          "instr(CAST(key_text AS BLOB), x'00')")
                    if self.db.execute(query).fetchone():
                        raise StorageError(message)
                continue
            for stmt in map(str.strip, part.split(";")):
                if stmt.startswith("ALTER TABLE"):
                    if "DROP CONSTRAINT" in stmt:
                        self._switch_fk(stmt.split()[2])
                elif stmt and not stmt.startswith("LOCK TABLE"):
                    self._statement(stmt)

    def _statement(self, stmt):
        self.db.execute(stmt)

    def _switch_fk(self, table):
        # SQLite cannot ALTER a foreign key. Rebuild only the two in-memory leaf tables.
        ddl, *indexes = [r[0] for r in self.db.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name=? AND sql IS NOT NULL ORDER BY type DESC", (table,))]
        self.db.execute(f"ALTER TABLE {table} RENAME TO old_links")
        self.db.execute(ddl.replace("REFERENCES sources(source_id) ON DELETE CASCADE",
                                    "REFERENCES graph_origins(source_id) ON DELETE RESTRICT"))
        self.db.execute(f"INSERT INTO {table} SELECT * FROM old_links")
        self.db.execute("DROP TABLE old_links")
        for index in indexes:
            self.db.execute(index)


@pytest.fixture
def target():
    with closing(sqlite3.connect(":memory:")) as db:
        yield OfflineV3(db)


def _seed(target, version=2):
    schema.migrate(target, target.schema, target_version=version)
    with target.db as db:
        db.execute("INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash) "
                   "VALUES ('doc','p','p','p','h'), ('unbound','q','q','q','h')")
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('乙','k',''), ('a','k',''), ('Z','k','')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,target_node_id,relation) "
                   "VALUES ('z','乙','a','r'), ('A','Z','a','r')")
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('a','doc','h')")
        db.execute("INSERT INTO edge_sources(edge_id,source_id,content_hash) VALUES ('z','doc','h')")
        db.execute("INSERT INTO vector_outbox(kind,point_id,space_id,model,dimensions,generation,deleted) "
                   "VALUES ('embeddings',1,'s','m',3,7,true)")


@pytest.fixture
def upgraded(target):
    _seed(target)
    schema.migrate(target, target.schema)
    return target.db


def _rows(db, sql):
    return [tuple(r) for r in db.execute(sql)]


def test_frozen_scripts_and_catalog():
    for version, digest in enumerate((
        "c0bb44590dec2317f1a3426e9da25ae76380a24ad36085778669cc721e2a3504",
        "b46c795c65da8adf458e1be9f55ae118a44611f1a34a4b17586e71d29deee0e7",
    ), 1):
        assert hashlib.sha256((PG / f"v{version}.sql").read_bytes()).hexdigest() == digest
    assert len(TABLE_ORDER) == 24 and SIDE_TABLES.isdisjoint(TABLE_ORDER)
    assert set(re.findall(r"CREATE TABLE (\w+)", V3)) == SIDE_TABLES
    assert "project_vector" not in V3 and "CREATE TRIGGER" not in V3
    assert 'source_id TEXT COLLATE "C" PRIMARY KEY' in V3
    assert "IN SHARE ROW EXCLUSIVE MODE" in V3
    assert "c.confrelid='sources'::regclass" in V3 and "c.convalidated" in V3
    assert "c.conkey=ARRAY[child.attnum] AND c.confkey=ARRAY[parent.attnum]" in V3
    tables = ("node_sources", "edge_sources")
    for table in tables:
        assert f"('{table}'::regclass, '{table}_source_id_fkey')" in V3
    assert re.findall(r"ALTER TABLE .*?;", " ".join(V3.split())) == [
        *(f"ALTER TABLE {t} ADD CONSTRAINT {t}_origin_fkey FOREIGN KEY (source_id) "
          "REFERENCES graph_origins(source_id) ON DELETE RESTRICT NOT VALID;" for t in tables),
        *(f"ALTER TABLE {t} VALIDATE CONSTRAINT {t}_origin_fkey;" for t in tables),
        *(f"ALTER TABLE {t} DROP CONSTRAINT {t}_source_id_fkey;" for t in tables),
    ]


@pytest.mark.parametrize("start", [0, 1, 2])
def test_offline_upgrade_matrix_and_repeat(target, start):
    if start:
        _seed(target, start)
        assert _version(target) == start and target.applied == list(range(1, start + 1))
        assert not _columns(target.db, "graph_origins")
        assert bool(_columns(target.db, "source_scan")) == (start == 2)
        assert len(target.triggers) == (24 if start == 1 else 27)
        schema.migrate(target, target.schema, target_version=start)
        assert len(target.triggers) == (24 if start == 1 else 27)
    target.applied.clear()
    schema.migrate(target, target.schema)
    assert target.applied == list(range(start + 1, 4)) and _version(target) == 3
    assert len(target.triggers) == 27
    assert target.db.execute("SELECT count(*) FROM edge_order").fetchone()[0] == (2 if start else 0)
    before = list(target.db.iterdump())
    for version in (None, 3):
        schema.migrate(target, target.schema, target_version=version)
    assert target.applied == list(range(start + 1, 4)) and len(target.triggers) == 27
    assert list(target.db.iterdump()) == before
    assert target.locks == [(target.schema,)] * (5 if start else 3)


def test_versions_and_schema_rejected(target):
    for version in (0, -1, 4, True, 2.0, "2"):
        with pytest.raises(ValueError, match="版本"):
            schema.migrate(target, target.schema, target_version=version)
    for name in ("public", "kg_" + "f" * 39, target.schema + ",public"):
        with pytest.raises(ValueError, match="schema"):
            schema.migrate(target, name)
    assert not target.locks
    schema.migrate(target, target.schema)
    for version in (1, 2):
        with pytest.raises(StorageError, match="版本"):
            schema.migrate(target, target.schema, target_version=version)
    assert _version(target) == 3
    for version in (0, 4):
        with target.db as db:
            db.execute("UPDATE schema_version SET version=?", (version,))
        with pytest.raises(StorageError, match="版本"):
            schema.migrate(target, target.schema)
        assert _version(target) == version


@pytest.mark.parametrize("start", [0, 1, 2])
@pytest.mark.parametrize("failure", ["index", "version"])
def test_offline_atomic_rollback(target, monkeypatch, start, failure):
    if start:
        _seed(target, start)
    before = list(target.db.iterdump())
    execute = target.execute

    def fail(sql, args=()):
        result = execute(sql, args)
        if args == (3,):
            assert _version(target) == 3
            raise InterruptedError()
        return result

    with monkeypatch.context() as patch:
        if failure == "version":
            patch.setattr(target, "execute", fail)
        else:
            patch.setattr(target, "_statement", lambda stmt: target.db.execute(
                stmt.replace("ON nodes(keyword COLLATE", "ON nodes(missing_key COLLATE")))
        with pytest.raises(InterruptedError if failure == "version" else sqlite3.OperationalError):
            schema.migrate(target, target.schema)
    assert list(target.db.iterdump()) == before
    schema.migrate(target, target.schema)
    assert _version(target) == 3


@pytest.mark.parametrize("table", ["graph_origins", "node_order", "edge_order"])
def test_anti_join_detects_missing_backfill(target, monkeypatch, table):
    _seed(target)
    run = target._statement
    monkeypatch.setattr(target, "_statement", lambda stmt: None if stmt.startswith(f"INSERT INTO {table}") else run(stmt))
    with pytest.raises(StorageError, match=f"incomplete {table}"):
        schema.migrate(target, target.schema)
    assert _version(target) == 2 and not _columns(target.db, "graph_origins")


@pytest.mark.parametrize("damage,message", [
    ("UPDATE nodes SET keyword='x'||char(0)||'y'", "NUL"),
    ("UPDATE nodes SET keyword=replace(hex(zeroblob(500)),'0','中')", "oversized"),
    ("INSERT INTO fact_versions(fact_id,kind,subject_id,source_id,lineage_key,content_hash,recorded_basis) "
     "VALUES (9223372036854775807,'node','a','doc','a','h','migration')", "BIGINT"),
    ("INSERT INTO pg_sequences VALUES ('offline','community_embeddings_vector_id_seq',99,99)", "BIGINT"),
])
def test_offline_preflight(target, damage, message):
    _seed(target)
    with target.db as db:
        db.execute(damage)
    with pytest.raises(StorageError, match=message):
        schema.migrate(target, target.schema)
    assert _version(target) == 2 and not _columns(db, "graph_origins")


def test_origins_union_and_manual_links(upgraded):
    db = upgraded
    assert _rows(db, "SELECT source_id FROM graph_origins ORDER BY 1") == [("doc",), ("unbound",)]
    # Feed the real UNION synthetic inputs that a validated v2 document FK cannot itself represent.
    union = V3.split("INSERT INTO graph_origins(source_id)")[1].split(";")[0]
    assert _rows(db, """WITH sources(source_id) AS (VALUES ('doc')),
        node_sources(source_id) AS (VALUES ('manual'), ('doc')),
        edge_sources(source_id) AS (VALUES ('another'), ('manual')) """ + union + " ORDER BY 1") == [
        ("another",), ("doc",), ("manual",)]
    with db:
        db.execute("INSERT INTO graph_origins VALUES ('manual'), ('another')")
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('Z','manual','h')")
        db.execute("INSERT INTO edge_sources(edge_id,source_id,content_hash) VALUES ('A','another','h')")
    for table, owner, key, origin in (("node_sources", "nodes", "node_id", "manual"),
                                      ("edge_sources", "edges", "edge_id", "another")):
        assert _foreign_keys(db, table) == {
            (0, owner, key, key, "NO ACTION", "CASCADE"),
            (0, "graph_origins", "source_id", "source_id", "NO ACTION", "RESTRICT")}
        assert _rows(db, f"SELECT library_path FROM {table} LEFT JOIN sources USING(source_id) "
                         f"WHERE source_id='{origin}'") == [(None,)]
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute("DELETE FROM graph_origins WHERE source_id=?", (origin,))
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(f"UPDATE {table} SET source_id='missing' WHERE source_id=?", (origin,))
    assert _rows(db, "SELECT source_id FROM sources ORDER BY 1") == [("doc",), ("unbound",)]
    for table in ("source_scan", "source_build_steps", "entity_mentions", "relation_mentions", "chunks", "embeddings"):
        assert (0, "sources", "source_id", "source_id", "NO ACTION", "CASCADE") in _foreign_keys(db, table)
    with pytest.raises(sqlite3.IntegrityError), db:
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES ('c','manual','body')")
    with db:
        db.execute("DELETE FROM sources WHERE source_id='doc'")
    for table in ("node_sources", "edge_sources"):
        assert _rows(db, f"SELECT count(*) FROM {table} WHERE source_id='doc'") == [(1,)]


def test_stable_positions_and_cascade(upgraded):
    db = upgraded
    assert _rows(db, "SELECT * FROM node_order ORDER BY pos") == [("Z", 1), ("a", 2), ("乙", 3)]
    assert _rows(db, "SELECT * FROM edge_order ORDER BY pos") == [("A", "Z", "a", 1), ("z", "乙", "a", 2)]
    for table, owner, key in (("node_order", "nodes", "node_id"), ("edge_order", "edges", "edge_id")):
        assert _foreign_keys(db, table) == {(0, owner, key, key, "NO ACTION", "CASCADE")}
        for change in ("pos=1", "pos=0", f"{key}='missing'"):
            with pytest.raises(sqlite3.IntegrityError), db:
                db.execute(f"UPDATE {table} SET {change} WHERE pos=2")
    with db:
        db.execute("DELETE FROM nodes WHERE node_id='乙'")
    assert _rows(db, "SELECT pos FROM node_order ORDER BY 1") == [(1,), (2,)]
    for table in ("edges", "edge_order", "edge_sources"):
        assert not _rows(db, f"SELECT * FROM {table} WHERE edge_id='z'")


def test_side_table_columns_and_keys(upgraded):
    # Types, order, nullability and ordered PK, independent of the migration SQL.
    expected = {
        "graph_origins": ("source_id", "source_id"),
        "node_order": ("node_id pos", "node_id"),
        "edge_order": ("edge_id src dst pos", "edge_id"),
        "vector_space_state": ("store kind space_id model dimensions metric normalization physical_collection "
                               "epoch state updated_at", "store kind epoch"),
        "vector_dispatch": ("kind point_id space_id model dimensions generation deleted epoch attempt state "
                            "tries next_at claimed_at finished_at error",
                            "kind point_id space_id model dimensions epoch generation attempt"),
        "maintenance_period_results": ("store period bucket result_json created_at", "store period bucket"),
    }
    kinds = {"pos": "BIGINT", "point_id": "BIGINT", "generation": "BIGINT", "epoch": "BIGINT",
             "dimensions": "INTEGER", "tries": "INTEGER", "deleted": "BOOLEAN", "result_json": "JSONB"}
    for table, (columns, primary) in expected.items():
        actual = _columns(upgraded, table)
        assert list(actual) == columns.split()
        assert [c for c in sorted(actual, key=lambda c: actual[c][3]) if actual[c][3]] == primary.split()
        for name, (kind, required, _, _) in actual.items():
            assert kind == ("TIMESTAMPTZ" if name.endswith("_at") else kinds.get(name, "TEXT"))
            assert required == (name not in {"claimed_at", "finished_at", "error"})


def test_exact_index_contract(upgraded):
    expected = {
        "idx_edge_order_src": ("edge_order", 0, "src,pos", ""),
        "idx_edge_order_dst": ("edge_order", 0, "dst,pos", ""),
        "idx_edges_src_dst_id": ("edges", 0, "source_node_id,target_node_id,edge_id", ""),
        "idx_edges_dst_src_id": ("edges", 0, "target_node_id,source_node_id,edge_id", ""),
        "idx_edges_src_id_dst": ("edges", 0, "source_node_id,edge_id,target_node_id", ""),
        "idx_nodes_binary_order": ("nodes", 0, "keyword,node_id", ""),
        "idx_chunk_nodes_direct": ("chunk_nodes", 0, "node_id,section_id,chunk_id",
                                   "evidence_type='direct'ANDweight=1.0"),
        "idx_vector_space_active": ("vector_space_state", 1, "store,kind", "state='active'"),
        "idx_vector_dispatch_active": ("vector_dispatch", 1, K + ",epoch,generation", "finished_atISNULL"),
        "idx_vector_dispatch_due": ("vector_dispatch", 0, "next_at,kind,point_id", "stateIN('pending','retry')"),
    }
    assert set(re.findall(r"^CREATE (?:UNIQUE )?INDEX (\w+)", V3, re.M)) == set(expected)
    for name, (table, unique, cols, predicate) in expected.items():
        assert (name, unique, tuple((col, 0) for col in cols.split(",")), predicate) in set(_indexes(upgraded, table))
    assert 'nodes(keyword COLLATE "C", node_id)' in V3
    assert ("idx_nodes_order", 0, ((None, 0), ("node_id", 0)), "") in set(_indexes(upgraded, "nodes"))


def test_space_epochs_and_isolation(upgraded):
    db = upgraded

    def insert(kind, epoch, collection, state="active", space="s"):
        db.execute("INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,physical_collection,epoch,state)"
                   " VALUES ('store',?,?,'m',3,?,?,?)", (kind, space, collection, epoch, state))

    with db:
        for kind in KINDS:
            insert(kind, 1, kind)
        insert("embeddings", 2, "next", "building", "s2")
    with pytest.raises(sqlite3.IntegrityError), db:
        insert("embeddings", 3, "third", space="s3")
    with pytest.raises(sqlite3.IntegrityError), db:
        insert("embeddings", 3, "next", state="building")
    for change in ("store=' '", "kind='invalid'", "space_id=' Unknown '", "model=''", "dimensions=0",
                   "metric='Cosine'", "normalization='unit'", "physical_collection=''", "epoch=0", "state='bad'"):
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(f"UPDATE vector_space_state SET {change} WHERE epoch=2")
    with db:
        db.execute("UPDATE vector_space_state SET state='retired' WHERE physical_collection='embeddings'")
        db.execute("UPDATE vector_space_state SET state='active' WHERE epoch=2")
    assert _rows(db, "SELECT metric,normalization FROM vector_space_state WHERE epoch=2") == [("Dot", "none")]


def test_dispatch_excludes_unresolved_attempts_and_retains_tombstone(upgraded):
    db = upgraded
    before = _rows(db, "SELECT * FROM vector_outbox")
    assert before == [("embeddings", 1, "s", "m", 3, "Dot", "none", 7, 0, 1)]

    def ticket(attempt, epoch=1, generation=7):
        db.execute(f"INSERT INTO vector_dispatch({K},generation,deleted,epoch,attempt,state) "
                   "VALUES ('embeddings',1,'s','m',3,?,true,?,?,'pending')", (generation, epoch, attempt))

    with db:
        ticket("a")
        ticket("a", epoch=2)
        ticket("a", generation=6)
    for state in ("pending", "claimed", "retry", "blocked"):
        with db:
            db.execute("UPDATE vector_dispatch SET state=?, claimed_at=CURRENT_TIMESTAMP", (state,))
        with pytest.raises(sqlite3.IntegrityError), db:
            ticket("b")
    for change in ("tries=-1", "epoch=0", "generation=0", "attempt=' '", "state='bad'", "state='done'",
                   "state='claimed', claimed_at=NULL", "finished_at=CURRENT_TIMESTAMP", "point_id=2"):
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(f"UPDATE vector_dispatch SET {change} WHERE epoch=1 AND generation=7")
    with db:
        db.execute("UPDATE vector_dispatch SET state='done',finished_at=CURRENT_TIMESTAMP "
                   "WHERE epoch=1 AND generation=7")
        ticket("b")
    assert _rows(db, "SELECT count(*) FROM vector_dispatch") == [(4,)]
    assert _rows(db, "SELECT * FROM vector_outbox") == before


def test_period_result_key(upgraded):
    db = upgraded
    insert = "INSERT INTO maintenance_period_results(store,period,bucket,result_json) VALUES (?,?,?,'{}')"
    with db:
        db.executemany(insert, [("s", "daily", "b"), ("s", "weekly", "b"), ("s", "daily", "c"), ("t", "daily", "b")])
    for row in (("s", "daily", "b"), ("s", "bad", "b"), ("s", "daily", " "), ("", "daily", "b")):
        with pytest.raises(sqlite3.IntegrityError), db:
            db.execute(insert, row)
    assert _rows(db, "SELECT count(created_at) FROM maintenance_period_results") == [(4,)]
