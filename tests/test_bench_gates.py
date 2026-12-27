from __future__ import annotations

import copy

from benchmarks.gates import evaluate_gates
from benchmarks.stages import STAGES, get_stage


def _summary(stage_name: str = "full"):
    stage = get_stage(stage_name)
    return {
        "status": "completed",
        "latency": {
            "node_exact_name": {
                "warm": {"1": {"samples": 30, "p95_ms": 10.0}},
            },
            "edge_local_out": {
                "warm": {"1": {"samples": 30, "p95_ms": 120.0}},
            },
            "edge_local_in": {
                "warm": {"1": {"samples": 30, "p95_ms": 90.0}},
            },
            "chunk_identifier": {
                "warm": {"1": {"samples": 30, "p95_ms": 20.0}},
            },
            "chunk_identifier_prefix": {
                "warm": {"1": {"samples": 30, "p95_ms": 30.0}},
            },
            "cache_version_check": {
                "warm": {"1": {"samples": 30, "p95_ms": 2.0}},
            },
        },
        "query_plans": {
            "node_exact_name": {"index_names": ["idx_nodes_order"]},
        },
        "workloads": {
            "single_document_update": {
                "other_body_reads": 0,
                "target_body_reads": 1,
            },
            "single_vector_update": {
                "points_upserted": 1,
                "collection_creates": 0,
                "full_index_rewritten": False,
                "top_is_updated_vector": True,
                "outbox_delivered": True,
                "points_before": 100,
                "points_after": 100,
            },
            "traversal": {
                "budget_violations": [],
                "hub": {
                    "visited_nodes": 6,
                    "visited_edges": 5,
                    "visited_paths": 5,
                    "truncated": True,
                    "truncation_reason": "per_node_expansion_budget",
                    "budgets": {
                        "node_budget": 12,
                        "edge_budget": 20,
                        "path_budget": 5,
                    },
                },
            },
            "deletion": {
                "delete_leak_count": 0,
                "pg_remaining": {"chunks": 0},
                "qdrant_remaining": 0,
                "leaked_vector_ids": [],
            },
            "fault_injection": {
                "committed_data_lost": 0,
                "all_scenarios_recovered": True,
            },
        },
    }


def test_full_scale_gate_evaluation_passes_and_marks_pending():
    summary = _summary("full")
    result = evaluate_gates(summary, STAGES["full"])
    gates = {gate["id"]: gate for gate in result["gates"]}
    assert gates["doc_update_single_file"]["status"] == "pass"
    assert gates["node_exact_name_p95"]["status"] == "pass"
    assert gates["edge_local_query_p95"]["status"] == "pass"
    assert gates["chunk_identifier_p95"]["status"] == "pass"
    assert gates["cache_version_p95"]["status"] == "pass"
    assert gates["single_vector_update"]["status"] == "harness_pass_app_not_verified"
    assert gates["supernode_traversal"]["status"] == "harness_pass_app_not_verified"
    assert gates["delete_leak"]["status"] == "pass"
    assert gates["committed_data_power_loss"]["status"] == "simulated_pass"
    assert gates["retrieval_quality"]["status"] == "pending_confirmation"
    assert gates["frontend_first_screen"]["status"] == "not_run"
    assert gates["soak_72h"]["status"] == "not_run"


def test_gate_failures_are_detected():
    summary = _summary("full")
    summary["latency"]["node_exact_name"]["warm"]["1"]["p95_ms"] = 51.0
    summary["latency"]["edge_local_out"]["warm"]["1"]["p95_ms"] = 201.0
    summary["latency"]["cache_version_check"]["warm"]["1"]["p95_ms"] = 11.0
    summary["workloads"]["single_document_update"]["other_body_reads"] = 1
    summary["workloads"]["deletion"]["delete_leak_count"] = 1
    summary["workloads"]["fault_injection"]["committed_data_lost"] = 1
    summary["workloads"]["single_vector_update"]["points_upserted"] = 100
    result = evaluate_gates(summary, STAGES["full"])
    gates = {gate["id"]: gate for gate in result["gates"]}
    assert gates["node_exact_name_p95"]["status"] == "fail"
    assert gates["edge_local_query_p95"]["status"] == "fail"
    assert gates["cache_version_p95"]["status"] == "fail"
    assert gates["doc_update_single_file"]["status"] == "fail"
    assert gates["delete_leak"]["status"] == "fail"
    assert gates["committed_data_power_loss"]["status"] == "fail"
    assert gates["single_vector_update"]["status"] == "fail"


def test_small_stage_is_insufficient_scale_not_false_pass():
    summary = _summary("small")
    result = evaluate_gates(summary, STAGES["small"])
    gates = {gate["id"]: gate for gate in result["gates"]}
    for gate_id in (
        "doc_update_single_file",
        "node_exact_name_p95",
        "edge_local_query_p95",
        "chunk_identifier_p95",
        "cache_version_p95",
    ):
        assert gates[gate_id]["status"] == "insufficient_scale"
    # Harness-level algorithmic checks can still pass at small scale.
    assert gates["single_vector_update"]["status"] == "harness_pass_app_not_verified"
    assert gates["delete_leak"]["status"] == "pass"


def test_dry_run_marks_all_gates_not_run():
    result = evaluate_gates(
        {"status": "not_run"}, STAGES["full"], dry_run=True
    )
    assert result["dry_run"] is True
    assert all(gate["status"] == "not_run" for gate in result["gates"])
    assert result["status_counts"]["not_run"] == len(result["gates"])
