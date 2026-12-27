"""图写入的固定行映射、提及批次校验和证据比较。"""
from __future__ import annotations

from dataclasses import asdict, fields
from core.common.batching import batched
import json

from core.storage.contracts.repository import (
    Assignment, Counts, Edge, EdgeLink, Effects, EntityMention, Group, Mentions, Node, NodeLink,
    RelationMention, StorageError,
)

from core.storage import node_terms

from .graph_facts import latest_locked

_TABLES = {
    Node: "nodes", Edge: "edges", Group: "groups", NodeLink: "node_sources", EdgeLink: "edge_sources",
    EntityMention: "entity_mentions", RelationMention: "relation_mentions", Assignment: "mention_nodes",
}


def effects(counts, *, nodes=(), edges=(), groups=(), sources=()):
    return Effects(counts=Counts(values=counts), nodes=tuple(sorted(set(nodes))),
                   edges=tuple(sorted(set(edges))), groups=tuple(sorted(set(groups))),
                   sources=tuple(sorted(set(sources))))


def insert(tx, row, *, keys=()):
    model = type(row)
    table = _TABLES[model]
    names = [f.name for f in fields(model)]
    sql = f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join('%(' + n + ')s' for n in names)})"
    if keys:
        updates = ",".join(f"{n}=excluded.{n}" for n in names if n not in keys)
        sql += f" ON CONFLICT({','.join(keys)}) DO UPDATE SET {updates}"
    if tx.run(sql, asdict(row)) != 1:
        raise StorageError("图行写入冲突")


def require_nodes(tx, ids):
    for part in batched(sorted(set(ids)), 400):
        locked = tx.all("SELECT node_id FROM nodes WHERE node_id=ANY(%s) ORDER BY node_id FOR UPDATE",
                        (list(part),))
        if {r["node_id"] for r in locked} != set(part):
            raise StorageError("图节点不存在")


def register(tx, source):
    tx.run("INSERT INTO graph_origins(source_id) VALUES(%s) ON CONFLICT DO NOTHING", (source,))


def write_link(tx, row, *, changed=True):
    kind = "node" if isinstance(row, NodeLink) else "edge"
    key = kind + "_id"
    subject = getattr(row, key)
    if changed:
        register(tx, row.source_id)
        insert(tx, row, keys=(key, "source_id"))
    # 旧绑定可能尚无快照。即使绑定本身没有变化也要核对最新事实。
    latest = latest_locked(tx, kind, subject, row.source_id)
    evidence = getattr(row, "evidence", None)
    if latest:
        if latest["valid_from"] is not None or latest["status"] != "current":
            return
        if (latest["content_hash"] == row.content_hash and latest["evidence_weight"] == row.evidence_weight
                and (kind == "edge" or latest["evidence"] == evidence)):
            return
        if not tx.run("""
            UPDATE fact_versions SET status='historical'
            WHERE kind=%s AND subject_id=%s AND source_id=%s AND status='current'
        """, (kind, subject, row.source_id)):
            raise StorageError("绑定事实更新冲突")
    lineage = subject
    if kind == "edge":
        edge = tx.one("SELECT source_node_id,relation FROM edges WHERE edge_id=%s", (subject,))
        if not edge:
            raise StorageError("边不存在")
        lineage = json.dumps([edge["source_node_id"], edge["relation"]], ensure_ascii=False, separators=(",", ":"))
    if tx.run("""
        INSERT INTO fact_versions(kind,subject_id,source_id,lineage_key,content_hash,
                                  evidence_weight,evidence,recorded_basis)
        VALUES(%s,%s,%s,%s,%s,%s,%s,'binding')
    """, (kind, subject, row.source_id, lineage, row.content_hash, row.evidence_weight, evidence)) != 1:
        raise StorageError("绑定快照写入冲突")


def _unique(mapping, key, value):
    if mapping.setdefault(key, value) != value:
        raise StorageError("提及批次存在冲突")


def _natural(row):
    if isinstance(row, EntityMention):
        return row.source_id, row.content_hash, row.local_id
    return (row.source_id, row.content_hash, row.source_mention_id, row.relation, row.target_mention_id)


