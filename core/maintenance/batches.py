from __future__ import annotations

import hashlib
import json
import os
from contextlib import closing
from pathlib import Path

from core.documents.chunker.engine import chunking_signature
from core.documents.paths import _hash_relative_path, _path_key
from core.ingest import Ingestor, ScanResult
from core.ingest.pipeline import DEFAULT_GRAPH_EXTRACT_PROMPT_PATH, DEFAULT_GRAPH_PROMPT_PATH
from core.ingest.scan import _LOOKUP, _SCAN_SCHEMA, _Scan, _snapshot, _source_record_from_row
from core.maintenance.capacity import RebuildError, Workload, preflight
from core.maintenance.consistency import INDEXES
from core.storage import connect_rag, connect_sources, read_rag_meta, write_rag_meta
from core.storage.lite_snapshot import file_hash, files


def _markdown(root, control):
    if not root.is_dir():
        raise RebuildError(f"Markdown 根目录不可用：{root}")

    def fail(error):
        raise error

    for directory, dirs, names in os.walk(root, onerror=fail):
        control.check()
        folder = Path(directory)
        dirs[:] = sorted(name for name in dirs if name not in {".git", "node_modules"})
        if dirs and len(folder.relative_to(root).parts) >= 64:
            raise RebuildError("Markdown 目录层级超过安全上限 64")
        for name in dirs:
            if (folder / name).resolve() != folder / name:
                raise RebuildError("不支持链接目录：" + name)
        for name in sorted(names):
            if name.casefold().endswith(".md"):
                path = folder / name
                if path.resolve() != path:
                    raise RebuildError(f"不支持链接来源：{path}")
                yield path, path.relative_to(root).as_posix()


def vector_count(paths):
    with closing(connect_rag(paths)) as db:
        return sum(db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in INDEXES)


