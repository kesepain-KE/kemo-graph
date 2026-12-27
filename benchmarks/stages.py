"""Frozen staged workload definitions.

The stages are intentionally small by default.  ``large`` and ``full`` are
heavy stages and the CLI refuses to generate them without both an explicit
``--allow-heavy-stage`` flag and a passing resource preflight.  They are
normally exercised only through ``--dry-run``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


GIB = 1024 ** 3
MIB = 1024 ** 2


@dataclass(frozen=True)
class StageConfig:
    name: str
    docs: int
    chunks: int
    nodes: int
    edges: int
    vectors: int
    dim: int = 4096
    batch_size: int = 128
    vector_batch_size: int = 128
    query_samples: int = 30
    cold_samples: int = 5
    concurrency: tuple[int, ...] = (1, 4)
    body_bytes: int = 1024
    chunk_bytes: int = 512
    fault_injection: bool = False
    soak_seconds: float = 0.0
    memory_mode: str = "cached"
    heavy_stage: bool = False

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["concurrency"] = list(self.concurrency)
        return data


STAGES: dict[str, StageConfig] = {
    "smoke": StageConfig(
        name="smoke",
        docs=24,
        chunks=120,
        nodes=80,
        edges=320,
        vectors=120,
        dim=4096,
        batch_size=16,
        vector_batch_size=16,
        query_samples=20,
        cold_samples=3,
        concurrency=(1, 2),
        fault_injection=True,
        soak_seconds=3.0,
        memory_mode="cached",
    ),
    "small": StageConfig(
        name="small",
        docs=762,
        chunks=821,
        nodes=1520,
        edges=1632,
        vectors=821,
        dim=4096,
        batch_size=128,
        vector_batch_size=128,
        query_samples=30,
        cold_samples=5,
        concurrency=(1, 4),
        fault_injection=True,
        memory_mode="cached",
    ),
    "medium": StageConfig(
        name="medium",
        docs=2000,
        chunks=10000,
        nodes=10000,
        edges=10737,
        vectors=10000,
        dim=4096,
        batch_size=512,
        vector_batch_size=256,
        query_samples=50,
        cold_samples=5,
        concurrency=(1, 4),
        fault_injection=False,
        memory_mode="cached",
    ),
    "large": StageConfig(
        name="large",
        docs=50000,
        chunks=500000,
        nodes=200000,
        edges=1000000,
        vectors=500000,
        dim=4096,
        batch_size=512,
        vector_batch_size=512,
        query_samples=100,
        cold_samples=10,
        concurrency=(1, 8),
        memory_mode="cold",
        heavy_stage=True,
    ),
    "full": StageConfig(
        name="full",
        docs=200000,
        chunks=2000000,
        nodes=1000000,
        edges=10000000,
        vectors=3000000,
        dim=4096,
        batch_size=512,
        vector_batch_size=512,
        query_samples=200,
        cold_samples=10,
        concurrency=(1, 8),
        memory_mode="cold",
        heavy_stage=True,
    ),
}

STAGE_ORDER = ("smoke", "small", "medium", "large", "full")


def get_stage(name: str) -> StageConfig:
    try:
        return STAGES[name]
    except KeyError as exc:
        raise ValueError(f"unknown stage: {name}") from exc