def plan_mentions(tx, rows: Mentions):
    """先验证整个批次，包括换版后仍存在的端点；不依赖 FK 异常撤销半批。"""
    versions, entities, relations, assignments = {}, {}, {}, {}
    for batch, target in ((rows.entities, entities), (rows.relations, relations)):
        keys = {}
        for row in batch:
            if not row.source_id or not row.content_hash:
                raise StorageError("提及缺少来源或版本")
            _unique(versions, row.source_id, row.content_hash)
            _unique(keys, _natural(row), row)
            _unique(target, row.mention_id, row)
    for row in rows.assigned:
        _unique(assignments, row.mention_id, row)
    require_nodes(tx, [row.node_id for row in assignments.values()])

    endpoints = set(assignments)
    for row in relations.values():
        endpoints.update((row.source_mention_id, row.target_mention_id))
    # 只有带实体的来源和哈希才替换整个集合；单独补关系或 assignment 不做差集删除。
    snapshots = {(row.source_id, row.content_hash) for row in rows.entities}
    switching = {source for source, _ in snapshots}
    available = dict(entities)
    old_ids = set()
    old_relations = {}
    for model, target in ((EntityMention, entities), (RelationMention, relations)):
        names = ",".join(f.name for f in fields(model))
        wanted = set(target)
        if model is EntityMention:
            wanted.update(endpoints)
        sql = f"""SELECT {names} FROM {_TABLES[model]}
                  WHERE source_id=ANY(%s)
                     OR mention_id=ANY(%s)"""
        keys = {_natural(row): row for row in target.values()}
        existing = tx.all(sql, (list(versions), list(wanted)))
        if model is EntityMention:
            # 仅首次写入新哈希时沿用原来的同源换版；更新已有快照不清理并存的其他版本。
            switching.difference_update(r["source_id"] for r in existing
                                        if (r["source_id"], r["content_hash"]) in snapshots)
        for data in existing:
            old = model(**data)
            mid = old.mention_id
            scope = old.source_id, old.content_hash
            if mid in target and target[mid].source_id != old.source_id:
                raise StorageError("提及 ID 已属于其他来源")
            if old.source_id in switching and scope not in snapshots:
                if model is EntityMention:
                    old_ids.add(mid)
                else:
                    old_relations.setdefault(scope, []).append(mid)
                continue
            if keys.get(_natural(old), old) != old or target.get(mid, old) != old:
                raise StorageError("提及自然键或 ID 冲突")
            if scope in snapshots and mid not in target:
                if model is EntityMention:
                    old_ids.add(mid)
                else:
                    old_relations.setdefault(scope, []).append(mid)
                continue
            target.pop(mid, None)
            if model is EntityMention:
                available[mid] = old

    for mid in endpoints:
        if mid not in available:
            raise StorageError("提及端点不存在")
    for row in rows.relations:
        for mid in (row.source_mention_id, row.target_mention_id):
            entity = available[mid]
            if (entity.source_id, entity.content_hash) != (row.source_id, row.content_hash):
                raise StorageError("提及端点来源或版本不一致")

    for data in tx.all("SELECT mention_id,node_id FROM mention_nodes WHERE mention_id=ANY(%s)",
                       (list(assignments),)):
        mid, node = data["mention_id"], data["node_id"]
        if mid not in old_ids and assignments.pop(mid).node_id != node:
            raise StorageError("提及已有不同节点")
    new = Mentions(entities=tuple(entities.values()), assigned=tuple(assignments.values()),
                   relations=tuple(relations.values()))
    return old_ids, old_relations, new


def has_managed_facts(tx, kind, ids, source=None):
    if not ids:
        return False
    condition = "" if source is None else " AND source_id=%s"
    params = (kind, list(ids)) if source is None else (kind, list(ids), source)
    return tx.one(f"""
        SELECT 1 FROM fact_versions WHERE kind=%s AND subject_id=ANY(%s) {condition}
          AND (valid_from IS NOT NULL OR status IN ('disputed','invalid')) LIMIT 1
    """, params) is not None


