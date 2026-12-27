"""把 Heavy 存储端口绑定到共享的增量维护算法。"""
from __future__ import annotations

from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from provider.embedding import EmbeddingResult, embed

from core.ingest.pipeline import Ingestor
from core.ingest.rag_build import _coerce_embedding_result, _validate_embedding_batch
from core.maintenance.capacity import RebuildError
from core.maintenance.control import Cancelled
from core.maintenance.heavy_groups import summarize_groups as _summarize_groups
from core.maintenance.heavy_organize import organize as _organize
from core.maintenance.rebuild import _failed_details
from core.rag.auxiliary_records import _summary_hash
from core.storage.contracts.repository import Embedding, Space, StorageError
from core.storage.heavy_repository import HeavyFactory
from core.storage.heavy_repository.maintenance_receipts import report


def _settings(factory):
    try:
        return factory._context.settings
    except AttributeError as exc:
        raise StorageError("Heavy Factory 缺少共享设置") from exc


def _checked_result(value, *, expected: int, dimensions: int):
    result = _coerce_embedding_result(value)
    space_id = result.vector_space_id.strip()
    if not space_id or space_id.casefold() == "unknown":
        raise StorageError("EmbeddingResult.vector_space_id 不能为空或 unknown")
    vectors = _validate_embedding_batch(result.vectors, expected_count=expected, dimensions=dimensions)
    return result, vectors


def _embed(settings, texts: Sequence[str], budget, spaces: dict[str, str] | None = None):
    """在维护预算内调用 embedding，并可校验跨批空间身份。"""
    budget.check()
    if not texts:
        # Ingestor 对空文档仍要求一个合法的结果对象，但不能为零文本发请求。
        identity = next(iter(spaces.values()), None) if spaces else None
        return EmbeddingResult(vectors=[], vector_space_id=identity or settings.models.embedding)
    result = _coerce_embedding_result(embed(list(texts), settings=settings, input_type="document"))
    budget.check()
    space_id = result.vector_space_id.strip()
    if not space_id or space_id.casefold() == "unknown":
        raise StorageError("EmbeddingResult.vector_space_id 不能为空或 unknown")
    if spaces is not None:
        prior = spaces.get("embedding")
        if prior is not None and prior != space_id:
            raise StorageError("增量 ingest 的 embedding 向量空间不一致")
        spaces["embedding"] = space_id
    return result


def _refresh_page(factory, kind, ids, rev, budget):
    ids = tuple(ids)
    budget.check()
    if kind in {"sources", "organize", "groups"}:
        # Heavy 计数即时计算，元数据页只校验版本；真正的整理和群摘要是显式任务。
        with factory.snapshot(expected=rev, deadline=budget.deadline):
            pass
        budget.check()
        return rev
    if not ids:
        return rev
    if kind not in {"entity_embeddings", "community_embeddings"}:
        raise ValueError(f"未知 Heavy 元数据页：{kind}")

    settings = _settings(factory)
    table = kind
    with factory.snapshot(expected=rev, deadline=budget.deadline) as read:
        if kind == "entity_embeddings":
            records = tuple(read.graph.nodes(ids, "raw"))
            owners = tuple(read.rag.owners(table, ids))
        else:
            records = tuple(read.graph.groups(ids, None, "raw"))
            owners = tuple(read.rag.owners(table, ids))
    budget.check()
    hashes = {meta.owner: meta.summary_hash for meta in owners}
    pending = []
    for record in records:
        summary = record.summary or ""
        if not summary.strip():
            continue
        digest = _summary_hash(summary)
        if hashes.get(record.node_id if kind == "entity_embeddings" else record.group_id) != digest:
            owner = record.node_id if kind == "entity_embeddings" else record.group_id
            pending.append((owner, summary, digest, record))
    if not pending:
        return rev

    result = _embed(settings, [item[1] for item in pending], budget)
    result, vectors = _checked_result(
        result, expected=len(pending), dimensions=settings.models.embedding_dimensions,
    )
    space = Space(rev.store, table, result.vector_space_id, settings.models.embedding,
                  settings.models.embedding_dimensions)
    rows = [Embedding(owner=owner, vector=vector, summary=summary, summary_hash=digest)
            for (owner, summary, digest, _), vector in zip(pending, vectors, strict=True)]

    domains = frozenset({"rag"})
    flag_changes = []
    if kind == "entity_embeddings":
        owners_after = set(hashes) | {item[0] for item in pending}
        for _, _, _, node in pending:
            flag = int(node.node_id in owners_after)
            if node.has_entity_embedding != flag:
                flag_changes.append((node, flag))
        if flag_changes:
            domains = frozenset({"graph", "rag"})
    budget.check()
    with factory.write(domains, expected=rev, deadline=budget.deadline) as tx:
        tx.rag.replace(space, (), rows)
        for node, flag in flag_changes:
            tx.graph.put_node(replace(node, has_entity_embedding=flag), expected_summary=node.summary)
        factory.publish()
    budget.check()
    return factory.revisions()


