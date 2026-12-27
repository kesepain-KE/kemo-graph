"""单侧 current 原始窗口与 raw 邻接、诱导边和证据读取。"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import fields
from heapq import merge
from itertools import islice
from core.common.batching import batched
import json
from operator import itemgetter
import sqlite3

from core.storage.contracts.repository import (
    Direction, Edge, Ids, Neighbor, Neighbors, Node, Pattern, ProjectionPending, Side, StorageError,
)

from .graph_views import _GraphRead


_SIDES = {
    "forward": ("source_node_id", "target_node_id", "idx_edges_source", "idx_edges_source_target"),
    "backward": ("target_node_id", "source_node_id", "idx_edges_target", "idx_edges_target_source"),
}
_EDGE = tuple(f.name for f in fields(Edge))
_NODE = tuple(f.name for f in fields(Node))
_INDUCED = f"""
    SELECT {','.join(_EDGE)} FROM main.edges INDEXED BY idx_edges_source_id_target
    WHERE source_node_id=:source AND target_node_id IN (SELECT value FROM json_each(:ids))
    ORDER BY edge_id COLLATE BINARY LIMIT :limit
"""


def _strings(*values: str) -> None:
    if not all(isinstance(value, str) for value in values):
        raise TypeError("图查询参数必须是字符串")


def _keys(ids: Ids) -> tuple[str, ...]:
    if not isinstance(ids, Sequence) or isinstance(ids, (str, bytes, bytearray)):
        raise TypeError("节点 ID 必须是字符串序列")
    for key in ids:
        _strings(key)
    return tuple(dict.fromkeys(ids))


def _limit(value: int) -> None:
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("limit 必须是有符号 64 位正整数")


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
            SELECT {','.join(_EDGE)} FROM main.edges
            WHERE source_node_id=? AND relation=? AND target_node_id=?
        """, (left, relation, right))
        return Edge(**row) if row else None

    def window(self, anchor: str, side: Side, limit: int, after: str | None = None) -> Neighbors:
        self._tx.check()
        _strings(anchor, side)
        _limit(limit)
        if side not in _SIDES:
            raise ValueError("side 必须是 forward 或 backward")
        params = dict(anchor=anchor, at=self._pin.at, after=_position(after), limit=limit)
        if not self._tx.one("SELECT 1 FROM main.nodes WHERE node_id=?", (anchor,)):
            raise StorageError("邻接窗口锚点不存在")
        if self._current and not self._tx.one(
            self._current + "SELECT 1 FROM nodes WHERE node_id=:anchor", params
        ):
            raise ProjectionPending("邻接窗口锚点在当前投影中不可见")

        # 两个左连接均为唯一键点查，保留被投影屏蔽的原始行用于计数和续读。
        src, dst, index, _ = _SIDES[side]
        sql = self._current + f"""
            SELECT r.rowid, v.{',v.'.join(_EDGE)}, n.{',n.'.join(_NODE)}
            FROM main.edges r INDEXED BY {index}
            LEFT JOIN edges v ON v.edge_id=r.edge_id
            LEFT JOIN nodes n ON n.node_id=v.{dst}
            WHERE r.{src}=:anchor AND r.rowid>:after ORDER BY r.rowid LIMIT :limit
        """
        items = []
        examined, last = 0, None
        split = 1 + len(_EDGE)
        with self._tx.cursor(sql, params) as cursor:
            for row in cursor:
                examined += 1
                last = row[0]
                if row["node_id"] is not None:
                    edge = Edge(**dict(zip(_EDGE, row[1:split])))
                    node = Node(**dict(zip(_NODE, row[split:])))
                    items.append(Neighbor(edge=edge, node=node, side=side, current=True))
        return Neighbors(items=tuple(items), examined=examined, after=str(last) if examined else None)

    def _require_indexes(self, *names: str) -> None:
        for name in names:
            if not self._tx.one("SELECT 1 FROM main.sqlite_schema "
                                "WHERE type='index' AND tbl_name='edges' AND name=?", (name,)):
                raise StorageError("邻接索引未准备，请在可写副本初始化")

    def adjacent(self, anchor: str, direction: Direction, after: str | None, limit: int) -> Ids:
        self._tx.check()
        _strings(anchor, direction)
        _limit(limit)
        if direction not in ("forward", "backward", "both"):
            raise ValueError("direction 必须是 forward、backward 或 both")
        if after is not None:
            _strings(after)
        self._require_indexes("idx_edges_source_target", "idx_edges_target_source")
        if not self._tx.one("SELECT 1 FROM main.nodes WHERE node_id=?", (anchor,)):
            return ()
        params = dict(anchor=anchor, after=after, limit=limit)
        result = []
        with ExitStack() as stack:
            streams = []
            for side in _SIDES if direction == "both" else (direction,):
                src, dst, _, index = _SIDES[side]
                seek = f"AND {dst} COLLATE BINARY>:after" if after is not None else ""
                sql = f"""
                    SELECT DISTINCT {dst} COLLATE BINARY AS neighbor
                    FROM main.edges INDEXED BY {index}
                    WHERE {src}=:anchor {seek} ORDER BY neighbor LIMIT :limit
                """
                streams.append(stack.enter_context(self._tx.cursor(sql, params)))
            for (key,) in merge(*streams, key=itemgetter(0)):
                if not result or result[-1] != key:
                    result.append(key)
                    if len(result) == limit:
                        break
        return tuple(result)

    def induced(self, ids: Ids, limit: int) -> Sequence[Edge]:
        self._tx.check()
        _limit(limit)
        keys = _keys(ids)
        if not keys:
            return ()
        self._require_indexes("idx_edges_source_id_target")
        members = json.dumps(keys, ensure_ascii=False)
        best = ()
        try:
            for batch in batched(keys, 200):
                # 前批只保留全局前 limit 行，随本批各源的有序游标一起归并。
                with ExitStack() as stack:
                    streams = []
                    for source in batch:
                        params = dict(source=source, ids=members, limit=limit)
                        streams.append(stack.enter_context(self._tx.cursor(_INDUCED, params)))
                    rows = merge(best, *streams, key=itemgetter("edge_id"))
                    best = tuple(islice(rows, limit))
        except StorageError as exc:
            cause = exc.__cause__
            if hasattr(sqlite3, "SQLITE_INTERRUPT"):
                interrupted = getattr(cause, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT
            else:
                # Python 3.10 没有 SQLite 错误码，只识别驱动的精确中断错误。
                interrupted = isinstance(cause, sqlite3.OperationalError) and cause.args == ("interrupted",)
            if interrupted:
                raise StorageError("诱导边读取超时或被中断") from cause
            raise
        return tuple(Edge(**row) for row in best)

    def patterns(self, source: str, hash: str, nodes: Ids | None = None) -> Sequence[Pattern]:
        self._tx.check()
        _strings(source, hash)
        keys = _keys(nodes) if nodes is not None else None
        if not source or not hash or keys == ():
            return ()
        params = dict(source=source, hash=hash)
        where = ""
        if keys is not None:
            where = "AND ns.node_id IN (SELECT value FROM json_each(:ids))"
            params["ids"] = json.dumps(keys, ensure_ascii=False)
        rows = self._tx.all(f"""
            SELECT n.node_id,coalesce(m.keyword,n.keyword) AS keyword,
                   coalesce(m.aliases,n.aliases) AS aliases,m.evidence_text,m.char_start,m.confidence
            FROM main.node_sources ns JOIN main.nodes n USING(node_id)
            LEFT JOIN (
                SELECT mn.node_id,em.mention_id,em.keyword,em.aliases,em.evidence_text,
                       em.char_start,em.confidence
                FROM main.entity_mentions em JOIN main.mention_nodes mn USING(mention_id)
                WHERE em.source_id=:source AND em.content_hash=:hash
            ) m ON m.node_id=n.node_id
            WHERE ns.source_id=:source AND ns.content_hash=:hash {where}
            ORDER BY n.node_id COLLATE BINARY,m.mention_id IS NULL,m.mention_id COLLATE BINARY
        """, params)
        return tuple(Pattern(**row) for row in rows)
