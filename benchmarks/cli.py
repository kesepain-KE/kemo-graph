"""Command line entry point for staged kemo-graph 3.0.0 Heavy benchmarks."""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from . import DEFAULT_PG_DSN, DEFAULT_QDRANT_URL, HARNESS_VERSION
from .env import REPO_ROOT, collect_environment, merge_live_service_versions
from .fault_injection import run_fault_injection
from .gates import evaluate_gates
from .generator import (
    dataset_fingerprint,
    num_batches,
)
from .manifest import (
    BenchError,
    InjectedFailure,
    RunContext,
    RunExistsError,
    ConfigMismatchError,
    write_json_atomic,
)
from .metrics import LatencyRecorder, QueueDepth
from .preflight import DEFAULT_CAPACITY_CONFIG, run_preflight, write_preflight
from .qdrant_store import QdrantBenchClient
from .resources import ConnectionTracker, ResourceSampler
from .schema_pg import validate_pg_dsn, validate_schema_name
from .stages import STAGE_ORDER, get_stage
from .workloads import (
    PgFactory,
    analyze_and_set_revision,
    current_counts,
    index_status,
    initialize_live,
    insert_chunks_batch,
    insert_edges_batch,
    insert_nodes_batch,
    insert_sources_batch,
    insert_vectors_batch,
    make_resource_names,
    replay_outbox_to_qdrant,
    run_deletion_leak_workload,
    run_pg_query_workloads,
    run_traversal_workload,
    run_vector_workloads,
    single_document_update,
    single_vector_update,
)


class PreflightFailure(BenchError):
    exit_code = 2


class LiveSetupError(BenchError):
    exit_code = 2


def default_output_root() -> Path:
    return REPO_ROOT / ".agent" / "results"


def _load_capacity_config(path: str | None) -> dict[str, Any]:
    if not path:
        return dict(DEFAULT_CAPACITY_CONFIG)
    with Path(path).open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    if not isinstance(value, dict):
        raise BenchError("capacity config must be a JSON object")
    merged = dict(DEFAULT_CAPACITY_CONFIG)
    merged.update(value)
    return merged


def _build_dry_run_summary(
    *,
    stage: Any,
    seed: int,
    preflight: dict[str, Any],
    environment: dict[str, Any],
    note: str,
) -> dict[str, Any]:
    fingerprint = dataset_fingerprint(stage, seed)
    summary: dict[str, Any] = {
        "format_version": "kemo-bench-summary-v1",
        "harness_version": HARNESS_VERSION,
        "stage": stage.name,
        "seed": seed,
        "status": "not_run",
        "dry_run": True,
        "note": note,
        "counts": {
            "expected": fingerprint["counts"],
            "actual": None,
        },
        "preflight": preflight,
        "environment": environment,
        "dataset_manifest": fingerprint,
        "latency": {},
        "workloads": {},
        "query_plans": {},
        "index_status": None,
        "resources": None,
    }
    summary["gates"] = evaluate_gates(summary, stage, dry_run=True)
    return summary


def _run_batch_phase(
    ctx: RunContext,
    phase: str,
    *,
    batch_count: int,
    handler: Any,
    queue_depth: QueueDepth,
    fail_phase: str | None,
    fail_after_chunks: int | None,
) -> None:
    if ctx.phase_status(phase) == "completed":
        ctx.event("phase_skipped_resumed", phase=phase)
        return
    ctx.set_phase(phase, "in_progress")
    completed = ctx.completed_chunks(phase)
    skipped = 0
    new_done = 0
    for batch_index in range(batch_count):
        if batch_index in completed:
            skipped += 1
            continue
        queue_depth.set(max(0, batch_count - batch_index - 1))
        details = handler(batch_index)
        ctx.checkpoint(phase, batch_index, **details)
        new_done += 1
        if (
            fail_phase == phase
            and fail_after_chunks is not None
            and new_done >= int(fail_after_chunks)
        ):
            queue_depth.set(0)
            raise InjectedFailure(
                f"injected failure after {new_done} new chunk(s) in phase {phase}"
            )
    queue_depth.set(0)
    ctx.set_phase(
        phase,
        "completed",
        batches=batch_count,
        skipped_on_resume=skipped,
        new_batches=new_done,
    )


