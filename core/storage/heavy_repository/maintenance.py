"""Heavy 离线维护入口；池、Qdrant 客户端、停写门及模型任务均由组合根持有。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from importlib import import_module
import inspect
from core.common.batching import batched
import json
from pathlib import Path
import shutil
from time import monotonic
from uuid import uuid4

from core.storage.contracts import VECTOR_KEYS, digest
from core.storage.contracts.repository import (
    Boundary, Domain, Ids, JSON, Link, Pin, Plan, Receipt, Report, RevisionChanged, Revisions,
    StorageError,
)
from core.storage.locks import get_knowledge_base_lock
from core.storage.portable import STORAGE_DIRECTORY_NAME
from core.storage.qdrant import QdrantIndex

from . import maintenance_receipts as receipts
from .common import HeavyContext, Session, check_expected, connection, revisions
from .graph_facts import _BOUND, read_boundary
from .graph_reads import HeavyGraphRepository
from .graph_views import keys, positive
from .graph_write_helpers import refresh
from .maintenance_receipts import report
from .rag import HeavyRagRepository, _ACTIVE, _space, projection_epochs
from .unit_of_work import _current, _utc
from .vector import HeavyVectorIndex

control = import_module("core.maintenance.control")
capacity = import_module("core.maintenance.capacity")
consistency = import_module("core.maintenance.consistency")
_MIB = 1 << 20
_PENDING = """SELECT (SELECT count(*) FROM vector_outbox WHERE delivered<>generation)
    + (SELECT count(*) FROM vector_dispatch WHERE finished_at IS NULL)
    + (SELECT count(*) FROM vector_space_state WHERE state IN ('blocked','building')) AS n"""


def _ids(values, batch):
    positive(batch)
    result = keys(values)
    if any(not key.strip() for key in result):
        raise ValueError("空标识")
    return result


def _checks():
    # 只移植同义、无文件依赖的判定。非文档来源由 registry 授权，不能当作缺失文档。
    queries = {k: sql.replace("g.", "").replace("r.", "").replace(" IS NOT ", " IS DISTINCT FROM ")
               for k, sql in consistency.CHECKS.items()
               if k in {"orphan_nodes", "orphan_edges", "orphan_chunks", "orphan_chunk_nodes",
                        "index_backlog", "index_failures", "entity_mentions", "relation_mentions",
                        "entity_flag_lag"}}
    queries.update({
        "sources": """SELECT 1 FROM sources s LEFT JOIN graph_origins g USING(source_id)
            WHERE g.source_id IS NULL OR btrim(s.relative_path)='' OR btrim(s.path_hash)=''
            OR btrim(s.content_hash)='' OR replace(relative_path,chr(92),'/') ~ '(^/|(^|/)[.][.](/|$))'""",
        "source_scan": """SELECT 1 FROM source_scan m LEFT JOIN sources s USING(source_id)
            WHERE s.source_id IS NULL OR m.size_bytes<0 OR (s.exists_status='active'
            AND m.scanned_hash IS NOT NULL AND m.scanned_hash<>s.content_hash)""",
        "hashes": """SELECT 1 FROM sources WHERE exists_status='active' AND
            ((graph_status='ready' AND graph_hash IS DISTINCT FROM content_hash)
            OR (rag_status='ready' AND rag_hash IS DISTINCT FROM content_hash))""",
        "foreign_keys": """SELECT 1 FROM pg_constraint WHERE connamespace=current_schema::regnamespace
            AND contype='f' AND NOT convalidated""",
        "relations": """SELECT 1 FROM relation_mentions r
            LEFT JOIN entity_mentions a ON a.mention_id=r.source_mention_id
            LEFT JOIN entity_mentions b ON b.mention_id=r.target_mention_id
            WHERE a.source_id IS DISTINCT FROM r.source_id OR b.source_id IS DISTINCT FROM r.source_id
            OR a.content_hash<>r.content_hash OR b.content_hash<>r.content_hash""",
        "orders": """SELECT 1 FROM nodes LEFT JOIN node_order USING(node_id) WHERE pos IS NULL
            UNION ALL SELECT 1 FROM edges LEFT JOIN edge_order USING(edge_id)
            WHERE pos IS NULL OR src<>source_node_id OR dst<>target_node_id""",
        "chunk_binding": """SELECT 1 FROM chunks c JOIN sources s USING(source_id)
            WHERE c.content_hash IS NOT NULL AND c.content_hash<>s.content_hash""",
        "vector_lag": """SELECT 1 FROM chunks c LEFT JOIN embeddings e USING(chunk_id)
            GROUP BY c.chunk_id,c.source_id HAVING count(e.vector_id)<>1 OR min(e.source_id)<>c.source_id""",
        "orphan_facts": """SELECT 1 FROM fact_versions f LEFT JOIN graph_origins g USING(source_id)
            WHERE g.source_id IS NULL""",
        "detached_facts": f"SELECT 1 FROM fact_versions f WHERE NOT ({_BOUND})",
        "fact_interval": """SELECT 1 FROM fact_versions WHERE valid_from>valid_until
            OR NOT pg_input_is_valid(valid_from,'timestamptz')
            OR NOT pg_input_is_valid(valid_until,'timestamptz')
            OR NOT pg_input_is_valid(recorded_at,'timestamptz')""",
        "fact_chain": """SELECT 1 FROM fact_versions f LEFT JOIN fact_versions t ON t.fact_id=f.superseded_by
            WHERE f.superseded_by IS NOT NULL AND (t.fact_id IS NULL OR t.fact_id<=f.fact_id
            OR t.kind<>f.kind OR t.source_id<>f.source_id OR t.lineage_key<>f.lineage_key)""",
        "future_current_candidates": """SELECT 1 FROM fact_versions WHERE status='current'
            AND CASE WHEN pg_input_is_valid(valid_from,'timestamptz') THEN valid_from::timestamptz>now() END""",
        "fact_status_events": """SELECT 1 FROM (
            SELECT e.*,f.status,lead(e.old_status,1,f.status) OVER
            (PARTITION BY e.fact_id ORDER BY changed_at,event_id) AS following
            FROM fact_status_events e LEFT JOIN fact_versions f USING(fact_id)) v
            WHERE status IS NULL OR NOT pg_input_is_valid(changed_at,'timestamptz')
            OR new_status IS DISTINCT FROM following OR old_status=new_status""",
        "node_terms_pending": "SELECT 1 FROM node_terms_pending",
        "orphan_term_queue": """SELECT 1 FROM node_terms_pending p LEFT JOIN nodes n USING(node_id)
            WHERE n.node_id IS NULL""",
        "missing_terms": """SELECT 1 FROM nodes n WHERE NOT EXISTS
            (SELECT 1 FROM node_terms t WHERE t.node_id=n.node_id) AND NOT EXISTS
            (SELECT 1 FROM node_terms_pending p WHERE p.node_id=n.node_id)""",
        "jobs": """SELECT 1 FROM maintenance_jobs WHERE status IN ('queued','running')
            UNION ALL SELECT 1 FROM source_build_steps WHERE status='processing'
            UNION ALL SELECT 1 FROM sources WHERE graph_status='processing' OR rag_status='processing'""",
        "period_unconfirmed": """SELECT 1 FROM maintenance_period_results
            WHERE jsonb_typeof(result_json)<>'object' OR store<>(SELECT store FROM kg_revision)""",
        "vector_outbox": """SELECT 1 FROM vector_outbox o LEFT JOIN
            (SELECT * FROM vector_space_state WHERE state='active' AND store=(SELECT store FROM kg_revision)) s
            USING(kind,space_id,model,dimensions,metric,normalization)
            WHERE s.epoch IS NULL OR generation<1 OR delivered<0 OR delivered>generation OR point_id<1""",
        "vector_dispatch": """SELECT 1 FROM vector_dispatch d LEFT JOIN vector_outbox o
            USING(kind,point_id,space_id,model,dimensions) WHERE o.generation IS NULL
            OR d.generation>o.generation OR (d.generation=o.generation AND d.deleted<>o.deleted)
            OR (d.finished_at IS NULL AND (d.state IN ('blocked','claimed') OR NOT EXISTS (
            SELECT 1 FROM vector_space_state s WHERE s.kind=d.kind AND s.state='active'
            AND s.epoch=d.epoch AND s.space_id=d.space_id AND s.model=d.model AND s.dimensions=d.dimensions)))""",
        "space": """SELECT 1 FROM vector_space_state WHERE state IN ('blocked','building')
            OR (state='active' AND store<>(SELECT store FROM kg_revision))""",
        "generation": """SELECT 1 FROM vector_outbox o JOIN vector_space_state s
            USING(kind,space_id,model,dimensions) WHERE s.state='active' AND o.delivered=o.generation
            AND NOT EXISTS (SELECT 1 FROM vector_dispatch d WHERE d.kind=o.kind AND d.point_id=o.point_id
            AND d.space_id=o.space_id AND d.model=o.model AND d.dimensions=o.dimensions
            AND d.epoch=s.epoch AND d.generation=o.generation AND d.deleted=o.deleted AND d.state='done')""",
        "pending": "SELECT 1 FROM vector_outbox WHERE delivered<generation",
    })
    for kind in ("node", "edge"):
        queries[kind + "_sources"] = f"""SELECT 1 FROM {kind}_sources b
            LEFT JOIN graph_origins g USING(source_id) LEFT JOIN sources s USING(source_id)
            WHERE g.source_id IS NULL OR (s.source_id IS NOT NULL AND
            (s.exists_status IS DISTINCT FROM 'active' OR s.content_hash<>b.content_hash))"""
    for table in ("node_terms", "node_grams"):
        queries[table] = f"SELECT 1 FROM {table} t LEFT JOIN nodes n USING(node_id) WHERE n.node_id IS NULL"
    for table in ("entity_mentions", "relation_mentions", "chunks", "chunk_nodes"):
        sql = f"""SELECT 1 FROM {table} WHERE (char_start IS NULL)<>(char_end IS NULL)
            OR char_start<0 OR char_end<=char_start OR confidence NOT BETWEEN 0 AND 1"""
        if table == "chunks":
            sql += " OR (source_ranges IS NOT NULL AND source_ranges IS NOT JSON ARRAY)"
        if table == "chunk_nodes":
            sql += """ OR weight NOT BETWEEN 0 AND 1 OR weight<>CASE evidence_type
                WHEN 'direct' THEN 1.0 WHEN 'section' THEN 0.5 WHEN 'legacy' THEN 0.1
                WHEN 'document' THEN 0.1 ELSE weight END OR (evidence_type='direct'
                AND (char_start IS NULL OR evidence_text IS NULL OR length(evidence_text)<>char_end-char_start))"""
        queries[table + "_evidence"] = sql
    for table, key in VECTOR_KEYS.items():
        queries[table] = f"""SELECT 1 FROM {table} v FULL JOIN
            (SELECT * FROM vector_outbox WHERE kind='{table}') o ON o.point_id=v.vector_id
            AND o.space_id=v.vector_space_id AND o.model=v.model_name AND o.dimensions=v.dimensions
            WHERE o.point_id IS NULL OR o.deleted<>(v.vector_id IS NULL)"""
        if table != "embeddings":
            owner = "nodes" if key == "node_id" else "groups"
            queries[table.split("_")[0] + "_lag"] = f"""SELECT 1 FROM {table} e LEFT JOIN {owner} n USING({key})
                WHERE n.{key} IS NULL OR e.summary<>n.summary
                OR e.summary_hash<>encode(sha256(convert_to(e.summary,'UTF8')),'hex')"""
    return queries


_CHECKS = _checks()
_WARN = consistency.WARNINGS | {"source_scan", "jobs", "missing_terms", "node_terms_pending", "detached_facts",
                               "future_current_candidates", "pending"}


class _CheckedClient:
    """不改变共享客户端；每次 Qdrant 调用之前再次检查维护预算。"""
    def __init__(self, client, budget):
        self.client, self.budget = client, budget

    def __getattr__(self, name):
        def call(*args, **kwargs):
            self.budget.check()
            result = getattr(self.client, name)(*args, **kwargs)
            self.budget.check()
            return result
        return call


def _vectors(ctx, client, budget, kind, ids, batch):
    budget.check()
    with connection(ctx, deadline=budget.deadline) as db:
        rev = revisions(db)
        rows = db.execute(_ACTIVE, (rev.store,)).fetchall()
        spaces = {row["kind"]: _space(row, rev.store) for row in rows}
        if not ids:
            missing = db.execute("""SELECT DISTINCT kind FROM vector_outbox EXCEPT
                SELECT kind FROM vector_space_state WHERE store=%s AND state='active'""", (rev.store,)).fetchall()
            if missing:
                raise StorageError("未登记向量空间")
    if set(ids) - spaces.keys():
        raise ValueError("向量 scope 只能是已登记的向量表名")
    index = HeavyVectorIndex(ctx, _CheckedClient(client, budget))
    warnings, errors, count, cursor = [], [], 0, None
    if not spaces:
        warnings.append("vector_empty")
    for table in ids or sorted(spaces):
        budget.check()
        space = spaces[table]
        if kind == "vectors":
            while count < batch:
                budget.check()
                if not index.replay_one(budget.deadline, space):
                    break
                count += 1
            continue
        after = 0
        while True:
            budget.check()
            page = (index.compact(space, max_batches=batch) if kind == "vector_compact"
                    else index.reconcile(space, after, batch))
            budget.check()
            count += page.counts.values["checked"]
            errors.extend(f"{table}:{e}" for e in page.errors)
            warnings.extend(page.warnings)
            if kind == "vector_compact":
                cursor = page.next or cursor
                break
            if not page.next or page.errors:
                break
            if int(page.next) <= after:
                raise StorageError("投影游标未前进")
            after = int(page.next)
    budget.check()
    with connection(ctx, deadline=budget.deadline) as db:
        check_expected(rev, revisions(db))
        if sorted(rows, key=lambda r: r["kind"]) != sorted(
                db.execute(_ACTIVE, (rev.store,)).fetchall(), key=lambda r: r["kind"]):
            raise StorageError("对账期间空间代次变化")
        if kind == "vectors" and spaces:
            pending = db.execute("""SELECT count(*) AS n FROM vector_outbox
                WHERE delivered<generation AND kind=ANY(%s)""", (list(ids or spaces),)).fetchone()["n"]
            if pending:
                warnings.append("projection_pending")
    counts = dict(replayed=count, repaired=count) if kind == "vectors" else dict(checked=count)
    return report(counts, warnings, errors, cursor)


def _probe(db, ctx, rev, budget, *, staged=False):
    budget.check()
    if not _current(db, ctx):
        raise StorageError("需要 schema v3")
    check_expected(rev, revisions(db))
    if not staged and db.execute(_PENDING).fetchone()["n"]:
        raise StorageError("投影未排空")
    for key in (*VECTOR_KEYS, "vector_outbox", "vector_dispatch", "space", "generation", "orders",
                "period_unconfirmed", "relations", "hashes", "fact_chain", "fact_interval", "fact_status_events"):
        budget.check()
        if db.execute(_CHECKS[key] + " LIMIT 1").fetchone():
            raise StorageError(f"探测失败：{key}")


def _repair_links(tx, rev, source, batch, budget):
    from_patterns = import_module("core.graph.evidence").direct_links
    row = tx.one("""SELECT content_hash FROM sources WHERE source_id=%s AND exists_status='active'
        AND graph_status='ready' AND rag_status='ready' AND graph_hash=content_hash
        AND rag_hash=content_hash""", (source,))
    if not row or not row["content_hash"]:
        raise ValueError("来源不存在、未就绪或版本不一致")
    pin = Pin(rev=rev, at=_utc(None), boundary=Boundary(), projections={})
    graph, rag = HeavyGraphRepository(tx, pin), HeavyRagRepository(tx, pin)
    patterns = defaultdict(set)
    for item in graph.patterns(source, row["content_hash"]):
        budget.check()
        for word in (item.keyword, *json.loads(item.aliases or "[]")):
            if word.strip():
                patterns[word].add((item.node_id, None, 1.0))
        if item.evidence_text and item.char_start is not None:
            patterns[item.evidence_text].add((item.node_id, item.char_start, item.confidence))
    repaired = 0
    for chunks in batched(rag.by_source(source, row["content_hash"], batch), batch):
        budget.check()
        found = from_patterns((vars(c) for c in chunks), patterns)
        for page in batched(found, batch):
            budget.check()
            links = [Link(chunk_id=c, node_id=n, section_id=s, char_start=a, char_end=b, evidence_text=t,
                          confidence=p, evidence_type="direct", weight=1.0) for c, n, s, a, b, t, p in page]
            repaired += rag.bind(links, missing_only=True)
    return repaired


@dataclass(frozen=True)
class _OrganizeControl(control.Control):
    """在任务局部传递模式，保持三参数回调，不修改共享 context。"""
    use_llm: bool = True


class HeavyMaintenancePort:
    """root 与 UoW.open 的根相同。跨事务切换的前提是调用方已停写、停派并排空。"""

    def __init__(self, context: HeavyContext, client, root: Path, *, read_only=False, portable=False,
                 cancel=None, files_pending=None, ingest=None, refresh_page=None,
                 organize=None, summarize=None):
        self._ctx, self._client = context, client
        self._root = receipts.paths.absolute(str(root))
        if (self._root == self._root.parent or receipts.context_for(context, self._root) != context
                or context.settings.storage.backend != "postgresql"):
            raise ValueError("维护根与 HeavyContext 不匹配")
        self._ops = self._root.parent / f".{self._root.name}.ops"
        self._read_only = read_only or portable
        self._cancel, self._files_pending = cancel, files_pending
        self._ingest = self._refresh_page = self._organize = self._summarize = None
        self._bound = False
        if any(value is not None for value in (ingest, refresh_page, organize, summarize)):
            self.bind(ingest=ingest, refresh_page=refresh_page, organize=organize, summarize=summarize)

    def _control(self, deadline=None):
        return control.Control.start(self._ctx.settings, self._cancel, deadline)

    def bind(self, *, ingest=None, refresh_page=None, organize=None, summarize=None):
        """绑定 Heavy 业务算法；绑定后不可替换，且只读端口永不接受写算法。"""
        if self._read_only:
            raise StorageError("Heavy 只读，禁止绑定维护业务算法")
        callbacks = dict(ingest=ingest, refresh_page=refresh_page, organize=organize, summarize=summarize)
        if getattr(self, "_bound", False) or any(getattr(self, "_" + name, None) is not None for name in callbacks):
            raise StorageError("Heavy 维护业务算法已绑定")
        for name, callback in callbacks.items():
            if callback is not None and not callable(callback):
                raise TypeError(f"{name} 必须可调用")
        self._ingest, self._refresh_page = ingest, refresh_page
        self._organize, self._summarize = organize, summarize
        self._bound = True

    def _graph_task(self, callback, name, expected, budget) -> Report:
        with self._locked(budget):
            with connection(self._ctx, deadline=budget.deadline) as db:
                rev = self._rev(db, expected)
            if callback is None:
                raise StorageError(f"尚未绑定 Heavy {name}算法")
            budget.check()
            result = callback(self._ctx, rev, budget)
            budget.check()
            if not isinstance(result, Report):
                raise StorageError(f"{name}未返回 Report")
            return result

    def organize(self, *, use_llm: bool = True, expected: Revisions | None = None,
                 deadline: float | None = None) -> Report:
        budget = self._control(deadline)
        return self._graph_task(self._organize, "图谱整理", expected,
                                _OrganizeControl(budget.deadline, budget.cancel, use_llm))

    def summarize_groups(self, *, expected: Revisions | None = None,
                         deadline: float | None = None) -> Report:
        return self._graph_task(self._summarize, "群摘要", expected, self._control(deadline))

    def _idle(self):
        if self._files_pending and self._files_pending():
            raise StorageError("存在未完成文件操作")

    @contextmanager
    def _locked(self, budget):
        if (self._read_only or self._root.name.casefold() == STORAGE_DIRECTORY_NAME.casefold()
                or (self._root / "manifest.json").is_file()):
            raise StorageError("Portable 只读，禁止维护写入")
        with budget.locked(get_knowledge_base_lock(self._root)):
            receipts.paths.absolute(str(self._root))
            journal = receipts.paths.absolute(str(self._ops / "switch.json"))
            if journal.exists() and json.loads(receipts.regular(journal).read_bytes())["phase"] == "switching":
                raise StorageError("切换结果未确认，需人工对账")
            yield

    @contextmanager
    def _files(self, budget):
        with (self._locked(budget), budget.locked(get_knowledge_base_lock(self._root / "content")),
              budget.locked(get_knowledge_base_lock(self._root / "content" / "markdown"))):
            self._idle()
            yield

    def _target(self, value, *, new=True, other=None):
        path = receipts.paths.absolute(value)
        receipts.paths.independent(path, self._root, self._ops)
        if other:
            receipts.paths.independent(path, other)
        if new and path.exists():
            raise FileExistsError(path)
        if not new and not path.is_dir():
            raise ValueError("目标目录不存在")
        return path

    def _plan(self, spec, kinds):
        if (not isinstance(spec, Plan) or not isinstance(spec.kind, str) or spec.kind not in kinds
                or not isinstance(spec.expected, Revisions)
                or not isinstance(spec.options, dict) or spec.options or type(spec.batch) is not int
                or not 1 <= spec.batch <= 1024):
            raise ValueError("无效的维护计划、批量或选项")

    def _rev(self, db, expected=None, *, write=False):
        if write:
            receipts.lock(db, self._ctx.schema)
        rev = revisions(db, lock=write)
        check_expected(expected, rev)
        if not _current(db, self._ctx):
            raise StorageError("维护需要 schema v3")
        return rev

    def preflight(self, spec: Plan) -> Report:
        self._plan(spec, {"shadow", "backup", "restore", "rebuild_all", "bootstrap", "rebuild_changed"})
        return self._preflight(spec, self._control())

    def _preflight(self, spec, budget):
        errors = []
        try:
            budget.check()
            if spec.kind == "rebuild_changed":
                if receipts.paths.absolute(spec.target) != self._root:
                    raise ValueError("增量重建只能绑定当前库")
                target = self._root
            else:
                target = self._target(spec.target)
            parent = target
            while not parent.exists():
                budget.check()
                if parent == parent.parent:
                    raise ValueError("目标卷不可用")
                parent = parent.parent
            if not parent.is_dir():
                raise ValueError("目标父目录异常")
            ctx = self._ctx
            with connection(ctx, deadline=budget.deadline) as db:
                self._rev(db, spec.expected)
                if not 180000 <= db.info.server_version < 190000:
                    errors.append("postgresql_version")
                if target != self._root and receipts.exists(db, receipts.context_for(ctx, target).schema):
                    errors.append("target_schema")
                row = db.execute("""SELECT coalesce(sum(pg_total_relation_size(c.oid)),0)::bigint AS bytes,
                    current_setting('max_connections')::int - current_setting('superuser_reserved_connections')::int
                    - (SELECT count(*) FROM pg_stat_activity WHERE backend_type='client backend') + 1 AS quota
                    FROM pg_class c WHERE relnamespace=current_schema::regnamespace AND relkind='r'""").fetchone()
                vectors = db.execute("SELECT count(*) AS n,coalesce(sum(size),0)::bigint AS bytes FROM (" +
                    " UNION ALL ".join(f"SELECT octet_length(vector_blob) AS size FROM {t}" for t in VECTOR_KEYS)
                    + ") v").fetchone()
            files = receipts.documents(self._root, budget)
            size = 0
            for name in files:
                budget.check()
                size += (self._root / name).stat().st_size
            limits = ctx.settings.maintenance
            base, blob = max(_MIB, row["bytes"]), vectors["bytes"]
            counts = dict(shadow_bytes=base, copy_bytes=base+blob, wal_bytes=2*base, blob_bytes=blob,
                          qdrant_bytes=2*blob+vectors["n"]*1024, backup_bytes=base+size,
                          temp_bytes=base+size, free_disk=shutil.disk_usage(parent).free,
                          free_memory=capacity.available_memory(), connections=1, vectors=vectors["n"],
                          max_connections=min(limits.connection_limit, ctx.settings.storage.pool_size, row["quota"]),
                          peak_memory=(limits.reserve_memory_mib+64)*_MIB +
                          spec.batch*ctx.settings.models.embedding_dimensions*64)
            counts["required_disk"] = sum(value for key, value in counts.items() if key.endswith("_bytes")
                                          and key != "blob_bytes") + limits.reserve_disk_mib*_MIB
            for name, need, available in (
                    ("disk", "required_disk", counts["free_disk"]), ("memory", "peak_memory", counts["free_memory"]),
                    ("connections", "connections", counts["max_connections"]),
                    ("vectors", "vectors", limits.vector_capacity)):
                if counts[need] > available:
                    errors.append(name)
            counts["deadline_ms"] = int((budget.deadline - monotonic()) * 1000)
            if counts["deadline_ms"] < ctx.timeout * 1000:
                errors.append("deadline")
            if spec.kind != "backup":
                budget.check()
                if self._client.info().version != "1.21.0":
                    errors.append("qdrant_version")
            with connection(ctx, deadline=budget.deadline) as db:
                self._rev(db, spec.expected)
            budget.check()
            return report(counts, ("disk_estimate_local_volume",), errors)
        except control.Cancelled:
            raise
        except RevisionChanged:
            raise
        except TimeoutError:
            return report({}, errors=("deadline",))
        except (ValueError, OSError):
            return report({}, errors=("target",))
        except Exception:
            budget.check()
            return report({}, errors=("storage_or_version",))

    def _admit(self, spec, budget):
        result = self._preflight(spec, budget)
        if not result.ok:
            raise StorageError("维护预检失败：" + ",".join(result.errors))

    def audit(self, checks: Ids, batch: int = 400) -> Report:
        checks = _ids(checks, batch)
        if set(checks) - _CHECKS.keys() - {"projection", "storage"}:
            raise ValueError("未知巡检项")
        budget, counts, warnings, errors = self._control(), {}, [], []
        budget.check()
        try:
            with connection(self._ctx, deadline=budget.deadline) as db:
                rev = self._rev(db)
                for name in checks or _CHECKS:
                    budget.check()
                    if name in _CHECKS:
                        counts[name] = db.execute(f"SELECT count(*) AS n FROM ({_CHECKS[name]}) q").fetchone()["n"]
                        if counts[name]:
                            (warnings if name in _WARN else errors).append(name)
            if not checks or "projection" in checks:
                result = _vectors(self._ctx, self._client, budget, "vector_reconcile", (), batch)
                counts["projection"] = result.counts.values["checked"]
                errors.extend(result.errors)
                warnings.extend(result.warnings)
            budget.check()
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, rev)
        except RevisionChanged:
            raise
        except (StorageError, ValueError):
            budget.check()
            errors.append("storage")
        return report(counts, warnings, errors)

    def _capture(self, target, rev, budget, pin=None, key=None, state=None):
        ctx = self._ctx
        with connection(ctx, deadline=budget.deadline) as db:
            self._rev(db, rev)
            if pin is not None:
                tx = Session(db, budget.deadline, False)
                if (pin.gate or dict(pin.projections) != projection_epochs(tx, rev.store)
                        or pin.boundary != Boundary() and read_boundary(tx, pin.at) != pin.boundary):
                    raise StorageError("备份 pin 失效")
            if receipts.exists(db, receipts.context_for(ctx, target).schema):
                raise StorageError("目标 schema 已存在")
            if state is None:
                target.mkdir(parents=True, exist_ok=False)
                (target / "copy").mkdir()
            archive = receipts.snapshot(db, budget, target, state, key)
        self._idle()
        with connection(ctx, deadline=budget.deadline) as db:
            self._rev(db, rev)
        return archive

    def backup(self, target: str, pin: Pin) -> Receipt:
        budget = self._control()
        with self._files(budget):
            if not isinstance(pin, Pin) or not isinstance(pin.rev, Revisions):
                raise ValueError("无效备份 pin")
            root = self._target(target)
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, pin.rev)
            self._admit(Plan(kind="backup", target=target, expected=pin.rev, batch=1, options={}), budget)
            archive = self._capture(root, pin.rev, budget, pin)
            files = receipts.documents(self._root, budget, root)
            if files != receipts.documents(self._root, budget):
                raise StorageError("备份期间文件变化")
            self._idle()
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, pin.rev)
                pending = db.execute(_PENDING).fetchone()["n"]
            result = report(dict(tables=len(archive["tables"]), side=len(archive["side"]),
                                 files=len(files), pending=pending), ("projection_pending",) if pending else ())
            return receipts.publish(root, self._root, "backup", pin.rev, result, budget, archive=archive,
                                    files=files, fingerprint=receipts.fingerprint(self._ctx, pin.rev, files))

    def _materialize(self, root, source, archive, rev, files, budget, batch, *, key=None):
        ctx = receipts.context_for(self._ctx, root)
        receipts.check_archive(root, archive, budget)
        recovery = root / "heavy-recovery.json"
        state = dict(source=str(source), schema=ctx.schema, baseline=digest(archive),
                     fingerprint=receipts.fingerprint(self._ctx, rev, files), rev=asdict(rev))
        receipts.save(recovery, dict(state, phase="loading"))
        try:
            return self._build(ctx, root, source, archive, rev, files, budget, batch, key, recovery, state)
        except BaseException:
            receipts.save(recovery, dict(state, phase="quarantine"))
            raise

    def _build(self, ctx, root, source, archive, rev, files, budget, batch, key, recovery, state):
        with connection(ctx, write=True, deadline=budget.deadline) as db:
            new, routes = receipts.load(db, ctx, root, archive, rev, budget)
            _probe(db, ctx, new, budget, staged=True)
        state.update(target_rev=asdict(new), collections=[name for _, name in routes])
        receipts.save(recovery, dict(state, phase="replaying"))
        client = _CheckedClient(self._client, budget)
        # 已提交的是隔离库，不会把旧 delivered 当成新物理集合的健康证明。
        for space, name in routes:
            budget.check()
            if client.collection_exists(name):
                raise StorageError("拒绝复用已存在的物理集合")
            QdrantIndex(client).ensure(space, create=True, collection=name)
        replayed = 0
        worker = HeavyVectorIndex(ctx, client)
        if routes:
            while True:
                budget.check()
                if not worker.replay_one(budget.deadline):
                    break
                replayed += 1
        checked = _vectors(ctx, client, budget, "vector_reconcile", (), batch)
        if not checked.ok:
            raise StorageError("新物理代双向对账失败")
        with connection(ctx, deadline=budget.deadline) as db:
            _probe(db, ctx, new, budget)
            final = receipts.snapshot(db, budget)
        if final["tables"] != archive["tables"] or receipts.documents(root, budget) != files:
            raise StorageError("派生发布期间权威表或文档变化")
        result = report(dict(tables=len(final["tables"]), side=len(final["side"]), identities=len(final["identities"]),
                             replayed=replayed, checked=checked.counts.values["checked"], pending=0),
                        cursor=str(key) if key else None)
        self._idle()
        if key:
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, rev)
            if receipts.documents(self._root, budget) != files:
                raise StorageError("影子构建期间输入变化")
        receipts.save(recovery, dict(state, phase="verified"))
        return receipts.publish(root, source, "shadow" if key else "restore", rev if key else new,
                                result, budget, archive=archive, files=files, target_rev=asdict(new),
                                fingerprint=receipts.fingerprint(self._ctx, rev, files), final=final)

    def restore(self, receipt: Receipt, target: str) -> Receipt:
        budget = self._control()
        with self._files(budget):
            source = self._target(receipt.target, new=False)
            root = self._target(target, other=source)
            data = receipts.verify(source, self._root, "backup", receipt, budget)
            with connection(self._ctx, deadline=budget.deadline) as db:
                if receipts.exists(db, receipts.context_for(self._ctx, root).schema):
                    raise StorageError("目标 schema 已存在")
            root.mkdir(parents=True, exist_ok=False)
            (root / "copy").mkdir()
            for table in receipts.LOAD:
                budget.check()
                with (root / "copy" / table).open("xb") as dst:
                    receipts._stream(source / "copy" / table, budget, dst)
            if receipts.documents(source, budget, root) != data["files"]:
                raise StorageError("备份文件变化")
            return self._materialize(root, source, data["archive"], receipt.rev, data["files"], budget, 400)

    def shadow(self, spec: Plan, checkpoint: str | None = None) -> Receipt:
        budget = self._control()
        with self._files(budget):
            self._plan(spec, {"shadow", "rebuild_all"})
            root = self._target(spec.target, new=checkpoint is None)
            files = receipts.documents(self._root, budget)
            expected = dict(source=str(self._root), target=str(root), plan=digest(asdict(spec)),
                            fingerprint=receipts.fingerprint(self._ctx, spec.expected, files))
            if checkpoint is not None:
                key, state = receipts.checkpoint(checkpoint, self._ops, expected)
                if receipts.documents(root, budget) != files:
                    raise StorageError("断点文件漂移")
            else:
                self._admit(spec, budget)
                key = self._ops / f"shadow-{uuid4().hex}.json"
                state = dict(expected, phase="export", completed=[], tables={}, after="")
                root.mkdir(parents=True, exist_ok=False)
                (root / "copy").mkdir()
                if receipts.documents(self._root, budget, root) != files:
                    raise StorageError("输入文件漂移")
                receipts.save(key, state)
            archive = self._capture(root, spec.expected, budget, key=key, state=state)
            try:
                receipt = self._materialize(root, self._root, archive, spec.expected, files,
                                            budget, spec.batch, key=key)
            except BaseException:
                state["phase"] = "quarantine"
                receipts.save(key, state)
                raise
            state["phase"] = "done"
            receipts.save(key, state)
            return receipt

    def _switch(self, db, ctx, backup, expected, new, data, budget):
        for name in sorted((ctx.schema, self._ctx.schema)):
            receipts.lock(db, name)
        for current, rev, archive in ((self._ctx, expected, data["archive"]), (ctx, new, data["final"])):
            budget.check()
            db.execute(f'SET LOCAL search_path TO "{current.schema}", pg_temp')
            check_expected(rev, revisions(db, lock=True))
            db.execute("LOCK TABLE " + ",".join(receipts.LOAD) + " IN SHARE MODE")
            _probe(db, current, rev, budget)
            if receipts.snapshot(db, budget) != archive:
                raise StorageError("切换前表、周期结果、identity 或投影漂移")
        # 两套受管文件已逐项同哈希，原位保留正式文件；旧 schema 永久保留，不换 Qdrant 别名。
        db.execute(f'ALTER SCHEMA "{self._ctx.schema}" RENAME TO "{backup}"')
        db.execute(f'ALTER SCHEMA "{ctx.schema}" RENAME TO "{self._ctx.schema}"')
        db.execute(f'SET LOCAL search_path TO "{self._ctx.schema}", pg_temp')
        _probe(db, self._ctx, new, budget)
        budget.check()

    def activate(self, receipt: Receipt, expected: Revisions) -> Revisions:
        budget = self._control()
        with self._files(budget):
            if not isinstance(expected, Revisions) or expected != receipt.rev:
                raise ValueError("激活必须使用影子来源版本")
            root = self._target(receipt.target, new=False)
            ctx = receipts.context_for(self._ctx, root)
            data = receipts.verify(root, self._root, "shadow", receipt, budget)
            new = Revisions(**data["target_rev"])
            if new.store == expected.store:
                raise StorageError("新旧 Store 不独立")
            probe = _vectors(ctx, self._client, budget, "vector_reconcile", (), 400)
            if not probe.ok:
                raise StorageError("切换前投影探测失败")
            if receipts.verify(root, self._root, "shadow", receipt, budget) != data:
                raise StorageError("回执漂移")
            files = receipts.documents(self._root, budget)
            if files != data["files"] or receipts.fingerprint(self._ctx, expected, files) != data["fingerprint"]:
                raise StorageError("正式输入或配置已变化")
            self._idle()
            journal = self._ops / "switch.json"
            backup = "kg_" + digest(uuid4().hex)[:40]
            state = dict(phase="switching", backup=backup, shadow=ctx.schema, target=str(root),
                         old=asdict(expected), new=asdict(new), manifest_hash=receipt.manifest_hash)
            receipts.save(journal, state)
            try:
                with connection(self._ctx, write=True, deadline=budget.deadline) as db:
                    self._switch(db, ctx, backup, expected, new, data, budget)
            except BaseException:
                # COMMIT 应答不明时只读确认，绝不能尝试反向切换已接受写入的新库。
                try:
                    with connection(self._ctx, deadline=budget.deadline) as db:
                        if revisions(db) == expected and not receipts.exists(db, backup) and receipts.exists(db, ctx.schema):
                            receipts.save(journal, dict(state, phase="rolled_back"))
                except Exception as error:
                    raise StorageError("切换结果未确认，保留现场等待人工核对") from error
                raise
            receipts.save(journal, dict(state, phase="done"))
            return new

    def refresh_meta(self, domains: frozenset[Domain]) -> None:
        if not isinstance(domains, frozenset) or not domains or not domains <= {"sources", "graph", "rag"}:
            raise ValueError("必须显式指定维护域")
        budget = self._control()
        with self._locked(budget):
            with connection(self._ctx, deadline=budget.deadline) as db:
                rev = self._rev(db)
            # 分页只读脏集，LLM/整理不得在池连接内运行；模型写回必须按传入的 rev 作 CAS。
            pages = []
            if "sources" in domains:
                pages.append(("sources", "SELECT source_id AS id FROM sources"))
            if "graph" in domains:
                pages.extend([("organize", "SELECT node_id AS id FROM nodes"),
                              ("groups", "SELECT group_id AS id FROM groups")])
            if "rag" in domains:
                for table, owner, key in (("entity_embeddings", "nodes", "node_id"),
                                          ("community_embeddings", "groups", "group_id")):
                    pages.append((table, f"""SELECT n.{key} AS id FROM {owner} n LEFT JOIN {table} e USING({key})
                        WHERE btrim(n.summary)<>'' AND (e.vector_id IS NULL OR e.summary<>n.summary
                        OR e.summary_hash<>encode(sha256(convert_to(n.summary,'UTF8')),'hex'))"""))
            for kind, sql in pages:
                after = None
                while True:
                    budget.check()
                    with connection(self._ctx, deadline=budget.deadline) as db:
                        self._rev(db, rev)
                        rows = db.execute(f"""SELECT id FROM ({sql}) q WHERE (%s::text IS NULL OR id>%s)
                            ORDER BY id LIMIT %s""", (after, after, self._ctx.settings.maintenance.batch_documents)).fetchall()
                    if not rows:
                        break
                    ids = tuple(row["id"] for row in rows)
                    if self._refresh_page is None:
                        raise StorageError("缺少共享元数据/整理算法，禁止使用文件库回退")
                    budget.check()
                    updated = self._refresh_page(kind, ids, rev, budget)
                    if not isinstance(updated, Revisions) or updated.store != rev.store:
                        raise StorageError("元数据写回版本无效")
                    rev, after = updated, ids[-1]
            budget.check()
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, rev)

    def bootstrap(self, spec: Plan) -> Report:
        budget = self._control()
        with self._locked(budget):
            self._plan(spec, {"bootstrap", "rebuild_all", "rebuild_changed"})
            if spec.kind == "rebuild_changed":
                if receipts.paths.absolute(spec.target) != self._root:
                    raise ValueError("增量重建仅允许当前库")
                with connection(self._ctx, deadline=budget.deadline) as db:
                    self._rev(db, spec.expected)
                if not self._ingest:
                    raise StorageError("尚未绑定共享增量 ingest")
                budget.check()
                result = self._ingest(self._ctx, spec, budget)
                budget.check()
                if not isinstance(result, Report):
                    raise StorageError("增量 ingest 未返回 Report")
                return result
            root = self._target(spec.target)
            self._admit(spec, budget)
            ctx = receipts.context_for(self._ctx, root)
            with connection(self._ctx, deadline=budget.deadline) as db:
                self._rev(db, spec.expected)
            with connection(ctx, write=True, deadline=budget.deadline) as db:
                rev = receipts.initialize(db, ctx)
                _probe(db, ctx, rev, budget)
                root.mkdir(parents=True, exist_ok=False)
                budget.check()
            return report({"initialized": 1})

    def repair(self, kind: str, ids: Ids, batch: int = 400) -> Report:
        ids = _ids(ids, batch)
        budget = self._control()
        with self._locked(budget):
            if kind in {"vectors", "vector_reconcile", "vector_compact"}:
                return _vectors(self._ctx, self._client, budget, kind, ids, batch)
            if kind not in {"fts", "node_terms", "terms", "chunk_nodes"} or not ids:
                raise ValueError("未知修复类型或缺少明确 scope")
            count = 0
            for part in batched(ids, batch):
                budget.check()
                write = kind != "fts"
                with connection(self._ctx, write=write, deadline=budget.deadline) as db:
                    rev = self._rev(db, write=write)
                    tx = Session(db, budget.deadline, write)
                    with tx.streams:
                        if kind == "fts":
                            # v3 lexical 直接匹配 chunks.content，无独立 FTS posting。
                            count += tx.one("SELECT count(*) AS n FROM chunks WHERE source_id=ANY(%s)",
                                            (list(part),))["n"]
                        elif kind == "chunk_nodes":
                            for source in part:
                                budget.check()
                                count += _repair_links(tx, rev, source, batch, budget)
                        else:
                            refresh(tx, part)
                            count += len(part)
                        budget.check()
            if kind == "fts":
                return report({"checked": count, "repaired": 0}, ("literal_no_fts_index",))
            return report({"repaired": count})

    def run_period(
        self, period: str, bucket: str, action: Callable[[str], JSON],
        deadline: float | None = None,
    ) -> JSON:
        if period not in control.PERIODS or not isinstance(bucket, str) or not bucket.strip():
            raise ValueError("未知周期或空桶")
        limits = self._ctx.settings.maintenance
        end = monotonic() + limits.period_timeouts.get(period, limits.timeout_seconds)
        budget = self._control(min(end, deadline) if deadline is not None else end)
        key = f"{period}:{bucket}"
        with self._locked(budget):
            with connection(self._ctx, write=True, deadline=budget.deadline) as db:
                rev = self._rev(db, write=True)
                params = (rev.store, period, bucket)
                row = db.execute("""SELECT result_json FROM maintenance_period_results
                    WHERE store=%s AND period=%s AND bucket=%s""", params).fetchone()
                if row is not None:
                    if not isinstance(row["result_json"], dict):
                        raise StorageError(f"{key} 动作结果未确认，须先核对副作用")
                    return row["result_json"]
                signature = inspect.signature(action)
                try:
                    signature.bind(key, budget)
                    args = (key, budget)
                except TypeError:
                    signature.bind(key)
                    args = (key,)
                budget.check()
                # JSON null 是不确定标志，不是成功结果。跨进程崩溃后也不能盲重放。
                db.execute("""INSERT INTO maintenance_period_results(store,period,bucket,result_json)
                    VALUES (%s,%s,%s,'null'::jsonb)""", params)
            try:
                budget.check()
                result = action(*args)
                budget.check()
                if not isinstance(result, dict):
                    raise ValueError("周期动作必须返回 JSON 字典")
                payload = receipts.canonical(result).decode()
                with connection(self._ctx, write=True, deadline=budget.deadline) as db:
                    if self._rev(db, write=True).store != rev.store:
                        raise StorageError("周期执行期间 Store 已变化")
                    budget.check()
                    if db.execute("""UPDATE maintenance_period_results SET result_json=%s::jsonb,
                        created_at=CURRENT_TIMESTAMP WHERE store=%s AND period=%s AND bucket=%s
                        AND result_json='null'::jsonb""", (payload, *params)).rowcount != 1:
                        raise StorageError("周期结果登记冲突")
                return result
            except (control.Cancelled, TimeoutError) as exc:
                if hasattr(exc, "add_note"):
                    exc.add_note(f"{key} 结果未记，须先核对副作用")
                raise
            except Exception as exc:
                raise StorageError(f"{key} 动作结果未确认，须先核对副作用") from exc
