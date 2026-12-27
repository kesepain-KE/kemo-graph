"""72-hour soak sampler/template.

This task implements the sampler and runs only a short smoke.  The 72-hour
run is never started automatically and requires an explicit ``--allow-72h``
flag; its result remains ``not_run`` until a managed 72-hour job completes.

Raw samples are appended to JSONL; in-memory statistics are streamed
(count/min/max/first/last and regression sums) with a bounded probe-latency
ring, so a 72-hour run does not grow memory linearly.  Output-directory size
is scanned on an interval (plus start/final), not on every sample, and scan /
sampling overhead is recorded.
"""

from __future__ import annotations

import argparse
import json
import math
import time
from collections import deque
from pathlib import Path
from typing import Any

import httpx

from .resources import (
    current_rss_bytes,
    dir_size_bytes,
    disk_usage,
    host_memory,
    peak_rss_bytes,
)


SEVENTY_TWO_HOURS = 72 * 3600


def _slope_from_sums(
    n: int, sum_x: float, sum_y: float, sum_xy: float, sum_xx: float
) -> float | None:
    if n < 2:
        return None
    denominator = n * sum_xx - sum_x * sum_x
    if denominator == 0:
        return None
    return (n * sum_xy - sum_x * sum_y) / denominator


def _probe_qdrant(url: str) -> tuple[float | None, bool, str | None]:
    start = time.perf_counter_ns()
    try:
        with httpx.Client(trust_env=False, timeout=10.0) as client:
            response = client.get(url.rstrip("/") + "/")
        elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
        return elapsed_ms, response.status_code == 200, None
    except Exception as exc:
        return None, False, f"{type(exc).__name__}: {exc}"


def _probe_pg(connection: Any) -> tuple[float | None, bool, str | None]:
    start = time.perf_counter_ns()
    try:
        connection.execute("SELECT 1").fetchone()
        elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
        return elapsed_ms, True, None
    except Exception as exc:
        return None, False, f"{type(exc).__name__}: {exc}"


