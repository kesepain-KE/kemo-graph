"""离线 SQL 行为夹具 + 脚本化连接。SQLite 内存库不是 PostgreSQL live。

仅适配驱动、类型及少数方言；筛选、分组、排序、DML 和保存点执行仓储实际 SQL。
模拟触发器用于核对写入意图；PG 的真实 project_vector 另由 opt-in 测试验证。
"""
from contextlib import contextmanager
from dataclasses import fields, replace
from datetime import datetime, timezone
from hashlib import sha256
from inspect import signature
import json
import re
import sqlite3
import struct
from time import monotonic
from types import SimpleNamespace
from typing import get_protocol_members

import pytest
from psycopg.pq import TransactionStatus

from core.settings import AppConfig
from core.storage.chunk_search import _source_time
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Chunk, Delta, Embedding, EvidenceFilter, Link, ProjectionPending, RagRepository,
    RevisionChanged, Revisions, Space, StorageError,
)
from core.storage.heavy_repository import HeavyContext, HeavyRagRepository, HeavyRagUnitOfWork
from core.storage.heavy_repository.common import Session
from core.storage.heavy_repository.rag import LEXICAL_ENGINE, projection_epochs

REV = Revisions("store", 1, 2, 3, 99)
CONFIG = AppConfig(models={"embedding": "synthetic", "embedding_dimensions": 2})
SPACE = Space(REV.store, "embeddings", "space", "synthetic", 2)
START = "2026-01-01T00:00:00.000000Z"
END = "2026-01-02T00:00:00.000000Z"
EMPTY = Delta(added=(), removed=())


def chunk(key, source="a", **kw):
    return replace(Chunk(chunk_id=key, source_id=source, content="Ä AbC_% 中文", section_id="s",
                         content_hash="h"), **kw)


def direct(key, node="n", **kw):
    return replace(Link(chunk_id=key, node_id=node, section_id="s", char_start=1, char_end=3,
                        evidence_text="图😀", evidence_type="direct", weight=1), **kw)


def embedding(owner, vector=(1, 2), summary=None):
    return Embedding(owner=owner, vector=vector, summary=summary,
                     summary_hash=sha256(summary.encode()).hexdigest() if summary is not None else None)


def _instant(value):
    try:
        return datetime.fromisoformat(value).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError, OverflowError):
        return None


def _dict(cur, values):
    row = dict(zip((d[0] for d in cur.description), values, strict=True))
    if row.get("source_time"):
        row["source_time"] = datetime.fromisoformat(row["source_time"])
    return row


class Cursor:
    def __init__(self, db, named=False):
        self.db = db
        self.cur = db.raw.cursor()
        self.named = named

    def execute(self, sql, params=()):
        self.db.calls.append((" ".join(sql.split()), params))
        assert sql.count("%s") == len(params)
        if sql.startswith(("SET ", "SELECT set_config", "SELECT pg_advisory")):
            return self
        if "schema_version" in sql:
            sql = "SELECT 3 AS version"
        if "to_regclass" in sql:
            sql, params = "SELECT 1 AS present", ()
        if "unnest(%s::text[])" in sql:
            sql = sql.replace("unnest(%s::text[])", "value FROM json_each(?)")
            params = (json.dumps(params[0]), *params[1:])
        sql = sql.replace(" FOR UPDATE", "").replace("%s", "?")
        sql = sql.replace(" ~ ", " REGEXP ").replace(" AS timestamptz)", ")")
        sql = sql.replace("CAST(regexp_replace", "instant(regexp_replace")
        self.cur.execute(sql, tuple(p.astimezone(timezone.utc).isoformat() if isinstance(p, datetime)
                                    else p for p in params))
        self.rowcount = self.cur.rowcount
        self.returning = "RETURNING" in sql
        return self

    def fetchall(self):
        rows = self.cur.fetchall()
        return rows[::-1] if self.returning else rows

    def fetchone(self):
        return self.cur.fetchone()

    def fetchmany(self, n):
        assert self.named and n <= 400
        rows = self.cur.fetchmany(n)
        self.db.fetched += len(rows)
        return rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.cur.close()


