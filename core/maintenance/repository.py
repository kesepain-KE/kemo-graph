"""Lite 显式维护端口。切换要求调用方先排空服务与 worker；锁只覆盖本进程。"""
from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
import inspect
import json
from pathlib import Path
import sqlite3
from uuid import UUID, uuid4

from core.graph.evidence import repair_chunk_nodes_for_source
from core.graph.meta import refresh_graph_meta
from core.maintenance import backup as snapshots, capacity, consistency, control, rebuild, receipts
from core.maintenance.batches import inventory
from core.maintenance.capacity import RebuildError
from core.maintenance.control import Control
from core.rag import vector_journal
from core.settings import AppConfig
from core.storage import (
    DatabasePaths, connect_rag, get_database_paths, get_knowledge_base_lock,
    read_rag_meta, write_rag_meta,
)
from core.storage.chunk_index import prepare_chunk_search, repair_chunk_search
from core.storage.contracts import require_lite
from core.storage.contracts.repository import (
    Counts, Domain, Ids, JSON, Pin, Plan, Receipt, Report, RevisionChanged, Revisions, StorageError,
)
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork
from core.storage.lite_repository.rag_unit_of_work import LiteRagUnitOfWork
from core.storage.lite_repository.revision import connection, probe_revisions
from core.storage.lite_snapshot import DATABASES, files
from core.storage.portable import STORAGE_DIRECTORY_NAME

_REBUILDS = {"rebuild_all", "rebuild_changed"}
_CHECKS = set(consistency.CHECKS) | set(consistency.INDEXES) | {
    "main", "g", "r", "cache", "storage", "projection", "space", "cache_version",
    "backup_freshness", "source_scan", "entity_mentions_evidence", "relation_mentions_evidence",
    "chunks_evidence", "chunk_nodes_evidence", "chunk_binding", "chunk_fts_v1",
    "node_terms", "node_grams", "node_terms_pending", "missing_terms", "orphan_term_queue",
    "term_schema", "fact_schema", "orphan_facts", "detached_facts", "fact_chain",
    "fact_interval", "future_current_candidates", "fact_status_events",
}


def _report(counts: dict, warnings=(), errors=(), cursor=None) -> Report:
    numbers = {key: int(value) for key, value in counts.items() if isinstance(value, (int, float))}
    return Report(ok=not errors, counts=Counts(values=numbers), warnings=tuple(warnings),
                  errors=tuple(errors), next=cursor)


def _batch(batch: int) -> None:
    if type(batch) is not int or batch <= 0:
        raise ValueError("batch 必须为正整数")


def _ids(ids: Ids) -> None:
    if (isinstance(ids, str) or not isinstance(ids, Sequence)
            or any(not isinstance(item, str) or not item.strip() for item in ids)):
        raise ValueError("必须提供非空字符串组成的序列")


def _existing_parent(path: Path) -> Path:
    while not path.exists():
        if path.parent == path:
            raise ValueError("目标卷不可用")
        path = path.parent
    if not path.is_dir():
        raise ValueError("目标父路径不是目录")
    return path


