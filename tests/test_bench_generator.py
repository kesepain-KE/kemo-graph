from __future__ import annotations

import hashlib

import numpy as np

from benchmarks.generator import (
    chunk_batch,
    chunk_id,
    dataset_fingerprint,
    edge_batch,
    edge_spec,
    node_batch,
    node_id,
    node_keyword,
    source_batch,
    source_id,
    stable_uuid,
    vector_array,
    vector_batch,
)
from benchmarks.stages import STAGES, get_stage


def test_stage_capacity_counts():
    assert STAGES["full"].docs == 200_000
    assert STAGES["full"].chunks == 2_000_000
    assert STAGES["full"].nodes == 1_000_000
    assert STAGES["full"].edges == 10_000_000
    assert STAGES["full"].vectors == 3_000_000
    assert STAGES["full"].dim == 4096
    assert STAGES["small"].nodes == 1520
    assert STAGES["small"].edges == 1632
    assert STAGES["small"].vectors == 821
    assert get_stage("medium").nodes == 10_000


def test_stable_ids_and_text_are_deterministic():
    stage = get_stage("smoke")
    assert stable_uuid(20261225, "smoke", "node", 3) == stable_uuid(
        20261225, "smoke", "node", 3
    )
    assert stable_uuid(20261225, "smoke", "node", 3) != stable_uuid(
        20261226, "smoke", "node", 3
    )
    assert len(source_id(20261225, "smoke", 0)) == 36
    first = source_batch(stage, 20261225, 0)
    second = source_batch(stage, 20261225, 0)
    assert [r["source_id"] for r in first.records] == [
        r["source_id"] for r in second.records
    ]
    assert all(len(r["body"].encode("utf-8")) == stage.body_bytes for r in first.records)
    assert all(
        hashlib.sha256(r["body"].encode("utf-8")).hexdigest() == r["content_hash"]
        for r in first.records
    )


def test_chunk_and_edge_generation_is_batch_independent():
    stage = get_stage("smoke")
    all_chunks = []
    for batch_index in range((stage.chunks + stage.batch_size - 1) // stage.batch_size):
        all_chunks.extend(chunk_batch(stage, 20261225, batch_index).records)
    assert [r["chunk_id"] for r in all_chunks] == [
        chunk_id(20261225, "smoke", i) for i in range(stage.chunks)
    ]
    # Independent batch call matches its slice of the full sequence.
    assert chunk_batch(stage, 20261225, 3).records == all_chunks[
        3 * stage.batch_size : 4 * stage.batch_size
    ]

    edges = []
    for batch_index in range((stage.edges + stage.batch_size - 1) // stage.batch_size):
        edges.extend(edge_batch(stage, 20261225, batch_index).records)
    assert len(edges) == stage.edges
    unique_keys = {
        (r["source_node_id"], r["relation"], r["target_node_id"]) for r in edges
    }
    assert len(unique_keys) == stage.edges
    assert all(r["edge_id"] for r in edges)


def test_edge_spec_supernode_and_cycle():
    stage = get_stage("smoke")
    source, relation, target = edge_spec(stage, 0)
    assert (source, target) == (0, 1)
    hub_edges = [edge_spec(stage, i) for i in range(stage.nodes, stage.edges)]
    assert any(source == 0 or target == 0 for source, _rel, target in hub_edges)
    assert all(source == 0 or target == 0 for source, _rel, target in hub_edges)


def test_node_keyword_duplicate_pattern():
    keywords = [node_keyword(i) for i in range(25)]
    assert keywords[3] == keywords[4]
    assert keywords[8] == keywords[9]
    assert len(set(keywords)) == 20
    node = node_batch(get_stage("smoke"), 20261225, 0).records[0]
    assert node["node_id"] == node_id(20261225, "smoke", 0)
    assert node["keyword"] == node_keyword(0)


def test_vectors_are_deterministic_float32_and_not_normalized():
    stage = get_stage("smoke")
    a = vector_array(stage, 20261225, 7)
    b = vector_array(stage, 20261225, 7)
    c = vector_array(stage, 20261225, 8)
    assert a.dtype == np.float32
    assert a.shape == (stage.dim,)
    assert np.array_equal(a, b)
    assert not np.array_equal(a, c)
    # Raw normal values are not unit-normalized.
    assert abs(float(np.linalg.norm(a)) - 1.0) > 1.0
    batch = vector_batch(stage, 20261225, 2)
    assert len(batch.records) == stage.vector_batch_size
    record = batch.records[0]
    assert len(record["blob"]) == stage.dim * 4
    assert record["vector_id"] == 2 * stage.vector_batch_size + 1
    assert record["chunk_id"] == chunk_id(
        20261225, "smoke", record["index"] % stage.chunks
    )


def test_dataset_fingerprint_is_stable_and_records_seed():
    stage = get_stage("small")
    first = dataset_fingerprint(stage, 20261225)
    second = dataset_fingerprint(stage, 20261225)
    assert first == second
    assert first["seed"] == 20261225
    assert first["counts"]["nodes"] == stage.nodes
    assert first["vector_space"]["dimensions"] == 4096
    assert first["vector_space"]["metric"] == "Dot"
    assert first["vector_space"]["normalization"] == "none"
    assert len(first["fingerprint_sha256"]) == 64
    assert dataset_fingerprint(stage, 20261226)["fingerprint_sha256"] != first[
        "fingerprint_sha256"
    ]
