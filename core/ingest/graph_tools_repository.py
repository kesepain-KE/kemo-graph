"""工具模式的文档级暂存。只持有 DTO 和版本，不跨模型请求保存仓库或连接。"""
from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from functools import partial
import json
import math
from string import ascii_lowercase, ascii_uppercase
from uuid import uuid4

from core.common import now_iso
from core.documents.errors import DocumentContentConflictError, IngestError
from core.graph import get_graph_tool_schemas
from core.graph.tool_store import _encode_string_list, _node_payload, _required_text
from core.ingest.graph_repository import (
    _bind_and_cleanup, _clear_source, _publish_graph, _source, validate_factory,
)
from core.ingest.scan import _SourceRecord
from core.settings import AppConfig
from core.storage.contracts.repository import (
    Assignment, Edge, EdgeLink, EntityMention, Mentions, Node, NodeLink, RelationMention,
    RevisionChanged, StorageError, UnitOfWork, Window, Write,
)

_ASCII = str.maketrans(ascii_uppercase, ascii_lowercase)


def _aggregate(node, links):
    return replace(node, ref_count=len(links), weight=max((r.evidence_weight or 0 for r in links), default=0))


def _invoke(method, arguments):
    # 通用 _safe_handler 会吞掉存储异常，不能用在带版本栅栏的读取上。
    try:
        return {"ok": True, "data": method(**arguments)}
    except (StorageError, DocumentContentConflictError):
        raise
    except (LookupError, ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}