class DB:
    def __init__(self):
        self.raw = db = sqlite3.connect(":memory:", isolation_level=None)
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)
        self.calls, self.events, self.fetched, self.depth = [], [], 0, 0
        self.named_cursors = 0
        db.row_factory = _dict
        db.create_function("char_length", 1, lambda s: len(s) if s is not None else None)
        db.create_function("translate", 3, lambda s, a, b: s.translate(str.maketrans(a, b)))
        db.create_function("strpos", 2, lambda s, sub: s.find(sub) + 1)
        db.create_function("regexp", 2, lambda pattern, s: bool(s and re.search(pattern, s)))
        db.create_function("regexp_replace", 3, lambda s, p, r: re.sub(p, r, s) if s else None)
        db.create_function("pg_input_is_valid", 2, lambda v, t: _instant(v) is not None)
        db.create_function("instant", 1, _instant)
        db.executescript(f"""
            PRAGMA foreign_keys=ON;
            CREATE TABLE kg_revision(singleton,store,sources,graph,rag,vector);
            INSERT INTO kg_revision VALUES(1,'store',1,2,3,99);
            CREATE TABLE sources(source_id PRIMARY KEY,content_hash,exists_status,rag_status,rag_hash,
                                 relative_path,source_updated_at,origin_modified_at);
            CREATE TABLE nodes(node_id PRIMARY KEY);
            CREATE TABLE node_sources(node_id,source_id,content_hash);
            CREATE TABLE fact_versions(kind,subject_id,source_id,content_hash,status,valid_from,valid_until);
            CREATE TABLE chunks({','.join(f.name for f in fields(Chunk))},PRIMARY KEY(chunk_id));
            CREATE TABLE chunk_nodes({','.join(f.name for f in fields(Link))},UNIQUE(chunk_id,node_id),
                FOREIGN KEY(chunk_id) REFERENCES chunks(chunk_id) ON DELETE CASCADE);
            CREATE TABLE vector_space_state(store,kind,space_id,model,dimensions,metric,normalization,
                physical_collection UNIQUE,epoch,state,PRIMARY KEY(store,kind,epoch));
            CREATE TABLE vector_outbox(kind,point_id,space_id,model,dimensions,metric DEFAULT 'Dot',
                normalization DEFAULT 'none',generation DEFAULT 1,delivered DEFAULT 0,deleted,
                PRIMARY KEY(kind,point_id,space_id,model,dimensions));
            CREATE TABLE vector_dispatch(kind,space_id,model,dimensions,epoch,finished_at);
        """)
        for table, owner in VECTOR_KEYS.items():
            fk = "REFERENCES chunks(chunk_id) ON DELETE CASCADE" if owner == "chunk_id" else "UNIQUE"
            db.executescript(f"""
                CREATE TABLE {table}(vector_id INTEGER PRIMARY KEY AUTOINCREMENT,{owner} TEXT {fk},
                    source_id,summary,summary_hash,vector_blob,dimensions,model_name,vector_space_id,
                    created_at,updated_at);
                CREATE TRIGGER ins_{table} AFTER INSERT ON {table} BEGIN
                    INSERT INTO vector_outbox(kind,point_id,space_id,model,dimensions,deleted)
                    VALUES('{table}',NEW.vector_id,NEW.vector_space_id,NEW.model_name,NEW.dimensions,0);
                END;
                CREATE TRIGGER del_{table} AFTER DELETE ON {table} BEGIN
                    UPDATE vector_outbox SET deleted=1,generation=generation+1
                    WHERE kind='{table}' AND point_id=OLD.vector_id AND space_id=OLD.vector_space_id;
                END;
            """)

    def cursor(self, *, name):
        assert name.startswith("rag_")
        self.named_cursors += 1
        return Cursor(self, named=True)

    def execute(self, sql, params=()):
        return Cursor(self).execute(sql, params)

    @contextmanager
    def transaction(self):
        key = f"sp{self.depth}"
        self.raw.execute("SAVEPOINT " + key)
        self.depth += 1
        self.info.transaction_status = TransactionStatus.INTRANS
        try:
            yield
        except BaseException:
            self.raw.execute("ROLLBACK TO " + key)
            self.events.append(("rollback", key))
            raise
        else:
            self.events.append(("release", key))
        finally:
            self.raw.execute("RELEASE " + key)
            self.depth -= 1
            if not self.depth:
                self.info.transaction_status = TransactionStatus.IDLE


class Pool:
    def __init__(self):
        self.dbs = [DB(), DB()]
        self.used = 0
        self.borrowed = 0

    @contextmanager
    def connection(self, timeout):
        assert timeout > 0
        self.borrowed += 1
        db = self.dbs[self.used]
        self.used += 1
        try:
            yield db
        finally:
            self.used -= 1


@pytest.fixture
def unit():
    pool = Pool()
    try:
        yield HeavyRagUnitOfWork(HeavyContext(pool, "kg_" + "0" * 40, 30, CONFIG, "offline"))
    finally:
        assert pool.used == 0
        for db in pool.dbs:
            db.raw.close()


