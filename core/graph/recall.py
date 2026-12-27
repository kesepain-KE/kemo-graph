"""Candidate generation only; final scoring belongs to graph.matching."""

from __future__ import annotations

from collections import Counter
from itertools import islice, zip_longest
import logging
import sqlite3

from rapidfuzz.fuzz import ratio

from core.common.normalization import norm_key
from core.graph.matching import _is_meaningful_contains_match, _parse_string_array
from core.graph.repository import GraphRead, RepositoryRows
from core.settings.schema import EntityExtractionConfig
from core.storage.fulltext import compile_fulltext
from core.storage.node_terms import grams

_LOG = logging.getLogger(__name__)
_EXACT = """
    SELECT node_id, weight FROM node_terms
    WHERE normalized_term=? ORDER BY weight DESC, node_id LIMIT ?
"""
_PREFIX = """
    SELECT normalized_term, node_id FROM node_terms
    WHERE normalized_term > ? ORDER BY normalized_term, weight DESC, node_id LIMIT ?
"""
_POSTINGS = """
    SELECT node_id FROM node_grams WHERE gram=? AND descriptive=?
    ORDER BY refs DESC, priority DESC, sort_name, node_id LIMIT ?
"""


def _interleave(groups, limit):
    result = {}
    for row in zip_longest(*groups):
        for key in row:
            if key is not None:
                result[key] = None
                if len(result) == limit:
                    return list(result)
    return list(result)


class _SQLiteCandidates:
    def __init__(self, connection: sqlite3.Connection):
        self.db = connection

    def indexed(self):
        return self.db.execute("SELECT 1 FROM sqlite_master WHERE name='node_terms'").fetchone()

    def exact(self, terms, limit):
        return [[row[0] for row in self.db.execute(_EXACT, (term, limit))] for term in terms]

    def prefix(self, term, limit):
        for value, node_id in self.db.execute(_PREFIX, (term, limit)):
            if not value.startswith(term):
                break
            yield node_id

    def postings(self, gram, descriptive, limit):
        return (row[0] for row in self.db.execute(_POSTINGS, (gram, descriptive, limit)))

    def pending(self, limit):
        return [row[0] for row in self.db.execute(
            "SELECT node_id FROM node_terms_pending ORDER BY node_id LIMIT ?", (limit,),
        )]

    def head(self, limit):
        return (row[0] for row in self.db.execute(
            "SELECT node_id FROM main.nodes ORDER BY rowid LIMIT ?", (limit,),
        ))

    def nodes(self, selected):
        placeholders = ",".join("?" for _ in selected)
        return tuple(self.db.execute(f"""
            SELECT node_id, keyword, summary, aliases, tags, weight, ref_count
            FROM nodes WHERE node_id IN ({placeholders}) ORDER BY keyword, node_id
        """, selected))


