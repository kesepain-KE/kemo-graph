"""离线脚本化 PG/Qdrant 边界；不代表真实服务。"""
from contextlib import contextmanager
from dataclasses import asdict, replace
from inspect import signature
import struct
from time import monotonic
from types import SimpleNamespace as NS

import pytest
from qdrant_client import QdrantClient, models as m

from core.storage.contracts.repository import (
    Boundary, Payload, Pin, ProjectionPending, RevisionChanged, Revisions, Space,
    StorageError, Ticket, VectorIndex,
)
from core.storage.heavy_repository import HeavyContext, vector_worker as worker
from core.storage.heavy_repository.vector import HeavyVectorIndex
from core.storage.qdrant import QdrantIndex

SPACE = Space("store", "embeddings", "s", "model", 2)
REV = Revisions("store", 1, 1, 1, 1)
PIN = Pin(rev=REV, at="2026-01-01T00:00:00.000000Z", boundary=Boundary(), projections={"embeddings": 1})
TICKET = Ticket(space=SPACE, id=1, generation=1, epoch=1, deleted=False, attempt="one")
DATA = Payload(owner="c1", generation=1, source_id="doc")
VECTOR = [1.5, -2.0]


def end():
    return monotonic() + 10


def blob(i):
    return dict(vector_id=i, vector_blob=struct.pack("<2f", *VECTOR), source_id="doc",
                chunk_id=f"c{i}", vector_space_id="s", model_name="model", dimensions=2, generation=1)


def point(i):
    return NS(id=i, vector=VECTOR, payload=asdict(replace(DATA, owner=f"c{i}")), score=6.25)


class Cursor:
    def __init__(self, result):
        self.rows = result if isinstance(result, list) else []
        self.rowcount = len(self.rows) if isinstance(result, list) else result

    def __enter__(self): return self
    def __exit__(self, *args): pass
    def fetchone(self): return self.rows[0] if self.rows else None
    def fetchall(self): return self.rows


