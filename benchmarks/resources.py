"""Cross-platform process/host resource inspection and JSONL sampling."""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [
        ("dwLength", ctypes.c_ulong),
        ("dwMemoryLoad", ctypes.c_ulong),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _ProcessMemoryCounters(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong),
        ("PageFaultCount", ctypes.c_ulong),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _windows_memory() -> dict[str, int] | None:
    if os.name != "nt":
        return None
    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
        kernel32.GlobalMemoryStatusEx.restype = ctypes.c_int
        if not kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return {
            "total_bytes": int(status.ullTotalPhys),
            "available_bytes": int(status.ullAvailPhys),
            "memory_load_percent": int(status.dwMemoryLoad),
        }
    except Exception:
        return None


def _windows_process_memory() -> dict[str, int] | None:
    if os.name != "nt":
        return None
    try:
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        psapi.GetProcessMemoryInfo.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(_ProcessMemoryCounters),
            ctypes.c_ulong,
        ]
        psapi.GetProcessMemoryInfo.restype = ctypes.c_int
        handle = kernel32.GetCurrentProcess()
        if not psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
            return None
        return {
            "rss_bytes": int(counters.WorkingSetSize),
            "peak_rss_bytes": int(counters.PeakWorkingSetSize),
        }
    except Exception:
        return None


def _linux_memory() -> dict[str, int] | None:
    try:
        values: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                key, _, rest = line.partition(":")
                parts = rest.strip().split()
                if parts:
                    values[key] = int(parts[0]) * 1024
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", values.get("MemFree", 0))
        if total:
            return {
                "total_bytes": total,
                "available_bytes": available,
                "memory_load_percent": int(round(100 * (total - available) / total)),
            }
    except Exception:
        pass
    return None


def host_memory() -> dict[str, int]:
    """Return host total/available physical memory in bytes."""

    info = _windows_memory() or _linux_memory()
    if info:
        return info
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
        total_pages = os.sysconf("SC_PHYS_PAGES")
        available_pages = os.sysconf("SC_AVPHYS_PAGES")
        total = int(page_size * total_pages)
        available = int(page_size * available_pages)
        return {
            "total_bytes": total,
            "available_bytes": available,
            "memory_load_percent": int(round(100 * (total - available) / total)) if total else 0,
        }
    except Exception:
        return {"total_bytes": 0, "available_bytes": 0, "memory_load_percent": 0}


def current_rss_bytes() -> int:
    info = _windows_process_memory()
    if info:
        return info["rss_bytes"]
    try:
        with open("/proc/self/statm", "r", encoding="utf-8") as handle:
            pages = int(handle.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except Exception:
        pass
    try:
        import resource

        value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return value if platform.system() == "Darwin" else value * 1024
    except Exception:
        return 0


def peak_rss_bytes() -> int:
    info = _windows_process_memory()
    if info:
        return info["peak_rss_bytes"]
    try:
        import resource

        value = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
        return value if platform.system() == "Darwin" else value * 1024
    except Exception:
        return current_rss_bytes()


def existing_ancestor(path: Path) -> Path:
    current = Path(path).resolve()
    while not current.exists() and current != current.parent:
        current = current.parent
    return current


def disk_usage(path: Path) -> dict[str, int]:
    target = existing_ancestor(path)
    usage = shutil.disk_usage(str(target))
    return {
        "path": str(target),
        "total_bytes": int(usage.total),
        "used_bytes": int(usage.used),
        "free_bytes": int(usage.free),
    }


def dir_size_bytes(path: Path) -> int:
    root = Path(path)
    if not root.exists():
        return 0
    total = 0
    for base, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(base, name))
            except OSError:
                pass
    return total


