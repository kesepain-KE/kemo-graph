from __future__ import annotations
import time
from contextlib import closing
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any
import numpy as np
from core.storage import connect_graph, connect_rag
from core.rag.index import FaissIndexManager, _as_float32_matrix
from core.rag.errors import IndexIntegrityError, RAGQueryError
from core.rag.models import PreparedQuery
from core.rag.auxiliary_records import _auxiliary_row_is_fresh, _auxiliary_row_matches_graph, _normalize_auxiliary_records, _normalize_object_ids, _summary_hash
from core.common import elapsed_ms as _elapsed_ms
from core.rag.fusion import _fuse_vector_hits
from core.rag.validation import _validate_prepared_query
from core.rag.vectors import _validate_vector_space_id


def _validate_auxiliary_query(query: str, top_k: int) -> None:
    if not isinstance(query, str) or not query.strip():
        raise RAGQueryError("query 必须是非空字符串")
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
        raise RAGQueryError("top_k 必须是大于等于 1 的整数")


def _auxiliary_limit(prepared: PreparedQuery, top_k: int, pool_size: int) -> int:
    return max(top_k * 2, pool_size) if len(prepared.plan.variants) > 1 else top_k


def _rank_auxiliary(vector_scores: Mapping[int, float], object_by_vector: Mapping[int, str],
                    details: Mapping[str, dict[str, Any]], weight: float) -> list[dict[str, Any]]:
    return [
        {**details[object_by_vector[i]], "score": float(score) * weight}
        for i, score in sorted(vector_scores.items(), key=lambda item: item[1], reverse=True)
    ]


