import yaml
import json
import logging
import csv
import io
import os
from pathlib import Path
import subprocess
import sys
import unicodedata
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from api import create_app
from core.settings import AppConfig
from core.observability import DailyTSVLogger, redact_log_text
from core.observability.logger import (
    LOG_COLUMNS, ConsoleTableFormatter, TSVFormatter, TSVStreamHandler,
)
from core.observability import read_logs
from core.observability import trace_query
from core.observability.terminal_logging import TerminalLogHandler
from core.observability import capture_terminal_logs


@pytest.fixture
def settings(tmp_path):
    return AppConfig(log_dir=str(tmp_path / "log"), kemo={"api_key": "configured-secret", "api_key_env": "KEMO_TEST_LOG_KEY"})


def test_reads_separate_categories_and_redacts_historical_logs(settings, monkeypatch):
    monkeypatch.setenv("KEMO_TEST_LOG_KEY", "environment-secret")
    logger = DailyTSVLogger(settings.resolve_log_dir())
    logger.log("kb", "query_complete", 'configured-secret environment-secret "api_key": "old secret with spaces"')
    logger.log("ingestor", "document_import", "done")
    logger.log("rag_engine", "embedding_request", "purpose=query, count=3")
    logger.log("kb", "search_cache_clear", "deleted=2")
    query = read_logs(settings, category="query")
    assert [entry["action"] for entry in query["entries"]] == ["query_complete", "embedding_request"]
    text = json.dumps(query)
    assert "configured-secret" not in text
    assert "environment-secret" not in text
    assert "old secret" not in text
    assert "REDACTED" in text
    internal = read_logs(settings, category="internal")
    assert [entry["action"] for entry in internal["entries"]] == ["document_import", "search_cache_clear"]
    assert read_logs(settings, category="terminal")["available"] is False


def test_limit_tail_and_partial_lines(settings, monkeypatch):
    logger = DailyTSVLogger(settings.resolve_log_dir())
    for i in range(30):
        path = logger.log("kb", "query_complete", "x" * 50 + str(i))
    with path.open("ab") as stream:
        stream.write(b"12:30:00\tINFO\tkb\tquery_complete\tincomplete")
    monkeypatch.setattr("core.observability.log_viewer.MAX_READ_BYTES", 600)
    result = read_logs(settings, category="query", limit=3)
    assert len(result["entries"]) == 3
    assert result["entries"][-1]["detail"].endswith("29")
    assert result["truncated"] is True
    assert "incomplete" not in str(result)


@pytest.mark.parametrize("date", ["../config/config", "2026-02-30", "2026-1-01"])
def test_rejects_non_date_paths(settings, date):
    with pytest.raises(ValueError):
        read_logs(settings, log_date=date)


def test_terminal_mirror_is_restored_and_does_not_duplicate_or_capture_viewer_poll(settings):
    stdout, stderr = sys.stdout, sys.stderr
    logger = logging.getLogger("uvicorn")
    previous_level = logger.level
    previous_handlers = list(logger.handlers)
    logger.setLevel(logging.INFO)
    try:
        with capture_terminal_logs(settings):
            with capture_terminal_logs(settings):
                logger.info("service ready configured-secret")
                logger.info("GET /api/v1/system/logs?category=terminal")
        result = read_logs(settings, category="terminal")
        assert len(result["entries"]) == 1
        assert "configured-secret" not in str(result)
        assert logger.handlers == previous_handlers
        assert sys.stdout is stdout and sys.stderr is stderr
    finally:
        logger.setLevel(previous_level)


