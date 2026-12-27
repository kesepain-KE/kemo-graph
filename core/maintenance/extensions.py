"""按实际 Lite schema 巡检；只记录异常，不迁移、不重放、不改写事实。"""

import json

from core.storage.node_terms import _grams, _terms
from core.storage.chunk_index import _EVENTS, _INDEXES, _sync


def _fts(db):
    objects = {
        name: (kind, target, sql or "")
        for name, kind, target, sql in db.execute(
            "SELECT name,type,tbl_name,sql FROM r.sqlite_schema WHERE name GLOB 'chunk_*'"
        )
    }
    if "chunk_fts_v1" not in objects:
        partial = any(
            name in _INDEXES or name.startswith(("chunk_native_", "chunk_before_"))
            for name in objects
        )
        return dict(status="error" if partial else "warning", pending=None, detail="缺少 FTS 状态表")
    if objects["chunk_fts_v1"][0] != "table" or not any(
        row[1] == "pending" for row in db.execute("PRAGMA r.table_info(chunk_fts_v1)")
    ):
        return dict(status="error", pending=None, invalid=["chunk_fts_v1"])
    invalid = []
    for name in _INDEXES:
        kind, _, sql = objects.get(name, (None, None, ""))
        if kind != "table" or f"using fts5(content,{_INDEXES[name]})" not in sql.lower():
            invalid.append(name)
    for event, action in _EVENTS.items():
        for phase, marker in (
            ("native", _sync(event, "chunk_trigram")),
            ("before", "UPDATE chunk_fts_v1 SET pending=pending+1;"),
        ):
            name = f"chunk_{phase}_{event}"
            kind, target, sql = objects.get(name, (None, None, ""))
            timing = "AFTER" if phase == "native" else "BEFORE"
            if (
                kind != "trigger"
                or target != "chunks"
                or marker not in sql
                or f"{timing} {action} ON chunks" not in sql
            ):
                invalid.append(name)
    rows = db.execute("SELECT pending FROM r.chunk_fts_v1 LIMIT 2").fetchall()
    pending = rows[0][0] if len(rows) == 1 else None
    if not isinstance(pending, int) or pending < 0:
        invalid.append("chunk_fts_v1")
    return dict(
        status="error" if invalid else "warning" if pending else "healthy",
        pending=pending,
        invalid=invalid,
    )


def _check_postings(db, checks):
    # 只在后台逐节点复用写入端分词。队列中的旧/空投影均应留给原 worker。
    rows = db.execute("""
        SELECT node_id,keyword,aliases,summary,tags,coalesce(ref_count,0),coalesce(weight,0)
        FROM g.nodes n WHERE NOT EXISTS (
            SELECT 1 FROM g.node_terms_pending p WHERE p.node_id=n.node_id
        ) ORDER BY node_id
    """)
    for node, keyword, aliases, summary, tags, refs, weight in rows:
        expected_terms = {tuple(t) for t in json.loads(_terms(keyword, aliases))}
        expected_grams = {
            (gram, flag, refs if flag else 0, weight if flag else 0, keyword if flag else "")
            for gram, flag in json.loads(_grams(keyword, aliases, summary, tags))
        }
        for table, fields, expected in (
            ("node_terms", "normalized_term,term_type,weight", expected_terms),
            ("node_grams", "gram,descriptive,refs,priority,sort_name", expected_grams),
        ):
            actual = db.execute(f"SELECT {fields} FROM g.{table} WHERE node_id=?", (node,))
            if set(actual) != expected:
                item = checks[table]
                item["status"] = "error"
                item["count"] += 1
                if item["sample"] is None:
                    item["sample"] = node


