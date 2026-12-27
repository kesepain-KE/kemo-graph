"""Acceptance gate evaluation over raw stage results.

Statuses are deliberately explicit:
- ``pass`` / ``fail``: measured at the required scale and threshold.
- ``insufficient_scale``: measured at a smaller stage; informational only.
- ``harness_pass_app_not_verified``: harness-level counter/budget check passed;
  application integration was not exercised.
- ``simulated_pass``: fault injection passed, but it is not a real power cut.
- ``pending_confirmation`` / ``not_run``: no claim is made.
"""

from __future__ import annotations

from typing import Any

from .stages import StageConfig


def _p95(
    summary: dict[str, Any],
    workload: str,
    condition: str = "warm",
    concurrency: str = "1",
) -> float | None:
    latency = summary.get("latency", {})
    entry = latency.get(workload, {}).get(condition, {}).get(concurrency, {})
    value = entry.get("p95_ms")
    return float(value) if value is not None else None


def _max_p95(summary: dict[str, Any], workloads: list[str]) -> float | None:
    values = [value for value in (_p95(summary, name) for name in workloads) if value is not None]
    return max(values) if values else None


def _gate(
    gate_id: str,
    target: str,
    threshold: str,
    required_scale: str,
    measured: Any,
    status: str,
    detail: str,
) -> dict[str, Any]:
    return {
        "id": gate_id,
        "target": target,
        "threshold": threshold,
        "required_scale": required_scale,
        "measured": measured,
        "status": status,
        "detail": detail,
    }


