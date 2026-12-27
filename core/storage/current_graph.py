"""Connection-local read projection for retrieval only. Never shadow tables on a writer."""
from __future__ import annotations

from contextlib import closing, contextmanager
from contextvars import ContextVar
from functools import lru_cache
from core.common.batching import batched
import sqlite3

from core.storage.connections import connect_graph
from core.storage.facts import has_facts, now_utc
from core.storage.paths import DatabasePaths

_instant: ContextVar[str | None] = ContextVar("graph_instant", default=None)


@contextmanager
def retrieval_instant():
    """The shared pool copies the caller's context into each worker."""
    token = _instant.set(_instant.get() or now_utc())
    try:
        yield
    finally:
        _instant.reset(token)


def _objects(kind: str) -> str:
    key = f"{kind}_id"
    count = "ref_count" if kind == "node" else "support_count"
    fields = ("o.rowid AS rowid,o.node_id,o.keyword,o.summary,o.aliases,o.tags,o.created_at,o.updated_at"
              if kind == "node" else
              "o.rowid AS rowid,o.edge_id,o.source_node_id,o.relation,o.target_node_id,o.created_at")
    endpoints = ("" if kind == "node" else """
        AND EXISTS(SELECT 1 FROM temp.nodes n WHERE n.node_id=o.source_node_id)
        AND EXISTS(SELECT 1 FROM temp.nodes n WHERE n.node_id=o.target_node_id)""")
    # Existing unbound graph objects and undated bindings retain legacy visibility.
    bound = f"SELECT 1 FROM main.fact_versions f WHERE f.kind='{kind}' AND f.subject_id=o.{key}"
    eligible = f"FROM temp.current_{kind}_facts f WHERE f.subject_id=o.{key}"
    return f"""
        CREATE TEMP VIEW {kind}s AS
        SELECT {fields},
               CASE WHEN EXISTS({bound}) THEN (SELECT max(f.evidence_weight) {eligible})
                    ELSE o.weight END AS weight,
               CASE WHEN EXISTS({bound}) THEN (SELECT count(*) {eligible})
                    ELSE o.{count} END AS {count}
        FROM main.{kind}s o
        WHERE (NOT EXISTS({bound}) OR EXISTS(SELECT 1 {eligible})) {endpoints}
    """


def project_current(db: sqlite3.Connection) -> bool:
    """Pin the retrieval clock once. Old portable databases need no persistent migration."""
    # Even an undated snapshot can have lost its binding.
    if not has_facts(db) or not db.execute("SELECT 1 FROM fact_versions LIMIT 1").fetchone():
        return False
    instant = _instant.get() or now_utc()
    db.create_function("fact_now", 0, lambda: instant, deterministic=True)
    for kind in ("node", "edge"):
        db.execute(f"""
            CREATE TEMP VIEW current_{kind}_facts AS
            SELECT f.* FROM main.fact_versions f
            JOIN main.{kind}_sources b ON b.{kind}_id=f.subject_id AND b.source_id=f.source_id
            WHERE f.kind='{kind}' AND f.status='current'
              AND (f.valid_from IS NULL OR f.valid_from<=fact_now())
              AND (f.valid_until IS NULL OR fact_now()<f.valid_until)
        """)
        db.execute(_objects(kind))
    # Summaries cannot be decomposed safely when a member or internal edge is masked.
    db.execute("""
        CREATE TEMP VIEW groups AS SELECT g.* FROM main.groups g WHERE NOT EXISTS (
            SELECT 1 FROM main.group_nodes m WHERE m.group_id=g.group_id AND (
                NOT EXISTS(SELECT 1 FROM temp.nodes n WHERE n.node_id=m.node_id)
                OR EXISTS (
                    SELECT 1 FROM main.edges e JOIN main.group_nodes t
                    ON t.group_id=m.group_id AND t.node_id=e.target_node_id
                    WHERE e.source_node_id=m.node_id
                      AND NOT EXISTS(SELECT 1 FROM temp.edges v WHERE v.edge_id=e.edge_id)
                )
            )
        )
    """)
    return True


def connect_current_graph(paths: DatabasePaths, *, connect=connect_graph) -> sqlite3.Connection:
    db = connect(paths)
    try:
        db.execute("BEGIN")
        project_current(db)
        return db
    except Exception:
        db.close()
        raise


@contextmanager
def anchor_scope(paths: DatabasePaths, rag: sqlite3.Connection):
    """Check the exact binding inside EXISTS, before choosing direct over section."""
    with closing(connect_graph(paths)) as graph:
        graph.execute("BEGIN")
        if not project_current(graph):
            yield ""
            return

        @lru_cache
        def eligible(node_id, source_id, content_hash):
            return graph.execute("""
                SELECT NOT EXISTS (
                    SELECT 1 FROM fact_versions WHERE kind='node' AND subject_id=?1
                ) OR EXISTS (
                    SELECT 1 FROM current_node_facts
                    WHERE subject_id=?1 AND source_id=?2 AND content_hash=?3
                )
            """, (node_id, source_id, content_hash)).fetchone()[0]

        rag.create_function("current_anchor", 3, eligible, deterministic=True)
        yield " AND current_anchor(cn.node_id,c.source_id,c.content_hash)"


def filter_candidates(paths: DatabasePaths, entities: list, communities: list) -> tuple[list, list]:
    """Filter only graph-backed candidates, without changing ANN or hiding broken references."""
    if not entities and not communities:
        return entities, communities
    with closing(connect_current_graph(paths)) as db:
        def visible(items, table, key):
            if not items:
                return items
            hidden = set()
            for batch in batched(items, 400):
                placeholders = ",".join("?" for _ in batch)
                hidden.update(row[0] for row in db.execute(
                    f"SELECT {key} FROM main.{table} WHERE {key} IN ({placeholders}) "
                    f"EXCEPT SELECT {key} FROM {table} WHERE {key} IN ({placeholders})",
                    [item[key] for item in batch] * 2,
                ))
            return [item for item in items if item[key] not in hidden]
        return visible(entities, "nodes", "node_id"), visible(communities, "groups", "group_id")
