"""默认只跑 Lite 和内存契约；live 需显式指定隔离服务。"""
from dataclasses import replace
from contextlib import ExitStack
import os
import sqlite3
import struct
from uuid import uuid4

import pytest

from core.settings import AppConfig, ConfigLoadError, load_config
from core.storage import connect_graph, initialize_databases
from core.storage.contracts import ProjectionPending, RevisionChanged, Space, StorageError, TABLES
from core.storage.facade import open_storage

HEAVY = AppConfig(storage={"backend": "postgresql"})
LIVE = pytest.mark.skipif(os.getenv("KG_TEST_LIVE") != "1", reason="需要专用 Heavy scratch")
VECTOR = [1.0] + [0.0] * 4095


def test_selection(tmp_path, monkeypatch):
    from core.service.context import ServiceContext

    assert "storage" not in AppConfig().model_dump(mode="json")
    config = tmp_path / "test.yaml"
    config.write_text("storage: {backend: postgresql}\n", encoding="utf-8")
    assert load_config(config) == HEAVY
    for value in ["{backend: invalid}", "{backend: postgresql, pool_size: 0}", "null"]:
        config = tmp_path / f"{uuid4().hex}.yaml"
        config.write_text(f"storage: {value}", encoding="utf-8")
        with pytest.raises(ConfigLoadError):
            load_config(config)
    root = tmp_path / "no_fallback"
    monkeypatch.delenv("KEMO_GRAPH_PG_DSN", raising=False)
    with pytest.raises(StorageError):
        initialize_databases(root, HEAVY)
    with pytest.raises(StorageError):
        ServiceContext(settings=HEAVY, data_dir=root)
    with pytest.raises(StorageError), open_storage(HEAVY, root):
        pytest.fail()
    assert not root.exists()


def _pages(store):
    with store.transaction("graph") as tx:
        for key, name in [("b", "ABC"), ("a", "abc"), ("n", "中文"), ("m", "Ä"), ("o", "ä")]:
            tx.add_node(key, name, "摘要")
        assert tx.get("graph", "b")["created_at"].endswith("+00:00")
    first = store.nodes(1)
    assert first.nodes[0]["node_id"] == "a"
    assert store.nodes(2, after=first.after) == store.nodes(2, offset=1, expected=first.revision)
    assert [n["node_id"] for n in store.nodes(8).nodes] == ["a", "b", "m", "o", "n"]
    with store.transaction("graph") as tx:
        tx.add_node("z", "zzz", "summary")
    for args in ({"after": first.after}, {"expected": first.revision}):
        with pytest.raises(RevisionChanged, match="GRAPH_CHANGED"):
            store.nodes(1, **args)


def test_lite(tmp_path):
    from core.graph.search import prepare_node_search

    with open_storage(AppConfig(), tmp_path) as store:
        with connect_graph(store.paths) as db:
            prepare_node_search(db)
        db.close()
        _pages(store)
        before = store.revisions()
        with pytest.raises(StorageError), store.transaction("graph") as tx:
            tx.add_node("rollback", "bad", "bad")
            tx.add_chunk("x", "y", "z", 1)
        assert before == store.revisions()
        with connect_graph(store.paths) as db:
            plan = db.execute("""EXPLAIN QUERY PLAN SELECT * FROM nodes WHERE keyword COLLATE NOCASE >= ?
                AND (keyword COLLATE NOCASE,node_id) > (?,?) ORDER BY keyword COLLATE NOCASE,node_id LIMIT 5""",
                              ("abc", "abc", "a")).fetchall()
            assert "SEARCH nodes USING INDEX idx_nodes_order" in plan[0]["detail"]
            print("SQLite keyset:", plan[0]["detail"])
            db.execute("UPDATE nodes SET summary='new' WHERE node_id='z'")
        db.close()
        with sqlite3.connect(store.paths.rag_db) as db:
            plan = db.execute("EXPLAIN QUERY PLAN SELECT vector_id,vector_space_id FROM embeddings").fetchall()
            assert "COVERING INDEX idx_embeddings_space" in str(plan)
            print("SQLite space:", plan)
            db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES ('c','s','text')")
            db.execute("""INSERT INTO embeddings(chunk_id,source_id,vector_blob,dimensions,model_name,vector_space_id)
                       VALUES ('c','s',?,1,'test','local')""", (struct.pack("<f", 1),))
        db.close()
        assert store.revisions().graph > before.graph
        assert store.revisions().vector > before.vector
        revision = store.revisions()
        space = Space(revision.store, "embeddings", "s", "m", 1)
        key = revision.cache_key(space, {"q": "中文"})
        assert key != revision.cache_key(space, {"q": "other"})
        assert key != revision.cache_key(replace(space, model="new"), {"q": "中文"})
        assert key != before.cache_key(space, {"q": "中文"})
    with open_storage(AppConfig(), tmp_path) as reopened:
        assert reopened.revisions() == revision


