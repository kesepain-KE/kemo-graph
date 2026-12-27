from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.frontend import analyze_first_screen, validate_capture


ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "fixtures" / "frontend"


def test_frontend_pass_and_fail_fixtures():
    pass_capture = json.loads(
        (FRONTEND / "first_screen_capture_fixture.json").read_text(encoding="utf-8")
    )
    analysis = analyze_first_screen(pass_capture)
    assert analysis["status"] == "pass"
    assert analysis["full_graph_downloaded"] is False
    assert analysis["first_screen"]["total_graph_nodes"] == 246
    assert analysis["first_screen"]["total_graph_edges"] == 329

    fail_capture = json.loads(
        (FRONTEND / "first_screen_capture_full_graph_fail.json").read_text(
            encoding="utf-8"
        )
    )
    failed = analyze_first_screen(fail_capture)
    assert failed["status"] == "fail"
    assert failed["full_graph_downloaded"] is True
    assert failed["violations"]


def test_frontend_validation_rejects_bad_capture():
    with pytest.raises(ValueError, match="format_version"):
        validate_capture({"format_version": "bad"})
    with pytest.raises(ValueError, match="no first_screen"):
        analyze_first_screen(
            {
                "format_version": "kemo-bench-frontend-capture-v1",
                "full_graph": {"nodes": 10, "edges": 20},
                "requests": [
                    {
                        "url": "/x",
                        "phase": "later",
                        "graph_nodes": 0,
                        "graph_edges": 0,
                    }
                ],
            }
        )