class DB:
    def __init__(self):
        self.rev, self.version = REV, 3
        self.route = dict(store="store", kind="embeddings", space_id="s", model="model", dimensions=2,
                          metric="Dot", normalization="none", physical_collection=SPACE.collection,
                          epoch=1, state="active")
        self.rows = {1: blob(1)}
        self.g, self.delivered, self.deleted = 1, 1, False
        self.busy = self.fail_commit = self.lost_commit_ack = False
        self.dispatch, self.tries, self.due = None, 0, True
        self.identity, self.inserted = None, set()
        self.calls, self.events = [], []

    @contextmanager
    def connection(self, ctx, *, write, deadline):
        assert not self.busy and deadline > monotonic()
        self.busy = True
        before = self.delivered, self.dispatch, self.tries, self.identity, self.inserted.copy()
        try:
            yield self
            if write and self.fail_commit and self.dispatch == "done":
                self.fail_commit = False
                raise StorageError("commit")
            if write:
                self.events.append(self.dispatch)
        except BaseException:
            self.delivered, self.dispatch, self.tries, self.identity, self.inserted = before
            raise
        finally:
            self.busy = False
        if write and self.lost_commit_ack and self.dispatch == "done":
            self.lost_commit_ack = False
            raise StorageError("commit_ack")

    def execute(self, sql, params=()):
        assert self.busy
        sql = " ".join(sql.split())
        assert sql.count("%s") == len(params), sql
        self.calls.append((sql, params))
        return Cursor(self.answer(sql, params))

    def answer(self, sql, p):
        if "FROM kg_revision" in sql:
            return [asdict(self.rev)]
        if "schema_version" in sql:
            return [dict(version=self.version)]
        if "SKIP LOCKED" in sql:
            if "o.point_id=%s" in sql and p[-4:] != (1, self.g, self.deleted, self.route["epoch"]):
                return []
            if (self.dispatch in ("claimed", "blocked") or self.g <= self.delivered
                    or (self.dispatch in ("pending", "retry") and not self.due)):
                return []
            return [dict(self.route, point_id=1, generation=self.g, deleted=self.deleted)]
        if "FROM vector_space_state" in sql:
            return [self.route] if self.route and ("state='active'" not in sql or self.route["state"] == "active") else []
        if "AS queued" in sql:
            return [dict(queued=self.delivered < self.g, outstanding=self.dispatch in (
                "claimed", "pending", "blocked", "retry"))]
        if sql.startswith("SELECT 1 FROM embeddings"):
            return [dict(x=1)] if len(self.rows) > (p[0] if p else 0) else []
        if sql.startswith("SELECT 1 FROM vector_outbox"):
            if "generation>" in sql:
                return [dict(x=1)] if self.g > p[-1] else []
            return [dict(x=1)] if self.g and (len(p) == 1 or p[-2:] == (self.g, self.deleted)) else []
        if "FROM vector_dispatch" in sql:
            if "JOIN vector_outbox" in sql:
                assert "point_id,generation,deleted)" in sql
                return [dict(x=1)] if (self.dispatch == "done" and self.delivered >= self.g
                                       and self.identity == p and (p[6], p[8]) == (self.g, self.deleted)) else []
            if "AS due" in sql:
                if not self.identity or self.identity[:6] != p[:6]:
                    return []
                g, attempt, deleted = self.identity[6:]
                if self.dispatch in ("done", "cancelled") and not (
                        g == p[6] and (self.dispatch == "done" or attempt == p[7])):
                    return []
                return [dict(state=self.dispatch, generation=g, tries=self.tries, due=self.due,
                             attempt=attempt, deleted=deleted)]
            return [dict(x=1)] if f"state='{self.dispatch}'" in sql else []
        if "SELECT vector_blob" in sql:
            return [self.rows[p[0]]] if p[0] in self.rows else []
        if "FROM embeddings v" in sql:
            if "v.vector_id>" in sql:
                return [dict(self.rows[i]) for i in sorted(self.rows) if i > p[0]][:p[1]]
            return [self.rows[i] for i in p if i in self.rows]
        if sql.startswith("INSERT INTO vector_dispatch"):
            self.identity = p[:-1]
            assert self.identity[:-1] not in self.inserted, "重复 dispatch 主键"
            self.inserted.add(self.identity[:-1])
            self.dispatch, self.tries = "claimed", p[-1]
            return 1
        if sql.startswith("UPDATE vector_dispatch"):
            if "SET state='claimed'" in sql:
                assert self.dispatch in ("pending", "retry") and self.due
                assert p == (*self.identity, self.tries) and "tries=tries+1" in sql
                self.dispatch, self.tries = "claimed", self.tries + 1
            elif "state='done'" in sql:
                self.dispatch = "done"
            elif "SET state='cancelled'" in sql:
                assert p[-2:] != self.identity[6:8]
                self.dispatch = "cancelled"
            else:
                if self.dispatch == "done" and "state='claimed'" in sql:
                    return 0
                assert self.dispatch == "claimed"
                self.dispatch = p[0]
                self.due = False
            return 1
        if sql.startswith("UPDATE vector_outbox"):
            assert self.dispatch == "done"
            if self.g != p[0]:
                return 0
            self.delivered = p[0]
            return 1
        raise AssertionError(sql)


class Client:
    def __init__(self, db):
        self.db = db
        self.name = SPACE.collection
        self.metadata = dict(asdict(SPACE), collection=self.name)
        self.points = {1: point(1)}
        self.status = m.UpdateStatus.COMPLETED
        self.ack_lost = self.bad_read = False
        self.after = lambda event: None
        self.queries = []
        self.rpc_count = 0
        self.hnsw = 0
        self.missing = False

    def event(self, name, event):
        assert not self.db.busy and name == self.name
        self.rpc_count += 1
        self.db.events.append(event)
        self.after(event)

    def get_collections(self):
        assert not self.db.busy
        self.rpc_count += 1
        return NS(collections=[] if self.missing else [NS(name=self.name)])

    def get_collection(self, name):
        self.event(name, "ensure")
        vector = m.VectorParams(size=2, distance=m.Distance.DOT)
        return NS(config=NS(params=NS(vectors=vector, replication_factor=1), metadata=self.metadata,
                            hnsw_config=NS(m=self.hnsw), quantization_config=None))

    def scroll(self, name, *, limit, with_payload, with_vectors, timeout, offset=None):
        self.event(name, "scroll")
        ids = [i for i in sorted(self.points) if i >= (offset or 0)]
        return [self.points[i] for i in ids[:limit]], ids[limit] if len(ids) > limit else None

    def query_points(self, name, **kw):
        self.event(name, "query")
        self.queries.append(kw)
        return NS(points=list(self.points.values())[:kw["limit"]])

    def retrieve(self, name, ids, *, with_payload, with_vectors, timeout):
        assert with_payload and timeout > 0
        self.event(name, "vectors" if with_vectors else "get")
        return [] if self.bad_read else [self.points[i] for i in ids if i in self.points]

    def upsert(self, name, points, *, wait, ordering, timeout):
        assert wait and ordering == m.WriteOrdering.STRONG and len(points) == 1
        assert self.db.dispatch == "claimed" and timeout > 0
        self.event(name, "upsert")
        self.points[points[0].id] = points[0]
        if self.ack_lost:
            raise TimeoutError("hidden")
        return NS(status=self.status)

    def delete(self, name, ids, *, wait, ordering, timeout):
        assert ids == [1] and wait and ordering == m.WriteOrdering.STRONG and timeout > 0
        self.event(name, "delete")
        self.points.pop(1, None)
        return NS(status=self.status)


