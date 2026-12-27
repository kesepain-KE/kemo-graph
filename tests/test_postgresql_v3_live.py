"""PostgreSQL v3 live contracts.  These tests never run without the authorized scratch services."""
from contextlib import ExitStack
import hashlib
import os
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from core.settings import AppConfig
from core.storage.contracts import StorageError
from core.storage.facade import open_storage


HEAVY = AppConfig(storage={"backend": "postgresql"})


def _authorized_live() -> bool:
    if os.getenv("KG_TEST_LIVE") != "1":
        return False
    try:
        from psycopg.conninfo import conninfo_to_dict

        dsn = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"])
        url = urlsplit(os.environ["KEMO_GRAPH_QDRANT_URL"])
        port = url.port
    except (KeyError, ValueError):
        return False
    return (
        set(dsn) == {"host", "port", "dbname", "user"}
        and (dsn["host"], dsn["port"], dsn["dbname"], dsn["user"])
        == ("127.0.0.1", "55433", "kemo_graph_test", "kemo_test")
        and url.scheme == "http"
        and url.hostname == "172.31.242.173"
        and port == 56335
        and not os.getenv("KEMO_GRAPH_QDRANT_API_KEY")
    )


LIVE = pytest.mark.skipif(not _authorized_live(), reason="需要已授权的 Heavy PostgreSQL/Qdrant scratch 服务")


@pytest.fixture
def live(tmp_path):
    root = tmp_path / uuid4().hex
    with open_storage(HEAVY, root) as store:
        with store.connection() as db:
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 3
        yield store, root


def _v2_store(tmp_path, monkeypatch, name="v2", version=2):
    """Create an explicitly capped store, restoring migrations before returning it."""
    from core.storage.postgresql import schema

    root = tmp_path / f"{name}-{uuid4().hex}"
    stack = ExitStack()
    with monkeypatch.context() as patch:
        patch.setattr(schema, "_MIGRATIONS", schema._MIGRATIONS[:version])
        store = stack.enter_context(open_storage(HEAVY, root))
    return stack, store, root


@LIVE
def test_default_v3_is_idempotent_and_v1_v2_sql_frozen(live):
    from core.storage.postgresql import schema

    store, _ = live
    pg = Path(schema.__file__).with_name("v1.sql").parent
    assert hashlib.sha256((pg / "v1.sql").read_bytes()).hexdigest() == (
        "c0bb44590dec2317f1a3426e9da25ae76380a24ad36085778669cc721e2a3504"
    )
    assert hashlib.sha256((pg / "v2.sql").read_bytes()).hexdigest() == (
        "b46c795c65da8adf458e1be9f55ae118a44611f1a34a4b17586e71d29deee0e7"
    )
    with store.connection() as db:
        schema.migrate(db, store.schema)
        schema.migrate(db, store.schema, target_version=3)
        assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 3
        assert db.execute("SELECT count(*) AS n FROM graph_origins").fetchone()["n"] == 0


@LIVE
def test_graph_origins_allow_manual_links_and_preserve_real_sources(live):
    import psycopg

    store, _ = live
    with store.connection() as db:
        db.execute("INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash) "
                   "VALUES ('real','p','p','ph','ch')")
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES ('n1','N1',''),('n2','N2','')")
        db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                   "VALUES ('e1','n1','r','n2')")
        db.execute("INSERT INTO graph_origins(source_id) VALUES ('real'),('manual'),('another')")
        db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES "
                   "('n1','real','ch'),('n2','manual','h')")
        db.execute("INSERT INTO edge_sources(edge_id,source_id,content_hash) VALUES "
                   "('e1','real','ch')")
        assert db.execute("SELECT source_id FROM graph_origins ORDER BY source_id").fetchall() == [
            {"source_id": "another"}, {"source_id": "manual"}, {"source_id": "real"}
        ]
        assert db.execute("SELECT source_id FROM sources").fetchall() == [{"source_id": "real"}]
        assert db.execute("SELECT library_path FROM node_sources JOIN sources USING(source_id) "
                          "WHERE source_id='real'").fetchone()["library_path"] is None
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction(force_rollback=True):
            db.execute("INSERT INTO node_sources(node_id,source_id,content_hash) VALUES ('n1','missing','h')")
        with pytest.raises((psycopg.errors.ForeignKeyViolation, psycopg.errors.RestrictViolation)), db.transaction(force_rollback=True):
            db.execute("DELETE FROM graph_origins WHERE source_id='manual'")


