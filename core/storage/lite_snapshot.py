from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from typing import Callable

from core.storage import DatabasePaths

DATABASES = ("sources_db", "graph_db", "rag_db", "search_cache_db")
INDEXES = {
    "embeddings": "faiss_index",
    "entity_embeddings": "entity_faiss_index",
    "community_embeddings": "community_faiss_index",
}
DELTAS = ("index.delta-v1.sqlite", "entity_index.delta-v1.sqlite", "community_index.delta-v1.sqlite")
SIDECARS = ("graph_meta", "rag_meta", *INDEXES.values(), *DELTAS)


def files(paths: DatabasePaths):
    for field in DATABASES + SIDECARS:
        path = paths.vector_index_dir / field if field in DELTAS else getattr(paths, field)
        if not path.resolve().is_relative_to(paths.data_dir):
            raise ValueError("快照文件越界")
        if path.exists() or field in DATABASES or field in {"graph_meta", "rag_meta"}:
            yield field, path


def sqlite_backup(source: Path, target: Path, check: Callable[[], None]) -> None:
    check()
    with (
        closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as src,
        closing(sqlite3.connect(target, timeout=0.2)) as dst,
    ):
        src.backup(dst, pages=128, sleep=0.05, progress=lambda *_: check())
        # 快照自包含，后续只读验证不应在备份目录创建 WAL 辅助文件。
        dst.execute("PRAGMA journal_mode=DELETE")
    check()


@contextmanager
def reserve_writers(paths: DatabasePaths, check: Callable[[], None]):
    """短暂停写四库，读者仍可用；backup 从独立只读连接执行。"""
    with ExitStack() as stack:
        for field in DATABASES:
            check()
            uri = getattr(paths, field).as_uri() + "?mode=rw"
            db = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=0.5)))
            db.execute("BEGIN IMMEDIATE")
        yield


def file_hash(path: Path, check: Callable[[], None]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as src:
        while block := src.read(1024 * 1024):
            check()
            digest.update(block)
    return digest.hexdigest()


def snapshot_hashes(paths: DatabasePaths, check: Callable[[], None]) -> dict:
    return {field: file_hash(path, check) for field, path in files(paths)}


def copy_projection(
    source: DatabasePaths, target: DatabasePaths, check: Callable[[], None], *, replay=None
):
    """源须先停写或是静止备份。重放只允许作用于新副本，不修改原件。"""
    target.graph_dir.mkdir()
    target.vector_index_dir.mkdir(parents=True)
    for field, path in files(source):
        if field in DATABASES:
            sqlite_backup(path, getattr(target, field), check)
        elif field in DELTAS:
            if replay is None:
                sqlite_backup(path, target.vector_index_dir / field, check)
        else:
            with path.open("rb") as src, getattr(target, field).open("xb") as dst:
                while block := src.read(1024 * 1024):
                    check()
                    dst.write(block)
    with closing(sqlite3.connect(target.rag_db.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name='flat_manifest_v1'").fetchone():
            for row in db.execute("SELECT * FROM flat_manifest_v1"):
                main = getattr(target, INDEXES[row["kind"]])
                if file_hash(main, check) != row["sha"]:
                    raise ValueError(f"FAISS 主索引代际不符：{main.name}")
                path = main.with_suffix(".delta-v1.sqlite")
                if replay is not None:
                    replay(db, path, row)
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as side:
                    data = json.loads(
                        side.execute("SELECT value FROM manifest WHERE id=1").fetchone()[0]
                    )
                    if any(data.get(k) != row[k] for k in row.keys() if k != "checkpoint"):
                        raise ValueError(f"增量水位不符：{path.name}")
    target.rerank_cache.touch(exist_ok=False)
