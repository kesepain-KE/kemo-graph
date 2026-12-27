"""SQLite authority for Lite Flat projections. No DDL on a clean legacy read."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from uuid import uuid4

import numpy as np

from core.rag.errors import IndexIntegrityError
from core.rag.flat_file import FlatFile, digest
from core.rag.vectors import _validate_vector_space_id

TABLES = {
    "index.faiss": "embeddings",
    "entity_index.faiss": "entity_embeddings",
    "community_index.faiss": "community_embeddings",
}
VERSION = 1


def state(db, table):
    if not db.execute(
        "SELECT 1 FROM sqlite_master WHERE name='flat_manifest_v1'"
    ).fetchone():
        return None
    return db.execute(
        "SELECT * FROM flat_manifest_v1 WHERE kind=?", (table,)
    ).fetchone()


def _install(db, table):
    # execute, not executescript: DDL and the first mutation must commit together.
    db.execute("""CREATE TABLE IF NOT EXISTS flat_manifest_v1(
        kind TEXT PRIMARY KEY, version INTEGER, epoch TEXT, revision INTEGER,
        model TEXT, dimensions INTEGER, space TEXT, live INTEGER,
        base INTEGER, sha TEXT, checkpoint TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS flat_outbox_v1(
        kind TEXT, id INTEGER, revision INTEGER, was_in_base INTEGER,
        PRIMARY KEY(kind,id)) WITHOUT ROWID""")
    db.execute("""CREATE INDEX IF NOT EXISTS flat_replay_v1
                  ON flat_outbox_v1(kind,revision)""")
    for event in ("INSERT", "DELETE", "UPDATE"):
        operations = []
        for ref in ("OLD", "NEW"):
            if (event, ref) in (("INSERT", "OLD"), ("DELETE", "NEW")):
                continue
            insert = ref == "NEW"
            space = (
                "CASE WHEN live=0 THEN NEW.vector_space_id ELSE space END"
                if insert
                else ("CASE WHEN live=1 THEN NULL ELSE space END")
            )
            operations.append(f"""
                UPDATE flat_manifest_v1 SET revision=revision+1,
                    live=live+({1 if insert else -1}), space={space}, checkpoint=NULL
                WHERE kind='{table}';
                INSERT INTO flat_outbox_v1
                    SELECT kind,{ref}.vector_id,revision,{int(not insert)}
                    FROM flat_manifest_v1 WHERE kind='{table}'
                    ON CONFLICT(kind,id) DO UPDATE SET revision=excluded.revision;
            """)
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS flat_{table}_{event}_v1
            AFTER {event} ON {table} BEGIN {"".join(operations)} END""")


def initialize(db, table, model, flat, sha, count, space):
    if not db.in_transaction:
        raise RuntimeError("向量日志必须随 SQLite 写事务初始化")
    _install(db, table)
    db.execute(
        """INSERT INTO flat_manifest_v1 VALUES(?,?,?,?,?,?,?,?,?,?,NULL)""",
        (
            table,
            VERSION,
            uuid4().hex,
            0,
            model,
            flat.dimensions,
            space,
            count,
            count,
            sha,
        ),
    )


def validate(row, model, dimensions, space):
    if row["model_name"] != model or row["dimensions"] != dimensions:
        raise IndexIntegrityError(
            f"vector_id={row['vector_id']} 模型或维度与当前配置不一致，需重新 embedding"
        )
    if _validate_vector_space_id(row["vector_space_id"]) != space:
        raise IndexIntegrityError("包含多个 vector_space_id，不能混用")
    blob = row["vector_blob"]
    if (
        row["vector_id"] < 0
        or len(blob) != dimensions * 4
        or not np.isfinite(np.frombuffer(blob, "<f4")).all()
    ):
        raise IndexIntegrityError(f"vector_id={row['vector_id']} 的向量 BLOB 无效")
    return blob


def first_space(db, table):
    row = db.execute(f"SELECT vector_space_id FROM {table} LIMIT 1").fetchone()
    return _validate_vector_space_id(row[0]) if row else None