def _write_json(path: Path, value: Any) -> None:
    write_json_atomic(path, value)


def _run_stage(args: argparse.Namespace) -> int:
    stage = get_stage(args.stage)
    seed = int(args.seed)
    capacity_config = _load_capacity_config(args.capacity_config)
    run_id = args.run_id or time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    if args.run_dir:
        run_dir = Path(args.run_dir).resolve()
    else:
        run_dir = (Path(args.output_root).resolve() / stage.name / run_id)

    ctx = RunContext(
        run_dir,
        stage,
        seed,
        resume=args.resume,
        run_id=run_id,
        capacity_config=capacity_config,
    )
    if ctx.is_completed:
        print(
            json.dumps(
                {
                    "status": "already_completed",
                    "run_dir": str(ctx.run_dir),
                    "summary": str(ctx.summary_path),
                },
                ensure_ascii=False,
            )
        )
        return 0

    preflight = run_preflight(
        stage,
        ctx.run_dir,
        min_free_disk_gb=args.min_free_disk_gb,
        min_free_memory_gb=args.min_free_memory_gb,
        capacity_config=capacity_config,
    )
    attempt = int(ctx.state.get("attempts", 1))
    write_preflight(ctx.run_dir / f"preflight-attempt-{attempt}.json", preflight)
    write_preflight(ctx.run_dir / "preflight.json", preflight)
    ctx.event(
        "preflight",
        feasible=preflight["feasible"],
        reasons=preflight["reasons"],
        warnings=preflight["warnings"],
    )

    environment = collect_environment(
        pg_dsn=args.pg_dsn,
        qdrant_url=args.qdrant_url,
    )
    environment["stage"] = stage.as_dict()
    environment["seed"] = seed

    if args.dry_run:
        summary = _build_dry_run_summary(
            stage=stage,
            seed=seed,
            preflight=preflight,
            environment=environment,
            note="dry-run / capacity estimate only; no data was generated or service modified",
        )
        _write_json(ctx.manifest_path, summary["dataset_manifest"])
        _write_json(ctx.summary_path, summary)
        ctx.update_state(
            status="not_run",
            schema=None,
            collection=None,
            dry_run=True,
            counts={"expected": summary["counts"]["expected"], "actual": None},
        )
        ctx.event("dry_run_completed", feasible=preflight["feasible"])
        print(
            json.dumps(
                {
                    "status": "not_run",
                    "dry_run": True,
                    "stage": stage.name,
                    "feasible": preflight["feasible"],
                    "reasons": preflight["reasons"],
                    "warnings": preflight["warnings"],
                    "run_dir": str(ctx.run_dir),
                    "summary": str(ctx.summary_path),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if preflight["feasible"] or not args.strict_preflight else 2

    if args.preflight_only:
        ctx.update_state(status="preflight_only")
        print(
            json.dumps(
                {
                    "status": "preflight_only",
                    "feasible": preflight["feasible"],
                    "reasons": preflight["reasons"],
                    "run_dir": str(ctx.run_dir),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if preflight["feasible"] else 2

    if stage.heavy_stage and not args.allow_heavy_stage:
        error = BenchError(
            f"refusing to generate heavy stage {stage.name!r} without --allow-heavy-stage; "
            "use --dry-run for capacity estimation"
        )
        ctx.record_error("guard", error)
        print(str(error), file=sys.stderr)
        return 1

    if not preflight["feasible"]:
        error = PreflightFailure("; ".join(preflight["reasons"]) or "preflight failed")
        ctx.record_error("preflight", error)
        print(f"preflight failed: {error}", file=sys.stderr)
        return 2

    # Validate live dependencies/targets before writing data.
    try:
        validate_pg_dsn(args.pg_dsn)
        schema, collection = (
            (ctx.state.get("schema"), ctx.state.get("collection"))
            if ctx.state.get("schema") and ctx.state.get("collection")
            else make_resource_names(stage.name, run_id)
        )
        validate_schema_name(schema)
        ctx.update_state(schema=schema, collection=collection)
    except Exception as exc:
        ctx.record_error("live_setup", exc)
        print(f"live setup failed: {exc}", file=sys.stderr)
        return 2

    tracker = ConnectionTracker()
    queue_depth = QueueDepth()
    recorder = LatencyRecorder(ctx.raw_dir / "latencies.jsonl")
    sampler = ResourceSampler(
        ctx.raw_dir / "resources.jsonl",
        ctx.run_dir,
        interval_seconds=args.sample_interval,
        output_dir_interval_seconds=args.output_dir_sample_interval,
        connection_tracker=tracker,
        queue_provider=queue_depth.get,
    )
    factory: PgFactory | None = None
    client: QdrantBenchClient | None = None
    phase = "init"
    sampler_started = False
    try:
        sampler.start()
        sampler_started = True
        factory = PgFactory(args.pg_dsn, schema, tracker, app_name="kemo-bench")
        with QdrantBenchClient(args.qdrant_url, collection) as probe_client:
            probe_client.health()
        client = QdrantBenchClient(args.qdrant_url, collection)

        # Schema/collection creation is idempotent and tracked as a phase.
        if ctx.phase_status("schema") != "completed":
            phase = "schema"
            ctx.set_phase(phase, "in_progress")
            init = initialize_live(
                pg_dsn=args.pg_dsn,
                qdrant_url=args.qdrant_url,
                stage=stage,
                schema=schema,
                collection=collection,
                tracker=tracker,
                memory_mode=stage.memory_mode,
            )
            _write_json(ctx.raw_dir / "live_init.json", init)
            environment = merge_live_service_versions(
                environment,
                pg_version=init["postgres"]["version"],
                pg_database=init["postgres"]["database"],
                pg_user=init["postgres"]["user"],
                qdrant_version=init["qdrant"]["version"],
                qdrant_commit=init["qdrant"]["commit"],
            )
            _write_json(ctx.raw_dir / "environment.json", environment)
            ctx.set_phase(phase, "completed", schema=schema, collection=collection)
        else:
            ctx.event("phase_skipped_resumed", phase="schema")
            # Still capture live environment on resume.
            with factory.connection() as conn:
                from .schema_pg import validate_pg_target

                target = validate_pg_target(conn)
            with QdrantBenchClient(args.qdrant_url, collection) as c:
                health = c.health()
            environment = merge_live_service_versions(
                environment,
                pg_version=target["version"],
                pg_database=target["database"],
                pg_user=target["user"],
                qdrant_version=health.get("version"),
                qdrant_commit=health.get("commit"),
            )
            _write_json(ctx.raw_dir / "environment.json", environment)

        fail_phase = args.fail_phase
        fail_after = args.fail_after_chunks

        phase = "sources"
        _run_batch_phase(
            ctx,
            phase,
            batch_count=num_batches(stage.docs, stage.batch_size),
            handler=lambda index: insert_sources_batch(
                factory, stage, seed, index, ctx.bodies_dir
            ),
            queue_depth=queue_depth,
            fail_phase=fail_phase,
            fail_after_chunks=fail_after,
        )
        phase = "chunks"
        _run_batch_phase(
            ctx,
            phase,
            batch_count=num_batches(stage.chunks, stage.batch_size),
            handler=lambda index: insert_chunks_batch(factory, stage, seed, index),
            queue_depth=queue_depth,
            fail_phase=fail_phase,
            fail_after_chunks=fail_after,
        )
        phase = "nodes"
        _run_batch_phase(
            ctx,
            phase,
            batch_count=num_batches(stage.nodes, stage.batch_size),
            handler=lambda index: insert_nodes_batch(factory, stage, seed, index),
            queue_depth=queue_depth,
            fail_phase=fail_phase,
            fail_after_chunks=fail_after,
        )
        phase = "edges"
        _run_batch_phase(
            ctx,
            phase,
            batch_count=num_batches(stage.edges, stage.batch_size),
            handler=lambda index: insert_edges_batch(factory, stage, seed, index),
            queue_depth=queue_depth,
            fail_phase=fail_phase,
            fail_after_chunks=fail_after,
        )
        phase = "vectors_pg"
        _run_batch_phase(
            ctx,
            phase,
            batch_count=num_batches(stage.vectors, stage.vector_batch_size),
            handler=lambda index: insert_vectors_batch(factory, stage, seed, index),
            queue_depth=queue_depth,
            fail_phase=fail_phase,
            fail_after_chunks=fail_after,
        )
        phase = "vectors_qdrant"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            queue_depth.set(1)
            replay = replay_outbox_to_qdrant(
                factory, client, batch_size=stage.vector_batch_size
            )
            queue_depth.set(0)
            _write_json(ctx.raw_dir / "vectors_qdrant.json", replay)
            if replay.get("pending_remaining"):
                raise RuntimeError(f"pending vector outbox rows remain: {replay}")
            ctx.set_phase(phase, "completed", **replay)

        phase = "analyze"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            expected = {
                "sources": stage.docs,
                "chunks": stage.chunks,
                "nodes": stage.nodes,
                "edges": stage.edges,
                "embeddings": stage.vectors,
            }
            analysis = analyze_and_set_revision(
                factory, stage_name=stage.name, run_id=run_id, expected=expected
            )
            _write_json(ctx.raw_dir / "analyze.json", analysis)
            if not analysis["matches_expected"]:
                raise RuntimeError(
                    f"row counts do not match stage manifest: {analysis['counts']} != {expected}"
                )
            index_before = index_status(factory, client)
            _write_json(ctx.raw_dir / "index_status_before_workloads.json", index_before)
            ctx.set_phase(phase, "completed", counts=analysis["counts"])

        workloads: dict[str, Any] = {}
        phase = "queries"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            pg_result = run_pg_query_workloads(
                factory,
                recorder,
                stage=stage,
                seed=seed,
                queue_depth=queue_depth,
                raw_plan_path=ctx.raw_dir / "query_plans.json",
            )
            vector_result = run_vector_workloads(
                factory,
                client,
                recorder,
                stage=stage,
                seed=seed,
                queue_depth=queue_depth,
                raw_dir=ctx.raw_dir,
            )
            queries_result = {"postgres": pg_result, "qdrant": vector_result}
            _write_json(ctx.raw_dir / "queries.json", queries_result)
            ctx.set_phase(phase, "completed")

        phase = "single_document_update"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            doc_update = single_document_update(
                factory,
                recorder,
                stage=stage,
                seed=seed,
                run_dir=ctx.run_dir,
            )
            _write_json(ctx.raw_dir / "single_document_update.json", doc_update)
            ctx.set_phase(phase, "completed", other_body_reads=doc_update.get("other_body_reads"))

        phase = "single_vector_update"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            vector_update = single_vector_update(
                factory,
                client,
                recorder,
                stage=stage,
                seed=seed,
                outbox_batch_size=stage.vector_batch_size,
            )
            _write_json(ctx.raw_dir / "single_vector_update.json", vector_update)
            ctx.set_phase(phase, "completed")

        phase = "traversal"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            traversal = run_traversal_workload(
                factory, recorder, stage=stage, seed=seed
            )
            _write_json(ctx.raw_dir / "traversal.json", traversal)
            ctx.set_phase(
                phase,
                "completed",
                budget_violations=traversal.get("budget_violations"),
            )

        phase = "fault_injection"
        fault_result: dict[str, Any] | None = None
        if not stage.fault_injection:
            if ctx.phase_status(phase) != "completed":
                ctx.set_phase(phase, "skipped", reason="stage config disables fault injection")
        elif ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            fault_result = run_fault_injection(
                factory,
                client,
                stage=stage,
                seed=seed,
                outbox_batch_size=stage.vector_batch_size,
            )
            _write_json(ctx.raw_dir / "fault_injection.json", fault_result)
            ctx.set_phase(
                phase,
                "completed",
                committed_data_lost=fault_result.get("committed_data_lost"),
                all_scenarios_recovered=fault_result.get("all_scenarios_recovered"),
            )

        phase = "deletion"
        if ctx.phase_status(phase) == "completed":
            ctx.event("phase_skipped_resumed", phase=phase)
        else:
            ctx.set_phase(phase, "in_progress")
            deletion = run_deletion_leak_workload(
                factory,
                client,
                recorder,
                stage=stage,
                seed=seed,
                outbox_batch_size=stage.vector_batch_size,
            )
            _write_json(ctx.raw_dir / "deletion.json", deletion)
            ctx.set_phase(
                phase,
                "completed",
                delete_leak_count=deletion.get("delete_leak_count"),
            )

        phase = "finalize"
        ctx.set_phase(phase, "in_progress")
        deletion_raw = json.loads((ctx.raw_dir / "deletion.json").read_text(encoding="utf-8")) if (ctx.raw_dir / "deletion.json").exists() else {}
        final_counts = current_counts(factory)
        final_index_status = index_status(factory, client)
        _write_json(ctx.raw_dir / "index_status.json", final_index_status)
        fingerprint = dataset_fingerprint(stage, seed)
        manifest = {
            **fingerprint,
            "run_id": run_id,
            "run_dir": str(ctx.run_dir),
            "schema": schema,
            "collection": collection,
            "actual_counts_after_workloads": final_counts,
            "deletion": {
                "deleted": deletion_raw.get("deleted"),
                "delete_leak_count": deletion_raw.get("delete_leak_count"),
            },
            "fault_injection_extra_rows": {
                "note": "fault records use IDs outside base counts",
                "enabled": stage.fault_injection,
            },
        }
        _write_json(ctx.manifest_path, manifest)

        # Reload persisted phase results so resumed runs can rebuild summary.
        def _load_raw(name: str, default: Any = None) -> Any:
            path = ctx.raw_dir / name
            if not path.exists():
                return default
            return json.loads(path.read_text(encoding="utf-8"))

        latency_summary = recorder.summarize()
        _write_json(ctx.raw_dir / "latency_summary.json", latency_summary)
        queries_raw = _load_raw("queries.json", {})
        workloads = {
            "queries": queries_raw,
            "single_document_update": _load_raw("single_document_update.json"),
            "single_vector_update": _load_raw("single_vector_update.json"),
            "traversal": _load_raw("traversal.json"),
            "fault_injection": _load_raw("fault_injection.json"),
            "deletion": _load_raw("deletion.json"),
        }
        query_plans = _load_raw("query_plans.json", {})
        sampler.stop()
        sampler_started = False
        resource_summary = sampler.summary()
        resource_summary["connection_tracker"] = tracker.snapshot()
        resource_summary["queue_length_peak_tracker"] = queue_depth.max_value
        _write_json(ctx.raw_dir / "resource_summary.json", resource_summary)
        environment["resources"] = resource_summary
        _write_json(ctx.raw_dir / "environment.json", environment)

        summary: dict[str, Any] = {
            "format_version": "kemo-bench-summary-v1",
            "harness_version": HARNESS_VERSION,
            "stage": stage.name,
            "seed": seed,
            "run_id": run_id,
            "status": "completed",
            "dry_run": False,
            "preflight": preflight,
            "environment": environment,
            "dataset_manifest": manifest,
            "latency": latency_summary,
            "workloads": workloads,
            "query_plans": query_plans,
            "index_status": final_index_status,
            "resources": resource_summary,
            "counts": {
                "expected": {
                    "docs": stage.docs,
                    "chunks": stage.chunks,
                    "nodes": stage.nodes,
                    "edges": stage.edges,
                    "vectors": stage.vectors,
                },
                "final_tables": final_counts,
            },
            "raw_paths": {
                "run_dir": str(ctx.run_dir),
                "raw_dir": str(ctx.raw_dir),
                "latencies_jsonl": str(ctx.raw_dir / "latencies.jsonl"),
                "resources_jsonl": str(ctx.raw_dir / "resources.jsonl"),
                "query_plans": str(ctx.raw_dir / "query_plans.json"),
                "index_status": str(ctx.raw_dir / "index_status.json"),
                "manifest": str(ctx.manifest_path),
            },
        }
        gates = evaluate_gates(
            summary,
            stage,
            dry_run=False,
            quality_status="pending_confirmation",
        )
        summary["gates"] = gates
        _write_json(ctx.summary_path, summary)
        ctx.update_state(
            status="completed",
            counts={"expected": summary["counts"]["expected"], "actual": final_counts},
            resources=resource_summary,
            gates=summary["gates"]["status_counts"],
        )
        ctx.set_phase(phase, "completed")
        ctx.event("run_completed", summary=str(ctx.summary_path))
        print(
            json.dumps(
                {
                    "status": "completed",
                    "stage": stage.name,
                    "run_dir": str(ctx.run_dir),
                    "summary": str(ctx.summary_path),
                    "gate_status_counts": summary["gates"]["status_counts"],
                    "resource_peak_rss_bytes": resource_summary.get("rss_peak_os_bytes"),
                    "resource_disk_used_delta_bytes": resource_summary.get(
                        "disk_used_delta_bytes"
                    ),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    except BaseException as exc:
        if not isinstance(exc, (KeyboardInterrupt, SystemExit)):
            ctx.record_error(phase, exc)
            print(
                f"benchmark failed in phase {phase}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            traceback.print_exc()
        else:
            ctx.record_error(phase, exc)
        return int(getattr(exc, "exit_code", 3))
    finally:
        if sampler_started:
            try:
                sampler.stop()
                _write_json(ctx.raw_dir / "resource_summary.json", sampler.summary())
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        if factory is not None:
            # Connections are closed by their contexts; nothing global to close.
            pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="kemo-graph 3.0.0 Heavy deterministic benchmark harness"
    )
    parser.add_argument("--stage", required=True, choices=list(STAGE_ORDER))
    parser.add_argument("--seed", type=int, default=20261225)
    parser.add_argument("--output-root", default=str(default_output_root()))
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--run-dir", default=None)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--preflight-only", action="store_true")
    parser.add_argument("--strict-preflight", action="store_true")
    parser.add_argument("--min-free-disk-gb", type=float, default=None)
    parser.add_argument("--min-free-memory-gb", type=float, default=None)
    parser.add_argument("--capacity-config", default=None)
    parser.add_argument("--pg-dsn", default=DEFAULT_PG_DSN)
    parser.add_argument("--qdrant-url", default=DEFAULT_QDRANT_URL)
    parser.add_argument("--fail-phase", default=None)
    parser.add_argument("--fail-after-chunks", type=int, default=None)
    parser.add_argument("--allow-heavy-stage", action="store_true")
    parser.add_argument("--sample-interval", type=float, default=0.5)
    parser.add_argument("--output-dir-sample-interval", type=float, default=30.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run_stage(args)
    except RunExistsError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except ConfigMismatchError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except BenchError as exc:
        print(str(exc), file=sys.stderr)
        return exc.exit_code
    except Exception as exc:  # pragma: no cover - defensive top-level
        print(f"unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
