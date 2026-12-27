"""Bind local literal evidence only, independently of graph/RAG build order."""

from __future__ import annotations

from collections import defaultdict
from contextlib import closing
import json
from uuid import uuid4

from ahocorasick_rs import AhoCorasick

from core.common import now_iso
from core.documents.evidence import Sections, whole_term
from core.storage import connect_graph, connect_rag, get_knowledge_base_lock


def source_patterns(paths, source_id, content_hash, node_ids=None):
    if node_ids is not None and not node_ids:
        return {}
    patterns = defaultdict(set)
    with closing(connect_graph(paths)) as graph:
        rows = graph.execute("""
            SELECT n.node_id, COALESCE(m.keyword,n.keyword) AS keyword,
                   COALESCE(m.aliases,n.aliases) AS aliases, m.evidence_text,
                   m.char_start, m.confidence
            FROM node_sources ns JOIN nodes n USING(node_id)
            LEFT JOIN (
                SELECT mn.node_id, em.* FROM entity_mentions em
                JOIN mention_nodes mn USING(mention_id)
                WHERE em.source_id=? AND em.content_hash=?
            ) m ON m.node_id=n.node_id
            WHERE ns.source_id=? AND ns.content_hash=?
        """, (source_id, content_hash, source_id, content_hash))
        for row in rows:
            node_id = row["node_id"]
            if node_ids is not None and node_id not in node_ids:
                continue
            for term in (row["keyword"], *json.loads(row["aliases"] or "[]")):
                if term.strip():
                    patterns[term].add((node_id, None, 1.0))
            if row["evidence_text"] and row["char_start"] is not None:
                patterns[row["evidence_text"]].add(
                    (node_id, row["char_start"], row["confidence"])
                )
    return patterns


def direct_links(chunks, patterns):
    if not patterns:
        return
    terms = list(patterns)
    matcher = AhoCorasick(terms)
    ambiguous = {term for term, owners in patterns.items()
                 if len({owner[0] for owner in owners}) > 1}
    for chunk in chunks:
        text = chunk["content"]
        runs = chunk["source_ranges"]
        if runs is not None:
            ranges = json.loads(runs)
        elif chunk["char_start"] is not None:
            ranges = [(0, len(text), chunk["char_start"], chunk["section_id"])]
        else:
            continue
        found = {}
        for a, b, offset, section in ranges:
            for index, left, right in matcher.find_matches_as_indexes(text[a:b], overlapping=True):
                term = terms[index]
                owners = patterns[term]
                start = offset + left
                for node_id, quote_start, confidence in owners:
                    if term in ambiguous:
                        continue
                    if quote_start is not None:
                        if start != quote_start:
                            continue
                    elif not whole_term(text, a + left, a + right):
                        continue
                    priority = (quote_start is not None, len(term), -start, confidence)
                    if node_id not in found or priority > found[node_id][0]:
                        found[node_id] = (priority, section, start, term)
        for node_id, (priority, section, start, term) in found.items():
            yield (chunk["chunk_id"], node_id, section, start, start + len(term),
                   term, priority[-1])


def bind_chunks(db, source_id, content_hash, patterns, *, missing_only=False):
    if not patterns:
        return
    chunks = db.execute("""
        SELECT chunk_id, content, char_start, source_ranges, section_id
        FROM chunks WHERE source_id=? AND content_hash=?
    """, (source_id, content_hash))
    insert = """
        INSERT INTO chunk_nodes (
            chunk_id, node_id, section_id, char_start, char_end, evidence_text,
            confidence, evidence_type, weight
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'direct', 1.0)
    """
    if missing_only:
        insert += " ON CONFLICT(chunk_id, node_id) DO NOTHING"
    db.executemany(insert, direct_links(chunks, patterns))


def repair_chunk_nodes_for_source(paths, source_id: str) -> int:
    """Fill missing direct links for one ready revision, never replace existing evidence."""
    if paths.read_only:
        raise ValueError("只读知识库不能修复证据")
    for path in (paths.rag_db, paths.sources_db, paths.graph_db):
        if not path.is_file():
            raise FileNotFoundError(path)
    with get_knowledge_base_lock(paths.data_dir), closing(connect_rag(paths)) as db, db:
        db.execute("ATTACH DATABASE ? AS sourcesdb", (str(paths.sources_db),))
        db.execute("ATTACH DATABASE ? AS graphdb", (str(paths.graph_db),))
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""
            SELECT content_hash FROM sourcesdb.sources
            WHERE source_id=? AND exists_status='active'
              AND graph_status='ready' AND rag_status='ready'
              AND content_hash=graph_hash AND content_hash=rag_hash
        """, (source_id,)).fetchone()
        if not row or not row[0]:
            raise ValueError("来源不存在、未就绪或版本不一致")
        patterns = source_patterns(paths, source_id, row[0])
        before = db.total_changes
        bind_chunks(db, source_id, row[0], patterns, missing_only=True)
        return db.total_changes - before


def record_tool_mentions(db, source_id, content_hash, text):
    """Tools supply names but no verbatim relation quote. Keep these facts unlocated."""
    sections = Sections(text)
    mentions = {}
    for row in db.execute("""
        SELECT n.node_id, n.keyword, n.summary, n.aliases, n.tags, ns.evidence_weight
        FROM node_sources ns JOIN nodes n USING(node_id)
        WHERE ns.source_id=? AND ns.content_hash=?
    """, (source_id, content_hash)):
        node = row["node_id"]
        mention = mentions[node] = str(uuid4())
        aliases = row["aliases"] or "[]"
        weight = row["evidence_weight"]
        location = sections.mention(None, weight, (row["keyword"], *json.loads(aliases)))
        db.execute("""
            INSERT INTO entity_mentions (
                mention_id, source_id, content_hash, local_id, keyword, summary,
                aliases, tags, evidence_weight, created_at,
                section_id, char_start, char_end, evidence_text, evidence_type, confidence
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (mention, source_id, content_hash, node, row["keyword"], row["summary"],
              aliases, row["tags"] or "[]", weight, now_iso(), *location))
        db.execute("INSERT INTO mention_nodes(mention_id,node_id) VALUES(?,?)", (mention, node))

    for left, relation, right, weight in db.execute("""
        SELECT e.source_node_id, e.relation, e.target_node_id, es.evidence_weight
        FROM edge_sources es JOIN edges e USING(edge_id)
        WHERE es.source_id=? AND es.content_hash=?
    """, (source_id, content_hash)):
        if left in mentions and right in mentions:
            db.execute("""
                INSERT INTO relation_mentions (
                    mention_id, source_id, content_hash, source_mention_id, relation,
                    target_mention_id, evidence_weight, created_at, evidence_type
                ) VALUES (?,?,?,?,?,?,?,?,'document')
            """, (str(uuid4()), source_id, content_hash, mentions[left], relation,
                  mentions[right], weight, now_iso()))