def verify_base(db, table, model, flat, space, batch, *, ordered):
    """Compare IDs AND bytes, including an interrupted build's resumed prefix."""
    count = flat.count()
    if db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] != count:
        raise IndexIntegrityError("FAISS 数量不一致")
    if ordered:
        rows = db.execute(f"SELECT * FROM {table} ORDER BY vector_id")
    else:
        # Legacy IDMap2 files may not be sorted. Check uniqueness on disk.
        db.execute("PRAGMA temp_store=FILE")
        db.execute("CREATE TEMP TABLE seen_flat(id INTEGER PRIMARY KEY)")
    for ids, codes in flat.blocks(batch):
        for pos, value in enumerate(ids):
            if ordered:
                row = next(rows)
            else:
                try:
                    db.execute("INSERT INTO seen_flat VALUES(?)", (int(value),))
                except sqlite3.IntegrityError as exc:
                    raise IndexIntegrityError("FAISS 重复 ID") from exc
                row = db.execute(
                    f"SELECT * FROM {table} WHERE vector_id=?", (int(value),)
                ).fetchone()
            start = pos * flat.stride
            if (
                not row
                or row["vector_id"] != value
                or validate(row, model, flat.dimensions, space)
                != codes[start : start + flat.stride]
            ):
                raise IndexIntegrityError("FAISS ID 或向量内容与 SQLite 不一致")


def merge(db, table, model, flat, batch, stop, budget):
    """One durable checkpoint per batch; a concurrent vector commit invalidates it."""
    stage = FlatFile(flat.path.with_suffix(".merge-v1.tmp"), flat.dimensions)
    completed = 0
    while True:
        db.execute("BEGIN IMMEDIATE")
        current = state(db, table)
        if current is None:
            # A forced low-peak build can be interrupted even on a clean legacy Store.
            live = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            sha = ""
            if flat.path.exists():
                try:
                    verify_base(
                        db,
                        table,
                        model,
                        flat,
                        first_space(db, table),
                        batch,
                        ordered=False,
                    )
                    sha = digest(flat.path)
                except IndexIntegrityError:
                    pass
            initialize(db, table, model, flat, sha, live, first_space(db, table))
            current = state(db, table)
        progress = json.loads(current["checkpoint"] or "null")
        if (
            not progress
            or not stage.path.exists()
            or progress["dim"] != flat.dimensions
        ):
            n = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            space = first_space(db, table)
            stage.start(n)
            offset, last = 0, -1
        else:
            n, space = progress["count"], progress["space"]
            offset, last = progress["offset"], progress["last"]
        if offset == n:
            try:
                verify_base(db, table, model, stage, space, batch, ordered=True)
            except IndexIntegrityError:
                db.execute(
                    "UPDATE flat_manifest_v1 SET checkpoint=NULL WHERE kind=?", (table,)
                )
                db.commit()
                raise
            sha = digest(stage.path)
            db.execute(
                """UPDATE flat_manifest_v1 SET version=?,epoch=?,model=?,dimensions=?,
                        space=?,live=?,base=?,sha=?,checkpoint=NULL WHERE kind=?""",
                (VERSION, uuid4().hex, model, flat.dimensions, space, n, n, sha, table),
            )
            db.execute("DELETE FROM flat_outbox_v1 WHERE kind=?", (table,))
            previous = flat.path.with_suffix(".previous-v1.faiss")
            if flat.path.exists():
                shutil.copyfile(flat.path, previous)
            os.replace(stage.path, flat.path)
            try:
                db.commit()
            except Exception:
                if previous.exists():
                    os.replace(previous, flat.path)
                raise
            return n
        rows = db.execute(
            f"SELECT * FROM {table} WHERE vector_id>? ORDER BY vector_id LIMIT ?",
            (last, batch),
        ).fetchmany(batch)
        if not rows:
            raise IndexIntegrityError("FAISS 重建时 SQLite ID 范围异常")
        ids = [row["vector_id"] for row in rows]
        codes = b"".join(validate(row, model, flat.dimensions, space) for row in rows)
        stage.append(n, offset, ids, codes)
        checkpoint = dict(
            dim=flat.dimensions,
            count=n,
            space=space,
            offset=offset + len(ids),
            last=ids[-1],
        )
        db.execute(
            "UPDATE flat_manifest_v1 SET checkpoint=? WHERE kind=?",
            (json.dumps(checkpoint, ensure_ascii=False), table),
        )
        db.commit()
        completed += 1
        if (budget is not None and completed >= budget) or (stop and stop()):
            return None