class LiteMaintenancePort:
    def __init__(
        self, paths: DatabasePaths, settings: AppConfig,
        revisions: Revisions | Callable[[], Revisions], *, read_only: bool = False,
    ):
        require_lite(settings)
        self.paths = replace(paths, read_only=read_only or paths.read_only)
        self._settings = settings
        self._revisions = revisions
        self._bound = self._read_rev()
        self._root = paths.data_dir
        self._ops = self._root.parent / f".{self._root.name}.ops"

    def _read_rev(self) -> Revisions:
        rev = self._revisions() if callable(self._revisions) else self._revisions
        if not isinstance(rev, Revisions) or not isinstance(rev.store, str) or not rev.store.strip():
            raise ValueError("无效的 Store 身份")
        return rev

    def _current(self, expected: Revisions | None = None) -> Revisions:
        current = self._read_rev()
        if current.store != self._bound.store:
            raise RevisionChanged(self._bound, current)
        if expected is not None and current != expected:
            raise RevisionChanged(expected, current)
        return current

    def _deadline(self, deadline: float | None = None) -> float:
        return Control.start(self._settings, deadline=deadline).deadline

    def _control(self, deadline: float | None = None) -> Control:
        budget = Control(self._deadline(deadline))
        budget.check()
        return budget

    def _require_write(self) -> None:
        if self.paths.read_only:
            raise StorageError("Portable 只读，禁止维护写入")
        require_lite(self._settings)
        self._current()
        if self.paths != get_database_paths(self._root) or self._root == self._root.parent:
            raise ValueError("非规范 Lite 路径")
        for path in (*vars(self.paths).values(), self._ops, self._ops / "switch.json"):
            if isinstance(path, Path) and path.resolve() != path:
                raise ValueError("维护路径不能经过链接")
        if rebuild._load(self._ops / "switch.json").get("phase") == "switching":
            raise RebuildError("切换状态不明，须先核对旧库与影子库")

    @contextmanager
    def _locked(self, budget, *, vectors=False):
        with budget.locked(get_knowledge_base_lock(self._root)):
            self._require_write()
            if vectors:
                with budget.locked(get_knowledge_base_lock(self.paths.vector_index_dir)):
                    yield
            else:
                yield

    def _external(self) -> Path:
        if (self._root.name.casefold() == STORAGE_DIRECTORY_NAME.casefold()
                or (self._root / "manifest.json").is_file()):
            return receipts.absolute(str(self._root / "content" / "markdown"))
        return self._settings.resolve_external_dir()

    def _target(self, value, *, new=True, other=None) -> Path:
        path = receipts.absolute(value)
        receipts.independent(path, self._root, self._ops, self._external())
        if other is not None:
            receipts.independent(path, other)
        if new and path.exists():
            raise FileExistsError(path)
        _existing_parent(path)
        return path

    def _plan(self, spec, kinds):
        if not isinstance(spec, Plan) or not isinstance(spec.kind, str) or spec.kind not in kinds:
            raise ValueError("不支持的维护计划")
        _batch(spec.batch)
        if (not isinstance(spec.expected, Revisions) or not isinstance(spec.options, dict)
                or (spec.kind in _REBUILDS | {"shadow"} and spec.batch > 1024)):
            raise ValueError("维护计划的版本、批量或选项无效")
        self._current(spec.expected)
        return receipts.absolute(spec.target)

    def _inventory(self, budget):
        root = self._external()
        if self._root.is_relative_to(root):
            raise RebuildError("输入目录不能包含正式库")
        return inventory(replace(self.paths, read_only=True), root, self._settings, budget)

    def preflight(self, spec: Plan) -> Report:
        budget = self._control()
        self._plan(spec, _REBUILDS | {"shadow", "backup", "restore"})
        target = self._target(spec.target)
        if spec.kind in {"backup", "restore"}:
            capacity.snapshot_preflight(self.paths, target, self._settings)
            sizes = [path.stat().st_size for _, path in files(self.paths)]
            result = dict(files=len(sizes), existing_bytes=sum(sizes), connections=6)
        else:
            work, _, _ = self._inventory(budget)
            result = capacity.preflight(_existing_parent(target), work, self._settings)
        budget.check()
        self._current(spec.expected)
        return _report(result, result.get("warnings", ()), result.get("problems", ()))

    def audit(self, checks: Ids, batch: int = 400) -> Report:
        _batch(batch)
        _ids(checks)
        if set(checks) - _CHECKS:
            raise ValueError("未知巡检项")
        try:
            rev = self._current()
            settings = self._settings.model_copy(deep=True)
            settings.vector_search.flat_batch_size = min(batch, settings.vector_search.flat_batch_size)
            results = consistency.inspect_consistency(
                replace(self.paths, read_only=True), settings, deadline=self._deadline()
            )["checks"]
            self._current(rev)
        except RevisionChanged:
            raise
        except (StorageError, sqlite3.Error, OSError, ValueError, KeyError, TypeError):
            return _report({}, errors=("storage",))
        selected = dict.fromkeys(checks or results)
        for key in ("storage", "projection", "term_schema", "fact_schema"):
            if key in results and results[key]["status"] == "error":
                selected[key] = None
        counts, warnings, errors = {}, [], []
        for key in selected:
            item = results.get(key, {})
            status = item.get("status")
            counts[key] = item.get("count", item.get("pending")) or 0
            if status == "error":
                errors.append(key)
            elif status == "warning":
                warnings.append(key)
        return _report(counts, warnings, errors)

    def backup(self, target: str, pin: Pin) -> Receipt:
        budget = self._control()
        with self._locked(budget, vectors=True):
            if not isinstance(pin, Pin) or not isinstance(pin.rev, Revisions):
                raise ValueError("无效的备份版本")
            rev = self._current(pin.rev)
            destination = self._target(target)
            manifest = snapshots.backup_lite(
                self.paths, destination, self._settings, deadline=budget.deadline
            )
            self._current(rev)
            report = _report(dict(files=len(manifest["files"])), manifest["evidence"]["warnings"])
            return receipts.publish("backup", self._root, destination, rev, report, budget,
                                    backup=manifest)

    def restore(self, receipt: Receipt, target: str) -> Receipt:
        self._require_write()
        budget = self._control()
        source = self._target(receipt.target, new=False)
        scratch = self._target(target, other=source)
        if receipt.rev.store != self._bound.store:
            raise RevisionChanged(receipt.rev, self._bound)
        receipts.verify("backup", self._root, receipt, budget)
        evidence = snapshots.restore_lite(source, scratch, self._settings, deadline=budget.deadline)
        # 先完成原样对账，再给 scratch 换代；即便日后迁回原路径也不能复用旧身份。
        paths = get_database_paths(scratch)
        for field in ("sources_db", "graph_db", "rag_db"):
            with connection(getattr(paths, field), budget.deadline, write=True) as db:
                db.execute("UPDATE kg_revision SET instance=? WHERE id=1", (uuid4().hex,))
                db.commit()
        rev = probe_revisions(paths, budget.deadline, check_tables=True)
        report = _report(dict(tables=len(evidence["tables"])), evidence["warnings"])
        return receipts.publish("restore", source, scratch, rev, report, budget)

    def shadow(self, spec: Plan, checkpoint: str | None = None) -> Receipt:
        self._require_write()
        budget = self._control()
        self._plan(spec, _REBUILDS)
        target = self._target(spec.target, new=checkpoint is None)
        source_rev = self._current(spec.expected)
        work, _, fingerprint = self._inventory(budget)
        if checkpoint:
            key = receipts.absolute(checkpoint)
            if not key.is_relative_to(self._ops) or key == self._ops:
                raise ValueError("checkpoint 必须位于本库 ops 目录内")
        else:
            key = self._ops / f"shadow-{uuid4().hex}.json"
        if checkpoint:
            state = json.loads(key.read_text(encoding="utf-8"))
            if state.get("fingerprint") != fingerprint or state.get("source") != str(self._root) or state.get("target") != str(target):
                raise RebuildError("断点不属于当前 source/fingerprint/target")
            resume = True
        else:
            state = {"generation": uuid4().hex, "source": str(self._root), "target": str(target),
                     "fingerprint": fingerprint, "after": "", "confirmed": 0, "batches": 0, "phase": "building"}
            resume = False
        key.parent.mkdir(parents=True, exist_ok=True)
        rebuild._save(key, state)
        with self._locked(budget, vectors=True):
            builder = rebuild._shadow_builder(self.paths, target, self._external(), self._settings,
                                              budget, self._ops, work, state, key, resume)
            try:
                _, validation = rebuild._build_shadow(builder, self.paths, work, state, key, resume)
                # BatchIngestor builds the projection files before the Lite revision
                # metadata is installed. Install only the revision/triggers on the
                # isolated shadow; never initialize the formal Store here.
                from core.storage.facade import LiteStore
                LiteStore(get_database_paths(target))
                state["phase"] = "done"
                rebuild._save(key, state)
                report = _report({"processed": state["confirmed"], "vectors": validation.get("vectors", 0),
                                  "nodes": validation.get("nodes", 0), "edges": validation.get("edges", 0),
                                  "batches": state["batches"], "checkpoint": 1},
                                 validation.get("warnings", ()), cursor=str(key))
                return receipts.publish("shadow", self._root, target, source_rev, report, budget,
                                        fingerprint=fingerprint, shadow=str(target), generation=state["generation"],
                                        backup_path=str(target.parent / f".{target.name}.backup-{uuid4().hex}"))
            except BaseException:
                state["phase"] = "failed"
                rebuild._save(key, state)
                raise

    def activate(self, receipt: Receipt, expected: Revisions) -> Revisions:
        self._require_write()
        budget = self._control()
        if not isinstance(expected, Revisions):
            raise ValueError("无效的目标版本")
        target = receipts.absolute(receipt.target)
        if receipt.rev.store != self._bound.store:
            raise RevisionChanged(receipt.rev, self._bound)
        manifest = receipts.verify("shadow", self._root, receipt, budget)
        current = self._current(expected)
        if current != expected or not manifest.get("fingerprint"):
            raise RevisionChanged(expected, current)
        with self._locked(budget, vectors=True):
            manifest = receipts.verify("shadow", self._root, receipt, budget)
            current = self._current(expected)
            if current != expected or not manifest.get("fingerprint"):
                raise RevisionChanged(expected, current)
            if self._inventory(budget)[2] != manifest["fingerprint"]:
                raise RebuildError("正式库输入或配置指纹已变化，拒绝激活")
            backup = receipts.absolute(manifest.get("backup_path") or str(self._root.parent / f".{self._root.name}.backup-{uuid4().hex}"))
            if backup.exists():
                raise FileExistsError(backup)
            rebuild._save(self._ops / "switch.json", {"phase": "switching", "shadow": str(target), "backup": str(backup)})
            try:
                swap = rebuild._swap_projection_storage if self._external().is_relative_to(self._root) else rebuild._swap_directories
                swap(self._root, target, backup)
                rebuild._save(self._ops / "switch.json", {"phase": "done", "backup": str(backup)})
            except BaseException:
                if self._root.is_dir() and (not backup.exists() or not any(backup.iterdir())):
                    rebuild._save(self._ops / "switch.json", {"phase": "rolled_back"})
                raise
        return probe_revisions(get_database_paths(self._root), budget.deadline, check_tables=True)

    def refresh_meta(self, domains: frozenset[Domain]) -> None:
        if not isinstance(domains, frozenset) or not domains or not domains <= {"sources", "graph", "rag"}:
            raise ValueError("domains 只允许 sources/graph/rag 的非空子集")
        self._require_write()
        with self._locked(self._control()):
            if "graph" in domains:
                class _Context: paths = self.paths
                refresh_graph_meta(_Context(), changed=False)
            if "rag" in domains:
                from core.rag.engine import RAGEngine
                RAGEngine(self._root, settings=self._settings)._refresh_meta()

    def bootstrap(self, spec: Plan) -> Report:
        self._plan(spec, _REBUILDS)
        self._require_write()
        target = receipts.absolute(spec.target)
        if target.exists() and any(target.iterdir()):
            if target != self._root or spec.kind != "rebuild_changed":
                raise ValueError("bootstrap 目标非空")
        if not target.exists():
            from core.storage.schema import initialize_databases
            initialize_databases(target, self._settings)
        if spec.kind == "rebuild_changed":
            result = rebuild.KnowledgeBaseRebuilder(target, self._external(), settings=self._settings).rebuild_changed()
            return _report({"processed": result.get("processed", 0)})
        return _report({"initialized": 1})

    def _vector_spaces(self, deadline: float) -> tuple:
        """Return the currently declared Lite vector spaces with bound Store identity."""
        with LiteRagUnitOfWork.open(self._settings, self._root, read_only=True) as unit:
            with unit.rag_snapshot(deadline=deadline) as snapshot:
                return tuple(state.space for state in snapshot.rag.spaces())

    def repair(self, kind: str, ids: Ids, batch: int = 400) -> Report:
        _batch(batch); _ids(ids); self._require_write(); budget = self._control()
        with self._locked(budget, vectors=True):
            if kind == "chunk_nodes":
                return _report({"repaired": sum(repair_chunk_nodes_for_source(self.paths, source_id) for source_id in ids)})
            if kind == "node_terms":
                with LiteGraphUnitOfWork.open(self._settings, self._root) as unit:
                    with unit.graph_write(deadline=budget.deadline) as tx:
                        tx.graph.refresh_terms(ids); tx.publish()
                return _report({"repaired": len(ids)})
            if kind == "fts":
                source_ids = tuple(dict.fromkeys(ids))
                if not source_ids:
                    with closing(connect_rag(self.paths, file_temp_store=True)) as db:
                        count = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
                        prepare_chunk_search(db, rebuild=True)
                    return _report({"repaired": count})
                repaired = 0
                for start in range(0, len(source_ids), batch):
                    with closing(connect_rag(self.paths, file_temp_store=True)) as db:
                        repaired += repair_chunk_search(db, source_ids[start:start + batch])
                return _report({"repaired": repaired})
            if kind in {"vectors", "vector_reconcile", "vector_compact"}:
                from core.rag.vector_repository import LiteVectorIndex
                spaces = self._vector_spaces(budget.deadline)
                if not spaces:
                    return _report({"repaired": 0}, warnings=("vector_empty",))
                index = LiteVectorIndex(self._settings, self._root)
                if kind == "vectors":
                    replayed = 0
                    while replayed < batch:
                        budget.check()
                        if not index.replay_one(budget.deadline):
                            break
                        replayed += 1
                    return _report({"replayed": replayed, "repaired": replayed})
                if kind == "vector_reconcile":
                    checked = 0
                    warnings = []
                    errors = []
                    for space in spaces:
                        after = 0
                        while True:
                            budget.check()
                            result = index.reconcile(space, after, batch)
                            checked += result.counts.values.get("checked", 0)
                            warnings.extend(result.warnings)
                            errors.extend(result.errors)
                            if not result.next:
                                break
                            try:
                                next_after = int(result.next)
                            except (TypeError, ValueError) as exc:
                                raise StorageError("向量 reconcile 游标无效") from exc
                            if next_after <= after:
                                raise StorageError("向量 reconcile 游标未前进")
                            after = next_after
                    return _report({"checked": checked}, warnings, errors)
                counts = {}
                warnings = []
                errors = []
                cursor = None
                for space in spaces:
                    budget.check()
                    result = index.compact(space, force=True, max_batches=batch)
                    for key, value in result.counts.values.items():
                        counts[key] = counts.get(key, 0) + value
                    warnings.extend(result.warnings)
                    errors.extend(result.errors)
                    if result.next is not None:
                        cursor = result.next
                return _report(counts, warnings, errors, cursor)
        raise ValueError("未知或未授权的修复类型")

    def run_period(self, period: str, bucket: str, action: Callable[[str], JSON], deadline: float | None = None) -> JSON:
        self._require_write()
        try:
            parameters = tuple(inspect.signature(action).parameters.values())
        except (TypeError, ValueError) as exc:
            raise TypeError("action 必须是可检查签名的单参数或双参数调用") from exc
        positional = tuple(parameter for parameter in parameters if parameter.kind in (
            inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD
        ))
        variadic = any(parameter.kind == inspect.Parameter.VAR_POSITIONAL for parameter in parameters)
        if variadic or len(positional) == 2:
            invoke = lambda key, control: action(key, control)
        elif len(positional) == 1:
            invoke = lambda key, control: action(key)
        else:
            raise TypeError("action 必须接受 key 或 key, control")
        ledger = self._ops / "maintenance-ledger.db"; ledger.parent.mkdir(parents=True, exist_ok=True)
        return control.run_period(ledger, self._settings, period, bucket,
                                  invoke, deadline=deadline)

