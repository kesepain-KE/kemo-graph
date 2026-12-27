from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from core.common import write_bytes_atomic
from core.ingest import Ingestor as Ingestor
from core.maintenance.batches import BatchIngestor, GuardedIngestor, inventory, vector_count
from core.maintenance.capacity import RebuildError, Workload, preflight
from core.maintenance.consistency import audit, projection, vector_identity
from core.maintenance.control import Control, JobProgress
from core.observability import DailyTSVLogger
from core.settings import AppConfig, load_config
from core.storage import (
    connect_sources,
    get_database_paths,
    get_knowledge_base_lock,
    initialize_databases,
)
from core.storage.lite_snapshot import DATABASES, file_hash, sqlite_backup

ProgressCallback = Callable[[float, str], None]


class KnowledgeBaseRebuilder:
    def __init__(
        self,
        data_dir: Path | str | None = None,
        external_dir: Path | str | None = None,
        *,
        settings: AppConfig | None = None,
    ) -> None:
        self.settings = settings or load_config()
        root = get_database_paths(data_dir or self.settings.resolve_data_dir()).data_dir
        self._ops = root.parent / f".{root.name}.ops"
        self._switch = self._ops / "switch.json"
        if self._ops.resolve() != self._ops or _load(self._switch).get("phase") == "switching":
            raise RebuildError(f"切换状态不明，须先核对旧库与影子库：{self._switch}")
        self.paths = initialize_databases(root, self.settings)
        self.external_dir = (
            Path(external_dir).expanduser().resolve()
            if external_dir is not None
            else self.settings.resolve_external_dir()
        )
        self._write_lock = get_knowledge_base_lock(self.paths.data_dir)
        self._logger = DailyTSVLogger(
            self.settings.resolve_log_dir(),
            self.settings.log_level,
        )

    def rebuild_changed(
        self,
        *,
        progress: ProgressCallback | None = None,
        cancel=None,
        deadline=None,
    ) -> dict[str, Any]:
        control = (
            progress.control
            if isinstance(progress, JobProgress)
            else Control.start(self.settings, cancel, deadline)
        )
        with control.locked(self._write_lock):
            _progress(progress, 0.05, "扫描变化、新增、删除及上次失败的文档")
            # 不为增量预检重新哈希整个目录。扫描器负责文档数及哈希预算。
            work = Workload(0, vector_count(self.paths), incremental=True)
            preflight(self.paths.data_dir, work, self.settings)
            with projection(self.paths, control) as db:
                try:
                    identity = vector_identity(db, self.paths, self.settings)
                except ValueError as exc:
                    raise RebuildError(f"需全量影子重建：{exc}") from exc
            ingestor = GuardedIngestor(self.paths, self.external_dir, self.settings, control)
            ingestor.checked_vectors = work.vectors
            ingestor.space = identity["vector_space_id"] or ingestor.space
            control.check()
            result = ingestor.ingest(mode="both", retry_failed=True)
            control.check()
        _progress(progress, 0.95, "Graph、RAG 与 FAISS 增量重建完成")
        if int(result.get("failed", 0)):
            raise RebuildError(
                f"变化文档重建有 {result['failed']} 个失败项：" + _failed_details(result)
            )
        return result

    def rebuild_all(
        self,
        *,
        progress: ProgressCallback | None = None,
        request_id: str | None = None,
        cancel=None,
        deadline=None,
    ) -> dict[str, Any]:
        """相同请求键可重放完成回执；无键时只自动续跑尚未完成的批次。"""
        started = time.monotonic()
        control = (
            progress.control
            if isinstance(progress, JobProgress)
            else Control.start(self.settings, cancel, deadline)
        )
        root = self.paths.data_dir
        if root == root.parent or root.is_relative_to(self.external_dir):
            raise RebuildError(f"拒绝重建不安全的数据目录：{root}")
        if request_id is not None and not request_id.strip():
            raise ValueError("request_id 不能为空")
        key = hashlib.sha256(request_id.encode()).hexdigest()[:32] if request_id else "current"
        with control.locked(self._write_lock):
            if _load(self._switch).get("phase") == "switching":
                raise RebuildError(f"切换状态不明：{self._switch}")
            _progress(progress, 0.01, "检查资源、依赖和输入版本")
            work, inputs, fingerprint = inventory(self.paths, self.external_dir, self.settings, control)
            receipt = self._ops / f"{key}.json"
            state = _load(receipt)
            if request_id and state.get("phase") == "done":
                if inputs != state["inputs"]:
                    raise RebuildError("请求键已用于不同输入，请使用新键")
                return state["result"]
            report = preflight(root.parent, work, self.settings)
            control.check()
            self._ops.mkdir(exist_ok=True)
            resume = state.get("phase") in {"building", "validating", "failed"}
            if resume and fingerprint != state["fingerprint"]:
                if request_id:
                    raise RebuildError("续跑输入或模型已变化，请使用新键重建")
                resume = False
            if not resume:
                state = dict(
                    phase="seeding",
                    generation=uuid4().hex,
                    inputs=inputs,
                    fingerprint=fingerprint,
                    after="",
                    confirmed=0,
                    batches=0,
                )
            generation = UUID(state["generation"]).hex
            shadow = root.parent / f".{root.name}.rebuild-{generation}"
            builder = _shadow_builder(
                self.paths, shadow, self.external_dir, self.settings, control, self._ops,
                work, state, receipt, resume,
            )
            try:
                _, validation = _build_shadow(builder, self.paths, work, state, receipt, resume, progress)
                embedded = self.external_dir.is_relative_to(root)
                prefix = f"{root.name}-backup-" if embedded else f".{root.name}.backup-"
                backup = root.parent / (prefix + uuid4().hex)
                control.check()
                _save(self._switch, dict(phase="switching", shadow=str(shadow), backup=str(backup)))
                try:
                    swap = _swap_projection_storage if embedded else _swap_directories
                    with control.locked(get_knowledge_base_lock(self.paths.vector_index_dir)):
                        swap(root, shadow, backup)
                except Exception:
                    if root.is_dir() and (not backup.exists() or not any(backup.iterdir())):
                        _save(self._switch, dict(phase="rolled_back"))
                    raise
            except BaseException:
                state["phase"] = "failed"
                _save(receipt, state)
                self._log("rebuild_all_interrupted", str(receipt), level="ERROR")
                raise

            count = state["confirmed"]
            result = {
                "ingest": dict(
                    processed=count,
                    graph_updated=count,
                    rag_updated=count,
                    failed=0,
                    skipped=0,
                    details=[],
                    details_mode="aggregate",
                ),
                "validation": validation,
                "stable_source_ids": state["stable"],
                "backup_path": str(backup),
                "checkpoint": str(receipt),
                "preflight": report,
                "batches": state["batches"],
                "resumed": resume,
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            }
            state.update(phase="done", result=result)
            _save(receipt, state)
            _save(self._switch, dict(phase="done"))
            self._log("rebuild_all_done", str(backup), result["elapsed_ms"])
            return result

    def _log(
        self,
        action: str,
        detail: str,
        elapsed_ms: int | str = "-",
        *,
        level: str = "INFO",
    ) -> None:
        try:
            self._logger.log("rebuilder", action, detail, elapsed_ms, level)
        except Exception:
            pass