@LIVE
def test_node_and_edge_order_backfill_is_c_sorted_and_cascades(tmp_path, monkeypatch):
    from core.storage.postgresql import schema

    stack, store, _ = _v2_store(tmp_path, monkeypatch, "order")
    try:
        with store.transaction() as tx:
            tx.add_node("乙", "k", "")
            tx.add_node("a", "k", "")
            tx.add_node("Z", "k", "")
        with store.connection() as db:
            db.execute("INSERT INTO edges(edge_id,source_node_id,relation,target_node_id) "
                       "VALUES ('z','乙','r','a'),('A','Z','r','a')")
            schema.migrate(db, store.schema, target_version=3)
            assert db.execute("SELECT node_id,pos FROM node_order ORDER BY pos").fetchall() == [
                {"node_id": "Z", "pos": 1}, {"node_id": "a", "pos": 2}, {"node_id": "乙", "pos": 3}
            ]
            assert db.execute("SELECT edge_id,src,dst,pos FROM edge_order ORDER BY pos").fetchall() == [
                {"edge_id": "A", "src": "Z", "dst": "a", "pos": 1},
                {"edge_id": "z", "src": "乙", "dst": "a", "pos": 2},
            ]
            db.execute("DELETE FROM nodes WHERE node_id='乙'")
            assert db.execute("SELECT 1 FROM node_order WHERE node_id='乙'").fetchone() is None
            assert db.execute("SELECT 1 FROM edge_order WHERE edge_id='z'").fetchone() is None
    finally:
        stack.close()


@LIVE
def test_vector_space_state_and_dispatch_constraints(live):
    import psycopg

    store, _ = live
    with store.connection() as db:
        db.execute("INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,physical_collection,epoch,state) "
                   "VALUES ('s','embeddings','space','m',3,'collection',1,'active')")
        with pytest.raises(psycopg.errors.UniqueViolation), db.transaction(force_rollback=True):
            db.execute("INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,physical_collection,epoch,state) "
                       "VALUES ('s','embeddings','next','m',3,'other',2,'active')")
        with pytest.raises(psycopg.errors.UniqueViolation), db.transaction(force_rollback=True):
            db.execute("INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,physical_collection,epoch,state) "
                       "VALUES ('s','entity_embeddings','entity','m',3,'collection',1,'building')")
        for values in (("metric", "Cosine"), ("normalization", "l2"), ("epoch", 0), ("state", "bad")):
            column, value = values
            with pytest.raises(psycopg.errors.CheckViolation), db.transaction(force_rollback=True):
                db.execute(f"UPDATE vector_space_state SET {column}=%s WHERE store='s'", (value,))

        db.execute("INSERT INTO vector_outbox(kind,point_id,space_id,model,dimensions,metric,normalization,generation,deleted) "
                   "VALUES ('embeddings',1,'space','m',3,'Dot','none',7,false)")
        db.execute("INSERT INTO vector_dispatch(kind,point_id,space_id,model,dimensions,generation,deleted,epoch,attempt,state) "
                   "VALUES ('embeddings',1,'space','m',3,7,false,1,'a','pending')")
        with pytest.raises(psycopg.errors.UniqueViolation), db.transaction(force_rollback=True):
            db.execute("INSERT INTO vector_dispatch(kind,point_id,space_id,model,dimensions,generation,deleted,epoch,attempt,state) "
                       "VALUES ('embeddings',1,'space','m',3,7,false,1,'b','retry')")
        for statement, params in (
            ("INSERT INTO vector_dispatch(kind,point_id,space_id,model,dimensions,generation,deleted,epoch,attempt,state) "
             "VALUES ('embeddings',2,'space','m',3,7,false,1,'bad-point','pending')", ()),
            ("UPDATE vector_dispatch SET generation=0 WHERE attempt='a'", ()),
            ("UPDATE vector_dispatch SET epoch=0 WHERE attempt='a'", ()),
            ("UPDATE vector_dispatch SET state='done' WHERE attempt='a'", ()),
            ("UPDATE vector_dispatch SET state='claimed',claimed_at=NULL WHERE attempt='a'", ()),
        ):
            with pytest.raises((psycopg.errors.ForeignKeyViolation, psycopg.errors.CheckViolation)), db.transaction(force_rollback=True):
                db.execute(statement, params)
        db.execute("UPDATE vector_dispatch SET state='done',finished_at=CURRENT_TIMESTAMP WHERE attempt='a'")
        db.execute("INSERT INTO vector_dispatch(kind,point_id,space_id,model,dimensions,generation,deleted,epoch,attempt,state,finished_at) "
                   "VALUES ('embeddings',1,'space','m',3,7,false,1,'b','cancelled',CURRENT_TIMESTAMP)")


