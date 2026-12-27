"""图写入的固定行映射、提及批次校验和证据比较。"""
from __future__ import annotations

from dataclasses import asdict, fields
import json

from core.storage.contracts.repository import (
    Assignment, Counts, Edge, EdgeLink, Effects, EntityMention, Group, Mentions, Node, NodeLink,
    RelationMention, StorageError,
)

_TABLES = {
    Node: "nodes", Edge: "edges", Group: "groups", NodeLink: "node_sources", EdgeLink: "edge_sources",
    EntityMention: "entity_mentions", RelationMention: "relation_mentions", Assignment: "mention_nodes",
}


def ids_json(ids):
    return json.dumps(tuple(dict.fromkeys(ids)), ensure_ascii=False)


def effects(counts, *, nodes=(), edges=(), groups=(), sources=()):
    return Effects(counts=Counts(values=counts), nodes=tuple(sorted(set(nodes))),
                   edges=tuple(sorted(set(edges))), groups=tuple(sorted(set(groups))),
                   sources=tuple(sorted(set(sources))))


def insert(tx, row, *, keys=()):
    model = type(row)
    table = _TABLES[model]
    names = [f.name for f in fields(model)]
    sql = f"INSERT INTO {table} ({','.join(names)}) VALUES ({','.join(':' + n for n in names)})"
    if keys:
        updates = ",".join(f"{n}=excluded.{n}" for n in names if n not in keys)
        sql += f" ON CONFLICT({','.join(keys)}) DO UPDATE SET {updates}"
    tx.run(sql, asdict(row))


def require_nodes(tx, ids):
    if ids and tx.one("""
        SELECT 1 FROM json_each(?) j WHERE NOT EXISTS
        (SELECT 1 FROM nodes WHERE node_id=j.value) LIMIT 1
    """, (ids_json(ids),)):
        raise StorageError("图节点不存在")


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
                  WHERE source_id IN (SELECT value FROM json_each(?))
                     OR mention_id IN (SELECT value FROM json_each(?))"""
        keys = {_natural(row): row for row in target.values()}
        existing = tx.all(sql, (ids_json(versions), ids_json(wanted)))
        if model is EntityMention:
            # 仅首次写入新哈希时沿用原来的同源换版；更新已有快照不清理并存的其他版本。
            switching.difference_update(r["source_id"] for r in existing
                                        if (r["source_id"], r["content_hash"]) in snapshots)
        for data in existing:
            old = model(**data)
            mid = old.mention_id
            scope = old.source_id, old.content_hash
            if old.source_id in switching and scope not in snapshots:
                if model is EntityMention:
                    old_ids.add(mid)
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

    for mid, node in tx.all("SELECT mention_id,node_id FROM mention_nodes "
                            "WHERE mention_id IN (SELECT value FROM json_each(?))",
                            (ids_json(assignments),)):
        if mid not in old_ids and assignments.pop(mid).node_id != node:
            raise StorageError("提及已有不同节点")
    new = Mentions(entities=tuple(entities.values()), assigned=tuple(assignments.values()),
                   relations=tuple(relations.values()))
    return old_ids, old_relations, new


def recalculate(tx, kind, ids):
    if not ids:
        return (), 0
    table, key, counter = {
        "edge": ("edges", "edge_id", "support_count"),
        "node": ("nodes", "node_id", "ref_count"),
    }[kind]
    rows = tx.all(f"""
        SELECT o.{key},o.{counter},o.weight,COUNT(b.source_id),MAX(b.evidence_weight)
        FROM {table} o LEFT JOIN {kind}_sources b USING({key})
        WHERE o.{key} IN (SELECT value FROM json_each(?)) GROUP BY o.{key}
    """, (ids_json(ids),))
    removed = 0
    for subject, old_count, old_weight, count, weight in rows:
        if not count and kind == "edge":
            removed += tx.run("DELETE FROM edges WHERE edge_id=?", (subject,))
            continue
        if not count:
            weight = 0.0
        if (count, weight) != (old_count, old_weight):
            tx.run(f"UPDATE {table} SET {counter}=?,weight=? WHERE {key}=?", (count, weight, subject))
    return tuple(row[0] for row in rows), removed


def has_managed_facts(tx, kind, ids, source=None):
    return tx.one("""
        SELECT 1 FROM fact_versions WHERE kind=? AND subject_id IN (SELECT value FROM json_each(?))
          AND (? IS NULL OR source_id=?)
          AND (valid_from IS NOT NULL OR status IN ('disputed','invalid')) LIMIT 1
    """, (kind, ids_json(ids), source, source)) is not None


def evidence_rank(tx, link):
    # 绑定行本身没有位置和置信度；只取匹配同一来源、版本、端点及权重的证据。
    if isinstance(link, NodeLink):
        subject = link.node_id
        join = """FROM entity_mentions m JOIN mention_nodes a USING(mention_id)
                  WHERE a.node_id=?"""
    else:
        subject = link.edge_id
        join = """FROM relation_mentions m
                  JOIN mention_nodes a ON a.mention_id=m.source_mention_id
                  JOIN mention_nodes b ON b.mention_id=m.target_mention_id
                  JOIN edges e ON e.source_node_id=a.node_id AND e.target_node_id=b.node_id
                              AND e.relation=m.relation WHERE e.edge_id=?"""
    row = tx.one(f"""
        SELECT m.char_start IS NOT NULL AND m.char_end IS NOT NULL AND m.evidence_text IS NOT NULL,
               coalesce(m.confidence,-1) {join}
        AND m.source_id=? AND m.content_hash=? AND m.evidence_weight IS ?
        ORDER BY 1 DESC,2 DESC LIMIT 1
    """, (subject, link.source_id, link.content_hash, link.evidence_weight))
    weight = link.evidence_weight
    return (weight if weight is not None else float("-inf"), *(row or (0, -1)))
