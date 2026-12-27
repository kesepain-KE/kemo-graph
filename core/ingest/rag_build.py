from __future__ import annotations
import json
from uuid import uuid4
from core.graph.evidence import bind_chunks, source_patterns
from core.documents.chunker.engine import document_chunks
from core.documents.errors import IngestError


def _prepare_chunks(self, record, text):
    self._log_event(
        "rag_build_start",
        f"path={record.relative_path}, source_id={record.source_id}",
    )
    chunk_specs = document_chunks(text, settings=self.settings)
    text_chunks = [item.content for item in chunk_specs]
    self._advance_build_step(record.source_id, "rag", "embed", "生成文档向量")
    embedding_started_at = time.perf_counter()
    try:
        embedding_result = _coerce_embedding_result(self._embedder(text_chunks))
    except Exception:
        self._log_event(
            "embedding_request",
            (
                f"purpose=rag_build, model={self.settings.models.embedding}, "
                f"count={len(text_chunks)}, status=failed"
            ),
            _elapsed_ms(embedding_started_at),
            level="ERROR",
        )
        raise
    self._log_event(
        "embedding_request",
        (
            f"purpose=rag_build, model={self.settings.models.embedding}, "
            f"count={len(text_chunks)}"
        ),
        _elapsed_ms(embedding_started_at),
    )
    vectors = _validate_embedding_batch(
        embedding_result.vectors,
        expected_count=len(text_chunks),
        dimensions=self.settings.models.embedding_dimensions,
    )
    self._advance_build_step(record.source_id, "rag", "persist", "写入切片与向量")
    return chunk_specs, embedding_result, vectors