def recalculate(tx, kind, ids):
    table, key, counter = {
        "edge": ("edges", "edge_id", "support_count"),
        "node": ("nodes", "node_id", "ref_count"),
    }[kind]
    touched, removed = [], 0
    for part in batched(dict.fromkeys(ids), 400):
        rows = tx.all(f"""
            SELECT o.{key},o.{counter},o.weight,COUNT(b.source_id) AS n,MAX(b.evidence_weight) AS w
            FROM {table} o LEFT JOIN {kind}_sources b USING({key})
            WHERE o.{key}=ANY(%s) GROUP BY o.{key}
        """, (list(part),))
        for row in rows:
            subject, count, weight = row[key], row["n"], row["w"]
            touched.append(subject)
            if not count and kind == "edge":
                removed += tx.run("DELETE FROM edges WHERE edge_id=%s", (subject,))
                continue
            if not count:
                weight = 0.0
            if (count, weight) != (row[counter], row["weight"]):
                tx.run(f"UPDATE {table} SET {counter}=%s,weight=%s WHERE {key}=%s", (count, weight, subject))
                if kind == "node":
                    tx.run("UPDATE node_grams SET refs=%s,priority=%s WHERE node_id=%s AND descriptive=1",
                           (count, weight or 0.0, subject))
    return tuple(touched), removed


def refresh(tx, ids):
    for part in batched(dict.fromkeys(ids), 400):
        params = (list(part),)
        tx.run("DELETE FROM node_terms WHERE node_id=ANY(%s)", params)
        tx.run("DELETE FROM node_grams WHERE node_id=ANY(%s)", params)
        for row in tx.all("SELECT node_id,keyword,aliases,summary,tags,ref_count,weight "
                          "FROM nodes WHERE node_id=ANY(%s)", params):
            keyword, aliases = row["keyword"], row["aliases"]
            terms = node_terms._terms(keyword, aliases)
            grams = node_terms._grams(keyword, aliases, row["summary"], row["tags"])
            tx.run("""
                INSERT INTO node_terms(normalized_term,node_id,term_type,weight)
                SELECT j->>0,%s,j->>1,(j->>2)::double precision
                FROM jsonb_array_elements(%s::jsonb) AS t(j)
            """, (row["node_id"], terms))
            tx.run("""
                INSERT INTO node_grams(gram,descriptive,node_id,refs,priority,sort_name)
                SELECT j->>0,(j->>1)::integer,%s,
                       CASE WHEN j->>1='1' THEN %s::integer ELSE 0 END,
                       CASE WHEN j->>1='1' THEN %s::double precision ELSE 0 END,
                       CASE WHEN j->>1='1' THEN %s::text ELSE '' END
                FROM jsonb_array_elements(%s::jsonb) AS t(j)
            """, (row["node_id"], row["ref_count"] or 0, row["weight"] or 0.0, keyword, grams))
        tx.run("DELETE FROM node_terms_pending WHERE node_id=ANY(%s)", params)


def evidence_rank(tx, link):
    # 绑定行本身没有位置和置信度；只取匹配同一来源、版本、端点及权重的证据。
    if isinstance(link, NodeLink):
        subject = link.node_id
        join = """FROM entity_mentions m JOIN mention_nodes a USING(mention_id)
                  WHERE a.node_id=%s"""
    else:
        subject = link.edge_id
        join = """FROM relation_mentions m
                  JOIN mention_nodes a ON a.mention_id=m.source_mention_id
                  JOIN mention_nodes b ON b.mention_id=m.target_mention_id
                  JOIN edges e ON e.source_node_id=a.node_id AND e.target_node_id=b.node_id
                              AND e.relation=m.relation WHERE e.edge_id=%s"""
    row = tx.one(f"""
        SELECT m.char_start IS NOT NULL AND m.char_end IS NOT NULL AND m.evidence_text IS NOT NULL AS complete,
               coalesce(m.confidence,-1) AS confidence {join}
        AND m.source_id=%s AND m.content_hash=%s AND m.evidence_weight IS NOT DISTINCT FROM %s
        ORDER BY 1 DESC,2 DESC LIMIT 1
    """, (subject, link.source_id, link.content_hash, link.evidence_weight))
    weight = link.evidence_weight
    return (weight if weight is not None else float("-inf"), row["complete"] if row else False,
            row["confidence"] if row else -1)
