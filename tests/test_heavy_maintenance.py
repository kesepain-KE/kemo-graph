"""离线脚本化 PG COPY/事务边界，不模拟真实 PostgreSQL 或 Qdrant 执行语义。"""
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from inspect import signature
import json
from threading import Event
from time import monotonic
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from core.settings import AppConfig
from core.storage.contracts.repository import (
    Boundary, Chunk, MaintenancePort, Pattern, Pin, Plan, RevisionChanged, Revisions, StorageError,
)
from core.storage.heavy_repository import HeavyContext, maintenance as m, maintenance_receipts as r

REV = Revisions("store", 3, 2, 1, 1)
PIN = Pin(rev=REV, at="2026-01-01T00:00:00.000000Z", boundary=Boundary(), projections={})


def plan(target, kind="shadow"):
    return Plan(kind=kind, target=str(target), expected=REV, batch=2, options={})


class Cursor:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.rowcount = len(self.rows)
        self.description = [NS(name="sample", type_code=17)]

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Script:
    info = NS(server_version=180007)
    busy = pending = fail_result = fail_probe = False
    stop_at = None
    renamed = 0
    lost_ack = False

    def __init__(self, ctx):
        self.schemas = {ctx.schema: REV}
        self.calls, self.ledger, self.rows, self.audit = [], {}, {}, {}
        self.active = []
        self.imported = []

    @contextmanager
    def connection(self, ctx, *, write=False, deadline=None):
        assert deadline > monotonic() and not self.busy
        self.busy, self.write, self.schema = True, write, ctx.schema
        old = deepcopy((self.schemas, self.ledger, self.rows))
        try:
            yield self
        except BaseException:
            self.schemas, self.ledger, self.rows = old
            raise
        finally:
            self.busy = False
        if self.lost_ack and self.renamed and write:
            self.schemas[ctx.schema] = replace(self.schemas[ctx.schema], sources=99)
            raise StorageError("commit response lost")

    def migrate(self, db, schema, target_version):
        assert self.write and schema not in self.schemas and target_version == 3
        self.schemas[schema] = replace(REV, store=uuid4().hex)

    def cursor(self):
        return nullcontext(self)

    @contextmanager
    def copy(self, sql):
        assert self.busy
        self.rowcount = 1
        if sql.startswith("COPY ("):
            table = sql.split(" FROM ")[1].split()[0]
            assert f"ORDER BY {r.ORDER[table]}" in sql and "FORMAT BINARY" in sql
            if self.stop_at == table:
                raise StorageError("interrupted")
            raw = self.rows.get((self.schema, table), (table + "-bytes").encode())
            yield (memoryview(raw[:3]), memoryview(raw[3:]))
        else:
            assert self.write and "FROM STDIN" in sql
            table = sql.split()[1].replace("saved_outbox", "vector_outbox")
            raw = bytearray()
            yield NS(write=raw.extend)
            self.imported.append(table)
            self.rows[self.schema, table] = bytes(raw)

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        assert self.busy and sql.count("%s") == len(params), (sql, params)
        self.calls.append((self.write, sql, params))
        assert self.write or sql.startswith("SELECT")
        if sql.startswith("SET LOCAL search_path"):
            self.schema = sql.split('"')[1]
        elif sql.startswith("ALTER SCHEMA"):
            old, new = sql.split('"')[1::2]
            self.schemas[new] = self.schemas.pop(old)
            self.renamed += 1
        elif "FROM kg_revision WHERE singleton" in sql:
            return Cursor([asdict(self.schemas[self.schema])])
        elif "schema_version" in sql:
            if self.renamed and self.fail_probe:
                raise StorageError("probe")
            return Cursor([dict(version=3)])
        elif "to_regnamespace" in sql:
            return Cursor([dict(present=params[0] in self.schemas)])
        elif "pg_get_serial_sequence" in sql:
            return Cursor([dict(name="_".join((*params, "seq")))])
        elif "FROM shadow_progress WHERE baseline" in sql:
            return Cursor([dict(table_name=t, row_count=1) for t in self.imported if t in r.TABLES])
        elif sql.startswith("SELECT kind,space_id,model,dimensions FROM vector_outbox"):
            return Cursor(self.active)
        elif sql.startswith("SELECT greatest(1,"):
            return Cursor([dict(epoch=8)])
        elif "last_value" in sql:
            return Cursor([dict(n=57)])
        elif "pg_total_relation_size" in sql:
            return Cursor([dict(bytes=2000, quota=2)])
        elif "sum(size)" in sql:
            return Cursor([dict(n=2, bytes=1024)])
        elif sql.startswith("SELECT result_json"):
            return Cursor([dict(result_json=self.ledger[params])] if params in self.ledger else [])
        elif sql.startswith("INSERT INTO maintenance_period_results"):
            assert params not in self.ledger
            self.ledger[params] = None
        elif sql.startswith("UPDATE maintenance_period_results SET result_json"):
            if self.fail_result:
                raise StorageError("commit failure")
            self.ledger[params[1:]] = json.loads(params[0])
            return Cursor([{}])
        elif sql.startswith("SELECT (SELECT count(*) FROM vector_outbox"):
            return Cursor([dict(n=int(self.pending))])
        elif sql.startswith("SELECT count(*) AS n FROM ("):
            return Cursor([dict(n=sum(n for s, n in self.audit.items() if s in sql))])
        elif sql.startswith("SELECT count(*) AS n FROM chunks"):
            return Cursor([dict(n=len(params[0]))])
        elif sql.startswith("SELECT content_hash FROM sources"):
            assert params == ("a",) and "graph_hash=content_hash" in sql and "rag_hash=content_hash" in sql
            return Cursor([dict(content_hash="h")])
        elif sql.startswith("SELECT count(*) AS n FROM vector_outbox"):
            return Cursor([dict(n=int(self.pending))])
        elif sql.startswith("SELECT id FROM ("):
            return Cursor([dict(id="n")] if params[0] is None else [])
        elif sql.startswith("SELECT store,kind,space_id"):
            return Cursor(self.active)
        return Cursor()