def extension_checks(db):
    checks = {"chunk_fts_v1": _fts(db)}
    tables = {
        f"{schema}.{name}"
        for schema, name, kind, *_ in db.execute("PRAGMA table_list")
        if kind == "table"
    }

    def check(key, sql, severity="error"):
        count, sample = db.execute(
            f"WITH problems(id) AS ({sql}) SELECT count(*),min(id) FROM problems"
        ).fetchone()
        checks[key] = dict(status=severity if count else "healthy", count=count, sample=sample)

    if "main.source_scan" in tables:
        check(
            "source_scan",
            """SELECT m.source_id FROM source_scan m LEFT JOIN sources s USING(source_id)
            WHERE s.source_id IS NULL OR m.size_bytes<0 OR (s.exists_status='active'
            AND m.scanned_hash IS NOT NULL AND m.scanned_hash IS NOT s.content_hash)""",
            "warning",
        )

    for table, key in (
        ("g.entity_mentions", "mention_id"),
        ("g.relation_mentions", "mention_id"),
        ("r.chunks", "chunk_id"),
        ("r.chunk_nodes", "chunk_id"),
    ):
        schema, name = table.split(".")
        cols = {row[1] for row in db.execute(f"PRAGMA {schema}.table_info({name})")}
        problems = []
        if {"char_start", "char_end"} <= cols:
            problems.append("""(char_start IS NULL)<>(char_end IS NULL)
                OR char_start<0 OR char_end<=char_start""")
        if "confidence" in cols:
            problems.append("confidence NOT BETWEEN 0 AND 1")
        if table == "r.chunk_nodes" and {"weight", "evidence_type"} <= cols:
            problems.append("""weight IS NULL OR weight NOT BETWEEN 0 AND 1 OR weight<>CASE evidence_type
                WHEN 'direct' THEN 1.0 WHEN 'section' THEN 0.5 WHEN 'legacy' THEN 0.1
                WHEN 'document' THEN 0.1 ELSE weight END""")
        if (
            table == "r.chunk_nodes"
            and {"evidence_type", "char_start", "char_end", "evidence_text"} <= cols
        ):
            problems.append("""(evidence_type='direct' AND (char_start IS NULL OR char_end IS NULL
                OR evidence_text IS NULL OR length(evidence_text)<>char_end-char_start))""")
        if "source_ranges" in cols:
            problems.append("source_ranges IS NOT NULL AND NOT json_valid(source_ranges)")
        if problems:
            check(f"{name}_evidence", f"SELECT {key} FROM {table} WHERE " + " OR ".join(problems))
        if table == "r.chunks" and "content_hash" in cols:
            check(
                "chunk_binding",
                """SELECT c.chunk_id FROM r.chunks c JOIN sources s USING(source_id)
                WHERE c.content_hash IS NOT NULL AND c.content_hash IS NOT s.content_hash""",
            )

    terms = {"g.node_terms", "g.node_grams", "g.node_terms_pending"}
    if tables & terms:
        if not terms <= tables:
            checks["term_schema"] = dict(status="error", missing=sorted(terms - tables))
        for table in ("node_terms", "node_grams"):
            if f"g.{table}" in tables:
                check(
                    table,
                    f"""SELECT p.node_id FROM g.{table} p LEFT JOIN g.nodes n USING(node_id)
                    WHERE n.node_id IS NULL""",
                    "warning",
                )
        if terms <= tables:
            _check_postings(db, checks)
            check(
                "orphan_term_queue",
                """SELECT p.node_id FROM g.node_terms_pending p LEFT JOIN g.nodes n USING(node_id)
                WHERE n.node_id IS NULL""",
            )
            check(
                "missing_terms",
                """SELECT n.node_id FROM g.nodes n WHERE NOT EXISTS
                (SELECT 1 FROM g.node_terms t WHERE t.node_id=n.node_id)
                AND NOT EXISTS (SELECT 1 FROM g.node_terms_pending p WHERE p.node_id=n.node_id)""",
                "warning",
            )
        if "g.node_terms_pending" in tables:
            check("node_terms_pending", "SELECT node_id FROM g.node_terms_pending", "warning")

    facts = {"g.fact_versions", "g.fact_status_events"}
    if tables & facts and not facts <= tables:
        checks["fact_schema"] = dict(status="error", missing=sorted(facts - tables))
    if "g.fact_versions" in tables:
        check(
            "orphan_facts",
            """SELECT f.fact_id FROM g.fact_versions f
            WHERE NOT EXISTS (SELECT 1 FROM sources s WHERE s.source_id=f.source_id)""",
        )
        # 与 query_facts 使用相同的绑定键；同一绑定的历史版本可有不同内容哈希。
        check(
            "detached_facts",
            """SELECT f.fact_id FROM g.fact_versions f JOIN sources s USING(source_id)
            WHERE CASE f.kind
                WHEN 'node' THEN NOT EXISTS (SELECT 1 FROM g.node_sources n
                    WHERE n.node_id=f.subject_id AND n.source_id=f.source_id)
                WHEN 'edge' THEN NOT EXISTS (SELECT 1 FROM g.edge_sources e
                    WHERE e.edge_id=f.subject_id AND e.source_id=f.source_id)
            END""",
            "warning",
        )
        check(
            "fact_chain",
            """SELECT f.fact_id FROM g.fact_versions f
            LEFT JOIN g.fact_versions t ON t.fact_id=f.superseded_by
            WHERE f.superseded_by IS NOT NULL AND (t.fact_id IS NULL OR t.fact_id<=f.fact_id
                OR t.kind<>f.kind OR t.source_id<>f.source_id OR t.lineage_key<>f.lineage_key)""",
        )
        check(
            "fact_interval",
            """SELECT fact_id FROM g.fact_versions
            WHERE (valid_from IS NOT NULL AND julianday(valid_from) IS NULL)
               OR (valid_until IS NOT NULL AND julianday(valid_until) IS NULL)
               OR valid_from>valid_until""",
        )
        # 预约版本本身合法；只有当前投影能够证明是否被提前展示。
        check(
            "future_current_candidates",
            """SELECT fact_id FROM g.fact_versions
            WHERE status='current' AND julianday(valid_from)>julianday('now')""",
            "warning",
        )
    if facts <= tables:
        check(
            "fact_status_events",
            """WITH events AS (
            SELECT e.*,f.fact_id AS owner,
                lead(e.old_status,1,f.status) OVER (
                    PARTITION BY e.fact_id ORDER BY e.changed_at,e.event_id
                ) AS following
            FROM g.fact_status_events e LEFT JOIN g.fact_versions f USING(fact_id))
            SELECT event_id FROM events
            WHERE owner IS NULL OR julianday(changed_at) IS NULL
            OR new_status IS NULL OR new_status IS NOT following""",
        )
    return checks