def test_qdrant_contract():
    qdrant = pytest.importorskip("qdrant_client")
    from core.storage.qdrant import QdrantIndex

    client = qdrant.QdrantClient(":memory:")
    try:
        index = QdrantIndex(client)
        space = Space("s", "embeddings", "test", "m", 4096)
        for variant in (replace(space, model="a"), replace(space, dimensions=3),
                        replace(space, space_id="b"), replace(space, store="other")):
            assert space.collection != variant.collection
        with pytest.raises(ValueError):
            replace(space, metric="Cosine")
        with pytest.raises(ValueError):
            replace(space, normalization="l2")
        with pytest.raises(ValueError):
            index.upsert(space, 3, [0], {})
        index.upsert(space, 3, VECTOR, {"source_id": "old"})
        index.upsert(space, 3, VECTOR, {"source_id": "new"})
        assert index.get(space, 3) == {"source_id": "new"}
        assert index.search(space, VECTOR, 2, {"source_id": "old"}) == []
        assert index.search(space, VECTOR, 2, {"source_id": "new"})[0]["id"] == 3
        index.delete(space, 3)
        assert index.get(space, 3) is None
        other = replace(space, model="m2")
        client.create_collection(other.collection, vectors_config=qdrant.models.VectorParams(
            size=4096, distance=qdrant.models.Distance.DOT))
        with pytest.raises(StorageError):
            index.upsert(other, 1, VECTOR, {})
    finally:
        client.close()


@pytest.fixture
def live(tmp_path, monkeypatch):
    from core.storage.postgresql import schema
    from psycopg.conninfo import conninfo_to_dict
    from urllib.parse import urlsplit

    dsn = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"])
    assert set(dsn) == {"host", "port", "dbname", "user"}
    assert (dsn["host"], dsn["port"], dsn["dbname"], dsn["user"]) == (
        "127.0.0.1", "55433", "kemo_graph_test", "kemo_test")
    url = urlsplit(os.environ["KEMO_GRAPH_QDRANT_URL"])
    assert url.scheme == "http" and url.port == 56335 and url.hostname == "172.31.242.173"
    assert not os.getenv("KEMO_GRAPH_QDRANT_API_KEY")
    root = tmp_path / uuid4().hex
    with ExitStack() as stack:
        # Existing live coverage is intentionally frozen on v2.  Restore the
        # complete migration list before yielding; the store remains managed
        # by the outer ExitStack for the whole test.
        with monkeypatch.context() as patch:
            patch.setattr(schema, "_MIGRATIONS", schema._MIGRATIONS[:2])
            store = stack.enter_context(open_storage(HEAVY, root))
        with store.connection() as db:
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 2
            print(store.schema, db.execute("SHOW server_version").fetchone(), store.index.client.info().version)
        yield store, root