@pytest.fixture
def case(tmp_path, monkeypatch):
    settings = AppConfig(storage=dict(backend="postgresql", pool_size=1))
    root = tmp_path / "source"
    (root / "content").mkdir(parents=True)
    doc = root / "content" / "中文.md"
    doc.write_bytes(b"abc")
    ctx = r.context_for(HeavyContext(None, "kg_" + "a"*40, 10, settings, "a"*64), root)
    script = Script(ctx)
    monkeypatch.setattr(m, "connection", script.connection)
    monkeypatch.setattr(r, "migrate", script.migrate)
    monkeypatch.setattr(m.capacity, "available_memory", lambda: 2**31)
    monkeypatch.setattr(m.shutil, "disk_usage", lambda path: NS(free=2**40))
    client = NS(info=lambda: NS(version="1.21.0"))
    port = m.HeavyMaintenancePort(ctx, client, root)
    return NS(db=script, ctx=ctx, root=root, doc=doc, p=port, target=tmp_path / "shadow",
              backup=tmp_path / "backup", restored=tmp_path / "restore")


def test_b0_contract_and_v3():
    methods = [name for name in vars(MaintenancePort) if not name.startswith("_")]
    assert len(methods) == 10
    for name in methods:
        assert signature(getattr(m.HeavyMaintenancePort, name)) == signature(getattr(MaintenancePort, name))
    assert len(r.TABLES) == 24 and len(r._IDENTITIES) == 5
    assert set(r.TABLES).isdisjoint(r.SIDE)


