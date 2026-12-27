"""PostgreSQL/Qdrant ingestion and workload measurements for staged runs."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import re
import struct
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import numpy as np

from . import DEFAULT_PG_DSN, DEFAULT_QDRANT_URL
from .generator import (
    chunk_id,
    chunk_batch,
    dataset_fingerprint,
    doc_index_for_chunk,
    edge_batch,
    node_batch,
    node_id,
    node_keyword,
    query_vector,
    sample_query_indices,
    source_batch,
    source_id,
    updated_vector,
    vector_array,
    vector_batch,
    num_batches,
)
from .metrics import LatencyRecorder, QueueDepth, run_concurrent, timed_call
from .qdrant_store import QdrantBenchClient, validate_collection_name
from .resources import ConnectionTracker
from .schema_pg import (
    create_schema,
    validate_pg_dsn,
    validate_pg_target,
    validate_schema_name,
)
from .stages import StageConfig
from .traversal import TraversalBudgets, budgeted_traversal, traversal_plan


MODEL_NAME = "synthetic-deterministic-pcg64"
VECTOR_SPACE_ID = "bench-space-v1"


def make_resource_names(stage_name: str, run_id: str) -> tuple[str, str]:
    sanitized = re.sub(r"[^a-z0-9]+", "_", run_id.lower()).strip("_")
    sanitized = sanitized[:24] or "run"
    suffix = hashlib.sha1(run_id.encode("utf-8")).hexdigest()[:6]
    base = f"kemo_bench_{stage_name}_{sanitized}_{suffix}"
    if len(base) > 63:
        base = base[:63]
    schema = validate_schema_name(base)
    collection = validate_collection_name(base)
    return schema, collection


class PgFactory:
    """Creates tracked psycopg connections scoped to one benchmark schema."""

    def __init__(
        self,
        dsn: str,
        schema: str,
        tracker: ConnectionTracker | None = None,
        *,
        app_name: str = "kemo-bench",
    ) -> None:
        self.dsn = validate_pg_dsn(dsn)
        self.schema = validate_schema_name(schema)
        self.tracker = tracker or ConnectionTracker()
        self.app_name = app_name

    def connect(self, *, autocommit: bool = False) -> Any:
        try:
            import psycopg
        except ImportError as exc:  # pragma: no cover - live dependency check
            raise RuntimeError(
                "psycopg is required for live PostgreSQL runs; use a Python "
                "environment with psycopg (for example the isolated Heavy venv)"
            ) from exc
        conn = psycopg.connect(
            self.dsn,
            connect_timeout=15,
            autocommit=autocommit,
            application_name=self.app_name,
        )
        self.tracker.opened()
        try:
            conn.execute(f'SET search_path TO "{self.schema}", pg_temp')
            conn.execute("SET TimeZone='UTC'")
            conn.execute("SET statement_timeout='120s'")
            if not autocommit:
                conn.commit()
        except Exception:
            try:
                conn.close()
            finally:
                self.tracker.closed()
            raise
        return conn

    def close(self, conn: Any) -> None:
        try:
            conn.close()
        finally:
            self.tracker.closed()

    @contextmanager
    def connection(self, *, autocommit: bool = False) -> Iterator[Any]:
        conn = self.connect(autocommit=autocommit)
        try:
            yield conn
        finally:
            self.close(conn)


def initialize_live(
    *,
    pg_dsn: str,
    qdrant_url: str,
    stage: StageConfig,
    schema: str,
    collection: str,
    tracker: ConnectionTracker,
    memory_mode: str | None = None,
) -> dict[str, Any]:
    """Verify isolated targets and create schema/collection idempotently."""

    factory = PgFactory(pg_dsn, schema, tracker, app_name="kemo-bench-init")
    with factory.connection() as conn:
        target = validate_pg_target(conn)
        create_schema(conn, schema)
    with QdrantBenchClient(qdrant_url, collection) as client:
        health = client.health()
        created = client.create_collection(
            stage.dim, memory_mode=memory_mode or stage.memory_mode
        )
        payload_index = client.create_payload_index("source_id", "keyword")
        info = client.collection_info()
    return {
        "postgres": target,
        "qdrant": {
            "version": health.get("version"),
            "commit": health.get("commit"),
            "collection_create": created,
            "payload_index": payload_index,
            "collection_info": info,
        },
        "schema": schema,
        "collection": collection,
    }


# ---------------------------------------------------------------------------
# Ingestion


def _write_body_file(bodies_dir: Path, relative_path: str, body: str) -> None:
    path = bodies_dir / Path(relative_path).name
    if path.exists():
        try:
            if path.stat().st_size == len(body.encode("utf-8")):
                return
        except OSError:
            pass
    path.write_text(body, encoding="utf-8", newline="")


def _stable_seed(text: str) -> int:
    return int.from_bytes(hashlib.blake2b(text.encode("utf-8"), digest_size=8).digest(), "little")


def insert_sources_batch(
    factory: PgFactory,
    stage: StageConfig,
    seed: int,
    batch_index: int,
    bodies_dir: Path,
) -> dict[str, Any]:
    batch = source_batch(stage, seed, batch_index)
    rows = []
    for record in batch.records:
        _write_body_file(bodies_dir, record["relative_path"], record["body"])
        rows.append(
            (
                record["source_id"],
                record["original_path"],
                record["relative_path"],
                record["path_hash"],
                record["content_hash"],
                "done",
                "done",
                "active",
                record["created_at"],
                record["created_at"],
            )
        )
    with factory.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO sources(source_id, original_path, relative_path, path_hash, "
            "content_hash, graph_status, rag_status, exists_status, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (source_id) DO NOTHING",
            rows,
        )
        conn.commit()
    return {"kind": "sources", "batch_index": batch_index, "records": len(rows)}


def insert_chunks_batch(
    factory: PgFactory, stage: StageConfig, seed: int, batch_index: int
) -> dict[str, Any]:
    batch = chunk_batch(stage, seed, batch_index)
    rows = [
        (
            r["chunk_id"],
            r["source_id"],
            r["content"],
            r["chunk_index"],
            r["token_count"],
            "medium",
            None,
            r["created_at"],
        )
        for r in batch.records
    ]
    with factory.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO chunks(chunk_id, source_id, content, chunk_index, token_count, "
            "granularity, parent_chunk_id, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (chunk_id) DO NOTHING",
            rows,
        )
        conn.commit()
    return {"kind": "chunks", "batch_index": batch_index, "records": len(rows)}


def insert_nodes_batch(
    factory: PgFactory, stage: StageConfig, seed: int, batch_index: int
) -> dict[str, Any]:
    batch = node_batch(stage, seed, batch_index)
    rows = [
        (
            r["node_id"],
            r["keyword"],
            r["summary"],
            r["aliases"],
            r["tags"],
            r["weight"],
            r["ref_count"],
            r["created_at"],
            r["updated_at"],
        )
        for r in batch.records
    ]
    with factory.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO nodes(node_id, keyword, summary, aliases, tags, weight, ref_count, "
            "created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (node_id) DO NOTHING",
            rows,
        )
        conn.commit()
    return {"kind": "nodes", "batch_index": batch_index, "records": len(rows)}


def insert_edges_batch(
    factory: PgFactory, stage: StageConfig, seed: int, batch_index: int
) -> dict[str, Any]:
    batch = edge_batch(stage, seed, batch_index)
    rows = [
        (
            r["edge_id"],
            r["source_node_id"],
            r["relation"],
            r["target_node_id"],
            r["weight"],
            r["support_count"],
            r["created_at"],
        )
        for r in batch.records
    ]
    with factory.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO edges(edge_id, source_node_id, relation, target_node_id, weight, "
            "support_count, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (edge_id) DO NOTHING",
            rows,
        )
        conn.commit()
    return {"kind": "edges", "batch_index": batch_index, "records": len(rows)}


def insert_vectors_batch(
    factory: PgFactory, stage: StageConfig, seed: int, batch_index: int
) -> dict[str, Any]:
    batch = vector_batch(stage, seed, batch_index)
    rows = [
        (
            r["vector_id"],
            r["chunk_id"],
            r["source_id"],
            r["blob"],
            stage.dim,
            MODEL_NAME,
            VECTOR_SPACE_ID,
            f"2026-12-25T00:00:00.000000+00:00",
        )
        for r in batch.records
    ]
    with factory.connection() as conn:
        conn.cursor().executemany(
            "INSERT INTO embeddings(vector_id, chunk_id, source_id, vector_blob, dimensions, "
            "model_name, vector_space_id, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (vector_id) DO NOTHING",
            rows,
        )
        conn.commit()
    return {"kind": "vectors", "batch_index": batch_index, "records": len(rows)}


def replay_outbox_to_qdrant(
    factory: PgFactory,
    client: QdrantBenchClient,
    *,
    batch_size: int = 256,
    max_batches: int | None = None,
    fail_after_batches: int | None = None,
) -> dict[str, Any]:
    """Idempotently project pending vector_outbox rows to Qdrant."""

    projected = 0
    deleted = 0
    batches = 0
    with factory.connection() as conn:
        while True:
            if max_batches is not None and batches >= max_batches:
                break
            rows = conn.execute(
                "SELECT kind, point_id, space_id, model, dimensions, generation, deleted "
                "FROM vector_outbox WHERE delivered < generation "
                "ORDER BY point_id LIMIT %s",
                (batch_size,),
            ).fetchall()
            if not rows:
                break
            if fail_after_batches is not None and batches >= fail_after_batches:
                raise RuntimeError("injected Qdrant projection failure (after DB commit)")
            ids = [int(row[1]) for row in rows]
            live_rows = [row for row in rows if not row[6]]
            delete_ids = [int(row[1]) for row in rows if row[6]]
            points: list[dict[str, Any]] = []
            if live_rows:
                live_ids = [int(row[1]) for row in live_rows]
                embedding_rows = conn.execute(
                    "SELECT vector_id, chunk_id, source_id, vector_blob, dimensions "
                    "FROM embeddings WHERE vector_id = ANY(%s)",
                    (live_ids,),
                ).fetchall()
                by_id = {int(row[0]): row for row in embedding_rows}
                for row in live_rows:
                    kind, point_id, space_id, model, dimensions, generation, _deleted = row
                    embedding = by_id.get(int(point_id))
                    if embedding is None:
                        raise RuntimeError(
                            f"projection/authority mismatch for vector_id={point_id}"
                        )
                    vector_id, chunk, source, blob, blob_dimensions = embedding
                    if int(blob_dimensions) != int(dimensions):
                        raise RuntimeError(
                            f"vector_id={point_id} dimension mismatch "
                            f"{blob_dimensions} != {dimensions}"
                        )
                    vector = np.frombuffer(bytes(blob), dtype="<f4").astype(np.float32).tolist()
                    points.append(
                        {
                            "id": int(point_id),
                            "vector": vector,
                            "payload": {
                                "chunk_id": chunk,
                                "source_id": source,
                                "vector_space_id": space_id,
                                "model_name": model,
                                "dimensions": int(dimensions),
                                "generation": int(generation),
                                "kind": kind,
                                "deleted": False,
                            },
                        }
                    )
            if points:
                client.upsert_points(points)
                projected += len(points)
            if delete_ids:
                client.delete_points(delete_ids)
                deleted += len(delete_ids)
            conn.cursor().executemany(
                "UPDATE vector_outbox SET delivered=generation "
                "WHERE kind=%s AND point_id=%s AND space_id=%s AND model=%s AND dimensions=%s",
                [
                    (row[0], int(row[1]), row[2], row[3], int(row[4]))
                    for row in rows
                ],
            )
            conn.commit()
            batches += 1
        pending = conn.execute(
            "SELECT count(*) FROM vector_outbox WHERE delivered < generation"
        ).fetchone()[0]
    return {
        "batches": batches,
        "projected": projected,
        "deleted": deleted,
        "pending_remaining": int(pending),
    }


def analyze_and_set_revision(
    factory: PgFactory,
    *,
    stage_name: str,
    run_id: str,
    expected: dict[str, int] | None = None,
) -> dict[str, Any]:
    with factory.connection(autocommit=True) as conn:
        for table in (
            "sources",
            "chunks",
            "nodes",
            "edges",
            "embeddings",
            "vector_outbox",
            "search_cache",
        ):
            conn.execute(f"ANALYZE {table}")
    with factory.connection() as conn:
        counts = {}
        for table in ("sources", "chunks", "nodes", "edges", "embeddings", "vector_outbox"):
            counts[table] = int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
        store = f"{stage_name}:{run_id}"
        conn.execute(
            "UPDATE kg_revision SET store=%s, sources=%s, graph=%s, rag=%s, vector=%s",
            (
                store,
                counts["sources"],
                counts["nodes"],
                counts["chunks"],
                counts["embeddings"],
            ),
        )
        conn.commit()
        revision = conn.execute(
            "SELECT store, sources, graph, rag, vector FROM kg_revision WHERE singleton"
        ).fetchone()
    return {
        "counts": counts,
        "expected": expected,
        "matches_expected": (
            all(counts.get(k) == v for k, v in expected.items()) if expected else None
        ),
        "revision": {
            "store": revision[0],
            "sources": int(revision[1]),
            "graph": int(revision[2]),
            "rag": int(revision[3]),
            "vector": int(revision[4]),
        },
    }


# ---------------------------------------------------------------------------
# Query plan and index inspection


def _flatten_plan_nodes(node: dict[str, Any], output: list[dict[str, Any]]) -> None:
    if not isinstance(node, dict):
        return
    item = {
        key: node.get(key)
        for key in (
            "Node Type",
            "Relation Name",
            "Index Name",
            "Actual Rows",
            "Actual Total Time",
            "Shared Hit Blocks",
            "Shared Read Blocks",
        )
        if key in node
    }
    output.append(item)
    for child in node.get("Plans", []) or []:
        _flatten_plan_nodes(child, output)


def explain_json(conn: Any, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any]:
    row = conn.execute(
        "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql, params
    ).fetchone()
    payload = row[0]
    if isinstance(payload, str):
        payload = json.loads(payload)
    if isinstance(payload, dict):
        payload = [payload]
    top = payload[0] if payload else {}
    plan_root = top.get("Plan", {}) if isinstance(top, dict) else {}
    nodes: list[dict[str, Any]] = []
    _flatten_plan_nodes(plan_root, nodes)
    index_names = [n["Index Name"] for n in nodes if n.get("Index Name")]
    return {
        "sql": sql,
        "params": list(params),
        "raw": payload,
        "planning_time_ms": top.get("Planning Time"),
        "execution_time_ms": top.get("Execution Time"),
        "node_types": [n.get("Node Type") for n in nodes],
        "index_names": index_names,
        "shared_hit_blocks": plan_root.get("Shared Hit Blocks"),
        "shared_read_blocks": plan_root.get("Shared Read Blocks"),
        "actual_rows": plan_root.get("Actual Rows"),
    }


def index_status(factory: PgFactory, qdrant: QdrantBenchClient | None = None) -> dict[str, Any]:
    with factory.connection() as conn:
        indexes = conn.execute(
            "SELECT tablename, indexname, indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() ORDER BY tablename, indexname"
        ).fetchall()
        tables = conn.execute(
            "SELECT relname, reltuples, relpages FROM pg_class "
            "WHERE relnamespace = (SELECT oid FROM pg_namespace WHERE nspname = current_schema()) "
            "AND relkind = 'r' ORDER BY relname"
        ).fetchall()
        stats = conn.execute(
            "SELECT relname, seq_scan, idx_scan, n_live_tup FROM pg_stat_user_tables "
            "WHERE schemaname = current_schema() ORDER BY relname"
        ).fetchall()
    result: dict[str, Any] = {
        "postgres": {
            "indexes": [
                {"table": row[0], "name": row[1], "definition": row[2]} for row in indexes
            ],
            "tables": [
                {"name": row[0], "reltuples": row[1], "relpages": row[2]} for row in tables
            ],
            "stats": [
                {
                    "table": row[0],
                    "seq_scan": row[1],
                    "idx_scan": row[2],
                    "n_live_tup": row[3],
                }
                for row in stats
            ],
        },
        "qdrant": qdrant.collection_info() if qdrant is not None else None,
    }
    return result


# ---------------------------------------------------------------------------
# PostgreSQL query workloads


class _ThreadConnection:
    """Thread-local tracked connections for concurrent query workers."""

    def __init__(self, factory: PgFactory) -> None:
        self.factory = factory
        self.local = threading.local()
        self._lock = threading.Lock()
        self._connections: list[Any] = []

    def get(self) -> Any:
        conn = getattr(self.local, "conn", None)
        if conn is None:
            conn = self.factory.connect()
            self.local.conn = conn
            with self._lock:
                self._connections.append(conn)
        return conn

    def close_all(self) -> None:
        with self._lock:
            connections = list(self._connections)
            self._connections.clear()
        for conn in connections:
            try:
                self.factory.close(conn)
            except Exception:
                pass


def measure_pg_workload(
    factory: PgFactory,
    recorder: LatencyRecorder,
    *,
    workload: str,
    sql: str,
    params_by_index: list[tuple[Any, ...]],
    stage: StageConfig,
    seed: int,
    queue_depth: QueueDepth,
    plan_params: tuple[Any, ...] | None = None,
    warmup: int = 3,
) -> dict[str, Any]:
    if not params_by_index:
        return {"workload": workload, "skipped": "no parameter sets"}
    sample_indices = sample_query_indices(
        len(params_by_index), stage.query_samples, seed ^ (_stable_seed(workload) & 0xFFFF)
    )
    tasks = [params_by_index[index] for index in sample_indices]
    plan_params = plan_params or tasks[0]
    with factory.connection() as conn:
        warm_plan = explain_json(conn, sql, plan_params)
    # Warm, sequential, concurrency 1.
    conn = factory.connect()
    try:
        for i in range(warmup):
            conn.execute(sql, tasks[i % len(tasks)]).fetchall()
        for sample_index, params in enumerate(tasks):
            ms, rows = timed_call(lambda p=params: conn.execute(sql, p).fetchall())
            recorder.record(
                workload=workload,
                ms=ms,
                condition="warm",
                concurrency=1,
                sample_index=sample_index,
                extra={"rows": len(rows), "query_index": sample_indices[sample_index]},
            )
    finally:
        factory.close(conn)

    # Cold connection samples. Server/OS page caches are intentionally not
    # flushed; DISCARD ALL only resets session state/plans.
    cold_plan = None
    for sample_index in range(stage.cold_samples):
        params = tasks[sample_index % len(tasks)]
        cold = factory.connect(autocommit=True)
        try:
            cold.execute("DISCARD ALL")
            cold.execute(f'SET search_path TO "{factory.schema}", pg_temp')
            cold.execute("SET TimeZone='UTC'")
            if sample_index == 0:
                cold_plan = explain_json(cold, sql, params)
            ms, rows = timed_call(lambda: cold.execute(sql, params).fetchall())
            recorder.record(
                workload=workload,
                ms=ms,
                condition="cold",
                concurrency=1,
                sample_index=sample_index,
                extra={"rows": len(rows), "cache_note": "fresh connection + DISCARD ALL"},
            )
        finally:
            factory.close(cold)

    # Concurrency levels.
    concurrency_results: dict[str, Any] = {}
    for level in stage.concurrency:
        if level <= 1:
            continue
        thread_conns = _ThreadConnection(factory)
        try:
            def run_task(params: tuple[Any, ...]) -> int:
                conn = thread_conns.get()
                return len(conn.execute(sql, params).fetchall())

            # Warm up each worker once before measuring.
            warm_conns = [thread_conns.get() for _ in range(level)]
            for index in range(level):
                conn = warm_conns[index]
                conn.execute(sql, tasks[index % len(tasks)]).fetchall()
            concurrent_tasks = [tasks[i % len(tasks)] for i in range(len(tasks))]
            results = run_concurrent(
                run_task, concurrent_tasks, level, queue_depth=queue_depth
            )
            for result in results:
                recorder.record(
                    workload=workload,
                    ms=result["ms"],
                    condition="warm",
                    concurrency=level,
                    sample_index=result["index"],
                    extra={"rows": result["value"]},
                )
            concurrency_results[str(level)] = {
                "samples": len(results),
                "queue_length_peak": queue_depth.max_value,
            }
        finally:
            thread_conns.close_all()

    return {
        "workload": workload,
        "sql": sql,
        "sample_indices": sample_indices,
        "warm_plan": warm_plan,
        "cold_plan": cold_plan,
        "concurrency": concurrency_results,
        "cache_note": (
            "warm=reused connection; cold=fresh connection + DISCARD ALL; "
            "OS/server page cache not flushed"
        ),
    }


def node_query_params(stage: StageConfig, seed: int, count: int) -> list[tuple[str]]:
    indices = sample_query_indices(stage.nodes, count, seed ^ 0x51)
    return [(node_keyword(index),) for index in indices]


def edge_query_params(stage: StageConfig, seed: int, count: int) -> list[tuple[str]]:
    # Use non-hub nodes with at least the cycle edges.
    if stage.nodes <= 1:
        return []
    indices = [1 + (value % (stage.nodes - 1)) for value in sample_query_indices(stage.nodes, count, seed ^ 0x52)]
    return [(node_id(seed, stage.name, index),) for index in indices]


def chunk_query_params(stage: StageConfig, seed: int, count: int) -> list[tuple[str]]:
    indices = sample_query_indices(stage.chunks, count, seed ^ 0x53)
    return [(chunk_id(seed, stage.name, index),) for index in indices]


def chunk_prefix_params(stage: StageConfig, seed: int, count: int) -> list[tuple[str]]:
    indices = sample_query_indices(stage.chunks, count, seed ^ 0x54)
    params = []
    for index in indices:
        cid = chunk_id(seed, stage.name, index)
        params.append((cid[:8] + "%",))
    return params


def run_pg_query_workloads(
    factory: PgFactory,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
    queue_depth: QueueDepth,
    raw_plan_path: Path,
) -> dict[str, Any]:
    plans: dict[str, Any] = {}
    meta: dict[str, Any] = {}
    qcount = max(stage.query_samples, 8)
    node_sql = (
        "SELECT node_id, keyword, summary, ref_count FROM nodes "
        "WHERE lower(keyword)=lower(%s) ORDER BY node_id LIMIT 50"
    )
    meta["node_exact_name"] = measure_pg_workload(
        factory,
        recorder,
        workload="node_exact_name",
        sql=node_sql,
        params_by_index=node_query_params(stage, seed, qcount),
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    plans["node_exact_name"] = meta["node_exact_name"].get("warm_plan")

    edge_out_sql = (
        "SELECT edge_id, source_node_id, relation, target_node_id, weight "
        "FROM edges WHERE source_node_id=%s ORDER BY relation, edge_id LIMIT 50"
    )
    edge_in_sql = (
        "SELECT edge_id, source_node_id, relation, target_node_id, weight "
        "FROM edges WHERE target_node_id=%s ORDER BY relation, edge_id LIMIT 50"
    )
    edge_params = edge_query_params(stage, seed, qcount)
    meta["edge_local_out"] = measure_pg_workload(
        factory,
        recorder,
        workload="edge_local_out",
        sql=edge_out_sql,
        params_by_index=edge_params,
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    meta["edge_local_in"] = measure_pg_workload(
        factory,
        recorder,
        workload="edge_local_in",
        sql=edge_in_sql,
        params_by_index=edge_params,
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    plans["edge_local_out"] = meta["edge_local_out"].get("warm_plan")
    plans["edge_local_in"] = meta["edge_local_in"].get("warm_plan")

    chunk_sql = "SELECT chunk_id, source_id, chunk_index FROM chunks WHERE chunk_id=%s"
    meta["chunk_identifier"] = measure_pg_workload(
        factory,
        recorder,
        workload="chunk_identifier",
        sql=chunk_sql,
        params_by_index=chunk_query_params(stage, seed, qcount),
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    plans["chunk_identifier"] = meta["chunk_identifier"].get("warm_plan")

    chunk_prefix_sql = (
        "SELECT chunk_id, source_id FROM chunks WHERE chunk_id LIKE %s "
        "ORDER BY chunk_id LIMIT 20"
    )
    meta["chunk_identifier_prefix"] = measure_pg_workload(
        factory,
        recorder,
        workload="chunk_identifier_prefix",
        sql=chunk_prefix_sql,
        params_by_index=chunk_prefix_params(stage, seed, qcount),
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    plans["chunk_identifier_prefix"] = meta["chunk_identifier_prefix"].get("warm_plan")

    cache_sql = "SELECT store, sources, graph, rag, vector FROM kg_revision WHERE singleton"
    meta["cache_version_check"] = measure_pg_workload(
        factory,
        recorder,
        workload="cache_version_check",
        sql=cache_sql,
        params_by_index=[()] * max(8, qcount),
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    plans["cache_version_check"] = meta["cache_version_check"].get("warm_plan")

    raw_plan_path.parent.mkdir(parents=True, exist_ok=True)
    raw_plan_path.write_text(
        json.dumps(plans, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return {"workloads": meta, "plans_path": str(raw_plan_path)}


# ---------------------------------------------------------------------------
# Vector workloads


def _search_filter_for_source(source: str) -> dict[str, Any]:
    return {"must": [{"key": "source_id", "match": {"value": source}}]}


def measure_qdrant_search(
    client: QdrantBenchClient,
    recorder: LatencyRecorder,
    *,
    workload: str,
    query_vectors: list[np.ndarray],
    stage: StageConfig,
    seed: int,
    queue_depth: QueueDepth,
    query_filter: dict[str, Any] | None = None,
    warmup: int = 3,
) -> dict[str, Any]:
    if not query_vectors:
        return {"workload": workload, "skipped": "no query vectors"}
    lists = [vector.astype(np.float32).tolist() for vector in query_vectors]
    sample_indices = sample_query_indices(
        len(lists), stage.query_samples, seed ^ (_stable_seed(workload) & 0xFFFF)
    )
    tasks = [lists[index] for index in sample_indices]
    for i in range(warmup):
        client.search(tasks[i % len(tasks)], limit=10, query_filter=query_filter)
    top_results: list[dict[str, Any]] = []
    for sample_index, vector in enumerate(tasks):
        ms, results = client.search_latency(
            vector, limit=10, query_filter=query_filter
        )
        if sample_index < 3:
            top_results.append(
                {
                    "query_index": sample_indices[sample_index],
                    "ids": [item.get("id") for item in results[:10]],
                    "scores": [item.get("score") for item in results[:10]],
                }
            )
        recorder.record(
            workload=workload,
            ms=ms,
            condition="warm_filtered" if query_filter else "warm",
            concurrency=1,
            sample_index=sample_index,
            extra={
                "result_count": len(results),
                "top_id": results[0].get("id") if results else None,
                "query_index": sample_indices[sample_index],
            },
        )
    for sample_index in range(stage.cold_samples):
        vector = tasks[sample_index % len(tasks)]
        with QdrantBenchClient(client.base_url, client.collection) as cold_client:
            cold_client.health()
            ms, results = cold_client.search_latency(
                vector, limit=10, query_filter=query_filter
            )
        recorder.record(
            workload=workload,
            ms=ms,
            condition="cold_filtered" if query_filter else "cold",
            concurrency=1,
            sample_index=sample_index,
            extra={
                "result_count": len(results),
                "cache_note": "fresh HTTP client; server/OS caches not flushed",
            },
        )
    concurrency_meta: dict[str, Any] = {}
    for level in stage.concurrency:
        if level <= 1:
            continue
        thread_local = threading.local()
        clients: list[QdrantBenchClient] = []
        lock = threading.Lock()

        def get_client() -> QdrantBenchClient:
            value = getattr(thread_local, "client", None)
            if value is None:
                value = QdrantBenchClient(client.base_url, client.collection)
                thread_local.client = value
                with lock:
                    clients.append(value)
            return value

        try:
            for i in range(level):
                get_client().search(tasks[i % len(tasks)], limit=10, query_filter=query_filter)
            concurrent_tasks = [tasks[i % len(tasks)] for i in range(len(tasks))]

            def run_task(vector: list[float]) -> int:
                return len(get_client().search(vector, limit=10, query_filter=query_filter))

            results = run_concurrent(
                run_task, concurrent_tasks, level, queue_depth=queue_depth
            )
            for result in results:
                recorder.record(
                    workload=workload,
                    ms=result["ms"],
                    condition="warm_filtered" if query_filter else "warm",
                    concurrency=level,
                    sample_index=result["index"],
                    extra={"result_count": result["value"]},
                )
            concurrency_meta[str(level)] = {
                "samples": len(results),
                "queue_length_peak": queue_depth.max_value,
            }
        finally:
            for value in clients:
                value.close()
    return {
        "workload": workload,
        "query_filter": query_filter,
        "sample_indices": sample_indices,
        "top_results": top_results,
        "concurrency": concurrency_meta,
        "cache_note": (
            "warm=reused HTTP client; cold=fresh HTTP client; server/OS caches not flushed"
        ),
    }


def _streaming_exact_topk(
    factory: PgFactory,
    query: np.ndarray,
    k: int = 10,
    batch_size: int = 256,
) -> list[tuple[float, int]]:
    """Exact inner-product top-k using bounded keyset batches (never full fetchall)."""

    top_scores = np.empty(0, dtype=np.float32)
    top_ids = np.empty(0, dtype=np.int64)
    last_id = 0
    with factory.connection() as conn:
        while True:
            rows = conn.execute(
                "SELECT vector_id, vector_blob FROM embeddings "
                "WHERE vector_id > %s ORDER BY vector_id LIMIT %s",
                (last_id, batch_size),
            ).fetchall()
            if not rows:
                break
            ids = np.asarray([int(row[0]) for row in rows], dtype=np.int64)
            matrix = np.stack(
                [np.frombuffer(bytes(row[1]), dtype="<f4") for row in rows]
            ).astype(np.float32, copy=False)
            scores = matrix @ query.astype(np.float32, copy=False)
            take = min(k, len(ids))
            if len(scores) > take:
                local_idx = np.argpartition(scores, -take)[-take:]
            else:
                local_idx = np.arange(len(scores))
            candidate_scores = np.concatenate([top_scores, scores[local_idx]])
            candidate_ids = np.concatenate([top_ids, ids[local_idx]])
            order = np.argsort(-candidate_scores, kind="stable")[:k]
            top_scores = candidate_scores[order]
            top_ids = candidate_ids[order]
            last_id = int(ids[-1])
    return [(float(score), int(identifier)) for score, identifier in zip(top_scores, top_ids)]


def verify_qdrant_exactness(
    factory: PgFactory,
    client: QdrantBenchClient,
    *,
    stage: StageConfig,
    seed: int,
    query_indices: list[int],
    k: int = 10,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    for query_index in query_indices[:3]:
        vector = query_vector(stage, seed, query_index)
        qdrant_results = client.search(vector.astype(np.float32).tolist(), limit=k)
        qdrant_ids = [int(item["id"]) for item in qdrant_results]
        exact = _streaming_exact_topk(factory, vector, k=k)
        exact_ids = [identifier for _score, identifier in exact]
        overlap = len(set(qdrant_ids[:k]) & set(exact_ids[:k]))
        checks.append(
            {
                "query_index": query_index,
                "qdrant_ids": qdrant_ids,
                "exact_ids": exact_ids,
                "top10_overlap": overlap,
                "top1_match": bool(qdrant_ids and exact_ids and qdrant_ids[0] == exact_ids[0]),
                "qdrant_scores": [item.get("score") for item in qdrant_results],
                "exact_scores": [score for score, _identifier in exact],
                "max_score_abs_diff": max(
                    (
                        abs(
                            float(item.get("score", 0.0)) - float(score)
                        )
                        for item, (score, _identifier) in zip(qdrant_results, exact)
                    ),
                    default=None,
                ),
            }
        )
    return {
        "method": "streaming keyset batches from PostgreSQL embeddings; raw Float32 Dot",
        "k": k,
        "checks": checks,
        "all_top1_match": all(item["top1_match"] for item in checks),
        "min_top10_overlap": min((item["top10_overlap"] for item in checks), default=0),
        "note": (
            "This verifies exact-search implementation against brute force; "
            "it is NOT semantic retrieval quality evidence."
        ),
    }


def run_vector_workloads(
    factory: PgFactory,
    client: QdrantBenchClient,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
    queue_depth: QueueDepth,
    raw_dir: Path,
) -> dict[str, Any]:
    query_count = max(stage.query_samples, 8)
    query_indices = sample_query_indices(stage.vectors, query_count, seed ^ 0x71)
    query_vectors = [query_vector(stage, seed, index) for index in query_indices]
    meta = measure_qdrant_search(
        client,
        recorder,
        workload="vector_search",
        query_vectors=query_vectors,
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
    )
    exactness = verify_qdrant_exactness(
        factory,
        client,
        stage=stage,
        seed=seed,
        query_indices=query_indices[:3],
    )
    # Filtered payload search over one deterministic source.
    source_index = 0 if stage.docs else 0
    filter_source = source_id(seed, stage.name, source_index)
    filtered = measure_qdrant_search(
        client,
        recorder,
        workload="vector_filtered_search",
        query_vectors=[query_vectors[0]],
        stage=stage,
        seed=seed,
        queue_depth=queue_depth,
        query_filter=_search_filter_for_source(filter_source),
        warmup=2,
    )
    (raw_dir / "vector_exactness.json").write_text(
        json.dumps(exactness, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return {
        "vector_search": meta,
        "vector_filtered_search": {
            **filtered,
            "filter_source_id": filter_source,
        },
        "exactness": exactness,
    }


# ---------------------------------------------------------------------------
# Single-document update / single-vector update


class BodyReader:
    """Reads a document body file and records the read in PostgreSQL audit table."""

    def __init__(self, run_dir: Path, factory: PgFactory) -> None:
        self.run_dir = Path(run_dir)
        self.factory = factory
        self.read_source_ids: list[str] = []

    def read(self, source: str, relative_path: str, conn: Any) -> str:
        path = self.run_dir / relative_path
        content = path.read_text(encoding="utf-8")
        self.read_source_ids.append(source)
        conn.execute("SELECT bench_record_body_read(%s)", (source,))
        return content


def single_document_update(
    factory: PgFactory,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
    run_dir: Path,
) -> dict[str, Any]:
    if stage.docs <= 0:
        return {"skipped": "no docs"}
    target_index = stage.docs // 2
    target_source = source_id(seed, stage.name, target_index)
    relative_path = f"bodies/{target_source}.txt"
    reader = BodyReader(run_dir, factory)
    plan: dict[str, Any] | None = None
    with factory.connection() as conn:
        plan = explain_json(
            conn,
            "UPDATE sources SET content_hash=%s, updated_at=%s WHERE source_id=%s",
            ("0" * 64, "2026-12-25T00:00:00.000000+00:00", target_source),
        )
        baseline = int(
            conn.execute("SELECT COALESCE(max(read_id), 0) FROM bench_body_reads").fetchone()[0]
        )
    start = time.perf_counter_ns()
    with factory.connection() as conn:
        body = reader.read(target_source, relative_path, conn)
        updated_body = body if body.endswith("|v2") else body + "|v2"
        path = Path(run_dir) / relative_path
        path.write_text(updated_body, encoding="utf-8", newline="")
        content_hash = hashlib.sha256(updated_body.encode("utf-8")).hexdigest()
        rowcount = conn.execute(
            "UPDATE sources SET content_hash=%s, updated_at=%s WHERE source_id=%s",
            (content_hash, "2026-12-25T00:00:00.000000+00:00", target_source),
        ).rowcount
        conn.execute("UPDATE kg_revision SET sources=sources+1")
        conn.commit()
        target_reads = int(
            conn.execute(
                "SELECT count(*) FROM bench_body_reads WHERE read_id > %s AND source_id=%s",
                (baseline, target_source),
            ).fetchone()[0]
        )
        other_reads = int(
            conn.execute(
                "SELECT count(*) FROM bench_body_reads WHERE read_id > %s AND source_id<>%s",
                (baseline, target_source),
            ).fetchone()[0]
        )
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
    recorder.record(
        workload="single_document_update",
        ms=elapsed_ms,
        condition="warm",
        concurrency=1,
        sample_index=0,
        extra={"target_source_id": target_source, "other_body_reads": other_reads},
    )
    return {
        "target_source_id": target_source,
        "target_body_reads": target_reads,
        "other_body_reads": other_reads,
        "body_reader_read_ids": reader.read_source_ids,
        "rows_updated": int(rowcount),
        "plan": plan,
        "ms": elapsed_ms,
    }


def single_vector_update(
    factory: PgFactory,
    client: QdrantBenchClient,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
    outbox_batch_size: int,
) -> dict[str, Any]:
    if stage.vectors <= 0:
        return {"skipped": "no vectors"}
    target_vector_id = stage.vectors
    new_vector = updated_vector(stage, seed, target_vector_id)
    new_blob = new_vector.astype("<f4", copy=False).tobytes()
    with factory.connection() as conn:
        chunk_row = conn.execute(
            "SELECT chunk_id, source_id FROM embeddings WHERE vector_id=%s",
            (target_vector_id,),
        ).fetchone()
    if chunk_row is None:
        raise RuntimeError(f"target vector {target_vector_id} missing")
    points_before = client.count_points()
    stats_before = client.snapshot_stats()
    start = time.perf_counter_ns()
    with factory.connection() as conn:
        pg_start = time.perf_counter_ns()
        rowcount = conn.execute(
            "UPDATE embeddings SET vector_blob=%s, created_at=%s "
            "WHERE vector_id=%s AND vector_space_id=%s AND model_name=%s AND dimensions=%s",
            (
                new_blob,
                "2026-12-25T00:00:00.000000+00:00",
                target_vector_id,
                VECTOR_SPACE_ID,
                MODEL_NAME,
                stage.dim,
            ),
        ).rowcount
        pending = conn.execute(
            "SELECT count(*) FROM vector_outbox WHERE point_id=%s AND delivered < generation",
            (target_vector_id,),
        ).fetchone()[0]
        conn.commit()
        pg_ms = (time.perf_counter_ns() - pg_start) / 1_000_000.0
    replay = replay_outbox_to_qdrant(
        factory, client, batch_size=outbox_batch_size, max_batches=4
    )
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
    stats_after = client.snapshot_stats()
    points_after = client.count_points()
    search_ms, results = client.search_latency(new_vector.astype(np.float32).tolist(), limit=5)
    top_id = int(results[0]["id"]) if results else None
    top_payload = results[0].get("payload") if results else None
    delta = {key: stats_after[key] - stats_before[key] for key in stats_after}
    with factory.connection() as conn:
        delivered = conn.execute(
            "SELECT delivered >= generation FROM vector_outbox "
            "WHERE point_id=%s AND kind='embeddings' ORDER BY generation DESC LIMIT 1",
            (target_vector_id,),
        ).fetchone()
    result = {
        "target_vector_id": target_vector_id,
        "chunk_id": chunk_row[0],
        "source_id": chunk_row[1],
        "rows_updated": int(rowcount),
        "pending_outbox_after_commit": int(pending),
        "points_before": points_before,
        "points_after": points_after,
        "points_upserted": int(delta.get("points_upserted", 0)),
        "upsert_requests": int(delta.get("upsert_requests", 0)),
        "collection_creates": int(delta.get("collection_creates", 0)),
        "collection_deletes": int(delta.get("collection_deletes", 0)),
        "full_index_rewritten": False,
        "replay": replay,
        "pg_update_ms": round(pg_ms, 5),
        "total_ms": round(elapsed_ms, 5),
        "search_ms": round(search_ms, 5),
        "top_id": top_id,
        "top_is_updated_vector": top_id == target_vector_id,
        "top_payload_generation": top_payload.get("generation") if top_payload else None,
        "outbox_delivered": bool(delivered[0]) if delivered else False,
    }
    recorder.record(
        workload="single_vector_update",
        ms=elapsed_ms,
        condition="warm",
        concurrency=1,
        sample_index=0,
        extra={
            "points_upserted": result["points_upserted"],
            "collection_creates": result["collection_creates"],
        },
    )
    return result


# ---------------------------------------------------------------------------
# Budgeted traversal and deletion leak


def run_traversal_workload(
    factory: PgFactory,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
) -> dict[str, Any]:
    hub_node = node_id(seed, stage.name, 0)
    regular_node = node_id(seed, stage.name, min(1, stage.nodes - 1))
    tight = TraversalBudgets(
        node_budget=min(12, max(2, stage.nodes // 4)),
        edge_budget=min(20, max(4, stage.edges // 8)),
        path_budget=min(5, max(2, stage.chunks // 4)),
        max_depth=2,
        per_node_expansion_budget=8,
    )
    generous = TraversalBudgets(
        node_budget=max(10, min(100, stage.nodes)),
        edge_budget=max(20, min(200, stage.edges)),
        path_budget=max(10, min(100, stage.chunks)),
        max_depth=2,
    )
    with factory.connection() as conn:
        plans = traversal_plan(conn, "both")
        hub_ms, hub_result = timed_call(
            lambda: budgeted_traversal(
                conn, hub_node, direction="both", budgets=tight
            )
        )
        regular_ms, regular_result = timed_call(
            lambda: budgeted_traversal(
                conn, regular_node, direction="both", budgets=generous
            )
        )
    recorder.record(
        workload="supernode_traversal",
        ms=hub_ms,
        condition="budgeted_hub",
        concurrency=1,
        sample_index=0,
        extra={
            "visited_nodes": hub_result["visited_nodes"],
            "visited_edges": hub_result["visited_edges"],
            "visited_paths": hub_result["visited_paths"],
            "truncated": hub_result["truncated"],
        },
    )
    return {
        "hub": hub_result,
        "hub_ms": round(hub_ms, 5),
        "regular": regular_result,
        "regular_ms": round(regular_ms, 5),
        "plans": plans,
        "budget_violations": hub_result["budget_violations"]
        + regular_result["budget_violations"],
    }


def run_deletion_leak_workload(
    factory: PgFactory,
    client: QdrantBenchClient,
    recorder: LatencyRecorder,
    *,
    stage: StageConfig,
    seed: int,
    outbox_batch_size: int,
) -> dict[str, Any]:
    chunk_count = min(2, stage.chunks)
    target_chunk_indices = [stage.chunks - 1 - i for i in range(chunk_count)]
    target_chunk_ids = [chunk_id(seed, stage.name, index) for index in target_chunk_indices]
    target_source_ids = sorted(
        {source_id(seed, stage.name, doc_index_for_chunk(stage, index)) for index in target_chunk_indices}
    )
    target_node_indices = [stage.nodes - 1] if stage.nodes else []
    target_node_ids = [node_id(seed, stage.name, index) for index in target_node_indices]
    with factory.connection() as conn:
        embedding_rows = conn.execute(
            "SELECT vector_id, chunk_id, source_id FROM embeddings WHERE chunk_id = ANY(%s)",
            (target_chunk_ids,),
        ).fetchall()
        # Deleting a source cascades to all of its chunks and embeddings; capture
        # every affected chunk/vector ID before deletion so leak verification is
        # not limited to the two seed chunks.
        cascade_rows = conn.execute(
            "SELECT e.vector_id, c.chunk_id FROM embeddings e "
            "JOIN chunks c ON c.chunk_id=e.chunk_id "
            "WHERE c.source_id = ANY(%s)",
            (target_source_ids,),
        ).fetchall()
        target_chunk_ids = sorted(
            set(target_chunk_ids) | {str(row[1]) for row in cascade_rows}
        )
        target_vector_ids = sorted(
            {int(row[0]) for row in embedding_rows}
            | {int(row[0]) for row in cascade_rows}
        )
        current = conn.execute(
            "SELECT store, sources, graph, rag, vector FROM kg_revision WHERE singleton"
        ).fetchone()
        cache_key = f"delete-leak-{stage.name}-{seed}"
        state_hash = hashlib.sha256(
            json.dumps(list(current), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        conn.execute(
            "INSERT INTO search_cache(cache_key, query_mode, query, normalized_query, "
            "params_json, result_json, result_size, state_hash, hit_count, created_at, updated_at) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,0,%s,%s) ON CONFLICT (cache_key) DO UPDATE "
            "SET state_hash=EXCLUDED.state_hash, result_json=EXCLUDED.result_json",
            (
                cache_key,
                "hybrid",
                "delete leak probe",
                "delete leak probe",
                "{}",
                json.dumps({"chunks": target_chunk_ids}),
                len(target_chunk_ids),
                state_hash,
                "2026-12-25T00:00:00.000000+00:00",
                "2026-12-25T00:00:00.000000+00:00",
            ),
        )
        conn.commit()
    start = time.perf_counter_ns()
    with factory.connection() as conn:
        before = {
            "sources": int(conn.execute("SELECT count(*) FROM sources").fetchone()[0]),
            "chunks": int(conn.execute("SELECT count(*) FROM chunks").fetchone()[0]),
            "nodes": int(conn.execute("SELECT count(*) FROM nodes").fetchone()[0]),
            "edges": int(conn.execute("SELECT count(*) FROM edges").fetchone()[0]),
            "embeddings": int(conn.execute("SELECT count(*) FROM embeddings").fetchone()[0]),
        }
        conn.execute("DELETE FROM search_cache WHERE cache_key=%s", (cache_key,))
        if target_source_ids:
            conn.execute(
                "DELETE FROM sources WHERE source_id = ANY(%s)", (target_source_ids,)
            )
        if target_node_ids:
            conn.execute(
                "DELETE FROM nodes WHERE node_id = ANY(%s)", (target_node_ids,)
            )
        counts = {
            "sources": int(conn.execute("SELECT count(*) FROM sources").fetchone()[0]),
            "chunks": int(conn.execute("SELECT count(*) FROM chunks").fetchone()[0]),
            "nodes": int(conn.execute("SELECT count(*) FROM nodes").fetchone()[0]),
            "edges": int(conn.execute("SELECT count(*) FROM edges").fetchone()[0]),
            "embeddings": int(conn.execute("SELECT count(*) FROM embeddings").fetchone()[0]),
        }
        conn.execute(
            "UPDATE kg_revision SET sources=%s, graph=%s, rag=%s, vector=%s",
            (counts["sources"], counts["nodes"], counts["chunks"], counts["embeddings"]),
        )
        pending_delete = conn.execute(
            "SELECT count(*) FROM vector_outbox WHERE deleted AND delivered < generation "
            "AND point_id = ANY(%s)",
            (target_vector_ids,),
        ).fetchone()[0]
        conn.commit()
    replay = replay_outbox_to_qdrant(
        factory, client, batch_size=max(1, min(outbox_batch_size, 64))
    )
    elapsed_ms = (time.perf_counter_ns() - start) / 1_000_000.0
    with factory.connection() as conn:
        pg_remaining = {
            "sources": int(
                conn.execute(
                    "SELECT count(*) FROM sources WHERE source_id = ANY(%s)",
                    (target_source_ids,),
                ).fetchone()[0]
            ),
            "chunks": int(
                conn.execute(
                    "SELECT count(*) FROM chunks WHERE chunk_id = ANY(%s)",
                    (target_chunk_ids,),
                ).fetchone()[0]
            ),
            "embeddings": int(
                conn.execute(
                    "SELECT count(*) FROM embeddings WHERE vector_id = ANY(%s)",
                    (target_vector_ids,),
                ).fetchone()[0]
            ),
            "nodes": int(
                conn.execute(
                    "SELECT count(*) FROM nodes WHERE node_id = ANY(%s)",
                    (target_node_ids,),
                ).fetchone()[0]
            ),
            "edges_touching_deleted_nodes": int(
                conn.execute(
                    "SELECT count(*) FROM edges WHERE source_node_id = ANY(%s) OR target_node_id = ANY(%s)",
                    (target_node_ids, target_node_ids),
                ).fetchone()[0]
            )
            if target_node_ids
            else 0,
            "cache_rows": int(
                conn.execute(
                    "SELECT count(*) FROM search_cache WHERE cache_key=%s", (cache_key,)
                ).fetchone()[0]
            ),
        }
    qdrant_remaining = 0
    leaked_ids: set[int] = set()
    for vector_id in target_vector_ids:
        point = client.get_point(vector_id)
        if point is not None:
            qdrant_remaining += 1
            leaked_ids.add(vector_id)
    probe_vectors = []
    for vector_id in target_vector_ids[:5]:
        probe_vectors.append(
            vector_array(stage, seed, vector_id - 1).astype(np.float32).tolist()
        )
    for index in range(min(3, max(1, stage.query_samples))):
        probe_vectors.append(query_vector(stage, seed, index).astype(np.float32).tolist())
    deleted_chunk_set = set(target_chunk_ids)
    deleted_vector_set = set(target_vector_ids)
    for vector in probe_vectors:
        results = client.search(vector, limit=20)
        for item in results:
            point_id = int(item.get("id"))
            payload = item.get("payload") or {}
            if point_id in deleted_vector_set or payload.get("chunk_id") in deleted_chunk_set:
                leaked_ids.add(point_id)
    delete_leak_count = sum(
        1 for value in pg_remaining.values() if value
    ) + qdrant_remaining + len(leaked_ids)
    recorder.record(
        workload="deletion_leak_probe",
        ms=elapsed_ms,
        condition="warm",
        concurrency=1,
        sample_index=0,
        extra={"delete_leak_count": delete_leak_count},
    )
    return {
        "deleted": {
            "source_ids": target_source_ids,
            "chunk_ids": target_chunk_ids,
            "vector_ids": target_vector_ids,
            "node_ids": target_node_ids,
        },
        "counts_before": before,
        "counts_after": counts,
        "pending_delete_outbox": int(pending_delete),
        "replay": replay,
        "pg_remaining": pg_remaining,
        "qdrant_remaining": qdrant_remaining,
        "leaked_vector_ids": sorted(leaked_ids),
        "delete_leak_count": delete_leak_count,
        "ms": round(elapsed_ms, 5),
    }


def current_counts(factory: PgFactory) -> dict[str, int]:
    with factory.connection() as conn:
        return {
            table: int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
            for table in (
                "sources",
                "chunks",
                "nodes",
                "edges",
                "embeddings",
                "vector_outbox",
                "search_cache",
                "bench_body_reads",
            )
        }
