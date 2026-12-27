"""Heavy 图快照的 B0 只读基础查询。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from core.common.batching import batched
from uuid import uuid4
from typing import TypeVar

from core.storage.contracts import check_page
from core.storage.contracts.repository import (
    Assignment, Bindings, Counts, Cursor, Edge, EdgeLink, EntityMention, Group, Ids, Kind, Member,
    Mentions, Node, NodeLink, Order, Page, ProjectionPending, RelationMention, RevisionChanged,
    View, Visibility, Window,
)

from .graph_adjacency import _AdjacencyReads
from .graph_candidates import _CandidateReads
from .graph_facts import _FactReads
from .common import Session, driver_errors
from .graph_views import columns, keys, positive


_T = TypeVar("_T")


class _Stream(Iterator[_T]):
    """每次消费前检查快照，退出时关闭未耗尽的生成器和游标。"""

    def __init__(self, tx: Session, rows):
        self._tx = tx
        self._rows = rows
        tx.streams.callback(rows.close)

    def __next__(self) -> _T:
        self._tx.check()
        return next(self._rows)

    def close(self) -> None:
        if not self._tx.closed:
            self._tx.check()
            self._rows.close()


class HeavyGraphRepository(_CandidateReads, _FactReads, _AdjacencyReads):
    def _lookup(self, table, model, key, ids, view="raw", order=""):
        prefix, name, params = self._view(view)
        result = []
        for part in batched(keys(ids), 400):
            rows = self._tx.all(
                prefix + f"SELECT {columns(model)} FROM {name}{table} WHERE {key}=ANY(%(ids)s) {order}",
                dict(params, ids=list(part)),
            )
            grouped = defaultdict(list)
            for row in rows:
                grouped[row[key]].append(model(**row))
            for value in part:
                result.extend(grouped[value])
        return tuple(result)

    def nodes(self, ids: Ids, view: View) -> Sequence[Node]:
        return self._lookup("nodes", Node, "node_id", ids, view)

    def edges(self, ids: Ids, view: View) -> Sequence[Edge]:
        return self._lookup("edges", Edge, "edge_id", ids, view)

    def by_source(self, source: str, hash: str | None = None) -> Bindings:
        self._tx.check()
        where = "WHERE source_id=%s" + (" AND content_hash=%s" if hash is not None else "")
        params = (source,) if hash is None else (source, hash)
        nodes = self._tx.all(f"SELECT {columns(NodeLink)} FROM node_sources {where} ORDER BY node_id", params)
        edges = self._tx.all(f"SELECT {columns(EdgeLink)} FROM edge_sources {where} ORDER BY edge_id", params)
        return Bindings(nodes=tuple(NodeLink(**r) for r in nodes), edges=tuple(EdgeLink(**r) for r in edges))

    def bindings(self, kind: Kind, ids: Ids) -> Bindings:
        self._tx.check()
        if kind == "node":
            rows = self._lookup("node_sources", NodeLink, "node_id", ids, order="ORDER BY source_id")
            return Bindings(nodes=rows, edges=())
        if kind == "edge":
            rows = self._lookup("edge_sources", EdgeLink, "edge_id", ids, order="ORDER BY source_id")
            return Bindings(nodes=(), edges=rows)
        raise ValueError("kind 必须是 node 或 edge")

    def mentions(self, source: str, hash: str) -> Mentions:
        self._tx.check()
        where = "WHERE source_id=%s AND content_hash=%s"
        params = (source, hash)
        entities = self._tx.all(f"SELECT {columns(EntityMention)} FROM entity_mentions {where} "
                                "ORDER BY mention_id", params)
        relations = self._tx.all(f"SELECT {columns(RelationMention)} FROM relation_mentions {where} "
                                 "ORDER BY mention_id", params)
        assigned = self._tx.all("SELECT m.mention_id,m.node_id FROM mention_nodes m "
                                f"JOIN entity_mentions USING(mention_id) {where} ORDER BY m.mention_id", params)
        return Mentions(entities=tuple(EntityMention(**r) for r in entities),
                        relations=tuple(RelationMention(**r) for r in relations),
                        assigned=tuple(Assignment(**r) for r in assigned))

    def _rows(self, sql, params, batch):
        # 普通 psycopg 游标在 execute 时缓冲全部行，跨批归并使用事务级服务端游标。
        self._tx.check()
        with driver_errors(), self._tx.db.cursor(name="kg_graph_" + uuid4().hex) as cur:
            cur.execute(sql, params)
            while rows := cur.fetchmany(batch):
                self._tx.check()
                yield from rows

    def incident(self, ids: Ids, view: View, batch: int = 400) -> Iterator[Edge]:
        prefix, name, params = self._view(view)
        positive(batch)
        values = keys(ids)
        sql = prefix + f"""
            SELECT {columns(Edge)} FROM {name}edges
            WHERE source_node_id=ANY(%(ids)s) OR target_node_id=ANY(%(ids)s)
            ORDER BY edge_id
        """

        def read():
            previous = None
            for row in self._rows(sql, dict(params, ids=list(values)), batch):
                if row["edge_id"] != previous:
                    previous = row["edge_id"]
                    yield Edge(**row)

        return _Stream(self._tx, read())

    def counts(self) -> Counts:
        self._tx.check()
        return Counts(values=self._tx.one("""
            SELECT (SELECT COUNT(*) FROM nodes) AS node_count,
                   (SELECT COUNT(*) FROM edges) AS edge_count,
                   (SELECT COUNT(*) FROM groups) AS group_count
        """))

    def _page(self, table, model, key, window, order, view):
        prefix, name, params = self._view(view)
        rev = self._pin.rev
        limit, offset, after = window.limit, window.offset, window.after
        self._check_limit(limit)
        if after is not None and not isinstance(after, Cursor):
            raise ValueError("无效的图分页游标")
        check_page(limit, offset, after, None, rev)
        if offset >= 2**63 or order not in ("id", "nocase", "binary"):
            raise ValueError("无效的图分页参数")
        names = (key,) if order == "id" else ("keyword", key)
        sort = {"id": key, "nocase": "lower(keyword),node_id",
                "binary": 'keyword COLLATE "C",node_id'}[order]
        page = dict(params, limit=limit + 1, offset=offset)
        where = ""
        if after is not None:
            if after.revision is None:
                raise RevisionChanged(None, rev)
            if (after.order != order or not isinstance(after.keys, Sequence)
                    or isinstance(after.keys, (str, bytes, bytearray)) or len(after.keys) != len(names)
                    or not all(isinstance(v, str) for v in after.keys)):
                raise ValueError("无效的图分页游标")
            page.update(zip(names, after.keys))
            rhs = ",".join(f"%({k})s" for k in names)
            if order == "nocase":
                rhs = 'lower(%(keyword)s::text COLLATE "C"),%(node_id)s'
            where = f"WHERE ({sort}) > ({rhs})"
        total = self._tx.one(prefix + f"SELECT COUNT(*) AS total FROM {name}{table}", params)["total"]
        rows = self._tx.all(prefix + f"SELECT {columns(model)} FROM {name}{table} {where} "
                            f"ORDER BY {sort} LIMIT %(limit)s OFFSET %(offset)s", page)
        cursor = None
        if len(rows) > limit:
            cursor = Cursor(revision=rev, order=order, keys=tuple(rows[limit - 1][k] for k in names))
        return Page(items=tuple(model(**row) for row in rows[:limit]), total=total,
                    more=cursor is not None, after=cursor, rev=rev)

    def page_nodes(self, window: Window, order: Order, view: View) -> Page[Node]:
        return self._page("nodes", Node, "node_id", window, order, view)

    def page_edges(self, window: Window, view: View) -> Page[Edge]:
        return self._page("edges", Edge, "edge_id", window, "id", view)

    def _stream(self, model, sql, params, batch):
        positive(batch)

        def read():
            with ExitStack() as stack:
                rows = self._rows(sql, params, batch)
                stack.callback(rows.close)
                for row in rows:
                    yield model(**row)

        return _Stream(self._tx, read())

    def groups(
        self, ids: Ids | None, members: Ids | None, view: View, batch: int = 200,
    ) -> Iterator[Group]:
        prefix, name, params = self._view(view)
        clauses = []
        if ids is not None:
            clauses.append("group_id=ANY(%(ids)s)")
            params["ids"] = list(keys(ids))
        if members is not None:
            clauses.append("group_id IN (SELECT group_id FROM group_nodes WHERE node_id=ANY(%(members)s))")
            params["members"] = list(keys(members))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = prefix + f"SELECT {columns(Group)} FROM {name}groups{where} ORDER BY group_id"
        return self._stream(Group, sql, params, batch)

    def members(self, groups: Ids, view: View, batch: int = 400) -> Iterator[Member]:
        prefix, name, params = self._view(view)
        sql = prefix + f"""
            SELECT m.group_id,m.node_id FROM group_nodes m JOIN {name}groups g USING(group_id)
            WHERE m.group_id=ANY(%(ids)s) ORDER BY m.group_id,m.node_id
        """
        return self._stream(Member, sql, dict(params, ids=list(keys(groups))), batch)

    def top_members(self, groups: Ids, limit: int = 10) -> Sequence[Node]:
        prefix, name, params = self._view("current")
        self._check_limit(limit)
        params["ids"] = list(keys(groups))
        if not params["ids"]:
            return ()
        if self._tx.one(prefix + f"""
            SELECT 1 FROM unnest(%(ids)s::text[]) AS r(id)
            WHERE NOT EXISTS (SELECT 1 FROM {name}groups g WHERE g.group_id=r.id) LIMIT 1
        """, params):
            raise ProjectionPending("群组投影或时序视图暂不可用")
        rows = self._tx.all(prefix + f"""
            SELECT {columns(Node)} FROM {name}nodes WHERE node_id IN (
                SELECT node_id FROM group_nodes WHERE group_id=ANY(%(ids)s)
            ) ORDER BY ref_count DESC NULLS LAST,weight DESC NULLS LAST,keyword,node_id LIMIT %(limit)s
        """, dict(params, limit=limit))
        return tuple(Node(**r) for r in rows)

    def _visibility(self, table, key, ids):
        prefix, name, params = self._view("current")
        visible, missing = [], []
        for part in batched(keys(ids), 400):
            rows = self._tx.all(prefix + f"""
                SELECT r.{key}, EXISTS(SELECT 1 FROM {name}{table} v WHERE v.{key}=r.{key}) AS present
                FROM {table} r WHERE r.{key}=ANY(%(ids)s)
            """, dict(params, ids=list(part)))
            found = {row[key]: row["present"] for row in rows}
            missing.extend(value for value in part if value not in found)
            visible.extend(value for value in part if found.get(value))
        return tuple(visible), tuple(missing)

    def visible(self, nodes: Ids, groups: Ids) -> Visibility:
        self._tx.check()
        present_nodes, missing_nodes = self._visibility("nodes", "node_id", nodes)
        present_groups, missing_groups = self._visibility("groups", "group_id", groups)
        return Visibility(nodes=present_nodes, groups=present_groups,
                          missing_nodes=missing_nodes, missing_groups=missing_groups)


HeavyGraphReads = HeavyGraphRepository
