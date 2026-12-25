from __future__ import annotations
from core.common import required_text as _required_text
from core.common.cache import READ_CACHE, database_revision
import hashlib
import json
import sqlite3
from collections import deque
from contextlib import contextmanager
from typing import Any, Iterator, Literal, Sequence
from core.storage import DatabasePaths
from core.storage import connect_graph
from core.graph.pagination import _pagination, _require_revision, _validate_integer, _validate_pagination
from core.graph.errors import GraphNodeNotFoundError

GRAPH_VISUALIZATION_FORMAT_VERSION = "1"

_SQLITE_PARAMETER_CHUNK = 400

GraphDirection = Literal["forward", "backward", "both"]

_REVISION_QUERIES: tuple[tuple[str, str], ...] = (
    (
        "nodes",
        """
        SELECT node_id, keyword, summary, aliases, tags, weight, ref_count,
               created_at, updated_at
        FROM nodes ORDER BY node_id
        """,
    ),
    (
        "node_sources",
        """
        SELECT node_id, source_id, content_hash, evidence_weight, evidence
        FROM node_sources ORDER BY node_id, source_id
        """,
    ),
    (
        "edges",
        """
        SELECT edge_id, source_node_id, relation, target_node_id,
               weight, support_count, created_at
        FROM edges ORDER BY edge_id
        """,
    ),
    (
        "edge_sources",
        """
        SELECT edge_id, source_id, content_hash, evidence_weight
        FROM edge_sources ORDER BY edge_id, source_id
        """,
    ),
    (
        "groups",
        """
        SELECT group_id, summary, node_count, edge_count, created_at, updated_at
        FROM groups ORDER BY group_id
        """,
    ),
    (
        "group_nodes",
        """
        SELECT group_id, node_id FROM group_nodes ORDER BY group_id, node_id
        """,
    ),
)

def compute_graph_revision(connection: sqlite3.Connection) -> str:
    """为所有会影响可视化结果的 Graph 权威数据生成内容指纹。"""

    digest = hashlib.sha256()
    _feed_digest(digest, f"graph-visualization:{GRAPH_VISUALIZATION_FORMAT_VERSION}")
    for label, query in _REVISION_QUERIES:
        _feed_digest(digest, label)
        cursor = connection.execute(query)
        for row in cursor:
            _feed_digest(
                digest,
                json.dumps(
                    list(row),
                    ensure_ascii=False,
                    separators=(",", ":"),
                    allow_nan=False,
                ),
            )
    return digest.hexdigest()

def _cached_graph_revision(paths: DatabasePaths, connection: sqlite3.Connection) -> str:
    return READ_CACHE.get_or_load(
        ("graph-vis-revision", str(paths.graph_db.resolve())),
        lambda: database_revision(paths.graph_db),
        lambda: compute_graph_revision(connection),
        ttl=60,
    )


def get_visualization_meta(paths: DatabasePaths) -> dict[str, Any]:
    """返回加载可视化分页前所需的 revision、数量和群组摘要。"""

    with _graph_snapshot(paths) as connection:
        revision = _cached_graph_revision(paths, connection)
        counts = connection.execute(
            """
            SELECT (SELECT COUNT(*) FROM nodes) AS node_count,
                   (SELECT COUNT(*) FROM edges) AS edge_count,
                   (SELECT COUNT(*) FROM groups) AS group_count
            """
        ).fetchone()
        groups = _group_meta(connection)
    return {
        "revision": revision,
        "node_count": int(counts["node_count"]),
        "edge_count": int(counts["edge_count"]),
        "group_count": int(counts["group_count"]),
        "groups": groups,
    }

