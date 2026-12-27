from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.metrics import (
    LatencyRecorder,
    QueueDepth,
    percentile,
    run_concurrent,
    summarize_latencies,
    timed_call,
)


def test_percentile_linear_interpolation():
    values = [1.0, 2.0, 3.0, 4.0]
    assert percentile(values, 0) == 1.0
    assert percentile(values, 50) == 2.5
    assert percentile(values, 95) == pytest.approx(3.85)
    assert percentile(values, 99) == pytest.approx(3.97)
    assert percentile(values, 100) == 4.0
    assert percentile([], 50) is None


def test_summarize_latencies_and_recorder(tmp_path: Path):
    summary = summarize_latencies([1.0, 2.0, 3.0, 4.0, 100.0])
    assert summary["samples"] == 5
    assert summary["p50_ms"] == 3.0
    assert summary["p95_ms"] == pytest.approx(80.8)
    assert summary["p99_ms"] == pytest.approx(96.16)
    assert summary["max_ms"] == 100.0
    assert summary["percentile_method"] == "linear_interpolation"

    raw = tmp_path / "latencies.jsonl"
    recorder = LatencyRecorder(raw, flush_each=True)
    recorder.record(workload="w", ms=10.0, condition="warm", concurrency=1, sample_index=0)
    recorder.record(workload="w", ms=20.0, condition="warm", concurrency=1, sample_index=1)
    recorder.record(workload="w", ms=30.0, condition="cold", concurrency=1, sample_index=0)
    lines = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 3
    grouped = recorder.summarize()
    assert grouped["w"]["warm"]["1"]["samples"] == 2
    assert grouped["w"]["warm"]["1"]["p50_ms"] == 15.0
    assert grouped["w"]["cold"]["1"]["samples"] == 1


def test_run_concurrent_and_queue_depth():
    depth = QueueDepth()
    results = run_concurrent(
        lambda value: value * 2, [1, 2, 3, 4], 2, queue_depth=depth
    )
    assert [item["value"] for item in results] == [2, 4, 6, 8]
    assert [item["index"] for item in results] == [0, 1, 2, 3]
    assert all(item["error"] is None for item in results)
    assert depth.max_value >= 1
    assert depth.get() == 0


def test_run_concurrent_records_error():
    def fail_on_two(value):
        if value == 2:
            raise ValueError("boom")
        return value

    with pytest.raises(ValueError, match="boom"):
        run_concurrent(fail_on_two, [1, 2, 3], 2)


def test_timed_call_returns_result():
    ms, result = timed_call(lambda: 42)
    assert result == 42
    assert ms >= 0.0


def test_latency_recorder_internal_containers_are_bounded_and_jsonl_complete(
    tmp_path: Path,
):
    raw = tmp_path / "many_latencies.jsonl"
    recorder = LatencyRecorder(
        raw, max_retained_samples=8, max_group_samples=32
    )
    total = 500
    for index in range(total):
        recorder.record(
            workload="large_group",
            ms=float(index),
            condition="warm",
            concurrency=1,
            sample_index=index,
        )
    for index in range(20):
        recorder.record(
            workload="small_group",
            ms=float(index),
            condition="warm",
            concurrency=1,
            sample_index=index,
        )
    # Internal recent-sample container is bounded regardless of total samples.
    assert len(recorder._samples) <= 8
    summary = recorder.summarize()
    large = summary["large_group"]["warm"]["1"]
    assert large["samples"] == total
    assert large["min_ms"] == 0.0
    assert large["max_ms"] == 499.0
    assert large["mean_ms"] == pytest.approx((total - 1) / 2)
    assert large["retained_samples"] <= 32
    assert large["approximate"] is True
    assert large["percentile_method"] == "reservoir_sample_linear_interpolation"
    # Each group's retained buffer is bounded too.
    assert all(
        len(group.samples) <= 32 for group in recorder._groups.values()
    )
    small = summary["small_group"]["warm"]["1"]
    assert small["samples"] == 20
    assert small["approximate"] is False
    assert small["p50_ms"] == 9.5
    recorder.close()
    lines = [json.loads(line) for line in raw.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == total + 20
    assert lines[0]["ms"] == 0.0
    assert lines[-1]["ms"] == 19.0


def test_run_concurrent_rejects_oversized_batches():
    with pytest.raises(ValueError, match="too large"):
        run_concurrent(lambda value: value, range(100_001), 2)
    with pytest.raises(ValueError, match="too large"):
        run_concurrent(lambda value: value, [1, 2, 3], 2, max_items=2)

    def generator():
        yield from range(10)

    with pytest.raises(ValueError, match="too large"):
        run_concurrent(lambda value: value, generator(), 2, max_items=4)