@LIVE
def test_pg_transactions_and_plans(live):
    import psycopg

    store, root = live
    _pages(store)
    before = store.revisions()
    with pytest.raises(psycopg.errors.UniqueViolation), store.transaction() as tx:
        tx.add_source("s", "a", "a", "h", "c")
        tx.add_chunk("c", "s", "body", 0)
        tx.add_node("z", "duplicate", "invalid")
    assert store.revisions() == before
    with store.connection() as db:
        assert db.execute("SELECT count(*) n FROM sources").fetchone()["n"] == 0
        db.execute("""INSERT INTO nodes(node_id,keyword,summary)
            SELECT i::text, lpad(i::text,6,'0'),'test' FROM generate_series(1,5000) i""")
        db.execute("""INSERT INTO edges(edge_id,source_node_id,relation,target_node_id)
            SELECT i::text,i::text,'r',(i+1)::text FROM generate_series(1,4999) i""")
        db.execute("ANALYZE nodes")
        db.execute("ANALYZE edges")
        plans = {
            "idx_nodes_order": """SELECT * FROM nodes WHERE (lower(keyword),node_id) >
                (lower('004000' COLLATE "C"),'4000') ORDER BY lower(keyword),node_id LIMIT 10""",
            "idx_edges_source_relation": """SELECT edge_id FROM edges WHERE source_node_id='3'
                AND relation='r' ORDER BY edge_id LIMIT 10""",
            "idx_edges_target_relation": """SELECT edge_id FROM edges WHERE target_node_id='3'
                AND relation='r' ORDER BY edge_id LIMIT 10""",
        }
        for index, query in plans.items():
            plan = db.execute("EXPLAIN (ANALYZE,BUFFERS) " + query).fetchall()
            print(plan)
            assert index in str(plan) and "Index Cond" in str(plan) and "Sort Key" not in str(plan)
    with open_storage(HEAVY, root) as reopened:
        assert reopened.revisions() == store.revisions()
        assert reopened.nodes(10, after=store.nodes(4000).after) == store.nodes(10, offset=4000)
    assert not root.exists()


@LIVE
def test_live_replay(live, monkeypatch):
    import faiss
    import numpy as np

    store, _ = live
    initial = store.revisions()
    space = Space(initial.store, "embeddings", "integration", "test", 4096)
    other = [0.25] + VECTOR[:-1]
    with store.transaction() as tx:
        tx.add_source("s", "docs/a", "a", "ph", "ch")
        tx.add_chunk("c", "s", "body", 0)
        tx.add_chunk("d", "s", "body", 1)
        first = tx.add_vector(space, "c", VECTOR)
        second = tx.add_vector(space, "d", other)
    version = store.revisions()
    assert version.sources > initial.sources and version.rag > initial.rag and version.vector > initial.vector
    original = store.index.upsert

    def lose_ack(*args):
        original(*args)
        raise TimeoutError("模拟远端写入后丢失确认")

    with monkeypatch.context() as patch:
        patch.setattr(store.index, "upsert", lose_ack)
        with pytest.raises(TimeoutError):
            store.replay_one()
    assert store.index.get(space, first)["chunk_id"] == "c"
    with pytest.raises(ProjectionPending):
        store.search(space, VECTOR, 2, {})
    assert store.replay_one() and store.replay_one() and not store.replay_one()
    assert store.index.client.get_collection(space.collection).config.hnsw_config.m == 0
    assert store.get_vector(space, first)["source_id"] == "s"
    hits = store.search(space, VECTOR, 2, {"source_id": "s"}, expected=version)
    flat = faiss.IndexFlatIP(4096)
    flat.add(np.array([VECTOR, other], dtype="float32"))
    scores, indices = flat.search(np.array([VECTOR], dtype="float32"), 2)
    assert [h["id"] for h in hits] == [[first, second][i] for i in indices[0]]
    assert [h["score"] for h in hits] == pytest.approx(scores[0].tolist())
    assert store.search(space, VECTOR, 2, {"chunk_id": "d"})[0]["id"] == second
    with store.transaction() as tx:
        assert tx.delete_vector(space, first) == 1
    with pytest.raises(ProjectionPending):
        store.get_vector(space, first)
    with pytest.raises(RevisionChanged):
        store.search(space, VECTOR, 1, {}, expected=version)
    assert store.replay_one() and store.get_vector(space, first) is None
    with store.connection() as db:
        db.execute("DELETE FROM sources WHERE source_id='s'")
    assert store.replay_one() and store.search(space, VECTOR, 2, {}) == []
    with store.connection() as db:
        assert db.execute("SELECT count(*) n FROM vector_outbox WHERE deleted AND generation=delivered").fetchone()["n"] == 2
    print(space.collection, version, store.revisions(), "FlatIP", scores.tolist())


