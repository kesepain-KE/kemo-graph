"""图搜索固定 current；工具搜索保留原始权重与序列化别名。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import fields
import sqlite3

from core.common import escape_like
from core.storage.contracts.repository import Node, Page, SearchItem, SearchPage, StorageError
from core.storage.fulltext import compile_fulltext, load_simple

from .graph_views import _GraphRead

_NODE = ",".join("n." + field.name for field in fields(Node))
_LITERAL = """
    FROM nodes n
    WHERE instr(lower(n.keyword || ' ' || coalesce(n.summary,'') || ' ' ||
                      coalesce(n.aliases,'') || ' ' || coalesce(n.tags,'')), lower(:query)) > 0
"""
_FTS = """
    FROM node_text_fts
    JOIN main.nodes original ON original.rowid=node_text_fts.rowid
    JOIN nodes n ON n.node_id=original.node_id
    WHERE node_text_fts MATCH :query
"""


def _item(row: sqlite3.Row) -> SearchItem:
    values = dict(row)
    rank = values.pop("rank")
    snippet = values.pop("snippet")
    return SearchItem(node=Node(**values), rank=rank, snippet=snippet)


class _SearchReads(_GraphRead):
    _simple_loaded = False

    def _compile(self, query: str) -> str:
        try:
            if not self._simple_loaded:
                if not self._tx.one("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='node_text_fts'"):
                    raise StorageError("图全文索引未准备，请先执行 prepare_node_search")
                load_simple(self._tx.db)
                self._simple_loaded = True
            expression = compile_fulltext(self._tx.db, query)
        except StorageError:
            raise
        except (sqlite3.Error, RuntimeError, OSError) as exc:
            raise StorageError("无法使用图全文检索扩展") from exc
        self._tx.check()
        return expression

    def search(self, text: str, limit: int = 20, offset: int = 0) -> SearchPage:
        prefix = self._view("current")
        self._check_limit(limit)
        if type(offset) is not int or not 0 <= offset < 2**63:
            raise ValueError("无效的搜索偏移量")
        if not isinstance(text, str):
            raise TypeError("text 必须是字符串")
        query = text.strip()
        if self._portable:
            engine, selection = "literal", _LITERAL
            scores = "0.0 AS rank,substr(n.summary,1,160) AS snippet"
        else:
            engine, selection = "sqlite-fts5/simple", _FTS
            if query:
                query = self._compile(query)
            scores = ("bm25(node_text_fts,4.0,1.0,2.0,1.0) AS rank,"
                      "snippet(node_text_fts,-1,'','','…',28) AS snippet")

        total, rows = 0, []
        if query:
            params = dict(at=self._pin.at, query=query, limit=limit + 1, offset=offset)
            total = self._tx.one(prefix + "SELECT COUNT(*) " + selection, params)[0]
            rows = self._tx.all(
                prefix + f"SELECT {_NODE},{scores} " + selection
                + " ORDER BY rank,n.keyword COLLATE NOCASE,n.node_id LIMIT :limit OFFSET :offset", params,
            )
        page = Page(items=tuple(_item(row) for row in rows[:limit]), total=total,
                    more=len(rows) > limit, rev=self._pin.rev)
        return SearchPage(engine=engine, page=page)

    def tool_search(self, text: str, limit: int = 10) -> Sequence[Node]:
        self._tx.check()
        if not isinstance(text, str):
            raise TypeError("text 必须是字符串")
        query = text.strip()
        if not query:
            raise ValueError("text 不能为空")
        if limit is None:
            limit = 10
        self._check_limit(limit)
        rows = self._tx.all(f"""
            SELECT {_NODE} FROM main.nodes n
            WHERE keyword=:query COLLATE NOCASE
               OR keyword LIKE :pattern ESCAPE '\\'
               OR coalesce(aliases,'[]') LIKE :pattern ESCAPE '\\'
            ORDER BY CASE WHEN keyword=:query COLLATE NOCASE THEN 0
                          WHEN keyword LIKE :pattern ESCAPE '\\' THEN 1 ELSE 2 END,
                     ref_count DESC,keyword,node_id
            LIMIT :limit
        """, dict(query=query, pattern="%" + escape_like(query) + "%", limit=limit))
        return tuple(Node(**row) for row in rows)
