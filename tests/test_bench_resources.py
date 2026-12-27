from __future__ import annotations

import json
from pathlib import Path

import benchmarks.resources as resources_module
from benchmarks.metrics import QueueDepth
from benchmarks.resources import ConnectionTracker, ResourceSampler


def test_resource_sampler_streams_bounded_state_and_preserves_jsonl(
    tmp_path: Path, monkeypatch
):
    raw = tmp_path / "raw" / "resources.jsonl"
    scan_calls = {"count": 0}

    def fake_dir_size(path: Path) -> int:
        scan_calls["count"] += 1
        return scan_calls["count"] * 1000

    monkeypatch.setattr(resources_module, "dir_size_bytes", fake_dir_size)
    tracker = ConnectionTracker()
    tracker.opened()
    queue_depth = QueueDepth()
    queue_depth.set(7)
    sampler = ResourceSampler(
        raw,
        tmp_path,
        interval_seconds=0.05,
        output_dir_interval_seconds=9999.0,
        max_retained_samples=8,
        connection_tracker=tracker,
        queue_provider=queue_depth.get,
    )
    sampler.start(background=False)
    # Simulate a long run with many samples without real-time sleeping.
    for _ in range(2000):
        sampler.sample_once()
    sampler.stop()
    tracker.closed()

    summary = sampler.summary()
    lines = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert summary["sample_count"] == 2002
    assert len(lines) == summary["sample_count"]
    # Bounded internal ring and bounded directory scanning.
    assert len(sampler._samples) <= 8
    assert summary["retained_samples_count"] <= 8
    assert scan_calls["count"] == 2  # start + stop only; no per-sample walk
    assert summary["output_dir_scans"] == 2
    assert summary["output_dir_scans"] < summary["sample_count"]
    assert summary["output_dir_bytes"] == 2000
    assert all("sample_overhead_ms" in line for line in lines)
    assert all("output_dir_scan_performed" in line for line in lines)
    assert sum(1 for line in lines if line["output_dir_scan_performed"]) == 2
    assert summary["rss_first_bytes"] == lines[0]["rss_bytes"]
    assert summary["rss_last_bytes"] == lines[-1]["rss_bytes"]
    assert summary["rss_peak_sampled_bytes"] == max(
        line["rss_bytes"] for line in lines
    )
    assert summary["rss_peak_os_bytes"] == max(
        line["peak_rss_bytes"] for line in lines
    )
    assert summary["host_available_min_bytes"] == min(
        line["host_available_bytes"] for line in lines
    )
    assert summary["disk_free_min_bytes"] == min(
        line["disk_free_bytes"] for line in lines
    )
    assert summary["connections_peak"] == 1
    assert summary["queue_length_peak"] == 7
    assert summary["output_dir_scan_total_ms"] >= summary["output_dir_scan_max_ms"] >= 0.0
    assert summary["sample_overhead_mean_ms"] >= 0.0
    assert summary["sample_overhead_max_ms"] >= summary["sample_overhead_mean_ms"]
