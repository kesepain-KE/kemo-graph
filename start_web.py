"""kemo-graph FastAPI Web 入口。"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import mimetypes
import os
import re
import socket
import sys
import threading
import urllib.error
import urllib.request
from contextlib import ExitStack, asynccontextmanager
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator

try:
    import uvicorn
    from fastapi import FastAPI, HTTPException, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.middleware.gzip import GZipMiddleware
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles
    from starlette.datastructures import Headers
    from starlette.types import Receive, Scope, Send
    from api import GZIP_MINIMUM_SIZE
    from api import deps as _api_deps
    from api.errors import install_exception_handlers, success_response
    from api.routes import _is_loopback_host, router
    from api.query_progress import install_query_progress
    from api.schemas import RestartRequest
    from core.maintenance import MaintenanceScheduler
    from core.maintenance import MaintenanceJobManager
    from core.settings import DEFAULT_CONFIG_PATH
    from core.settings import load_config
    from core.observability.logger import TSVFormatter, TSVStreamHandler
    from core.observability import capture_terminal_logs
    from core.observability.terminal_logging import configure_console_logging
    from update import ApplicationUpdater, read_local_version
    from restart import (
        RestartPermissionError,
        RestartUnavailableError,
        remove_runtime_state,
        schedule_restart,
        write_runtime_state,
    )
except Exception as exc:
    if __name__ == "__main__":
        if isinstance(exc, ModuleNotFoundError):
            missing = exc.name or "未知模块"
            detail = (
                f"缺少 Python 依赖 {missing!r}。请运行：{sys.executable} -m pip install -r "
                f'"{Path(__file__).resolve().parent / "requirements.txt"}"'
            )
        else:
            detail = f"{type(exc).__name__}: {exc}"
        writer = csv.writer(sys.stderr, delimiter="\t", lineterminator="\n")
        writer.writerow(("time", "level", "module", "action", "detail", "elapsed_ms"))
        writer.writerow((
            datetime.now(timezone.utc).strftime("%H:%M:%S"), "ERROR", "start_web", "startup",
            detail.replace("\t", " ").replace("\r", " ").replace("\n", " "), "-",
        ))
        raise SystemExit(1) from None
    raise

PROJECT_ROOT = Path(__file__).resolve().parent
LOGGER = logging.getLogger(__name__)
UVICORN_LOGGER = logging.getLogger("uvicorn.error")
FRONTEND_DIST = PROJECT_ROOT / "web" / "frontend" / "dist"
RUNTIME_HEALTH_PATH = "/api/v1/system/runtime"


def _accepts_gzip(headers: Headers) -> bool:
    for value in headers.getlist("accept-encoding"):
        for item in value.split(","):
            coding, separator, weight = item.partition(";")
            if coding.strip().lower() != "gzip":
                continue
            if not separator:
                return True
            match = re.fullmatch(r"q=([01](?:\.[0-9]{0,3})?)", weight.strip(), re.I)
            if match and 0 < float(match[1]) <= 1:
                return True
    return False


class _WebGZipMiddleware(GZipMiddleware):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            # Starlette 1.6 只匹配小写子串，会把 gzip;q=0 当作接受压缩。
            headers = Headers(scope=scope)
            accepted = _accepts_gzip(headers)
            if accepted != ("gzip" in headers.get("accept-encoding", "")):
                normalized = headers.mutablecopy()
                normalized["accept-encoding"] = "gzip" if accepted else "identity"
                scope = {**scope, "headers": normalized.raw}
        await super().__call__(scope, receive, send)


def _port_number(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("端口必须是整数") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("端口必须在 1 到 65535 之间")
    return port


def _probe_host(host: str) -> str:
    if host == "0.0.0.0":
        return "127.0.0.1"
    if host == "::":
        return "::1"
    return host


def _listener_is_active(host: str, port: int) -> bool:
    try:
        with socket.create_connection((_probe_host(host), port), timeout=0.5):
            return True
    except OSError:
        return False


def _is_kemo_graph_service(host: str, port: int) -> bool:
    probe_host = _probe_host(host)
    display_host = f"[{probe_host}]" if ":" in probe_host else probe_host
    request = urllib.request.Request(
        f"http://{display_host}:{port}{RUNTIME_HEALTH_PATH}",
        headers={"Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=1.5) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError, urllib.error.URLError):
        return False
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return False
    data = payload.get("data")
    return isinstance(data, dict) and isinstance(data.get("version"), str)


def _service_url(host: str, port: int) -> str:
    display_host = _probe_host(host)
    if ":" in display_host:
        display_host = f"[{display_host}]"
    return f"http://{display_host}:{port}"


def _mount_frontend(
    application: FastAPI,
    frontend_dist: Path | None = None,
) -> None:
    """挂载构建产物，并为 React Router 提供 SPA 回退。"""

    frontend_dist = frontend_dist or FRONTEND_DIST
    index_path = frontend_dist / "index.html"
    assets_path = frontend_dist / "assets"
    if not frontend_dist.is_dir() or not index_path.is_file():
        LOGGER.warning(
            "前端构建目录不存在，Web API 将继续启动：%s；请先运行 npm run build",
            frontend_dist,
        )
        return

    if assets_path.is_dir():
        # Windows 的注册表可能把 .js 映射成 text/plain，ES Module 会因此被浏览器拒绝。
        mimetypes.add_type("application/javascript", ".js")
        mimetypes.add_type("text/css", ".css")
        mimetypes.add_type("application/wasm", ".wasm")
        application.mount(
            "/assets",
            StaticFiles(directory=assets_path),
            name="frontend-assets",
        )
    else:
        LOGGER.warning("前端 assets 目录不存在：%s", assets_path)

    @application.get("/{full_path:path}", include_in_schema=False)
    async def serve_spa(full_path: str) -> FileResponse:
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API route not found")
        requested_path = (frontend_dist / full_path).resolve()
        try:
            requested_path.relative_to(frontend_dist.resolve())
        except ValueError:
            requested_path = index_path
        if requested_path.is_file() and requested_path != index_path.resolve():
            return FileResponse(requested_path)
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})


def create_app(
    *,
    config_path: Path | str | None = None,
    data_dir: Path | str | None = None,
    external_dir: Path | str | None = None,
) -> FastAPI:
    context = _api_deps.create_context(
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
        scheduler = MaintenanceScheduler(lambda: _api_deps.create_service(context))
        updater = ApplicationUpdater()
        job_manager = MaintenanceJobManager(
            lambda: _api_deps.create_service(context),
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
                    terminal.log("start_web", "startup", f"Web service starting, pid={os.getpid()}")
                    try:
                        job_manager.start()
                        scheduler.start()
                        terminal.log("start_web", "ready", "后台队列与维护调度器已启动")
                        yield
                    finally:
                        try:
                            scheduler.stop()
                        finally:
                            try:
                                job_manager.stop()
                            finally:
                                close_context()
                                terminal.log("start_web", "shutdown", "后台队列与维护调度器已停止")
            finally:
                close_context()

        application = FastAPI(
            title="kemo-graph Web",
            version=read_local_version(),
            lifespan=lifespan,
        )
        application.add_middleware(_WebGZipMiddleware, minimum_size=GZIP_MINIMUM_SIZE)
        install_query_progress(application)
        application.state.kemo_context = context
        application.state.kemo_close_resources = close_context
        application.state.kemo_scheduler = scheduler
        application.state.kemo_job_manager = job_manager
        application.state.kemo_updater = updater
        application.state.kemo_restart_pending = False
        install_exception_handlers(application)
        application.add_middleware(
            CORSMiddleware,
            allow_origins=[
                "http://localhost",
                "http://127.0.0.1",
                "http://localhost:3000",
                "http://localhost:5173",
                "http://127.0.0.1:3000",
                "http://127.0.0.1:5173",
            ],
            allow_origin_regex=r"https?://(localhost|127\.0\.0\.1)(:\d+)?$",
            allow_credentials=False,
            allow_methods=["*"],
            allow_headers=["*"],
        )
        application.include_router(router, prefix="/api/v1")

        @application.get("/api/v1/system/runtime", include_in_schema=True)
        def get_web_runtime() -> dict:
            return success_response(
                {
                    "pid": os.getpid(),
                    "restart_available": callable(
                        getattr(application.state, "kemo_request_shutdown", None)
                    ),
                    "restart_pending": bool(application.state.kemo_restart_pending),
                    "version": read_local_version(),
                }
            )

        @application.post("/api/v1/system/restart", include_in_schema=True)
        def restart_web_service(payload: RestartRequest, request: Request) -> dict:
            del payload  # Literal["restart"] 已由 Pydantic 完成二次确认校验。
            host = request.client.host if request.client is not None else ""
            if not _is_loopback_host(host):
                raise RestartPermissionError("底层重启只允许从本机访问")
            if application.state.kemo_restart_pending:
                raise RestartUnavailableError("重启已在执行，请等待服务重新上线")
            active_jobs = job_manager.list(limit=1, status="running") + job_manager.list(
                limit=1, status="queued"
            )
            if active_jobs:
                raise RestartUnavailableError(
                    "仍有后台任务正在运行或排队，请等待任务结束后再重启"
                )
            if scheduler.is_executing:
                raise RestartUnavailableError("每日维护任务正在执行，请稍后再重启")
            command = getattr(application.state, "kemo_restart_command", None)
            cwd = getattr(application.state, "kemo_restart_cwd", None)
            shutdown = getattr(application.state, "kemo_request_shutdown", None)
            if not command or cwd is None or not callable(shutdown):
                raise RestartUnavailableError(
                    "当前实例不受重启守护器管理；请使用 python start_web.py 启动"
                )

            result = schedule_restart(
                target_pid=os.getpid(),
                command=command,
                cwd=cwd,
            )
            application.state.kemo_restart_pending = True
            timer = threading.Timer(0.35, shutdown)
            timer.daemon = True
            timer.start()
            return success_response(
                {
                    **result,
                    "message": "旧进程将完整退出，新 Python 进程会在端口释放后启动",
                }
            )

        _mount_frontend(application)
        return application
    except BaseException:
        close_context()
        raise


if __name__ != "__main__":
    app = create_app()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="启动 kemo-graph Web API")
    parser.add_argument("--host")
    parser.add_argument(
        "--port",
        type=_port_number,
    )
    parser.add_argument("--data-dir")
    parser.add_argument("--external-dir")
    parser.add_argument("--config")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    handler = TSVStreamHandler()
    handler.setFormatter(TSVFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    raw_arguments = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(raw_arguments)
    settings = load_config(args.config or os.getenv("KEMO_GRAPH_CONFIG", DEFAULT_CONFIG_PATH))
    configure_console_logging(settings)
    args.host = args.host or os.getenv("KEMO_GRAPH_WEB_HOST", settings.web.host)
    args.port = args.port or _port_number(os.getenv("KEMO_GRAPH_WEB_PORT", str(settings.web.port)))
    service_url = _service_url(args.host, args.port)
    if _listener_is_active(args.host, args.port):
        if _is_kemo_graph_service(args.host, args.port):
            print(f"[KEMO] kemo-graph Web 已在运行: {service_url}", flush=True)
            return 0
        print(f"[ERROR] kemo-graph Web 启动失败：{args.host}:{args.port} 已被其他程序占用。", file=sys.stderr)
        return 2

    application = create_app(
        config_path=args.config,
        data_dir=args.data_dir,
        external_dir=args.external_dir,
    )
    with ExitStack() as stack:
        close_resources = getattr(application.state, "kemo_close_resources", None)
        if callable(close_resources):
            stack.callback(close_resources)
        command = [sys.executable, str(Path(__file__).resolve()), *raw_arguments]
        application.state.kemo_restart_command = command
        application.state.kemo_restart_cwd = Path(__file__).resolve().parent
        server = uvicorn.Server(
            uvicorn.Config(application, host=args.host, port=args.port, log_config=None)
        )
        application.state.kemo_request_shutdown = lambda: setattr(
            server, "should_exit", True
        )
        write_runtime_state(
            pid=os.getpid(),
            command=command,
            cwd=Path(__file__).resolve().parent,
            host=args.host,
            port=args.port,
        )
        # 这次启动本身就是更新提示所要求的重启，标志在这里终结；否则状态页会
        # 一直提示需要重启，哪怕服务已经重启过很多次。
        try:
            ApplicationUpdater().clear_restart_required()
        except Exception as exc:  # noqa: BLE001 - 状态清理失败不应阻止服务启动
            logging.getLogger("start_web").warning("清理重启标志失败：%s", exc)
        with capture_terminal_logs(
            application.state.kemo_context.settings,
            config_path=application.state.kemo_context.config_path,
        ) as terminal:
            terminal.log("start_web", "launch", f"pid={os.getpid()}, address={service_url}")
            print("[KEMO] Starting kemo-graph Web...", flush=True)
            print(f"[KEMO] Web 管理端: {service_url}", flush=True)
            print("[KEMO] 运行日志将持续写入持久化 TSV 文件。", flush=True)
            try:
                try:
                    server.run()
                except KeyboardInterrupt:
                    print("\n[KEMO] kemo-graph Web 服务已安全停止。", flush=True)
                except asyncio.CancelledError:
                    # 部分 Python/uvicorn 组合会在正常信号关闭后直接抛出
                    # CancelledError；仅当服务器已进入退出状态时将其视为正常关闭。
                    if not server.should_exit:
                        raise
                    print("\n[KEMO] kemo-graph Web 服务已安全停止。", flush=True)
                return 0
            finally:
                remove_runtime_state(os.getpid())


def _run_cli() -> int:
    try:
        return main()
    except Exception as exc:
        LOGGER.error(
            "kemo-graph Web 启动失败：%s: %s；请检查配置、文件权限和依赖。",
            type(exc).__name__, exc,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(_run_cli())