class ConnectionTracker:
    """Tracks connections opened by this benchmark process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.open_count = 0
        self.max_open = 0
        self.total_opened = 0

    def opened(self) -> None:
        with self._lock:
            self.open_count += 1
            self.total_opened += 1
            self.max_open = max(self.max_open, self.open_count)

    def closed(self) -> None:
        with self._lock:
            self.open_count = max(0, self.open_count - 1)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "open": self.open_count,
                "max_open": self.max_open,
                "total_opened": self.total_opened,
            }


class ResourceSampler:
    """Background sampler writing raw resource samples to JSONL.

    The raw JSONL file is append-only and keeps every sample.  In-memory
    state is streamed into count/min/max/first/last aggregates plus a bounded
    deque of recent samples, so a 72-hour run cannot grow memory linearly.
    Output-directory size is scanned only on an interval (and at start/stop),
    not on every resource sample; scan and sampling overhead are recorded.
    """

    def __init__(
        self,
        path: Path,
        root_path: Path,
        *,
        interval_seconds: float = 0.5,
        output_dir_interval_seconds: float = 30.0,
        max_retained_samples: int = 64,
        connection_tracker: ConnectionTracker | None = None,
        queue_provider: Callable[[], int] | None = None,
        extra_provider: Callable[[], dict[str, Any]] | None = None,
    ) -> None:
        self.path = Path(path)
        self.root_path = Path(root_path)
        self.interval_seconds = max(0.05, float(interval_seconds))
        self.output_dir_interval_seconds = max(0.0, float(output_dir_interval_seconds))
        self.max_retained_samples = max(1, int(max_retained_samples))
        self.connection_tracker = connection_tracker
        self.queue_provider = queue_provider
        self.extra_provider = extra_provider
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._handle: Any = None
        # Bounded recent-sample ring; all statistics come from _aggregate.
        self._samples: deque[dict[str, Any]] = deque(maxlen=self.max_retained_samples)
        self._initial_disk: dict[str, int] | None = None
        self._started_at = 0.0
        self._dir_size_cache = 0
        self._last_dir_scan_at: float | None = None
        self._dir_scans = 0
        self._dir_scan_total_ms = 0.0
        self._dir_scan_max_ms = 0.0
        self._aggregate: dict[str, Any] = {
            "sample_count": 0,
            "first_elapsed_seconds": None,
            "last_elapsed_seconds": None,
            "rss_first_bytes": None,
            "rss_last_bytes": None,
            "rss_peak_sampled_bytes": 0,
            "rss_peak_os_bytes": 0,
            "host_available_min_bytes": None,
            "disk_free_min_bytes": None,
            "connections_peak": 0,
            "queue_length_peak": 0,
            "output_dir_bytes": 0,
            "sample_overhead_total_ms": 0.0,
            "sample_overhead_max_ms": 0.0,
        }

    def _sample(self, *, force_output_scan: bool = False) -> dict[str, Any]:
        sample_start = time.perf_counter_ns()
        now = time.time()
        disk = disk_usage(self.root_path)
        memory = host_memory()
        monotonic_now = time.monotonic()
        scan_performed = False
        scan_ms: float | None = None
        if (
            force_output_scan
            or self._last_dir_scan_at is None
            or self.output_dir_interval_seconds <= 0.0
            or (monotonic_now - self._last_dir_scan_at) >= self.output_dir_interval_seconds
        ):
            scan_start = time.perf_counter_ns()
            self._dir_size_cache = dir_size_bytes(self.root_path)
            scan_ms = (time.perf_counter_ns() - scan_start) / 1_000_000.0
            self._dir_scans += 1
            self._dir_scan_total_ms += scan_ms
            self._dir_scan_max_ms = max(self._dir_scan_max_ms, scan_ms)
            self._last_dir_scan_at = monotonic_now
            scan_performed = True
        sample: dict[str, Any] = {
            "timestamp": round(now, 6),
            "elapsed_seconds": round(time.monotonic() - self._started_at, 6),
            "rss_bytes": current_rss_bytes(),
            "peak_rss_bytes": peak_rss_bytes(),
            "host_available_bytes": memory["available_bytes"],
            "host_total_bytes": memory["total_bytes"],
            "disk_free_bytes": disk["free_bytes"],
            "disk_used_bytes": disk["used_bytes"],
            "output_dir_bytes": self._dir_size_cache,
            "output_dir_scan_performed": scan_performed,
            "output_dir_scan_ms": round(scan_ms, 6) if scan_ms is not None else None,
        }
        if self.connection_tracker is not None:
            sample["connections"] = self.connection_tracker.snapshot()["open"]
        if self.queue_provider is not None:
            try:
                sample["queue_length"] = int(self.queue_provider())
            except Exception:
                sample["queue_length"] = None
        if self.extra_provider is not None:
            try:
                sample["extra"] = self.extra_provider()
            except Exception as exc:  # keep sampler alive
                sample["extra_error"] = type(exc).__name__
        sample["sample_overhead_ms"] = round(
            (time.perf_counter_ns() - sample_start) / 1_000_000.0, 6
        )
        return sample

    def _update_aggregate(self, sample: dict[str, Any]) -> None:
        agg = self._aggregate
        agg["sample_count"] += 1
        elapsed = sample["elapsed_seconds"]
        if agg["first_elapsed_seconds"] is None:
            agg["first_elapsed_seconds"] = elapsed
            agg["rss_first_bytes"] = sample["rss_bytes"]
            agg["host_available_min_bytes"] = sample["host_available_bytes"]
            agg["disk_free_min_bytes"] = sample["disk_free_bytes"]
        agg["last_elapsed_seconds"] = elapsed
        agg["rss_last_bytes"] = sample["rss_bytes"]
        agg["rss_peak_sampled_bytes"] = max(
            agg["rss_peak_sampled_bytes"], int(sample["rss_bytes"])
        )
        agg["rss_peak_os_bytes"] = max(
            agg["rss_peak_os_bytes"], int(sample["peak_rss_bytes"])
        )
        agg["host_available_min_bytes"] = min(
            agg["host_available_min_bytes"], int(sample["host_available_bytes"])
        )
        agg["disk_free_min_bytes"] = min(
            agg["disk_free_min_bytes"], int(sample["disk_free_bytes"])
        )
        agg["connections_peak"] = max(
            agg["connections_peak"], int(sample.get("connections", 0))
        )
        agg["queue_length_peak"] = max(
            agg["queue_length_peak"], int(sample.get("queue_length") or 0)
        )
        agg["output_dir_bytes"] = int(sample["output_dir_bytes"])
        overhead = float(sample["sample_overhead_ms"])
        agg["sample_overhead_total_ms"] += overhead
        agg["sample_overhead_max_ms"] = max(agg["sample_overhead_max_ms"], overhead)

    def _write(self, sample: dict[str, Any]) -> None:
        if self._handle is None:
            self._handle = self.path.open("a", encoding="utf-8", newline="\n")
        self._handle.write(json.dumps(sample, ensure_ascii=False, sort_keys=True) + "\n")
        self._handle.flush()

    def close(self) -> None:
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

    def sample_once(self, *, force_output_scan: bool = False) -> dict[str, Any]:
        sample = self._sample(force_output_scan=force_output_scan)
        self._samples.append(sample)
        self._update_aggregate(sample)
        self._write(sample)
        return sample

    def _run(self) -> None:
        while not self._stop.wait(self.interval_seconds):
            self.sample_once()

    def start(self, *, background: bool = True) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._started_at = time.monotonic()
        self._initial_disk = disk_usage(self.root_path)
        self.sample_once(force_output_scan=True)
        if background:
            self._thread = threading.Thread(
                target=self._run, name="bench-resource-sampler", daemon=True
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self.sample_once(force_output_scan=True)
        self.close()

    def summary(self) -> dict[str, Any]:
        agg = self._aggregate
        if agg["sample_count"] == 0:
            return {"sample_count": 0}
        final_disk = disk_usage(self.root_path)
        initial_disk = self._initial_disk or disk_usage(self.root_path)
        duration = (
            agg["last_elapsed_seconds"] - agg["first_elapsed_seconds"]
            if agg["first_elapsed_seconds"] is not None
            else 0.0
        )
        sample_count = int(agg["sample_count"])
        mean_overhead = (
            agg["sample_overhead_total_ms"] / sample_count if sample_count else 0.0
        )
        return {
            "sample_count": sample_count,
            "duration_seconds": round(duration, 6),
            "rss_first_bytes": agg["rss_first_bytes"],
            "rss_last_bytes": agg["rss_last_bytes"],
            "rss_peak_sampled_bytes": agg["rss_peak_sampled_bytes"],
            "rss_peak_os_bytes": agg["rss_peak_os_bytes"],
            "host_available_min_bytes": agg["host_available_min_bytes"],
            "disk_free_min_bytes": agg["disk_free_min_bytes"],
            "disk_used_delta_bytes": final_disk["used_bytes"] - initial_disk["used_bytes"],
            "disk_free_delta_bytes": final_disk["free_bytes"] - initial_disk["free_bytes"],
            "output_dir_bytes": agg["output_dir_bytes"],
            "connections_peak": agg["connections_peak"],
            "queue_length_peak": agg["queue_length_peak"],
            "retained_samples_limit": self.max_retained_samples,
            "retained_samples_count": len(self._samples),
            "output_dir_interval_seconds": self.output_dir_interval_seconds,
            "output_dir_scans": self._dir_scans,
            "output_dir_scan_total_ms": round(self._dir_scan_total_ms, 6),
            "output_dir_scan_max_ms": round(self._dir_scan_max_ms, 6),
            "sample_overhead_mean_ms": round(mean_overhead, 6),
            "sample_overhead_max_ms": round(agg["sample_overhead_max_ms"], 6),
            "raw_samples_path": str(self.path),
        }