class StagedGraph:
    def __init__(self, factory: UnitOfWork, record: _SourceRecord, settings: AppConfig, log):
        self.heavy = validate_factory(factory, settings)
        self.factory, self.record, self.settings = factory, record, settings
        self.log, self.warned = log, False
        self.identity = dict(source_id=record.source_id, content_hash=record.content_hash)
        self.changes: dict[str, Node] = {}
        self.originals: dict[str, Node] = {}
        self.links: dict[str, NodeLink] = {}
        self.removed: set[str] = set()
        self.edges: dict[tuple[str, str, str], tuple[Edge, EdgeLink]] = {}

        # SQLite 在抽取前先解绑旧文档。只在内存模拟该视图，隐藏失去最后来源的节点。
        with factory.snapshot() as read:
            _source(read, record)
            self.pin = read.pin
            self.node_count = read.graph.counts().values["node_count"]
            old = read.graph.by_source(record.source_id)
            self.old_ids = {r.node_id for r in old.nodes}
            self.old_edges = {r.edge_id for r in old.edges}
            self.other = defaultdict(list)
            if self.old_ids:
                for link in read.graph.bindings("node", tuple(self.old_ids)).nodes:
                    if link.source_id != record.source_id:
                        self.other[link.node_id].append(link)
            self.hidden = self.old_ids - self.other.keys()

    def system_prompt(self, path, max_entities, max_relations):
        try:
            base = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise IngestError(f"无法读取图谱提示词：{path}") from exc
        if not base:
            raise IngestError(f"图谱提示词为空：{path}")
        context = dict(
            **self.identity, relative_path=self.record.relative_path, existing_node_count=self.node_count,
            extract_granularity=self.settings.graph_extract_granularity,
            extract_chunk_size=self.settings.effective_graph_extract_chunk_size(),
            max_entities=max_entities, max_relations=max_relations,
        )
        return (base + "\n\n## 当前文档上下文（由系统注入，不得修改）\n\n```json\n"
                + json.dumps(context, ensure_ascii=False, indent=2) + "\n```")

    @staticmethod
    def schemas():
        schemas = get_graph_tool_schemas()
        listing = next(s for s in schemas if s["name"] == "list_entities")
        listing["description"] = "按名称列出节点摘要，返回 items 和 truncated；默认 100，最多 500"
        listing["parameters"].update(required=["limit"], properties={
            "limit": {"type": ["integer", "null"], "minimum": 1, "maximum": 500, "default": 100},
        })
        return schemas

    def handlers(self):
        return {name: partial(_invoke, getattr(self, name)) for name in (
            "add_entity", "add_relation", "search_entities", "get_entity", "list_entities",
            "update_entity", "delete_entity",
        )}

    @contextmanager
    def _read(self):
        with self.factory.snapshot() as read:
            _source(read, self.record)
            if read.pin.rev != self.pin.rev:
                raise RevisionChanged(self.pin.rev, read.pin.rev)
            yield read.graph

    def _overlay(self, rows):
        for node in rows:
            key = node.node_id
            if key in self.hidden or key in self.changes:
                continue
            yield _aggregate(node, self.other[key]) if key in self.old_ids else node

    def search_entities(self, query, limit=None):
        query = _required_text(query, "query")
        limit = 10 if limit is None else limit
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 之间的整数")
        # 旧绑定解除、改名会改变候选顺序；在 B0 单次上限内为被覆盖的行留余量。
        size = min(100, limit + len(self.old_ids | self.originals.keys()))
        with self._read() as graph:
            rows = list(self._overlay(graph.tool_search(query, size)))
        term = query.translate(_ASCII)
        matches = []
        for node in [*rows, *self.changes.values()]:
            name = node.keyword.translate(_ASCII)
            if term in name:
                rank = 0 if name == term else 1
            elif term in (node.aliases or "[]").translate(_ASCII):
                rank = 2
            else:
                continue
            matches.append(((rank, -(node.ref_count or 0), node.keyword, node.node_id), node))
        return [_node_payload(vars(n)) for _, n in sorted(matches)[:limit]]

    def list_entities(self, limit=None):
        limit = 100 if limit is None else limit
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 必须是正整数")
        limit = min(limit, 500)
        rows, after = [], None
        saw_more = False
        with self._read() as graph:
            # Heavy 每页至多 100；即使旧节点全部被遮蔽，也不无限追页。
            for _ in range(5):
                page = graph.page_nodes(Window(limit=min(100, limit - len(rows)), after=after), "binary", "raw")
                saw_more = saw_more or page.more
                rows.extend(self._overlay(page.items))
                if not page.more or len(rows) >= limit:
                    break
                after = page.after
        rows.extend(self.changes.values())
        rows.sort(key=lambda n: (n.keyword, n.node_id))
        truncated = saw_more or len(rows) > limit
        if not self.warned:
            self.warned = True
            self.log("graph_tool_list_bounded", f"list_entities: limit={limit}, truncated={truncated}",
                     level="WARNING")
        return dict(items=[dict(node_id=n.node_id, keyword=n.keyword, summary=n.summary,
                                weight=n.weight, ref_count=n.ref_count) for n in rows[:limit]],
                    truncated=truncated)

    def _lookup(self, key):
        with self._read() as graph:
            rows = graph.nodes([key], "raw")
            links = [r for r in graph.bindings("node", [key]).nodes if r.source_id != self.record.source_id]
        node = self.changes.get(key) or next(iter(rows), None)
        if node is None:
            raise LookupError(f"节点不存在：{key}")
        return node, links

    def _detail(self, node, other):
        key = node.node_id
        links = [*other, self.links[key]] if key in self.links else other
        return dict(_node_payload(vars(_aggregate(node, links))),
                    created_at=node.created_at, updated_at=node.updated_at,
                    sources=[dict(source_id=r.source_id, content_hash=r.content_hash)
                             for r in sorted(links, key=lambda r: r.source_id)])

    def get_entity(self, node_id):
        key = _required_text(node_id, "node_id")
        node, links = self._lookup(key)
        if key in self.hidden:
            raise LookupError(f"节点不存在：{key}")
        return self._detail(node, links)

    def add_entity(self, keyword, summary, aliases=None, tags=None, source_id=None, content_hash=None):
        key, now = str(uuid4()), now_iso()
        self.changes[key] = Node(
            node_id=key, keyword=_required_text(keyword, "keyword", min_length=2, max_length=20),
            summary=_required_text(summary, "summary"), aliases=_encode_string_list(aliases, "aliases"),
            tags=_encode_string_list(tags, "tags"), weight=1., ref_count=1, created_at=now, updated_at=now,
        )
        self.links[key] = NodeLink(node_id=key, **self.identity)
        return key

    def update_entity(self, node_id, keyword=None, summary=None, aliases=None, tags=None):
        key = _required_text(node_id, "node_id")
        changes = {}
        if keyword is not None:
            changes["keyword"] = _required_text(keyword, "keyword", min_length=2, max_length=20)
        if summary is not None:
            changes["summary"] = _required_text(summary, "summary")
        for name, value in (("aliases", aliases), ("tags", tags)):
            if value is not None:
                changes[name] = _encode_string_list(value, name)
        if not changes:
            raise ValueError("至少需要提供一个待更新字段")
        node, other = self._lookup(key)
        if key in self.hidden:
            raise LookupError(f"节点不存在：{key}")
        if key not in self.changes:
            self.originals[key] = node
        self.removed.discard(key)
        self.links[key] = NodeLink(node_id=key, **self.identity)
        node = replace(node, **changes, updated_at=now_iso(), weight=1., ref_count=len(other) + 1)
        self.changes[key] = node
        return self._detail(node, other)

    def delete_entity(self, node_id, source_id=None):
        key = _required_text(node_id, "node_id")
        node, other = self._lookup(key)
        if key in self.removed or (key not in self.links and key not in self.old_ids):
            raise LookupError(f"节点 {key} 未绑定来源 {self.record.source_id}")
        self.removed.add(key)
        self.links.pop(key, None)
        self.edges = {k: v for k, v in self.edges.items() if key not in (k[0], k[2])}
        if not other:
            self.hidden.add(key)
            self.changes.pop(key, None)
        elif key in self.changes:
            self.changes[key] = _aggregate(node, other)
        return {"deleted": not other}

    def add_relation(self, source_node_id, relation, target_node_id, evidence_weight,
                     source_id=None, content_hash=None):
        left = _required_text(source_node_id, "source_node_id")
        right = _required_text(target_node_id, "target_node_id")
        relation = _required_text(relation, "relation", max_length=100)
        if isinstance(evidence_weight, bool) or not isinstance(evidence_weight, (int, float)):
            raise TypeError("evidence_weight 必须是数值")
        if not math.isfinite(evidence_weight) or not 0 <= evidence_weight <= 1:
            raise ValueError("evidence_weight 必须是 0 到 1 之间的有限数值")
        triple = (left, relation, right)
        if triple in self.edges:
            edge, _ = self.edges[triple]
        else:
            ids = {key for key in (left, right) if key not in self.changes or key in self.originals}
            edge = None
            if ids:
                with self._read() as graph:
                    missing = ids - {n.node_id for n in graph.nodes(tuple(ids), "raw") if n.node_id not in self.hidden}
                    if missing:
                        raise LookupError(f"关系端点节点不存在：{', '.join(sorted(missing))}")
                    edge = graph.triple(*triple)
                    if edge and edge.edge_id in self.old_edges and edge.support_count == 1:
                        edge = None
            if edge is None:
                edge = Edge(edge_id=str(uuid4()), source_node_id=left, relation=relation,
                            target_node_id=right, created_at=now_iso())
        link = EdgeLink(edge_id=edge.edge_id, **self.identity, evidence_weight=float(evidence_weight))
        self.edges[triple] = edge, link
        return edge.edge_id

    def _apply(self, tx: Write):
        graph = tx.graph
        _clear_source(graph, self.record.source_id)
        invalid = set()
        for key, node in self.changes.items():
            old = self.originals.get(key)
            if old is None or old.summary != node.summary:
                invalid.add(key)
                node = replace(node, has_entity_embedding=0)
            if old is None:
                graph.put_node(node, create=True)
            else:
                graph.put_node(node, expected_summary=old.summary)

        def mention():
            return dict(**self.identity, mention_id=str(uuid4()), created_at=now_iso(), evidence_type="document")

        entities, relations, edges = {}, [], {}
        for key in self.links:
            node = self.changes[key]
            entities[key] = EntityMention(**mention(), local_id=key, keyword=node.keyword, summary=node.summary,
                                          aliases=node.aliases or "[]", tags=node.tags or "[]")
        for (left, relation, right), (edge, link) in self.edges.items():
            current = graph.triple(left, relation, right)
            if current is None:
                current = graph.put_edge(edge)
            if current.edge_id != link.edge_id:
                raise StorageError("暂存关系与库中三元组不一致")
            edges[link.edge_id] = link
            if left in entities and right in entities:
                relations.append(RelationMention(
                    **mention(), source_mention_id=entities[left].mention_id, relation=relation,
                    target_mention_id=entities[right].mention_id, evidence_weight=link.evidence_weight,
                ))
        mentions = Mentions(entities=tuple(entities.values()), relations=tuple(relations),
                            assigned=tuple(Assignment(mention_id=m.mention_id, node_id=k)
                                           for k, m in entities.items()))
        cleanup = _bind_and_cleanup(tx, self.old_ids | self.originals.keys(), self.links, edges, mentions, invalid)
        return cleanup, len(self.links), 0

    def check_source(self):
        with self.factory.snapshot() as read:
            _source(read, self.record)
            return read.pin

    def persist(self, *, progress_changed: bool) -> int:
        pin = self.pin
        if progress_changed:
            # persist 进度单独发布，只允许 sources 版本前进，不得覆盖模型期间的图谱变化。
            pin = self.check_source()
            if replace(pin.rev, sources=self.pin.rev.sources) != self.pin.rev:
                raise RevisionChanged(self.pin.rev, pin.rev)
        count, _ = _publish_graph(self.factory, self.record, pin, self.heavy, self._apply)
        return count
