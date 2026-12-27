from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.cli import _run_batch_phase
from benchmarks.manifest import (
    ConfigMismatchError,
    InjectedFailure,
    RunContext,
    RunExistsError,
    read_jsonl,
)
from benchmarks.metrics import QueueDepth
from benchmarks.stages import get_stage


def test_new_run_refuses_nonempty_directory_without_deleting(tmp_path: Path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    marker = run_dir / "keep.txt"
    marker.write_text("keep", encoding="utf-8")
    with pytest.raises(RunExistsError):
        RunContext(run_dir, get_stage("smoke"), 20261225)
    assert marker.read_text(encoding="utf-8") == "keep"


def test_checkpoint_resume_and_failure_retention(tmp_path: Path):
    stage = get_stage("smoke")
    run_dir = tmp_path / "run"
    ctx = RunContext(run_dir, stage, 20261225, run_id="resume-test")
    calls: list[int] = []

    def handler(index: int) -> dict:
        calls.append(index)
        return {"batch_index": index}

    with pytest.raises(InjectedFailure) as exc_info:
        _run_batch_phase(
            ctx,
            "chunks",
            batch_count=3,
            handler=handler,
            queue_depth=QueueDepth(),
            fail_phase="chunks",
            fail_after_chunks=1,
        )
    ctx.record_error("chunks", exc_info.value)
    assert calls == [0]
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["phases"]["chunks"]["status"] == "failed"
    assert ctx.completed_chunks("chunks") == {0}
    assert len(read_jsonl(run_dir / "events.jsonl")) >= 2
    assert len(read_jsonl(run_dir / "errors.jsonl")) == 1
    assert (run_dir / "error-attempt-1.json").exists()
    first_events = (run_dir / "events.jsonl").read_text(encoding="utf-8")

    resumed = RunContext(
        run_dir, stage, 20261225, resume=True, run_id="resume-test"
    )
    resumed_calls: list[int] = []
    _run_batch_phase(
        resumed,
        "chunks",
        batch_count=3,
        handler=lambda index: resumed_calls.append(index) or {"batch_index": index},
        queue_depth=QueueDepth(),
        fail_phase=None,
        fail_after_chunks=None,
    )
    assert resumed_calls == [1, 2]
    assert resumed.phase_status("chunks") == "completed"
    # Prior logs/errors are preserved and resume events are appended.
    after_events = (run_dir / "events.jsonl").read_text(encoding="utf-8")
    assert after_events.startswith(first_events)
    assert (run_dir / "error-attempt-1.json").exists()
    assert len(read_jsonl(run_dir / "errors.jsonl")) == 1


def test_resume_rejects_changed_seed(tmp_path: Path):
    run_dir = tmp_path / "run"
    ctx = RunContext(run_dir, get_stage("smoke"), 20261225)
    ctx.update_state(status="failed")
    with pytest.raises(ConfigMismatchError):
        RunContext(run_dir, get_stage("smoke"), 20261226, resume=True)


def test_resume_rejects_changed_stage(tmp_path: Path):
    run_dir = tmp_path / "run"
    ctx = RunContext(run_dir, get_stage("smoke"), 20261225)
    ctx.update_state(status="failed")
    with pytest.raises(ConfigMismatchError):
        RunContext(run_dir, get_stage("small"), 20261225, resume=True)


def test_resume_without_state_fails(tmp_path: Path):
    run_dir = tmp_path / "empty"
    run_dir.mkdir()
    with pytest.raises(Exception, match="cannot resume"):
        RunContext(run_dir, get_stage("smoke"), 20261225, resume=True)
