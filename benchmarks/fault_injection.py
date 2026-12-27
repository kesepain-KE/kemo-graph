"""Fault injection: committed DB row with failed projection, process interrupt, replay.

These are simulated faults (raised projection error and child process exit),
not a real power cut or container crash.  Results are reported as
``simulated_pass`` and never as a real power-loss verification.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

from .env import REPO_ROOT
from .generator import fault_id, vector_array
from .qdrant_store import QdrantBenchClient
from .stages import StageConfig
from .workloads import MODEL_NAME, VECTOR_SPACE_ID, PgFactory, replay_outbox_to_qdrant


def insert_fault_record(
    factory: PgFactory,
    stage: StageConfig,
    seed: int,
    *,
    kind: str,
    index: int,
    vector_id: int,
) -> dict[str, Any]:
    sid = fault_id(seed, stage.name, f"{kind}-source", index)
    cid = fault_id(seed, stage.name, f"{kind}-chunk", index)
    vector = vector_array(stage, seed, vector_id, namespace=f"fault-{kind}")
    blob = vector.astype("<f4", copy=False).tobytes()
    timestamp = "2026-12-25T00:00:00.000000+00:00"
    with factory.connection() as conn:
        conn.execute(
            "INSERT INTO sources(source_id, original_path, relative_path, path_hash, "
            "content_hash, graph_status, rag_status, exists_status, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,'done','done','active',%s,%s)",
            (
                sid,
                f"/synthetic/fault/{sid}.txt",
                f"bodies/{sid}.txt",
                fault_id(seed, stage.name, f"{kind}-path", index),
                fault_id(seed, stage.name, f"{kind}-hash", index),
                timestamp,
                timestamp,
            ),
        )
        conn.execute(
            "INSERT INTO chunks(chunk_id, source_id, content, chunk_index, token_count, "
            "granularity, parent_chunk_id, created_at) VALUES (%s,%s,%s,0,8,'medium',NULL,%s)",
            (cid, sid, f"fault {kind} {index}", timestamp),
        )
        conn.execute(
            "INSERT INTO embeddings(vector_id, chunk_id, source_id, vector_blob, dimensions, "
            "model_name, vector_space_id, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (
                int(vector_id),
                cid,
                sid,
                blob,
                stage.dim,
                MODEL_NAME,
                VECTOR_SPACE_ID,
                timestamp,
            ),
        )
        conn.commit()
        outbox = conn.execute(
            "SELECT generation, delivered, deleted FROM vector_outbox "
            "WHERE kind='embeddings' AND point_id=%s",
            (int(vector_id),),
        ).fetchone()
    return {
        "source_id": sid,
        "chunk_id": cid,
        "vector_id": int(vector_id),
        "vector": vector,
        "outbox": {
            "generation": int(outbox[0]) if outbox else None,
            "delivered": int(outbox[1]) if outbox else None,
            "deleted": bool(outbox[2]) if outbox else None,
        },
    }


def _pg_committed(factory: PgFactory, record: dict[str, Any]) -> dict[str, Any]:
    with factory.connection() as conn:
        source = conn.execute(
            "SELECT count(*) FROM sources WHERE source_id=%s", (record["source_id"],)
        ).fetchone()[0]
        chunk = conn.execute(
            "SELECT count(*) FROM chunks WHERE chunk_id=%s", (record["chunk_id"],)
        ).fetchone()[0]
        embedding = conn.execute(
            "SELECT count(*) FROM embeddings WHERE vector_id=%s", (record["vector_id"],)
        ).fetchone()[0]
        outbox = conn.execute(
            "SELECT count(*) FROM vector_outbox WHERE point_id=%s AND delivered < generation",
            (record["vector_id"],),
        ).fetchone()[0]
    return {
        "source_rows": int(source),
        "chunk_rows": int(chunk),
        "embedding_rows": int(embedding),
        "pending_outbox_rows": int(outbox),
        "committed": bool(source and chunk and embedding),
    }


def _outbox_delivered(factory: PgFactory, vector_id: int) -> bool:
    with factory.connection() as conn:
        row = conn.execute(
            "SELECT delivered >= generation FROM vector_outbox "
            "WHERE kind='embeddings' AND point_id=%s ORDER BY generation DESC LIMIT 1",
            (int(vector_id),),
        ).fetchone()
    return bool(row[0]) if row else False


def _verify_recovered(
    factory: PgFactory,
    client: QdrantBenchClient,
    record: dict[str, Any],
) -> dict[str, Any]:
    point = client.get_point(record["vector_id"])
    payload = point.get("payload") if point else None
    return {
        "qdrant_point_present": point is not None,
        "payload_chunk_id": payload.get("chunk_id") if payload else None,
        "payload_source_id": payload.get("source_id") if payload else None,
        "payload_generation": payload.get("generation") if payload else None,
        "outbox_delivered": _outbox_delivered(factory, record["vector_id"]),
        "recovery_converged": bool(
            point is not None
            and payload
            and payload.get("chunk_id") == record["chunk_id"]
            and payload.get("source_id") == record["source_id"]
            and _outbox_delivered(factory, record["vector_id"])
        ),
    }


def run_fault_injection(
    factory: PgFactory,
    client: QdrantBenchClient,
    *,
    stage: StageConfig,
    seed: int,
    outbox_batch_size: int,
) -> dict[str, Any]:
    """Run three simulated fault scenarios on unique IDs outside base counts."""

    # Clean any pending outbox from prior phases first.
    pending_before = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    base = stage.vectors
    results: dict[str, Any] = {
        "note": (
            "simulated faults only (raised projection error + child process exit); "
            "not a real power cut or container crash"
        ),
        "pending_before": pending_before,
        "scenarios": {},
    }

    # 1) DB commit succeeds, index projection fails, recovery replays.
    rec_a = insert_fault_record(
        factory,
        stage,
        seed,
        kind="index-failure",
        index=1,
        vector_id=base + 1001,
    )
    committed_a = _pg_committed(factory, rec_a)
    index_error = None
    try:
        replay_outbox_to_qdrant(
            factory, client, batch_size=outbox_batch_size, fail_after_batches=0
        )
    except RuntimeError as exc:
        index_error = str(exc)
    point_absent_after_error = client.get_point(rec_a["vector_id"]) is None
    recovery_a = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    verified_a = _verify_recovered(factory, client, rec_a)
    replay_a_again = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    search_a = client.search(
        rec_a["vector"].astype(np.float32).tolist(), limit=5
    )
    top_a = int(search_a[0]["id"]) if search_a else None
    results["scenarios"]["db_commit_index_failure"] = {
        "record": {
            "source_id": rec_a["source_id"],
            "chunk_id": rec_a["chunk_id"],
            "vector_id": rec_a["vector_id"],
        },
        "committed_before_error": committed_a,
        "index_error": index_error,
        "qdrant_absent_after_error": point_absent_after_error,
        "recovery": recovery_a,
        "verified": verified_a,
        "replay_again": replay_a_again,
        "search_top_id": top_a,
        "search_finds_point": top_a == rec_a["vector_id"],
        "committed_rows_lost": 0
        if committed_a["committed"]
        else committed_a["source_rows"]
        + committed_a["chunk_rows"]
        + committed_a["embedding_rows"],
        "replay_idempotent": replay_a_again.get("projected", 0) == 0
        and replay_a_again.get("pending_remaining", -1) == 0,
    }

    # 2) Process interruption after commit, before projection.
    rec_b_ids = {
        "source_id": fault_id(seed, stage.name, "interrupt-source", 2),
        "chunk_id": fault_id(seed, stage.name, "interrupt-chunk", 2),
        "vector_id": base + 2002,
    }
    command = [
        sys.executable,
        "-m",
        "benchmarks.fault_worker",
        "--pg-dsn",
        factory.dsn,
        "--schema",
        factory.schema,
        "--stage",
        stage.name,
        "--seed",
        str(seed),
        "--kind",
        "interrupt",
        "--index",
        "2",
        "--vector-id",
        str(rec_b_ids["vector_id"]),
    ]
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing_pythonpath if existing_pythonpath else ""
    )
    child = subprocess.run(
        command,
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    marker = None
    for line in reversed(child.stdout.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and value.get("marker") == "committed-before-exit":
            marker = value
            break
    rec_b = {
        **rec_b_ids,
        "vector": vector_array(
            stage, seed, rec_b_ids["vector_id"], namespace="fault-interrupt"
        ),
    }
    committed_b = _pg_committed(factory, rec_b)
    point_absent_b = client.get_point(rec_b["vector_id"]) is None
    recovery_b = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    verified_b = _verify_recovered(factory, client, rec_b)
    results["scenarios"]["process_interrupt"] = {
        "child_exit_code": child.returncode,
        "child_marker": marker,
        "child_stderr_tail": child.stderr[-500:],
        "record": rec_b_ids,
        "committed_after_interrupt": committed_b,
        "qdrant_absent_after_interrupt": point_absent_b,
        "recovery": recovery_b,
        "verified": verified_b,
        "committed_rows_lost": 0
        if committed_b["committed"]
        else committed_b["source_rows"]
        + committed_b["chunk_rows"]
        + committed_b["embedding_rows"],
        "recovered_after_interrupt": bool(
            child.returncode == 17
            and committed_b["committed"]
            and point_absent_b
            and verified_b["recovery_converged"]
        ),
    }

    # 3) Replay twice; no duplicates/errors.
    rec_c = insert_fault_record(
        factory,
        stage,
        seed,
        kind="replay-idempotent",
        index=3,
        vector_id=base + 3003,
    )
    count_before_c = client.count_points()
    replay_c1 = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    count_mid_c = client.count_points()
    replay_c2 = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size
    )
    count_after_c = client.count_points()
    verified_c = _verify_recovered(factory, client, rec_c)
    results["scenarios"]["replay_idempotent"] = {
        "record": {
            "source_id": rec_c["source_id"],
            "chunk_id": rec_c["chunk_id"],
            "vector_id": rec_c["vector_id"],
        },
        "replay_first": replay_c1,
        "replay_second": replay_c2,
        "counts": {
            "before": count_before_c,
            "after_first": count_mid_c,
            "after_second": count_after_c,
        },
        "verified": verified_c,
        "idempotent": count_mid_c == count_after_c
        and replay_c2.get("projected", 0) == 0
        and replay_c2.get("pending_remaining", -1) == 0,
    }

    # Update revision counts after fault records.
    with factory.connection() as conn:
        counts = {
            table: int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in ("sources", "chunks", "nodes", "edges", "embeddings")
        }
        conn.execute(
            "UPDATE kg_revision SET sources=%s, graph=%s, rag=%s, vector=%s",
            (counts["sources"], counts["nodes"], counts["chunks"], counts["embeddings"]),
        )
        conn.commit()
    results["counts_after_faults"] = counts
    results["committed_data_lost"] = (
        results["scenarios"]["db_commit_index_failure"]["committed_rows_lost"]
        + results["scenarios"]["process_interrupt"]["committed_rows_lost"]
    )
    results["all_scenarios_recovered"] = bool(
        results["scenarios"]["db_commit_index_failure"]["verified"]["recovery_converged"]
        and results["scenarios"]["db_commit_index_failure"]["replay_idempotent"]
        and results["scenarios"]["process_interrupt"]["recovered_after_interrupt"]
        and results["scenarios"]["replay_idempotent"]["idempotent"]
        and results["scenarios"]["replay_idempotent"]["verified"]["recovery_converged"]
    )
    return results
