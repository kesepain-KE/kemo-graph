"""python tests/bench/bench_evidence_recall.py > .agent/recall-200k.json"""

from pathlib import Path
import json
import os
import platform
import random
import sqlite3
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from core.graph import Entity, GraphEngine
from core.settings import AppConfig
from core.storage.node_terms import migrate_terms
from core.storage.schema import GRAPH_SCHEMA


def main():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(GRAPH_SCHEMA)
    migrate_terms(db)
    start = perf_counter()
    with db:
        db.executemany(
            "INSERT INTO nodes(node_id,keyword,summary,aliases) VALUES(?,?,?,?)",
            ((str(i), f"item{i:06}", f"描述{i:06}", f'["名{i:06}"]') for i in range(200_000)),
        )
    build = perf_counter() - start
    engine = object.__new__(GraphEngine)
    engine.settings = AppConfig()
    rng = random.Random(42)
    timings, queries, hits = [], [], []
    sql = []
    rows_read = []

    def count(cursor, row):
        if cursor.description[0][0] == "node_id" and len(row) == 7:
            rows_read.append(row[0])
        return sqlite3.Row(cursor, row)

    db.row_factory = count
    db.set_trace_callback(sql.append)
    for trial in range(110):
        i = rng.randrange(200_000)
        query = f"ITEM{i:06}"
        entity = Entity(query, "concept", query, [], 1.0)
        queries.append(i)
        rows_read.clear()
        start = perf_counter()
        result = engine._match_nodes(db, [entity], 0.7, raw_query=query)
        timings.append((perf_counter() - start) * 1000)
        assert result and result[0].node.node_id == str(i) and result[0].match_score == 1.0
        hits.append(len(rows_read))
        assert hits[-1] <= engine.settings.entity_extraction.candidate_l4
        if trial == 0:
            db.set_trace_callback(None)
    plans = {}
    for stmt in sql:
        if stmt in ("BEGIN", "ROLLBACK"):
            continue
        if "FROM node_grams" in stmt:
            if "posting" in plans:
                continue
            key = "posting"
        else:
            key = str(len(plans))
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + stmt)]
        assert not any("SCAN nodes" in line for line in plan)
        plans[key] = {"sql": stmt, "plan": plan}
    assert max(hits) > 0
    print(json.dumps({
        "platform": platform.platform(), "cpu": platform.processor(), "threads": os.cpu_count(),
        "python": sys.version, "sqlite": sqlite3.sqlite_version, "seed": 42,
        "nodes": db.execute("SELECT count(*) FROM nodes").fetchone()[0],
        "terms": db.execute("SELECT count(*) FROM node_terms").fetchone()[0],
        "grams": db.execute("SELECT count(*) FROM node_grams").fetchone()[0],
        "build_s": build, "plans": plans, "queries": queries, "sql": sql,
        "page_bytes": db.execute("PRAGMA page_count").fetchone()[0] * db.execute("PRAGMA page_size").fetchone()[0],
        "warmup": 10, "ms": timings, "node_rows": hits,
        "p95_ms": sorted(timings[10:])[94],
    }, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