def list_visualization_nodes(
    paths: DatabasePaths,
    *,
    page: int = 1,
    page_size: int = 1000,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """稳定分页读取节点，附带来源 ID 和真实群组 ID。"""

    page, page_size = _validate_pagination(page, page_size, max_page_size=5000)
    with _graph_snapshot(paths) as connection:
        revision = _cached_graph_revision(paths, connection)
        _require_revision(expected_revision, revision)
        total = int(connection.execute("SELECT COUNT(*) FROM nodes").fetchone()[0])
        rows = connection.execute(
            """
            SELECT node_id, keyword, summary, aliases, tags, weight, ref_count,
                   created_at, updated_at
            FROM nodes
            ORDER BY keyword COLLATE NOCASE, node_id
            LIMIT ? OFFSET ?
            """,
            (page_size, (page - 1) * page_size),
        ).fetchall()
        nodes = _node_payloads(connection, rows)
    return {
        "revision": revision,
        "nodes": nodes,
        "pagination": _pagination(page, page_size, total),
    }

def list_visualization_edges(
    paths: DatabasePaths,
    *,
    page: int = 1,
    page_size: int = 2000,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """独立分页读取关系，避免节点翻页时重复发送全部关系。"""

    page, page_size = _validate_pagination(page, page_size, max_page_size=10000)
    with _graph_snapshot(paths) as connection:
        revision = _cached_graph_revision(paths, connection)
        _require_revision(expected_revision, revision)
        total = int(connection.execute("SELECT COUNT(*) FROM edges").fetchone()[0])
        rows = connection.execute(
            """
            SELECT edge_id, source_node_id, relation, target_node_id,
                   weight, support_count, created_at
            FROM edges ORDER BY edge_id
            LIMIT ? OFFSET ?
            """,
            (page_size, (page - 1) * page_size),
        ).fetchall()
    return {
        "revision": revision,
        "edges": [_edge_payload(row) for row in rows],
        "pagination": _pagination(page, page_size, total),
    }

def get_neighborhood(
    paths: DatabasePaths,
    node_id: str,
    *,
    depth: int = 2,
    direction: GraphDirection = "both",
    limit: int = 2000,
    edge_limit: int = 10000,
    expected_revision: str | None = None,
) -> dict[str, Any]:
    """按节点 ID 执行按层索引 BFS；避免整张 edges 表全表扫描。"""

    node_id = _required_text(node_id, "node_id")
    depth = _validate_integer(depth, "depth", minimum=1, maximum=10)
    limit = _validate_integer(limit, "limit", minimum=1, maximum=10000)
    edge_limit = _validate_integer(
        edge_limit,
        "edge_limit",
        minimum=1,
        maximum=50000,
    )
    if direction not in {"forward", "backward", "both"}:
        raise ValueError("direction 必须是 forward、backward 或 both")

    with _graph_snapshot(paths) as connection:
        revision = _cached_graph_revision(paths, connection)
        _require_revision(expected_revision, revision)
        if connection.execute(
            "SELECT 1 FROM nodes WHERE node_id = ?", (node_id,)
        ).fetchone() is None:
            raise GraphNodeNotFoundError(f"节点不存在：{node_id}")

        depth_by_id: dict[str, int] = {node_id: 0}
        frontier: list[str] = [node_id]
        truncated = False
        for _hop in range(depth):
            if not frontier or len(depth_by_id) >= limit:
                break
            frontier_edges = _query_frontier_edges(connection, frontier, direction)
            adjacent: dict[str, set[str]] = {}
            frontier_set = set(frontier)
            for row in frontier_edges:
                src = str(row["source_node_id"])
                dst = str(row["target_node_id"])
                if direction in {"forward", "both"} and src in frontier_set:
                    adjacent.setdefault(src, set()).add(dst)
                if direction in {"backward", "both"} and dst in frontier_set:
                    adjacent.setdefault(dst, set()).add(src)
            next_frontier: list[str] = []
            for current_id in frontier:
                cur_depth = depth_by_id[current_id]
                for neighbor in sorted(adjacent.get(current_id, ())):
                    if neighbor in depth_by_id:
                        continue
                    if len(depth_by_id) >= limit:
                        truncated = True
                        continue
                    depth_by_id[neighbor] = cur_depth + 1
                    next_frontier.append(neighbor)
            frontier = next_frontier

        ordered_ids = sorted(depth_by_id, key=lambda item: (depth_by_id[item], item))
        node_rows = _node_rows_by_ids(connection, ordered_ids)
        nodes = _node_payloads(connection, node_rows, depth_by_id=depth_by_id)

        visible = set(depth_by_id)
        induced_rows: dict[str, sqlite3.Row] = {}
        for chunk in _chunks(ordered_ids, _SQLITE_PARAMETER_CHUNK):
            placeholders = ",".join("?" for _ in chunk)
            for row in connection.execute(
                f"""
                SELECT edge_id, source_node_id, relation, target_node_id,
                       weight, support_count, created_at
                FROM edges
                WHERE source_node_id IN ({placeholders})
                """,
                tuple(chunk),
            ).fetchall():
                if row["target_node_id"] in visible:
                    induced_rows[str(row["edge_id"])] = row
        sorted_induced = [induced_rows[eid] for eid in sorted(induced_rows)]
        edges_truncated = len(sorted_induced) > edge_limit
        selected_edges = [_edge_payload(row) for row in sorted_induced[:edge_limit]]
        groups = _groups_for_nodes(connection, nodes)

    return {
        "revision": revision,
        "anchor_node_id": node_id,
        "depth": depth,
        "direction": direction,
        "node_limit": limit,
        "edge_limit": edge_limit,
        "truncated": truncated,
        "edges_truncated": edges_truncated,
        "nodes": nodes,
        "edges": selected_edges,
        "groups": groups,
    }

@contextmanager
def _graph_snapshot(paths: DatabasePaths) -> Iterator[sqlite3.Connection]:
    connection = connect_graph(paths)
    connection.execute("BEGIN")
    try:
        yield connection
    finally:
        connection.rollback()
        connection.close()

def _feed_digest(digest: Any, value: str | bytes) -> None:
    encoded = value if isinstance(value, bytes) else value.encode("utf-8")
    digest.update(len(encoded).to_bytes(8, "big"))
    digest.update(encoded)

def _node_payloads(
    connection: sqlite3.Connection,
    rows: Sequence[sqlite3.Row],
    *,
    depth_by_id: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    node_ids = [str(row["node_id"]) for row in rows]
    source_ids = _related_values(
        connection,
        "node_sources",
        "node_id",
        "source_id",
        node_ids,
    )
    group_ids = _related_values(
        connection,
        "group_nodes",
        "node_id",
        "group_id",
        node_ids,
    )
    nodes: list[dict[str, Any]] = []
    for row in rows:
        node_id = str(row["node_id"])
        payload = {
            "node_id": node_id,
            "keyword": row["keyword"],
            "summary": row["summary"],
            "aliases": _decode_string_list(row["aliases"], "aliases"),
            "tags": _decode_string_list(row["tags"], "tags"),
            "weight": float(row["weight"] or 0.0),
            "ref_count": int(row["ref_count"] or 0),
            "source_ids": source_ids.get(node_id, []),
            "group_ids": group_ids.get(node_id, []),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if depth_by_id is not None:
            payload["depth"] = depth_by_id[node_id]
        nodes.append(payload)
    return nodes

def _related_values(
    connection: sqlite3.Connection,
    table: str,
    key_column: str,
    value_column: str,
    keys: Sequence[str],
) -> dict[str, list[str]]:
    result = {key: [] for key in keys}
    for chunk in _chunks(keys, _SQLITE_PARAMETER_CHUNK):
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            f"""
            SELECT {key_column}, {value_column} FROM {table}
            WHERE {key_column} IN ({placeholders})
            ORDER BY {key_column}, {value_column}
            """,
            tuple(chunk),
        ).fetchall()
        for row in rows:
            result[str(row[key_column])].append(str(row[value_column]))
    return result

def _decode_string_list(value: Any, name: str) -> list[str]:
    if value in (None, ""):
        return []
    try:
        decoded = json.loads(str(value))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"图谱节点的 {name} 不是合法 JSON 数组") from exc
    if not isinstance(decoded, list) or any(
        not isinstance(item, str) for item in decoded
    ):
        raise ValueError(f"图谱节点的 {name} 不是字符串数组")
    return decoded

def _edge_payload(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "edge_id": row["edge_id"],
        "source_node_id": row["source_node_id"],
        "relation": row["relation"],
        "target_node_id": row["target_node_id"],
        "weight": float(row["weight"] or 0.0),
        "support_count": int(row["support_count"] or 0),
        "created_at": row["created_at"],
    }

def _group_meta(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        {
            "group_id": row["group_id"],
            "summary": row["summary"],
            "node_count": int(row["node_count"] or 0),
            "edge_count": int(row["edge_count"] or 0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        for row in connection.execute(
            """
            SELECT group_id, summary, node_count, edge_count, created_at, updated_at
            FROM groups ORDER BY group_id
            """
        ).fetchall()
    ]

def _build_adjacency(
    edge_rows: Sequence[sqlite3.Row],
    direction: GraphDirection,
) -> dict[str, set[str]]:
    adjacency: dict[str, set[str]] = {}
    for row in edge_rows:
        source = str(row["source_node_id"])
        target = str(row["target_node_id"])
        if direction in {"forward", "both"}:
            adjacency.setdefault(source, set()).add(target)
        if direction in {"backward", "both"}:
            adjacency.setdefault(target, set()).add(source)
    return adjacency

def _bounded_bfs(
    adjacency: dict[str, set[str]],
    anchor_id: str,
    *,
    depth: int,
    limit: int,
) -> tuple[dict[str, int], bool]:
    depth_by_id = {anchor_id: 0}
    pending = deque([anchor_id])
    truncated = False
    while pending:
        current = pending.popleft()
        current_depth = depth_by_id[current]
        if current_depth >= depth:
            continue
        for neighbor in sorted(adjacency.get(current, ())):
            if neighbor in depth_by_id:
                continue
            if len(depth_by_id) >= limit:
                truncated = True
                continue
            depth_by_id[neighbor] = current_depth + 1
            pending.append(neighbor)
    return depth_by_id, truncated

def _query_frontier_edges(
    connection: sqlite3.Connection,
    frontier: Sequence[str],
    direction: GraphDirection,
) -> list[sqlite3.Row]:
    rows: list[sqlite3.Row] = []
    for chunk in _chunks(frontier, _SQLITE_PARAMETER_CHUNK):
        placeholders = ",".join("?" for _ in chunk)
        if direction in {"forward", "both"}:
            rows.extend(
                connection.execute(
                    f"""
                    SELECT edge_id, source_node_id, target_node_id
                    FROM edges
                    WHERE source_node_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
            )
        if direction in {"backward", "both"}:
            rows.extend(
                connection.execute(
                    f"""
                    SELECT edge_id, source_node_id, target_node_id
                    FROM edges
                    WHERE target_node_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
            )
    return rows


def _node_rows_by_ids(
    connection: sqlite3.Connection,
    node_ids: Sequence[str],
) -> list[sqlite3.Row]:
    rows_by_id: dict[str, sqlite3.Row] = {}
    for chunk in _chunks(node_ids, _SQLITE_PARAMETER_CHUNK):
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            f"""
            SELECT node_id, keyword, summary, aliases, tags, weight, ref_count,
                   created_at, updated_at
            FROM nodes WHERE node_id IN ({placeholders})
            """,
            tuple(chunk),
        ).fetchall()
        rows_by_id.update((str(row["node_id"]), row) for row in rows)
    missing = [node_id for node_id in node_ids if node_id not in rows_by_id]
    if missing:
        raise ValueError(f"图谱关系引用了不存在的节点：{', '.join(missing[:5])}")
    return [rows_by_id[node_id] for node_id in node_ids]

def _groups_for_nodes(
    connection: sqlite3.Connection,
    nodes: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    members: dict[str, list[str]] = {}
    for node in nodes:
        for group_id in node["group_ids"]:
            members.setdefault(group_id, []).append(str(node["node_id"]))
    if not members:
        return []

    rows_by_id: dict[str, sqlite3.Row] = {}
    group_ids = sorted(members)
    for chunk in _chunks(group_ids, _SQLITE_PARAMETER_CHUNK):
        placeholders = ",".join("?" for _ in chunk)
        rows = connection.execute(
            f"""
            SELECT group_id, summary, node_count, edge_count, created_at, updated_at
            FROM groups WHERE group_id IN ({placeholders})
            """,
            tuple(chunk),
        ).fetchall()
        rows_by_id.update((str(row["group_id"]), row) for row in rows)

    result: list[dict[str, Any]] = []
    for group_id in group_ids:
        row = rows_by_id.get(group_id)
        if row is None:
            raise ValueError(f"群组成员引用了不存在的群组：{group_id}")
        result.append(
            {
                "group_id": group_id,
                "summary": row["summary"],
                "node_count": int(row["node_count"] or 0),
                "edge_count": int(row["edge_count"] or 0),
                "node_ids": sorted(members[group_id]),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )
    return result

def _chunks(values: Sequence[str], size: int) -> Iterator[Sequence[str]]:
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]
