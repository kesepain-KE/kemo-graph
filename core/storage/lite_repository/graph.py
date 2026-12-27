"""Lite 图快照的 B0 只读基础查询。"""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import ExitStack
from dataclasses import fields
from heapq import merge
from core.common.batching import batched
import json
from operator import itemgetter
from typing import TYPE_CHECKING, TypeVar

from core.storage.contracts import check_page
from core.storage.contracts.repository import (
    Assignment, Bindings, Counts, Cursor, Edge, EdgeLink, EntityMention, Group, Ids, Kind, Member,
    Mentions, Node, NodeLink, Order, Page, ProjectionPending, RelationMention, RevisionChanged,
    View, Visibility, Window,
)

from .graph_adjacency import _AdjacencyReads
from .graph_candidates import _CandidateReads
from .graph_facts import _FactReads
from .graph_views import _GraphRead
from .graph_writes import _GraphWrites

if TYPE_CHECKING:
    from .unit_of_work import _Session


def _columns(model) -> str:
    return ",".join(field.name for field in fields(model))


def _batches(ids: Ids, batch: int = 400):
    for keys in batched(dict.fromkeys(ids), min(batch, 400)):
        params = {f"id{i}": key for i, key in enumerate(keys)}
        yield keys, ",".join(f":{name}" for name in params), params


_T = TypeVar("_T")


class _Stream(Iterator[_T]):
    """每次消费前检查快照，退出时关闭未耗尽的生成器和游标。"""

    def __init__(self, tx: _Session, rows):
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


class _Incident(_Stream[Edge]):
    """每批一个有序游标，归并时只需比较相邻边。"""

    def __init__(self, tx: _Session, prefix: str, at: str, ids: Ids, batch: int):
        super().__init__(tx, self._read(prefix, at, ids, batch))

    def _read(self, prefix, at, ids, batch):
        with ExitStack() as stack:
            streams = []
            for _, marks, params in _batches(ids, batch):
                sql = prefix + f"""
                    SELECT {_columns(Edge)} FROM edges
                    WHERE source_node_id IN ({marks}) OR target_node_id IN ({marks})
                    ORDER BY edge_id
                """
                streams.append(stack.enter_context(self._tx.cursor(sql, dict(params, at=at))))
            previous = None
            for row in merge(*streams, key=itemgetter("edge_id")):
                if row["edge_id"] != previous:
                    previous = row["edge_id"]
                    yield Edge(**row)


def _ids(values: Ids) -> str:
    return json.dumps(tuple(dict.fromkeys(values)), ensure_ascii=False)


class _GroupReads(_GraphRead):
    def _stream(self, model, sql, params, batch):
        if type(batch) is not int or batch <= 0:
            raise ValueError("batch 必须是正整数")

        def read():
            with self._tx.cursor(sql, params) as cursor:
                while rows := cursor.fetchmany(min(batch, 400)):
                    for row in rows:
                        yield model(**row)

        return _Stream(self._tx, read())

    def groups(
        self, ids: Ids | None, members: Ids | None, view: View, batch: int = 200,
    ) -> Iterator[Group]:
        prefix = self._view(view)
        params = {"at": self._pin.at}
        clauses = []
        if ids is not None:
            clauses.append("group_id IN (SELECT value FROM json_each(:ids))")
            params["ids"] = _ids(ids)
        if members is not None:
            clauses.append("group_id IN (SELECT group_id FROM group_nodes "
                           "WHERE node_id IN (SELECT value FROM json_each(:members)))")
            params["members"] = _ids(members)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = prefix + f"SELECT {_columns(Group)} FROM groups{where} ORDER BY group_id"
        return self._stream(Group, sql, params, batch)

    def members(self, groups: Ids, view: View, batch: int = 400) -> Iterator[Member]:
        sql = self._view(view) + """
            SELECT m.group_id,m.node_id FROM group_nodes m JOIN groups g ON g.group_id=m.group_id
            WHERE m.group_id IN (SELECT value FROM json_each(:ids))
            ORDER BY m.group_id,m.node_id
        """
        return self._stream(Member, sql, dict(at=self._pin.at, ids=_ids(groups)), batch)

    def top_members(self, groups: Ids, limit: int = 10) -> Sequence[Node]:
        self._tx.check()
        self._check_limit(limit)
        params = dict(ids=_ids(groups), at=self._pin.at, limit=limit)
        missing = self._tx.one(self._current + """
            SELECT 1 FROM json_each(:ids) requested WHERE NOT EXISTS (
                SELECT 1 FROM groups g WHERE g.group_id=requested.value
            ) LIMIT 1
        """, params)
        if missing:
            raise ProjectionPending("群组投影或时序视图暂不可用")
        rows = self._tx.all(self._current + f"""
            SELECT {_columns(Node)} FROM nodes WHERE node_id IN (
                SELECT node_id FROM group_nodes WHERE group_id IN (SELECT value FROM json_each(:ids))
            ) ORDER BY ref_count DESC,weight DESC,keyword,node_id LIMIT :limit
        """, params)
        return tuple(Node(**row) for row in rows)


