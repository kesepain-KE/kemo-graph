"""原始图的候选读取。时序可见性、候选融合和最终匹配由调用方处理。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from itertools import islice, zip_longest
import json
import string

from rapidfuzz.fuzz import ratio

from core.common import escape_like
from core.common.normalization import norm_key
from core.storage.contracts.repository import Fallback, Ids, Node, Page, SearchItem, SearchPage, StorageError, Term

from .graph_views import _GraphRead, columns, keys as unique_keys, positive

_TERMS = "SELECT normalized_term,node_id,term_type,weight FROM node_terms"
_ASCII = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _normalized(values):
    return tuple(dict.fromkeys(map(norm_key, unique_keys(values))))


def _text(value):
    if not isinstance(value, str):
        raise TypeError("候选词必须是字符串")


def _interleave(groups, limit: int) -> tuple[str, ...]:
    result = {}
    for row in zip_longest(*groups):
        for key in row:
            if key is not None:
                result[key] = None
                if len(result) == limit:
                    return tuple(result)
    return tuple(result)


def _names(keyword: str, aliases: str) -> set[str]:
    try:
        values = json.loads(aliases)
    except (ValueError, TypeError, RecursionError) as exc:
        raise StorageError("nodes.aliases 不是合法 JSON") from exc
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise StorageError("nodes.aliases 必须是字符串数组")
    return {norm_key(keyword), *map(norm_key, values)}


class _CandidateReads(_GraphRead):
    def _candidate_indexed(self) -> bool:
        self._tx.check()
        return self._has_table("node_terms")

    def _candidate_head(self, limit: int) -> Ids:
        """按 v3 原始位置补候选，不能改用节点 ID 顺序截断。"""
        self._tx.check()
        positive(limit)
        if self._version < 3:
            raise StorageError("节点位置要求显式升级到 v3")
        sql = "SELECT node_id FROM node_order ORDER BY pos LIMIT %s"
        return tuple(row["node_id"] for row in self._tx.all(sql, (limit,)))

    def exact(self, keys: Ids, limit: int) -> Sequence[Term]:
        self._tx.check()
        positive(limit)
        sql = _TERMS + " WHERE normalized_term=%s ORDER BY weight DESC,node_id LIMIT %s"
        return tuple(Term(**row) for key in _normalized(keys) for row in self._tx.all(sql, (key, limit)))

    def prefix(self, key: str, limit: int) -> Sequence[Term]:
        self._tx.check()
        positive(limit)
        _text(key)
        key = norm_key(key)
        if len(key) < 2:
            return ()
        sql = _TERMS + " WHERE normalized_term>%s ORDER BY normalized_term,weight DESC,node_id LIMIT %s"
        result = []
        with self._tx.cursor(sql, (key, limit)) as cursor:
            for row in cursor:
                if not row["normalized_term"].startswith(key):
                    break
                result.append(Term(**row))
        return tuple(result)

    def postings(self, gram: str, descriptive: bool, limit: int) -> Ids:
        self._tx.check()
        positive(limit)
        _text(gram)
        if type(descriptive) is not bool:
            raise TypeError("descriptive 必须是布尔值")
        if not gram:
            return ()
        rows = self._tx.all("""
            SELECT node_id FROM node_grams WHERE gram=%s AND descriptive=%s
            ORDER BY refs DESC,priority DESC,sort_name,node_id LIMIT %s
        """, (gram, int(descriptive), limit))
        return tuple(dict.fromkeys(row["node_id"] for row in rows))

    def _has_table(self, name):
        row = self._tx.one("SELECT to_regclass(format('%%I.%%I',current_schema,%s::text)) "
                           "IS NOT NULL AS present", (name,))
        return row["present"]

    def text_ids(self, text: str, limit: int) -> Ids:
        self._tx.check()
        positive(limit)
        _text(text)
        if "\0" in text or len(text) > 1000:
            raise ValueError("fulltext 查询不能包含 NUL，且最多 1000 个字符")
        term = norm_key(text)
        if not term or not self._has_table("node_terms"):
            return ()
        # v3 没有节点全文派生表。只读已有名称、别名索引，不扫描正文。
        return tuple(dict.fromkeys(r.node_id for r in self.exact((term,), limit)))

    def pending(self, limit: int) -> Ids:
        self._tx.check()
        positive(limit)
        if not self._has_table("node_terms_pending"):
            return ()
        rows = self._tx.all("SELECT node_id FROM node_terms_pending ORDER BY node_id LIMIT %s", (limit,))
        return tuple(row["node_id"] for row in rows)

    def _keyword_hits(self, terms, limit):
        hits = {}
        for term in terms:
            rows = self._tx.all('SELECT node_id FROM nodes WHERE lower(keyword)=lower(%s::text COLLATE "C") '
                                'ORDER BY node_id LIMIT %s', (term, limit))
            hits[term] = dict.fromkeys(row["node_id"] for row in rows)
        return hits

    def legacy(self, terms: Ids, l1: int, l2: int, cap: int) -> Fallback:
        self._tx.check()
        for value in (l1, l2, cap):
            positive(value)
        terms = _normalized(terms)
        if not terms or self._has_table("node_terms"):
            return Fallback(exact=(), fulltext=(), partial=(), truncated=False)

        hits = self._keyword_hits(terms, l1)
        fulltext = ()
        cap = min(cap, self._legacy_scan_limit)
        partial = Counter()
        sql = ("SELECT n.node_id,n.keyword,n.aliases FROM node_order o JOIN nodes n USING(node_id) "
               "ORDER BY o.pos LIMIT %s" if self._has_table("node_order") else
               "SELECT node_id,keyword,aliases FROM nodes ORDER BY node_id LIMIT %s")
        with self._tx.cursor(sql, (cap + 1,)) as cursor:
            for row in islice(cursor, cap):
                node_id, keyword, aliases = row["node_id"], row["keyword"], row["aliases"]
                self._tx.check()
                names = _names(keyword, aliases)
                for term in terms:
                    if term in names:
                        if len(hits[term]) < l1:
                            hits[term][node_id] = None
                        continue
                    for name in names:
                        contains = min(len(term), len(name)) >= 2 and (term in name or name in term)
                        score = 100 if contains else ratio(term, name)
                        if score > partial[node_id]:
                            partial[node_id] = score
            # 探测行不解析别名，也不加入候选。
            truncated = cursor.fetchone() is not None
        exact = _interleave(hits.values(), l1)
        for node_id in exact:
            partial.pop(node_id, None)
        return Fallback(exact=exact, fulltext=fulltext,
                        partial=tuple(key for key, _ in partial.most_common(l2)), truncated=truncated)

    def search(self, text: str, limit: int = 20, offset: int = 0) -> SearchPage:
        prefix, name, params = self._view("current")
        self._check_limit(limit)
        _text(text)
        if type(offset) is not int or not 0 <= offset < 2**63:
            raise ValueError("无效的搜索偏移量")
        total, rows = 0, []
        if query := text.strip():
            params["query"] = query
            selection = f"""
                FROM {name}nodes n WHERE strpos(
                    lower((n.keyword || ' ' || n.summary || ' ' || coalesce(n.aliases,'') || ' ' ||
                           coalesce(n.tags,'')) COLLATE "C"),lower(%(query)s::text COLLATE "C"))>0
            """
            total = self._tx.one(prefix + "SELECT COUNT(*) AS total " + selection, params)["total"]
            rows = self._tx.all(prefix + f"SELECT {columns(Node, 'n.')} " + selection +
                                " ORDER BY lower(n.keyword),n.node_id LIMIT %(limit)s OFFSET %(offset)s",
                                dict(params, limit=limit + 1, offset=offset))
        items = tuple(SearchItem(node=Node(**row), rank=0.0, snippet=row["summary"][:160])
                      for row in rows[:limit])
        return SearchPage(engine="postgresql-literal", page=Page(
            items=items, total=total, more=len(rows) > limit, rev=self._pin.rev))

    def tool_search(self, text: str, limit: int = 10) -> Sequence[Node]:
        self._tx.check()
        _text(text)
        query = text.strip().translate(_ASCII)
        if not query:
            raise ValueError("text 不能为空")
        if limit is None:
            limit = 10
        self._check_limit(limit)
        rows = self._tx.all(f"""
            SELECT {columns(Node)} FROM nodes
            WHERE lower(keyword) LIKE %(pattern)s ESCAPE '\\'
               OR lower(coalesce(aliases,'[]') COLLATE "C") LIKE %(pattern)s ESCAPE '\\'
            ORDER BY CASE WHEN lower(keyword)=%(query)s THEN 0
                          WHEN lower(keyword) LIKE %(pattern)s ESCAPE '\\' THEN 1 ELSE 2 END,
                     ref_count DESC NULLS LAST,keyword,node_id LIMIT %(limit)s
        """, dict(query=query, pattern="%" + escape_like(query) + "%", limit=limit))
        return tuple(Node(**row) for row in rows)