@pytest.fixture
def repo(unit):
    db = unit._context.pool.dbs[0]
    with db.transaction():
        tx = Session(db, monotonic() + 30, True)
        with tx.streams:
            rag = HeavyRagRepository(tx, REV, CONFIG, unit._context)
            rag._pin = replace(rag._pin, at=START)
            yield rag
        tx.closed = True


def test_signatures():
    methods = get_protocol_members(RagRepository)
    assert len(methods) == 19
    for name in methods:
        assert signature(getattr(HeavyRagRepository, name)) == signature(getattr(RagRepository, name))


def test_chunks_parent_preflight_order_conflict_and_evidence_invalidation(repo):
    child, parent = chunk("c", parent_chunk_id="p"), chunk("p", chunk_index=2)
    other = chunk("other", "b")
    repo.put_chunks([child, parent, child, other])
    repo.put_chunks([child])
    assert repo.chunks(["p", *map(str, range(401)), "p", "c"]) == [parent, child]
    assert list(repo.by_source("a", "h", 1)) == [child, parent]
    assert list(repo.children(["p", "p", "other"], 1)) == [child]
    for bad in ("p", "c", "missing", "other"):
        with pytest.raises(ValueError):
            repo.put_chunks([replace(parent, parent_chunk_id=bad)])
    for rows in ([replace(parent, content="conflict")], [parent, replace(parent, chunk_index=4)],
                 [chunk("x", parent_chunk_id="y"), chunk("y", parent_chunk_id="x")]):
        with pytest.raises(ValueError):
            repo.put_chunks(rows)
    assert not repo.chunks(["x", "y"])
    repo.bind([direct("p"), direct("c")])
    repo.put_chunks([replace(parent, section_id="new"), replace(child, chunk_index=3)])
    assert repo.links(["p", "c"], []) == [direct("c")]
    assert repo.counts().values == dict(chunks=3, chunk_nodes=1, **dict.fromkeys(VECTOR_KEYS, 0))


def test_bind_unlink_intersection_batches(repo):
    repo.put_chunks([chunk("a"), chunk("b", "b"), chunk("c")])
    original = direct("a")
    assert repo.bind([original, direct("a", "z"), direct("b"), direct("c")]) == 4
    changed = replace(original, weight=.2, confidence=.5)
    assert repo.bind([changed], True) == repo.bind([original]) == 0
    assert repo.bind([changed, changed]) == 1
    assert repo.links(["a"], ["n"]) == [changed]
    assert repo.unlink(nodes=[]) == repo.unlink(chunks=[]) == 0
    with pytest.raises(ValueError):
        repo.unlink()
    ids = list(map(str, range(401)))
    assert repo.unlink("a", [*ids, "n"], ["b", *ids, "a", "a"]) == 1
    deletes = [p for q, p in repo._tx.db.calls if q.startswith("DELETE FROM chunk_nodes")]
    assert len(deletes) == 4 and max(map(len, deletes)) == 801
    assert repo.links(["c", "a", "b"]) == [direct("a", "z"), direct("b"), direct("c")]


def test_remap_keeps_whole_winning_row(repo):
    repo._tx.db.raw.execute("INSERT INTO nodes VALUES('new')")
    repo.put_chunks([chunk(k) for k in "abcd"])
    old = [direct("a", "old", weight=.5), direct("b", "old", section_id="winner"),
           direct("c", "old", confidence=.7), direct("d", "old")]
    new = [direct("a", "new", weight=1, evidence_text=None), direct("b", "new", char_start=None),
           direct("c", "new", confidence=.2)]
    repo.bind(old + new)
    with pytest.raises(ValueError):
        repo.remap("old", "absent")
    assert repo.remap("old", "new") == 4
    assert repo.remap("old", "new") == 0
    assert repo.links(list("abcd")) == [new[0], *(replace(x, node_id="new") for x in old[1:])]


def catalog(repo, source, updated=None, modified=None, status="active", rag="ready", hash="h"):
    repo._tx.db.raw.execute("INSERT INTO sources VALUES(?, 'h', ?, ?, ?, ?, ?, ?)",
                            (source, status, rag, hash, source + ".md", updated, modified))