class RAGAuxiliary:
    """Entity and community vector operations sharing one engine runtime."""

    def __init__(self, engine) -> None:
        self.engine = engine

    def _sync_auxiliary_vectors(
        self,
        kind: str,
        records: Sequence[tuple[str, str]],
    ) -> dict[str, Any]:
        table, id_column, manager = self._auxiliary_spec(kind)
        normalized = _normalize_auxiliary_records(records, id_column)
        if not normalized:
            return {"updated": 0, "skipped": 0, "vector_space_id": None}

        object_ids = list(normalized)
        placeholders = ",".join("?" for _ in object_ids)
        connection = connect_rag(self.engine.paths)
        try:
            existing_rows = connection.execute(
                f"""
                SELECT vector_id, {id_column}, summary_hash, dimensions,
                       model_name, vector_space_id
                FROM {table}
                WHERE {id_column} IN ({placeholders})
                """,
                tuple(object_ids),
            ).fetchall()
        finally:
            connection.close()
        existing = {str(row[id_column]): row for row in existing_rows}
        pending = [
            (object_id, summary)
            for object_id, summary in normalized.items()
            if not _auxiliary_row_is_fresh(
                existing.get(object_id),
                summary,
                self.engine.settings,
            )
        ]
        if not pending:
            return {
                "updated": 0,
                "skipped": len(normalized),
                "vector_space_id": self._auxiliary_vector_space_id(kind),
            }

        started_at = time.perf_counter()
        embedding_result = self.engine._embed_texts(
            [summary for _, summary in pending],
            input_type="document",
        )
        matrix = _as_float32_matrix(
            embedding_result.vectors,
            self.engine.settings.models.embedding_dimensions,
        )
        if len(matrix) != len(pending):
            raise IndexIntegrityError(
                f"{kind} Embedding 返回数量不一致："
                f"期望 {len(pending)}，实际 {len(matrix)}"
            )
        vector_space_id = _validate_vector_space_id(
            embedding_result.vector_space_id
        )
        pending_ids = [object_id for object_id, _ in pending]
        pending_placeholders = ",".join("?" for _ in pending_ids)
        connection = connect_rag(self.engine.paths)
        try:
            connection.execute("BEGIN IMMEDIATE")
            manager.prepare(connection)
            old_vector_ids = [
                int(row["vector_id"])
                for row in connection.execute(
                    f"""
                    SELECT vector_id FROM {table}
                    WHERE {id_column} IN ({pending_placeholders})
                    """,
                    tuple(pending_ids),
                ).fetchall()
            ]
            connection.execute(
                f"DELETE FROM {table} WHERE {id_column} IN ({pending_placeholders})",
                tuple(pending_ids),
            )
            retained_space = manager.retained_space(connection)
            if retained_space and retained_space != vector_space_id:
                raise IndexIntegrityError(
                    f"不能在 {table} 中混用 vector_space_id："
                    f"现有={retained_space}，新增={vector_space_id}"
                )
            now = datetime.now(timezone.utc).isoformat()
            new_vector_ids: list[int] = []
            for (object_id, summary), vector in zip(pending, matrix, strict=True):
                cursor = connection.execute(
                    f"""
                    INSERT INTO {table} (
                        {id_column}, summary, summary_hash, vector_blob,
                        dimensions, model_name, vector_space_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        object_id,
                        summary,
                        _summary_hash(summary),
                        vector.tobytes(),
                        self.engine.settings.models.embedding_dimensions,
                        self.engine.settings.models.embedding,
                        vector_space_id,
                        now,
                        now,
                    ),
                )
                new_vector_ids.append(int(cursor.lastrowid))
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        try:
            manager.replace(old_vector_ids, new_vector_ids, matrix)
        except Exception as replace_error:
            try:
                manager.ensure()
            except Exception as rebuild_error:
                raise IndexIntegrityError(
                    f"{kind} FAISS 增量替换失败，且无法从 SQLite 恢复："
                    f"replace={replace_error}; rebuild={rebuild_error}"
                ) from rebuild_error
        self.engine._log_event(
            "auxiliary_embedding_build",
            f"kind={kind}, updated={len(pending)}, model={self.engine.settings.models.embedding}",
            _elapsed_ms(started_at),
        )
        return {
            "updated": len(pending),
            "skipped": len(normalized) - len(pending),
            "vector_space_id": vector_space_id,
        }

    def _search_auxiliary_vectors(
        self,
        kind: str,
        query: str,
        top_k: int,
        weight: float,
        *,
        prepared_query: PreparedQuery | None = None,
    ) -> list[dict[str, Any]]:
        _validate_auxiliary_query(query, top_k)
        _, _, manager = self._auxiliary_spec(kind)
        if manager.count == 0:
            return []

        prepared = prepared_query or self.engine.prepare_query(query)
        _validate_prepared_query(query, prepared)
        embedding = prepared.embedding
        database_space = self._auxiliary_vector_space_id(kind)
        if database_space is not None and embedding.vector_space_id != database_space:
            raise RAGQueryError(
                f"查询向量空间与 {kind} 索引不一致："
                f"查询={embedding.vector_space_id}，索引={database_space}"
            )
        per_query_limit = _auxiliary_limit(prepared, top_k, self.engine.settings.query_planning.candidate_pool_size)
        raw_hits = manager.search(embedding.vectors, per_query_limit, expected_space=database_space)
        vector_scores = _fuse_vector_hits(
            raw_hits,
            prepared.plan.weights,
            self.engine.settings.query_planning.rrf_k,
        )
        return self._load_auxiliary_results(kind, vector_scores, float(weight))[:top_k]

    def _load_auxiliary_results(
        self,
        kind: str,
        vector_scores: Mapping[int, float],
        weight: float,
    ) -> list[dict[str, Any]]:
        if not vector_scores:
            return []
        table, id_column, _ = self._auxiliary_spec(kind)
        placeholders = ",".join("?" for _ in vector_scores)
        connection = connect_rag(self.engine.paths)
        try:
            rows = connection.execute(
                f"""
                SELECT vector_id, {id_column} FROM {table}
                WHERE vector_id IN ({placeholders})
                """,
                tuple(vector_scores),
            ).fetchall()
        finally:
            connection.close()
        found_ids = {int(row["vector_id"]) for row in rows}
        if found_ids != set(vector_scores):
            raise IndexIntegrityError(
                f"{kind} FAISS 中存在 SQLite 缺失的 vector_id："
                f"{sorted(set(vector_scores).difference(found_ids))}"
            )
        object_by_vector = {
            int(row["vector_id"]): str(row[id_column]) for row in rows
        }
        object_ids = set(object_by_vector.values())
        object_placeholders = ",".join("?" for _ in object_ids)
        graph = connect_graph(self.engine.paths)
        try:
            if kind == "entity":
                graph_rows = graph.execute(
                    f"""
                    SELECT node_id, keyword, summary FROM nodes
                    WHERE node_id IN ({object_placeholders})
                    """,
                    tuple(sorted(object_ids)),
                ).fetchall()
                details = {
                    str(row["node_id"]): {
                        "node_id": str(row["node_id"]),
                        "keyword": str(row["keyword"]),
                        "summary": str(row["summary"]),
                        "source": "entity",
                    }
                    for row in graph_rows
                }
            else:
                graph_rows = graph.execute(
                    f"""
                    SELECT group_id, summary, node_count FROM groups
                    WHERE group_id IN ({object_placeholders})
                    """,
                    tuple(sorted(object_ids)),
                ).fetchall()
                details = {
                    str(row["group_id"]): {
                        "group_id": str(row["group_id"]),
                        "summary": str(row["summary"]),
                        "node_count": int(row["node_count"] or 0),
                        "source": "community",
                    }
                    for row in graph_rows
                }
        finally:
            graph.close()
        missing_objects = object_ids.difference(details)
        if missing_objects:
            raise IndexIntegrityError(
                f"{table} 引用了不存在的图谱对象：{sorted(missing_objects)}"
            )

        return _rank_auxiliary(vector_scores, object_by_vector, details, weight)

    def _delete_auxiliary_vectors(
        self,
        kind: str,
        object_ids: Sequence[str],
    ) -> int:
        table, id_column, manager = self._auxiliary_spec(kind)
        normalized_ids = _normalize_object_ids(object_ids, id_column)
        if not normalized_ids:
            return 0
        placeholders = ",".join("?" for _ in normalized_ids)
        connection = connect_rag(self.engine.paths)
        try:
            connection.execute("BEGIN IMMEDIATE")
            manager.prepare(connection)
            vector_ids = [
                int(row["vector_id"])
                for row in connection.execute(
                    f"""
                    SELECT vector_id FROM {table}
                    WHERE {id_column} IN ({placeholders})
                    """,
                    tuple(normalized_ids),
                ).fetchall()
            ]
            connection.execute(
                f"DELETE FROM {table} WHERE {id_column} IN ({placeholders})",
                tuple(normalized_ids),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        try:
            manager.delete(vector_ids)
        except Exception:
            manager.ensure()
        return len(vector_ids)

    def _ensure_entity_index_consistency(self) -> None:
        self._ensure_auxiliary_index_consistency("entity")

    def _ensure_community_index_consistency(self) -> None:
        self._ensure_auxiliary_index_consistency("community")

    def _ensure_auxiliary_index_consistency(self, kind: str) -> None:
        _, _, manager = self._auxiliary_spec(kind)
        manager.ensure()

    def _rebuild_auxiliary_index(self, kind: str) -> int:
        _, _, manager = self._auxiliary_spec(kind)
        count = manager.compact(force=True)
        self.engine._log_event("faiss_rebuild", f"kind={kind}, vectors={count}")
        return count

    def _database_auxiliary_vector_ids(self, kind: str) -> set[int]:
        table, _, manager = self._auxiliary_spec(kind)
        manager.ensure()
        connection = connect_rag(self.engine.paths)
        try:
            return {int(row[0]) for row in connection.execute(f"SELECT vector_id FROM {table}")}
        finally:
            connection.close()

    def _validated_auxiliary_matrix(
        self,
        rows: Sequence[Any],
        table: str,
    ) -> tuple[list[int], np.ndarray]:
        spaces = {
            _validate_vector_space_id(row["vector_space_id"], int(row["vector_id"]))
            for row in rows
        }
        if len(spaces) > 1:
            raise IndexIntegrityError(
                f"{table} 包含多个 vector_space_id：{sorted(spaces)}"
            )
        vector_ids: list[int] = []
        vectors: list[np.ndarray] = []
        for row in rows:
            vector_id = int(row["vector_id"])
            if int(row["dimensions"]) != self.engine.settings.models.embedding_dimensions:
                raise IndexIntegrityError(f"{table}.vector_id={vector_id} 维度不一致")
            if str(row["model_name"]) != self.engine.settings.models.embedding:
                raise IndexIntegrityError(f"{table}.vector_id={vector_id} 模型不一致")
            vector = np.frombuffer(row["vector_blob"], dtype=np.float32)
            if (
                len(vector) != self.engine.settings.models.embedding_dimensions
                or not np.isfinite(vector).all()
            ):
                raise IndexIntegrityError(
                    f"{table}.vector_id={vector_id} 的向量 BLOB 无效"
                )
            vector_ids.append(vector_id)
            vectors.append(vector.copy())
        matrix = (
            np.vstack(vectors).astype(np.float32, copy=False)
            if vectors
            else np.empty(
                (0, self.engine.settings.models.embedding_dimensions),
                dtype=np.float32,
            )
        )
        return vector_ids, matrix

    def _auxiliary_vector_space_id(self, kind: str) -> str | None:
        return self._auxiliary_spec(kind)[2].space

    def _prune_stale_auxiliary_embeddings(self) -> None:
        # Bound both graph and vector working sets; never fetch all BLOBs.
        for kind in ("entity", "community"):
            table, column, manager = self._auxiliary_spec(kind)
            graph_table = "nodes" if kind == "entity" else "groups"
            batch = self.engine.settings.vector_search.flat_batch_size
            with closing(connect_graph(self.engine.paths)) as graph, closing(connect_rag(self.engine.paths)) as rag:
                cursor = rag.execute(f"SELECT * FROM {table} ORDER BY vector_id")
                while rows := cursor.fetchmany(batch):
                    params = ",".join("?" for _ in rows)
                    hashes = {
                        row[column]: _summary_hash(str(row["summary"]))
                        for row in graph.execute(
                            f"SELECT {column},summary FROM {graph_table} WHERE {column} IN ({params})",
                            tuple(row[column] for row in rows),
                        )
                    }
                    stale = []
                    for row in rows:
                        if (row["model_name"] != self.engine.settings.models.embedding
                                or row["dimensions"] != manager.dimensions):
                            raise IndexIntegrityError(f"{table} 模型或维度不一致，需重新 embedding")
                        if not _auxiliary_row_matches_graph(row, hashes.get(row[column]), self.engine.settings):
                            stale.append((row["vector_id"],))
                    if stale:
                        if not rag.in_transaction:
                            rag.execute("BEGIN IMMEDIATE")
                            manager.prepare(rag)
                        rag.executemany(f"DELETE FROM {table} WHERE vector_id=?", stale)
                rag.commit()
        self._refresh_entity_embedding_flags()

    def _refresh_entity_embedding_flags(self, node_ids=None) -> None:
        with closing(connect_graph(self.engine.paths)) as graph, graph:
            graph.execute("ATTACH DATABASE ? AS vectors", (str(self.engine.paths.rag_db),))
            present = "EXISTS (SELECT 1 FROM vectors.entity_embeddings e WHERE e.node_id=nodes.node_id)"
            sql = f"UPDATE nodes SET has_entity_embedding={present} WHERE has_entity_embedding!={present}"
            if node_ids is None:
                graph.execute(sql)
            else:
                graph.executemany(sql + " AND node_id=?", ((value.strip(),) for value in node_ids))

    def _auxiliary_spec(
        self,
        kind: str,
    ) -> tuple[str, str, FaissIndexManager]:
        if kind == "entity":
            return "entity_embeddings", "node_id", self.engine.entity_index
        if kind == "community":
            return "community_embeddings", "group_id", self.engine.community_index
        raise ValueError(f"未知辅助向量类型：{kind}")