def test_read_only_and_capacity(case, monkeypatch):
    c = case
    p = m.HeavyMaintenancePort(c.ctx, c.p._client, c.root, portable=True)
    assert p.preflight(plan(c.target)).ok
    monkeypatch.setattr(m.capacity, "available_memory", lambda: 0)
    assert "memory" in p.preflight(plan(c.target)).errors
    assert not p.preflight(plan(c.root / "child")).ok
    c.db.audit = {"node_terms_pending": 3, "valid_from>valid_until": 1}
    result = p.audit(("node_terms_pending", "fact_interval", "chunks_evidence"))
    assert result.errors == ("fact_interval",) and result.warnings == ("node_terms_pending",)
    assert result.counts.values["node_terms_pending"] == 3
    with pytest.raises(ValueError):
        p.audit(("oops",))
    for call in (lambda: p.backup(str(c.backup), PIN), lambda: p.restore(None, str(c.target)),
                 lambda: p.shadow(plan(c.target)), lambda: p.activate(None, REV),
                 lambda: p.repair("fts", ("s",)), lambda: p.refresh_meta(frozenset({"rag"})),
                 lambda: p.bootstrap(plan(c.target, "bootstrap")), lambda: p.run_period("daily", "k", dict)):
        with pytest.raises(StorageError, match="只读"):
            call()
    assert not c.target.exists() and not p._ops.exists() and all(not w for w, *_ in c.db.calls)


def test_preflight_preserves_revision_changed(case):
    case.db.schemas[case.ctx.schema] = replace(REV, graph=4)
    with pytest.raises(RevisionChanged):
        case.p.preflight(plan(case.target))


def test_audit_preserves_revision_changed(case, monkeypatch):
    reads = 0
    execute = case.db.execute

    def drift_after_initial_read(sql, params=()):
        nonlocal reads
        result = execute(sql, params)
        if "FROM kg_revision WHERE singleton" in sql:
            reads += 1
            if reads == 1:
                case.db.schemas[case.ctx.schema] = replace(REV, graph=4)
        return result

    monkeypatch.setattr(case.db, "execute", drift_after_initial_read)
    with pytest.raises(RevisionChanged):
        case.p.audit(("storage",))


def test_backup_restore_binary_and_identity(case):
    c = case
    with pytest.raises(RevisionChanged):
        c.p.backup(str(c.backup), replace(PIN, rev=replace(REV, graph=4)))
    assert not c.backup.exists()
    c.p._files_pending = lambda: True
    with pytest.raises(StorageError, match="文件"):
        c.p.backup(str(c.backup), PIN)
    c.p._files_pending = None
    receipt = c.p.backup(str(c.backup), PIN)
    assert receipt.report.counts.values["tables"] == 24
    with pytest.raises(FileExistsError):
        c.p.backup(str(c.backup), PIN)
    restored = c.p.restore(receipt, str(c.restored))
    assert restored.rev.store != REV.store and c.db.schemas[c.ctx.schema] == REV
    assert c.db.imported == list(r.LOAD)
    assert sum("RESTART WITH 58" in sql for _, sql, _ in c.db.calls) == 5
    assert any("delivered=0" in sql for _, sql, _ in c.db.calls)
    assert (c.restored / "content" / c.doc.name).read_bytes() == b"abc"
    (c.backup / "copy" / "fact_versions").write_bytes(b"damage")
    with pytest.raises(StorageError, match="摘要"):
        c.p.restore(receipt, str(c.target))
    assert not c.target.exists()


def test_checkpoint_resume_and_drift(case):
    c = case
    c.db.stop_at = "edges"
    with pytest.raises(StorageError, match="interrupted"):
        c.p.shadow(plan(c.target))
    key, = c.p._ops.glob("shadow-*.json")
    assert json.loads(key.read_bytes())["after"] == "node_sources"
    c.db.stop_at = None
    with pytest.raises(ValueError, match="ops"):
        c.p.shadow(plan(c.target), str(c.root / key.name))
    c.doc.write_bytes(b"changed")
    with pytest.raises(StorageError, match="指纹"):
        c.p.shadow(plan(c.target), str(key))
    c.doc.write_bytes(b"abc")
    c.db.rows[c.ctx.schema, "maintenance_period_results"] = b"changed"
    with pytest.raises(StorageError, match="旁表"):
        c.p.shadow(plan(c.target), str(key))
    c.db.rows.clear()
    c.db.rows[c.ctx.schema, "nodes"] = b"drift"
    with pytest.raises(StorageError, match="对账"):
        c.p.shadow(plan(c.target), str(key))
    c.db.rows.clear()
    receipt = c.p.shadow(plan(c.target), str(key))
    assert receipt.report.next == str(key)
    assert json.loads(key.read_bytes())["phase"] == "done"
    assert c.p.activate(receipt, REV).store != REV.store
    assert REV in c.db.schemas.values() and c.db.renamed == 2


