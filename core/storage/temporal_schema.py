"""Additive graph.db migration. A version is one source's assertion, not the source itself."""
from __future__ import annotations

from contextlib import closing
from pathlib import Path

from core.storage.connections import _connect

_SQL_NOW = "strftime('%Y-%m-%dT%H:%M:%f000Z','now')"

_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS fact_versions (
    fact_id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('node','edge')),
    subject_id TEXT NOT NULL,
    source_id TEXT NOT NULL,
    lineage_key TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    evidence_weight REAL,
    evidence TEXT,
    valid_from TEXT,
    valid_until TEXT,
    recorded_at TEXT NOT NULL DEFAULT ({_SQL_NOW}),
    recorded_basis TEXT NOT NULL CHECK(recorded_basis IN ('migration','binding','assertion')),
    superseded_by INTEGER UNIQUE,
    confidence REAL CHECK(confidence BETWEEN 0 AND 1),
    last_verified_at TEXT,
    status TEXT NOT NULL DEFAULT 'current'
        CHECK(status IN ('current','historical','disputed','invalid')),
    CHECK(valid_from IS NULL OR valid_until IS NULL OR valid_from <= valid_until),
    CHECK(superseded_by IS NULL OR superseded_by > fact_id),
    UNIQUE(fact_id, kind, lineage_key, source_id),
    FOREIGN KEY(superseded_by, kind, lineage_key, source_id)
        REFERENCES fact_versions(fact_id, kind, lineage_key, source_id)
);
CREATE INDEX IF NOT EXISTS fact_managed ON fact_versions(fact_id)
    WHERE valid_from IS NOT NULL OR status<>'current';
CREATE INDEX IF NOT EXISTS fact_binding ON fact_versions(kind,subject_id,source_id,fact_id);
CREATE INDEX IF NOT EXISTS fact_current_binding ON fact_versions(kind,subject_id,source_id,valid_from)
    WHERE status='current';
CREATE INDEX IF NOT EXISTS fact_source ON fact_versions(source_id,recorded_at,fact_id);
CREATE INDEX IF NOT EXISTS fact_recorded ON fact_versions(recorded_at,fact_id);
CREATE INDEX IF NOT EXISTS fact_start ON fact_versions(valid_from,fact_id) WHERE valid_from IS NOT NULL;
CREATE INDEX IF NOT EXISTS fact_end ON fact_versions(valid_until,fact_id) WHERE valid_until IS NOT NULL;
CREATE INDEX IF NOT EXISTS fact_current_start ON fact_versions(valid_from,fact_id)
    WHERE status='current' AND valid_from IS NOT NULL;
CREATE INDEX IF NOT EXISTS fact_current_end ON fact_versions(valid_until,fact_id)
    WHERE status='current' AND valid_until IS NOT NULL;

CREATE TABLE IF NOT EXISTS fact_status_events (
    event_id INTEGER PRIMARY KEY,
    fact_id INTEGER NOT NULL REFERENCES fact_versions(fact_id),
    changed_at TEXT NOT NULL DEFAULT ({_SQL_NOW}),
    old_status TEXT NOT NULL,
    new_status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS fact_changes ON fact_status_events(changed_at,event_id);
CREATE TRIGGER IF NOT EXISTS fact_status_change AFTER UPDATE OF status ON fact_versions
WHEN OLD.status <> NEW.status BEGIN
    INSERT INTO fact_status_events(fact_id,old_status,new_status)
    VALUES(NEW.fact_id,OLD.status,NEW.status);
END;
"""


def _snapshot_sql(kind: str) -> str:
    # Do not infer validity, confidence or verification from a document timestamp or weight.
    key = f"{kind}_id"
    evidence = "b.evidence" if kind == "node" else "NULL"
    lineage = ("b.node_id" if kind == "node" else
               "(SELECT json_array(source_node_id,relation) FROM edges WHERE edge_id=b.edge_id)")
    return f"""
        INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,
                                  content_hash,evidence_weight,evidence,recorded_basis)
        SELECT '{kind}',b.{key},b.source_id,{lineage},b.content_hash,b.evidence_weight,{evidence},
    """


def _binding_schema(kind: str) -> str:
    key = f"{kind}_id"
    table = f"{kind}_sources"
    insert = _snapshot_sql(kind)
    binding = f"kind='{kind}' AND subject_id=NEW.{key} AND source_id=NEW.source_id"
    selected = f"FROM {table} b WHERE b.{key}=NEW.{key} AND b.source_id=NEW.source_id"
    # Ingestion can replace a binding by re-inserting it, not only by UPDATE.
    # Never silently date a new snapshot or revive a disputed/invalid one.
    evidence_changed = " OR NEW.evidence IS NOT evidence" if kind == "node" else ""
    changed = f"""
        SELECT valid_from IS NULL AND status='current' AND (
            NEW.content_hash IS NOT content_hash OR NEW.evidence_weight IS NOT evidence_weight
            {evidence_changed}
        ) FROM fact_versions WHERE {binding} ORDER BY fact_id DESC LIMIT 1
    """
    return "".join(f"""
        CREATE TRIGGER IF NOT EXISTS fact_{kind}_{event} AFTER {event} ON {table}
        WHEN COALESCE(({changed}), 1)
        BEGIN
            UPDATE fact_versions SET status='historical' WHERE {binding} AND status='current';
            {insert} 'binding' {selected};
        END;
    """ for event in ("insert", "update"))


def migrate_facts(path: Path, *, reconcile: bool = True) -> None:
    """Atomic backfill. Startup skips completed work; explicit replay repairs missing bindings."""
    with closing(_connect(path)) as db, db:
        if not reconcile and db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='fact_edge_update'"
        ).fetchone():
            return
        db.executescript("BEGIN IMMEDIATE;\n" + _SCHEMA + _binding_schema("node") + _binding_schema("edge"))
        for kind in ("node", "edge"):
            key = f"{kind}_id"
            db.execute(f"""
                {_snapshot_sql(kind)} 'migration' FROM {kind}_sources b
                WHERE NOT EXISTS (
                    SELECT 1 FROM fact_versions f WHERE f.kind='{kind}'
                      AND f.subject_id=b.{key} AND f.source_id=b.source_id
                )
                ORDER BY b.{key},b.source_id
            """)
