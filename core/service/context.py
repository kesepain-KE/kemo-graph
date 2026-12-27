from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from provider.engine import chat
from core.settings import DEFAULT_CONFIG_PATH, AppConfig
from core.settings import load_config
from core.ingest import Ingestor
from core.storage import connect_sources
from core.storage import get_database_paths
from core.storage.contracts import require_lite
from core.graph import GraphEngine
from core.retrieval import HybridEngine
from core.observability import DailyTSVLogger
from core.rag import RAGEngine
from core.service.errors import (
    KnowledgeBaseClosedError,
    KnowledgeBaseNotInitializedError,
    KnowledgeBaseProcessingError,
)

if TYPE_CHECKING:
    from core.service.documents import DocumentService
    from core.service.retrieval import RetrievalService


class ServiceContext:
    """Shared runtime for the four domain services."""

    documents: DocumentService
    retrieval: RetrievalService

    def __init__(
        self,
        *,
        settings: AppConfig | None = None,
        data_dir: Path | str | None = None,
        external_dir: Path | str | None = None,
        config_path: Path | str | None = None,
        factory: Any | None = None,
    ) -> None:
        self._closed = False
        self._factory = factory
        # Only factories created by this context are closed by it. Injected
        # factories remain owned by the caller (whoever creates closes).
        self._owns_factory = False
        self._settings = settings or load_config()
        require_lite(self._settings)
        self._config_path = (
            Path(config_path or DEFAULT_CONFIG_PATH).expanduser().resolve()
        )
        self._data_dir_override = (
            Path(data_dir).expanduser().resolve() if data_dir is not None else None
        )
        self._external_dir_override = (
            Path(external_dir).expanduser().resolve()
            if external_dir is not None
            else None
        )
        self._data_dir = self._data_dir_override or self._settings.resolve_data_dir()
        self._external_dir = (
            self._external_dir_override or self._settings.resolve_external_dir()
        )
        self._paths = get_database_paths(self._data_dir)
        if factory is not None and getattr(factory, "read_only", False) is True:
            self._paths = replace(self._paths, read_only=True)
        self._logger = DailyTSVLogger(
            self._settings.resolve_log_dir(),
            self._settings.log_level,
        )

    @property
    def settings(self) -> AppConfig:
        self._check_open()
        return self._settings

    @settings.setter
    def settings(self, value: AppConfig) -> None:
        self._settings = value

    @property
    def config_path(self) -> Path:
        self._check_open()
        return self._config_path

    @config_path.setter
    def config_path(self, value: Path) -> None:
        self._config_path = value

    @property
    def data_dir(self) -> Path:
        self._check_open()
        return self._data_dir

    @data_dir.setter
    def data_dir(self, value: Path) -> None:
        self._data_dir = value

    @property
    def external_dir(self) -> Path:
        self._check_open()
        return self._external_dir

    @external_dir.setter
    def external_dir(self, value: Path) -> None:
        self._external_dir = value

    @property
    def paths(self):
        self._check_open()
        return self._paths

    @paths.setter
    def paths(self, value) -> None:
        self._paths = value

    @property
    def factory(self):
        self._check_open()
        return self._factory

    def _check_open(self) -> None:
        if getattr(self, "_closed", False):
            raise KnowledgeBaseClosedError("知识库服务已关闭")

    def close(self) -> None:
        """Idempotently close resources owned by this context."""

        if self._closed:
            return
        self._closed = True
        if self._owns_factory and self._factory is not None:
            factory = self._factory
            self._factory = None
            close = getattr(factory, "close", None)
            if callable(close):
                close()


    def _log_event(
        self,
        action: str,
        detail: str,
        elapsed_ms: int | float | str = "-",
        *,
        level: str = "INFO",
    ) -> None:
        try:
            self._logger.log(
                "knowledge_base",
                action,
                detail,
                elapsed_ms,
                level,
            )
        except Exception:
            pass

    def _require_initialized(self) -> None:
        self._check_open()
        if self._factory is not None:
            if not self._factory.initialized():
                raise KnowledgeBaseNotInitializedError("知识库尚未初始化")
            return
        if not self._paths.sources_db.exists():
            raise KnowledgeBaseNotInitializedError("知识库尚未初始化")

    def _require_available(self, *targets: str) -> None:
        self._require_initialized()
        if self._factory is not None:
            pipes = frozenset(
                target for target in targets if target in {"graph", "rag"}
            )
            if not pipes:
                return
            with self._factory.snapshot() as view:
                if view.sources.processing(pipes):
                    raise KnowledgeBaseProcessingError("知识库正在处理中，请稍后重试")
            return
        conditions: list[str] = []
        if "graph" in targets:
            conditions.append("graph_status = 'processing'")
        if "rag" in targets:
            conditions.append("rag_status = 'processing'")
        connection = connect_sources(self._paths)
        try:
            count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM sources "
                    "WHERE exists_status = 'active' AND ("
                    + " OR ".join(conditions)
                    + ")"
                ).fetchone()[0]
            )
        finally:
            connection.close()
        if count:
            raise KnowledgeBaseProcessingError("知识库正在处理中，请稍后重试")

    def _require_writable(self) -> None:
        self._check_open()
        if getattr(self._factory, "read_only", False) is True:
            raise PermissionError("只读知识库禁止写入")
        if self._paths.read_only:
            raise PermissionError("只读知识库禁止写入")

    def _new_ingestor(self):
        self._check_open()
        if getattr(self._factory, "read_only", False) is True:
            raise PermissionError("只读知识库禁止写入")
        return Ingestor(
            data_dir=self._data_dir,
            external_dir=self._external_dir,
            settings=self._settings,
            factory=self._factory,
        )

    def _new_graph_engine(self):
        self._check_open()
        return GraphEngine(
            self._data_dir,
            settings=self._settings,
            factory=self._factory,
        )

    def _new_rag_engine(self):
        self._check_open()
        return RAGEngine(
            self._data_dir,
            settings=self._settings,
            factory=self._factory,
        )

    def _new_hybrid_engine(self):
        self._check_open()
        return HybridEngine(
            self._data_dir,
            settings=self._settings,
            factory=self._factory,
        )

    def _chat(self, system: str, user: str) -> str:
        self._check_open()
        return chat(system, user, settings=self._settings)
