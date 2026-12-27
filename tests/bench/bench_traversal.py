"""Run: python tests/bench/bench_traversal.py > .agent/traversal-50k.json"""

import json
import math
import platform
import random
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.graph import GraphEngine
from core.settings import AppConfig
from core.storage import connect_graph


def main():
    size, seed = 50_000, 20261225
    rng = random.Random(seed)
    with TemporaryDirectory() as temp:
        settings = AppConfig(log_dir=temp)
        engine = GraphEngine(temp, settings=settings)
        with closing(connect_graph(engine.paths)) as db, db:
            db.executemany(
                "INSERT INTO nodes(node_id, keyword, summary) VALUES (?,?,?)",
                ((str(i), f"node{i}", "synthetic") for i in range(size)),
            )
            db.executemany(
                "INSERT INTO edges(edge_id, source_node_id, relation, target_node_id, weight) "
                "VALUES (?, '0', 'spoke', ?, ?)",
                ((f"s{i}", str(i), rng.random()) for i in range(1, size)),
            )
            db.executemany(
                "INSERT INTO edges(edge_id, source_node_id, relation, target_node_id, weight) "
                "VALUES (?, ?, 'next', ?, ?)",
                ((f"r{i}", str(i), str(i % (size - 1) + 1), rng.random()) for i in range(1, size)),
            )
        report = {
            "os": platform.platform(), "cpu": platform.processor(),
            "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "nodes": size, "edges": 2 * (size - 1), "hub_out": size - 1, "seed": seed,
            "operation": "expand_from_nodes(['0'], depth=2, direction='both')",
            "warmup": 5, "runs": 100, "parallelism": 1,
            "cache": "warm OS, new Lite connection per invocation",
            "profiles": {},
        }
        for profile in ("fast", "standard", "deep"):
            settings.graph_traversal.profile = profile
            statements, edge_ids = [], []

            def observe(paths):
                conn = connect_graph(paths)

                def row_factory(cursor, data):
                    if cursor.description[0][0] == "position":
                        edge_ids.append(data[1])
                    return sqlite3.Row(cursor, data)

                conn.row_factory = row_factory
                conn.set_trace_callback(lambda sql: statements.append(sql) if "AS position" in sql else None)
                return conn

            def run():
                return engine.expand_from_nodes(["0"], depth=2, direction="both")

            with patch("core.graph.engine.connect_graph", observe):
                result = run()
            plans = set()
            with closing(connect_graph(engine.paths)) as db:
                for sql in statements:
                    plans.update(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql))
            assert not any("TEMP B-TREE" in line or "SCAN e" in line for line in plans)
            assert len(edge_ids) == result.stats["candidate_edges"]
            assert result.stats["truncated"]
            budget = settings.graph_traversal.budget
            assert result.stats["visited_nodes"] == len(result[0]) + 1 <= budget.max_nodes
            assert result.stats["visited_edges"] == len(result[1]) <= len(edge_ids) <= budget.max_edges
            assert result.stats["visited_paths"] <= budget.max_paths
            assert result.stats["context_tokens"] <= budget.context_tokens
            for _ in range(report["warmup"]):
                run()
            samples = []
            for _ in range(report["runs"]):
                start = perf_counter_ns()
                actual = run()
                samples.append((perf_counter_ns() - start) / 1e6)
                assert actual == result and actual.stats == result.stats
            report["profiles"][profile] = {
                **result.stats, "neighbor_sql_count": len(statements),
                "sqlite_neighbor_rows": len(edge_ids), "unique_edge_ids": len(set(edge_ids)),
                "plans": sorted(plans), "p95_ms": sorted(samples)[math.ceil(len(samples) * 0.95) - 1],
                "samples_ms": samples,
            }
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