@pytest.mark.parametrize("failure", ["probe", "revision", "pending", "manifest", "fingerprint", "ledger"])
def test_activate_fail_closed(case, failure, monkeypatch):
    c = case
    receipt = c.p.shadow(plan(c.target))
    verify = r.verify
    calls = []

    def under_lock(*args):
        assert m.get_knowledge_base_lock(c.root)._is_owned()
        calls.append(True)
        if len(calls) == 2:
            if failure == "manifest":
                (c.target / r.paths.MANAGED).write_bytes(b"{}")
            if failure == "revision":
                c.db.schemas[c.ctx.schema] = replace(REV, sources=9)
            if failure == "pending":
                c.db.pending = True
            if failure == "fingerprint":
                c.doc.write_bytes(b"x")
            if failure == "ledger":
                c.db.rows[c.ctx.schema, "maintenance_period_results"] = b"different"
        return verify(*args)

    monkeypatch.setattr(r, "verify", under_lock)
    c.db.fail_probe = failure == "probe"
    with pytest.raises(StorageError):
        c.p.activate(receipt, REV)
    assert len(calls) == 2 and c.db.schemas[c.ctx.schema].store == REV.store
    assert c.db.renamed == (2 if failure == "probe" else 0)
    if failure == "probe":
        assert json.loads((c.p._ops / "switch.json").read_bytes())["phase"] == "rolled_back"


def test_scope_and_paginated_repair(case, monkeypatch):
    c = case
    result = c.p.repair("fts", ("a", "a", "b"), 1)
    assert result.counts.values == {"checked": 2, "repaired": 0} and result.warnings
    assert [params for _, sql, params in c.db.calls if "FROM chunks" in sql] == [(["a"],), (["b"],)]
    calls = []
    monkeypatch.setattr(m, "refresh", lambda tx, ids: calls.append(ids))
    assert c.p.repair("terms", ("n", "n", "m"), 1).counts.values["repaired"] == 2
    assert calls == [("n",), ("m",)]
    for kind in ("fts", "terms", "chunk_nodes", "facts"):
        with pytest.raises(ValueError):
            c.p.repair(kind, ())
    c.db.active = [dict(kind=k, store=REV.store, model="m", dimensions=2, space_id="v",
                        metric="Dot", normalization="none", physical_collection=k, epoch=3)
                   for k in ("embeddings", "entity_embeddings")]
    calls.clear()

    def page(space, after, limit):
        assert not c.db.busy
        calls.append((space.table, after, limit))
        return r.report(dict(checked=1), cursor="8" if not after else None)

    monkeypatch.setattr(m, "HeavyVectorIndex", lambda *_: NS(reconcile=page))
    assert c.p.repair("vector_reconcile", ("entity_embeddings",), 1).counts.values["checked"] == 2
    assert calls == [("entity_embeddings", 0, 1), ("entity_embeddings", 8, 1)]
    with pytest.raises(ValueError):
        c.p.repair("vectors", ("not_an_owner",))