def test_anchors_unicode_null_peer_temporal_binding_and_weak_paths(repo):
    db = repo._tx.db.raw
    catalog(repo, "a")
    catalog(repo, "b", status="deleted")
    repo.put_chunks([chunk("cross", section_id=None), chunk("peer"), chunk("direct"),
                     chunk("doc", section_id="t"), chunk("legacy", section_id="u"),
                     chunk("stale", content_hash="old"), chunk("deleted", "b")])
    db.execute("INSERT INTO node_sources VALUES('n','a','h'),('n','b','h'),('n','z','h')")
    db.execute("INSERT INTO fact_versions VALUES('node','n','a','h','current',?,?)", (START, END))
    repo.bind([direct("cross"), direct("direct", "later"), direct("stale", evidence_text="图"),
               Link(chunk_id="legacy", node_id="weak"), Link(chunk_id="deleted", node_id="weak"),
               Link(chunk_id="stale", node_id="weak", evidence_type="document")])
    keys = ["cross", "peer", "direct", "doc", "legacy", "stale", "deleted"]
    assert repo.anchors(keys, ["n"]) == {"cross": 1, "peer": .5, "direct": .5}
    nodes = ["n", "weak", *map(str, range(200)), "later"]
    assert repo.anchors(keys, nodes) == {"cross": 1, "peer": .5, "direct": 1}
    assert [(b.chunk_id, b.weight) for b in repo.all_anchors(nodes, 1)] == [
        ("cross", 1), ("direct", 1), ("doc", .1), ("legacy", .1), ("peer", .5)]
    assert not repo.anchors(keys, ["weak"])
    assert [b.chunk_id for b in repo.all_anchors(["weak"])] == ["legacy"]
    repo._pin = replace(repo._pin, at=END)
    assert not repo.anchors(keys, ["n"]) and not list(repo.all_anchors(["n"]))
    repo._pin = replace(repo._pin, at=START)
    for change in ("content_hash='old'", "source_id='z'", "status='historical'"):
        db.execute("UPDATE fact_versions SET " + change)
        assert not repo.anchors(keys, ["n"]) and not list(repo.all_anchors(["n"]))
        db.execute("UPDATE fact_versions SET content_hash='h',source_id='a',status='current'")
    db.execute("DELETE FROM node_sources WHERE source_id='a'")
    assert not repo.anchors(keys, ["n"]) and not list(repo.all_anchors(["n"]))


@pytest.mark.parametrize("invalid", [
    {"weight": .99}, {"evidence_text": "😀"}, {"char_start": -1}, {"char_end": 1},
    {"evidence_text": ""}, {"evidence_text": None}, {"evidence_type": "section"},
])
def test_invalid_direct_is_never_enhanced(repo, invalid):
    repo.put_chunks([chunk("d"), chunk("s")])
    repo.bind([direct("d", **invalid)])
    assert not repo.anchors(["d", "s"], ["n"])
    assert not list(repo.all_anchors(["n"]))


def test_stream_merge_bounded_before_first_result(repo):
    keys = [f"k{i:03}" for i in range(70)]
    repo.put_chunks([chunk(k) for k in keys])
    repo.bind([direct(k, node) for node in ("n", "z") for k in keys])
    stream = repo.all_anchors(["n", *map(str, range(199)), "z"], batch=2)
    assert repo._tx.db.fetched == 0
    assert next(stream).chunk_id == keys[0]
    assert 0 < repo._tx.db.fetched <= 6
    assert [r.chunk_id for r in stream] == keys[1:]
    assert repo._tx.db.named_cursors == 1


def test_all_anchors_uses_one_cursor_for_many_node_batches(repo):
    keys = [f"k{i:03}" for i in range(30)]
    repo.put_chunks([chunk(k) for k in keys])
    repo.bind([direct(k, f"n{i}") for i, k in enumerate(keys)])
    stream = repo.all_anchors([f"n{i}" for i in range(1000)], batch=3)
    assert [row.chunk_id for row in stream] == keys
    assert repo._tx.db.named_cursors == 1
    repo._tx.closed = True
    with pytest.raises(StorageError):
        next(stream)


