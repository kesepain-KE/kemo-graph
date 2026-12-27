from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.preflight import (
    DEFAULT_CAPACITY_CONFIG,
    estimate_capacity,
    run_preflight,
    write_preflight,
)
from benchmarks.stages import GIB, STAGES, get_stage


@pytest.fixture
def fixed_host_resources(monkeypatch: pytest.MonkeyPatch) -> None:
    # Enough for full in cold mode, but not for its cached vectors.
    monkeypatch.setattr(
        "benchmarks.preflight.host_memory",
        lambda: {
            "total_bytes": 32 * GIB,
            "available_bytes": 16 * GIB,
            "memory_load_percent": 50,
        },
    )
    monkeypatch.setattr(
        "benchmarks.preflight.disk_usage",
        lambda path: {
            "path": str(path),
            "total_bytes": 1024 * GIB,
            "used_bytes": 512 * GIB,
            "free_bytes": 512 * GIB,
        },
    )


def test_full_capacity_estimate_reports_45_8_gib_single_vector_copy():
    capacity = estimate_capacity(STAGES["full"], DEFAULT_CAPACITY_CONFIG)
    expected_bytes = 3_000_000 * 4096 * 4
    assert expected_bytes == 49_152_000_000
    assert capacity["components"]["vector_single_copy"]["bytes"] == expected_bytes
    assert capacity["vector_single_copy_gib"] == round(expected_bytes / GIB, 4)
    assert abs(capacity["vector_single_copy_gib"] - 45.7764) < 0.001
    components = capacity["components"]
    assert components["backup_snapshot_copy"]["bytes"] > 0
    assert components["temp_working"]["bytes"] > 0
    assert components["original_text"]["bytes"] > 0
    assert components["pg_vector_blob_copy"]["bytes"] == expected_bytes
    assert components["qdrant_vector_storage"]["bytes"] > expected_bytes
    assert components["required_disk"]["bytes"] > components["persistent"]["bytes"]
    assert components["required_memory"]["bytes"] > 0


@pytest.mark.usefixtures("fixed_host_resources")
def test_preflight_succeeds_for_smoke_with_normal_thresholds(tmp_path: Path):
    result = run_preflight(get_stage("smoke"), tmp_path)
    assert result["feasible"] is True
    assert result["reasons"] == []
    assert result["stage"] == "smoke"
    assert result["observed"]["disk"]["free_bytes"] > 0
    assert result["observed"]["host_memory"]["total_bytes"] > 0
    assert all(check["ok"] for check in result["checks"])


@pytest.mark.usefixtures("fixed_host_resources")
def test_preflight_fails_explicitly_when_disk_or_memory_insufficient(tmp_path: Path):
    disk_fail = run_preflight(
        get_stage("smoke"), tmp_path, min_free_disk_gb=999_999_999.0
    )
    assert disk_fail["feasible"] is False
    assert any("insufficient disk" in reason for reason in disk_fail["reasons"])
    assert any(
        check["name"] == "disk_min_free_override" and check["ok"] is False
        for check in disk_fail["checks"]
    )
    memory_fail = run_preflight(
        get_stage("smoke"), tmp_path, min_free_memory_gb=999_999_999.0
    )
    assert memory_fail["feasible"] is False
    assert any("insufficient memory" in reason for reason in memory_fail["reasons"])
    assert any(
        check["name"] == "memory_min_free_override" and check["ok"] is False
        for check in memory_fail["checks"]
    )


@pytest.mark.usefixtures("fixed_host_resources")
def test_full_preflight_reports_cached_memory_warning_and_cold_mode(tmp_path: Path):
    result = run_preflight(get_stage("full"), tmp_path)
    assert result["capacity"]["memory_mode"] == "cold"
    assert result["capacity"]["vector_single_copy_gib"] == 45.7764
    assert any("cached-tier vectors" in warning for warning in result["warnings"])
    assert any("heavy stage" in warning for warning in result["warnings"])


@pytest.mark.usefixtures("fixed_host_resources")
def test_write_preflight_creates_valid_json(tmp_path: Path):
    path = tmp_path / "preflight.json"
    result = run_preflight(get_stage("smoke"), tmp_path)
    write_preflight(path, result)
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert loaded["format_version"] == "kemo-bench-preflight-v1"
    assert loaded["feasible"] is True
