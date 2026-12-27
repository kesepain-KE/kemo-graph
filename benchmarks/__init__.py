"""kemo-graph 3.0.0 Heavy deterministic benchmark harness.

This package only contains benchmark apparatus, fixtures and documentation.
It does not import or modify application core source code.
"""

from __future__ import annotations

HARNESS_VERSION = "3.0.0-bench.1"
BASE_SEED = 20261225
BENCH_SCHEMA_PREFIX = "kemo_bench_"
BENCH_COLLECTION_PREFIX = "kemo_bench_"
DEFAULT_PG_DSN = "postgresql://kemo_test@127.0.0.1:55433/kemo_graph_test"
DEFAULT_QDRANT_URL = "http://172.31.242.173:56335"
