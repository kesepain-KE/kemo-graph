"""Child process that commits a row and exits abruptly before index projection."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .fault_injection import insert_fault_record
from .stages import get_stage
from .workloads import PgFactory


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pg-dsn", required=True)
    parser.add_argument("--schema", required=True)
    parser.add_argument("--stage", required=True)
    parser.add_argument("--seed", type=int, required=True)
    parser.add_argument("--kind", default="interrupt")
    parser.add_argument("--index", type=int, default=2)
    parser.add_argument("--vector-id", type=int, required=True)
    args = parser.parse_args()
    stage = get_stage(args.stage)
    factory = PgFactory(args.pg_dsn, args.schema, app_name="kemo-bench-fault-child")
    record = insert_fault_record(
        factory,
        stage,
        args.seed,
        kind=args.kind,
        index=args.index,
        vector_id=args.vector_id,
    )
    marker = {
        "marker": "committed-before-exit",
        "source_id": record["source_id"],
        "chunk_id": record["chunk_id"],
        "vector_id": record["vector_id"],
        "pid": os.getpid(),
    }
    print(json.dumps(marker, ensure_ascii=False), flush=True)
    # Simulate an abrupt process interruption after the DB commit and before
    # any Qdrant projection.  No cleanup or atexit hooks should run.
    os._exit(17)


if __name__ == "__main__":
    main()