@pytest.fixture
def rig(monkeypatch):
    db = DB()
    monkeypatch.setattr(worker, "connection", db.connection)
    ctx = HeavyContext(None, "kg_" + "1" * 40, 10, NS(models=NS(embedding="model", embedding_dimensions=2)), "s")
    client = Client(db)
    return db, client, HeavyVectorIndex(ctx, client)


def test_all_eight_signatures():
    for method in ("ready", "get", "search", "upsert", "delete", "replay_one", "reconcile", "compact"):
        assert signature(getattr(HeavyVectorIndex, method)) == signature(getattr(VectorIndex, method))


def test_sdk_local_physical_and_default_do_not_alias():
    client = QdrantClient(":memory:")
    try:
        index = QdrantIndex(client)
        other = SPACE.collection + "_epoch2"
        index.ensure(SPACE, create=True, collection=other)
        index.upsert(SPACE, 1, VECTOR, {"owner": "default"})
        index.upsert(SPACE, 1, VECTOR, {"owner": "next"}, collection=other)
        assert client.get_collection(other).config.metadata == dict(asdict(SPACE), collection=other)
        assert index.get(SPACE, 1, collection=other) == {"owner": "next"}
        index.delete(SPACE, 1, collection=other)
        assert index.get(SPACE, 1, collection=other) is None
        assert index.get(SPACE, 1) == {"owner": "default"}
    finally:
        client.close()


def test_verified_empty_no_rpc_and_unregistered_data_rejected(rig):
    db, client, index = rig
    db.route, db.g = None, 0
    db.rows.clear()
    pin = replace(PIN, projections={})
    index.ready(SPACE, pin, end())
    assert index.get(SPACE, 1, pin, end()) is None
    assert index.search(SPACE, [VECTOR], 3, {}, pin, end()) == ((),)
    assert not db.events
    for g, rows in ((1, {}), (0, {1: blob(1)})):
        db.g, db.rows = g, rows
        with pytest.raises(ProjectionPending):
            index.ready(SPACE, pin, end())


@pytest.mark.parametrize("fault", ["revision", "store", "version", "pin", "blocked", "retired", "pending",
                                    "claimed", "retry", "dispatch_blocked", "missing", "metadata", "m", "empty"])
def test_fail_closed(rig, fault):
    db, c, index = rig
    pin = PIN
    if fault == "revision": db.rev = replace(REV, vector=2)
    if fault == "store": db.rev = replace(REV, store="new")
    if fault == "version": db.version = 2
    if fault == "pin": pin = replace(PIN, projections={})
    if fault in ("blocked", "retired"): db.route["state"] = fault
    if fault == "pending": db.delivered = 0
    if fault in ("claimed", "retry", "dispatch_blocked"): db.dispatch = fault.removeprefix("dispatch_")
    if fault == "missing": c.missing = True
    if fault == "metadata": c.metadata["model"] = "other"
    if fault == "m": c.hnsw = 16
    if fault == "empty": c.points.clear()
    with pytest.raises(RevisionChanged if fault in ("revision", "store") else StorageError):
        index.ready(SPACE, pin, end())


@pytest.mark.parametrize("event", ["scroll", "get", "query"])
@pytest.mark.parametrize("change", ["revision", "epoch", "pending"])
def test_post_rpc_new_snapshot(rig, event, change):
    db, c, index = rig

    def mutate(where):
        if event == where:
            if change == "revision": db.rev = replace(REV, graph=2)
            if change == "epoch": db.route.update(epoch=2, physical_collection="other")
            if change == "pending": db.delivered = 0
    c.after = mutate
    with pytest.raises(RevisionChanged if change == "revision" else ProjectionPending):
        if event == "scroll":
            index.ready(SPACE, PIN, end())
        elif event == "get":
            index.get(SPACE, 1, PIN, end())
        else:
            index.search(SPACE, [VECTOR], 1, {}, PIN, end())


