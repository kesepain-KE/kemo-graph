from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.quality import (
    compare_systems,
    evaluate_system,
    load_json,
    ndcg_at_k,
    recall_at_k,
    validate_quality_dataset,
    validate_rankings,
)


ROOT = Path(__file__).resolve().parents[1]
LABELED = ROOT / "fixtures" / "labeled"


def _fixtures():
    dataset = load_json(LABELED / "quality_smoke.json")
    baseline = load_json(LABELED / "quality_smoke_baseline.json")
    candidate = load_json(LABELED / "quality_smoke_candidate.json")
    return dataset, baseline, candidate


def test_recall_and_ndcg_hand_computed():
    judgments = {"d1": 3, "d2": 1}
    assert recall_at_k(["d1", "d3", "d2"], judgments, 10) == 1.0
    assert recall_at_k(["d3"], judgments, 10) == 0.0
    baseline = ndcg_at_k(["d1", "d3", "d2"], judgments, 10)
    expected = 7.5 / (7.0 + 1.0 / __import__("math").log2(3))
    assert baseline == pytest.approx(expected)
    assert ndcg_at_k(["d1", "d2"], judgments, 10) == pytest.approx(1.0)
    assert ndcg_at_k([], judgments, 10) == 0.0


def test_quality_fixture_means_and_pending_statistics():
    dataset, baseline, candidate = _fixtures()
    validate_quality_dataset(dataset)
    validate_rankings(baseline, dataset)
    validate_rankings(candidate, dataset)
    base = evaluate_system(dataset, baseline)
    cand = evaluate_system(dataset, candidate)
    assert base["mean_recall@10"] == pytest.approx(0.625)
    assert base["mean_ndcg@10"] == pytest.approx(0.6489973551680495, rel=1e-9)
    assert cand["mean_recall@10"] == pytest.approx(1.0)
    assert cand["mean_ndcg@10"] == pytest.approx(1.0)

    pending = compare_systems(
        dataset,
        baseline,
        candidate,
        json.loads(
            (ROOT / "fixtures" / "config" / "quality.example.json").read_text(
                encoding="utf-8"
            )
        ),
    )
    assert pending["status"] == "pending_confirmation"
    assert set(pending["missing_parameters"]) == {
        "alpha",
        "non_inferiority_margin",
        "method",
    }
    assert pending["decision"] is None


def test_configured_paired_bootstrap_is_deterministic_and_can_pass_or_fail():
    dataset, baseline, candidate = _fixtures()
    config = {
        "alpha": 0.05,
        "non_inferiority_margin": 0.02,
        "method": "paired_bootstrap",
        "bootstrap_samples": 200,
        "seed": 7,
    }
    first = compare_systems(dataset, baseline, candidate, config)
    second = compare_systems(dataset, baseline, candidate, config)
    assert first["status"] == "pass"
    assert first["decision"]["non_inferior"] is True
    assert first["decision"] == second["decision"]
    assert first["decision"]["metrics"]["ndcg@10"]["ci_lower"] > -0.02

    reversed_result = compare_systems(dataset, candidate, baseline, config)
    assert reversed_result["status"] == "fail"
    assert reversed_result["decision"]["non_inferior"] is False


def test_quality_validation_rejects_bad_formats():
    dataset, baseline, _candidate = _fixtures()
    bad = dict(dataset)
    bad["format_version"] = "other"
    with pytest.raises(ValueError, match="format_version"):
        validate_quality_dataset(bad)
    bad_query = json.loads(json.dumps(dataset))
    bad_query["queries"][0]["judgments"] = [{"doc_id": "d1", "grade": 0}]
    with pytest.raises(ValueError, match="no grade > 0"):
        validate_quality_dataset(bad_query)
    bad_rankings = json.loads(json.dumps(baseline))
    bad_rankings["rankings"] = bad_rankings["rankings"][:-1]
    with pytest.raises(ValueError, match="missing queries"):
        validate_rankings(bad_rankings, dataset)