def test_lexical_sql_time_first_per_source_ascii_nul_and_page(repo):
    catalog(repo, "a", "2026-01-01T00:00:00", "bad")
    catalog(repo, "b", "2026-02-30T00:00:00Z", "2026-01-01T08:00:00+08:00")
    catalog(repo, "c", END, START)
    catalog(repo, "d", START, rag="pending")
    catalog(repo, "e", START, status="deleted")
    catalog(repo, "f", START, hash="old")
    catalog(repo, "g", "2026-01-01T23:59:59.9999999Z")
    repo.put_chunks([chunk("a1", chunk_index=0), chunk("a2"), *(chunk(k, k) for k in "bcdefg")])
    repo.replace(SPACE, [], [embedding("a2")])
    assert LEXICAL_ENGINE == "postgresql-literal"
    assert [r.chunk_id for r in repo.lexical("aBc_%", 9, source="a")] == ["a2", "a1"]
    assert not repo.lexical("ä", 2) and not repo.lexical("'%", 2)
    assert [r.vector_id for r in repo.lexical("中", 4, embedded=True)] == [1]
    window = EvidenceFilter(since=datetime.fromisoformat(START), until=datetime.fromisoformat(END))
    db = repo._tx.db
    db.calls.clear()
    page = repo.lexical("中文", 2, evidence=window)
    assert len(db.calls) == 2 and db.calls[-1][1][-2:] == (3, 0)
    assert [(r.chunk_id, r.time_basis, r.source_time) for r in page] == [
        ("a2", "unknown", None), ("b", "origin_modified_at", window.since)]
    assert [r.chunk_id for r in repo.lexical("中", 2, 1, evidence=window)] == ["b", "g"]
    assert [r.chunk_id for r in repo.lexical("中", 9, evidence=replace(window, include_unknown=False))] == ["b", "g"]
    assert [r.chunk_id for r in repo.lexical("中", 9, evidence=EvidenceFilter())] == ["a2", "b", "c", "g"]
    db.calls.clear()
    assert not repo.lexical("\0", 1) and not repo.lexical(" ", 1) and not repo.lexical("a", 0)
    with pytest.raises(ValueError):
        repo.lexical("x", 1, embedded=True, evidence=window)
    for args in ((-1, 0), (1, -1), (True, 0), (1, .5)):
        with pytest.raises(ValueError):
            repo.lexical("x", *args)
    assert not db.calls


def test_evidence_matches_source_time_oracle_and_has_more(repo):
    stamps = [
        ("no-date", None), ("2026-01-01T00:00:00", START),
        ("2026-01-01T02:00:00.123456789+02:00", END),
        ("2025-12-31T18:00:00-06:00", None), (END, START),
    ]
    for i, (updated, modified) in enumerate(stamps):
        catalog(repo, str(i), updated, modified)
        repo.put_chunks([chunk(str(i), str(i)), chunk(str(i) + "b", str(i))])
    hits = repo.lexical("中", 10, evidence=EvidenceFilter())
    assert [(h.time_basis, h.source_time) for h in hits] == [_source_time(*s) for s in stamps]
    for offset, more in ((0, True), (4, False)):
        limit = 1
        page = repo.lexical("中", limit + 1, offset=offset, evidence=EvidenceFilter())
        assert (len(page) > limit) == more
        assert page[:limit] == hits[offset:offset + limit]


def outbox(repo, table="embeddings"):
    return [tuple(r.values()) for r in repo._tx.db.raw.execute(
        "SELECT point_id,generation,delivered,deleted FROM vector_outbox WHERE kind=? ORDER BY point_id", (table,))]


