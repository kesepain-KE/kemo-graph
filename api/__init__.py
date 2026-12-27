"""可独立启动或嵌入 Web 入口的 kemo-graph 外部 API。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.gzip import GZipMiddleware

from core.maintenance.jobs import MaintenanceJobManager
from core.observability.terminal_logging import capture_terminal_logs
from .query_progress import install_query_progress
from update import ApplicationUpdater, read_local_version

from . import deps
from .errors import install_exception_handlers
from .routes import router

GZIP_MINIMUM_SIZE = 1024


def create_app(
    *,
    config_path: Path | str | None = None,
    data_dir: Path | str | None = None,
    external_dir: Path | str | None = None,
) -> FastAPI:
    context = deps.create_context(
        config_path=config_path,
        data_dir=data_dir,
        external_dir=external_dir,
    )
    context_closed = False

    def close_context() -> None:
        nonlocal context_closed
        if context_closed:
            return
        context_closed = True
        context.close()

    try:
        updater = ApplicationUpdater()
        jobs = MaintenanceJobManager(
            lambda: deps.create_service(context),
            data_dir=context.data_dir,
            settings=context.settings,
            updater_factory=lambda: updater,
        )

        @asynccontextmanager
        async def lifespan(_: FastAPI) -> AsyncIterator[None]:
            try:
                with capture_terminal_logs(
                    context.settings,
                    config_path=context.config_path,
                ) as terminal:
                    terminal.log("api", "startup", "API service starting")
                    try:
                        jobs.start()
                        yield
                    finally:
                        try:
                            jobs.stop()
                        finally:
                            close_context()
                            terminal.log("api", "shutdown", "API service stopped")
            finally:
                close_context()

        app = FastAPI(
            title="kemo-graph API",
            version=read_local_version(),
            lifespan=lifespan,
        )
        app.add_middleware(GZipMiddleware, minimum_size=GZIP_MINIMUM_SIZE)
        app.state.kemo_context = context
        app.state.kemo_close_resources = close_context
        install_query_progress(app)
        app.state.kemo_job_manager = jobs
        app.state.kemo_updater = updater
        install_exception_handlers(app)
        app.include_router(router, prefix="/api/v1")
        return app
    except BaseException:
        close_context()
        raise


def __getattr__(name: str):
    if name == "app":
        global app
        app = create_app()
        return app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["app", "create_app"]
