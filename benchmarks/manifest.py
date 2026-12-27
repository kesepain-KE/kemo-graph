"""Run directory state, append-only checkpoints, events, and raw artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import time
import traceback as traceback_module
from pathlib import Path
from typing import Any

from . import HARNESS_VERSION


STATE_FORMAT = "kemo-bench-state-v1"


class BenchError(Exception):
    """Base benchmark error with a machine-readable exit code."""

    exit_code = 1


class RunExistsError(BenchError):
    exit_code = 1


class ConfigMismatchError(BenchError):
    exit_code = 1


class InjectedFailure(BenchError):
    exit_code = 3


def utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def config_hash(
    stage_dict: dict[str, Any],
    seed: int,
    *,
    capacity_config: dict[str, Any] | None = None,
) -> str:
    payload = {
        "harness_version": HARNESS_VERSION,
        "stage": stage_dict,
        "seed": seed,
        "capacity_config": capacity_config or {},
    }
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def write_json_atomic(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def read_json(path: Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def append_jsonl(path: Path, value: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(value, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    path = Path(path)
    if not path.exists():
        return []
    items: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                # A process interruption can leave a partial trailing line.
                continue
            if isinstance(value, dict):
                items.append(value)
    return items


class RunContext:
    """Owns one stage output directory and its append-only artifacts."""

    def __init__(
        self,
        run_dir: Path,
        stage: Any,
        seed: int,
        *,
        resume: bool = False,
        run_id: str | None = None,
        capacity_config: dict[str, Any] | None = None,
    ) -> None:
        self.run_dir = Path(run_dir).resolve()
        self.stage = stage
        self.seed = int(seed)
        self.resume = bool(resume)
        self.run_id = run_id or self.run_dir.name
        self.raw_dir = self.run_dir / "raw"
        self.logs_dir = self.run_dir / "logs"
        self.bodies_dir = self.run_dir / "bodies"
        self.state_path = self.run_dir / "state.json"
        self.events_path = self.run_dir / "events.jsonl"
        self.checkpoint_path = self.run_dir / "checkpoint.jsonl"
        self.errors_path = self.run_dir / "errors.jsonl"
        self.manifest_path = self.run_dir / "manifest.json"
        self.summary_path = self.run_dir / "summary.json"
        self.config_hash = config_hash(stage.as_dict(), self.seed, capacity_config=capacity_config)

        if resume:
            if not self.state_path.exists():
                raise BenchError(f"cannot resume: missing {self.state_path}")
            state = read_json(self.state_path)
            if state.get("stage") != stage.name:
                raise ConfigMismatchError(
                    f"cannot resume: state stage {state.get('stage')!r} != {stage.name!r}"
                )
            if int(state.get("seed", -1)) != self.seed:
                raise ConfigMismatchError(
                    f"cannot resume: state seed {state.get('seed')!r} != {self.seed}"
                )
            if state.get("config_hash") != self.config_hash:
                raise ConfigMismatchError(
                    "cannot resume: stage/config/seed changed since the original run"
                )
            self.state = state
            for directory in (self.raw_dir, self.logs_dir, self.bodies_dir):
                directory.mkdir(parents=True, exist_ok=True)
            self.state["attempts"] = int(self.state.get("attempts", 1)) + 1
            self.state["status"] = "running"
            self.state["resumed_at"] = utc_now()
            self._save_state()
            self.event("resume", attempt=self.state["attempts"])
        else:
            if self.run_dir.exists() and any(self.run_dir.iterdir()):
                raise RunExistsError(
                    f"run directory already exists and is not empty: {self.run_dir}; "
                    "use --resume to continue it (existing data is never auto-deleted)"
                )
            for directory in (self.run_dir, self.raw_dir, self.logs_dir, self.bodies_dir):
                directory.mkdir(parents=True, exist_ok=True)
            self.state = {
                "format_version": STATE_FORMAT,
                "harness_version": HARNESS_VERSION,
                "stage": stage.name,
                "run_id": self.run_id,
                "seed": self.seed,
                "config_hash": self.config_hash,
                "config": stage.as_dict(),
                "created_at": utc_now(),
                "updated_at": utc_now(),
                "status": "running",
                "attempts": 1,
                "schema": None,
                "collection": None,
                "phases": {},
                "counts": {},
            }
            self._save_state()
            self.event("run_created", attempt=1, config_hash=self.config_hash)

    @property
    def is_completed(self) -> bool:
        return self.state.get("status") == "completed"

    def _save_state(self) -> None:
        self.state["updated_at"] = utc_now()
        write_json_atomic(self.state_path, self.state)

    def update_state(self, **updates: Any) -> None:
        self.state.update(updates)
        self._save_state()

    def event(self, kind: str, **fields: Any) -> None:
        item = {"timestamp": utc_now(), "kind": kind}
        item.update(fields)
        append_jsonl(self.events_path, item)

    def phase_status(self, phase: str) -> str | None:
        return self.state.get("phases", {}).get(phase, {}).get("status")

    def set_phase(self, phase: str, status: str, **details: Any) -> None:
        phases = self.state.setdefault("phases", {})
        entry = phases.setdefault(phase, {})
        entry["status"] = status
        entry["updated_at"] = utc_now()
        if details:
            entry["details"] = details
        self._save_state()
        self.event("phase", phase=phase, status=status, details=details)

    def checkpoint(self, phase: str, chunk_index: int, **details: Any) -> None:
        item = {
            "timestamp": utc_now(),
            "phase": phase,
            "chunk_index": int(chunk_index),
            "status": "done",
            "attempt": self.state.get("attempts", 1),
        }
        item.update(details)
        append_jsonl(self.checkpoint_path, item)

    def completed_chunks(self, phase: str) -> set[int]:
        done: set[int] = set()
        for item in read_jsonl(self.checkpoint_path):
            if item.get("phase") == phase and item.get("status") == "done":
                try:
                    done.add(int(item["chunk_index"]))
                except (KeyError, TypeError, ValueError):
                    continue
        return done

    def record_error(self, phase: str, error: BaseException) -> None:
        tb = "".join(traceback_module.format_exception(type(error), error, error.__traceback__))
        item = {
            "timestamp": utc_now(),
            "attempt": self.state.get("attempts", 1),
            "phase": phase,
            "error_type": type(error).__name__,
            "error": str(error),
            "traceback": tb,
        }
        append_jsonl(self.errors_path, item)
        write_json_atomic(
            self.run_dir / f"error-attempt-{self.state.get('attempts', 1)}.json", item
        )
        self.set_phase(phase, "failed", error=f"{type(error).__name__}: {error}")
        self.state["status"] = "failed"
        self.state["last_error"] = {
            "phase": phase,
            "error_type": type(error).__name__,
            "error": str(error),
            "timestamp": item["timestamp"],
        }
        self._save_state()
        self.event(
            "error",
            phase=phase,
            error_type=type(error).__name__,
            error=str(error),
        )

    def write_json(self, name: str, value: Any, *, raw: bool = False) -> Path:
        base = self.raw_dir if raw else self.run_dir
        path = base / name
        write_json_atomic(path, value)
        return path

    def append_raw_jsonl(self, name: str, value: Any) -> Path:
        path = self.raw_dir / name
        append_jsonl(path, value)
        return path
