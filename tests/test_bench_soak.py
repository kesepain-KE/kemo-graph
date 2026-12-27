from __future__ import annotations

import json
from pathlib import Path

import benchmarks.soak as soak_module
from benchmarks.soak import main as soak_main
from benchmarks.soak import run_soak


def test_soak_smoke_samples_and_marks_72h_not_run(tmp_path: Path):
    summary = run_soak(
        tmp_path,
        duration_seconds=0.35,
        interval_seconds=0.05,
        qdrant_url=None,
        pg_dsn=None,
    )
    assert summary["sample_count"] >= 2
    assert summary["status"] == "not_run_72h"
    assert summary["soak_72h_status"] == "not_run"
    assert summary["smoke_completed"] is True
    assert summary["rss_peak_bytes"] > 0
    assert summary["rss_slope_bytes_per_hour"] is not None
    assert (tmp_path / "soak_samples.jsonl").exists()
    assert (tmp_path / "soak_summary.json").exists()
    assert (tmp_path / "soak_config.json").exists()


def test_soak_streaming_stats_match_raw_jsonl_and_scan_frequency(
    tmp_path: Path, monkeypatch
):
    scan_calls = {"count": 0}

    def fake_dir_size(path: Path) -> int:
        scan_calls["count"] += 1
        return scan_calls["count"] * 100

    monkeypatch.setattr(soak_module, "dir_size_bytes", fake_dir_size)
    summary = run_soak(
        tmp_path,
        duration_seconds=0.25,
        interval_seconds=0.03,
        output_dir_interval_seconds=9999.0,
        qdrant_url=None,
        pg_dsn=None,
    )
    lines = [
        json.loads(line)
        for line in (tmp_path / "soak_samples.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
    ]
    assert summary["sample_count"] == len(lines)
    assert summary["sample_count"] >= 2
    assert summary["rss_first_bytes"] == lines[0]["rss_bytes"]
    assert summary["rss_last_bytes"] == lines[-1]["rss_bytes"]
    assert summary["rss_peak_bytes"] == max(line["rss_bytes"] for line in lines)
    assert summary["rss_peak_os_bytes"] == max(
        line["peak_rss_bytes"] for line in lines
    )
    assert summary["host_available_min_bytes"] == min(
        line["host_available_bytes"] for line in lines
    )
    assert summary["disk_free_min_bytes"] == min(
        line["disk_free_bytes"] for line in lines
    )
    assert summary["disk_used_first_bytes"] == lines[0]["disk_used_bytes"]
    assert summary["disk_used_last_bytes"] == lines[-1]["disk_used_bytes"]
    # start + final scan only; no per-sample directory walk
    assert scan_calls["count"] == 2
    assert summary["sampling_overhead"]["output_dir_scans"] == 2
    assert summary["sampling_overhead"]["output_dir_scans"] < summary["sample_count"]
    assert summary["output_dir_bytes"] == 200
    assert summary["output_dir_growth_bytes"] == 100
    assert all("sample_overhead_ms" in line for line in lines)
    assert all("output_dir_scan_performed" in line for line in lines)
    assert sum(1 for line in lines if line["output_dir_scan_performed"]) == 0
    assert summary["sampling_overhead"]["sample_overhead_mean_ms"] >= 0.0
    assert summary["soak_72h_status"] == "not_run"


def test_soak_refuses_72h_without_explicit_flag(tmp_path: Path):
    code = soak_main(
        [
            "--output-dir",
            str(tmp_path),
            "--duration-seconds",
            "259200",
        ]
    )
    assert code == 2
    assert not (tmp_path / "soak_summary.json").exists()
