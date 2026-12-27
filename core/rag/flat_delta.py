"""Versioned row-addressable Flat codes and tombstones; SQLite commits the
projection and its watermark atomically, independently of the authority.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from core.common.cache import file_revision
from core.rag.errors import IndexIntegrityError
from core.rag.vector_journal import VERSION, validate


@contextmanager
def reader(path: Path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        yield db


def manifest(db):
    data = json.loads(db.execute("SELECT value FROM manifest WHERE id=1").fetchone()[0])
    if data["version"] != VERSION:
        raise IndexIntegrityError("Flat sidecar 版本不匹配")
    return data


def write(path, meta, changes, *, reset):
    target = path.with_suffix(f".{uuid4().hex}.new") if reset else path
    with closing(sqlite3.connect(target)) as db, db:
        db.execute("PRAGMA synchronous=FULL")
        db.execute("BEGIN IMMEDIATE")
        if reset:
            db.execute(
                "CREATE TABLE manifest(id INTEGER PRIMARY KEY, value TEXT NOT NULL)"
            )
            db.execute("CREATE TABLE delta(id INTEGER PRIMARY KEY, code BLOB)")
        db.executemany("INSERT OR REPLACE INTO delta VALUES(?,?)", changes)
        db.execute(
            "INSERT OR REPLACE INTO manifest VALUES(1,?)",
            (json.dumps(meta, ensure_ascii=False),),
        )
    if reset:
        os.replace(target, path)


def projection(current):
    data = dict(current)
    data.pop("checkpoint")
    data.update(metric="IP", normalization="as_stored")
    return data


def changes(db, meta, since, *, with_revision=False):
    table = meta["kind"]
    for row in db.execute(
        f"""
        SELECT o.id, o.revision, v.vector_id, v.vector_blob, v.dimensions, v.model_name, v.vector_space_id
        FROM flat_outbox_v1 o LEFT JOIN {table} v ON v.vector_id=o.id
        WHERE o.kind=? AND o.revision>? ORDER BY o.revision
    """,
        (table, since),
    ):
        code = (
            None
            if row["vector_id"] is None
            else validate(row, meta["model"], meta["dimensions"], meta["space"])
        )
        if with_revision:
            yield row["id"], code, row["revision"]
        else:
            yield row["id"], code


def matches(db, side, meta, *, watermark=None):
    count = 0
    for vector_id, code, revision in changes(db, meta, -1, with_revision=True):
        actual = side.execute(
            "SELECT code FROM delta WHERE id=?", (vector_id,)
        ).fetchone()
        if watermark is not None and revision > watermark:
            count += int(actual is not None)
            continue
        if actual != (code,):
            return False
        count += 1
    return side.execute("SELECT COUNT(*) FROM delta").fetchone()[0] == count


def synchronize(db, path, current, known):
    """Only replay changed IDs. On a cold/untrusted file compare the entire
    delta (not the base) to the retained coalesced outbox before accepting it.
    """
    meta = projection(current)
    revision = file_revision(path)
    if known == (revision, meta):
        return known
    since = -1
    if path.exists():
        try:
            with reader(path) as side:
                old = manifest(side)
                if (
                    old["epoch"] == meta["epoch"]
                    and old["revision"] <= meta["revision"]
                    and known == (revision, old)
                ):
                    since = old["revision"]
                elif old == meta and matches(db, side, meta):
                    return revision, meta
                elif (
                    old["epoch"] == meta["epoch"]
                    and old["revision"] < meta["revision"]
                    and matches(db, side, meta, watermark=old["revision"])
                ):
                    since = old["revision"]
        except (
            sqlite3.DatabaseError,
            ValueError,
            KeyError,
            TypeError,
            IndexIntegrityError,
        ):
            pass
    write(path, meta, changes(db, meta, since), reset=since < 0)
    return file_revision(path), meta
