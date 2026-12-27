"""Capacity estimation and pre-generation resource checks."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .resources import disk_usage, host_memory
from .stages import GIB, MIB, StageConfig


DEFAULT_CAPACITY_CONFIG: dict[str, Any] = {
    # Qdrant's capacity-planning guide recommends ~20% headroom on top of
    # dense vectors, HNSW (disabled here), payload, and id tracker.
    "qdrant_vector_overhead_factor": 1.20,
    "qdrant_payload_bytes_per_vector": 256,
    "qdrant_payload_overhead_factor": 1.50,
    "qdrant_id_tracker_bytes_per_vector": 52,
    # PostgreSQL stores authoritative vector blobs plus relational rows and
    # indexes.  The factors are explicit, configurable estimates, not promises.
    "pg_relation_index_overhead_factor": 1.35,
    "node_row_bytes": 256,
    "edge_row_bytes": 128,
    "chunk_meta_row_bytes": 128,
    "doc_meta_row_bytes": 256,
    "vector_meta_row_bytes": 128,
    "backup_copies": 1.0,
    "temp_fraction_of_persistent": 0.10,
    "temp_min_gb": 0.5,
    "safety_disk_gb": 2.0,
    "memory_reserve_gb": 2.0,
    "batch_working_multiplier": 3.0,
    "cold_mmap_cache_fraction_of_vectors": 0.05,
}


def gib(value: int | float) -> float:
    return round(float(value) / GIB, 4)


def estimate_capacity(
    stage: StageConfig, config: dict[str, Any] | None = None
) -> dict[str, Any]:
    cfg = dict(DEFAULT_CAPACITY_CONFIG)
    if config:
        cfg.update(config)

    vector_raw = stage.vectors * stage.dim * 4
    qdrant_vectors = int(round(vector_raw * cfg["qdrant_vector_overhead_factor"]))
    qdrant_payload = int(
        round(
            stage.vectors
            * cfg["qdrant_payload_bytes_per_vector"]
            * cfg["qdrant_payload_overhead_factor"]
        )
    )
    qdrant_id_tracker = stage.vectors * cfg["qdrant_id_tracker_bytes_per_vector"]
    qdrant_total = qdrant_vectors + qdrant_payload + qdrant_id_tracker

    original_text = (
        stage.docs * stage.body_bytes + stage.chunks * stage.chunk_bytes
    )
    relational_rows = (
        stage.nodes * cfg["node_row_bytes"]
        + stage.edges * cfg["edge_row_bytes"]
        + stage.chunks * cfg["chunk_meta_row_bytes"]
        + stage.docs * cfg["doc_meta_row_bytes"]
        + stage.vectors * cfg["vector_meta_row_bytes"]
    )
    pg_relational = int(
        round((relational_rows + original_text) * cfg["pg_relation_index_overhead_factor"])
    )
    pg_vectors = vector_raw
    pg_total = pg_vectors + pg_relational

    persistent = pg_total + qdrant_total
    temp = max(
        int(cfg["temp_min_gb"] * GIB),
        int(round(persistent * cfg["temp_fraction_of_persistent"])),
    )
    backup = int(round(persistent * cfg["backup_copies"]))
    safety_disk = int(round(cfg["safety_disk_gb"] * GIB))
    required_disk = persistent + temp + backup + safety_disk

    batch_working = int(
        stage.vector_batch_size * stage.dim * 4 * cfg["batch_working_multiplier"]
        + 64 * MIB
    )
    reserve = int(round(cfg["memory_reserve_gb"] * GIB))
    cached_ram = qdrant_vectors + qdrant_payload * 3 + qdrant_id_tracker
    cached_memory = cached_ram + batch_working + reserve
    cold_memory = (
        int(round(vector_raw * cfg["cold_mmap_cache_fraction_of_vectors"]))
        + batch_working
        + reserve
    )
    required_memory = cached_memory if stage.memory_mode == "cached" else cold_memory

    def sizes(component_bytes: int) -> dict[str, Any]:
        return {"bytes": int(component_bytes), "gib": gib(component_bytes)}

    return {
        "stage": stage.name,
        "counts": {
            "docs": stage.docs,
            "chunks": stage.chunks,
            "nodes": stage.nodes,
            "edges": stage.edges,
            "vectors": stage.vectors,
            "dim": stage.dim,
        },
        "assumptions": cfg,
        "components": {
            "vector_single_copy": sizes(vector_raw),
            "pg_vector_blob_copy": sizes(pg_vectors),
            "qdrant_vector_storage": sizes(qdrant_vectors),
            "qdrant_payload": sizes(qdrant_payload),
            "qdrant_id_tracker": sizes(qdrant_id_tracker),
            "original_text": sizes(original_text),
            "pg_relational_and_indexes": sizes(pg_relational),
            "pg_total": sizes(pg_total),
            "qdrant_total": sizes(qdrant_total),
            "persistent": sizes(persistent),
            "backup_snapshot_copy": sizes(backup),
            "temp_working": sizes(temp),
            "disk_safety_margin": sizes(safety_disk),
            "required_disk": sizes(required_disk),
            "batch_working_set": sizes(batch_working),
            "memory_reserve": sizes(reserve),
            "qdrant_cached_ram": sizes(cached_ram),
            "required_memory_cached": sizes(cached_memory),
            "required_memory_cold": sizes(cold_memory),
            "required_memory": sizes(required_memory),
        },
        "memory_mode": stage.memory_mode,
        "vector_single_copy_gib": gib(vector_raw),
    }


def run_preflight(
    stage: StageConfig,
    output_dir: Path,
    *,
    min_free_disk_gb: float | None = None,
    min_free_memory_gb: float | None = None,
    capacity_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    capacity = estimate_capacity(stage, capacity_config)
    disk = disk_usage(Path(output_dir))
    memory = host_memory()

    required_disk = capacity["components"]["required_disk"]["bytes"]
    required_memory = capacity["components"]["required_memory"]["bytes"]
    checks: list[dict[str, Any]] = []
    reasons: list[str] = []
    warnings: list[str] = []

    disk_ok = disk["free_bytes"] >= required_disk
    checks.append(
        {
            "name": "disk_for_estimated_working_set",
            "ok": disk_ok,
            "free_bytes": disk["free_bytes"],
            "free_gib": gib(disk["free_bytes"]),
            "required_bytes": required_disk,
            "required_gib": gib(required_disk),
        }
    )
    if not disk_ok:
        reasons.append(
            f"insufficient disk: free {gib(disk['free_bytes'])} GiB < "
            f"required {gib(required_disk)} GiB"
        )
    if min_free_disk_gb is not None:
        override_bytes = int(float(min_free_disk_gb) * GIB)
        ok = disk["free_bytes"] >= override_bytes
        checks.append(
            {
                "name": "disk_min_free_override",
                "ok": ok,
                "free_bytes": disk["free_bytes"],
                "required_bytes": override_bytes,
                "required_gib": round(float(min_free_disk_gb), 4),
            }
        )
        if not ok:
            reasons.append(
                f"insufficient disk: free {gib(disk['free_bytes'])} GiB < "
                f"configured minimum {float(min_free_disk_gb):.4f} GiB"
            )

    memory_ok = memory["available_bytes"] >= required_memory
    checks.append(
        {
            "name": "memory_for_estimated_working_set",
            "ok": memory_ok,
            "available_bytes": memory["available_bytes"],
            "available_gib": gib(memory["available_bytes"]),
            "host_total_bytes": memory["total_bytes"],
            "host_total_gib": gib(memory["total_bytes"]),
            "required_bytes": required_memory,
            "required_gib": gib(required_memory),
            "memory_mode": stage.memory_mode,
        }
    )
    if not memory_ok:
        reasons.append(
            f"insufficient memory: available {gib(memory['available_bytes'])} GiB < "
            f"required {gib(required_memory)} GiB ({stage.memory_mode} mode)"
        )
    if min_free_memory_gb is not None:
        override_bytes = int(float(min_free_memory_gb) * GIB)
        ok = memory["available_bytes"] >= override_bytes
        checks.append(
            {
                "name": "memory_min_free_override",
                "ok": ok,
                "available_bytes": memory["available_bytes"],
                "required_bytes": override_bytes,
                "required_gib": round(float(min_free_memory_gb), 4),
            }
        )
        if not ok:
            reasons.append(
                f"insufficient memory: available {gib(memory['available_bytes'])} GiB < "
                f"configured minimum {float(min_free_memory_gb):.4f} GiB"
            )

    cached_required = capacity["components"]["required_memory_cached"]["bytes"]
    cached_feasible = memory["available_bytes"] >= cached_required
    if stage.memory_mode != "cached" and not cached_feasible:
        warnings.append(
            "Qdrant cached-tier vectors would require "
            f"{gib(cached_required)} GiB RAM, above available "
            f"{gib(memory['available_bytes'])} GiB; cold tier is an assumption "
            "that requires explicit approval and validation before a heavy run"
        )
    if stage.heavy_stage:
        warnings.append(
            "heavy stage (large/full): dry-run/capacity estimate only unless "
            "explicitly enabled; full raw results must not be reported before a "
            "managed job actually completes"
        )

    feasible = all(bool(check["ok"]) for check in checks)
    result = {
        "format_version": "kemo-bench-preflight-v1",
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "stage": stage.name,
        "output_dir": str(Path(output_dir).resolve()),
        "capacity": capacity,
        "observed": {
            "disk": disk,
            "host_memory": memory,
        },
        "thresholds": {
            "min_free_disk_gb_override": min_free_disk_gb,
            "min_free_memory_gb_override": min_free_memory_gb,
            "memory_mode": stage.memory_mode,
            "cached_memory_feasible": cached_feasible,
        },
        "checks": checks,
        "feasible": feasible,
        "reasons": reasons,
        "warnings": warnings,
    }
    return result


def write_preflight(path: Path, result: dict[str, Any]) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
