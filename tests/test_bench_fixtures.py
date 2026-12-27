from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchmarks.qdrant_store import validate_collection_name
from benchmarks.quality import validate_quality_dataset, validate_rankings
from benchmarks.schema_pg import validate_pg_dsn, validate_schema_name
from benchmarks.stages import STAGE_ORDER, STAGES
from benchmarks.workloads import make_resource_names


ROOT = Path(__file__).resolve().parents[1]


def test_all_json_fixtures_parse():
    json_files = sorted((ROOT / "fixtures").rglob("*.json"))
    assert json_files
    for path in json_files:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        assert value is not None


def test_quality_fixtures_validate():
    labeled = ROOT / "fixtures" / "labeled"
    dataset = json.loads((labeled / "quality_smoke.json").read_text(encoding="utf-8"))
    validate_quality_dataset(dataset)
    validate_rankings(
        json.loads((labeled / "quality_smoke_baseline.json").read_text(encoding="utf-8")),
        dataset,
    )
    validate_rankings(
        json.loads((labeled / "quality_smoke_candidate.json").read_text(encoding="utf-8")),
        dataset,
    )


def test_stage_configs_and_order():
    assert STAGE_ORDER == ("smoke", "small", "medium", "large", "full")
    for name in STAGE_ORDER:
        stage = STAGES[name]
        assert stage.name == name
        assert stage.dim == 4096
        assert stage.docs > 0
        assert stage.chunks > 0
        assert stage.nodes > 0
        assert stage.edges > 0
        assert stage.vectors > 0
        assert stage.batch_size > 0
        assert stage.vector_batch_size > 0
    assert STAGES["large"].heavy_stage is True
    assert STAGES["full"].heavy_stage is True
    assert STAGES["smoke"].heavy_stage is False


def test_resource_names_and_safety_guards():
    schema, collection = make_resource_names("smoke", "Run-2026/12/25 test")
    assert schema.startswith("kemo_bench_smoke_")
    assert collection == schema
    assert len(schema) <= 63
    validate_schema_name(schema)
    validate_collection_name(collection)
    with pytest.raises(ValueError):
        validate_schema_name("public")
    with pytest.raises(ValueError):
        validate_collection_name("kemo_heavy_smoke_20261225")
    with pytest.raises(ValueError):
        validate_pg_dsn("postgresql://kemo_test@127.0.0.1:55433/other_db")
    with pytest.raises(ValueError):
        validate_pg_dsn("postgresql://kemo_test@10.0.0.5:55433/kemo_graph_test")
    assert validate_pg_dsn(
        "postgresql://kemo_test@127.0.0.1:55433/kemo_graph_test"
    ).endswith("kemo_graph_test")


def test_environment_fixture_has_image_digests():
    env = json.loads(
        (ROOT / "fixtures" / "config" / "environment.json").read_text(encoding="utf-8")
    )
    assert env["postgres_image"] == "postgres:18.7-bookworm"
    assert env["postgres_digest"].startswith("postgres@sha256:")
    assert env["qdrant_image"] == "qdrant/qdrant:v1.21.0"
    assert env["qdrant_digest"].startswith("qdrant/qdrant@sha256:")
