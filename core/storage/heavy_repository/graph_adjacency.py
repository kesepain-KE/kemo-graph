"""按原始位置截取窗口，再投影；UI 邻接和证据读取固定 raw。"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import fields
from heapq import merge
from itertools import islice
from core.common.batching import batched
from operator import itemgetter

from core.storage.contracts.repository import (
    Direction, Edge, Ids, Neighbor, Neighbors, Node, Pattern, ProjectionPending, Side, StorageError,
)

from .graph_views import _GraphRead, columns, keys, positive

_SIDES = {
    "forward": ("source_node_id", "target_node_id", "src"),
    "backward": ("target_node_id", "source_node_id", "dst"),
}


def _select(model, alias):
    return ",".join(f"{alias}.{f.name} AS {alias}_{f.name}" for f in fields(model))


def _unpack(model, alias, row):
    return model(**{f.name: row[alias + "_" + f.name] for f in fields(model)})


def _strings(*values: str) -> None:
    if not all(isinstance(value, str) for value in values):
        raise TypeError("图查询参数必须是字符串")


def _position(after: str | None) -> int:
    if after is None:
        return 0
    _strings(after)
    if not after.isascii() or not after.isdecimal():
        raise ValueError("无效的邻接窗口游标")
    digits = after.lstrip("0") or "0"
    if len(digits) > 19 or int(digits) >= 2**63:
        raise ValueError("邻接窗口游标超出范围")
    return int(digits)


class _AdjacencyReads(_GraphRead):
    def triple(self, left: str, relation: str, right: str) -> Edge | None:
        self._tx.check()
        _strings(left, relation, right)
        row = self._tx.one(f"""
            SELECT {columns(Edge)} FROM edges
            WHERE source_node_id=%s AND relation=%s AND target_node_id=%s
        """, (left, relation, right))
        return Edge(**row) if row else None

    def window(self, anchor: str, side: Side, limit: int, after: str | None = None) -> Neighbors:
        prefix, name, params = self._view("current")
        _strings(anchor, side)
        positive(limit)
        if side not in _SIDES:
            raise ValueError("side 必须是 forward 或 backward")
        position = _position(after)
        if not self._tx.one("SELECT 1 FROM nodes WHERE node_id=%s", (anchor,)):
            raise StorageError("邻接窗口锚点不存在")
        if name and not self._tx.one(prefix + "SELECT 1 FROM visible_nodes WHERE node_id=%(anchor)s",
                                     dict(params, anchor=anchor)):
            raise ProjectionPending("邻接窗口锚点在当前投影中不可见")
        if self._version < 3:
            raise StorageError("邻接位置要求显式升级到 v3")
        _, dst, side_key = _SIDES[side]
        sql = (prefix + "," if prefix else "WITH ") + f"""
            w AS MATERIALIZED (
                SELECT edge_id,pos FROM edge_order WHERE {side_key}=%(anchor)s AND pos>%(after)s
                ORDER BY pos LIMIT %(limit)s
            )
            SELECT w.pos,{_select(Edge, "e")},{_select(Node, "n")} FROM w
            LEFT JOIN {name}edges e ON e.edge_id=w.edge_id
            LEFT JOIN {name}nodes n ON n.node_id=e.{dst} ORDER BY w.pos
        """
        items = []
        examined, last = 0, None
        with self._tx.cursor(sql, dict(params, anchor=anchor, after=position, limit=limit)) as cursor:
            for row in cursor:
                examined += 1
                last = row["pos"]
                if row["n_node_id"] is not None and row["e_edge_id"] is not None:
                    items.append(Neighbor(edge=_unpack(Edge, "e", row), node=_unpack(Node, "n", row),
                                          side=side, current=True))
        return Neighbors(items=tuple(items), examined=examined, after=str(last) if examined else None)

    def adjacent(self, anchor: str, direction: Direction, after: str | None, limit: int) -> Ids:
        self._tx.check()
        _strings(anchor, direction)
        positive(limit)
        if direction not in ("forward", "backward", "both"):
            raise ValueError("direction 必须是 forward、backward 或 both")
        if after is not None:
            _strings(after)
        if not self._tx.one("SELECT 1 FROM nodes WHERE node_id=%s", (anchor,)):
            return ()
        result = []
        with ExitStack() as stack:
            streams = []
            for side in _SIDES if direction == "both" else (direction,):
                src, dst, _ = _SIDES[side]
                seek = f'AND {dst} COLLATE "C">%s' if after is not None else ""
                params = (anchor, after, limit) if after is not None else (anchor, limit)
                sql = f"""
                    SELECT DISTINCT {dst} COLLATE "C" AS neighbor FROM edges
                    WHERE {src}=%s {seek} ORDER BY neighbor LIMIT %s
                """
                streams.append(stack.enter_context(self._tx.cursor(sql, params)))
            for row in merge(*streams, key=itemgetter("neighbor")):
                key = row["neighbor"]
                if not result or result[-1] != key:
                    result.append(key)
                    if len(result) == limit:
                        break
        return tuple(result)

    def induced(self, ids: Ids, limit: int) -> Sequence[Edge]:
        self._tx.check()
        positive(limit)
        members = list(keys(ids))
        best = ()
        for part in batched(members, 200):
            rows = self._tx.all(f"""
                SELECT {columns(Edge)} FROM edges
                WHERE source_node_id=ANY(%s) AND target_node_id=ANY(%s)
                ORDER BY edge_id LIMIT %s
            """, (list(part), members, limit))
            best = tuple(islice(merge(best, rows, key=itemgetter("edge_id")), limit))
        return tuple(Edge(**row) for row in best)

    def patterns(self, source: str, hash: str, nodes: Ids | None = None) -> Sequence[Pattern]:
        self._tx.check()
        _strings(source, hash)
        selected = keys(nodes) if nodes is not None else None
        if not source or not hash or selected == ():
            return ()
        params = dict(source=source, hash=hash)
        where = ""
        if selected is not None:
            where = "AND ns.node_id =ANY(%(ids)s)"
            params["ids"] = list(selected)
        rows = self._tx.all(f"""
            SELECT n.node_id,coalesce(m.keyword,n.keyword) AS keyword,
                   coalesce(m.aliases,n.aliases) AS aliases,m.evidence_text,m.char_start,m.confidence
            FROM node_sources ns JOIN nodes n USING(node_id)
            LEFT JOIN (
                SELECT mn.node_id,em.mention_id,em.keyword,em.aliases,em.evidence_text,
                       em.char_start,em.confidence
                FROM entity_mentions em JOIN mention_nodes mn USING(mention_id)
                WHERE em.source_id=%(source)s AND em.content_hash=%(hash)s
            ) m ON m.node_id=n.node_id
            WHERE ns.source_id=%(source)s AND ns.content_hash=%(hash)s {where}
            ORDER BY n.node_id COLLATE "C",m.mention_id IS NULL,m.mention_id COLLATE "C"
        """, params)
        return tuple(Pattern(**row) for row in rows)
