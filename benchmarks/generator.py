"""Deterministic, resumable synthetic data generator.

Every identifier, text block and vector is a pure function of
(seed, stage, kind, index).  Batches can therefore be regenerated or skipped
in any order without changing bytes, which makes ``--resume`` deterministic.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import dataclass
from typing import Any, Iterator

import numpy as np

from . import HARNESS_VERSION
from .stages import StageConfig


_WORDS = (
    "alpha beta gamma delta epsilon zeta eta theta iota kappa lambda mu nu xi "
    "omicron pi rho sigma tau upsilon phi chi psi omega"
).split()
_PATTERN = " ".join(_WORDS) + " "


def _stage_tag(stage: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(stage.encode("utf-8"), digest_size=8).digest(), "little"
    )


def _namespace_tag(namespace: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(namespace.encode("utf-8"), digest_size=8).digest(), "little"
    )


def stable_uuid(seed: int, stage: str, kind: str, index: int) -> str:
    digest = hashlib.blake2b(
        f"{seed}|{stage}|{kind}|{index}".encode("utf-8"), digest_size=16
    ).hexdigest()
    return f"{digest[0:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"


def source_id(seed: int, stage: str, index: int) -> str:
    return stable_uuid(seed, stage, "source", index)


def chunk_id(seed: int, stage: str, index: int) -> str:
    return stable_uuid(seed, stage, "chunk", index)


def node_id(seed: int, stage: str, index: int) -> str:
    return stable_uuid(seed, stage, "node", index)


def edge_id(seed: int, stage: str, index: int) -> str:
    return stable_uuid(seed, stage, "edge", index)


def fault_id(seed: int, stage: str, kind: str, index: int) -> str:
    return stable_uuid(seed, stage, f"fault-{kind}", index)


def doc_index_for_chunk(stage: StageConfig, chunk_index: int) -> int:
    return chunk_index % stage.docs


def chunk_ordinal_for_chunk(stage: StageConfig, chunk_index: int) -> int:
    return chunk_index // stage.docs


def node_keyword(index: int) -> str:
    """Deterministic keyword with a controlled duplicate pattern (every 5th)."""

    group = index - 1 if index > 0 and index % 5 == 4 else index
    return f"entity-{group:07d}"


def edge_spec(stage: StageConfig, index: int) -> tuple[int, str, int]:
    """Return (source_node_index, relation, target_node_index).

    The first ``nodes`` edges form a directed cycle.  Remaining edges are
    concentrated on node 0 (the supernode) in both directions, with relation
    groups keeping the heavy-schema unique key unique.
    """

    n = stage.nodes
    if n <= 0:
        raise ValueError("stage must have at least one node")
    if index < n:
        return index, f"rel-{index % 7}", (index + 1) % n
    j = index - n
    if n == 1:
        return 0, f"rel-hub-{j}", 0
    target = 1 + (j % (n - 1))
    group = j // (n - 1)
    if j % 2 == 0:
        return 0, f"rel-hub-{group}", target
    return target, f"rel-hub-{group}", 0


def synthetic_text(
    seed: int, stage: str, kind: str, index: int, size_bytes: int
) -> str:
    """ASCII text of exactly ``size_bytes`` bytes (unless size is tiny)."""

    size_bytes = max(0, int(size_bytes))
    digest = hashlib.blake2b(
        f"{seed}|{stage}|{kind}|{index}".encode("utf-8"), digest_size=8
    ).hexdigest()
    prefix = f"{kind}-{index:08d}-{digest} "
    if len(prefix) >= size_bytes:
        return prefix[:size_bytes]
    remaining = size_bytes - len(prefix)
    offset = (index * 7 + seed) % len(_PATTERN)
    rotated = _PATTERN[offset:] + _PATTERN[:offset]
    repeats = remaining // len(rotated) + 1
    return prefix + (rotated * repeats)[:remaining]


def iso_timestamp(seed: int, index: int) -> str:
    # Deterministic UTC-looking timestamp without depending on wall clock.
    seconds = (seed + index * 13) % 86400
    hour, remainder = divmod(seconds, 3600)
    minute, second = divmod(remainder, 60)
    return f"2026-12-25T{hour:02d}:{minute:02d}:{second:02d}.000000+00:00"


@dataclass
class Batch:
    kind: str
    index: int
    start: int
    end: int
    records: list[dict[str, Any]]


def batch_ranges(count: int, batch_size: int) -> list[tuple[int, int]]:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    return [(start, min(count, start + batch_size)) for start in range(0, count, batch_size)]


def num_batches(count: int, batch_size: int) -> int:
    return (count + batch_size - 1) // batch_size


def source_batch(stage: StageConfig, seed: int, batch_index: int) -> Batch:
    start, end = _range_for(stage.docs, stage.batch_size, batch_index)
    records = []
    for index in range(start, end):
        sid = source_id(seed, stage.name, index)
        body = synthetic_text(seed, stage.name, "source", index, stage.body_bytes)
        content_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
        relative = f"bodies/{sid}.txt"
        records.append(
            {
                "index": index,
                "source_id": sid,
                "body": body,
                "content_hash": content_hash,
                "relative_path": relative,
                "original_path": f"/synthetic/{stage.name}/{relative}",
                "path_hash": hashlib.sha256(
                    f"{stage.name}:{relative}".encode("utf-8")
                ).hexdigest(),
                "created_at": iso_timestamp(seed, index),
            }
        )
    return Batch("sources", batch_index, start, end, records)


def chunk_batch(stage: StageConfig, seed: int, batch_index: int) -> Batch:
    start, end = _range_for(stage.chunks, stage.batch_size, batch_index)
    records = []
    for index in range(start, end):
        cid = chunk_id(seed, stage.name, index)
        doc_index = doc_index_for_chunk(stage, index)
        content = synthetic_text(seed, stage.name, "chunk", index, stage.chunk_bytes)
        records.append(
            {
                "index": index,
                "chunk_id": cid,
                "source_id": source_id(seed, stage.name, doc_index),
                "content": content,
                "chunk_index": chunk_ordinal_for_chunk(stage, index),
                "token_count": max(1, stage.chunk_bytes // 5),
                "created_at": iso_timestamp(seed, index),
            }
        )
    return Batch("chunks", batch_index, start, end, records)


def node_batch(stage: StageConfig, seed: int, batch_index: int) -> Batch:
    start, end = _range_for(stage.nodes, stage.batch_size, batch_index)
    records = []
    for index in range(start, end):
        nid = node_id(seed, stage.name, index)
        keyword = node_keyword(index)
        summary = synthetic_text(seed, stage.name, "node-summary", index, 128)
        aliases = json.dumps([f"alias-{index:07d}", f"alias-{index:07d}-alt"])
        tags = json.dumps(["synthetic", f"bucket-{index % 17}"])
        records.append(
            {
                "index": index,
                "node_id": nid,
                "keyword": keyword,
                "summary": summary,
                "aliases": aliases,
                "tags": tags,
                "weight": 1.0,
                "ref_count": 1 + (index % 13),
                "created_at": iso_timestamp(seed, index),
                "updated_at": iso_timestamp(seed, index),
            }
        )
    return Batch("nodes", batch_index, start, end, records)


def edge_batch(stage: StageConfig, seed: int, batch_index: int) -> Batch:
    start, end = _range_for(stage.edges, stage.batch_size, batch_index)
    records = []
    for index in range(start, end):
        source_idx, relation, target_idx = edge_spec(stage, index)
        records.append(
            {
                "index": index,
                "edge_id": edge_id(seed, stage.name, index),
                "source_node_id": node_id(seed, stage.name, source_idx),
                "relation": relation,
                "target_node_id": node_id(seed, stage.name, target_idx),
                "weight": 1.0,
                "support_count": 1,
                "created_at": iso_timestamp(seed, index),
            }
        )
    return Batch("edges", batch_index, start, end, records)


def vector_array(
    stage: StageConfig, seed: int, index: int, namespace: str = "vector"
) -> np.ndarray:
    """Deterministic Float32 vector (raw values, no normalization)."""

    sequence = np.random.SeedSequence(
        [int(seed), _stage_tag(stage.name), _namespace_tag(namespace), int(index)]
    )
    generator = np.random.Generator(np.random.PCG64(sequence))
    return generator.standard_normal(stage.dim).astype(np.float32)


def query_vector(stage: StageConfig, seed: int, query_index: int) -> np.ndarray:
    return vector_array(stage, seed, query_index, namespace="query")


def updated_vector(stage: StageConfig, seed: int, vector_id: int) -> np.ndarray:
    return vector_array(stage, seed, vector_id, namespace="update")


def vector_batch(stage: StageConfig, seed: int, batch_index: int) -> Batch:
    start, end = _range_for(stage.vectors, stage.vector_batch_size, batch_index)
    records = []
    for index in range(start, end):
        vector_id = index + 1
        chunk_index = index % stage.chunks
        doc_index = doc_index_for_chunk(stage, chunk_index)
        array = vector_array(stage, seed, index)
        records.append(
            {
                "index": index,
                "vector_id": vector_id,
                "chunk_id": chunk_id(seed, stage.name, chunk_index),
                "source_id": source_id(seed, stage.name, doc_index),
                "vector": array,
                "blob": array.astype("<f4", copy=False).tobytes(),
            }
        )
    return Batch("vectors", batch_index, start, end, records)


def _range_for(count: int, batch_size: int, batch_index: int) -> tuple[int, int]:
    if batch_index < 0:
        raise ValueError("batch_index must be >= 0")
    start = batch_index * batch_size
    if start >= count and count > 0:
        raise IndexError(f"batch {batch_index} outside count {count}")
    return start, min(count, start + batch_size)


def iter_batches(
    stage: StageConfig, seed: int, kind: str
) -> Iterator[Batch]:
    if kind == "sources":
        count, size = stage.docs, stage.batch_size
        factory = source_batch
    elif kind == "chunks":
        count, size = stage.chunks, stage.batch_size
        factory = chunk_batch
    elif kind == "nodes":
        count, size = stage.nodes, stage.batch_size
        factory = node_batch
    elif kind == "edges":
        count, size = stage.edges, stage.batch_size
        factory = edge_batch
    elif kind == "vectors":
        count, size = stage.vectors, stage.vector_batch_size
        factory = vector_batch
    else:
        raise ValueError(f"unknown batch kind: {kind}")
    for batch_index in range(num_batches(count, size)):
        yield factory(stage, seed, batch_index)


def sample_query_indices(count: int, samples: int, seed: int) -> list[int]:
    if count <= 0:
        return []
    samples = max(1, int(samples))
    rng = random.Random(seed ^ (count << 16))
    # Spread samples deterministically; allow repeats if samples > count.
    return [rng.randrange(count) for _ in range(samples)]


def dataset_fingerprint(stage: StageConfig, seed: int) -> dict[str, Any]:
    samples: dict[str, Any] = {}
    if stage.docs:
        samples["source_first"] = source_id(seed, stage.name, 0)
        samples["source_last"] = source_id(seed, stage.name, stage.docs - 1)
    if stage.chunks:
        samples["chunk_first"] = chunk_id(seed, stage.name, 0)
        samples["chunk_last"] = chunk_id(seed, stage.name, stage.chunks - 1)
    if stage.nodes:
        samples["node_first"] = node_id(seed, stage.name, 0)
        samples["node_last"] = node_id(seed, stage.name, stage.nodes - 1)
        samples["node_keyword_first"] = node_keyword(0)
        samples["node_keyword_last"] = node_keyword(stage.nodes - 1)
    if stage.edges:
        samples["edge_first"] = edge_id(seed, stage.name, 0)
        samples["edge_last"] = edge_id(seed, stage.name, stage.edges - 1)
    if stage.vectors:
        first_vector = vector_array(stage, seed, 0)
        last_vector = vector_array(stage, seed, stage.vectors - 1)
        samples["vector_first_sha256"] = hashlib.sha256(
            first_vector.astype("<f4", copy=False).tobytes()
        ).hexdigest()
        samples["vector_last_sha256"] = hashlib.sha256(
            last_vector.astype("<f4", copy=False).tobytes()
        ).hexdigest()
        samples["vector_first_norm"] = round(float(np.linalg.norm(first_vector)), 6)
        samples["vector_last_norm"] = round(float(np.linalg.norm(last_vector)), 6)
    payload = {
        "harness_version": HARNESS_VERSION,
        "stage": stage.as_dict(),
        "seed": int(seed),
        "samples": samples,
    }
    fingerprint = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return {
        "format_version": "kemo-bench-dataset-v1",
        "generator": "benchmarks.generator",
        "seed": int(seed),
        "stage": stage.name,
        "counts": {
            "docs": stage.docs,
            "chunks": stage.chunks,
            "nodes": stage.nodes,
            "edges": stage.edges,
            "vectors": stage.vectors,
            "dim": stage.dim,
        },
        "vector_space": {
            "model_name": "synthetic-deterministic-pcg64",
            "dimensions": stage.dim,
            "metric": "Dot",
            "normalization": "none",
            "dtype": "float32",
            "generation": "numpy PCG64 SeedSequence(seed, stage, namespace, index)",
        },
        "body_bytes": stage.body_bytes,
        "chunk_bytes": stage.chunk_bytes,
        "samples": samples,
        "fingerprint_sha256": fingerprint,
    }