@LIVE
def test_maintenance_period_keys_and_explicit_versions(tmp_path, monkeypatch, live):
    import psycopg
    from core.storage.postgresql import schema

    store, _ = live
    with store.connection() as db:
        with db.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO maintenance_period_results(store,period,bucket,result_json) VALUES (%s,%s,%s,'{}')",
                [("s", "daily", "b"), ("s", "weekly", "b"), ("t", "daily", "b")],
            )
        with pytest.raises(psycopg.errors.UniqueViolation), db.transaction(force_rollback=True):
            db.execute("INSERT INTO maintenance_period_results(store,period,bucket,result_json) VALUES ('s','daily','b','{}')")
        for period, bucket in (("bad", "b"), ("daily", " ")):
            with pytest.raises(psycopg.errors.CheckViolation), db.transaction(force_rollback=True):
                db.execute("INSERT INTO maintenance_period_results(store,period,bucket,result_json) VALUES (%s,%s,%s,'{}')",
                           ("s", period, bucket))
        with db.transaction(force_rollback=True):
            db.execute("UPDATE schema_version SET version=3")
            with pytest.raises(StorageError):
                schema.migrate(db, store.schema, target_version=2)
        with db.transaction(force_rollback=True):
            db.execute("UPDATE schema_version SET version=4")
            with pytest.raises(StorageError):
                schema.migrate(db, store.schema)

    for target in (1, 2):
        stack, old, _ = _v2_store(tmp_path, monkeypatch, f"explicit-{target}", target)
        try:
            with old.connection() as db:
                schema.migrate(db, old.schema, target_version=target)
                assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == target
        finally:
            stack.close()


@LIVE
def test_v3_failure_rolls_back_and_can_retry(tmp_path, monkeypatch):
    import psycopg
    from core.storage.postgresql import schema

    stack, store, _ = _v2_store(tmp_path, monkeypatch, "rollback")
    try:
        with store.transaction() as tx:
            tx.add_source("s", "a", "a", "ph", "ch")
            tx.add_node("n", "N", "")
        original = schema._apply

        def fail(db, version, revisions):
            original(db, version, revisions)
            db.execute("SELECT 1/0")

        with monkeypatch.context() as patch, store.connection() as db:
            patch.setattr(schema, "_apply", fail)
            with pytest.raises(psycopg.errors.DivisionByZero):
                schema.migrate(db, store.schema, target_version=3)
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 2
            assert db.execute("SELECT to_regclass('graph_origins')").fetchone()["to_regclass"] is None
            assert db.execute("SELECT count(*) AS n FROM sources").fetchone()["n"] == 1
        with store.connection() as db:
            schema.migrate(db, store.schema, target_version=3)
            assert db.execute("SELECT version FROM schema_version").fetchone()["version"] == 3
    finally:
        stack.close()