def test_terminal_handler_follows_runtime_config_and_environment(tmp_path, monkeypatch):
    first_log = tmp_path / "first-log"
    second_log = tmp_path / "second-log"
    config = tmp_path / "config.yaml"
    initial = AppConfig(
        log_dir=str(first_log),
        log_level="INFO",
        kemo={"api_key": "first-secret", "api_key_env": "KEMO_DYNAMIC_LOG_KEY"},
    )
    config.write_text(yaml.safe_dump(initial.model_dump(mode="json"), allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("KEMO_DYNAMIC_LOG_KEY", "first-environment-secret")
    handler = TerminalLogHandler(initial, config_path=config)
    handler.emit(logging.makeLogRecord({"name": "test", "levelno": logging.INFO, "msg": "first-secret first-environment-secret"}))

    updated = initial.model_copy(
        update={
            "log_dir": str(second_log),
            "log_level": "DEBUG",
            "kemo": initial.kemo.model_copy(update={"api_key": "second-secret"}),
        }
    )
    config.write_text(yaml.safe_dump(updated.model_dump(mode="json"), allow_unicode=True, sort_keys=False), encoding="utf-8")
    monkeypatch.setenv("KEMO_DYNAMIC_LOG_KEY", "second-environment-secret")
    handler.emit(logging.makeLogRecord({"name": "test", "levelno": logging.DEBUG, "msg": "second-secret second-environment-secret"}))

    second = read_logs(updated, category="terminal")
    assert second["entries"][-1]["level"] == "DEBUG"
    assert "second-secret" not in str(second)
    assert "second-environment-secret" not in str(second)
    assert handler.sink.log_dir == (second_log / "terminal").resolve()


def test_terminal_handler_keeps_last_good_sink_when_config_is_invalid(tmp_path):
    settings = AppConfig(log_dir=str(tmp_path / "stable-log"))
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(settings.model_dump(mode="json"), allow_unicode=True, sort_keys=False), encoding="utf-8")
    handler = TerminalLogHandler(settings, config_path=config)
    stable_sink = handler.sink.log_dir
    config.write_text("kemo: [invalid-yaml", encoding="utf-8")

    handler.emit(logging.makeLogRecord({"name": "test", "levelno": logging.INFO, "msg": "still works"}))

    assert handler.sink.log_dir == stable_sink
    assert read_logs(settings, category="terminal")["entries"][-1]["detail"] == "still works"


def test_query_lifecycle_preserves_results_errors_and_omits_question():
    owner = SimpleNamespace(_log_event=Mock())
    service = SimpleNamespace(context=owner)
    @trace_query
    def execute(self, mode, query, params, callback, *, force):
        return callback()
    assert execute(service, "hybrid", "private question", {}, lambda: {"value": 1}, force=False) == {"value": 1}
    assert [call.args[0] for call in owner._log_event.call_args_list] == ["query_start", "query_complete"]
    assert "private question" not in str(owner._log_event.call_args_list)
    def fail():
        raise RuntimeError("private failure body")
    with pytest.raises(RuntimeError):
        execute(service, "rag", "private question", {}, fail, force=False)
    assert owner._log_event.call_args.args[0] == "query_failed"
    assert "private failure body" not in str(owner._log_event.call_args_list)


def test_api_uses_configured_log_dir_and_validates_inputs(settings, tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(settings.model_dump(mode="json"), allow_unicode=True, sort_keys=False), encoding="utf-8")
    app = create_app(config_path=config, data_dir=tmp_path / "data", external_dir=tmp_path / "markdown")
    DailyTSVLogger(settings.resolve_log_dir()).log("kb", "query_complete", "done")
    with TestClient(app) as client:
        response = client.get("/api/v1/system/logs?category=query&limit=1")
        assert response.status_code == 200
        assert response.json()["data"]["entries"][0]["action"] == "query_complete"
        assert client.get("/api/v1/system/logs?category=unknown").status_code == 422
        assert client.get("/api/v1/system/logs?date=../config.yaml").status_code == 422
        assert client.get("/api/v1/system/logs?limit=100000").status_code == 422
        assert client.get("/api/v1/system/logs?date=2026-02-30").status_code in (400, 422)
        assert client.get("/api/v1/system/logs?date=2000-01-01").json()["data"]["entries"] == []


def test_secret_formats_are_sanitized():
    text = redact_log_text('Authorization: Bearer abcdef; password="long password" token=12345 {"api_key":"secret"}')
    for secret in ("abcdef", "long password", "12345", '"secret"'):
        assert secret not in text


def test_console_logs_are_parseable_tables_with_full_levels_and_redacted_tracebacks():
    stream = io.StringIO()
    handler = TSVStreamHandler(stream)
    handler.setFormatter(TSVFormatter(secrets=("private-value",)))
    handler.handle(logging.makeLogRecord({
        "name": "module", "levelno": logging.DEBUG, "levelname": "DEBUG",
        "msg": 'a\tb\n"quoted" private-value', "action": "step", "elapsed_ms": 12.5,
    }))
    try:
        raise RuntimeError("private-value")
    except RuntimeError:
        handler.handle(logging.makeLogRecord({
            "name": "module", "levelno": logging.ERROR, "levelname": "ERROR",
            "msg": "failed", "exc_info": sys.exc_info(),
        }))
    text = stream.getvalue()
    rows = list(csv.reader(io.StringIO(text), delimiter="\t"))
    assert rows[0] == list(LOG_COLUMNS)
    assert len(rows) == 3 and all(len(row) == 6 for row in rows)
    assert rows[1][1:4] == ["DEBUG", "module", "step"]
    assert rows[1][-1] == "12.5"
    assert "RuntimeError" in rows[2][4]
    assert "private-value" not in text


def test_readable_console_aligns_chinese_wraps_details_and_redacts_tracebacks(monkeypatch):
    monkeypatch.setattr(
        "core.observability.logger.shutil.get_terminal_size",
        lambda **kwargs: os.terminal_size((120, 24)),
    )
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(ConsoleTableFormatter(secrets=("private-value",)))
    message = "中文预览mixed-text" * 8
    handler.handle(logging.makeLogRecord({
        "name": "core.maintenance.scheduler",
        "levelno": logging.DEBUG, "levelname": "DEBUG",
        "msg": message + " private-value", "action": "step", "elapsed_ms": 12.5,
    }))
    try:
        raise RuntimeError("private-value")
    except RuntimeError:
        handler.handle(logging.makeLogRecord({
            "name": "uvicorn.error", "levelno": logging.ERROR, "levelname": "ERROR",
            "msg": "failed", "exc_info": sys.exc_info(),
        }))

    text = stream.getvalue()
    lines = text.splitlines()
    assert [cell.strip() for cell in lines[0].split(" │ ")] == [
        "时间 UTC", "级别", "来源", "详情",
    ]
    assert len(lines) > 4  # 两条日志都允许在详情列内折行。
    for line in lines:
        width = sum(
            0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1
            for char in line
        )
        assert width == 120
    rows = [[cell.strip() for cell in line.split(" │ ")] for line in lines[2:]]
    starts = [row for row in rows if row[1]]
    assert starts[0][1:3] == ["DEBUG", "maintenance.scheduler"]
    assert starts[0][3].startswith("[step]")
    assert starts[1][1:3] == ["ERROR", "uvicorn"]
    details = "".join(row[3] for row in rows)
    assert "(12.5 ms)" in details
    assert message in details
    assert "RuntimeError" in details
    assert "private-value" not in text
    assert "\t" not in text


def test_clean_console_formatter_matches_uvicorn_style():
    from core.observability.logger import CleanConsoleFormatter

    formatter = CleanConsoleFormatter(secrets=("private-value",), use_color=False)
    startup = formatter.format(logging.makeLogRecord({
        "name": "uvicorn.error", "levelno": logging.INFO, "levelname": "INFO",
        "msg": "Started server process [6920]",
    }))
    access = formatter.format(logging.makeLogRecord({
        "name": "uvicorn.access", "levelno": logging.INFO, "levelname": "INFO",
        "msg": '%s - "%s %s HTTP/%s" %d',
        "args": ("127.0.0.1:62756", "GET", "/api/v1/status?token=private-value", "1.1", 200),
    }))
    assert startup == "INFO:     Started server process [6920]"
    assert access == 'INFO:     127.0.0.1:62756 - "GET /api/v1/status?token=[REDACTED] HTTP/1.1" 200 OK'
    assert "│" not in startup + access
    assert "─" not in startup + access

    colored = CleanConsoleFormatter(secrets=("private-value",), use_color=True)
    colored_startup = colored.format(logging.makeLogRecord({
        "name": "uvicorn.error", "levelno": logging.INFO, "levelname": "INFO",
        "msg": "Started server process [6920]",
    }))
    colored_access = colored.format(logging.makeLogRecord({
        "name": "uvicorn.access", "levelno": logging.INFO, "levelname": "INFO",
        "msg": '%s - "%s %s HTTP/%s" %d',
        "args": ("127.0.0.1:62756", "GET", "/api/v1/status", "1.1", 200),
    }))
    assert "\x1b[32mINFO\x1b[0m:" in colored_startup
    assert "[\x1b[36m6920\x1b[0m]" in colored_startup
    assert "\x1b[32m200 OK\x1b[0m" in colored_access


def test_yaml_console_filter_keeps_failures_and_does_not_filter_persisted_jobs(settings):
    root = Path(__file__).resolve().parents[1]
    script = """
import logging
import sys
from core.settings import AppConfig
from core.observability import capture_terminal_logs
from core.observability.terminal_logging import configure_console_logging

settings = AppConfig(log_dir=sys.argv[1])
configure_console_logging(settings)
access = logging.getLogger("uvicorn.access")
with capture_terminal_logs(settings):
    for method, target, status, level in (
        ("GET", "/api/v1/jobs?case=hidden-job", 200, logging.INFO),
        ("HEAD", "/assets/vendor.js?case=hidden-asset", 304, logging.INFO),
        ("GET", "/api/v1/system/runtime?case=hidden-runtime", 200, logging.INFO),
        ("GET", "/api/v1/system/logs?case=hidden-logs", 200, logging.INFO),
        ("GET", "/api/v1/query/progress/id?case=hidden-progress", 200, logging.INFO),
        ("GET", "/kemo-graph-logo.png?case=hidden-logo", 200, logging.INFO),
        ("GET", "/api/v1/jobs?case=failed-job", 500, logging.INFO),
        ("GET", "/assets/missing.js?case=missing-asset", 404, logging.INFO),
        ("POST", "/api/v1/jobs/ingest?case=write-job", 202, logging.INFO),
        ("GET", "/api/v1/status?case=normal-read", 200, logging.INFO),
        ("GET", "/api/v1/jobs?case=warning-job", 200, logging.WARNING),
    ):
        access.log(level, '%s - "%s %s HTTP/%s" %d',
                   "127.0.0.1:12345", method, target, "1.1", status)
    logging.getLogger("application").error("poll failed: /api/v1/jobs")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, settings.log_dir],
        cwd=root, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8", "COLUMNS": "160"},
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "hidden-" not in result.stderr
    for marker in ("failed-job", "missing-asset", "write-job", "normal-read", "warning-job", "poll failed"):
        assert marker in result.stderr
    persisted = str(read_logs(settings, category="terminal"))
    assert "hidden-job" in persisted
    assert "failed-job" in persisted


def test_restart_logs_use_the_same_table_columns(tmp_path, monkeypatch):
    import restart
    path = tmp_path / "restart.tsv"
    monkeypatch.setattr(restart, "RESTART_LOG_PATH", path)
    restart._append_log("restart-1", "ready\tmessage\napi_key=secret")
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8")), delimiter="\t"))
    assert rows[0] == list(LOG_COLUMNS)
    assert len(rows) == 2 and len(rows[1]) == 6
    assert rows[1][2:4] == ["restart", "restart-1"]
    assert "secret" not in rows[1][4]


@pytest.mark.parametrize("entry", ["web", "web_env", "converter"])
def test_entrypoint_errors_are_tables_before_service_startup(tmp_path, entry):
    root = Path(__file__).resolve().parents[1]
    config = tmp_path / "broken.yaml"
    config.write_text("kemo: [private-value", encoding="utf-8")
    command = (
        [sys.executable, str(root / "start_web.py"), "--config", str(config)]
        if entry != "converter"
        else [sys.executable, "-m", "markitdown", str(tmp_path / "missing.docx")]
    )
    environment = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    if entry == "web_env":
        environment["KEMO_GRAPH_CONFIG"] = str(config.with_suffix(".json"))
    result = subprocess.run(
        command, cwd=root, capture_output=True, text=True, encoding="utf-8",
        env=environment, timeout=20,
    )
    assert result.returncode == (2 if entry == "converter" else 1)
    assert result.stdout == ""
    rows = list(csv.reader(io.StringIO(result.stderr), delimiter="\t"))
    assert rows[0] == list(LOG_COLUMNS)
    assert len(rows) > 1 and all(len(row) == 6 for row in rows)
    assert rows[-1][1] == "ERROR"
    assert "private-value" not in result.stderr