def _shadow_builder(source, shadow, external, settings, control, scratch, work, state, receipt, resume):
    if shadow.resolve() != shadow:
        raise RebuildError("影子目录路径异常")
    if resume:
        paths = get_database_paths(shadow)
        if not all(getattr(paths, f).is_file() for f in DATABASES):
            raise RebuildError(f"影子库缺失，拒绝续跑：{shadow}")
    else:
        shadow.mkdir()
        paths = initialize_databases(shadow, settings)
    _guard_extensions(source, paths, control)
    builder = BatchIngestor(paths, external, settings, control, scratch)
    builder.checked_vectors = work.vectors
    if not resume:
        state["stable"] = builder.seed(source)
        state["phase"] = "building"
        _save(receipt, state)
    return builder


def _build_shadow(builder, source, work, state, receipt, resume, progress=None):
    """只构建和验证，正式目录切换由调用方单独执行。"""
    paths, control = builder.paths, builder.control
    builder.recover()
    if resume:
        builder._get_rag_engine().ensure_index_consistency()
    while page := builder.next_page(state["after"]):
        control.check()
        result = builder.ingest(mode="both", retry_failed=True)
        control.check()
        if result.get("failed"):
            raise RebuildError(
                f"影子知识库有 {result['failed']} 个失败项：" + _failed_details(result)
            )
        state["after"] = page[-1]["relative_path"]
        state["confirmed"] += len(page)
        state["batches"] += 1
        state["phase"] = "building"
        _save(receipt, state)
        _progress(
            progress,
            0.08 + 0.7 * state["confirmed"] / max(1, work.documents),
            f"已确认 {state['confirmed']} / {work.documents} 个来源",
        )
        control.check()
    state["phase"] = "validating"
    _save(receipt, state)
    _progress(progress, 0.8, "校验来源、图、切片与三类向量")
    validation = _validate_shadow(paths, source, builder.settings, control)
    _progress(progress, 0.93, "校验通过，复核输入并切换")
    control.check()
    if inventory(source, builder.external_dir, builder.settings, control)[2] != state["fingerprint"]:
        raise RebuildError("重建期间来源或配置变化，拒绝切换")
    _verify_inputs(paths, builder.external_dir, work.documents, control)
    _guard_extensions(source, paths, control)
    _copy_job_history(source.sources_db, paths.sources_db, control)
    _copy_search_cache_history(source.search_cache_db, paths.search_cache_db, control)
    return paths, validation


