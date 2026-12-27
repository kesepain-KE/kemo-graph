"""Latency statistics and concurrency measurement helpers."""

from __future__ import annotations

import json
import hashlib
import math
import queue
import random
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence


def percentile(samples_ms: Sequence[float], p: float) -> float | None:
    """Linear-interpolated percentile (same definition as numpy default).

    ``p`` is in [0, 100].  Empty input returns ``None``.  The interpolation
    method is recorded in summaries so results can be reproduced.
    """

    values = sorted(float(value) for value in samples_ms)
    if not values:
        return None
    if p <= 0:
        return values[0]
    if p >= 100:
        return values[-1]
    rank = (len(values) - 1) * (p / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return values[lower]
    fraction = rank - lower
    return values[lower] * (1.0 - fraction) + values[upper] * fraction


def summarize_latencies(samples_ms: Sequence[float]) -> dict[str, Any]:
    values = [float(value) for value in samples_ms]
    if not values:
        return {
            "samples": 0,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "min_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "percentile_method": "linear_interpolation",
        }
    return {
        "samples": len(values),
        "p50_ms": round(percentile(values, 50), 5),
        "p95_ms": round(percentile(values, 95), 5),
        "p99_ms": round(percentile(values, 99), 5),
        "min_ms": round(min(values), 5),
        "max_ms": round(max(values), 5),
        "mean_ms": round(sum(values) / len(values), 5),
        "percentile_method": "linear_interpolation",
    }


def timed_call(fn: Callable[[], Any]) -> tuple[float, Any]:
    start = time.perf_counter_ns()
    result = fn()
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
    return elapsed_ms, result


class LatencyRecorder:
    """Collects raw latency samples and appends them to a JSONL file.

    Raw JSONL keeps every sample.  In-memory state is bounded: recent raw
    items live in a small deque, while each (workload, condition, concurrency)
    group keeps exact streaming count/sum/min/max and at most
    ``max_group_samples`` values for percentile estimation.  For groups larger
    than that cap a deterministic reservoir sample is used and the summary is
    marked ``approximate=true``.
    """

    def __init__(
        self,
        raw_path: Path,
        *,
        flush_each: bool = False,
        max_retained_samples: int = 64,
        max_group_samples: int = 8192,
    ) -> None:
        self.raw_path = Path(raw_path)
        self.raw_path.parent.mkdir(parents=True, exist_ok=True)
        self.flush_each = flush_each
        self.max_retained_samples = max(1, int(max_retained_samples))
        self.max_group_samples = max(1, int(max_group_samples))
        self._lock = threading.Lock()
        self._samples: deque[dict[str, Any]] = deque(maxlen=self.max_retained_samples)
        self._groups: dict[tuple[str, str, int], _GroupAccumulator] = {}
        self._handle: Any = None

    def _ensure_handle(self) -> Any:
        if self._handle is None:
            self._handle = self.raw_path.open("a", encoding="utf-8", newline="\n")
        return self._handle

    def flush(self) -> None:
        with self._lock:
            if self._handle is not None:
                self._handle.flush()

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.flush()
                    self._handle.close()
                finally:
                    self._handle = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def __enter__(self) -> "LatencyRecorder":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def record(
        self,
        *,
        workload: str,
        ms: float,
        condition: str,
        concurrency: int = 1,
        sample_index: int = 0,
        extra: dict[str, Any] | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "timestamp": round(time.time(), 6),
            "workload": workload,
            "condition": condition,
            "concurrency": concurrency,
            "sample_index": sample_index,
            "ms": round(float(ms), 6),
        }
        if extra:
            item.update(extra)
        with self._lock:
            self._samples.append(item)
            key = (str(workload), str(condition), int(concurrency))
            group = self._groups.get(key)
            if group is None:
                group = _GroupAccumulator(key, self.max_group_samples)
                self._groups[key] = group
            group.add(float(ms))
            handle = self._ensure_handle()
            handle.write(json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n")
            # Flush every line so a failed/interrupted run never loses raw
            # samples and readers see complete JSONL immediately.
            handle.flush()

    def group_summary(
        self,
        *,
        workload: str,
        condition: str,
        concurrency: int,
    ) -> dict[str, Any]:
        with self._lock:
            group = self._groups.get((str(workload), str(condition), int(concurrency)))
            return group.summary() if group is not None else summarize_latencies([])

    def summarize(self) -> dict[str, Any]:
        with self._lock:
            if self._handle is not None:
                self._handle.flush()
            grouped = [
                (key, group.summary()) for key, group in sorted(self._groups.items())
            ]
        result: dict[str, Any] = {}
        for (workload, condition, concurrency), stats in grouped:
            result.setdefault(workload, {}).setdefault(condition, {})[
                str(concurrency)
            ] = stats
        return result


class _GroupAccumulator:
    """Bounded streaming per-group latency statistics."""

    def __init__(self, key: tuple[str, str, int], max_samples: int) -> None:
        self.key = key
        self.max_samples = max(1, int(max_samples))
        self.count = 0
        self.total = 0.0
        self.minimum = float("inf")
        self.maximum = float("-inf")
        self.samples: list[float] = []
        seed = int.from_bytes(
            hashlib.blake2b("|".join(map(str, key)).encode("utf-8"), digest_size=8).digest(),
            "little",
        )
        self._rng = random.Random(seed)

    def add(self, value: float) -> None:
        self.count += 1
        self.total += value
        if value < self.minimum:
            self.minimum = value
        if value > self.maximum:
            self.maximum = value
        if len(self.samples) < self.max_samples:
            self.samples.append(value)
        else:
            # Deterministic reservoir sampling (Algorithm R): bounded memory,
            # unbiased percentile sample for very long runs.
            index = self._rng.randrange(self.count)
            if index < self.max_samples:
                self.samples[index] = value

    def summary(self) -> dict[str, Any]:
        if self.count == 0:
            return summarize_latencies([])
        approximate = self.count > self.max_samples
        stats = summarize_latencies(self.samples)
        stats["samples"] = self.count
        stats["min_ms"] = round(self.minimum, 5)
        stats["max_ms"] = round(self.maximum, 5)
        stats["mean_ms"] = round(self.total / self.count, 5)
        stats["retained_samples"] = len(self.samples)
        stats["approximate"] = approximate
        stats["percentile_method"] = (
            "reservoir_sample_linear_interpolation"
            if approximate
            else "linear_interpolation"
        )
        return stats


class QueueDepth:
    """Thread-safe queue depth tracker for resource sampling."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.value = 0
        self.max_value = 0

    def set(self, value: int) -> None:
        with self._lock:
            self.value = max(0, int(value))
            self.max_value = max(self.max_value, self.value)

    def decrement(self, amount: int = 1) -> None:
        with self._lock:
            self.value = max(0, self.value - amount)

    def get(self) -> int:
        with self._lock:
            return self.value


def run_concurrent(
    fn: Callable[[Any], Any],
    items: Iterable[Any],
    concurrency: int,
    *,
    queue_depth: QueueDepth | None = None,
    max_items: int = 100_000,
) -> list[dict[str, Any]]:
    """Run ``fn(item)`` with at most ``concurrency`` workers.

    Returns one result per item in input order, including measured latency
    (milliseconds) and any exception string.  The queue is bounded so queue
    depth is observable; this is intentionally a small benchmark helper, not
    a general-purpose scheduler.

    The helper materializes at most ``max_items`` items (default 100,000) and
    explicitly rejects larger batches before scheduling any work.  Callers
    with unbounded/large streams (for example 3M vectors) must chunk them or
    use a streaming producer; this function never silently materializes an
    unbounded input.
    """

    if max_items < 1:
        raise ValueError("max_items must be >= 1")
    if hasattr(items, "__len__"):
        try:
            length = len(items)  # type: ignore[arg-type]
        except Exception:
            length = None
        if length is not None and length > max_items:
            raise ValueError(
                f"run_concurrent batch too large: {length} items > max_items={max_items}; "
                "chunk the input into bounded batches or use a streaming producer"
            )
        item_list = list(items)
    else:
        item_list = []
        for item in items:
            if len(item_list) >= max_items:
                raise ValueError(
                    f"run_concurrent batch too large: more than max_items={max_items}; "
                    "chunk the input into bounded batches or use a streaming producer"
                )
            item_list.append(item)
    if not item_list:
        return []
    if concurrency < 1:
        raise ValueError("concurrency must be >= 1")
    work: queue.Queue[tuple[int, Any]] = queue.Queue(maxsize=max(1, concurrency * 2))
    results: list[dict[str, Any] | None] = [None] * len(item_list)
    errors: list[BaseException] = []
    errors_lock = threading.Lock()

    def worker() -> None:
        while True:
            index, item = work.get()
            if index < 0:
                work.task_done()
                return
            start = time.perf_counter_ns()
            error: str | None = None
            value: Any = None
            try:
                value = fn(item)
            except BaseException as exc:  # noqa: BLE001 - recorded for caller
                error = f"{type(exc).__name__}: {exc}"
                with errors_lock:
                    errors.append(exc)
            elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
            results[index] = {
                "index": index,
                "ms": elapsed_ms,
                "value": value,
                "error": error,
            }
            work.task_done()
            if queue_depth is not None:
                queue_depth.set(work.qsize() + concurrency)

    threads = [
        threading.Thread(target=worker, name=f"bench-worker-{i}", daemon=True)
        for i in range(concurrency)
    ]
    for thread in threads:
        thread.start()
    try:
        for index, item in enumerate(item_list):
            if queue_depth is not None:
                queue_depth.set(work.qsize() + 1)
            work.put((index, item))
        work.join()
    finally:
        for _ in threads:
            work.put((-1, None))
        for thread in threads:
            thread.join(timeout=5.0)
        if queue_depth is not None:
            queue_depth.set(0)
    if errors:
        raise errors[0]
    return [item for item in results if item is not None]
