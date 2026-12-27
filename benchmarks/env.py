"""Reproducibility metadata: hardware, runtime, dependencies, and service versions."""

from __future__ import annotations

import importlib.metadata as metadata
import json
import os
import platform
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import HARNESS_VERSION
from .resources import host_memory


REPO_ROOT = Path(__file__).resolve().parents[1]
ENVIRONMENT_FIXTURE = REPO_ROOT / "fixtures" / "config" / "environment.json"


def _git(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def git_info() -> dict[str, Any]:
    return {
        "head": _git("rev-parse", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "status_short": _git("status", "--short", "--untracked-files=no"),
    }


def _cpu_name() -> str:
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                value, _kind = winreg.QueryValueEx(key, "ProcessorNameString")
                return str(value).strip()
        except Exception:
            pass
    return platform.processor() or platform.machine()


def package_versions() -> dict[str, str | None]:
    names = [
        "numpy",
        "faiss-cpu",
        "httpx",
        "psycopg",
        "psycopg-binary",
        "qdrant-client",
        "pytest",
        "PyYAML",
        "requests",
    ]
    versions: dict[str, str | None] = {}
    for name in names:
        try:
            versions[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            versions[name] = None
    return versions


def sanitize_dsn(dsn: str) -> str:
    try:
        parts = urlsplit(dsn)
        if parts.password:
            netloc = parts.netloc.replace(f":{parts.password}@", ":***@")
            return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        pass
    return dsn


def environment_fixture() -> dict[str, Any]:
    if ENVIRONMENT_FIXTURE.exists():
        try:
            with ENVIRONMENT_FIXTURE.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            if isinstance(value, dict):
                return value
        except Exception:
            pass
    return {}


def collect_environment(
    *,
    pg_dsn: str | None = None,
    qdrant_url: str | None = None,
) -> dict[str, Any]:
    import time as _time

    fixture = environment_fixture()
    memory = host_memory()
    return {
        "format_version": "kemo-bench-environment-v1",
        "harness_version": HARNESS_VERSION,
        "collected_at": _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime()),
        "git": git_info(),
        "python": {
            "executable": sys.executable,
            "version": sys.version,
            "implementation": platform.python_implementation(),
            "bytecode_disabled": bool(sys.flags.dont_write_bytecode),
        },
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
        "cpu": {
            "name": _cpu_name(),
            "logical_processors": os.cpu_count(),
        },
        "host_memory": memory,
        "packages": package_versions(),
        "services": {
            "postgres": {
                "dsn": sanitize_dsn(pg_dsn) if pg_dsn else None,
                "image": fixture.get("postgres_image", "postgres:18.7-bookworm"),
                "digest": fixture.get("postgres_digest"),
                "digest_source": fixture.get("digest_source", "fixtures/config/environment.json"),
            },
            "qdrant": {
                "url": qdrant_url,
                "image": fixture.get("qdrant_image", "qdrant/qdrant:v1.21.0"),
                "digest": fixture.get("qdrant_digest"),
                "digest_source": fixture.get("digest_source", "fixtures/config/environment.json"),
            },
            "proxy_bypass": True,
            "local_client_note": "httpx trust_env=False / direct TCP to isolated test services",
        },
        "limits": {
            "os_page_cache_flush": False,
            "cold_definition": (
                "fresh client/connection and DISCARD ALL for PostgreSQL; server and "
                "OS page caches are not flushed because that requires host privileges"
            ),
        },
    }


def merge_live_service_versions(
    environment: dict[str, Any],
    *,
    pg_version: str | None,
    pg_database: str | None,
    pg_user: str | None,
    qdrant_version: str | None,
    qdrant_commit: str | None,
) -> dict[str, Any]:
    services = environment.setdefault("services", {})
    if pg_version or pg_database or pg_user:
        services.setdefault("postgres", {}).update(
            {
                "server_version": pg_version,
                "database": pg_database,
                "user": pg_user,
            }
        )
    if qdrant_version or qdrant_commit:
        services.setdefault("qdrant", {}).update(
            {
                "server_version": qdrant_version,
                "server_commit": qdrant_commit,
            }
        )
    return environment