RANGES = '[[0, 1, 0, null], [1, 3, 1, "h:0"]]'
STAMP = "2026-12-26T01:02:03.123456Z"


def _populate_shadow(lite):
    from core.ingest.scan import _SCAN_SCHEMA

    paths = lite.paths
    _pages(lite)
    with lite.transaction("sources") as tx:
        tx.add_source("s", "原始/a", "a", "ph", "ch")
    with sqlite3.connect(paths.sources_db) as db:
        db.execute(_SCAN_SCHEMA)
        db.execute("INSERT INTO source_scan(source_id,size_bytes,mtime_ns) VALUES ('s',?,?)", (2**35, 2**60 + 1))
        db.execute("INSERT INTO source_build_steps(source_id,pipeline,position,step,label,content_hash,status,started_at) "
                   "VALUES ('s','graph',1,'parse','parse','ch','done','t')")
        db.execute("INSERT INTO maintenance_jobs(job_id,kind,status,created_at,updated_at) VALUES ('j','k','ok','t','t')")
        db.execute("INSERT INTO maintenance_job_events(event_id,job_id,message,created_at) VALUES ('ev','j','ok','t')")
    db.close()
    with lite.transaction("rag") as tx:
        tx.add_chunk("c", "s", "甲😀文", 0)
    with sqlite3.connect(paths.graph_db) as db:
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('a','s','ch')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES ('e','a','r','b')")
        db.execute("INSERT INTO edge_sources(edge_id,source_id,content_hash) VALUES ('e','s','ch')")
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('pending','P','queue')")
        db.execute("""INSERT INTO entity_mentions(mention_id,source_id,content_hash,local_id,keyword,summary,
                   created_at,char_start,char_end,evidence_text,evidence_type)
                   VALUES ('m','s','ch','l','abc','test','t',1,2,'😀','direct')""")
        db.execute("""INSERT INTO relation_mentions(mention_id,source_id,content_hash,source_mention_id,relation,
                   target_mention_id,created_at) VALUES ('r','s','ch','m','self','m','t')""")
        db.execute("INSERT INTO mention_nodes VALUES ('m','a')")
        db.execute("""INSERT INTO fact_versions(fact_id,kind,subject_id,source_id,lineage_key,content_hash,
                   valid_from,valid_until,recorded_basis) VALUES (?, 'node','a','s','a','ch',?,?,'assertion')""",
                   (2**34, STAMP, STAMP))
        db.execute("UPDATE fact_versions SET status='historical',superseded_by=? WHERE kind='node' AND fact_id<>?",
                   (2**34, 2**34))
        db.execute("UPDATE fact_status_events SET event_id=?", (2**33,))
        db.execute("INSERT INTO groups(group_id,summary) VALUES ('g','group')")
        db.execute("INSERT INTO group_nodes VALUES ('g','a')")
    db.close()
    with sqlite3.connect(paths.rag_db) as db:
        db.execute("UPDATE chunks SET source_ranges=?,content_hash='ch' WHERE chunk_id='c'", (RANGES,))
        db.execute("""INSERT INTO chunk_nodes(chunk_id,node_id,section_id,char_start,char_end,evidence_text,
                   evidence_type,weight) VALUES ('c','a','h:0',1,2,'😀','direct',1.0)""")
        blob = struct.pack("<4096f", *VECTOR)
        db.execute("""INSERT INTO embeddings(vector_id,chunk_id,source_id,vector_blob,dimensions,
            model_name,vector_space_id) VALUES (23,'c','s',?,4096,'m','space')""", (blob,))
        for table, key, value in (("entity_embeddings", "node_id", "a"), ("community_embeddings", "group_id", "g")):
            db.execute(f"""INSERT INTO {table}(vector_id,{key},summary,summary_hash,vector_blob,
                dimensions,model_name,vector_space_id) VALUES (23,?,'text','hash',?,4096,'m','space')""",
                       (value, blob))
    db.close()


