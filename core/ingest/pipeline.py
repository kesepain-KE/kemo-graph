from __future__ import annotations
import time
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol
import numpy as np
from provider.embedding import EmbeddingResult, embed
from core.settings import AppConfig, PROJECT_ROOT
from core.settings import load_config
from core.ingest import progress
from core.storage.contracts.repository import DocumentFiles, StorageError, UnitOfWork
from core.storage import initialize_databases
from core.graph import GraphDraft
from core.graph import get_graph_tools
from core.observability import DailyTSVLogger
from core.rag import RAGEngine
from core.documents import FileMapStore
from core.ingest.scan import ScanResult, _SourceRecord
from core.ingest.graph_repository import validate_factory
from core.common import elapsed_ms as _elapsed_ms
from core.documents.paths import _resolve_external_dir

from core.ingest import scan, delete, graph_build, rag_build, sources, state, prompt
from core.documents.errors import DocumentContentConflictError, IngestError, SourceChangedDuringIngest
from core.storage import get_knowledge_base_lock as _get_write_lock

DEFAULT_GRAPH_PROMPT_PATH = PROJECT_ROOT / "config" / "graph_agent.md"
DEFAULT_GRAPH_EXTRACT_PROMPT_PATH = PROJECT_ROOT / "config" / "graph_extract.md"
Embedder = Callable[[list[str]], EmbeddingResult]

class IngestFactory(UnitOfWork, Protocol):
    @property
    def files(self) -> DocumentFiles: ...


_RAG_UNAVAILABLE = "Factory RAG 或 Graph+RAG 构建链路尚未迁移"


def _preflight_rag(owner, requested, should_run, failed_targets):
    """扫描也可能发布来源。先按同一份扫描规则只读判断是否会产生 RAG 任务。"""
    from core.ingest import scan_repository as repo

    if failed_targets is not None:
        if any(target["rag"] for target in failed_targets.values()):
            raise IngestError(_RAG_UNAVAILABLE)
        return

    settings = owner.settings
    plans = repo._files(owner, requested)
    graph, rag = settings.graph_extraction_signature(), repo.chunking_signature(settings)
    pending = []
    with owner._factory.snapshot() as read:
        count, _, reset_rag = repo._read_plan(
            read, plans, requested is None, False, graph, rag, ScanResult([], [], [], [], []),
        )
        if count is not None:
            repo._capacity(owner, count)
        for batch, rows, _ in repo._batches(read.sources, plans.values()):
            for plan in batch:
                if plan.stamp is None:
                    continue
                row = rows.get(plan.key)
                if reset_rag or plan.rag_changed or plan.restored or row is None:
                    raise IngestError(_RAG_UNAVAILABLE)
                if plan.digest is None:
                    pending.append((plan, row))
                elif should_run(row, "rag"):
                    raise IngestError(_RAG_UNAVAILABLE)

    # 时间戳变化不意味着内容变化。与扫描一样，在快照外按预算核对。
    size = 0
    for plan, row in pending:
        size += plan.stamp[0]
        if settings.scan_max_hash_bytes is not None and size > settings.scan_max_hash_bytes:
            raise IngestError(f"扫描哈希字节数 {size} 超过预算 scan_max_hash_bytes={settings.scan_max_hash_bytes}")
        plan.digest = scan._digest(owner.external_dir / plan.relative, plan.stamp, settings.scan_hash_block_bytes)
        if plan.digest == plan.stale_digest:
            raise DocumentContentConflictError(f"正文仍为旧扫描版本，拒绝覆盖来源：{plan.relative}")
        if should_run(repo._source(plan, row, row.updated_at), "rag"):
            raise IngestError(_RAG_UNAVAILABLE)


def _factory_plan(owner: Ingestor, targets) -> tuple[list[tuple[_SourceRecord, bool, bool]], bool]:
    """整批预检，不能等前面的 Graph 已发布才发现后面的文档需要 RAG。"""
    plan = list(targets)
    if any(rag for _, _, rag in plan):
        raise IngestError(_RAG_UNAVAILABLE)
    if any(graph for _, graph, _ in plan):
        return plan, graph_build.require_structured(owner)
    return plan, False