def _check_external_cancel(budget, cancel):
    budget.check()
    if cancel is not None and cancel.is_set():
        raise Cancelled("维护已取消")


def _ingest(factory, external_dir, ctx, spec, budget, cancel=None):
    spaces: dict[str, str] = {}

    def guarded_embedder(texts):
        _check_external_cancel(budget, cancel)
        result = _embed(ctx.settings, texts, budget, spaces)
        _check_external_cancel(budget, cancel)
        return result

    ingestor = Ingestor(
        settings=ctx.settings,
        external_dir=external_dir,
        factory=factory,
        embedder=guarded_embedder,
    )
    _check_external_cancel(budget, cancel)
    result = ingestor.ingest(mode="both", retry_failed=True)
    _check_external_cancel(budget, cancel)
    if int(result.get("failed", 0)) > 0:
        raise RebuildError(
            f"变化文档重建有 {result['failed']} 个失败项：" + _failed_details(result)
        )
    return report({"processed": int(result.get("processed", 0))})


def bind_heavy(factory: HeavyFactory, *, external_dir=None, cancel=None) -> HeavyFactory:
    """为一个 HeavyFactory 一次性绑定维护算法；不创建连接、不执行 IO。"""
    if not isinstance(factory, HeavyFactory):
        raise StorageError("bind_heavy 仅接受 HeavyFactory")
    external = factory.files._root if external_dir is None else Path(external_dir).expanduser().absolute()

    def refresh_page(kind, ids, rev, budget):
        _check_external_cancel(budget, cancel)
        result = _refresh_page(factory, kind, ids, rev, budget)
        _check_external_cancel(budget, cancel)
        return result

    def ingest(ctx, spec, budget):
        return _ingest(factory, external, ctx, spec, budget, cancel)

    def organize(ctx, rev, budget):
        _check_external_cancel(budget, cancel)
        result = _organize(factory, ctx, rev, budget, use_llm=budget.use_llm, cancel=cancel)
        _check_external_cancel(budget, cancel)
        return result

    def summarize(ctx, rev, budget):
        _check_external_cancel(budget, cancel)
        result = _summarize_groups(factory, ctx, rev, budget, refresh_page=refresh_page, cancel=cancel)
        _check_external_cancel(budget, cancel)
        return result

    factory.bind_maintenance(ingest=ingest, refresh_page=refresh_page,
                             organize=organize, summarize=summarize)
    return factory


@contextmanager
def open_heavy(settings, root, read_only=False, *, external_dir=None, cancel=None):
    """打开 HeavyFactory 并自动完成一次业务算法绑定。"""
    with HeavyFactory.open(settings, root, read_only=read_only, external_dir=external_dir) as factory:
        bind_heavy(factory, external_dir=external_dir, cancel=cancel)
        yield factory


__all__ = ["bind_heavy", "open_heavy"]