@LIVE
def test_shadow_resume(live, tmp_path, monkeypatch):
    import psycopg
    import core.storage.migration as migration
    from core.storage import get_database_paths
    from core.storage.lite_snapshot import sqlite_backup

    store, _ = live
    root = tmp_path / "lite"
    with open_storage(AppConfig(), root) as lite:
        _populate_shadow(lite)
        paths = get_database_paths(tmp_path / "snapshot")
        paths.data_dir.mkdir(parents=True, exist_ok=True)
        for field in ("sources_db", "graph_db", "rag_db"):
            dest = getattr(paths, field)
            dest.parent.mkdir(parents=True, exist_ok=True)
            sqlite_backup(getattr(lite.paths, field), dest, lambda: None)
        original = migration._copy_table

        def interrupt(target, source, table, baseline):
            if table == "edges":
                raise InterruptedError()
            original(target, source, table, baseline)

        with monkeypatch.context() as patch:
            patch.setattr(migration, "_copy_table", interrupt)
            with pytest.raises(InterruptedError):
                migration.migrate_shadow(paths, store)
        with store.connection() as db:
            assert db.execute("SELECT count(*) n FROM shadow_progress").fetchone()["n"] == 7
        result = migration.migrate_shadow(paths, store)
        print(result)
        assert result == migration.migrate_shadow(paths, store)
        assert len(result["counts"]) == 24 and all(result["counts"].values()) and result["pending"] == 3
        with store.connection() as db:
            assert db.execute("SELECT source_ranges FROM chunks").fetchone()["source_ranges"] == RANGES
            assert db.execute("SELECT mtime_ns FROM source_scan").fetchone()["mtime_ns"] == 2**60 + 1
            fact = db.execute("SELECT valid_from,valid_until FROM fact_versions WHERE fact_id=%s", (2**34,)).fetchone()
            assert fact["valid_from"] == fact["valid_until"] == STAMP
            for table, key, high in (("fact_versions", "fact_id", 2**34), ("fact_status_events", "event_id", 2**33)):
                next_id = db.execute("SELECT nextval(pg_get_serial_sequence(%s,%s)) n", (table, key)).fetchone()
                assert next_id["n"] == high + 1
            with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
                db.execute("UPDATE fact_versions SET lineage_key='wrong' WHERE superseded_by IS NOT NULL")
            for value in (float("nan"), float("inf"), -0.1, 1.1):
                with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
                    db.execute("UPDATE fact_versions SET confidence=%s", (value,))
        assert store.nodes(10).nodes == lite.nodes(10).nodes
        for _ in range(3):
            assert store.replay_one()
        for table in TABLES["vector"]:
            space = Space(store.revisions().store, table, "space", "m", 4096)
            assert store.get_vector(space, 23)
        with store.transaction() as tx:
            assert tx.add_vector(Space(space.store, "embeddings", "space", "m", 4096), "c", VECTOR) == 24
        with pytest.raises(StorageError, match="对账失败"):
            migration.migrate_shadow(paths, store)
        with sqlite3.connect(paths.graph_db) as db:
            db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('new','new','new')")
        with pytest.raises(StorageError, match="基线"):
            migration.migrate_shadow(paths, store)
        with lite.transaction("graph") as tx:
            tx.add_node("new", "new", "new")
    with open_storage(AppConfig(), root) as rollback:
        assert rollback.nodes(10).nodes[-1]["keyword"] == "中文"
        with rollback.transaction("graph") as tx:
            assert tx.get("graph", "new")["keyword"] == "new"