def test_bootstrap_refresh_and_revision_fence(case):
    c = case
    assert c.p.bootstrap(plan(c.target, "bootstrap")).ok
    assert not list(c.target.iterdir())
    with pytest.raises(FileExistsError):
        c.p.bootstrap(plan(c.target, "bootstrap"))
    with pytest.raises(StorageError, match="ingest"):
        c.p.bootstrap(plan(c.root, "rebuild_changed"))
    c.p._ingest = lambda ctx, spec, budget: r.report({"processed": 4})
    assert c.p.bootstrap(plan(c.root, "rebuild_changed")).counts.values == {"processed": 4}
    with pytest.raises(ValueError):
        c.p.refresh_meta(frozenset())

    def refresh(kind, ids, rev, budget):
        assert not c.db.busy and ids == ("n",) and kind == "organize"
        c.db.schemas[c.ctx.schema] = replace(rev, graph=9)
        return rev

    c.p._refresh_page = refresh
    with pytest.raises(RevisionChanged):
        c.p.refresh_meta(frozenset({"graph"}))


@pytest.mark.parametrize("method,callback", [("organize", "organize"), ("summarize_groups", "summarize")])
def test_explicit_graph_tasks(case, method, callback):
    c = case
    task = getattr(c.p, method)
    with pytest.raises(StorageError, match="尚未绑定"):
        task()
    for flag in ("read_only", "portable"):
        port = m.HeavyMaintenancePort(c.ctx, None, c.root, **{flag: True})
        with pytest.raises(StorageError, match="只读"):
            getattr(port, method)()
    calls = []
    end = monotonic() + 30

    def run(ctx, rev, budget):
        assert ctx is c.ctx and rev == REV and not c.db.busy
        assert m.get_knowledge_base_lock(c.root)._is_owned()
        assert budget.deadline <= end
        budget.check()
        calls.append(getattr(budget, "use_llm", None))
        return r.report({"done": 1}) if len(calls) == 1 else {}

    c.p.bind(**{callback: run})
    with pytest.raises(RevisionChanged):
        task(expected=replace(REV, graph=99))
    with pytest.raises(TimeoutError):
        task(deadline=monotonic() - 1)
    assert not calls
    options = dict(use_llm=False) if method == "organize" else {}
    assert task(expected=REV, deadline=end, **options).counts.values == {"done": 1}
    with pytest.raises(StorageError, match="Report"):
        task(deadline=end)
    assert calls == ([False, True] if method == "organize" else [None, None])


def test_period_releases_connection_deduplicates_and_stops(case):
    c = case
    called = []

    def action(key, budget):
        assert not c.db.busy
        budget.check()
        called.append(key)
        return {"中文": [True, 2]}

    result = c.p.run_period("daily", "x:1", action)
    assert c.p.run_period("daily", "x:1", action) == result
    assert called == ["daily:x:1"]
    assert c.p.run_period("weekly", "x", lambda k: {"key": k}) == {"key": "weekly:x"}
    c.db.fail_result = True
    with pytest.raises(StorageError, match="未确认"):
        c.p.run_period("daily", "y", action)
    c.db.fail_result = False
    with pytest.raises(StorageError, match="副作用"):
        m.HeavyMaintenancePort(c.ctx, None, c.root).run_period("daily", "y", action)
    assert called.count("daily:y") == 1


def test_period_cancel_timeout_signature_and_action_failure(case):
    c = case
    event = c.p._cancel = Event()
    event.set()
    with pytest.raises(m.control.Cancelled):
        c.p.run_period("daily", "x", lambda k: {})
    event.clear()
    with pytest.raises(TimeoutError):
        c.p.run_period("daily", "x", lambda k: {}, deadline=monotonic()-1)
    with pytest.raises(TypeError):
        c.p.run_period("daily", "x", lambda: {})
    assert not c.db.ledger

    def cancel(key, budget):
        assert budget.cancel is event
        event.set()
        return {}

    with pytest.raises(m.control.Cancelled):
        c.p.run_period("daily", "x", cancel)
    event.clear()
    with pytest.raises(StorageError, match="未确认"):
        c.p.run_period("daily", "x", lambda k: {})
    with pytest.raises(StorageError, match="未确认"):
        c.p.run_period("daily", "z", lambda k: 1/0)


