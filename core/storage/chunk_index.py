"""Lite chunk indexes. The authoritative text is always chunks.content."""
from __future__ import annotations

import sqlite3
import string
from collections.abc import Sequence
from itertools import groupby

from core.storage.contracts import StorageError
from core.storage.fulltext import load_simple


_ASCII_LOWER = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def short_token(text: str) -> str:
    return text.translate(_ASCII_LOWER).encode().hex()


def _short_terms(text: str) -> str:
    # Hex preserves punctuation, whitespace and token boundaries. One posting
    # per distinct unigram/bigram and row, without positions or a text copy.
    chars = [ch.encode().hex() for ch in text.translate(_ASCII_LOWER)]
    terms = dict.fromkeys(chars)
    terms.update(dict.fromkeys(a + b for a, b in zip(chars, chars[1:])))
    return " ".join(terms)


_INDEXES = {
    "chunk_trigram": "content='chunks', tokenize='trigram'",
    "chunk_simple": "content='chunks', tokenize='simple 0'",
    "chunk_short": "content='', tokenize='ascii', detail=none, columnsize=0",
}
_EVENTS = {
    "insert": "INSERT",
    "delete": "DELETE",
    "update": "UPDATE OF content, rowid, _rowid_, oid",
}


def _sync(event: str, table: str) -> str:
    def value(row: str) -> str:
        return f"short_terms({row}.content)" if table == "chunk_short" else f"{row}.content"

    sql = ""
    if event != "insert":
        sql += f"INSERT INTO {table}({table},rowid,content) VALUES('delete',old.rowid,{value('old')});"
    if event != "delete":
        sql += f"INSERT INTO {table}(rowid,content) VALUES(new.rowid,{value('new')});"
    return sql