def test_empty_registration_returning_order_meta_generations_and_tombstones(repo):
    db = repo._tx.db
    assert projection_epochs(repo._tx) == {} and not repo.spaces()
    assert repo.replace(SPACE, (), ()) == EMPTY
    assert not repo.metadata(SPACE, [1]) and not repo.vector_page(SPACE)
    assert not repo.owners(SPACE.table, ["x"])
    repo.put_chunks([chunk("x"), chunk("y", "b")])
    repo.bind([direct("x"), direct("y")])
    points = [embedding("y"), embedding("x", (.1, -2))]
    # Cursor 故意反转 RETURNING 行；ID 必须按输入 owner 返回。
    assert repo.replace(SPACE, [], points) == Delta(added=(1, 2), removed=())
    assert projection_epochs(repo._tx) == {"embeddings": 1}
    assert db.raw.execute("SELECT physical_collection,state FROM vector_space_state").fetchone() == {
        "physical_collection": SPACE.collection, "state": "active"}
    assert repo.replace(SPACE, [1, 2], points) == EMPTY
    assert outbox(repo) == [(1, 1, 0, 0), (2, 1, 0, 0)]
    db.raw.execute("UPDATE vector_outbox SET generation=7 WHERE point_id=2")
    db.calls.clear()
    assert [(m.id, m.owner, m.generation) for m in repo.metadata(SPACE, [2, 404, 1, 2])] == [
        (2, "x", 7), (1, "y", 1)]
    assert [(m.owner, m.id, m.source_id) for m in repo.owners("embeddings", ["x", "y"])] == [
        ("x", 2, "a"), ("y", 1, "b")]
    state, = repo.spaces()
    assert state.pending and state.live == 2 and state.epoch == 1
    assert not any("vector_blob" in q for q, _ in db.calls)
    blob, = repo.vector_page(SPACE, after=1, limit=1)
    assert blob.vector_id == 2 and blob.vector_blob == struct.pack("<2f", .1, -2)
    assert repo.replace(SPACE, [999], [embedding("x", (3, 4))]) == Delta(added=(3,), removed=(2,))
    assert outbox(repo) == [(1, 1, 0, 0), (2, 8, 0, 1), (3, 1, 0, 0)]
    assert repo.remove_chunks("a", []) == repo.remove_chunks("a", ["y"]) == EMPTY
    with pytest.raises(ValueError):
        repo.remove_chunks(" ")
    assert repo.remove_chunks("a", ["x", "x", "y"]) == Delta(added=(), removed=(3,))
    assert repo.links(["x", "y"]) == [direct("y")]
    assert outbox(repo)[-1] == (3, 2, 0, 1)
    assert repo.remove_owners("embeddings", ["y"]) == Delta(added=(), removed=(1,))
    assert repo.remove_owners("embeddings", ["y"]) == repo.remove_owners("embeddings", []) == EMPTY
    assert outbox(repo)[0] == (1, 2, 0, 1)
    assert repo.spaces()[0].live == 0 and repo.spaces()[0].pending
    assert not any(re.search(r"(INSERT INTO|UPDATE|DELETE FROM) vector_outbox", q) for q, _ in db.calls)


def test_three_kinds_same_id_summary_and_table_isolation(repo):
    repo.put_chunks([chunk("x")])
    for table in VECTOR_KEYS:
        space = replace(SPACE, table=table)
        item = embedding("x", summary=None if table == "embeddings" else " 摘要 ")
        if table != "embeddings":
            for bad in (embedding("x"), replace(item, summary="摘要")):
                with pytest.raises(ValueError):
                    repo.replace(space, [], [bad])
        assert repo.replace(space, [], [item]).added == (1,)
        assert repo.replace(space, [], [item]) == EMPTY
        assert repo.metadata(space, [1])[0].summary_hash == item.summary_hash
        assert repo.vector_page(space)[0].vector_blob == struct.pack("<2f", 1, 2)
    assert len(repo.spaces()) == 3
    assert repo.remove_owners("entity_embeddings", ["x"]).removed == (1,)
    assert [s.live for s in repo.spaces()] == [1, 0, 1]
    assert [outbox(repo, t)[0][-1] for t in VECTOR_KEYS] == [0, 1, 0]


@pytest.mark.parametrize("items", [
    [embedding("x", (1,))], [embedding("x", (1, float("nan")))],
    [embedding("x", (1, float("inf")))], [embedding("x", (1, 1e100))],
    [embedding("")], [embedding("missing")], [embedding("x"), embedding("x")],
])
def test_invalid_vectors_never_register(repo, items):
    repo.put_chunks([chunk("x")])
    with pytest.raises(ValueError):
        repo.replace(SPACE, [], items)
    assert not repo.spaces() and not outbox(repo)


def test_active_epoch_dispatch_and_blocked_sibling(repo):
    db = repo._tx.db.raw
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    # 模拟已确认的历史夹具，仓储本身从不写 delivered。
    db.execute("UPDATE vector_outbox SET delivered=generation")
    db.execute("UPDATE vector_space_state SET epoch=8, physical_collection='kg_embeddings_epoch_8'")
    assert projection_epochs(repo._tx) == {"embeddings": 8}
    state, = repo.spaces()
    assert not state.pending and state.epoch == 8 and state.state == "ready"
    db.execute("INSERT INTO vector_dispatch VALUES('embeddings','space','synthetic',2,8,NULL)")
    assert repo.spaces()[0].pending
    db.execute("UPDATE vector_dispatch SET finished_at='done'")
    assert not repo.spaces()[0].pending
    db.execute("""INSERT INTO vector_space_state SELECT store,kind,space_id,model,dimensions,metric,
               normalization,'kg_embeddings_epoch_9',9,'active' FROM vector_space_state""")
    assert not repo.spaces()[0].pending
    db.execute("UPDATE vector_space_state SET state='blocked' WHERE epoch=8")
    assert not repo.spaces()[0].pending and repo.spaces()[0].epoch == 9