def _substrings(db, term, limit):
    scores = Counter()
    prefixes = {}
    # A common prefix can fall entirely beyond every truncated gram list.
    # Seek once; prefix neighbours are contiguous in binary lexical order.
    if len(term) >= 2:
        prefixes.update(dict.fromkeys(db.prefix(term, limit)))
    # Bound each posting as well as the number of distinct probes. Longer
    # fragments take precedence over common prefixes and individual letters.
    keys = list(dict.fromkeys(grams(term)))
    keys.sort(key=len, reverse=True)
    if len(keys) > limit:
        keys = [keys[i * len(keys) // limit] for i in range(limit)]
    for gram in keys:
        for descriptive in (False, True):
            if descriptive and len(gram) < 2:
                continue
            weight = len(gram) ** 2 * (1 if descriptive else 2)
            for node_id in db.postings(gram, descriptive, limit):
                scores[node_id] += weight
    prefixes.update(dict.fromkeys(key for key, _ in scores.most_common(limit)))
    return list(islice(prefixes, limit))


def _fts_candidates(db, terms, limit):
    if isinstance(db, RepositoryRows):
        groups = (db.graph.text_ids(term, limit) for term in terms
                  if len(term) <= 1000 and "\0" not in term)
        return _interleave(groups, limit)
    # Never install an index or load native extensions on a portable read.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='node_text_fts'").fetchone():
        return []
    if not db.execute("SELECT 1 FROM pragma_function_list WHERE name='jieba_query'").fetchone():
        return []
    groups = []
    for term in terms:
        if len(term) <= 1000 and "\0" not in term and (expr := compile_fulltext(db, term)):
            groups.append([r[0] for r in db.execute("""
                SELECT n.node_id FROM node_text_fts CROSS JOIN main.nodes n
                ON n.rowid=node_text_fts.rowid WHERE node_text_fts MATCH ? LIMIT ?
            """, (expr, limit))])
    return _interleave(groups, limit)


def _legacy_candidates(db, terms, limits):
    if isinstance(db, RepositoryRows):
        result = db.graph.legacy(tuple(terms), limits.candidate_l1, limits.candidate_l2,
                                 limits.legacy_scan_limit)
        _LOG.warning("degraded: 旧图谱无词表，limit=%d truncated=%s；请在可写副本离线执行 migrate_terms",
                     limits.legacy_scan_limit, result.truncated)
        return result.exact, result.fulltext, result.partial
    # Only force a complete, leading-key index with a compatible collation.
    # A lookup with COLLATE NOCASE on a binary index would scan the entire DB.
    index = db.execute("""
        SELECT i.name, upper(x.coll) AS collation
        FROM pragma_index_list('nodes','main') i JOIN pragma_index_xinfo(i.name) x
        WHERE NOT i.partial AND x.seqno=0 AND lower(x.name)='keyword'
          AND upper(x.coll) IN ('NOCASE','BINARY')
        ORDER BY collation DESC LIMIT 1
    """).fetchone()
    hits = {term: {} for term in terms}
    if index:
        name = index[0].replace('"', '""')
        seek = f'SELECT node_id FROM main.nodes AS nodes INDEXED BY "{name}" WHERE keyword COLLATE {index[1]}=? LIMIT ?'
        for term in terms:
            hits[term].update((r[0], None) for r in db.execute(seek, (term, limits.candidate_l1)))

    fulltext = _fts_candidates(db, terms, limits.candidate_l2)
    # NOCASE does not implement Unicode casefold, and old snapshots have no
    # alias postings. Bound rows visited, not just the number of matches.
    limit = limits.legacy_scan_limit
    rows = db.execute("SELECT node_id,keyword,aliases FROM main.nodes ORDER BY rowid LIMIT ?", (limit + 1,))
    partial = Counter()
    for node_id, keyword, aliases in islice(rows, limit):
        names = {norm_key(keyword), *map(norm_key, _parse_string_array(aliases, "nodes.aliases", node_id))}
        for term in terms:
            if term in names:
                hits[term][node_id] = None
                continue
            for value in names:
                score = 100 if _is_meaningful_contains_match(term, value) else ratio(term, value)
                if score > partial[node_id]:
                    partial[node_id] = score
    _LOG.warning(
        "degraded: 旧图谱无词表，keyword_index=%s limit=%d truncated=%s；"
        "大小写、别名、模糊或摘要召回可能不完整，请在可写副本离线执行 migrate_terms",
        index[1] if index else "none", limit, rows.fetchone() is not None,
    )
    exact = _interleave(hits.values(), limits.candidate_l1)
    for node_id in exact:
        partial.pop(node_id, None)
    return exact, fulltext, [node_id for node_id, _ in partial.most_common(limits.candidate_l2)]


def candidate_rows(
    db: GraphRead, keys, raw_query, limits: EntityExtractionConfig,
    vector_ids=(), *, include_zero=False,
):
    terms = dict.fromkeys(k.primary for k in keys)
    for key in keys:
        terms.update(dict.fromkeys(sorted(key.alternate)))
    if raw_query:
        terms[norm_key(raw_query)] = None
    if not terms:
        return ()
    reader = db if isinstance(db, RepositoryRows) else _SQLiteCandidates(db)
    if reader.indexed():
        exact = _interleave(reader.exact(terms, limits.candidate_l1), limits.candidate_l1)
        fulltext = _fts_candidates(db, terms, limits.candidate_l2)
        partial = _interleave([_substrings(reader, t, limits.candidate_l2) for t in terms],
                              limits.candidate_l2)
        pending = reader.pending(limits.candidate_l2)
        if pending:
            _LOG.warning("degraded: 存在未重放的外部节点写入，仅有界补查；请离线执行 migrate_terms")
            partial = _interleave([pending, partial], limits.candidate_l2)
    else:
        # Pre-migration portable snapshots must stay read-only. Never build a
        # vocabulary or read the full corpus inside a request.
        exact, fulltext, partial = _legacy_candidates(db, terms, limits)
        include_zero = True

    vector = list(islice(vector_ids, limits.candidate_l3))
    ids = dict.fromkeys(exact[:limits.candidate_l4])
    ids.update(dict.fromkeys(_interleave([fulltext, partial, vector], limits.candidate_l4)))
    if include_zero and len(ids) < limits.candidate_l4:
        ids.update(dict.fromkeys(reader.head(limits.candidate_l4)))
    selected = tuple(islice(ids, limits.candidate_l4))
    if len(exact) == limits.candidate_l1 or len(partial) == limits.candidate_l2 or len(ids) > len(selected):
        _LOG.info("实体候选达到上限，召回可能不完整: exact=%d partial=%d vector=%d selected=%d",
                  len(exact), len(partial), len(vector), len(selected))
    if not selected:
        return ()
    return reader.nodes(selected)