def run_soak(
    output_dir: Path,
    *,
    duration_seconds: float,
    interval_seconds: float,
    warmup_seconds: float = 0.0,
    max_rss_slope_bytes_per_hour: float | None = None,
    max_rss_growth_bytes: int | None = None,
    max_disk_growth_bytes: int | None = None,
    qdrant_url: str | None = None,
    pg_dsn: str | None = None,
    output_dir_interval_seconds: float = 60.0,
    max_probe_latency_samples: int = 8192,
) -> dict[str, Any]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    samples_path = output_dir / "soak_samples.jsonl"
    config_path = output_dir / "soak_config.json"
    summary_path = output_dir / "soak_summary.json"
    config = {
        "format_version": "kemo-bench-soak-config-v1",
        "duration_seconds": float(duration_seconds),
        "interval_seconds": float(interval_seconds),
        "warmup_seconds": float(warmup_seconds),
        "max_rss_slope_bytes_per_hour": max_rss_slope_bytes_per_hour,
        "max_rss_growth_bytes": max_rss_growth_bytes,
        "max_disk_growth_bytes": max_disk_growth_bytes,
        "qdrant_url": qdrant_url,
        "pg_dsn": pg_dsn,
        "output_dir_interval_seconds": float(output_dir_interval_seconds),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    start_disk = disk_usage(output_dir)
    scan_start = time.perf_counter_ns()
    start_output_bytes = dir_size_bytes(output_dir)
    dir_scan_total_ms = (time.perf_counter_ns() - scan_start) / 1_000_000.0
    dir_scan_max_ms = dir_scan_total_ms
    dir_scans = 1
    last_dir_scan_at = time.monotonic()
    cached_output_bytes = start_output_bytes
    output_dir_interval_seconds = max(0.0, float(output_dir_interval_seconds))
    max_probe_latency_samples = max(1, int(max_probe_latency_samples))

    pg_connection = None
    pg_error = None
    if pg_dsn:
        try:
            import psycopg

            pg_connection = psycopg.connect(
                pg_dsn, connect_timeout=10, autocommit=True, application_name="kemo-bench-soak"
            )
        except Exception as exc:
            pg_error = f"{type(exc).__name__}: {exc}"

    # Streamed aggregates (no unbounded sample list).
    sample_count = 0
    first_elapsed: float | None = None
    last_elapsed: float | None = None
    rss_first: float | None = None
    rss_last: float | None = None
    rss_peak = 0
    rss_peak_os = 0
    host_available_min: int | None = None
    disk_free_min: int | None = None
    disk_used_first: int | None = None
    disk_used_last = int(start_disk["used_bytes"])
    output_last = int(start_output_bytes)
    sample_overhead_total_ms = 0.0
    sample_overhead_max_ms = 0.0

    # Regression accumulators for all samples and post-warmup samples.
    all_n = 0
    all_sx = all_sy = all_sxy = all_sxx = 0.0
    all_first_y: float | None = None
    all_last_y: float | None = None
    post_n = 0
    post_sx = post_sy = post_sxy = post_sxx = 0.0
    post_first_y: float | None = None
    post_last_y: float | None = None

    qdrant_latencies: deque[float] = deque(maxlen=max_probe_latency_samples)
    qdrant_probe_count = 0
    qdrant_all_ok = True
    qdrant_errors: set[str] = set()
    pg_latencies: deque[float] = deque(maxlen=max_probe_latency_samples)
    pg_probe_count = 0
    pg_all_ok = True
    pg_errors: set[str] = set()

    started = time.monotonic()
    try:
        while True:
            loop_start = time.perf_counter_ns()
            elapsed = time.monotonic() - started
            memory = host_memory()
            disk = disk_usage(output_dir)
            monotonic_now = time.monotonic()
            scan_performed = False
            scan_ms: float | None = None
            if (
                output_dir_interval_seconds <= 0.0
                or (monotonic_now - last_dir_scan_at) >= output_dir_interval_seconds
            ):
                scan_begin = time.perf_counter_ns()
                cached_output_bytes = dir_size_bytes(output_dir)
                scan_ms = (time.perf_counter_ns() - scan_begin) / 1_000_000.0
                dir_scans += 1
                dir_scan_total_ms += scan_ms
                dir_scan_max_ms = max(dir_scan_max_ms, scan_ms)
                last_dir_scan_at = monotonic_now
                scan_performed = True
            rss_value = current_rss_bytes()
            peak_value = peak_rss_bytes()
            sample: dict[str, Any] = {
                "timestamp": round(time.time(), 6),
                "elapsed_seconds": round(elapsed, 6),
                "rss_bytes": rss_value,
                "peak_rss_bytes": peak_value,
                "host_available_bytes": memory["available_bytes"],
                "disk_free_bytes": disk["free_bytes"],
                "disk_used_bytes": disk["used_bytes"],
                "output_dir_bytes": cached_output_bytes,
                "output_dir_scan_performed": scan_performed,
                "output_dir_scan_ms": round(scan_ms, 6) if scan_ms is not None else None,
            }
            if qdrant_url:
                latency, ok, error = _probe_qdrant(qdrant_url)
                qdrant_probe_count += 1
                sample["qdrant_probe_ms"] = latency
                sample["qdrant_ok"] = ok
                sample["qdrant_error"] = error
                if latency is not None:
                    qdrant_latencies.append(float(latency))
                if not ok:
                    qdrant_all_ok = False
                if error:
                    qdrant_errors.add(error)
            if pg_connection is not None:
                latency, ok, error = _probe_pg(pg_connection)
                pg_probe_count += 1
                sample["pg_probe_ms"] = latency
                sample["pg_ok"] = ok
                sample["pg_error"] = error
                if latency is not None:
                    pg_latencies.append(float(latency))
                if not ok:
                    pg_all_ok = False
                if error:
                    pg_errors.add(error)
            elif pg_dsn and pg_error:
                pg_probe_count += 1
                sample["pg_ok"] = False
                sample["pg_error"] = pg_error
                pg_all_ok = False
                pg_errors.add(pg_error)
            sample_overhead_ms = (time.perf_counter_ns() - loop_start) / 1_000_000.0
            sample["sample_overhead_ms"] = round(sample_overhead_ms, 6)
            sample_count += 1
            if first_elapsed is None:
                first_elapsed = elapsed
                rss_first = float(rss_value)
                host_available_min = int(memory["available_bytes"])
                disk_free_min = int(disk["free_bytes"])
                disk_used_first = int(disk["used_bytes"])
            last_elapsed = elapsed
            rss_last = float(rss_value)
            rss_peak = max(rss_peak, int(rss_value))
            rss_peak_os = max(rss_peak_os, int(peak_value))
            host_available_min = min(host_available_min, int(memory["available_bytes"]))
            disk_free_min = min(disk_free_min, int(disk["free_bytes"]))
            disk_used_last = int(disk["used_bytes"])
            output_last = int(cached_output_bytes)
            sample_overhead_total_ms += sample_overhead_ms
            sample_overhead_max_ms = max(sample_overhead_max_ms, sample_overhead_ms)
            # Regression sums use elapsed as x and RSS as y.
            x = elapsed
            y = float(rss_value)
            all_n += 1
            all_sx += x
            all_sy += y
            all_sxy += x * y
            all_sxx += x * x
            if all_first_y is None:
                all_first_y = y
            all_last_y = y
            if elapsed >= warmup_seconds:
                post_n += 1
                post_sx += x
                post_sy += y
                post_sxy += x * y
                post_sxx += x * x
                if post_first_y is None:
                    post_first_y = y
                post_last_y = y
            with samples_path.open("a", encoding="utf-8", newline="\n") as handle:
                handle.write(json.dumps(sample, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
            if elapsed >= duration_seconds:
                break
            remaining = duration_seconds - elapsed
            time.sleep(max(0.01, min(interval_seconds, remaining)))
    finally:
        if pg_connection is not None:
            try:
                pg_connection.close()
            except Exception:
                pass

    # Force one final output-directory scan (included in overhead stats) so
    # summary growth is current even when the interval is longer than the run.
    final_scan_begin = time.perf_counter_ns()
    final_output_bytes = dir_size_bytes(output_dir)
    final_scan_ms = (time.perf_counter_ns() - final_scan_begin) / 1_000_000.0
    dir_scans += 1
    dir_scan_total_ms += final_scan_ms
    dir_scan_max_ms = max(dir_scan_max_ms, final_scan_ms)

    if post_n >= 2:
        slope_per_second = _slope_from_sums(post_n, post_sx, post_sy, post_sxy, post_sxx)
        rss_growth = (post_last_y - post_first_y) if post_first_y is not None and post_last_y is not None else 0.0
    else:
        slope_per_second = _slope_from_sums(all_n, all_sx, all_sy, all_sxy, all_sxx)
        rss_growth = (
            (all_last_y - all_first_y)
            if all_first_y is not None and all_last_y is not None
            else 0.0
        )
    slope_per_hour = slope_per_second * 3600.0 if slope_per_second is not None else None
    end_disk = disk_usage(output_dir)
    disk_growth = end_disk["used_bytes"] - start_disk["used_bytes"]
    output_growth = final_output_bytes - start_output_bytes

    def _probe_p95(values: deque[float]) -> float | None:
        if not values:
            return None
        ordered = sorted(values)
        return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]

    thresholds_configured = (
        max_rss_slope_bytes_per_hour is not None
        and max_rss_growth_bytes is not None
        and max_disk_growth_bytes is not None
    )
    sustained_growth = None
    if thresholds_configured and slope_per_hour is not None:
        sustained_growth = bool(
            slope_per_hour > max_rss_slope_bytes_per_hour
            or rss_growth > max_rss_growth_bytes
            or disk_growth > max_disk_growth_bytes
        )
    is_72h = duration_seconds >= SEVENTY_TWO_HOURS
    if is_72h:
        if not thresholds_configured:
            status = "pending_confirmation"
        else:
            status = "pass" if not sustained_growth else "fail"
    else:
        status = "not_run_72h"
    summary: dict[str, Any] = {
        "format_version": "kemo-bench-soak-summary-v1",
        "status": status,
        "soak_72h_status": "pass" if is_72h and status == "pass" else (
            "fail" if is_72h and status == "fail" else "not_run"
        ),
        "is_72h_duration": is_72h,
        "smoke_completed": not is_72h,
        "duration_seconds": round(duration_seconds, 6),
        "duration_hours": round(duration_seconds / 3600.0, 6),
        "interval_seconds": interval_seconds,
        "warmup_seconds": warmup_seconds,
        "sample_count": sample_count,
        "rss_first_bytes": rss_first,
        "rss_last_bytes": rss_last,
        "rss_peak_bytes": rss_peak,
        "rss_peak_os_bytes": rss_peak_os,
        "rss_growth_bytes_post_warmup": rss_growth,
        "rss_slope_bytes_per_hour": slope_per_hour,
        "host_available_min_bytes": host_available_min,
        "disk_free_min_bytes": disk_free_min,
        "disk_used_first_bytes": disk_used_first,
        "disk_used_last_bytes": disk_used_last,
        "disk_used_growth_bytes": disk_growth,
        "output_dir_growth_bytes": output_growth,
        "output_dir_bytes": final_output_bytes,
        "thresholds": {
            "max_rss_slope_bytes_per_hour": max_rss_slope_bytes_per_hour,
            "max_rss_growth_bytes": max_rss_growth_bytes,
            "max_disk_growth_bytes": max_disk_growth_bytes,
            "configured": thresholds_configured,
        },
        "sustained_memory_growth": sustained_growth,
        "sampling_overhead": {
            "sample_overhead_mean_ms": round(
                sample_overhead_total_ms / sample_count, 6
            )
            if sample_count
            else 0.0,
            "sample_overhead_max_ms": round(sample_overhead_max_ms, 6),
            "output_dir_interval_seconds": output_dir_interval_seconds,
            "output_dir_scans": dir_scans,
            "output_dir_scan_total_ms": round(dir_scan_total_ms, 6),
            "output_dir_scan_max_ms": round(dir_scan_max_ms, 6),
            "final_output_dir_bytes": final_output_bytes,
        },
        "qdrant_probe": {
            "url": qdrant_url,
            "samples": qdrant_probe_count,
            "retained_samples": len(qdrant_latencies),
            "retained_limit": max_probe_latency_samples,
            "approximate": qdrant_probe_count > max_probe_latency_samples,
            "all_ok": qdrant_all_ok if qdrant_url else None,
            "p95_ms": _probe_p95(qdrant_latencies),
            "errors": sorted(qdrant_errors),
        },
        "pg_probe": {
            "samples": pg_probe_count,
            "retained_samples": len(pg_latencies),
            "retained_limit": max_probe_latency_samples,
            "approximate": pg_probe_count > max_probe_latency_samples,
            "all_ok": pg_all_ok if pg_dsn else None,
            "p95_ms": _probe_p95(pg_latencies),
            "errors": sorted(pg_errors),
        },
        "config_path": str(config_path),
        "samples_path": str(samples_path),
    }
    summary_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="kemo-graph soak sampler")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--config", default=None)
    parser.add_argument("--duration-seconds", type=float, default=None)
    parser.add_argument("--interval-seconds", type=float, default=None)
    parser.add_argument("--warmup-seconds", type=float, default=None)
    parser.add_argument("--max-rss-slope-bytes-per-hour", type=float, default=None)
    parser.add_argument("--max-rss-growth-bytes", type=int, default=None)
    parser.add_argument("--max-disk-growth-bytes", type=int, default=None)
    parser.add_argument("--qdrant-url", default=None)
    parser.add_argument("--pg-dsn", default=None)
    parser.add_argument("--output-dir-interval-seconds", type=float, default=None)
    parser.add_argument("--allow-72h", action="store_true")
    args = parser.parse_args(argv)
    config: dict[str, Any] = {}
    if args.config:
        with Path(args.config).open("r", encoding="utf-8") as handle:
            config = json.load(handle)
    duration = (
        args.duration_seconds
        if args.duration_seconds is not None
        else float(config.get("duration_seconds", 3.0))
    )
    interval = (
        args.interval_seconds
        if args.interval_seconds is not None
        else float(config.get("interval_seconds", 0.5))
    )
    warmup = (
        args.warmup_seconds
        if args.warmup_seconds is not None
        else float(config.get("warmup_seconds", 0.0))
    )
    output_dir_interval = (
        args.output_dir_interval_seconds
        if args.output_dir_interval_seconds is not None
        else float(config.get("output_dir_interval_seconds", 60.0))
    )
    if duration >= SEVENTY_TWO_HOURS and not args.allow_72h:
        print(
            "refusing to start a 72-hour soak without --allow-72h; "
            "use the template script only for a managed 72h job",
            flush=True,
        )
        return 2
    summary = run_soak(
        Path(args.output_dir),
        duration_seconds=duration,
        interval_seconds=interval,
        warmup_seconds=warmup,
        max_rss_slope_bytes_per_hour=args.max_rss_slope_bytes_per_hour
        if args.max_rss_slope_bytes_per_hour is not None
        else config.get("max_rss_slope_bytes_per_hour"),
        max_rss_growth_bytes=args.max_rss_growth_bytes
        if args.max_rss_growth_bytes is not None
        else config.get("max_rss_growth_bytes"),
        max_disk_growth_bytes=args.max_disk_growth_bytes
        if args.max_disk_growth_bytes is not None
        else config.get("max_disk_growth_bytes"),
        qdrant_url=args.qdrant_url or config.get("qdrant_url"),
        pg_dsn=args.pg_dsn or config.get("pg_dsn"),
        output_dir_interval_seconds=output_dir_interval,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
