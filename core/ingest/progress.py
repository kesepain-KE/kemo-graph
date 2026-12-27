from __future__ import annotations
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any
from core.storage import connect_sources
from core.storage.contracts.repository import Step
from core.documents.errors import IngestError

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def start_build(paths, source_id: str, pipeline: str, content_hash: str) -> None:
    connection = connect_sources(paths)
    try:
        with connection:
            connection.execute(
                "DELETE FROM source_build_steps WHERE source_id = ? AND pipeline = ?",
                (source_id, pipeline),
            )
            connection.execute(
                """
                INSERT INTO source_build_steps
                    (source_id, pipeline, position, step, label, content_hash, status, started_at)
                VALUES (?, ?, 0, 'read', '读取处理稿', ?, 'processing', ?)
                """,
                (source_id, pipeline, content_hash, _now()),
            )
    finally:
        connection.close()

def advance_build(paths, source_id: str, pipeline: str, step: str, label: str) -> None:
    """Called only after the previous stage has returned successfully."""
    connection = connect_sources(paths)
    try:
        with connection:
            now = _now()
            connection.execute(
                """
                UPDATE source_build_steps SET status = 'completed', finished_at = ?
                WHERE source_id = ? AND pipeline = ? AND status = 'processing'
                """,
                (now, source_id, pipeline),
            )
            connection.execute(
                """
                INSERT INTO source_build_steps
                    (source_id, pipeline, position, step, label, content_hash, status, started_at)
                SELECT source_id, pipeline, position + 1, ?, ?, content_hash, 'processing', ?
                FROM source_build_steps WHERE source_id = ? AND pipeline = ?
                ORDER BY position DESC LIMIT 1
                """,
                (step, label, now, source_id, pipeline),
            )
    finally:
        connection.close()

def finish_build(paths, source_id: str, pipeline: str, error: str | None = None) -> None:
    connection = connect_sources(paths)
    try:
        with connection:
            connection.execute(
                """
                UPDATE source_build_steps SET status = ?, error = ?, finished_at = ?
                WHERE source_id = ? AND pipeline = ? AND status = 'processing'
                """,
                ("failed" if error is not None else "completed", error, _now(), source_id, pipeline),
            )
    finally:
        connection.close()


def _build_hash(sources, source_id: str, pipeline: str) -> str:
    if pipeline not in {"graph", "rag"}:
        raise IngestError(f"无效的构建管线：{pipeline}")
    source = sources.get(source_id)
    if source is None:
        raise IngestError(f"来源不存在：{source_id}")
    return source.content_hash


def _processing_step(sources, source_id: str, pipeline: str) -> Step:
    digest = _build_hash(sources, source_id, pipeline)
    rows = sorted(
        (step for step in sources.steps((source_id,)) if step.pipeline == pipeline),
        key=lambda step: step.position,
    )
    if not rows:
        raise IngestError("构建进度不存在")
    if any(row.position != i for i, row in enumerate(rows)):
        raise IngestError("构建进度位置不连续")
    if rows[-1].status != "processing" or any(row.status != "completed" for row in rows[:-1]):
        raise IngestError("构建进度必须恰好有一个当前 processing 步骤")
    if any(row.content_hash != digest for row in rows):
        raise IngestError("构建进度内容哈希与来源不一致")
    return rows[-1]


def start_repository_build(factory, source_id: str, pipeline: str, content_hash: str) -> None:
    with factory.write(frozenset({"sources"})) as tx:
        if _build_hash(tx.sources, source_id, pipeline) != content_hash:
            raise IngestError("构建进度内容哈希与来源不一致")
        tx.sources.progress(Step(
            source_id=source_id, pipeline=pipeline, position=0, step="read", label="读取处理稿",
            content_hash=content_hash, status="processing", started_at=_now(),
        ), reset=True)
        factory.publish()


def advance_repository_build(factory, source_id: str, pipeline: str, step: str, label: str) -> None:
    with factory.write(frozenset({"sources"})) as tx:
        prev = _processing_step(tx.sources, source_id, pipeline)
        now = _now()
        tx.sources.progress(replace(prev, status="completed", finished_at=now))
        tx.sources.progress(Step(
            source_id=source_id, pipeline=pipeline, position=prev.position + 1, step=step,
            label=label, content_hash=prev.content_hash, status="processing", started_at=now,
        ))
        factory.publish()


def finish_repository_build(factory, source_id: str, pipeline: str, error: str | None = None) -> None:
    with factory.write(frozenset({"sources"})) as tx:
        prev = _processing_step(tx.sources, source_id, pipeline)
        tx.sources.progress(replace(
            prev, status="failed" if error is not None else "completed", error=error, finished_at=_now(),
        ))
        factory.publish()


def read_builds(connection, source_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not source_ids:
        return {}
    rows = connection.execute(
        f"""
        SELECT * FROM source_build_steps
        WHERE source_id IN ({','.join('?' for _ in source_ids)})
        ORDER BY source_id, pipeline, position
        """,
        source_ids,
    ).fetchall()
    builds: dict[str, dict[str, Any]] = {}
    for row in rows:
        build = builds.setdefault(row["source_id"], {}).setdefault(
            row["pipeline"], {"content_hash": row["content_hash"], "steps": []}
        )
        build["steps"].append({
            key: row[key] for key in
            ("step", "label", "status", "error", "started_at", "finished_at")
        })
    return builds