def index_state(db: sqlite3.Connection) -> tuple[bool, bool]:
    """Return native and extension-backed readiness, including old portable DBs."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='chunk_fts_v1'").fetchone():
        return False, False
    pending = db.execute("SELECT pending FROM chunk_fts_v1").fetchone()
    return True, bool(pending and pending[0] == 0)


def register_chunk_writer(db: sqlite3.Connection) -> None:
    if not index_state(db)[0]:
        return
    # REPLACE must fire DELETE for the old row, even when the rowid changes.
    db.execute("PRAGMA recursive_triggers=ON")
    load_simple(db)
    db.create_function("short_terms", 1, _short_terms, deterministic=True)
    # A plain sqlite3 writer cannot compile a trigger referencing simple.
    # Balance the persistent +1 in the SAME phase, before REPLACE can fire a
    # nested DELETE. Trigger order is immaterial. Unpaired writes stay dirty.
    for event, action in _EVENTS.items():
        db.execute(f"""
            CREATE TEMP TRIGGER IF NOT EXISTS chunk_writer_{event} BEFORE {action} ON main.chunks BEGIN
                UPDATE chunk_fts_v1 SET pending=pending-1;
            END
        """)
        db.execute(f"""
            CREATE TEMP TRIGGER IF NOT EXISTS chunk_aux_{event} AFTER {action} ON main.chunks
            WHEN (SELECT pending FROM chunk_fts_v1)=0 BEGIN
                {_sync(event, 'chunk_simple')}
                {_sync(event, 'chunk_short')}
            END
        """)


def prepare_chunk_search(db: sqlite3.Connection, *, rebuild: bool = False) -> None:
    """Own one migration transaction; interrupted builds roll back and can be retried."""
    if db.in_transaction:
        raise ValueError("全文迁移需要独立事务")
    db.execute("BEGIN IMMEDIATE")
    try:
        native, auxiliary = index_state(db)
        objects = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE name GLOB 'chunk_*'"
        )}
        native = native and "chunk_trigram" in objects and all(
            f"chunk_native_{event}" in objects for event in _EVENTS
        )
        auxiliary = auxiliary and {"chunk_simple", "chunk_short"} <= objects and all(
            f"chunk_before_{event}" in objects for event in _EVENTS
        )
        if not native or not auxiliary or rebuild:
            load_simple(db)
            db.create_function("short_terms", 1, _short_terms, deterministic=True)
            db.execute("CREATE TABLE IF NOT EXISTS chunk_fts_v1(pending INTEGER NOT NULL)")
            for table, options in _INDEXES.items():
                db.execute(f"CREATE VIRTUAL TABLE IF NOT EXISTS {table} USING fts5(content,{options})")
            if not native or rebuild:
                db.execute("INSERT INTO chunk_trigram(chunk_trigram) VALUES('rebuild')")
            db.execute("INSERT INTO chunk_simple(chunk_simple) VALUES('rebuild')")
            db.execute("INSERT INTO chunk_short(chunk_short) VALUES('delete-all')")
            db.execute("INSERT INTO chunk_short(rowid,content) SELECT rowid,short_terms(content) FROM chunks")
            db.execute("INSERT INTO chunk_fts_v1 SELECT 0 WHERE NOT EXISTS(SELECT 1 FROM chunk_fts_v1)")
            db.execute("UPDATE chunk_fts_v1 SET pending=0")
        for event, action in _EVENTS.items():
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS chunk_before_{event} BEFORE {action} ON chunks BEGIN
                    UPDATE chunk_fts_v1 SET pending=pending+1;
                END
            """)
            db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS chunk_native_{event} AFTER {action} ON chunks BEGIN
                    {_sync(event, 'chunk_trigram')}
                END
            """)
        db.commit()
    except BaseException:
        db.rollback()
        raise


_UNSAFE_REPAIR = "FTS 旧词项无法安全还原，请使用 ids=[] 全库重建"


def _old_value(table: str, postings) -> str:
    # FTS5 delete 需要旧分词输入，不能用可能已经变更的 chunks.content。
    terms = []
    for _, offset, term in postings:
        if table != "chunk_short" and offset != len(terms):
            raise StorageError(_UNSAFE_REPAIR)
        if table == "chunk_trigram" and (
            len(term) != 3 or (terms and terms[-1][1:] != term[:2])
        ):
            raise StorageError(_UNSAFE_REPAIR)
        terms.append(term)
    if table == "chunk_trigram":
        return terms[0][:2] + "".join(term[-1] for term in terms)
    # simple 以空格隔开已有词项；short 已是无位置的 ASCII 十六进制词集。
    return " ".join(terms)


def _repair_postings(db, table, ids, rows):
    vocab = f"temp.repair_{table}"
    db.execute(f"CREATE VIRTUAL TABLE {vocab} USING fts5vocab(main, {table}, 'instance')")
    # 每批按来源过滤词表，避免对每个 rowid 各扫描一次；写入前必须读完游标。
    scope = (f"FROM {vocab} v CROSS JOIN main.chunks c ON c.rowid=v.doc "
             f"WHERE c.source_id IN ({','.join('?' for _ in ids)})")
    postings = db.execute(f"SELECT v.doc,v.offset,v.term {scope} ORDER BY v.doc,v.offset", ids)
    old = {doc: _old_value(table, group) for doc, group in groupby(postings, key=lambda r: r[0])}
    for rowid, _ in rows:
        value = old.get(rowid)
        if table != "chunk_short":
            # 外部内容表即使没有词项（例如不足三个字符）也可能有文档计数。
            present = db.execute(f"SELECT 1 FROM main.{table}_docsize WHERE id=?", (rowid,)).fetchone()
            if not present and value is not None:
                raise StorageError(_UNSAFE_REPAIR)
            if present and value is None:
                value = ""
        if value is not None:
            db.execute(f"INSERT INTO main.{table}({table},rowid,content) VALUES('delete',?,?)",
                       (rowid, value))
    if db.execute(f"SELECT 1 {scope} LIMIT 1", ids).fetchone():
        raise StorageError(_UNSAFE_REPAIR)
    db.execute(f"DROP TABLE {vocab}")
    # short 没有 docsize，空正文也没有可删除的词项，重复插入会虚增文档数。
    db.executemany(f"INSERT INTO main.{table}(rowid,content) VALUES(?,?)", (
        (rowid, _short_terms(content) if table == "chunk_short" else content)
        for rowid, content in rows
        if table != "chunk_short" or content or rowid in old
    ))


def repair_chunk_search(db: sqlite3.Connection, source_ids: Sequence[str]) -> int:
    """在同一写事务内读取旧 posting 并仅重建选中来源的三类索引。"""
    if db.in_transaction:
        raise ValueError("全文范围修复需要独立事务")
    ids = tuple(dict.fromkeys(source_ids))
    if not ids:
        return 0
    db.execute("BEGIN IMMEDIATE")
    try:
        objects = dict(db.execute(
            "SELECT name,lower(sql) FROM main.sqlite_schema WHERE name GLOB 'chunk_*'"
        ))
        triggers = {f"chunk_{phase}_{event}" for phase in ("native", "before") for event in _EVENTS}
        valid = all(f"using fts5(content,{options})" in objects.get(table, "")
                    for table, options in _INDEXES.items())
        if not valid or "chunk_fts_v1" not in objects or not triggers <= objects.keys():
            raise StorageError("FTS 索引缺失或结构损坏，拒绝范围修复")
        pending = db.execute("SELECT pending FROM main.chunk_fts_v1 LIMIT 2").fetchall()
        if len(pending) != 1 or pending[0][0] != 0:
            raise StorageError("FTS 索引仍有未完成变更，拒绝范围修复")
        marks = ",".join("?" for _ in ids)
        rows = db.execute(
            f"SELECT rowid,content FROM main.chunks WHERE source_id IN ({marks}) ORDER BY rowid", ids
        ).fetchall()
        if rows:
            load_simple(db)
            for table in _INDEXES:
                _repair_postings(db, table, ids, rows)
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return len(rows)