class LiteGraphRepository(_GroupReads, _CandidateReads, _FactReads, _AdjacencyReads):

    def _lookup(self, table, model, key, ids, prefix="", order=""):
        self._tx.check()
        result = []
        for keys, marks, params in _batches(ids):
            rows = self._tx.all(
                prefix + f"SELECT {_columns(model)} FROM {table} WHERE {key} IN ({marks}) {order}",
                dict(params, at=self._pin.at),
            )
            grouped = defaultdict(list)
            for row in rows:
                grouped[row[key]].append(model(**row))
            for value in keys:
                result.extend(grouped[value])
        return tuple(result)

    def nodes(self, ids: Ids, view: View) -> Sequence[Node]:
        return self._lookup("nodes", Node, "node_id", ids, self._view(view))

    def edges(self, ids: Ids, view: View) -> Sequence[Edge]:
        return self._lookup("edges", Edge, "edge_id", ids, self._view(view))

    def by_source(self, source: str, hash: str | None = None) -> Bindings:
        where = "WHERE source_id=?" + (" AND content_hash=?" if hash is not None else "")
        params = (source,) if hash is None else (source, hash)
        nodes = self._tx.all(f"SELECT {_columns(NodeLink)} FROM node_sources {where} ORDER BY node_id", params)
        edges = self._tx.all(f"SELECT {_columns(EdgeLink)} FROM edge_sources {where} ORDER BY edge_id", params)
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
        where = "WHERE source_id=? AND content_hash=?"
        params = (source, hash)
        entities = self._tx.all(f"SELECT {_columns(EntityMention)} FROM entity_mentions {where} "
                                "ORDER BY mention_id", params)
        relations = self._tx.all(f"SELECT {_columns(RelationMention)} FROM relation_mentions {where} "
                                 "ORDER BY mention_id", params)
        assigned = self._tx.all("SELECT m.mention_id,m.node_id FROM mention_nodes m "
                                f"JOIN entity_mentions USING(mention_id) {where} ORDER BY m.mention_id", params)
        return Mentions(entities=tuple(EntityMention(**r) for r in entities),
                        relations=tuple(RelationMention(**r) for r in relations),
                        assigned=tuple(Assignment(**r) for r in assigned))

    def incident(self, ids: Ids, view: View, batch: int = 400) -> Iterator[Edge]:
        prefix = self._view(view)
        if type(batch) is not int or batch <= 0:
            raise ValueError("batch 必须是正整数")
        return _Incident(self._tx, prefix, self._pin.at, ids, batch)

    def counts(self) -> Counts:
        row = self._tx.one("""
            SELECT (SELECT COUNT(*) FROM nodes) AS node_count,
                   (SELECT COUNT(*) FROM edges) AS edge_count,
                   (SELECT COUNT(*) FROM groups) AS group_count
        """)
        return Counts(values=dict(row))

    def _page(self, table, model, key, window: Window, order: Order, view: View):
        prefix = self._view(view)
        rev = self._pin.rev
        limit, offset, after = window.limit, window.offset, window.after
        check_page(limit, offset, after, None, rev)
        if order not in ("id", "nocase", "binary"):
            raise ValueError("无效的排序方式")
        keys = (key,) if order == "id" else ("keyword", key)
        sort = {"id": key, "nocase": "keyword COLLATE NOCASE,node_id",
                "binary": "keyword COLLATE BINARY,node_id"}[order]
        params = {"at": self._pin.at, "limit": limit + 1, "offset": offset}
        where = ""
        if after is not None:
            if after.revision is None:
                raise RevisionChanged(after.revision, rev)
            if (after.order != order or not isinstance(after.keys, Sequence)
                    or isinstance(after.keys, str) or len(after.keys) != len(keys)
                    or not all(isinstance(value, str) for value in after.keys)):
                raise ValueError("无效的图分页游标")
            params.update(zip(keys, after.keys))
            where = f"WHERE ({sort}) > ({','.join(':' + name for name in keys)})"
        total = self._tx.one(prefix + f"SELECT COUNT(*) FROM {table}", params)[0]
        rows = self._tx.all(prefix + f"SELECT {_columns(model)} FROM {table} {where} "
                            f"ORDER BY {sort} LIMIT :limit OFFSET :offset", params)
        cursor = None
        if len(rows) > limit:
            cursor = Cursor(revision=rev, order=order, keys=tuple(rows[limit - 1][name] for name in keys))
        return Page(items=tuple(model(**r) for r in rows[:limit]), total=total,
                    more=cursor is not None, after=cursor, rev=rev)

    def page_nodes(self, window: Window, order: Order, view: View) -> Page[Node]:
        return self._page("nodes", Node, "node_id", window, order, view)

    def page_edges(self, window: Window, view: View) -> Page[Edge]:
        return self._page("edges", Edge, "edge_id", window, "id", view)

    def _visibility(self, table, key, ids):
        visible, missing = [], []
        for keys, marks, params in _batches(ids):
            rows = self._tx.all(self._current + f"""
                SELECT r.{key}, EXISTS(SELECT 1 FROM {table} v WHERE v.{key}=r.{key})
                FROM main.{table} r WHERE r.{key} IN ({marks})
            """, dict(params, at=self._pin.at))
            found = dict(rows)
            for value in keys:
                if value not in found:
                    missing.append(value)
                elif found[value]:
                    visible.append(value)
        return tuple(visible), tuple(missing)

    def visible(self, nodes: Ids, groups: Ids) -> Visibility:
        self._tx.check()
        present_nodes, missing_nodes = self._visibility("nodes", "node_id", nodes)
        present_groups, missing_groups = self._visibility("groups", "group_id", groups)
        return Visibility(nodes=present_nodes, groups=present_groups,
                          missing_nodes=missing_nodes, missing_groups=missing_groups)


class LiteGraphWriteRepository(LiteGraphRepository, _GraphWrites):
    """仅写单元暴露写端口，快照仍只有 29 项读取能力。"""
