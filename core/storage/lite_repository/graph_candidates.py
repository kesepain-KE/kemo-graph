"""原始图的候选读取。时序可见性、候选融合和最终匹配由调用方处理。"""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from itertools import islice, zip_longest
import json

from rapidfuzz.fuzz import ratio

from core.common.normalization import norm_key
from core.storage.contracts.repository import Fallback, Ids, StorageError, Term

from .graph_search import _SearchReads


_TERMS = "SELECT normalized_term,node_id,term_type,weight FROM main.node_terms"
_KEYWORD_INDEX = """
    SELECT i.name,upper(x.coll) AS collation
    FROM pragma_index_list('nodes','main') i JOIN pragma_index_xinfo(i.name,'main') x
    WHERE NOT i.partial AND x.seqno=0 AND lower(x.name)='keyword'
      AND upper(x.coll) IN ('NOCASE','BINARY')
    ORDER BY collation DESC,i.name LIMIT 1
"""


def _positive(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("候选上限必须为正整数")


def _text(value: str) -> None:
    if not isinstance(value, str):
        raise TypeError("候选词必须是字符串")


def _unique(values: Ids) -> tuple[str, ...]:
    if isinstance(values, str) or not isinstance(values, Sequence):
        raise TypeError("候选词必须是字符串序列")
    for value in values:
        _text(value)
    return tuple(dict.fromkeys(values))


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


class _CandidateReads(_SearchReads):
    def _candidate_indexed(self) -> bool:
        self._tx.check()
        return self._has_table("node_terms")

    def _candidate_head(self, limit: int) -> Ids:
        """在 current 投影前按原始位置补齐零阈值候选，不做分页计数。"""
        self._tx.check()
        _positive(limit)
        rows = self._tx.all("SELECT node_id FROM main.nodes ORDER BY rowid LIMIT ?", (limit,))
        return tuple(row[0] for row in rows)

    def exact(self, keys: Ids, limit: int) -> Sequence[Term]:
        self._tx.check()
        _positive(limit)
        sql = _TERMS + " WHERE normalized_term=? ORDER BY weight DESC,node_id LIMIT ?"
        return tuple(Term(**row) for key in _unique(keys) for row in self._tx.all(sql, (key, limit)))

    def prefix(self, key: str, limit: int) -> Sequence[Term]:
        self._tx.check()
        _positive(limit)
        _text(key)
        if len(key) < 2:
            return ()
        sql = _TERMS + " WHERE normalized_term>? ORDER BY normalized_term,weight DESC,node_id LIMIT ?"
        result = []
        with self._tx.cursor(sql, (key, limit)) as cursor:
            for row in cursor:
                if not row["normalized_term"].startswith(key):
                    break
                result.append(Term(**row))
        return tuple(result)

    def postings(self, gram: str, descriptive: bool, limit: int) -> Ids:
        self._tx.check()
        _positive(limit)
        _text(gram)
        if type(descriptive) is not bool:
            raise TypeError("descriptive 必须是布尔值")
        if not gram:
            return ()
        rows = self._tx.all("""
            SELECT node_id FROM main.node_grams WHERE gram=? AND descriptive=?
            ORDER BY refs DESC,priority DESC,sort_name,node_id LIMIT ?
        """, (gram, descriptive, limit))
        return tuple(dict.fromkeys(row[0] for row in rows))

    def _has_table(self, name: str) -> bool:
        return self._tx.one("SELECT 1 FROM main.sqlite_schema WHERE type='table' AND name=?", (name,)) is not None

    def text_ids(self, text: str, limit: int) -> Ids:
        self._tx.check()
        _positive(limit)
        _text(text)
        if "\0" in text or len(text) > 1000:
            raise ValueError("fulltext 查询不能包含 NUL，且最多 1000 个字符")
        if not text.strip() or not self._simple_loaded and not self._has_table("node_text_fts"):
            return ()
        expression = self._compile(text)
        if not expression:
            return ()
        rows = self._tx.all("""
            SELECT n.node_id FROM node_text_fts CROSS JOIN main.nodes n
            ON n.rowid=node_text_fts.rowid WHERE node_text_fts MATCH ? LIMIT ?
        """, (expression, limit))
        return tuple(row[0] for row in rows)

    def pending(self, limit: int) -> Ids:
        self._tx.check()
        _positive(limit)
        if not self._has_table("node_terms_pending"):
            return ()
        rows = self._tx.all("SELECT node_id FROM main.node_terms_pending ORDER BY node_id LIMIT ?", (limit,))
        return tuple(row[0] for row in rows)

    def _keyword_hits(self, terms: Ids, limit: int):
        hits = {term: {} for term in terms}
        index = self._tx.one(_KEYWORD_INDEX)
        if index:
            name = index["name"].replace('"', '""')
            collation = index["collation"]
            sql = (f'SELECT node_id FROM main.nodes INDEXED BY "{name}" '
                   f'WHERE keyword COLLATE {collation}=? LIMIT ?')
            for term in terms:
                hits[term].update((row[0], None) for row in self._tx.all(sql, (term, limit)))
        return hits

    def legacy(self, terms: Ids, l1: int, l2: int, cap: int) -> Fallback:
        self._tx.check()
        for value in (l1, l2, cap):
            _positive(value)
        terms = _unique(terms)
        if not terms:
            return Fallback(exact=(), fulltext=(), partial=(), truncated=False)

        hits = self._keyword_hits(terms, l1)
        fulltext = _interleave((self.text_ids(term, l2) for term in terms), l2)
        cap = min(cap, self._legacy_scan_limit)
        partial = Counter()
        sql = "SELECT node_id,keyword,aliases FROM main.nodes ORDER BY rowid LIMIT ?"
        with self._tx.cursor(sql, (cap + 1,)) as cursor:
            for node_id, keyword, aliases in islice(cursor, cap):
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
