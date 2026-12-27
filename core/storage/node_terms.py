"""Lite entity postings. Raw SQLite writers leave replayable work, never require a UDF."""

from __future__ import annotations

import json
import sqlite3
from core.common.normalization import norm_key


INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS node_terms (
    normalized_term TEXT NOT NULL, node_id TEXT NOT NULL,
    term_type TEXT NOT NULL, weight REAL NOT NULL,
    PRIMARY KEY(normalized_term, weight DESC, node_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_node_terms_owner ON node_terms(node_id);
CREATE TABLE IF NOT EXISTS node_grams (
    gram TEXT NOT NULL, descriptive INTEGER NOT NULL, node_id TEXT NOT NULL,
    refs INTEGER NOT NULL, priority REAL NOT NULL, sort_name TEXT NOT NULL,
    PRIMARY KEY(gram, descriptive, refs DESC, priority DESC, sort_name, node_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_node_grams_owner ON node_grams(node_id);
CREATE TABLE IF NOT EXISTS node_terms_pending (node_id TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS node_terms_insert AFTER INSERT ON nodes BEGIN
    INSERT OR REPLACE INTO node_terms_pending VALUES(NEW.node_id);
END;
CREATE TRIGGER IF NOT EXISTS node_terms_update
AFTER UPDATE OF keyword, aliases, tags, summary, node_id ON nodes BEGIN
    DELETE FROM node_terms WHERE node_id=OLD.node_id;
    DELETE FROM node_grams WHERE node_id=OLD.node_id;
    DELETE FROM node_terms_pending WHERE node_id=OLD.node_id;
    INSERT INTO node_terms_pending VALUES(NEW.node_id);
END;
CREATE TRIGGER IF NOT EXISTS node_terms_priority AFTER UPDATE OF ref_count, weight ON nodes
WHEN NEW.ref_count IS NOT OLD.ref_count OR NEW.weight IS NOT OLD.weight BEGIN
    UPDATE node_grams SET refs=COALESCE(NEW.ref_count,0), priority=COALESCE(NEW.weight,0)
    WHERE node_id=NEW.node_id AND descriptive=1;
END;
CREATE TRIGGER IF NOT EXISTS node_terms_delete AFTER DELETE ON nodes BEGIN
    DELETE FROM node_terms WHERE node_id=OLD.node_id;
    DELETE FROM node_grams WHERE node_id=OLD.node_id;
    DELETE FROM node_terms_pending WHERE node_id=OLD.node_id;
END;
"""


def _strings(value):
    try:
        items = json.loads(value or "[]")
    except ValueError:
        return []
    return [v for v in items if isinstance(v, str)] if isinstance(items, list) else []


def grams(term: str, *, descriptive: bool = False):
    # A two-character Chinese term is a valid substring. Single characters
    # are useful only for fuzzy name matching, not descriptive expansion.
    for width in range(2 if descriptive else 1, 4):
        for start in range(len(term) - width + 1):
            yield term[start:start + width]


def _terms(keyword, aliases):
    name = norm_key(keyword or "")
    other = set(map(norm_key, _strings(aliases))) - {name}
    return json.dumps([[name, "keyword", 1.0], *[[s, "alias", 0.9] for s in other]],
                      ensure_ascii=False)


def _grams(keyword, aliases, summary, tags):
    names = {g for s in [keyword, *_strings(aliases)] for g in grams(norm_key(s or ""))}
    descriptions = {g for s in [summary, *_strings(tags)]
                    for g in grams(norm_key(s or ""), descriptive=True)}
    return json.dumps([[g, 0] for g in names] + [[g, 1] for g in descriptions],
                      ensure_ascii=False)


def enable_term_writes(db: sqlite3.Connection) -> None:
    """Install only on application writers. The queue and postings roll back with nodes."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='node_terms_pending'").fetchone():
        return
    db.create_function("entity_terms", 2, _terms)
    db.create_function("entity_grams", 4, _grams)
    db.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS index_pending AFTER UPDATE ON main.node_terms_pending
        BEGIN
            DELETE FROM node_terms WHERE node_id=NEW.node_id;
            DELETE FROM node_grams WHERE node_id=NEW.node_id;
            INSERT INTO node_terms
            SELECT json_extract(j.value,'$[0]'), n.node_id,
                   json_extract(j.value,'$[1]'), json_extract(j.value,'$[2]')
            FROM nodes n, json_each(entity_terms(n.keyword,n.aliases)) j
            WHERE n.node_id=NEW.node_id;
            INSERT INTO node_grams
            SELECT json_extract(j.value,'$[0]'), json_extract(j.value,'$[1]'), n.node_id,
                   CASE WHEN json_extract(j.value,'$[1]') THEN COALESCE(n.ref_count,0) ELSE 0 END,
                   CASE WHEN json_extract(j.value,'$[1]') THEN COALESCE(n.weight,0) ELSE 0 END,
                   CASE WHEN json_extract(j.value,'$[1]') THEN COALESCE(n.keyword,'') ELSE '' END
            FROM nodes n, json_each(entity_grams(n.keyword,n.aliases,n.summary,n.tags)) j
            WHERE n.node_id=NEW.node_id;
            DELETE FROM node_terms_pending WHERE node_id=NEW.node_id;
        END
    """)
    # Only node mutations pay for catch-up. Opening a connection for a read
    # never takes a write lock. UPDATE signals replay without recursive INSERT.
    db.execute("""
        CREATE TEMP TRIGGER IF NOT EXISTS queue_pending AFTER INSERT ON main.node_terms_pending
        BEGIN
            UPDATE node_terms_pending SET node_id=node_id WHERE node_id=NEW.node_id;
            UPDATE node_terms_pending SET node_id=node_id WHERE node_id IN (
                SELECT node_id FROM node_terms_pending ORDER BY node_id LIMIT 8
            );
        END
    """)


def upgrade_posting_order(db: sqlite3.Connection) -> None:
    """Upgrade an existing unranked posting queue before any UPDATE on nodes."""
    columns = {row[1] for row in db.execute("PRAGMA table_info(node_grams)")}
    if not columns or "refs" in columns:
        return
    db.execute("ALTER TABLE node_grams ADD COLUMN refs INTEGER NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE node_grams ADD COLUMN priority REAL NOT NULL DEFAULT 0")
    db.execute("ALTER TABLE node_grams ADD COLUMN sort_name TEXT NOT NULL DEFAULT ''")
    db.execute("""
        CREATE INDEX IF NOT EXISTS idx_node_grams_rank
        ON node_grams(gram, descriptive, refs DESC, priority DESC, sort_name, node_id)
    """)
    db.execute("INSERT OR IGNORE INTO node_terms_pending SELECT node_id FROM nodes")


def migrate_terms(db: sqlite3.Connection) -> None:
    """Seed once atomically, then drain in restartable batches outside request matching."""
    if db.in_transaction:
        raise ValueError("词表迁移需要独立事务")
    db.execute("BEGIN IMMEDIATE")
    try:
        fresh = not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='node_terms_pending'"
        ).fetchone()
        for statement in _statements(INDEX_SCHEMA):
            db.execute(statement)
        upgrade_posting_order(db)
        if fresh:
            db.execute("INSERT INTO node_terms_pending SELECT node_id FROM nodes")
        db.commit()
    except Exception:
        db.rollback()
        raise
    enable_term_writes(db)
    while True:
        with db:
            db.execute("BEGIN IMMEDIATE")
            batch = db.execute("""
                UPDATE node_terms_pending SET node_id=node_id WHERE node_id IN (
                    SELECT node_id FROM node_terms_pending ORDER BY node_id LIMIT 500
                )
            """)
            if not batch.rowcount:
                return


def _statements(script):
    sql = ""
    for line in script.splitlines(True):
        sql += line
        if sqlite3.complete_statement(sql):
            yield sql
            sql = ""