@pytest.mark.parametrize("physical", ["", "bad name", "kg_embeddings_default"])
def test_physical_collection_epoch_rules(repo, physical):
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    db = repo._tx.db.raw
    db.execute("UPDATE vector_space_state SET physical_collection=?", (physical,))
    with pytest.raises(StorageError):
        repo.spaces()
    db.execute("UPDATE vector_space_state SET physical_collection=?,epoch=2", ("kg_embeddings_epoch_2",))
    assert repo.spaces()[0].epoch == 2


@pytest.mark.parametrize("status", ["building", "retired", "blocked"])
def test_inactive_never_reused(repo, status):
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    repo._tx.db.raw.execute("UPDATE vector_space_state SET state=?", (status,))
    for operation in (lambda: repo.metadata(SPACE, [1]), lambda: repo.owners("embeddings", ["x"]),
                      lambda: repo.replace(SPACE, [], [embedding("x")]), lambda: repo.vector_page(SPACE),
                      lambda: repo.remove_chunks("a"), repo.spaces):
        with pytest.raises(ProjectionPending):
            operation()
    assert outbox(repo) == [(1, 1, 0, 0)]


@pytest.mark.parametrize("change", [
    "DELETE FROM vector_outbox",
    "UPDATE vector_outbox SET deleted=1",
    "UPDATE embeddings SET vector_space_id='drift'",
    "UPDATE vector_space_state SET physical_collection='drift'",
    "UPDATE vector_space_state SET store='other'",
    "DELETE FROM vector_space_state",
])
def test_incomplete_or_mixed_space_is_not_guessed(repo, change):
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    with pytest.raises(ValueError):
        repo.metadata(replace(SPACE, model="other"), [1])
    with pytest.raises(StorageError):
        repo.replace(replace(SPACE, space_id="other"), [], [embedding("x")])
    repo._tx.db.raw.execute(change)
    for operation in (lambda: repo.metadata(SPACE, [1]), lambda: repo.owners("embeddings", ["x"]),
                      lambda: repo.vector_page(SPACE), repo.spaces):
        with pytest.raises(StorageError):
            operation()


def test_orphan_tombstone_not_verified_empty(repo):
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    repo.remove_chunks("a")
    repo._tx.db.raw.execute("DELETE FROM vector_space_state")
    with pytest.raises(StorageError):
        repo.replace(SPACE, [], [])


def test_snapshot_epochs_require_active_only_for_live_points(repo):
    repo.put_chunks([chunk("x")])
    repo.replace(SPACE, [], [embedding("x")])
    db = repo._tx.db.raw
    db.execute("UPDATE vector_space_state SET state='retired'")
    with pytest.raises(ProjectionPending):
        projection_epochs(repo._tx)
    db.execute("DELETE FROM embeddings")
    assert projection_epochs(repo._tx) == {}
    with pytest.raises(ProjectionPending):
        repo.replace(SPACE, [], [embedding("x")])


def test_mixed_space_rejected_across_page_boundary(repo):
    repo.put_chunks([chunk("x"), chunk("y")])
    repo.replace(SPACE, [], [embedding("x"), embedding("y")])
    repo._tx.db.raw.execute("UPDATE embeddings SET model_name='other' WHERE vector_id=2")
    with pytest.raises(StorageError, match="混合"):
        repo.spaces()
    with pytest.raises(StorageError, match="混合"):
        repo.vector_page(SPACE, after=1, limit=1)
    with pytest.raises(StorageError, match="混合"):
        repo.metadata(SPACE, [1, 2])


