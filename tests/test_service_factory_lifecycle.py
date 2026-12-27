"""Stage 10: service/API/CLI factory lifecycle and error mapping contracts."""

from __future__ import annotations

import io
import json
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from fastapi.testclient import TestClient

import api
import start
import start_web
from api.deps import get_service
from core.documents.errors import DocumentContentConflictError, DocumentNotFoundError
from core.graph import GraphNodeNotFoundError
from core.service import KnowledgeBaseService
from core.service.context import ServiceContext
from core.service.errors import KnowledgeBaseClosedError
from core.settings import AppConfig
from core.storage.contracts import (
    ProjectionPending,
    RevisionChanged,
    Revisions,
    StorageError,
)
from core.storage.factory import open_factory
from core.storage.lite_repository import LiteFactory


def _settings(root: Path, **updates: object) -> AppConfig:
    values: dict[str, object] = {
        "data_dir": str(root / "data"),
        "external_dir": str(root / "external" / "markdown"),
        "log_dir": str(root / "log"),
        "models": {
            "llm": "test-llm",
            "embedding": "test-embedding",
            "embedding_dimensions": 3,
            "rerank": "test-rerank",
        },
        "kemo": {"api_key": "test-key"},
    }
    values.update(updates)
    return AppConfig(**values)


def _files(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def _config(root: Path) -> Path:
    path = root / "config.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "data_dir": str(root / "data"),
                "external_dir": str(root / "external" / "markdown"),
                "log_dir": str(root / "log"),
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


class _FakeFactory:
    def __init__(
        self,
        *,
        initialized: bool = True,
        read_only: bool = False,
    ) -> None:
        self.read_only = read_only
        self._initialized = initialized
        self.closed = 0
        self.snapshots = 0

    def initialized(self) -> bool:
        return self._initialized

    @contextmanager
    def snapshot(self, *args, **kwargs):
        self.snapshots += 1
        yield SimpleNamespace(
            sources=SimpleNamespace(processing=lambda targets: False)
        )

    def close(self) -> None:
        self.closed += 1


class _StopIngestorConstruction(RuntimeError):
    pass


def test_injected_lite_factory_service_creates_no_sqlite_faiss_or_file_map(
    tmp_path: Path,
) -> None:
    base = tmp_path / "workspace"
    settings = _settings(base)
    data_dir = base / "data"
    external_dir = base / "external" / "markdown"
    with open_factory(
        settings,
        data_dir,
        external_dir=external_dir,
    ) as factory:
        assert isinstance(factory, LiteFactory)
        service = KnowledgeBaseService(
            settings=settings,
            external_dir=external_dir,
            factory=factory,
        )
        assert service.context._factory is factory
        assert service.context.paths.sources_db == data_dir / "sources.db"
        assert _files(base) == {}
        assert not (data_dir / "sources.db").exists()
        assert not (data_dir / "Graph" / "graph.db").exists()
        assert not (data_dir / "RAG" / "rag.db").exists()
        assert not service.context.paths.faiss_index.exists()
        assert not (external_dir / "file_map.json").exists()
        service.close()


def test_heavy_configuration_is_rejected_without_sqlite_fallback(
    tmp_path: Path,
) -> None:
    root = tmp_path / "heavy-root"
    heavy = AppConfig(
        storage={"backend": "postgresql"},
        data_dir=str(root / "data"),
        external_dir=str(root / "external" / "markdown"),
        log_dir=str(root / "log"),
    )
    factory = _FakeFactory()
    with pytest.raises(StorageError, match="SQLite"):
        KnowledgeBaseService(settings=heavy, data_dir=root, factory=factory)
    assert not root.exists()
    assert factory.closed == 0


def test_close_is_idempotent_keeps_caller_factory_and_rejects_later_access(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    factory = _FakeFactory(initialized=False)
    service = KnowledgeBaseService(
        settings=settings,
        data_dir=tmp_path / "data",
        external_dir=tmp_path / "external" / "markdown",
        factory=factory,
    )
    service.close()
    service.close()
    service.context.close()
    assert factory.closed == 0
    with pytest.raises(KnowledgeBaseClosedError, match="已关闭"):
        service.list_documents()
    with pytest.raises(KnowledgeBaseClosedError, match="已关闭"):
        service.status()
    with pytest.raises(KnowledgeBaseClosedError, match="已关闭"):
        service.context._new_ingestor()
    with pytest.raises(KnowledgeBaseClosedError, match="已关闭"):
        _ = service.context.paths
    with pytest.raises(KnowledgeBaseClosedError, match="已关闭"):
        _ = service.settings

    owned = _FakeFactory(initialized=False)
    context = ServiceContext(
        settings=settings,
        data_dir=tmp_path / "owned-data",
        external_dir=tmp_path / "owned-external",
        factory=owned,
    )
    context._owns_factory = True
    context.close()
    context.close()
    assert owned.closed == 1


def test_unified_ingestor_entry_passes_factory_and_all_six_sites_use_it(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    factory = _FakeFactory(initialized=True)
    context = ServiceContext(
        settings=settings,
        data_dir=tmp_path / "data",
        external_dir=tmp_path / "external" / "markdown",
        factory=factory,
    )
    with patch("core.service.context.Ingestor") as ingestor_type:
        context._new_ingestor()
    ingestor_type.assert_called_once()
    kwargs = ingestor_type.call_args.kwargs
    assert kwargs["factory"] is factory
    assert kwargs["settings"] is settings

    service = KnowledgeBaseService(
        settings=settings,
        data_dir=tmp_path / "data",
        external_dir=tmp_path / "external" / "markdown",
        factory=factory,
    )
    calls: list[str] = []

    def stop_ingestor(self):
        calls.append("new_ingestor")
        raise _StopIngestorConstruction()

    source = tmp_path / "source.txt"
    source.write_text("hello", encoding="utf-8")

    class _Cursor:
        def __init__(self, row=None, rows=None) -> None:
            self._row = row
            self._rows = rows or []

        def fetchone(self):
            return self._row

        def fetchall(self):
            return self._rows

    class _Connection:
        def execute(self, sql: str, params=()):
            if "SELECT node_id, keyword FROM nodes" in sql:
                return _Cursor(row={"node_id": "n1", "keyword": "Node"})
            if "FROM node_sources" in sql:
                return _Cursor(rows=[])
            raise AssertionError(sql)

        def close(self) -> None:
            pass

    actions = [
        lambda: service.import_document(source, ingest_after_import=False),
        lambda: service.ingest(paths=["doc.md"], mode="graph"),
        lambda: service.delete_document("source-1"),
        lambda: service.delete_documents(["source-1"]),
        lambda: service.delete_node("n1"),
    ]
    with patch.object(ServiceContext, "_new_ingestor", stop_ingestor):
        for action in actions:
            with pytest.raises(_StopIngestorConstruction):
                action()
        with patch("core.service.graph.connect_graph", return_value=_Connection()):
            with pytest.raises(_StopIngestorConstruction):
                service.graph._execute_node_deletion("n1")
    assert len(calls) == 6
    service.close()


def test_exception_mapping_table_for_api_and_cli(tmp_path: Path) -> None:
    cases = [
        (
            RevisionChanged(
                Revisions("store", 1, 1, 1, 1),
                Revisions("store", 2, 1, 1, 1),
            ),
            "GRAPH_CHANGED",
            409,
            3,
        ),
        (DocumentContentConflictError("conflict"), "CONTENT_CONFLICT", 409, 3),
        (ProjectionPending("pending"), "PROCESSING", 409, 3),
        (DocumentNotFoundError("missing"), "NOT_FOUND", 404, 2),
        (GraphNodeNotFoundError("missing"), "NOT_FOUND", 404, 2),
        (StorageError("PostgreSQL 操作超时"), "INTERNAL", 500, 1),
    ]

    class _RaisingService:
        def __init__(self, error: Exception) -> None:
            self.error = error

        def status(self):
            raise self.error

    def _override(error: Exception):
        def dependency():
            return _RaisingService(error)

        return dependency

    application = api.create_app(
        config_path=_config(tmp_path),
        data_dir=tmp_path / "data",
        external_dir=tmp_path / "external" / "markdown",
    )
    with TestClient(application, raise_server_exceptions=False) as client:
        for error, code, status_code, exit_code in cases:
            application.dependency_overrides[get_service] = _override(error)
            response = client.get("/api/v1/status")
            assert response.status_code == status_code, (error, response.text)
            assert response.json()["error"]["code"] == code
            mapped_code, _message, mapped_exit = start._map_error(error)
            assert mapped_code == code
            assert mapped_exit == exit_code
    application.dependency_overrides.clear()


def _fake_runtime_context(tmp_path: Path, events: list[str]):
    class _Context:
        def __init__(self) -> None:
            self.settings = _settings(tmp_path)
            self.data_dir = tmp_path / "data"
            self.external_dir = tmp_path / "external" / "markdown"
            self.config_path = _config(tmp_path)

        def close(self) -> None:
            events.append("context.close")

    return _Context()


def test_api_lifespan_stops_jobs_before_closing_context_and_cleans_up_failure(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    class _Jobs:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            events.append("jobs.start")

        def stop(self) -> None:
            events.append("jobs.stop")

    context = _fake_runtime_context(tmp_path, events)
    with (
        patch("api.deps.create_context", return_value=context),
        patch("api.MaintenanceJobManager", _Jobs),
    ):
        application = api.create_app(
            config_path=_config(tmp_path),
            data_dir=tmp_path / "data",
            external_dir=tmp_path / "external" / "markdown",
        )
    with TestClient(application):
        pass
    assert events == ["jobs.start", "jobs.stop", "context.close"]

    failure_events: list[str] = []
    failing_context = _fake_runtime_context(tmp_path, failure_events)
    with (
        patch("api.deps.create_context", return_value=failing_context),
        patch(
            "api.MaintenanceJobManager",
            side_effect=RuntimeError("app construction failed"),
        ),
    ):
        with pytest.raises(RuntimeError, match="app construction failed"):
            api.create_app(
                config_path=_config(tmp_path),
                data_dir=tmp_path / "data",
                external_dir=tmp_path / "external" / "markdown",
            )
    assert failure_events == ["context.close"]


def test_web_lifespan_stops_background_work_before_closing_context(
    tmp_path: Path,
) -> None:
    events: list[str] = []

    class _Jobs:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            events.append("jobs.start")

        def stop(self) -> None:
            events.append("jobs.stop")

    class _Scheduler:
        is_executing = False

        def __init__(self, *args, **kwargs) -> None:
            pass

        def start(self) -> None:
            events.append("scheduler.start")

        def stop(self) -> None:
            events.append("scheduler.stop")

    context = _fake_runtime_context(tmp_path, events)
    with (
        patch("api.deps.create_context", return_value=context),
        patch("start_web.MaintenanceJobManager", _Jobs),
        patch("start_web.MaintenanceScheduler", _Scheduler),
        patch("start_web.FRONTEND_DIST", tmp_path / "missing-dist"),
    ):
        application = start_web.create_app(
            config_path=_config(tmp_path),
            data_dir=tmp_path / "data",
            external_dir=tmp_path / "external" / "markdown",
        )
    with TestClient(application):
        pass
    assert events == [
        "jobs.start",
        "scheduler.start",
        "scheduler.stop",
        "jobs.stop",
        "context.close",
    ]


def test_cli_closes_service_even_when_dispatch_fails(tmp_path: Path) -> None:
    closed: list[int] = []

    class _Service:
        def status(self):
            return {"initialized": False}

        def close(self) -> None:
            closed.append(1)

    with (
        patch.object(start, "load_config", return_value=_settings(tmp_path)),
        patch.object(start, "KnowledgeBaseService", return_value=_Service()),
    ):
        output = io.StringIO()
        with redirect_stdout(output):
            assert start.main(["status"]) == 0
    assert closed == [1]

    class _FailingService:
        def status(self):
            raise RevisionChanged(
                Revisions("store", 1, 1, 1, 1),
                Revisions("store", 2, 1, 1, 1),
            )

        def close(self) -> None:
            closed.append(2)

    with (
        patch.object(start, "load_config", return_value=_settings(tmp_path)),
        patch.object(start, "KnowledgeBaseService", return_value=_FailingService()),
    ):
        output = io.StringIO()
        with redirect_stdout(output):
            assert start.main(["status"]) == 3
    payload = json.loads(output.getvalue())
    assert payload["error"]["code"] == "GRAPH_CHANGED"
    assert closed == [1, 2]


def test_portable_read_only_factory_rejects_writes_before_any_file_change(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    storage_root = tmp_path / "portable" / "kemo-graph-storage"
    external_dir = tmp_path / "portable-content" / "markdown"
    source = tmp_path / "note.txt"
    source.write_text("portable", encoding="utf-8")
    before = _files(tmp_path)

    with open_factory(
        settings,
        storage_root,
        external_dir=external_dir,
    ) as factory:
        assert isinstance(factory, LiteFactory)
        assert factory.read_only is True
        service = KnowledgeBaseService(
            settings=settings,
            data_dir=storage_root,
            external_dir=external_dir,
            factory=factory,
        )
        actions = [
            lambda: service.import_document(source, ingest_after_import=False),
            lambda: service.ingest(paths=["note.md"], mode="graph"),
            lambda: service.delete_document("missing"),
            lambda: service.delete_documents(["missing"]),
            lambda: service.delete_all_documents(),
            lambda: service.graph.create_node("A", "B"),
            lambda: service.graph.create_relation("a", "r", "b", 1.0),
            lambda: service.delete_node("n1"),
            lambda: service.delete_relation("e1"),
        ]
        for action in actions:
            with pytest.raises(PermissionError, match="只读"):
                action()
        assert _files(tmp_path) == before
        assert not storage_root.exists()
        assert not external_dir.exists()
        service.close()
