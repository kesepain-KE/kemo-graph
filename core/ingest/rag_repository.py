"""按来源发布权威切片和向量；索引投影只由维护端重放。"""
from __future__ import annotations

from dataclasses import replace
import json
import time
from uuid import uuid4

from core.common import now_iso
from core.documents.chunker.models import DocumentChunk
from core.ingest.graph_repository import _bind_chunks, _nodes, _source, _sync_entity_flags, validate_factory
from core.ingest.rag_build import _coerce_embedding_result, _log_rag_done, _prepare_chunks, _validate_embedding_batch
from core.ingest.scan import _SourceRecord
from core.rag.auxiliary_records import _summary_hash
from core.storage.contracts.repository import Chunk, Embedding, Space


def _chunks(record: _SourceRecord, specs: list[DocumentChunk]) -> list[Chunk]:
    ids = [str(uuid4()) for _ in specs]
    return [
        Chunk(
            chunk_id=key, source_id=record.source_id, content=spec.content, chunk_index=spec.chunk_index,
            token_count=spec.token_end - spec.token_start, granularity=spec.granularity,
            parent_chunk_id=ids[spec.parent_index] if spec.parent_index is not None else None,
            token_start=spec.token_start, token_end=spec.token_end, created_at=now_iso(),
            content_hash=record.content_hash, section_id=spec.section_id,
            char_start=spec.char_start, char_end=spec.char_end,
            evidence_text=spec.content if spec.char_start is not None else None,
            evidence_type="direct" if spec.char_start is not None else "fragmented",
            confidence=1.0 if spec.char_start is not None else None,
            source_ranges=json.dumps(spec.source_ranges) if spec.source_ranges is not None else None,
        )
        for key, spec in zip(ids, specs, strict=True)
    ]


def _entities(owner, record):
    with owner._factory.snapshot() as read:
        source = _source(read, record)
        pin = read.pin
        links = read.graph.by_source(source.source_id, source.content_hash)
        ids = sorted({link.node_id for link in links.nodes})
        nodes = _nodes(read.graph, ids)
        existing = {m.owner: m.summary_hash for m in read.rag.owners("entity_embeddings", ids)} if ids else {}

    pending = []
    for key in ids:
        summary = nodes[key].summary
        digest = _summary_hash(summary)
        if existing.get(key) != digest:
            pending.append((key, summary, digest))
    if not pending:
        return pin, nodes, None, []

    models = owner.settings.models
    result = _coerce_embedding_result(owner._embedder([summary for _, summary, _ in pending]))
    vectors = _validate_embedding_batch(
        result.vectors, expected_count=len(pending), dimensions=models.embedding_dimensions,
    )
    space = Space(pin.rev.store, "entity_embeddings", result.vector_space_id,
                  models.embedding, models.embedding_dimensions)
    rows = [
        Embedding(owner=key, vector=vector, summary=summary, summary_hash=digest)
        for (key, summary, digest), vector in zip(pending, vectors, strict=True)
    ]
    return pin, nodes, space, rows


def build_rag(owner, record: _SourceRecord, text: str) -> None:
    factory = owner._factory
    heavy = validate_factory(factory, owner.settings)
    started_at = time.perf_counter()
    specs, result, vectors = _prepare_chunks(owner, record, text)
    models = owner.settings.models
    chunks = _chunks(record, specs)
    owner._advance_build_step(record.source_id, "rag", "index", "准备向量索引变更")
    embeddings = [Embedding(owner=c.chunk_id, vector=v) for c, v in zip(chunks, vectors, strict=True)]
    owner._advance_build_step(record.source_id, "rag", "entities", "更新实体向量")
    # 进度也会推进 sources 版本，因此在最后一次进度写入之后锚定。
    pin, nodes, entity_space, entities = _entities(owner, record)
    # 空文档没有向量，Provider 返回的 unknown 不能用于登记空间。
    space = None
    if chunks:
        space = Space(pin.rev.store, "embeddings", result.vector_space_id,
                      models.embedding, models.embedding_dimensions)
    domains = frozenset({"graph", "rag"}) if heavy and nodes else frozenset({"rag"})
    with factory.write(domains, expected=pin.rev) as tx:
        source = _source(tx, record)
        removed = tx.rag.remove_chunks(source.source_id).removed
        tx.rag.put_chunks(chunks)
        vector_changes = len(removed)
        if space is not None:
            delta = tx.rag.replace(space, removed, embeddings)
            vector_changes += len(delta.added) + len(delta.removed)
        if source.graph_hash == source.content_hash:
            _bind_chunks(tx, source, chunks)
        if entity_space is not None:
            delta = tx.rag.replace(entity_space, (), entities)
            vector_changes += len(delta.added) + len(delta.removed)
        if heavy:
            _sync_entity_flags(tx, nodes)
        factory.publish()

    if not heavy and nodes:
        # Lite 的向量行触发器同时推进 rag 和 vector；只接受本次增删对应的 vector 增量。
        expected = replace(pin.rev, rag=factory.revisions().rag, vector=pin.rev.vector + vector_changes)
        with factory.write(frozenset({"graph"}), expected=expected) as tx:
            _source(tx, record)
            _sync_entity_flags(tx, nodes)
            factory.publish()
    _log_rag_done(owner, record, len(chunks), len(entities), started_at)