class Ingestor:
    """Coordinate scanning, build pipelines and source deletion."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        external_dir: Path | str | None = None,
        *,
        settings: AppConfig | None = None,
        embedder: Embedder | None = None,
        rag_engine: RAGEngine | None = None,
        factory: IngestFactory | None = None,
        graph_prompt_path: Path | str = DEFAULT_GRAPH_PROMPT_PATH,
        graph_extract_prompt_path: Path | str = DEFAULT_GRAPH_EXTRACT_PROMPT_PATH,
        tool_provider: Callable[..., list[dict[str, Any]]] | None = None,
    ) -> None:
        self.settings = settings or load_config()
        self._factory = factory
        if factory is None:
            self.paths = initialize_databases(data_dir, self.settings)
            self.external_dir = _resolve_external_dir(external_dir, self.settings)
            self.external_dir.mkdir(parents=True, exist_ok=True)
            self.file_map = FileMapStore(self.external_dir / "file_map.json")
        else:
            if external_dir is None:
                raise IngestError("注入 Factory 必须显式指定 external_dir")
            if rag_engine is not None and getattr(rag_engine, "_factory", None) is not factory:
                raise IngestError("传入的 RAGEngine 与 Ingestor 必须使用同一个 Factory")
            self.external_dir = _resolve_external_dir(external_dir, self.settings)
        self.graph_prompt_path = Path(graph_prompt_path)
        self.graph_extract_prompt_path = Path(graph_extract_prompt_path)
        self._embedder = embedder or (
            lambda texts: embed(texts, settings=self.settings)
        )
        self._rag_engine = rag_engine
        self._tool_provider = tool_provider or get_graph_tools
        self._logger = DailyTSVLogger(
            self.settings.resolve_log_dir(),
            self.settings.log_level,
        )
        if factory is None and rag_engine is not None and rag_engine.paths.data_dir != self.paths.data_dir:
            raise IngestError("传入的 RAGEngine 与 Ingestor 不属于同一知识库")
        self._write_lock = _get_write_lock(self.paths.data_dir if factory is None else self.external_dir)

    def _require_lite(self, action: str) -> None:
        if self._factory is not None:
            raise IngestError(f"Heavy {action}链路尚未迁移")

    def scan_sources(
        self, *, paths: Sequence[Path | str] | None = None, verify_content: bool = False,
    ) -> ScanResult:
        requested = self._normalize_requested_paths(paths)
        if requested is not None:
            return scan.scan_paths(self, requested)
        return scan.scan_sources(self, verify_content=verify_content)

    def reconcile_sources(self, executor: ThreadPoolExecutor) -> Future[ScanResult]:
        """在调用方管理的后台线程池中核对全部内容，不触发模型构建。"""
        return executor.submit(self.scan_sources, verify_content=True)

    def ingest(
        self,
        paths: Sequence[Path | str] | None = None,
        mode: str = "both",
        *,
        retry_failed: bool = False,
        force: bool = False,
        failed_only: bool = False,
    ) -> dict[str, Any]:
        """扫描并整理 pending 文档，返回 API 约定的统计结构。"""

        started_at = time.perf_counter()
        if mode not in {"graph", "rag", "both"}:
            raise ValueError("mode 必须是 graph、rag 或 both")
        with self._write_lock:
            # 扫描本身会更新来源和签名。完整 Factory 在扫描前校验；
            # 仅提供扫描端口的旧 UoW 在确定需要构建时也必须通过预检。
            if self._factory is not None and (mode == "graph" or hasattr(self._factory, "read_only")):
                validate_factory(self._factory, self.settings)
            # Preserve the failed scope before scan invalidates statuses for
            # changed content/configuration. Never retry unrelated pending work.
            requested_paths = self._normalize_requested_paths(paths)
            failed_targets = {
                record.source_id: {
                    "graph": record.graph_status == "failed",
                    "rag": record.rag_status == "failed",
                }
                for record in sources.failed_sources(self, requested_paths, mode)
            } if failed_only else {}

            def should_run(record, pipeline):
                if mode not in {pipeline, "both"}:
                    return False
                if failed_only:
                    return failed_targets.get(record.source_id, {}).get(pipeline, False)
                status = getattr(record, f"{pipeline}_status")
                retry = requested_paths is not None or retry_failed
                return force or status == "pending" or (status == "failed" and retry)

            if self._factory is not None and mode != "graph":
                _preflight_rag(self, requested_paths, should_run, failed_targets if failed_only else None)
            scanned = (
                self.scan_sources() if requested_paths is None
                else scan.scan_paths(self, requested_paths)
            )
            result: dict[str, Any] = {
                "processed": 0,
                "graph_updated": 0,
                "rag_updated": 0,
                "skipped": 0,
                "failed": 0,
                "details": [],
            }

            newly_deleted = set(scanned.newly_deleted_source_ids)
            for source_id in scanned.deleted_source_ids if self._factory is None else ():
                relative_path = self._source_relative_path(source_id)
                try:
                    graph_changed, rag_changed = self._delete_source_data(source_id)
                    if source_id in newly_deleted or graph_changed or rag_changed:
                        result["processed"] += 1
                        result["details"].append(
                            {
                                "path": relative_path,
                                "graph": "deleted" if graph_changed else "skipped",
                                "rag": "deleted" if rag_changed else "skipped",
                            }
                        )
                except Exception as exc:
                    result["processed"] += 1
                    result["failed"] += 1
                    result["details"].append(
                        {
                            "path": relative_path,
                            "graph": "failed",
                            "rag": "failed",
                            "error": str(exc),
                        }
                    )

            records = self._select_active_sources(
                requested_paths,
                mode,
                include_failed=retry_failed or failed_only,
            )
            plan = ((record, should_run(record, "graph"), should_run(record, "rag")) for record in records)
            if self._factory is not None:
                plan, structured = _factory_plan(self, plan)

            for record, graph_should_run, rag_should_run in plan:
                if not graph_should_run and not rag_should_run:
                    result["skipped"] += 1
                    result["details"].append(
                        {
                            "path": record.relative_path,
                            "graph": "skipped",
                            "rag": "skipped",
                        }
                    )
                    continue

                result["processed"] += 1
                detail: dict[str, Any] = {
                    "path": record.relative_path,
                    "graph": "skipped",
                    "rag": "skipped",
                }
                document_failed = False
                pipelines = [
                    pipeline for pipeline, run in
                    (("graph", graph_should_run), ("rag", rag_should_run)) if run
                ]
                for pipeline in pipelines:
                    self._start_build(record.source_id, pipeline, record.content_hash)
                try:
                    text = self._read_source_text(record)
                except Exception as exc:
                    if self._factory is not None and isinstance(exc, (StorageError, DocumentContentConflictError)):
                        raise
                    status = "pending" if isinstance(exc, SourceChangedDuringIngest) else "failed"
                    for pipeline in pipelines:
                        # Factory 已将并发变化的新版本置为 pending，旧进度不能写到新版本。
                        if self._factory is None or status != "pending":
                            self._set_source_status(record.source_id, pipeline, status)
                            self._finish_build(record.source_id, pipeline, str(exc))
                        detail[pipeline] = status
                    detail["error"] = str(exc)
                    result["failed"] += 1
                    result["details"].append(detail)
                    continue

                if self._factory is None:
                    for pipeline in pipelines:
                        self._finish_build(record.source_id, pipeline)
                if graph_should_run:
                    if self._factory is None:
                        self._set_source_status(record.source_id, "graph", "processing")
                    else:
                        state._transition(self._factory, record.source_id, "graph", "processing", record.content_hash)
                    ready_committed = False
                    try:
                        self._advance_build_step(record.source_id, "graph", "extract", "抽取实体与关系")
                        if self._factory is None:
                            self._update_graph_for_source(record, text)
                        elif structured:
                            self._extract_graph_structured(record, text, track_progress=True)
                        else:
                            self._extract_graph_with_tools(record, text, track_progress=True)
                        self._mark_source_ready(record.source_id, "graph", record.content_hash)
                        ready_committed = True
                        self._finish_build(record.source_id, "graph")
                        detail["graph"] = "updated"
                        result["graph_updated"] += 1
                    except Exception as exc:
                        # 存储提交结果可能未知；ready 提交后也不能因进度写入失败而回写 failed。
                        if self._factory is not None and (
                            ready_committed or isinstance(exc, (StorageError, DocumentContentConflictError))
                        ):
                            raise
                        if self._factory is None:
                            self._set_source_status(record.source_id, "graph", "failed")
                        else:
                            state._transition(self._factory, record.source_id, "graph", "failed", record.content_hash)
                        self._finish_build(record.source_id, "graph", str(exc))
                        detail["graph"] = "failed"
                        detail["graph_error"] = str(exc)
                        document_failed = True
                        self._log_event(
                            "graph_build_failed",
                            f"{record.relative_path}: {exc}",
                            level="ERROR",
                        )

                if rag_should_run:
                    self._set_source_status(record.source_id, "rag", "processing")
                    try:
                        self._advance_build_step(record.source_id, "rag", "chunk", "文档切片")
                        self._update_rag_for_source(record, text)
                        self._mark_source_ready(
                            record.source_id, "rag", record.content_hash
                        )
                        self._finish_build(record.source_id, "rag")
                        detail["rag"] = "updated"
                        result["rag_updated"] += 1
                    except Exception as exc:
                        self._set_source_status(record.source_id, "rag", "failed")
                        self._finish_build(record.source_id, "rag", str(exc))
                        detail["rag"] = "failed"
                        detail["rag_error"] = str(exc)
                        document_failed = True
                        self._log_event(
                            "rag_build_failed",
                            f"{record.relative_path}: {exc}",
                            level="ERROR",
                        )

                if document_failed:
                    result["failed"] += 1
                result["details"].append(detail)
            self._log_event(
                "ingest",
                (
                    f"mode={mode}, processed={result['processed']}, "
                    f"graph={result['graph_updated']}, rag={result['rag_updated']}, "
                    f"failed={result['failed']}"
                ),
                _elapsed_ms(started_at),
                level="ERROR" if result["failed"] else "INFO",
            )
            return result

    def delete_document(self, source_id: str) -> dict[str, Any]:
        return self._delete_document(source_id)

    def _delete_document(self, source_id: str) -> dict[str, Any]:
        self._require_lite("删除")
        return delete.delete_document(self, source_id)

    def _delete_source_file(self, relative_path: str) -> None:
        self._require_lite("删除")
        return delete._delete_source_file(self, relative_path)

    def _normalize_requested_paths(self, paths: Sequence[Path | str] | None) -> set[str] | None:
        return sources._normalize_requested_paths(self, paths)

    def _select_active_sources(self, requested_paths: set[str] | None, mode: str, *, include_failed: bool = False, allow_missing: bool = False) -> list[_SourceRecord]:
        return sources._select_active_sources(self, requested_paths, mode, include_failed=include_failed,
                                              allow_missing=allow_missing)

    def _read_source_text(self, record: _SourceRecord) -> str:
        return sources._read_source_text(self, record)

    def _register_concurrent_change(self, source_id: str, content_hash: str, *, expected_hash: str | None = None) -> None:
        return sources._register_concurrent_change(self, source_id, content_hash, expected_hash=expected_hash)

    def _update_graph_for_source(self, record: _SourceRecord, text: str) -> None:
        return graph_build._update_graph_for_source(self, record, text)

    def _start_build(self, source_id: str, pipeline: str, content_hash: str) -> None:
        if self._factory is not None:
            return progress.start_repository_build(self._factory, source_id, pipeline, content_hash)
        progress.start_build(self.paths, source_id, pipeline, content_hash)

    def _finish_build(self, source_id: str, pipeline: str, error: str | None = None) -> None:
        if self._factory is not None:
            return progress.finish_repository_build(self._factory, source_id, pipeline, error)
        progress.finish_build(self.paths, source_id, pipeline, error)

    def _advance_build_step(self, source_id: str, pipeline: str, step: str, label: str) -> None:
        if self._factory is not None:
            return progress.advance_repository_build(self._factory, source_id, pipeline, step, label)
        progress.advance_build(self.paths, source_id, pipeline, step, label)

    def _extract_graph_with_tools(self, record: _SourceRecord, text: str, *, track_progress: bool = False) -> None:
        return graph_build._extract_graph_with_tools(self, record, text, track_progress=track_progress)

    def _extract_graph_structured(self, record: _SourceRecord, text: str, *, track_progress: bool = False) -> None:
        return graph_build._extract_graph_structured(self, record, text, track_progress=track_progress)

    def _extract_graph_sections(self, record: _SourceRecord, sections: list[str]) -> list[GraphDraft]:
        return graph_build._extract_graph_sections(self, record, sections)

    def _build_graph_system_prompt(self, record: _SourceRecord) -> str:
        return prompt._build_graph_system_prompt(self, record)

    def _update_rag_for_source(self, record: _SourceRecord, text: str) -> None:
        self._require_lite("Graph/RAG 构建")
        return rag_build._update_rag_for_source(self, record, text)

    def _build_entity_vectors_for_source(self, source_id: str, content_hash: str) -> dict[str, Any]:
        self._require_lite("Graph/RAG 构建")
        return rag_build._build_entity_vectors_for_source(self, source_id, content_hash)

    def _delete_source_data(self, source_id: str) -> tuple[bool, bool]:
        self._require_lite("删除")
        return delete._delete_source_data(self, source_id)

    def _delete_graph_for_source(self, source_id: str) -> bool:
        self._require_lite("删除")
        return delete._delete_graph_for_source(self, source_id)

    def _delete_rag_for_source(self, source_id: str) -> bool:
        self._require_lite("删除")
        return delete._delete_rag_for_source(self, source_id)

    def _replace_rag_vectors_with_recovery(self, rag_engine: RAGEngine, remove_ids: Sequence[int], add_ids: Sequence[int], vectors: np.ndarray) -> None:
        return rag_build._replace_rag_vectors_with_recovery(self, rag_engine, remove_ids, add_ids, vectors)

    def _sync_chunk_nodes_for_source(self, source_id: str, content_hash: str, node_ids: set[str]) -> None:
        return rag_build._sync_chunk_nodes_for_source(self, source_id, content_hash, node_ids)

    def _remove_chunk_node_ids(self, node_ids: set[str]) -> None:
        return rag_build._remove_chunk_node_ids(self, node_ids)

    def _current_graph_node_ids(self, source_id: str, content_hash: str) -> set[str]:
        return rag_build._current_graph_node_ids(self, source_id, content_hash)

    def _refresh_graph_meta(self, *, changed: bool) -> None:
        return state._refresh_graph_meta(self, changed=changed)

    def _log_event(
        self,
        action: str,
        detail: str,
        elapsed_ms: int | float | str = "-",
        *,
        level: str = "INFO",
    ) -> None:
        """日志写入失败不应破坏知识库事务。"""

        try:
            self._logger.log(
                "ingestor",
                action,
                detail,
                elapsed_ms,
                level,
            )
        except Exception:
            pass

    def _get_rag_engine(self, *, for_deletion: bool=False) -> RAGEngine:
        self._require_lite("Graph/RAG 构建")
        return rag_build._get_rag_engine(self, for_deletion=for_deletion)

    def _set_source_status(self, source_id: str, target: str, status: str) -> None:
        return state._set_source_status(self, source_id, target, status)

    def _mark_source_ready(self, source_id: str, target: str, content_hash: str) -> None:
        return state._mark_source_ready(self, source_id, target, content_hash)

    def _source_relative_path(self, source_id: str) -> str:
        return sources._source_relative_path(self, source_id)

def ingest(
    paths: Sequence[Path | str] | None = None,
    mode: str = "both",
    *,
    data_dir: Path | str | None = None,
    external_dir: Path | str | None = None,
    settings: AppConfig | None = None,
) -> dict[str, Any]:
    """使用默认 Provider 执行一次完整文档整理。"""

    return Ingestor(
        data_dir=data_dir,
        external_dir=external_dir,
        settings=settings,
    ).ingest(paths=paths, mode=mode)

def scan_sources(
    *,
    data_dir: Path | str | None = None,
    external_dir: Path | str | None = None,
    settings: AppConfig | None = None,
    verify_content: bool = False,
) -> ScanResult:
    """使用默认配置执行一次 sources 扫描。"""

    ingestor = Ingestor(
        data_dir=data_dir,
        external_dir=external_dir,
        settings=settings,
    )
    return ingestor.scan_sources(verify_content=verify_content)

def delete_document(
    source_id: str,
    *,
    data_dir: Path | str | None = None,
    external_dir: Path | str | None = None,
    settings: AppConfig | None = None,
) -> dict[str, Any]:
    """使用默认配置删除一个文档并执行完整级联清理。"""

    return Ingestor(
        data_dir=data_dir,
        external_dir=external_dir,
        settings=settings,
    ).delete_document(source_id)