def test_new_physical_routes_and_cancel_old_attempts(case):
    c = case
    c.db.active = [dict(kind=t, space_id="v", model=c.ctx.settings.models.embedding,
                        dimensions=c.ctx.settings.models.embedding_dimensions) for t in m.VECTOR_KEYS]
    budget = c.p._control()
    with c.db.connection(c.ctx, write=True, deadline=budget.deadline) as db:
        routes = r.renew(db, c.ctx, "store", "new", budget)
    assert len(routes) == 3 and len({name for _, name in routes}) == 3
    assert all(s.store == "new" and name == s.collection + "_e8" for s, name in routes)
    assert any("state='cancelled'" in sql for _, sql, _ in c.db.calls)
    assert any("SET delivered=0" in sql for _, sql, _ in c.db.calls)
    assert not any("DELETE" in sql for _, sql, _ in c.db.calls)


def test_no_reverse_swap_after_commit_response_lost(case):
    c = case
    receipt = c.p.shadow(plan(c.target))
    c.db.lost_ack = True
    with pytest.raises(StorageError, match="response lost"):
        c.p.activate(receipt, REV)
    assert c.db.schemas[c.ctx.schema].sources == 99 and c.db.renamed == 2
    assert REV in c.db.schemas.values()
    with pytest.raises(StorageError, match="人工对账"):
        c.p.run_period("weekly", "x", lambda k: {})


def test_vector_replay_limit_no_op_compact(case, monkeypatch):
    c = case
    c.db.active = [dict(kind="community_embeddings", store=REV.store, model="m", dimensions=2, space_id="v",
                        metric="Dot", normalization="none", physical_collection="collection", epoch=3)]
    calls = []

    def replay(deadline, space):
        assert not c.db.busy and deadline > monotonic()
        calls.append(space.table)
        return True

    def compact(space, max_batches):
        assert max_batches == 2 and not c.db.busy
        return r.report({"checked": 3}, ("qdrant_exact_no_compaction",), cursor="11")

    monkeypatch.setattr(m, "HeavyVectorIndex", lambda *_: NS(compact=compact, replay_one=replay))
    c.db.pending = True
    result = c.p.repair("vectors", ("community_embeddings",), 2)
    assert calls == ["community_embeddings"] * 2 and result.counts.values["replayed"] == 2
    assert "projection_pending" in result.warnings
    result = c.p.repair("vector_compact", (), 2)
    assert result.next == "11" and result.warnings == ("qdrant_exact_no_compaction",)



def test_scoped_evidence_uses_shared_literal_matcher(case, monkeypatch):
    bound = {}

    def patterns(source, content_hash):
        assert (source, content_hash) == ("a", "h")
        return [Pattern(node_id="n", keyword="cat")]

    def chunks(source, content_hash, batch):
        assert (source, content_hash, batch) == ("a", "h", 1)
        yield Chunk(chunk_id="c", source_id=source, content="catch cat", char_start=23)
        yield Chunk(chunk_id="legacy", source_id=source, content="cat")

    def bind(rows, missing_only):
        assert missing_only and len(rows) == 1
        row, = rows
        key = (row.chunk_id, row.node_id)
        if key in bound:
            return 0
        bound[key] = row
        return 1

    monkeypatch.setattr(m, "HeavyGraphRepository", lambda *_: NS(patterns=patterns))
    monkeypatch.setattr(m, "HeavyRagRepository", lambda *_: NS(by_source=chunks, bind=bind))
    assert case.p.repair("chunk_nodes", ("a",), 1).counts.values["repaired"] == 1
    assert case.p.repair("chunk_nodes", ("a",), 1).counts.values["repaired"] == 0
    assert set(bound) == {("c", "n")}
    assert (bound["c", "n"].char_start, bound["c", "n"].char_end) == (29, 32)


def test_capacity_failure_stops_before_export(case, monkeypatch):
    monkeypatch.setattr(m.shutil, "disk_usage", lambda path: NS(free=0))
    with pytest.raises(StorageError, match="disk"):
        case.p.shadow(plan(case.target))
    assert not case.target.exists() and not case.p._ops.exists()
    assert all(not write for write, *_ in case.db.calls)