@LIVE
def test_schema_upgrade_and_triggers(live, monkeypatch):
    import psycopg
    from core.storage.postgresql import schema

    _, root = live
    monkeypatch.setattr(schema, "_MIGRATIONS", schema._MIGRATIONS[:1])
    with open_storage(HEAVY, root / "v1") as store:
        monkeypatch.undo()
        with store.transaction() as tx:
            tx.add_source("s", "a", "a", "ph", "ch")
            tx.add_node("n", "A", "summary")
            tx.add_chunk("c", "s", "body", 0)
        space = Space(store.revisions().store, "embeddings", "space", "m", 4096)
        with store.transaction() as tx:
            keep = tx.add_vector(space, "c", VECTOR)
            gone = tx.add_vector(space, "c", VECTOR)
            tx.delete_vector(space, gone)
        assert store.replay_one() and store.replay_one()
        with store.connection() as db:
            db.execute("INSERT INTO chunk_nodes VALUES ('c','n')")
            db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('n','s','ch')")
            outbox = db.execute("SELECT * FROM vector_outbox ORDER BY point_id").fetchall()
        before = store.revisions()
        original = schema._apply

        def fail(db, version, revisions):
            original(db, version, revisions)
            db.execute("SELECT 1/0")

        with monkeypatch.context() as inject, store.connection() as db:
            inject.setattr(schema, "_apply", fail)
            with pytest.raises(psycopg.errors.DivisionByZero):
                schema.migrate(db, store.schema, target_version=2)
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 1
            assert db.execute("SELECT to_regclass('source_scan') t").fetchone()["t"] is None
            assert "weight" not in db.execute("SELECT * FROM chunk_nodes").fetchone()
        with store.connection() as db:
            schema.migrate(db, store.schema, target_version=2)
            schema.migrate(db, store.schema, target_version=2)
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 2
            assert db.execute("SELECT * FROM vector_outbox ORDER BY point_id").fetchall() == outbox
            assert db.execute("SELECT weight,evidence_type,char_start FROM chunk_nodes").fetchone() == {
                "weight": 0.1, "evidence_type": "legacy", "char_start": None}
            assert db.execute("SELECT valid_from,confidence FROM fact_versions").fetchone() == {
                "valid_from": None, "confidence": None}
            with pytest.raises(psycopg.errors.RaiseException), db.transaction():
                db.execute("TRUNCATE embeddings")
            with db.transaction(force_rollback=True):
                db.execute("UPDATE schema_version SET version=4")
                with pytest.raises(StorageError):
                    schema.migrate(db, store.schema)
            db.execute("INSERT INTO node_terms VALUES ('a','n','keyword',1)")
            db.execute("INSERT INTO node_grams VALUES ('a',0,'n',0,0,'')")
            db.execute("DELETE FROM node_terms_pending")
        assert before == store.revisions()
        assert store.get_vector(space, keep)["chunk_id"] == "c" and store.get_vector(space, gone) is None
        with store.connection() as db:
            db.execute("INSERT INTO source_scan(source_id) VALUES ('s')")
        assert store.revisions() == replace(before, sources=before.sources + 1)
        with store.connection() as db:
            db.execute("UPDATE fact_versions SET status='disputed'")
            assert db.execute("SELECT old_status,new_status FROM fact_status_events").fetchone() == {
                "old_status": "current", "new_status": "disputed"}
        assert store.revisions().graph == before.graph + 2
        with store.connection() as db:
            db.execute("DELETE FROM sources WHERE source_id='s'")
            assert not db.execute("SELECT 1 FROM source_scan").fetchone()
            assert db.execute("SELECT 1 FROM fact_versions").fetchone()


@LIVE
def test_edge_lineage_utf8_bytes_after_upgrade(live, monkeypatch):
    from contextlib import closing
    from core.storage.postgresql import schema

    _, root = live
    controls = "".join(chr(i) for i in range(1, 32))  # NUL is not PostgreSQL text.
    node = '节点"\\\n😀' + controls
    relation = '关系\\/"\n🌍' + controls[::-1]
    with closing(sqlite3.connect(":memory:")) as lite:
        expected = lite.execute("SELECT CAST(json_array(?,?) AS BLOB)", (node, relation)).fetchone()[0]
    monkeypatch.setattr(schema, "_MIGRATIONS", schema._MIGRATIONS[:1])
    with open_storage(HEAVY, root / "lineage") as store:
        monkeypatch.undo()
        with store.transaction() as tx:
            tx.add_source("s", "a", "a", "ph", "ch")
            tx.add_node(node, "A", "summary")
            tx.add_node("b", "B", "summary")
        with store.connection() as db:
            db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) VALUES ('e',%s,%s,'b')",
                       (node, relation))
            db.execute("INSERT INTO edge_sources(edge_id,source_id,content_hash) VALUES ('e','s','ch')")
        with store.connection() as db:
            schema.migrate(db, store.schema, target_version=2)
            rows = db.execute("SELECT convert_to(lineage_key,'UTF8') AS encoded FROM fact_versions "
                              "WHERE kind='edge' AND subject_id='e' AND recorded_basis='migration'").fetchall()
            assert rows == [{"encoded": expected}]