def test_locks_expected_rollback_publish_savepoint_and_exception(unit):
    db = unit._context.pool.dbs[0]
    assert unit.initialized() and unit.revisions() == REV
    db.calls.clear()
    with pytest.raises(RevisionChanged), unit.rag_write(expected=replace(REV, vector=0)):
        pytest.fail("stale write")
    sql = [q for q, _ in db.calls]
    assert "READ COMMITTED READ WRITE" in sql[0]
    assert "pg_advisory_xact_lock" in sql[-2] and sql[-1].endswith("FOR UPDATE")
    assert db.events[-1] == ("rollback", "sp0")
    with unit.rag_write() as tx:
        tx.rag.put_chunks([chunk("x")])
        with pytest.raises(ValueError), tx.savepoint():
            tx.publish()
            raise ValueError("discard marker")
    assert db.events[-1] == ("rollback", "sp0")
    with pytest.raises(RuntimeError, match="业务异常"), unit.rag_write() as tx:
        tx.rag.put_chunks([chunk("x")])
        tx.publish()
        raise RuntimeError("业务异常")
    with pytest.raises(KeyboardInterrupt), unit.rag_write() as tx:
        tx.publish()
        raise KeyboardInterrupt()
    with unit.rag_write(expected=REV) as tx:
        assert tx.rag.chunks(["x"]) == []
        tx.rag.put_chunks([chunk("x")])
        with pytest.raises(ValueError), tx.savepoint():
            tx.rag.put_chunks([chunk("y")])
            raise ValueError("rollback inner only")
        assert tx.rag.chunks(["x", "y"]) == [chunk("x")]
        tx.rag.replace(SPACE, [], [embedding("x")])
        tx.publish()
    assert db.events[-1] == ("release", "sp0")
    db.calls.clear()
    with unit.rag_snapshot(expected=REV, at="2026-01-01T08:00:00+08:00") as snap:
        assert "REPEATABLE READ READ ONLY" in db.calls[0][0]
        assert snap.pin.at == START and snap.pin.projections == {"embeddings": 1}
        assert snap.rag.chunks(["x"]) == [chunk("x")]
        with pytest.raises(StorageError):
            snap.rag.bind([])
    with pytest.raises(StorageError):
        tx.publish()


def test_portable_deadline_and_cross_domain_revision(unit):
    ro = HeavyRagUnitOfWork(unit._context, read_only=True)
    with pytest.raises(StorageError):
        ro.initialize()
    with pytest.raises(StorageError), ro.rag_write():
        pytest.fail("portable write")
    with pytest.raises(StorageError), unit.rag_snapshot(deadline=monotonic() - 1):
        pytest.fail("expired")
    with pytest.raises(ValueError), unit.rag_write(key="k", request_hash="h"):
        pytest.fail("receipt")
    # UoW 入口仍在取得连接、锁和 revision 行锁后拒绝旧 expected。
    with pytest.raises(RevisionChanged), unit.rag_write(expected=replace(REV, graph=0)):
        pytest.fail("stale write")
    with pytest.raises(RevisionChanged), ro.rag_snapshot(expected=replace(REV, graph=0)):
        pytest.fail("stale read")
    with unit.rag_write(expected=REV) as tx:
        tx.rag.put_chunks([chunk("x")])
        tx.rag.bind([direct("x", "old")])
        tx._session.run("INSERT INTO nodes VALUES('new')")
        tx._session.run("""INSERT INTO sources VALUES(
            'a','h','active','ready','h','a.md',NULL,NULL)""")
        tx._session.run("UPDATE kg_revision SET graph=3,sources=5")

        # 图/来源 revision 已由本事务推进；同一写连接仍可读己之写。
        assert tx.rag.anchors(["x"], ["old"]) == {"x": 1.0}
        assert tx.rag.remap("old", "new") == 1
        assert tx.rag.lexical("中文", 1, evidence=EvidenceFilter())[0].chunk_id == "x"
        tx.publish()


def test_write_cross_domain_checks_use_one_connection(unit):
    db = unit._context.pool.dbs[0]
    unit._context.pool.dbs = [db]  # 明确模拟 pool_size=1
    before = unit._context.pool.borrowed
    with unit.rag_write() as tx:
        assert tx.rag.anchors([], []) == {}
        assert tx.rag.lexical("", 1, evidence=EvidenceFilter()) == []
        with pytest.raises(ValueError):
            tx.rag.remap("old", "new")
        assert unit._context.pool.borrowed == before + 1
        tx.publish()
    assert db.named_cursors == 0


def test_all_methods_and_consumers_reject_closed_session(unit):
    with unit.rag_write() as tx:
        rag = tx.rag
        rag.put_chunks([chunk("x"), chunk("y")])
        streams = [rag.by_source("a"), rag.children([]), rag.all_anchors([])]
        assert next(streams[0]) == chunk("x")
    for stream in streams:
        with pytest.raises(StorageError):
            next(stream)
    inputs = dict(chunks=([],), by_source=("a",), children=([],), links=([],), anchors=([], []),
                  all_anchors=([],), lexical=("", 0), metadata=(SPACE, []), owners=("embeddings", []),
                  spaces=(), vector_page=(SPACE,), counts=(), put_chunks=([],), remove_chunks=("a", []),
                  bind=([],), unlink=(None, []), remap=("x", "y"), replace=(SPACE, [], []),
                  remove_owners=("embeddings", []))
    assert inputs.keys() == get_protocol_members(RagRepository)
    for name, args in inputs.items():
        with pytest.raises(StorageError):
            getattr(rag, name)(*args)