def _load(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _save(path, state):
    write_bytes_atomic(path, json.dumps(state, ensure_ascii=False, indent=2).encode())


def _rebuildable_facts(db: sqlite3.Connection) -> bool:
    tables = {
        name for (name,) in db.execute(
            "SELECT name FROM g.sqlite_schema WHERE name IN ('fact_versions','fact_status_events')"
        )
    }
    if "fact_status_events" in tables and db.execute(
        "SELECT 1 FROM g.fact_status_events LIMIT 1"
    ).fetchone():
        return False
    if "fact_versions" not in tables:
        return True
    total = db.execute("SELECT count(*) FROM g.fact_versions").fetchone()[0]
    if not total:
        return True

    # 每种绑定的 (对象, 来源) 唯一。总数相等且逐个命中，才能排除重复、缺失和额外快照。
    bindings = db.execute(
        "SELECT (SELECT count(*) FROM g.node_sources) + (SELECT count(*) FROM g.edge_sources)"
    ).fetchone()[0]
    if total != bindings:
        return False
    # 单查替代链，避免 SQLite 按 superseded_by IS NULL 为每条绑定反复扫描全部未替代版本。
    if db.execute("SELECT 1 FROM g.fact_versions WHERE superseded_by IS NOT NULL LIMIT 1").fetchone():
        return False
    for kind in ("node", "edge"):
        evidence = "b.evidence" if kind == "node" else "NULL"
        if db.execute(f"""
            SELECT 1 FROM g.{kind}_sources b WHERE NOT EXISTS (
                SELECT 1 FROM g.fact_versions f
                WHERE f.kind='{kind}' AND f.subject_id=b.{kind}_id AND f.source_id=b.source_id
                  AND f.content_hash=b.content_hash AND f.evidence_weight IS b.evidence_weight
                  AND f.evidence IS {evidence} AND f.status='current'
                  AND f.recorded_basis IN ('binding','migration')
                  AND f.valid_from IS NULL AND f.valid_until IS NULL AND f.confidence IS NULL
                  AND f.last_verified_at IS NULL
            ) LIMIT 1
        """).fetchone():
            return False
    return True


def _guard_extensions(old, shadow, control):
    """允许具备同样证据/词表能力的新管线；事实历史不能从正文重新推导。"""
    with projection(old, control) as db, projection(shadow, control) as new:
        if not _rebuildable_facts(db):
            raise RebuildError("须接入事实历史迁移后才能切换，旧库保持不变")
        for table in (
            "g.node_terms",
            "g.node_grams",
            "g.node_terms_pending",
            "g.entity_mentions",
            "g.relation_mentions",
            "r.chunks",
            "r.chunk_nodes",
            "main.sources",
        ):
            schema, name = table.split(".")
            sql = f"PRAGMA {schema}.table_info({name})"
            if {row[1] for row in db.execute(sql)} - {row[1] for row in new.execute(sql)}:
                raise RebuildError(f"影子库缺少证据、词表或来源字段：{table}，拒绝有损切换")


def _validate_shadow(paths, old, settings, control):
    checks = audit(paths, settings, control, cache=False)
    errors = {
        k: v
        for k, v in checks.items()
        if v["status"] == "error"
        or (k in {"index_backlog", "chunk_fts_v1", "node_terms_pending"} and v["status"] != "healthy")
    }
    if errors:
        raise RebuildError(f"影子库未通过一致性校验：{errors}")
    with projection(paths, control) as db:
        db.execute("ATTACH DATABASE ? AS old", (old.sources_db.as_uri() + "?mode=ro",))
        if db.execute("""
            SELECT 1 FROM old.sources o LEFT JOIN main.sources s USING(path_hash)
            WHERE s.source_id IS NOT o.source_id LIMIT 1
        """).fetchone():
            raise RebuildError("来源 ID 未保持稳定")
        counts = {
            name: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for name, table in (
                ("active_sources", "main.sources WHERE exists_status='active'"),
                ("nodes", "g.nodes"),
                ("edges", "g.edges"),
                ("entity_mentions", "g.entity_mentions"),
                ("relation_mentions", "g.relation_mentions"),
                ("chunks", "r.chunks"),
                ("chunk_node_links", "r.chunk_nodes"),
                ("vectors", "r.embeddings"),
                ("entity_vectors", "r.entity_embeddings"),
                ("community_vectors", "r.community_embeddings"),
            )
        }
    if (
        sum(counts[k] for k in ("vectors", "entity_vectors", "community_vectors"))
        > settings.maintenance.vector_capacity
    ):
        raise RebuildError(f"向量容量不足：{counts}")
    return dict(**counts, faiss_healthy=True, space=checks["space"])


def _verify_inputs(paths, root, documents, control):
    with closing(connect_sources(paths)) as db:
        count = 0
        for relative, expected in db.execute(
            "SELECT relative_path,content_hash FROM sources WHERE exists_status='active'"
        ):
            path = (root / relative).resolve()
            if not path.is_relative_to(root) or file_hash(path, control.check) != expected:
                raise RebuildError(f"重建期间来源文件变化：{relative}")
            count += 1
        if count != documents:
            raise RebuildError(f"来源数变化：{documents} -> {count}")


def _copy_search_cache_history(source_path: Path, target_path: Path, control=None):
    if source_path.is_file():
        sqlite_backup(source_path, target_path, (control or Control.start(AppConfig())).check)


def _copy_job_history(source, target, control):
    with closing(sqlite3.connect(target)) as db, control.monitor(db), db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("ATTACH DATABASE ? AS old", (str(source),))
        db.execute("DELETE FROM main.maintenance_job_events")
        db.execute("DELETE FROM main.maintenance_jobs")
        for table in ("maintenance_jobs", "maintenance_job_events"):
            db.execute(f"INSERT INTO main.{table} SELECT * FROM old.{table}")


def _swap_directories(data_dir: Path, shadow_dir: Path, backup_dir: Path) -> None:
    if backup_dir.exists():
        raise RebuildError(f"备份目标已存在：{backup_dir}")
    moved_original = False
    try:
        if data_dir.exists():
            _replace_with_retry(data_dir, backup_dir)
            moved_original = True
        _replace_with_retry(shadow_dir, data_dir)
    except Exception:
        if moved_original and backup_dir.exists() and not data_dir.exists():
            _replace_with_retry(backup_dir, data_dir)
        raise


def _swap_projection_storage(
    data_dir: Path,
    shadow_dir: Path,
    backup_dir: Path,
) -> None:
    """只切换数据库/索引，保留 Store 内 manifest 与 content。"""

    if backup_dir.exists():
        raise RebuildError(f"备份目标已存在：{backup_dir}")
    backup_dir.mkdir(parents=True)
    moved_original: list[str] = []
    installed_new: list[str] = []
    try:
        for source in _projection_entries(data_dir):
            _replace_with_retry(source, backup_dir / source.name)
            moved_original.append(source.name)
        for source in _projection_entries(shadow_dir):
            _replace_with_retry(source, data_dir / source.name)
            installed_new.append(source.name)
    except Exception:
        for name in reversed(installed_new):
            installed = data_dir / name
            if installed.exists():
                _replace_with_retry(installed, shadow_dir / name)
        for name in reversed(moved_original):
            backup = backup_dir / name
            if backup.exists():
                _replace_with_retry(backup, data_dir / name)
        raise


def _projection_entries(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    selected = [
        child
        for child in root.iterdir()
        if child.name in {"Graph", "RAG"}
        or child.name == "sources.db"
        or child.name.startswith("sources.db-")
        or child.name == "search_cache.db"
        or child.name.startswith("search_cache.db-")
    ]
    return sorted(selected, key=lambda path: path.name.casefold())


def _replace_with_retry(source: Path, target: Path) -> None:
    last_error: OSError | None = None
    for attempt in range(30):
        try:
            os.replace(source, target)
            return
        except OSError as exc:
            last_error = exc
            if attempt == 29:
                break
            time.sleep(0.1)
    raise RebuildError(f"无法切换知识库目录：{source} -> {target}: {last_error}")


def _failed_details(result: dict[str, Any]) -> str:
    details = [
        (
            f"{item.get('path') or 'unknown'}: "
            f"{item.get('graph_error') or item.get('rag_error') or item.get('error') or 'failed'}"
        )
        for item in result.get("details", [])
        if isinstance(item, dict) and (item.get("graph") == "failed" or item.get("rag") == "failed")
    ]
    return ", ".join(details[:10]) or "详见任务日志"


def _progress(callback: ProgressCallback | None, value: float, detail: str) -> None:
    if callback is not None:
        callback(max(0.0, min(1.0, float(value))), detail)