def evaluate_gates(
    summary: dict[str, Any],
    stage: StageConfig,
    *,
    dry_run: bool = False,
    quality_status: str | None = None,
) -> dict[str, Any]:
    if dry_run or summary.get("status") == "not_run":
        gates = [
            _gate(
                gate_id,
                target,
                threshold,
                required_scale,
                None,
                "not_run",
                "stage not run (dry-run/capacity estimate only)",
            )
            for gate_id, target, threshold, required_scale in (
                ("doc_update_single_file", "100k/200k document single-file update", "other body reads == 0", "full"),
                ("node_exact_name_p95", "200k nodes exact name search", "P95 <= 50 ms", "large/full"),
                ("edge_local_query_p95", "1M relations local query", "P95 <= 200 ms", "large/full"),
                ("chunk_identifier_p95", "500k chunks identifier search", "P95 <= 100 ms", "large/full"),
                ("cache_version_p95", "cache version check", "P95 <= 10 ms", "full"),
                ("single_vector_update", "single-document vector update", "no full main-index rewrite", "any harness stage + app integration"),
                ("supernode_traversal", "supernode traversal", "strict node/edge/path budgets", "harness reference + app integration"),
                ("frontend_first_screen", "frontend first screen", "no full graph download", "real browser capture"),
                ("delete_leak", "post-delete retrieval leak", "0", "live PG/Qdrant"),
                ("committed_data_power_loss", "committed data after power loss", "0 lost", "simulated fault + real crash test"),
                ("retrieval_quality", "Recall@10 / NDCG@10", "no significant regression", "labeled corpus + confirmed statistics"),
                ("soak_72h", "72-hour continuous run", "no sustained memory growth", "72h managed job"),
            )
        ]
        return {"gates": gates, "status_counts": {"not_run": len(gates)}, "dry_run": True}

    workloads = summary.get("workloads", {})
    counts = stage
    gates: list[dict[str, Any]] = []

    # 1) Document single-file update: no other body reads.
    doc_result = workloads.get("single_document_update") or {}
    measured_doc = {
        "other_body_reads": doc_result.get("other_body_reads"),
        "target_body_reads": doc_result.get("target_body_reads"),
        "stage_docs": stage.docs,
    }
    if stage.docs >= 200_000 and doc_result:
        status = "pass" if doc_result.get("other_body_reads") == 0 else "fail"
        detail = "measured at required document scale"
    elif doc_result:
        status = "insufficient_scale"
        detail = (
            f"harness body-read instrumentation ran at {stage.name} ({stage.docs} docs); "
            "full 100k/200k-document gate not run"
        )
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "doc_update_single_file",
            "100k/200k document single-file update",
            "other body reads == 0",
            "full",
            measured_doc,
            status,
            detail,
        )
    )

    # 2) Node exact name P95.
    measured_node = {
        "p95_ms": _p95(summary, "node_exact_name"),
        "stage_nodes": stage.nodes,
        "warm_plan_indexes": (summary.get("query_plans", {}).get("node_exact_name") or {}).get(
            "index_names"
        ),
    }
    if stage.nodes >= 200_000:
        value = measured_node["p95_ms"]
        status = "not_run" if value is None else ("pass" if value <= 50.0 else "fail")
        detail = "measured at >= 200k nodes" if value is not None else "no measurement"
    elif measured_node["p95_ms"] is not None:
        status = "insufficient_scale"
        detail = f"measured at {stage.name} ({stage.nodes} nodes); 200k-node gate not run"
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "node_exact_name_p95",
            "200k nodes exact name search",
            "P95 <= 50 ms",
            "large/full",
            measured_node,
            status,
            detail,
        )
    )

    # 3) Edge local query P95.
    measured_edge = {
        "p95_ms": _max_p95(summary, ["edge_local_out", "edge_local_in"]),
        "p95_out_ms": _p95(summary, "edge_local_out"),
        "p95_in_ms": _p95(summary, "edge_local_in"),
        "stage_edges": stage.edges,
    }
    if stage.edges >= 1_000_000:
        value = measured_edge["p95_ms"]
        status = "not_run" if value is None else ("pass" if value <= 200.0 else "fail")
        detail = "measured at >= 1M edges" if value is not None else "no measurement"
    elif measured_edge["p95_ms"] is not None:
        status = "insufficient_scale"
        detail = f"measured at {stage.name} ({stage.edges} edges); 1M-edge gate not run"
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "edge_local_query_p95",
            "1M relations local query",
            "P95 <= 200 ms",
            "large/full",
            measured_edge,
            status,
            detail,
        )
    )

    # 4) Chunk identifier P95.
    measured_chunk = {
        "p95_ms": _max_p95(summary, ["chunk_identifier", "chunk_identifier_prefix"]),
        "p95_exact_ms": _p95(summary, "chunk_identifier"),
        "p95_prefix_ms": _p95(summary, "chunk_identifier_prefix"),
        "stage_chunks": stage.chunks,
    }
    if stage.chunks >= 500_000:
        value = measured_chunk["p95_ms"]
        status = "not_run" if value is None else ("pass" if value <= 100.0 else "fail")
        detail = "measured at >= 500k chunks" if value is not None else "no measurement"
    elif measured_chunk["p95_ms"] is not None:
        status = "insufficient_scale"
        detail = f"measured at {stage.name} ({stage.chunks} chunks); 500k-chunk gate not run"
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "chunk_identifier_p95",
            "500k chunks identifier search",
            "P95 <= 100 ms",
            "large/full",
            measured_chunk,
            status,
            detail,
        )
    )

    # 5) Cache version check P95.
    measured_cache = {
        "p95_ms": _p95(summary, "cache_version_check"),
        "stage": stage.name,
    }
    if stage.name == "full":
        value = measured_cache["p95_ms"]
        status = "not_run" if value is None else ("pass" if value <= 10.0 else "fail")
        detail = "measured at full stage" if value is not None else "no measurement"
    elif measured_cache["p95_ms"] is not None:
        status = "insufficient_scale"
        detail = f"measured at {stage.name}; full-stage gate not run"
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "cache_version_p95",
            "cache version check",
            "P95 <= 10 ms",
            "full",
            measured_cache,
            status,
            detail,
        )
    )

    # 6) Single vector update does not rewrite full index (harness-level).
    vec_update = workloads.get("single_vector_update") or {}
    if vec_update:
        ok = bool(
            vec_update.get("points_upserted") == 1
            and vec_update.get("collection_creates") == 0
            and vec_update.get("full_index_rewritten") is False
            and vec_update.get("top_is_updated_vector") is True
            and vec_update.get("outbox_delivered") is True
            and vec_update.get("points_before") == vec_update.get("points_after")
        )
        status = "harness_pass_app_not_verified" if ok else "fail"
        detail = (
            "Qdrant upserted exactly one point and did not recreate/rewrite the collection; "
            "application integration remains to be verified"
            if ok
            else "single-vector update counters failed"
        )
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "single_vector_update",
            "single-document vector update",
            "no full main-index rewrite",
            "any harness stage + app integration",
            {
                key: vec_update.get(key)
                for key in (
                    "points_upserted",
                    "collection_creates",
                    "full_index_rewritten",
                    "top_is_updated_vector",
                    "outbox_delivered",
                )
            },
            status,
            detail,
        )
    )

    # 7) Supernode traversal budget (harness reference).
    traversal = workloads.get("traversal") or {}
    if traversal:
        hub = traversal.get("hub", {})
        budgets = hub.get("budgets", {})
        ok = bool(
            traversal.get("budget_violations") == []
            and hub.get("truncated") is True
            and hub.get("truncation_reason") is not None
            and hub.get("visited_nodes", 10**9) <= budgets.get("node_budget", -1)
            and hub.get("visited_edges", 10**9) <= budgets.get("edge_budget", -1)
            and hub.get("visited_paths", 10**9) <= budgets.get("path_budget", -1)
        )
        status = "harness_pass_app_not_verified" if ok else "fail"
        detail = (
            "reference traversal obeyed node/edge/path budgets on the supernode; "
            "application traversal integration remains to be verified"
            if ok
            else "traversal budget assertion failed"
        )
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "supernode_traversal",
            "supernode traversal",
            "strict node/edge/path budgets",
            "harness reference + app integration",
            {
                "budget_violations": traversal.get("budget_violations"),
                "hub_visited": {
                    key: (traversal.get("hub") or {}).get(key)
                    for key in ("visited_nodes", "visited_edges", "visited_paths", "truncated", "truncation_reason")
                },
            },
            status,
            detail,
        )
    )

    # 8) Frontend first screen: real capture not run in this task.
    gates.append(
        _gate(
            "frontend_first_screen",
            "frontend first screen",
            "no full graph download",
            "real browser capture",
            {"real_capture": False, "analyzer_fixture": "separate validation"},
            "not_run",
            "no real browser/network capture of the Web entry was performed; "
            "only the capture analyzer fixture was validated",
        )
    )

    # 9) Deletion leak.
    deletion = workloads.get("deletion") or {}
    if deletion:
        leak = deletion.get("delete_leak_count")
        status = "pass" if leak == 0 else "fail"
        detail = (
            f"zero PG/Qdrant/cache leak at {stage.name}; full-stage deletion still not run"
            if leak == 0
            else "deleted IDs leaked into PG/Qdrant/cache"
        )
    else:
        status = "not_run"
        detail = "no measurement"
    gates.append(
        _gate(
            "delete_leak",
            "post-delete retrieval leak",
            "0",
            "live PG/Qdrant",
            {
                "delete_leak_count": deletion.get("delete_leak_count"),
                "pg_remaining": deletion.get("pg_remaining"),
                "qdrant_remaining": deletion.get("qdrant_remaining"),
                "leaked_vector_ids": deletion.get("leaked_vector_ids"),
            },
            status,
            detail,
        )
    )

    # 10) Committed data loss under simulated faults.
    fault = workloads.get("fault_injection") or {}
    if fault:
        ok = bool(
            fault.get("committed_data_lost") == 0
            and fault.get("all_scenarios_recovered") is True
        )
        status = "simulated_pass" if ok else "fail"
        detail = (
            "simulated DB-commit/index-failure and child-process interruption both "
            "recovered with 0 committed rows lost; real power cut/container crash not performed"
            if ok
            else "fault injection scenario failed"
        )
    else:
        status = "not_run"
        detail = "no fault injection measurement"
    gates.append(
        _gate(
            "committed_data_power_loss",
            "committed data after power loss",
            "0 lost",
            "simulated fault + real crash test",
            {
                "committed_data_lost": fault.get("committed_data_lost"),
                "all_scenarios_recovered": fault.get("all_scenarios_recovered"),
            },
            status,
            detail,
        )
    )

    # 11) Retrieval quality.
    q_status = quality_status or "pending_confirmation"
    gates.append(
        _gate(
            "retrieval_quality",
            "Recall@10 / NDCG@10",
            "no significant regression",
            "labeled corpus + confirmed statistics",
            {
                "quality_status": q_status,
                "fixture_only": True,
            },
            "pending_confirmation" if q_status == "pending_confirmation" else q_status,
            "no real labeled retrieval corpus; alpha/non-inferiority margin/method "
            "must be confirmed; random vectors are not used as recall evidence",
        )
    )

    # 12) 72h soak.
    gates.append(
        _gate(
            "soak_72h",
            "72-hour continuous run",
            "no sustained memory growth",
            "72h managed job",
            {"soak_72h_status": "not_run"},
            "not_run",
            "72h soak was not started; sampler/template and short smoke only",
        )
    )

    counts: dict[str, int] = {}
    for gate in gates:
        counts[gate["status"]] = counts.get(gate["status"], 0) + 1
    return {"gates": gates, "status_counts": counts, "dry_run": False}
