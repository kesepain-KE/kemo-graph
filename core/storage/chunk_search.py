"""Literal chunk search contract and its Lite implementation."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import re
import sqlite3
from typing import Protocol

from core.common.time import parse_iso
from core.storage.chunk_index import index_state, short_token
from core.storage.connections import connect_rag
from core.storage.fulltext import compile_fulltext
from core.storage.paths import DatabasePaths


@dataclass(frozen=True)
class EvidenceFilter:
    since: datetime | None
    until: datetime | None
    include_unknown: bool

    def accepts(self, updated: str | None, modified: str | None) -> bool:
        _, stamp = _source_time(updated, modified)
        if stamp is None:
            return self.include_unknown
        return (self.since is None or stamp >= self.since) and (self.until is None or stamp < self.until)


def _source_time(updated, modified):
    for field, value in (("source_updated_at", updated), ("origin_modified_at", modified)):
        if not isinstance(value, str):
            continue
        try:
            parsed = parse_iso(value)
            if parsed.tzinfo is not None:
                return field, parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
    return "unknown", None


@dataclass(frozen=True)
class ChunkHit:
    chunk_id: str
    source_id: str
    content: str
    vector_id: int | None = None
    granularity: str | None = None
    parent_chunk_id: str | None = None
    relative_path: str | None = None
    time_basis: str | None = None
    source_time: datetime | None = None


class ChunkSearch(Protocol):
    def search(self, query: str, *, limit: int, offset: int = 0,
               source_id: str | None = None) -> list[ChunkHit]: ...


@contextmanager
def open_chunk_search(paths: DatabasePaths, *, embedded: bool = False,
                      evidence: EvidenceFilter | None = None) -> Iterator[ChunkSearch]:
    """Search in one read transaction. Evidence returns the first match per eligible source."""
    if evidence is not None:
        if embedded:
            raise ValueError("证据查询不要求向量")
        paths = replace(paths, read_only=True)
    with closing(connect_rag(paths)) as db:
        if evidence is not None:
            db.execute("ATTACH DATABASE ? AS catalog", (paths.sources_db.resolve().as_uri() + "?mode=ro",))
            db.create_function("accept_time", 2, evidence.accepts, deterministic=True)
        db.execute("BEGIN")
        yield _LiteSearch(db, embedded=embedded, evidence=evidence is not None, read_only=paths.read_only)


class _LiteSearch:
    def __init__(self, db: sqlite3.Connection, *, embedded: bool, evidence: bool, read_only: bool):
        self.db = db
        self.embedded = embedded
        self.evidence = evidence
        self.native, self.auxiliary = index_state(db)
        self.simple = self.auxiliary and not read_only

    def _index(self, query: str) -> tuple[str, str] | None:
        if not self.native:
            return None
        if len(query) < 3:
            return ("chunk_short", short_token(query)) if self.auxiliary else None
        if self.simple and re.fullmatch("[一-鿿]+", query):
            expression = compile_fulltext(self.db, query)
            if expression:
                return "chunk_simple", expression
        # MATCH strings cannot carry NUL. A necessary substring is sufficient
        # here because we always check the entire original below.
        part = max(query.split("\0"), key=len)
        if len(part) < 3:
            return ("chunk_short", short_token(query[:2])) if self.auxiliary else None
        return "chunk_trigram", '"' + part.replace('"', '""') + '"'

    def _statement(self, query: str, limit: int, offset: int, source_id: str | None):
        index = self._index(query)
        params = {"literal": query, "limit": limit, "offset": offset}
        # Keep MATCH as the outer loop even with a selective source/order index.
        tables = "chunks c"
        where = ["instr(lower(c.content),lower(:literal))>0"]
        if index:
            table, params["expression"] = index
            if table == "chunk_trigram" and sqlite3.sqlite_version_info < (3, 48, 0):
                # 旧版 trigram 遇 NUL 停止分词。短词索引按字节编码，补回含 NUL
                # 的行，去重后仍按原文核对；辅助索引失效时只能直接核对原文。
                if self.auxiliary:
                    params["nul"] = short_token("\0")
                    tables = """(
                        SELECT rowid AS rid FROM chunk_trigram WHERE chunk_trigram MATCH :expression
                        UNION SELECT rowid FROM chunk_short WHERE chunk_short MATCH :nul
                        ORDER BY rid
                    ) hits CROSS JOIN chunks c ON c.rowid=hits.rid"""
            else:
                tables = f"{table} CROSS JOIN chunks c ON c.rowid={table}.rowid"
                where.append(f"{table} MATCH :expression")
        if source_id is not None:
            where.append("c.source_id=:source")
            params["source"] = source_id
        keys = "c.rowid AS rid, c.source_id, c.chunk_index, c.chunk_id"
        fields = "c.chunk_id, c.source_id, c.content"
        order = "source_id, chunk_index, chunk_id"
        first = ""
        if self.embedded:
            tables += " CROSS JOIN embeddings e ON e.chunk_id=c.chunk_id"
            keys += ", e.vector_id"
            fields += ", p.vector_id, c.granularity, c.parent_chunk_id"
            order += ", vector_id"
        if self.evidence:
            tables += " CROSS JOIN catalog.sources s ON s.source_id=c.source_id"
            where.extend(["s.exists_status='active'", "s.rag_status='ready'",
                          "s.rag_hash<>''", "s.rag_hash=s.content_hash",
                          "accept_time(s.source_updated_at,s.origin_modified_at)"])
            keys += """, s.relative_path, s.source_updated_at, s.origin_modified_at,
                row_number() OVER (PARTITION BY c.source_id ORDER BY c.chunk_index,c.chunk_id) AS pos"""
            fields += ", p.relative_path, p.source_updated_at, p.origin_modified_at"
            first = "WHERE pos=1"
        sql = f"""
            WITH matches AS (
                SELECT {keys} FROM {tables} WHERE {' AND '.join(where)}
            ), page AS (
                SELECT * FROM matches {first} ORDER BY {order} LIMIT :limit OFFSET :offset
            )
            SELECT {fields} FROM page p CROSS JOIN chunks c ON c.rowid=p.rid
            ORDER BY p.{order.replace(', ', ', p.')}
        """
        return sql, params

    def search(self, query: str, *, limit: int, offset: int = 0,
               source_id: str | None = None) -> list[ChunkHit]:
        if limit < 0 or offset < 0:
            raise ValueError("分页参数不能为负数")
        if not query.strip() or not limit:
            return []
        rows = self.db.execute(*self._statement(query, limit, offset, source_id))
        hits = []
        for row in rows:
            fields = dict(row)
            if self.evidence:
                fields["time_basis"], fields["source_time"] = _source_time(
                    fields.pop("source_updated_at"), fields.pop("origin_modified_at")
                )
            hits.append(ChunkHit(**fields))
        return hits