def test_physical_exact_and_filter_and_payload(rig):
    db, c, index = rig
    c.name = c.metadata["collection"] = "physical-2"
    db.route.update(epoch=2, physical_collection=c.name)
    pin = replace(PIN, projections={"embeddings": 2})
    assert index.search(SPACE, [], 1, {}, pin, end()) == ()
    groups = index.search(SPACE, [VECTOR, VECTOR], 3, {"owner": "c1", "source_id": "doc"}, pin, end())
    assert len(groups) == len(c.queries) == 2
    for group, kw in zip(groups, c.queries, strict=True):
        assert group[0].payload == DATA and group[0].id == 1 and group[0].score == 6.25
        assert kw["search_params"].exact and kw["with_payload"]
        assert [(x.key, x.match.value) for x in kw["query_filter"].must] == [("owner", "c1"), ("source_id", "doc")]
    assert index.get(SPACE, 1, pin, end()) == DATA and "vectors" not in db.events
    assert index.get(SPACE, 2, pin, end()) is None
    db.rows[2] = blob(2)
    with pytest.raises(ProjectionPending):
        index.get(SPACE, 2, pin, end())
    with pytest.raises(ProjectionPending):
        index.search(SPACE, [VECTOR], 2, {}, pin, end())


@pytest.mark.parametrize("bad", [{"generation": 1}, {"owner": []}, {"source_id": {}}, {"owner": None},
                                 {"source_id": 1.2}, {"owner.x": "x"}, None])
def test_filters_whitelist(rig, bad):
    db, _, index = rig
    with pytest.raises(ValueError):
        index.search(SPACE, [VECTOR], 1, bad, PIN, end())
    assert not db.events


@pytest.mark.parametrize("bad", [{"id": True}, {"id": 0}, {"id": "1"}, {"score": float("inf")},
                                 {"owner": None}, {"generation": True}, {"generation": 3}, {"source_id": 1},
                                 {"source_id": "other"}, {}])
def test_never_drop_bad_hits(rig, bad):
    _, c, index = rig
    hit = c.points[1]
    if "id" in bad or "score" in bad:
        vars(hit).update(bad)
    elif bad:
        hit.payload.update(bad)
    else:
        hit.payload.pop("source_id")
    with pytest.raises(StorageError):
        index.search(SPACE, [VECTOR], 1, {}, PIN, end())


def test_claim_commit_rpc_confirm_and_tombstone(rig):
    db, c, index = rig
    db.delivered = 0
    c.points.clear()
    index.upsert(TICKET, VECTOR, DATA, end())
    assert db.events == ["claimed", "ensure", "upsert", "ensure", "get", "done"]
    assert db.delivered == 1 and c.points[1].payload == asdict(DATA)
    db.g, db.deleted = 2, True
    db.rows.clear()
    index.delete(replace(TICKET, deleted=True, generation=2, attempt="two"), end())
    assert not c.points and db.delivered == 2 and db.deleted
    assert index.get(SPACE, 1, PIN, end()) is None
    updates = [(s, p) for s, p in db.calls if s.startswith("UPDATE vector_outbox")]
    assert updates[-1][1] == (2, "embeddings", "s", "model", 2, 1, 2, 2, True)
    assert "generation=%s AND delivered<%s" in updates[-1][0]


@pytest.mark.parametrize("v", [[True, 1], [float("nan"), 0], [1e60, 0], [1]])
def test_invalid_float32_never_claimed(rig, v):
    db, _, index = rig
    db.delivered = 0
    with pytest.raises(ValueError):
        index.upsert(TICKET, v, DATA, end())
    assert not db.events


@pytest.mark.parametrize("v,p", [(VECTOR, replace(DATA, owner="x")), (VECTOR, replace(DATA, source_id="x")),
                                 ([1, 1], DATA)])
def test_refuse_non_authoritative_before_send(rig, v, p):
    db, _, index = rig
    db.delivered = 0
    with pytest.raises(ValueError):
        index.upsert(TICKET, v, p, end())
    assert db.events == ["claimed", "retry"] and db.delivered == 0


