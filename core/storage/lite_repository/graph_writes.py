"""仅 graph.db：绑定快照、词表和时序事件与对象在同一事务内提交。"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, replace
import sqlite3
from uuid import uuid4

from core.storage.contracts.repository import (
    UTC, Assertion, Bindings, Counts, Edge, EdgeLink, Effects, Fact, Group, Ids, Mentions, Node,
    NodeLink, Policy, Status, StorageError,
)
from core.storage.facts import change_status, record_fact, utc

from .graph_views import _GraphRead
from .graph_write_helpers import (
    effects, evidence_rank, has_managed_facts, ids_json, insert, plan_mentions, recalculate,
    require_nodes,
)


def _maximum(old, new):
    weight = new.evidence_weight
    if old.evidence_weight is not None and (weight is None or old.evidence_weight > weight):
        weight = old.evidence_weight
    if isinstance(new, NodeLink) and len(old.evidence or "") >= len(new.evidence or ""):
        new = replace(new, evidence=old.evidence)
    return replace(new, evidence_weight=weight)


class _GraphWrites(_GraphRead):
    def put_node(self, row: Node, expected_summary: str | None = None, create: bool = False) -> Node:
        self._tx.check(write=True)
        found = self.nodes((row.node_id,), "raw")
        if expected_summary is not None and (not found or found[0].summary != expected_summary):
            raise StorageError("节点摘要已变化")
        if create:
            if found and found[0] != row:
                raise StorageError("节点 ID 已存在且内容不同")
            if not found:
                insert(self._tx, row)
        elif not found:
            raise StorageError("节点不存在")
        elif found[0] != row:
            changed = self._tx.run("""
                UPDATE nodes SET keyword=:keyword,summary=:summary,aliases=:aliases,tags=:tags,
                    weight=:weight,has_entity_embedding=:has_entity_embedding,ref_count=:ref_count,
                    created_at=:created_at,updated_at=:updated_at
                WHERE node_id=:node_id AND (:expected IS NULL OR summary=:expected)
            """, dict(asdict(row), expected=expected_summary))
            if changed != 1:
                raise StorageError("节点摘要更新冲突")
        return self.nodes((row.node_id,), "raw")[0]

    def put_edge(self, row: Edge) -> Edge:
        self._tx.check(write=True)
        require_nodes(self._tx, (row.source_node_id, row.target_node_id))
        old = self.triple(row.source_node_id, row.relation, row.target_node_id)
        if old:
            if replace(row, edge_id=old.edge_id) != old:
                raise StorageError("三元组已存在且内容不同")
            return old
        insert(self._tx, row)
        return self.edges((row.edge_id,), "raw")[0]

    def _bind(self, kind, rows, policy):
        if not rows:
            return ()
        key = "edge_id" if kind == "edge" else "node_id"

        def pair(row):
            return getattr(row, key), row.source_id

        ids = sorted({getattr(row, key) for row in rows})

        def existing():
            return {pair(r): r for r in getattr(self.bindings(kind, ids), kind + "s")}

        before = existing()
        changed = {}
        for row in rows:
            if not row.source_id:
                raise ValueError("来源不能为空")
            k = pair(row)
            old = changed.get(k, before.get(k))
            changed[k] = _maximum(old, row) if old and policy == "max" else row
        for k, row in changed.items():
            if before.get(k) != row:
                insert(self._tx, row, keys=(key, "source_id"))
        after = existing()
        return tuple(after[k] for k in sorted(changed))

    def bind(self, nodes: Sequence[NodeLink], edges: Sequence[EdgeLink], policy: Policy) -> Bindings:
        self._tx.check(write=True)
        if policy not in ("replace", "max"):
            raise ValueError("绑定策略必须为 replace 或 max")
        with self._tx.savepoint():
            linked_edges = self._bind("edge", edges, policy)
            linked_nodes = self._bind("node", nodes, policy)
            self.recalc([r.node_id for r in linked_nodes], [r.edge_id for r in linked_edges])
            return Bindings(nodes=linked_nodes, edges=linked_edges)

    def unbind(self, source: str, nodes: Ids | None = None, edges: Ids | None = None) -> Bindings:
        self._tx.check(write=True)
        if not source:
            raise ValueError("解绑必须指定来源")
        all_links = nodes is None and edges is None
        with self._tx.savepoint():
            def remove(table, key, model, ids):
                if not all_links and not ids:
                    return ()
                sql = f"DELETE FROM {table} WHERE source_id=?"
                params = [source]
                if not all_links:
                    sql += f" AND {key} IN (SELECT value FROM json_each(?))"
                    params.append(ids_json(ids))
                with self._tx.cursor(sql + " RETURNING *", params, write=True) as cur:
                    return tuple(model(**r) for r in sorted(cur, key=lambda r: r[key]))

            old_edges = remove("edge_sources", "edge_id", EdgeLink, edges)
            old_nodes = remove("node_sources", "node_id", NodeLink, nodes)
            self.recalc([r.node_id for r in old_nodes], [r.edge_id for r in old_edges])
            return Bindings(nodes=old_nodes, edges=old_edges)

    def put_mentions(self, rows: Mentions) -> None:
        self._tx.check(write=True)
        if not (rows.entities or rows.assigned or rows.relations):
            return
        old_ids, old_relations, new = plan_mentions(self._tx, rows)
        touched = {r.node_id for r in new.assigned}
        with self._tx.savepoint():
            for (source, content_hash), ids in old_relations.items():
                self._tx.run("""DELETE FROM relation_mentions WHERE source_id=? AND content_hash=?
                                AND mention_id IN (SELECT value FROM json_each(?))""",
                             (source, content_hash, ids_json(ids)))
            if old_ids:
                touched.update(r[0] for r in self._tx.all(
                    "SELECT node_id FROM mention_nodes WHERE mention_id IN (SELECT value FROM json_each(?))",
                    (ids_json(old_ids),)))
                self._delete_mentions(None, old_ids, entity_only=True)
            for batch in (new.entities, new.assigned, new.relations):
                for row in batch:
                    insert(self._tx, row)
            if touched:
                self.recalc(tuple(touched), ())

    def remove_mentions(self, source: str | None, ids: Ids | None = None) -> Counts:
        self._tx.check(write=True)
        if source is None and ids is None:
            raise ValueError("删除提及必须指定范围")
        return self._delete_mentions(source, ids)

    def _delete_mentions(self, source, ids, *, entity_only=False):
        # 实体和关系的 ID 分属两张表，内部按实体级联时不得误删同 ID 的无关关系。
        params = dict(source=source, ids=ids_json(ids) if ids is not None else None)
        clauses = []
        if source is not None:
            clauses.append("source_id=:source")
        if ids is not None:
            clauses.append("mention_id IN (SELECT value FROM json_each(:ids))")
        scope = " AND ".join(clauses)
        selected = f"SELECT mention_id FROM entity_mentions WHERE {scope}"
        direct = "0" if entity_only else scope
        with self._tx.savepoint():
            relations = self._tx.run(f"""DELETE FROM relation_mentions WHERE ({direct})
                OR source_mention_id IN ({selected}) OR target_mention_id IN ({selected})""", params)
            assigned = self._tx.run(f"DELETE FROM mention_nodes WHERE mention_id IN ({selected})", params)
            entities = self._tx.run(f"DELETE FROM entity_mentions WHERE {scope}", params)
            return Counts(values=dict(entities=entities, relations=relations, assigned=assigned))

    def recalc(self, nodes: Ids, edges: Ids) -> Effects:
        self._tx.check(write=True)
        with self._tx.savepoint():
            edge_ids, removed = recalculate(self._tx, "edge", edges)
            node_ids, _ = recalculate(self._tx, "node", nodes)
            return effects(dict(nodes=len(node_ids), edges=len(edge_ids), removed_edges=removed),
                           nodes=node_ids, edges=edge_ids)

    def _remove(self, node=None, edge=None):
        tx = self._tx
        counts = dict(nodes=0, edges=0, node_sources=0, edge_sources=0, entities=0,
                      relations=0, assigned=0, group_nodes=0)
        sources, groups = set(), set()
        if node is not None:
            if not self.nodes((node,), "raw"):
                return effects(counts)
            edges = tuple(r.edge_id for r in self.incident((node,), "raw"))
            mids = tuple(r[0] for r in tx.all("SELECT mention_id FROM mention_nodes WHERE node_id=?", (node,)))
            if mids:
                sources.update(r[0] for r in tx.all(
                    "SELECT source_id FROM entity_mentions WHERE mention_id IN (SELECT value FROM json_each(?))",
                    (ids_json(mids),)))
                counts.update(self._delete_mentions(None, mids, entity_only=True).values)
            groups.update(r[0] for r in tx.all("SELECT group_id FROM group_nodes WHERE node_id=?", (node,)))
            sources.update(r[0] for r in tx.all("SELECT source_id FROM node_sources WHERE node_id=?", (node,)))
            counts["node_sources"] = tx.run("DELETE FROM node_sources WHERE node_id=?", (node,))
            counts["group_nodes"] = tx.run("DELETE FROM group_nodes WHERE node_id=?", (node,))
        else:
            rows = self.edges((edge,), "raw")
            if not rows:
                return effects(counts)
            row = rows[0]
            edges = (edge,)
            with tx.cursor("""
                DELETE FROM relation_mentions WHERE relation=?
                AND source_mention_id IN (SELECT mention_id FROM mention_nodes WHERE node_id=?)
                AND target_mention_id IN (SELECT mention_id FROM mention_nodes WHERE node_id=?)
                RETURNING source_id
            """, (row.relation, row.source_node_id, row.target_node_id), write=True) as cur:
                for r in cur:
                    counts["relations"] += 1
                    sources.add(r[0])
        if edges:
            params = (ids_json(edges),)
            where = "WHERE edge_id IN (SELECT value FROM json_each(?))"
            sources.update(r[0] for r in tx.all("SELECT source_id FROM edge_sources " + where, params))
            counts["edge_sources"] = tx.run("DELETE FROM edge_sources " + where, params)
            counts["edges"] = tx.run("DELETE FROM edges " + where, params)
        if node is not None:
            counts["nodes"] = tx.run("DELETE FROM nodes WHERE node_id=?", (node,))
            self._update_groups(groups)
        return effects(counts, nodes=(node,) if node is not None else (), edges=edges,
                       groups=groups, sources=sources)

    def remove_node(self, id: str) -> Effects:
        self._tx.check(write=True)
        with self._tx.savepoint():
            return self._remove(node=id)

    def remove_edge(self, id: str) -> Effects:
        self._tx.check(write=True)
        with self._tx.savepoint():
            return self._remove(edge=id)

    def _update_groups(self, ids):
        if ids:
            self._tx.run("""UPDATE groups SET node_count=(
                SELECT COUNT(*) FROM group_nodes m WHERE m.group_id=groups.group_id)
                WHERE group_id IN (SELECT value FROM json_each(?))""", (ids_json(ids),))

    def _merge_links(self, kind, keep, drop, sources):
        key = kind + "_id"
        rows = getattr(self.bindings(kind, (keep, drop)), kind + "s")
        kept = {r.source_id: r for r in rows if getattr(r, key) == keep}
        for row in rows:
            if getattr(row, key) != drop:
                continue
            sources.add(row.source_id)
            old = kept.get(row.source_id)
            if old and evidence_rank(self._tx, old) >= evidence_rank(self._tx, row):
                continue
            if has_managed_facts(self._tx, kind, (keep,), row.source_id):
                raise StorageError("合并将覆盖受保护的事实谱系")
            insert(self._tx, replace(row, **{key: keep}), keys=(key, "source_id"))

    def merge(self, keep: Node, drop: str) -> Effects:
        self._tx.check(write=True)
        tx, target = self._tx, keep.node_id
        if target == drop:
            raise StorageError("不能合并同一节点")
        require_nodes(tx, (target, drop))
        incident = tuple(self.incident((drop,), "raw"))
        affected = {e.edge_id for e in incident}
        if has_managed_facts(tx, "node", (drop,)) or has_managed_facts(tx, "edge", affected):
            raise StorageError("无法无损合并受保护的事实谱系")
        groups = tuple(r[0] for r in tx.all("SELECT group_id FROM group_nodes WHERE node_id=?", (drop,)))
        sources, remaining = set(), set()
        removed = 0
        with tx.savepoint():
            # 迁移绑定时仍需旧端点的提及证据，最后才能移动 assignment。
            self._merge_links("node", target, drop, sources)
            for edge in incident:
                left = target if edge.source_node_id == drop else edge.source_node_id
                right = target if edge.target_node_id == drop else edge.target_node_id
                old = edge.edge_id
                if left == right:
                    sources.update(r.source_id for r in self.bindings("edge", (old,)).edges)
                else:
                    dest = self.triple(left, edge.relation, right)
                    if dest is None and (left == edge.source_node_id or not tx.one(
                            "SELECT 1 FROM fact_versions WHERE kind='edge' AND subject_id=? LIMIT 1", (old,))):
                        tx.run("UPDATE edges SET source_node_id=?,target_node_id=? WHERE edge_id=?",
                               (left, right, old))
                        remaining.add(old)
                        sources.update(r.source_id for r in self.bindings("edge", (old,)).edges)
                        continue
                    if dest is None:
                        # 出发点变化即新谱系。保留原快照，不能让新绑定沿用旧 subject。
                        dest = self.put_edge(replace(edge, edge_id=str(uuid4()), source_node_id=left,
                                                     target_node_id=right))
                    self._merge_links("edge", dest.edge_id, old, sources)
                    remaining.add(dest.edge_id)
                removed += tx.run("DELETE FROM edges WHERE edge_id=?", (old,))
            assigned = tx.run("UPDATE mention_nodes SET node_id=? WHERE node_id=?", (target, drop))
            tx.run("""INSERT INTO group_nodes(group_id,node_id)
                      SELECT group_id,? FROM group_nodes WHERE node_id=?
                      ON CONFLICT(group_id,node_id) DO NOTHING""", (target, drop))
            self.put_node(keep)
            tx.run("DELETE FROM nodes WHERE node_id=?", (drop,))
            self._update_groups(groups)
            recalculated = self.recalc((target,), tuple(remaining))
            removed += recalculated.counts.values["removed_edges"]
            affected.update(remaining)
            return effects(dict(nodes=1, edges=removed, assigned=assigned, groups=len(groups)),
                           nodes=(target, drop), edges=affected, groups=groups, sources=sources)

    def put_group(self, row: Group, nodes: Ids) -> None:
        self._tx.check(write=True)
        members = tuple(dict.fromkeys(nodes))
        require_nodes(self._tx, members)
        with self._tx.savepoint():
            insert(self._tx, replace(row, node_count=len(members)), keys=("group_id",))
            self._tx.run("DELETE FROM group_nodes WHERE group_id=?", (row.group_id,))
            self._tx.run("INSERT INTO group_nodes(group_id,node_id) SELECT ?,value FROM json_each(?)",
                         (row.group_id, ids_json(members)))

    def invalidate_groups(self, ids: Ids | None = None) -> Effects:
        self._tx.check(write=True)
        sql, params = "DELETE FROM groups", ()
        if ids is not None:
            sql += " WHERE group_id IN (SELECT value FROM json_each(?))"
            params = (ids_json(ids),)
        with self._tx.cursor(sql + " RETURNING group_id", params, write=True) as cur:
            removed = [r[0] for r in cur]
        return effects(dict(groups=len(removed)), groups=removed)

    def refresh_terms(self, ids: Ids) -> None:
        self._tx.check(write=True)
        if not ids:
            return
        # INSERT pending 还会顺带排空另外 8 项；定向修复只用同一组 UDF，不触碰其他队列项。
        params = (ids_json(ids),)
        scope = "node_id IN (SELECT value FROM json_each(?))"
        with self._tx.savepoint():
            self._tx.run("DELETE FROM node_terms WHERE " + scope, params)
            self._tx.run("DELETE FROM node_grams WHERE " + scope, params)
            self._tx.run("""
                INSERT INTO node_terms(normalized_term,node_id,term_type,weight)
                SELECT j.value->>0,n.node_id,j.value->>1,j.value->>2
                FROM nodes n,json_each(entity_terms(n.keyword,n.aliases)) j WHERE n.""" + scope, params)
            self._tx.run("""
                INSERT INTO node_grams(gram,descriptive,node_id,refs,priority,sort_name)
                SELECT j.value->>0,j.value->>1,n.node_id,
                    CASE WHEN j.value->>1 THEN coalesce(n.ref_count,0) ELSE 0 END,
                    CASE WHEN j.value->>1 THEN coalesce(n.weight,0) ELSE 0 END,
                    CASE WHEN j.value->>1 THEN n.keyword ELSE '' END
                FROM nodes n,json_each(entity_grams(n.keyword,n.aliases,n.summary,n.tags)) j
                WHERE n.""" + scope, params)
            self._tx.run("DELETE FROM node_terms_pending WHERE " + scope, params)

    def record(self, assertion: Assertion) -> Fact:
        self._tx.check(write=True)
        with self._tx.savepoint():
            try:
                return Fact(**record_fact(self._tx.db, **asdict(assertion)))
            except sqlite3.Error as exc:
                raise StorageError("记录图事实失败") from exc

    def status(self, id: int, status: Status) -> Fact:
        self._tx.check(write=True)
        try:
            return Fact(**change_status(self._tx.db, id, status))
        except sqlite3.Error as exc:
            raise StorageError("变更图事实状态失败") from exc

    def archive(self, at: UTC) -> int:
        self._tx.check(write=True)
        # archive_expired 只接受墙钟；这里用调用方的固定归档截止时间。
        return self._tx.run("UPDATE fact_versions SET status='historical' "
                            "WHERE status='current' AND valid_until<=?", (utc(at),))