def _update_rag_for_source(self, record: _SourceRecord, text: str) -> None:
    if self._factory is not None:
        from core.ingest.rag_repository import build_rag

        return build_rag(self, record, text)

    started_at = time.perf_counter()
    chunk_specs, embedding_result, vectors = _prepare_chunks(self, record, text)
    chunk_ids = [str(uuid4()) for _ in chunk_specs]
    node_ids = self._current_graph_node_ids(record.source_id, record.content_hash)
    patterns = source_patterns(self.paths, record.source_id, record.content_hash, node_ids)
    rag_engine = self._get_rag_engine()
    rag_engine.ensure_index_consistency()

    connection = connect_rag(self.paths)
    try:
        connection.execute("BEGIN IMMEDIATE")
        rag_engine.index.prepare(connection)
        old_vector_ids = [
            int(row["vector_id"])
            for row in connection.execute(
                "SELECT vector_id FROM embeddings WHERE source_id = ?",
                (record.source_id,),
            ).fetchall()
        ]
        connection.execute(
            "DELETE FROM chunks WHERE source_id = ?", (record.source_id,)
        )
        retained_space = rag_engine.index.retained_space(connection)
        if vectors and retained_space and retained_space != embedding_result.vector_space_id:
            raise IngestError(
                "不能在同一个 FAISS 索引中混用 vector_space_id："
                f"现有={retained_space}，新增={embedding_result.vector_space_id}"
            )
        new_vector_ids: list[int] = []
        for chunk_id, spec, vector in zip(chunk_ids, chunk_specs, vectors, strict=True):
            parent_chunk_id = (
                chunk_ids[spec.parent_index] if spec.parent_index is not None else None
            )
            connection.execute(
                """
                    INSERT INTO chunks (
                        chunk_id, source_id, content, chunk_index,
                        token_count, granularity, parent_chunk_id,
                        token_start, token_end, created_at,
                        content_hash, section_id, char_start, char_end, evidence_text,
                        evidence_type, confidence, source_ranges
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                (
                    chunk_id,
                    record.source_id,
                    spec.content,
                    spec.chunk_index,
                    spec.token_end - spec.token_start,
                    spec.granularity,
                    parent_chunk_id,
                    spec.token_start,
                    spec.token_end,
                    _now_iso(),
                    record.content_hash,
                    spec.section_id,
                    spec.char_start,
                    spec.char_end,
                    spec.content if spec.char_start is not None else None,
                    "direct" if spec.char_start is not None else "fragmented",
                    1.0 if spec.char_start is not None else None,
                    json.dumps(spec.source_ranges) if spec.source_ranges is not None else None,
                ),
            )
            cursor = connection.execute(
                """
                    INSERT INTO embeddings (
                        chunk_id, source_id, vector_blob,
                        dimensions, model_name, vector_space_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                (
                    chunk_id,
                    record.source_id,
                    vector.tobytes(),
                    self.settings.models.embedding_dimensions,
                    self.settings.models.embedding,
                    embedding_result.vector_space_id,
                    _now_iso(),
                ),
            )
            new_vector_ids.append(int(cursor.lastrowid))
        bind_chunks(connection, record.source_id, record.content_hash, patterns)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    self._advance_build_step(record.source_id, "rag", "index", "同步向量索引")
    matrix = (
        np.vstack(vectors).astype(np.float32, copy=False)
        if vectors
        else np.empty((0, self.settings.models.embedding_dimensions), dtype=np.float32)
    )
    self._replace_rag_vectors_with_recovery(
        rag_engine,
        old_vector_ids,
        new_vector_ids,
        matrix,
    )
    self._advance_build_step(record.source_id, "rag", "entities", "更新实体向量")
    entity_result = _build_entity_vectors_for_source(
        self,
        record.source_id,
        record.content_hash,
    )
    _log_rag_done(self, record, len(chunk_specs), entity_result["updated"], started_at)


def _log_rag_done(self, record, count, updated, started_at):
    self._log_event(
        "rag_build_done",
        f"path={record.relative_path}, chunks={count}, entity_vectors={updated}",
        _elapsed_ms(started_at),
    )


def _build_entity_vectors_for_source(
    self,
    source_id: str,
    content_hash: str,
) -> dict[str, Any]:
    """按来源关联批量补齐实体向量，摘要哈希和向量元数据决定是否跳过。"""

    connection = connect_graph(self.paths)
    try:
        rows = connection.execute(
            """
            SELECT DISTINCT n.node_id, n.summary
            FROM nodes AS n
            JOIN node_sources AS ns ON ns.node_id = n.node_id
            WHERE ns.source_id = ? AND ns.content_hash = ?
            ORDER BY n.node_id
            """,
            (source_id, content_hash),
        ).fetchall()
    finally:
        connection.close()
    return self._get_rag_engine().sync_entity_vectors(
        [(str(row["node_id"]), str(row["summary"])) for row in rows]
    )

def _replace_rag_vectors_with_recovery(
    self,
    rag_engine: RAGEngine,
    remove_ids: Sequence[int],
    add_ids: Sequence[int],
    vectors: np.ndarray,
) -> None:
    """增量替换失败时，以已提交的 rag.db 为权威源恢复索引。"""

    try:
        rag_engine.replace_vectors(remove_ids, add_ids, vectors)
    except Exception as replace_error:
        try:
            rebuild_started_at = time.perf_counter()
            rag_engine.ensure_index_consistency()
            rag_engine.refresh_meta()
            self._log_event(
                "faiss_replay",
                f"reason=replace_failed, vectors={len(add_ids)}",
                _elapsed_ms(rebuild_started_at),
                level="WARNING",
            )
        except Exception as rebuild_error:
            raise IngestError(
                "FAISS 增量替换失败，且无法从 rag.db 恢复："
                f"replace={replace_error}; rebuild={rebuild_error}"
            ) from rebuild_error

def _sync_chunk_nodes_for_source(
    self,
    source_id: str,
    content_hash: str,
    node_ids: set[str],
) -> None:
    source_connection = connect_sources(self.paths)
    try:
        row = source_connection.execute(
            "SELECT rag_hash FROM sources WHERE source_id = ?", (source_id,)
        ).fetchone()
    finally:
        source_connection.close()
    should_link = row is not None and row["rag_hash"] == content_hash

    patterns = source_patterns(self.paths, source_id, content_hash, node_ids) if should_link else {}
    connection = connect_rag(self.paths)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            DELETE FROM chunk_nodes WHERE chunk_id IN (
                SELECT chunk_id FROM chunks WHERE source_id=?
            )
        """, (source_id,))
        bind_chunks(connection, source_id, content_hash, patterns)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

def _remove_chunk_node_ids(self, node_ids: set[str]) -> None:
    if not node_ids:
        return
    placeholders = ",".join("?" for _ in node_ids)
    connection = connect_rag(self.paths)
    try:
        connection.execute(
            f"DELETE FROM chunk_nodes WHERE node_id IN ({placeholders})",
            tuple(sorted(node_ids)),
        )
        connection.commit()
    finally:
        connection.close()

def _current_graph_node_ids(self, source_id: str, content_hash: str) -> set[str]:
    source_connection = connect_sources(self.paths)
    try:
        row = source_connection.execute(
            "SELECT graph_hash FROM sources WHERE source_id = ?", (source_id,)
        ).fetchone()
    finally:
        source_connection.close()
    if row is None or row["graph_hash"] != content_hash:
        return set()
    graph_connection = connect_graph(self.paths)
    try:
        rows = graph_connection.execute(
            """
                SELECT node_id FROM node_sources
                WHERE source_id = ? AND content_hash = ?
                """,
            (source_id, content_hash),
        ).fetchall()
    finally:
        graph_connection.close()
    return {row["node_id"] for row in rows}

def _coerce_embedding_result(
    value: EmbeddingResult,
) -> EmbeddingResult:
    """验证向量提供方返回的向量空间身份。"""

    if isinstance(value, EmbeddingResult):
        if (
            not isinstance(value.vector_space_id, str)
            or not value.vector_space_id.strip()
        ):
            raise IngestError("EmbeddingResult.vector_space_id 不能为空")
        return EmbeddingResult(
            vectors=value.vectors,
            vector_space_id=value.vector_space_id.strip(),
        )
    raise IngestError("Embedding 返回值必须是 EmbeddingResult")

def _validate_embedding_batch(
    vectors: list[list[float]],
    *,
    expected_count: int,
    dimensions: int,
) -> list[np.ndarray]:
    if not isinstance(vectors, list) or len(vectors) != expected_count:
        actual = len(vectors) if isinstance(vectors, list) else "非列表"
        raise IngestError(
            f"Embedding 返回数量不一致：期望 {expected_count}，实际 {actual}"
        )
    validated: list[np.ndarray] = []
    for index, vector in enumerate(vectors):
        try:
            array = np.asarray(vector, dtype=np.float32)
        except (TypeError, ValueError) as exc:
            raise IngestError(f"第 {index} 个 embedding 含非数值内容") from exc
        if array.ndim != 1 or len(array) != dimensions:
            raise IngestError(
                f"第 {index} 个 embedding 维度错误：期望 {dimensions}，实际 {array.shape}"
            )
        if not np.isfinite(array).all():
            raise IngestError(f"第 {index} 个 embedding 包含 NaN 或 Infinity")
        validated.append(array)
    return validated

import time
from collections.abc import Sequence
from typing import Any
import numpy as np
from provider.embedding import EmbeddingResult
from core.storage import connect_graph, connect_rag, connect_sources
from core.rag import RAGEngine
from core.ingest.scan import _SourceRecord
from core.common import elapsed_ms as _elapsed_ms, now_iso as _now_iso

def _get_rag_engine(self, *, for_deletion: bool = False) -> RAGEngine:
    if for_deletion:
        connection = connect_rag(self.paths)
        try:
            stored = connection.execute(
                """
                SELECT model_name, dimensions FROM embeddings
                UNION ALL
                SELECT model_name, dimensions FROM entity_embeddings
                UNION ALL
                SELECT model_name, dimensions FROM community_embeddings
                LIMIT 1
                """
            ).fetchone()
        finally:
            connection.close()
        if stored is not None and (
            stored["model_name"] != self.settings.models.embedding
            or stored["dimensions"] != self.settings.models.embedding_dimensions
        ):
            # Deleting stored vectors must remain possible after a model
            # change. Keep this engine separate from new builds/queries.
            settings = self.settings.model_copy(update={
                "models": self.settings.models.model_copy(update={
                    "embedding": stored["model_name"],
                    "embedding_dimensions": stored["dimensions"],
                }),
            })
            return RAGEngine(self.paths.data_dir, settings=settings)
    if self._rag_engine is None:
        self._rag_engine = RAGEngine(
            self.paths.data_dir,
            settings=self.settings,
            embedder=self._embedder,
        )
    return self._rag_engine