@pytest.mark.parametrize("fault", ["lost", "acknowledged", "readback", "commit"])
def test_faults_never_advance_watermark(rig, fault):
    db, c, index = rig
    db.delivered = 0
    if fault == "lost": c.ack_lost = True
    if fault == "acknowledged": c.status = m.UpdateStatus.ACKNOWLEDGED
    if fault == "readback": c.bad_read = True
    if fault == "commit": db.fail_commit = True
    with pytest.raises(StorageError):
        index.replay_one(end(), SPACE)
    assert db.delivered == 0 and db.tries == 1 and db.events.count("upsert") == 1
    assert db.dispatch == ("blocked" if fault in ("lost", "acknowledged") else "retry")
    assert not index.replay_one(end())
    with pytest.raises(ProjectionPending):
        index.ready(SPACE, PIN, end())
    db.due = True
    c.bad_read = c.ack_lost = False
    if db.dispatch == "blocked":
        assert not index.replay_one(end())
    else:
        assert index.replay_one(end()) and db.delivered == 1 and db.tries == 2
    assert "hidden" not in repr(db.calls)


def test_commit_response_lost_rechecks_done_without_reset_or_success(rig):
    db, _, index = rig
    db.delivered, db.lost_commit_ack = 0, True
    with pytest.raises(StorageError, match="commit_ack"):
        index.replay_one(end())
    assert db.dispatch == "done" and db.delivered == 1
    assert "o.delivered>=d.generation" in db.calls[-1][0]
    assert not index.replay_one(end())


def test_superseded_before_send_cancels_only_old_ticket(rig, monkeypatch):
    db, c, index = rig
    db.delivered = 0
    prepare = index._prepare

    def before_send(ticket, route, deadline):
        db.g, db.deleted = 2, True
        db.rows.clear()
        return prepare(ticket, route, deadline)

    with monkeypatch.context() as patch:
        patch.setattr(index, "_prepare", before_send)
        with pytest.raises(ProjectionPending):
            index.replay_one(end())
    assert db.events == ["claimed", "cancelled"] and db.delivered == 0
    assert index.replay_one(end()) and not c.points


def test_new_generation_after_send_does_not_inherit_ack(rig):
    db, c, index = rig
    db.delivered = 0

    def supersede(event):
        if event == "upsert":
            db.g, db.deleted = 2, True
            db.rows.clear()
    c.after = supersede
    with pytest.raises(ProjectionPending):
        index.replay_one(end())
    assert db.dispatch == "cancelled" and db.delivered == 0
    assert index.replay_one(end()) and db.delivered == 2 and not c.points


def test_skip_locked_bound_params_and_retry_limit(rig):
    db, c, index = rig
    db.delivered, c.missing = 0, True
    for n, base in enumerate((60, 120, 240, 480, 900), 1):
        db.due = True
        with pytest.raises(ProjectionPending):
            index.replay_one(end(), SPACE)
        assert db.tries == n and db.delivered == 0 and db.dispatch == ("retry" if n < 5 else "blocked")
        params = db.calls[-1][1]
        assert base <= params[2] <= base + 10 and params[2] == worker._delay(TICKET, n)
    sql, p = next((s, p) for s, p in db.calls if "SKIP LOCKED" in s)
    assert "FOR UPDATE OF o SKIP LOCKED LIMIT 1" in sql
    assert "ORDER BY o.kind,o.space_id,o.model,o.dimensions,o.point_id" in sql
    assert "d.next_at>CURRENT_TIMESTAMP" in sql and "d.state='claimed'" in sql and "d.state='blocked'" in sql
    assert p == ("store", "embeddings", "s", "model", 2)
    assert "upsert" not in db.events


def test_bounded_bidirectional_merge_and_readonly_compact(rig):
    db, c, index = rig
    db.rows = {i: blob(i) for i in (2, 3, 5, 6)}
    c.points = {i: point(i) for i in (1, 2, 4, 5, 6, 9)}
    c.points[5].vector = [0.5, 0]
    c.points[6].payload["source_id"] = "bad"
    pages = []
    after = 0
    while True:
        page = index.reconcile(SPACE, after, 2)
        pages.append(page)
        if page.next is None:
            break
        after = int(page.next)
    assert [p.next for p in pages] == ["2", "4", "6", None]
    assert [e for p in pages for e in p.errors] == [
        "extra:1", "missing:3", "extra:4", "mismatch:5", "mismatch:6", "extra:9"]
    assert any("v.vector_id>" in s and p == (0, 3) for s, p in db.calls)
    db.rows = {i: blob(i) for i in range(1, 402)}
    c.points = {i: point(i) for i in db.rows}
    result = index.compact(SPACE, force=True, max_batches=1)
    assert result.counts.values == {"checked": 400} and result.next == "400"
    assert result.warnings == ("qdrant_exact_no_compaction",) and not result.errors
    result = index.compact(SPACE, max_batches=2)
    assert not result.errors and result.counts.values["checked"] == 401 and result.next is None
    assert all(sql.startswith("SELECT") for sql, _ in db.calls)
    assert not {"delete", "upsert"}.intersection(db.events)


