"""文档图谱的 B0 原子替换。只有 PostgreSQL 可以同时发布图谱和派生清理。"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from core.common.batching import batched
import json
from uuid import uuid4

from core.common import now_iso
from core.documents.errors import DocumentContentConflictError, IngestError
from core.documents.evidence import Sections
from core.graph import DraftEntity, GraphDraft
from core.graph.evidence import direct_links
from core.ingest.scan import _SourceRecord
from core.ingest.validation import _load_json_string_list, _semantic_key, _unique_texts
from core.settings import AppConfig
from core.storage.contracts.repository import (
    Assignment, Edge, EdgeLink, EntityMention, GraphRepository, Link, Mentions, Node, NodeLink,
    Read, RelationMention, Source, StorageError, UnitOfWork, Write,
)


@dataclass(frozen=True)
class _Cleanup:
    entities: tuple[str, ...]
    orphans: tuple[str, ...]
    groups: tuple[str, ...]


def validate_factory(factory: UnitOfWork, settings: AppConfig) -> bool:
    """校验可写身份，返回是否使用 Heavy 联合事务。Portable 也属于 Lite。"""
    from core.storage.lite_repository import LiteFactory

    if getattr(factory, "read_only", False):
        raise IngestError("只读 Factory 禁止构建图谱或 RAG")
    heavy = not isinstance(factory, LiteFactory)
    expected = "postgresql" if heavy else "sqlite"
    if settings.storage.backend != expected:
        message = f"Factory 与配置后端不一致：需要 {expected}，实际为 {settings.storage.backend}，禁止回退"
        if not hasattr(factory, "read_only"):
            message = f"仅扫描端口的构建链路尚未迁移：{message}"
        raise IngestError(message)
    return heavy


def _source(tx: Read, record: _SourceRecord) -> Source:
    row = tx.sources.get(record.source_id)
    if row is None or row.exists_status != "active" or row.content_hash != record.content_hash:
        raise DocumentContentConflictError("来源不存在、已失效或内容哈希已变化，拒绝发布构建结果")
    return row


def _nodes(graph, ids):
    rows = {row.node_id: row for row in graph.nodes(tuple(ids), "raw")}
    if rows.keys() != set(ids):
        raise StorageError("图谱引用的节点不存在")
    return rows


def _names(values):
    return json.dumps(_unique_texts(values), ensure_ascii=False)


def _match(graph: GraphRepository, entity: DraftEntity, limit: int, invalid: set[str]) -> tuple[str, bool]:
    terms = sorted(set(map(_semantic_key, (entity.keyword, *entity.aliases))) - {""})
    hits = graph.exact(terms, limit)
    counts = Counter(hit.normalized_term for hit in hits)
    truncated = any(n >= limit for n in counts.values())
    ids = {hit.node_id for hit in hits}
    now = now_iso()
    if truncated or len(ids) != 1:
        node = Node(
            node_id=str(uuid4()), keyword=entity.keyword, summary=entity.summary,
            aliases=_names(entity.aliases), tags=_names(entity.tags), weight=0, ref_count=0,
            has_entity_embedding=0, created_at=now, updated_at=now,
        )
        graph.put_node(node, create=True)
        invalid.add(node.node_id)
        return node.node_id, truncated

    old, = _nodes(graph, ids).values()
    aliases = _load_json_string_list(old.aliases, old.node_id, "aliases")
    aliases.extend(entity.aliases)
    if _semantic_key(entity.keyword) != _semantic_key(old.keyword):
        aliases.append(entity.keyword)
    tags = _load_json_string_list(old.tags, old.node_id, "tags")
    summary = max((old.summary, entity.summary), key=lambda value: len(value.strip()))
    if summary != old.summary:
        invalid.add(old.node_id)
    node = replace(
        old, aliases=_names(aliases), tags=_names([*tags, *entity.tags]), summary=summary,
        has_entity_embedding=0 if old.node_id in invalid else old.has_entity_embedding, updated_at=now,
    )
    graph.put_node(node, expected_summary=old.summary)
    return node.node_id, False


def _mention(record, item, sections, names=()):
    section, start, end, quote, kind, confidence = sections.mention(item.evidence, item.evidence_weight, names)
    return dict(
        mention_id=str(uuid4()), source_id=record.source_id, content_hash=record.content_hash,
        evidence_weight=item.evidence_weight, evidence=item.evidence, created_at=now_iso(),
        section_id=section, char_start=start, char_end=end, evidence_text=quote,
        evidence_type=kind, confidence=confidence,
    )


def _clear_source(graph: GraphRepository, source_id: str) -> None:
    graph.unbind(source_id)
    graph.remove_mentions(source_id, None)


def _replace_graph(tx: Write, record: _SourceRecord, draft: GraphDraft, sections: Sections, limit: int):
    graph = tx.graph
    old = graph.by_source(record.source_id)
    old_ids = {link.node_id for link in old.nodes}
    _clear_source(graph, record.source_id)

    invalid = set()
    truncated = 0
    entities, assigned, relations = {}, {}, []
    nodes, edges = {}, {}
    for item in draft.entities:
        node_id, capped = _match(graph, item, limit, invalid)
        truncated += capped
        mention = EntityMention(
            **_mention(record, item, sections, (item.keyword, *item.aliases)),
            local_id=item.local_id, keyword=item.keyword, summary=item.summary,
            aliases=json.dumps(item.aliases, ensure_ascii=False), tags=json.dumps(item.tags, ensure_ascii=False),
        )
        entities[item.local_id] = mention
        assigned[item.local_id] = Assignment(mention_id=mention.mention_id, node_id=node_id)
        # 同一文档的不同局部名可能落到同一规范节点。权重和证据分别取最大值。
        prev = nodes.get(node_id)
        nodes[node_id] = NodeLink(
            node_id=node_id, source_id=record.source_id, content_hash=record.content_hash,
            evidence_weight=max(prev.evidence_weight, item.evidence_weight) if prev else item.evidence_weight,
            evidence=max(prev.evidence, item.evidence, key=len) if prev else item.evidence,
        )

    for item in draft.relations:
        left, right = assigned[item.source], assigned[item.target]
        if left.node_id == right.node_id:
            continue
        edge = graph.triple(left.node_id, item.relation, right.node_id)
        if edge is None:
            edge = graph.put_edge(Edge(
                edge_id=str(uuid4()), source_node_id=left.node_id, relation=item.relation,
                target_node_id=right.node_id, weight=0, support_count=0, created_at=now_iso(),
            ))
        relations.append(RelationMention(
            **_mention(record, item, sections), source_mention_id=left.mention_id,
            relation=item.relation, target_mention_id=right.mention_id,
        ))
        prev = edges.get(edge.edge_id)
        if prev is None or item.evidence_weight > prev.evidence_weight:
            edges[edge.edge_id] = EdgeLink(
                edge_id=edge.edge_id, source_id=record.source_id, content_hash=record.content_hash,
                evidence_weight=item.evidence_weight,
            )

    mentions = Mentions(entities=tuple(entities.values()), relations=tuple(relations),
                        assigned=tuple(assigned.values()))
    cleanup = _bind_and_cleanup(tx, old_ids, nodes, edges, mentions, invalid)
    return cleanup, len(nodes), truncated


def _bind_and_cleanup(tx: Write, old_ids: set[str], nodes: dict[str, NodeLink],
                      edges: dict[str, EdgeLink], mentions: Mentions, invalid: set[str]) -> _Cleanup:
    graph = tx.graph
    graph.put_mentions(mentions)
    # unbind/bind 自带重算和绑定快照；不修改历史事实或人工时序。
    graph.bind(tuple(nodes.values()), tuple(edges.values()), policy="replace")
    groups = tuple(group.group_id for group in graph.groups(None, None, "raw"))
    touched = _nodes(graph, old_ids | nodes.keys())
    orphans = tuple(key for key in old_ids - nodes.keys() if touched[key].ref_count == 0)
    for key in orphans:
        graph.remove_node(key)
    graph.invalidate_groups(None)

    invalid.update(orphans)
    unchanged = touched.keys() - invalid
    _sync_entity_flags(tx, {key: touched[key] for key in unchanged})
    return _Cleanup(tuple(invalid), orphans, groups)


def _sync_entity_flags(tx: Write, nodes: dict[str, Node]) -> None:
    if not nodes:
        return
    owners = {meta.owner for meta in tx.rag.owners("entity_embeddings", tuple(nodes))}
    for key, node in nodes.items():
        flag = int(key in owners)
        if node.has_entity_embedding != flag:
            tx.graph.put_node(replace(node, has_entity_embedding=flag), expected_summary=node.summary)


def _patterns(graph: GraphRepository, source: Source):
    links = graph.by_source(source.source_id, source.content_hash)
    nodes = _nodes(graph, {link.node_id for link in links.nodes})
    mentions = graph.mentions(source.source_id, source.content_hash)
    entities = {m.mention_id: m for m in mentions.entities}
    by_node = defaultdict(list)
    for assignment in mentions.assigned:
        by_node[assignment.node_id].append(entities[assignment.mention_id])
    patterns = defaultdict(set)
    for key, node in nodes.items():
        # 有来源提及时只匹配本文档中的名称，不能引入其他来源的别名。
        for row in by_node.get(key, (node,)):
            for term in (row.keyword, *_load_json_string_list(row.aliases, key, "aliases")):
                if term.strip():
                    patterns[term].add((key, None, 1.0))
            if isinstance(row, EntityMention) and row.evidence_text and row.char_start is not None:
                patterns[row.evidence_text].add((key, row.char_start, row.confidence))
    return patterns


def _sync_rag(tx: Write, source: Source, cleanup: _Cleanup) -> None:
    rag = tx.rag
    if cleanup.entities:
        rag.remove_owners("entity_embeddings", cleanup.entities)
    if cleanup.groups:
        rag.remove_owners("community_embeddings", cleanup.groups)
    if cleanup.orphans:
        rag.unlink(nodes=cleanup.orphans)
    if source.rag_hash != source.content_hash:
        return

    _bind_chunks(tx, source, rag.by_source(source.source_id, source.content_hash, batch=400))


def _bind_chunks(tx: Write, source: Source, chunks) -> None:
    patterns = _patterns(tx.graph, source)
    tx.rag.unlink(source=source.source_id)
    matches = direct_links((vars(chunk) for chunk in chunks), patterns)
    for batch in batched(matches, 400):
        tx.rag.bind([
            Link(chunk_id=chunk, node_id=node, section_id=section, char_start=start, char_end=end,
                 evidence_text=quote, evidence_type="direct", confidence=confidence, weight=1.0)
            for chunk, node, section, start, end, quote, confidence in batch
        ])


def persist_structured_graph(factory: UnitOfWork, record: _SourceRecord, draft: GraphDraft,
                             settings: AppConfig, *, text: str) -> tuple[int, int]:
    heavy = validate_factory(factory, settings)
    sections = Sections(text)
    with factory.snapshot() as read:
        _source(read, record)
        pin = read.pin

    def apply(tx):
        return _replace_graph(tx, record, draft, sections, settings.entity_extraction.candidate_l4)

    return _publish_graph(factory, record, pin, heavy, apply)


def _publish_graph(factory: UnitOfWork, record: _SourceRecord, pin, heavy: bool, apply) -> tuple[int, int]:
    domains = frozenset({"graph", "rag"}) if heavy else frozenset({"graph"})
    with factory.write(domains, expected=pin.rev) as tx:
        source = _source(tx, record)
        cleanup, count, truncated = apply(tx)
        if heavy:
            _sync_rag(tx, source, cleanup)
        factory.publish()

    if not heavy:
        # Lite 仅允许单文件提交；只接受图版本推进，再次核对来源后才能清理。
        expected = replace(pin.rev, graph=factory.revisions().graph)
        with factory.write(frozenset({"rag"}), expected=expected) as tx:
            _sync_rag(tx, _source(tx, record), cleanup)
            factory.publish()
    return count, truncated