def inventory(paths, root, settings, control):
    """指纹覆盖目录增删、内容、提取配置及来源修订；不包含凭据或任务历史。"""
    limits = settings.maintenance
    digest = hashlib.sha256()

    def feed(item):
        digest.update(json.dumps(item, ensure_ascii=False, sort_keys=True).encode() + b"\n")

    feed(
        [
            str(root),
            settings.graph_extraction_signature(),
            chunking_signature(settings),
            settings.models.embedding,
            settings.models.embedding_dimensions,
            limits.vector_space_id,
            limits.model_revision,
            settings.kemo.base_url,
        ]
    )
    for path in (root / "file_map.json", DEFAULT_GRAPH_EXTRACT_PROMPT_PATH, DEFAULT_GRAPH_PROMPT_PATH):
        feed(file_hash(path, control.check) if path.exists() else None)
    documents = size = largest = vectors = 0
    stride = max(1, settings.chunk_size - settings.chunk_overlap)
    if settings.chunking_mode in {"hierarchical", "semantic_hierarchical"}:
        stride = max(1, stride * settings.chunk_small_size // settings.chunk_size // 3)
    for path, relative in _markdown(root, control):
        snapshot = _snapshot(path)
        n = snapshot[0]
        if settings.scan_max_hash_bytes is not None and size + n > settings.scan_max_hash_bytes:
            raise RebuildError("扫描哈希字节数超过预算 scan_max_hash_bytes")
        feed([relative, snapshot, file_hash(path, control.check)])
        documents += 1
        size += n
        largest = max(largest, n)
        vectors += (n + stride - 1) // stride + settings.entity_extraction.max_entities
    inputs = digest.hexdigest()
    with closing(connect_sources(paths)) as db:
        for row in db.execute("SELECT * FROM sources ORDER BY source_id"):
            control.check()
            feed(tuple(row))
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='source_scan'").fetchone():
            for row in db.execute("SELECT * FROM source_scan ORDER BY source_id"):
                control.check()
                feed(tuple(row))
    existing = sum(p.stat().st_size for _, p in files(paths))
    work = Workload(documents, max(vectors, vector_count(paths)), size, existing, largest)
    return work, inputs, digest.hexdigest()


class GuardedIngestor(Ingestor):
    """写入前验证向量身份和实际批容量，防止单文档替换绕过空间检查。"""

    def __init__(self, paths, root, settings, control):
        super().__init__(paths.data_dir, root, settings=settings)
        self.control = control
        self.checked_vectors = 0
        self.checked_batch = 0
        self._largest_checked = 0
        self.space = settings.maintenance.vector_space_id
        original = self._embedder

        def guarded(texts):
            control.check()
            projected = vector_count(paths) + len(texts)
            limits = settings.maintenance
            if projected > limits.vector_capacity:
                raise RebuildError(f"向量容量不足：峰值 {projected} > {limits.vector_capacity}")
            if projected > self.checked_vectors or len(texts) > self.checked_batch:
                preflight(
                    paths.data_dir,
                    Workload(0, projected, incremental=True, batch_vectors=len(texts)),
                    settings,
                )
                self.checked_vectors = max(projected, self.checked_vectors)
                self.checked_batch = max(len(texts), self.checked_batch)
            result = original(texts)
            control.check()
            value = result.vector_space_id.strip()
            if not value or value == "unknown" or (self.space and self.space != value):
                raise RebuildError(f"向量空间变化：{self.space} -> {value}")
            self.space = value
            return result

        self._embedder = guarded

    def _read_source_text(self, record):
        self.control.check()
        path = (self.external_dir / record.relative_path).resolve()
        if not path.is_relative_to(self.external_dir):
            raise RebuildError("来源路径越界")
        size = path.stat().st_size
        if size > self._largest_checked:
            preflight(
                self.paths.data_dir,
                Workload(1, 0, largest_document=size, incremental=True),
                self.settings,
            )
            self._largest_checked = size
        return super()._read_source_text(record)


class BatchIngestor(GuardedIngestor):
    """全量影子库使用冻结清单；复用正式入库管道，不做会删除原文的常规扫描。"""

    def __init__(self, paths, root, settings, control, scratch):
        # FileMapStore 构造会补写空文件，缺失时只允许写入维护目录。
        mapping = root / "file_map.json"
        super().__init__(
            paths, root if mapping.is_file() and mapping.stat().st_size else scratch, settings, control
        )
        self.external_dir = root
        self.page = []

    def scan_sources(self):
        return ScanResult([], [], [], [], [])

    def _select_active_sources(self, requested_paths, mode, *, include_failed=False):
        for row in self.page:
            self.control.check()
            yield _source_record_from_row(row)

    def _update_graph_for_source(self, record, text):
        super()._update_graph_for_source(record, text)
        if record.rag_status == "ready":
            # 上轮仅图构建失败，保留已提交的切片和向量 ID，只补齐实体。
            self._build_entity_vectors_for_source(record.source_id, record.content_hash)

    def seed(self, source):
        meta = read_rag_meta(self.paths, self.settings)
        meta.update(
            model_revision=self.settings.maintenance.model_revision,
            metric="IP",
            normalization="provider",
        )
        write_rag_meta(self.paths, meta)
        mappings = {_path_key(m.markdown_path): m.original_path for m in self.file_map.list()}
        with closing(connect_sources(self.paths)) as db, self.control.monitor(db), db:
            db.execute("ATTACH DATABASE ? AS old", (str(source.sources_db),))
            columns = [r[1] for r in db.execute("PRAGMA main.table_info(sources)")]
            names = ",".join(columns)
            db.execute(f"INSERT INTO main.sources ({names}) SELECT {names} FROM old.sources")
            db.execute(_SCAN_SCHEMA)
            if db.execute("SELECT 1 FROM old.sqlite_schema WHERE name='source_scan'").fetchone():
                fields = ",".join(row[1] for row in db.execute("PRAGMA main.table_info(source_scan)"))
                db.execute(
                    f"INSERT INTO main.source_scan ({fields}) SELECT {fields} FROM old.source_scan"
                )
            db.execute("UPDATE main.sources SET exists_status='deleted' WHERE exists_status='active'")
            scanner = _Scan(self, db, None, verify=True)
            for path, relative in _markdown(self.external_dir, self.control):
                self.control.check()
                key = _hash_relative_path(relative)
                row = db.execute(_LOOKUP, (key,)).fetchone()
                if row and row["exists_status"] == "active":
                    raise RebuildError(f"规范化路径冲突：{relative}")
                original = mappings.get(_path_key(relative), row["original_path"] if row else str(path))
                scanner.visit(row, key, relative, path, original, _snapshot(path))
            # 保留旧来源身份与原件信息，仅重建活跃来源的两个管线。
            db.execute("""UPDATE main.sources SET graph_hash=NULL,rag_hash=NULL,
                graph_status='pending',rag_status='pending',
                library_path=coalesce((SELECT library_path FROM old.sources o
                    WHERE o.source_id=main.sources.source_id),library_path)
                WHERE exists_status='active'""")
            return db.execute(
                "SELECT count(*) FROM old.sources WHERE exists_status='active'"
            ).fetchone()[0]

    def recover(self):
        with closing(connect_sources(self.paths)) as db, db:
            for field in ("graph_status", "rag_status"):
                db.execute(f"UPDATE sources SET {field}='pending' WHERE {field}='processing'")
        with closing(connect_rag(self.paths)) as db:
            for table in INDEXES:
                for model, dims, space in db.execute(
                    f"SELECT DISTINCT model_name,dimensions,vector_space_id FROM {table}"
                ):
                    if (
                        model != self.settings.models.embedding
                        or dims != self.settings.models.embedding_dimensions
                        or not space
                        or space == "unknown"
                        or (self.space and space != self.space)
                    ):
                        raise RebuildError("影子库向量身份不兼容")
                    self.space = space

    def next_page(self, after):
        with closing(connect_sources(self.paths)) as db:
            self.page = db.execute(
                """
                SELECT * FROM sources WHERE exists_status='active' AND relative_path>?
                ORDER BY relative_path LIMIT ?
            """,
                (after, self.settings.maintenance.batch_documents),
            ).fetchall()
        return self.page
