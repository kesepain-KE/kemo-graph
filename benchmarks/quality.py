"""Retrieval-quality interface, Recall@10 / NDCG@10 and statistical comparison.

Quality is deliberately separate from deterministic random-vector performance.
The labeled dataset format is fixed and versioned; statistical parameters
(alpha, non-inferiority margin, method) are configurable and must be supplied
by the main agent.  If they are null/missing the result is marked
``pending_confirmation`` instead of claiming significance.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import statistics
from pathlib import Path
from typing import Any

from .metrics import percentile


QUALITY_FORMAT = "kemo-bench-quality-v1"
VALID_GAINS = {"exponential", "linear"}
VALID_METHODS = {"paired_bootstrap"}


def load_json(path: Path) -> Any:
    with Path(path).open("r", encoding="utf-8") as handle:
        return json.load(handle)


def validate_quality_dataset(dataset: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(dataset, dict):
        raise ValueError("quality dataset must be a JSON object")
    if dataset.get("format_version") != QUALITY_FORMAT:
        raise ValueError(
            f"unsupported quality format_version: {dataset.get('format_version')!r}"
        )
    if not dataset.get("dataset_id"):
        raise ValueError("quality dataset requires dataset_id")
    k = dataset.get("k", 10)
    if not isinstance(k, int) or k <= 0:
        raise ValueError("k must be a positive integer")
    gain = dataset.get("gain", "exponential")
    if gain not in VALID_GAINS:
        raise ValueError(f"gain must be one of {sorted(VALID_GAINS)}")
    queries = dataset.get("queries")
    if not isinstance(queries, list) or not queries:
        raise ValueError("quality dataset requires a non-empty queries list")
    seen_queries: set[str] = set()
    for query in queries:
        if not isinstance(query, dict):
            raise ValueError("each query must be an object")
        query_id = query.get("query_id")
        if not isinstance(query_id, str) or not query_id:
            raise ValueError("query_id must be a non-empty string")
        if query_id in seen_queries:
            raise ValueError(f"duplicate query_id: {query_id}")
        seen_queries.add(query_id)
        judgments = query.get("judgments")
        if not isinstance(judgments, list) or not judgments:
            raise ValueError(f"query {query_id} requires judgments")
        seen_docs: set[str] = set()
        has_relevant = False
        for judgment in judgments:
            if not isinstance(judgment, dict):
                raise ValueError(f"query {query_id} has a non-object judgment")
            doc_id = judgment.get("doc_id")
            if not isinstance(doc_id, str) or not doc_id:
                raise ValueError(f"query {query_id} has invalid doc_id")
            if doc_id in seen_docs:
                raise ValueError(f"query {query_id} has duplicate doc_id {doc_id}")
            seen_docs.add(doc_id)
            grade = judgment.get("grade")
            if not isinstance(grade, int) or isinstance(grade, bool) or grade < 0:
                raise ValueError(f"query {query_id} doc {doc_id} has invalid grade")
            if grade > 0:
                has_relevant = True
        if not has_relevant:
            raise ValueError(f"query {query_id} has no grade > 0 judgment")
    return dataset


def validate_rankings(
    rankings: dict[str, Any], dataset: dict[str, Any]
) -> dict[str, Any]:
    if not isinstance(rankings, dict):
        raise ValueError("rankings must be a JSON object")
    if rankings.get("format_version") != QUALITY_FORMAT:
        raise ValueError(
            f"unsupported rankings format_version: {rankings.get('format_version')!r}"
        )
    if not rankings.get("system"):
        raise ValueError("rankings requires system")
    entries = rankings.get("rankings")
    if not isinstance(entries, list):
        raise ValueError("rankings requires a rankings list")
    expected = {q["query_id"] for q in dataset["queries"]}
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each ranking entry must be an object")
        query_id = entry.get("query_id")
        if query_id not in expected:
            raise ValueError(f"ranking references unknown query_id {query_id!r}")
        if query_id in seen:
            raise ValueError(f"duplicate ranking for query_id {query_id}")
        seen.add(query_id)
        results = entry.get("results")
        if not isinstance(results, list) or any(
            not isinstance(value, str) for value in results
        ):
            raise ValueError(f"query {query_id} results must be a list of strings")
    missing = sorted(expected - seen)
    if missing:
        raise ValueError(f"rankings missing queries: {missing}")
    return rankings


def _judgments_map(query: dict[str, Any]) -> dict[str, int]:
    return {item["doc_id"]: int(item["grade"]) for item in query["judgments"]}


def recall_at_k(ranked_ids: list[str], judgments: dict[str, int], k: int) -> float:
    relevant = {doc_id for doc_id, grade in judgments.items() if grade > 0}
    if not relevant:
        return 0.0
    top = set(ranked_ids[:k])
    return len(top & relevant) / len(relevant)


def _gain(grade: int, gain_mode: str) -> float:
    if gain_mode == "linear":
        return float(grade)
    return float((2 ** grade) - 1)


def ndcg_at_k(
    ranked_ids: list[str],
    judgments: dict[str, int],
    k: int,
    *,
    gain_mode: str = "exponential",
) -> float:
    if gain_mode not in VALID_GAINS:
        raise ValueError(f"unsupported gain mode {gain_mode!r}")
    # Deduplicate while preserving the first occurrence.
    seen: set[str] = set()
    ranked: list[str] = []
    for doc_id in ranked_ids:
        if doc_id in seen:
            continue
        seen.add(doc_id)
        ranked.append(doc_id)
    dcg = 0.0
    for position, doc_id in enumerate(ranked[:k], start=1):
        grade = judgments.get(doc_id, 0)
        if grade > 0:
            dcg += _gain(grade, gain_mode) / math.log2(position + 1)
    ideal_grades = sorted(
        (grade for grade in judgments.values() if grade > 0), reverse=True
    )[:k]
    idcg = sum(
        _gain(grade, gain_mode) / math.log2(position + 1)
        for position, grade in enumerate(ideal_grades, start=1)
    )
    if idcg <= 0:
        return 0.0
    return dcg / idcg


def evaluate_system(
    dataset: dict[str, Any], rankings: dict[str, Any]
) -> dict[str, Any]:
    validate_quality_dataset(dataset)
    validate_rankings(rankings, dataset)
    k = int(dataset.get("k", 10))
    gain_mode = dataset.get("gain", "exponential")
    ranking_map = {entry["query_id"]: entry["results"] for entry in rankings["rankings"]}
    per_query: list[dict[str, Any]] = []
    for query in dataset["queries"]:
        query_id = query["query_id"]
        judgments = _judgments_map(query)
        results = ranking_map[query_id]
        per_query.append(
            {
                "query_id": query_id,
                "recall@10": recall_at_k(results, judgments, k),
                "ndcg@10": ndcg_at_k(results, judgments, k, gain_mode=gain_mode),
                "result_count": len(results),
            }
        )
    return {
        "dataset_id": dataset["dataset_id"],
        "system": rankings["system"],
        "k": k,
        "gain": gain_mode,
        "queries": len(per_query),
        "mean_recall@10": statistics.fmean(
            item["recall@10"] for item in per_query
        ),
        "mean_ndcg@10": statistics.fmean(item["ndcg@10"] for item in per_query),
        "per_query": per_query,
    }


def compare_systems(
    dataset: dict[str, Any],
    baseline_rankings: dict[str, Any],
    candidate_rankings: dict[str, Any],
    stats_config: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compare candidate against baseline with configurable non-inferiority test.

    If alpha, non_inferiority_margin, or method is missing/null the result is
    ``pending_confirmation``.  No default statistical threshold is invented.
    """

    validate_quality_dataset(dataset)
    baseline = evaluate_system(dataset, baseline_rankings)
    candidate = evaluate_system(dataset, candidate_rankings)
    config = dict(stats_config or {})
    required = ("alpha", "non_inferiority_margin", "method")
    missing = [key for key in required if config.get(key) is None]
    base_map = {item["query_id"]: item for item in baseline["per_query"]}
    cand_map = {item["query_id"]: item for item in candidate["per_query"]}
    diffs: dict[str, list[float]] = {}
    for query in dataset["queries"]:
        query_id = query["query_id"]
        diffs.setdefault("recall@10", []).append(
            cand_map[query_id]["recall@10"] - base_map[query_id]["recall@10"]
        )
        diffs.setdefault("ndcg@10", []).append(
            cand_map[query_id]["ndcg@10"] - base_map[query_id]["ndcg@10"]
        )
    point_estimates = {
        "baseline": {
            "mean_recall@10": baseline["mean_recall@10"],
            "mean_ndcg@10": baseline["mean_ndcg@10"],
        },
        "candidate": {
            "mean_recall@10": candidate["mean_recall@10"],
            "mean_ndcg@10": candidate["mean_ndcg@10"],
        },
        "mean_diff": {
            metric: statistics.fmean(values) for metric, values in diffs.items()
        },
        "per_query_diff": {
            "recall@10": diffs["recall@10"],
            "ndcg@10": diffs["ndcg@10"],
        },
    }
    result: dict[str, Any] = {
        "format_version": "kemo-bench-quality-comparison-v1",
        "dataset_id": dataset["dataset_id"],
        "baseline": baseline,
        "candidate": candidate,
        "statistics_config": config,
        "point_estimates": point_estimates,
        "status": None,
    }
    if missing:
        result["status"] = "pending_confirmation"
        result["missing_parameters"] = missing
        result["decision"] = None
        result["note"] = (
            "alpha, non_inferiority_margin and method are not configured; "
            "no significance or non-inferiority claim is made"
        )
        return result
    alpha = float(config["alpha"])
    margin = float(config["non_inferiority_margin"])
    method = str(config["method"])
    if not 0.0 < alpha < 1.0:
        raise ValueError("alpha must be in (0, 1)")
    if margin < 0.0:
        raise ValueError("non_inferiority_margin must be >= 0")
    if method not in VALID_METHODS:
        raise ValueError(f"unsupported statistical method {method!r}")
    bootstrap_samples = int(config.get("bootstrap_samples", 2000))
    if bootstrap_samples < 100:
        raise ValueError("bootstrap_samples must be >= 100")
    seed = int(config.get("seed", 20261225))
    metrics = list(config.get("metrics", ["recall@10", "ndcg@10"]))
    for metric in metrics:
        if metric not in diffs:
            raise ValueError(f"unsupported metric {metric!r}")
    n_queries = len(dataset["queries"])
    rng = random.Random(seed)
    bootstrap_means: dict[str, list[float]] = {metric: [] for metric in metrics}
    for _ in range(bootstrap_samples):
        indices = [rng.randrange(n_queries) for _ in range(n_queries)]
        for metric in metrics:
            values = diffs[metric]
            bootstrap_means[metric].append(
                sum(values[index] for index in indices) / n_queries
            )
    metric_results: dict[str, Any] = {}
    all_non_inferior = True
    for metric in metrics:
        values = bootstrap_means[metric]
        lower = percentile(values, 100.0 * alpha / 2.0)
        upper = percentile(values, 100.0 * (1.0 - alpha / 2.0))
        non_inferior = bool(lower is not None and lower > -margin)
        all_non_inferior = all_non_inferior and non_inferior
        metric_results[metric] = {
            "mean_diff": point_estimates["mean_diff"][metric],
            "ci_lower": lower,
            "ci_upper": upper,
            "alpha": alpha,
            "non_inferiority_margin": margin,
            "non_inferior": non_inferior,
            "method": method,
            "bootstrap_samples": bootstrap_samples,
            "seed": seed,
        }
    result["status"] = "pass" if all_non_inferior else "fail"
    result["decision"] = {
        "non_inferior": all_non_inferior,
        "metrics": metric_results,
        "rule": "lower bound of paired bootstrap CI for (candidate - baseline) > -margin",
        "limitations": (
            "bootstrap over a small query set is coarse; query independence and "
            "labeled corpus representativeness must be confirmed by the main agent"
        ),
    }
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Quality metric smoke evaluator")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--stats-config", default=None)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args(argv)
    dataset = validate_quality_dataset(load_json(Path(args.dataset)))
    baseline = load_json(Path(args.baseline))
    candidate = load_json(Path(args.candidate))
    stats_config = load_json(Path(args.stats_config)) if args.stats_config else None
    comparison = compare_systems(dataset, baseline, candidate, stats_config)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    raw = {
        "dataset": dataset,
        "baseline": baseline,
        "candidate": candidate,
        "stats_config": stats_config,
        "comparison": comparison,
    }
    (output_dir / "quality_raw.json").write_text(
        json.dumps(raw, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    summary = {
        "format_version": "kemo-bench-quality-summary-v1",
        "dataset_id": dataset["dataset_id"],
        "description": dataset.get("description"),
        "status": comparison["status"],
        "missing_parameters": comparison.get("missing_parameters", []),
        "point_estimates": comparison["point_estimates"],
        "decision": comparison["decision"],
        "note": (
            "Metric-calculation fixture only; not a real retrieval-quality result. "
            "Random-vector performance is never used as recall evidence."
        ),
        "raw_path": str(output_dir / "quality_raw.json"),
    }
    (output_dir / "quality_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
