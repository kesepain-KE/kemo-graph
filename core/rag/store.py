from __future__ import annotations

import time
from collections.abc import Sequence
from datetime import datetime, timezone
import numpy as np
from provider.rerank import clear_cache
from core.documents.chunker.engine import chunking_signature
from core.storage import connect_rag
from core.storage import read_rag_meta, write_rag_meta
from core.common import elapsed_ms as _elapsed_ms

def add_vectors(
    self,
    vector_ids: Sequence[int],
    vectors: Sequence[Sequence[float]] | np.ndarray,
) -> None:
    """将已提交到 SQLite 的向量加入 FAISS 并清空 rerank 缓存。"""

    self.index.add(vector_ids, vectors)
    self._refresh_meta()
    clear_cache(self.paths.rerank_cache)

def delete_vectors(self, vector_ids: Sequence[int]) -> int:
    """在 FAISS 投影中屏蔽向量并清空 rerank 缓存。"""

    removed = self.index.delete(vector_ids)
    if removed:
        self._refresh_meta()
        clear_cache(self.paths.rerank_cache)
    return removed

def replace_vectors(
    self,
    remove_ids: Sequence[int],
    add_ids: Sequence[int],
    vectors: Sequence[Sequence[float]] | np.ndarray,
) -> int:
    """提交 SQLite 后，以一次原子索引替换完成单文档向量更新。"""

    removed = self.index.replace(remove_ids, add_ids, vectors)
    self._refresh_meta()
    clear_cache(self.paths.rerank_cache)
    return removed

def refresh_meta(self) -> None:
    """根据当前 rag.db 计数刷新 rag_meta.json。"""

    self._refresh_meta()

def ensure_index_consistency(self) -> None:
    """校验主文件、版本和增量投影，重放已提交的日志。"""

    self._ensure_index_consistency()

def search_vectors(
    self,
    vectors: Sequence[Sequence[float]] | np.ndarray,
    top_k: int,
) -> list[list[tuple[int, float]]]:
    return self.index.search(vectors, top_k)

def rebuild_index(self) -> int:
    """从 rag.db 原始 embedding 全量重建 FAISS。"""

    started_at = time.perf_counter()
    count = self.index.compact(force=True)
    self._refresh_meta()
    clear_cache(self.paths.rerank_cache)
    self._log_event("faiss_rebuild", f"vectors={count}", _elapsed_ms(started_at))
    return count


def _ensure_index_consistency(self) -> None:
    if self.index.ensure():
        self._refresh_meta()
        clear_cache(self.paths.rerank_cache)


def _database_vector_ids(self) -> set[int]:
    self.index.ensure()
    connection = connect_rag(self.paths)
    try:
        return {int(row[0]) for row in connection.execute("SELECT vector_id FROM embeddings")}
    finally:
        connection.close()


def _database_vector_space_id(self) -> str | None:
    return self.index.space


def _refresh_meta(self) -> None:
    connection = connect_rag(self.paths)
    try:
        counts = connection.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM chunks) AS total_chunks,
                (SELECT COUNT(*) FROM embeddings) AS total_vectors
            """
        ).fetchone()
    finally:
        connection.close()
    vector_space_id = self._database_vector_space_id()
    meta = read_rag_meta(self.paths, self.settings)
    meta.update(
        {
            "total_chunks": int(counts["total_chunks"]),
            "total_vectors": int(counts["total_vectors"]),
            "vector_dimensions": self.settings.models.embedding_dimensions,
            "embedding_model": self.settings.models.embedding,
            "vector_space_id": vector_space_id,
            "chunking_signature": chunking_signature(self.settings),
            "faiss_index_type": "IndexIDMap2+IndexFlatIP",
            "last_built_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    write_rag_meta(self.paths, meta)
