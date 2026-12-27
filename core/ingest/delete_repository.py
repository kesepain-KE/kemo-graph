"""文档、派生数据、映射与来源分步删除；活动来源是失败后的重试入口。"""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from uuid import uuid4

from core.documents.errors import DocumentContentConflictError, DocumentNotFoundError
from core.documents.library import resolve_path
from core.documents.paths import _hash_relative_path, _safe_source_path
from core.storage.contracts.repository import RevisionChanged, Source

from .graph_repository import validate_factory


def delete_file(owner, relative: str) -> None:
    _safe_source_path(owner.external_dir, relative)
    # finalize 拒绝不存在的路径，并把 I/O 错误统一包装成 StorageError。
    # 仅在调用前确认不存在时跳过，不能把身份变化或权限错误当作成功。
    try:
        (owner.external_dir / relative).lstat()
    except FileNotFoundError:
        return
    owner._factory.files.finalize(str(uuid4()), "delete", (relative,))


def remove_map(factory, relative: str) -> None:
    matches = factory.files.mapping(relative=relative)
    if matches:
        factory.files.update_map((), remove=tuple(row.relative for row in matches))


def _remove_entities(rag, orphans):
    if not orphans:
        return 0
    delta = rag.remove_owners("entity_embeddings", orphans)
    rag.unlink(nodes=orphans)
    return len(delta.removed)


def _graph(graph, sid, *, rag=None):
    old = graph.by_source(sid)
    graph.unbind(sid)
    graph.remove_mentions(sid, None)
    if not (old.nodes or old.edges):
        return False, (), ()
    ids = tuple(link.node_id for link in old.nodes)
    orphans = tuple(node.node_id for node in graph.nodes(ids, "raw") if node.ref_count == 0)
    if rag is not None:
        # Heavy 在节点外键级联前显式核对、移除向量和跨来源链接。
        _remove_entities(rag, orphans)
    for key in orphans:
        graph.remove_node(key)
    return True, orphans, graph.invalidate_groups(None).groups


def _rag(rag, sid, groups):
    removed = 0
    if groups:
        removed += len(rag.remove_owners("community_embeddings", groups).removed)
    # 无向量的 chunk 也算清理成功，Delta 只含向量 ID。
    with closing(rag.by_source(sid, batch=1)) as chunks:
        had_chunks = next(chunks, None) is not None
    delta = rag.remove_chunks(sid)
    return had_chunks or bool(delta.removed), removed + len(delta.removed)


def _lite_targets(graph, sid):
    # Lite 必须先清 RAG，否则 graph 提交后进程退出就无法找回孤儿和社区 ID。
    old = graph.by_source(sid)
    if not (old.nodes or old.edges):
        return (), ()
    ids = {link.node_id for link in old.nodes}
    shared = {link.node_id for link in graph.bindings("node", tuple(ids)).nodes if link.source_id != sid}
    return tuple(ids - shared), tuple(g.group_id for g in graph.groups(None, None, "raw"))


def _derived(factory, heavy, rev, sid):
    if heavy:
        with factory.write(frozenset({"graph", "rag"}), expected=rev) as tx:
            changed, _, groups = _graph(tx.graph, sid, rag=tx.rag)
            rag_changed, _ = _rag(tx.rag, sid, groups)
            factory.publish()
        current = factory.revisions()
        expected = replace(rev, graph=current.graph, rag=current.rag, vector=current.vector)
    else:
        with factory.write(frozenset({"rag"}), expected=rev) as tx:
            nodes, communities = _lite_targets(tx.graph, sid)
            entities = _remove_entities(tx.rag, nodes)
            rag_changed, removed = _rag(tx.rag, sid, communities)
            factory.publish()
        expected = replace(rev, rag=factory.revisions().rag, vector=rev.vector + entities + removed)
        with factory.write(frozenset({"graph"}), expected=expected) as tx:
            changed, orphans, groups = _graph(tx.graph, sid)
            if set(orphans) != set(nodes) or set(groups) != set(communities):
                raise DocumentContentConflictError("删除期间孤儿节点或社区已变化")
            factory.publish()
        current = factory.revisions()
        expected = replace(expected, graph=current.graph)
    if current != expected:
        raise RevisionChanged(expected, current)
    return changed, rag_changed, expected


def _not_found(sid):
    return DocumentNotFoundError(f"活动文档不存在：{sid}")


def _clean(owner, row: Source, rev, heavy: bool, *, tombstone: bool):
    factory = owner._factory
    graph, rag, expected = _derived(factory, heavy, rev, row.source_id)
    canonical = _hash_relative_path(row.relative_path)
    # 历史错误 path_hash 可能与正常来源共用路径，清旧 ID 不应清掉当前映射。
    shared = False
    if row.path_hash != canonical:
        with factory.snapshot(expected=expected) as read:
            shared = any(s.exists_status == "active" for s in read.sources.lookup("path_hash", (canonical,)))
    if not shared:
        remove_map(factory, row.relative_path)
    if tombstone:
        with factory.write(frozenset({"sources"}), expected=expected) as tx:
            if not tx.sources.tombstone(row.source_id, row.content_hash):
                raise _not_found(row.source_id)
            factory.publish()
    return graph, rag


def delete_document(owner, source_id: str):
    factory = owner._factory
    heavy = validate_factory(factory, owner.settings)
    with factory.snapshot() as read:
        row, rev = read.sources.get(source_id), read.pin.rev
    if row is None or row.exists_status != "active":
        raise _not_found(source_id)
    original = resolve_path(owner, row.library_path, must_exist=False) if row.library_path is not None else None
    owner._delete_source_file(row.relative_path)
    if original is not None:
        original.unlink(missing_ok=True)
    graph, rag = _clean(owner, row, rev, heavy, tombstone=True)
    owner._log_event("delete_document", f"{row.relative_path}: graph={graph}, rag={rag}")
    return dict(deleted_source_id=source_id, relative_path=row.relative_path, graph_deleted=graph, rag_deleted=rag)


def delete_source_data(owner, source_id: str):
    heavy = validate_factory(owner._factory, owner.settings)
    with owner._factory.snapshot() as read:
        row, rev = read.sources.get(source_id), read.pin.rev
    if row is None:
        raise _not_found(source_id)
    return _clean(owner, row, rev, heavy, tombstone=False)


def delete_missing(owner, sid, relative, digest, status, *, orphan):
    """扫描只清理已确认的孤儿 Markdown，绝不连带删除仍存在的原件。"""
    heavy = validate_factory(owner._factory, owner.settings)
    with owner._factory.snapshot() as read:
        row, rev = read.sources.get(sid), read.pin.rev
    if row is None or (row.relative_path, row.content_hash, row.exists_status) != (relative, digest, status):
        raise DocumentContentConflictError(f"扫描期间来源已变化，拒绝删除：{relative}")
    if orphan:
        owner._delete_source_file(relative)
    elif row.path_hash == _hash_relative_path(relative):
        try:
            _safe_source_path(owner.external_dir, relative).lstat()
        except FileNotFoundError:
            pass
        else:
            raise DocumentContentConflictError(f"扫描期间文件已恢复，拒绝删除：{relative}")
    _clean(owner, row, rev, heavy, tombstone=status == "active")