@pytest.mark.parametrize("state", ["pending", "blocked", "claimed"])
def test_audit_does_not_repair_unresolved(rig, state):
    db, _, index = rig
    db.dispatch = state
    assert index.reconcile(SPACE, 0, 2).errors == ("projection_pending",)
    assert index.compact(SPACE, True).errors == ("projection_pending",)
    assert not db.events


def _direct(index, ticket, vector=VECTOR, data=DATA):
    if ticket.deleted:
        index.delete(ticket, end())
    else:
        index.upsert(ticket, vector, data, end())


@pytest.mark.parametrize("deleted", [False, True])
def test_same_attempt_rollback_retry_reuses_row_and_checks_authority(rig, deleted):
    db, client, index = rig
    db.delivered, db.fail_commit, db.deleted = 0, True, deleted
    ticket = replace(TICKET, deleted=deleted)
    if deleted:
        db.rows.clear()
    else:
        client.points.clear()
    with pytest.raises(StorageError, match="commit"):
        _direct(index, ticket)
    assert (db.dispatch, db.tries, db.delivered) == ("retry", 1, 0)
    calls = client.rpc_count
    with pytest.raises(ProjectionPending):
        _direct(index, ticket)
    assert client.rpc_count == calls
    db.due = True
    _direct(index, ticket)
    assert (db.dispatch, db.tries, db.delivered) == ("done", 2, 1)
    assert db.inserted == {worker._identity(ticket)[:-1]}
    assert sum(s.startswith("SELECT vector_blob") for s, _ in db.calls) == 2
    assert db.events.count("delete" if deleted else "upsert") == 2
    assert set(client.points) == (set() if deleted else {1})


def test_new_direct_attempt_inherits_retries_and_cancels_previous(rig):
    db, _, index = rig
    db.delivered, db.fail_commit = 0, True
    with pytest.raises(StorageError, match="commit"):
        _direct(index, TICKET)
    db.due = True
    _direct(index, replace(TICKET, attempt="two"))
    assert (db.dispatch, db.tries, db.delivered) == ("done", 2, 1)
    assert {p[-1] for p in db.inserted} == {"one", "two"}
    assert sum("SET state='cancelled'" in s for s, _ in db.calls) == 1


@pytest.mark.parametrize("state", ["claimed", "blocked", "done", "cancelled"])
def test_unavailable_attempt_with_lagging_watermark_is_not_success(rig, state):
    db, client, index = rig
    db.delivered, db.dispatch, db.identity = 0, state, worker._identity(TICKET)
    db.inserted.add(db.identity[:-1])
    with pytest.raises(ProjectionPending):
        _direct(index, TICKET)
    assert client.rpc_count == db.delivered == 0 and db.dispatch == state


@pytest.mark.parametrize("deleted", [False, True])
def test_done_receipt_exact_match_only_no_rpc_or_dml(rig, deleted):
    db, client, index = rig
    db.delivered, db.deleted = 0, deleted
    ticket = replace(TICKET, deleted=deleted)
    if deleted:
        db.rows.clear()
    _direct(index, ticket)
    calls, count = client.rpc_count, len(db.calls)
    _direct(index, ticket)
    assert not index.replay_one(end(), SPACE)
    for other in (replace(ticket, attempt="two"), replace(ticket, epoch=2)):
        with pytest.raises(ProjectionPending):
            _direct(index, other)
    if not deleted:
        for vector, data in (([0.5, -2], DATA), (VECTOR, replace(DATA, owner="wrong")),
                             (VECTOR, replace(DATA, source_id="wrong"))):
            with pytest.raises(ValueError, match="权威向量"):
                _direct(index, ticket, vector, data)
    db.route.update(epoch=2, physical_collection="physical-2")
    with pytest.raises(ProjectionPending):
        _direct(index, ticket)
    db.route.update(epoch=1, physical_collection=SPACE.collection)
    db.deleted = not deleted
    with pytest.raises(ProjectionPending):
        _direct(index, ticket)
    db.g, db.deleted = 2, deleted
    with pytest.raises(ProjectionPending):
        _direct(index, ticket)
    assert (client.rpc_count, db.delivered, db.tries) == (calls, 1, 1)
    assert all(s.startswith("SELECT") for s, _ in db.calls[count:])
