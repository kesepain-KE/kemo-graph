"""Stage 4：同一份合成数据与单连接 B0 查询。"""
from concurrent.futures import CancelledError, Future
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from threading import Event, Lock, get_ident
from time import monotonic
from unittest.mock import Mock

import pytest

from core.graph import GraphEngine
from core.rag import IndexIntegrityError, RAGEngine
from core.rag.vector_repository import LiteVectorIndex
from core.retrieval.hybrid import HybridConfigurationError, HybridEngine
from core.retrieval.execution import BoundedExecutor
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Boundary, Chunk, Edge, Embedding, Link, Meta, Node, NodeLink, Payload, Pin, ProjectionPending,
    Read, RevisionChanged, Revisions, Scored, Space, SpaceState, Visibility,
)
from core.storage.lite_repository import LiteFactory
from provider.embedding import EmbeddingResult
from test_graph_repository_query import FakeFactory, GROUP, ROOT, extract
from test_rag_auxiliary_repository_query import GROUPS, NODES, forbid_local, put_graph as put_temporal
from test_rag_repository_query import SOURCE, config


INVALID = Node(node_id="invalid", keyword="失效", summary="失效实体")
CHUNKS = [
    Chunk(chunk_id=key, source_id="s", content_hash="hash", content=text, section_id=section,
          chunk_index=i)
    for i, (key, text, section) in enumerate((
        ("direct", "证据原文", "chapter"), ("peer", "同章片段", "chapter"),
        ("plain", "普通候选", "other"), ("outside", "池外锚点", "last"),
    ))
]


def embed(texts):
    assert len(texts) == 1
    return EmbeddingResult(vectors=[[1., 0., 0.]], vector_space_id="S")


def rank(query, documents, top_n):
    return [(i, .95 - .05 * i) for i in range(top_n)]


def put_graph(graph):
    put_temporal(graph)
    graph.put_node(INVALID, create=True)
    graph.bind([NodeLink(node_id="invalid", source_id="s", content_hash="hash")], [], "replace")
    fact, = graph.latest("node", "invalid")
    graph.status(fact.fact_id, "invalid")
    graph.put_node(Node(node_id="leaf", keyword="邻居", summary="扩展节点"), create=True)
    graph.put_edge(Edge(edge_id="edge", source_node_id="n2", target_node_id="leaf",
                        relation="关联", weight=.5, support_count=1))


def put_rag(tx):
    tx.rag.put_chunks(CHUNKS)
    tx.rag.bind([
        Link(chunk_id=chunk.chunk_id, node_id=node, section_id=chunk.section_id,
             evidence_type="direct", weight=1., char_start=0, char_end=2, evidence_text=chunk.content[:2])
        for chunk, node in ((CHUNKS[0], "leaf"), (CHUNKS[2], "invalid"), (CHUNKS[3], "n2"))
    ])
    spaces = [Space(tx.pin.rev.store, table, "S", "synthetic", 3) for table in VECTOR_KEYS]
    # 未加权时 plain > peer > direct；增强后顺序逆转。outside 有锚点但没有向量。
    chunks = [Embedding(owner=c.chunk_id, vector=[x, 0., 0.])
              for c, x in zip(CHUNKS[:3], (.75, .8, .84), strict=True)]
    assert len(tx.rag.replace(spaces[0], [], chunks).added) == 3
    for space, rows in zip(spaces[1:], ((*NODES, INVALID), GROUPS), strict=True):
        points = [
            Embedding(owner=getattr(row, VECTOR_KEYS[space.table]), vector=[1. - .25 * i, 0., 0.],
                      summary=row.summary, summary_hash=sha256(row.summary.encode()).hexdigest())
            for i, row in enumerate(rows)
        ]
        assert len(tx.rag.replace(space, [], points).added) == len(points)
    return spaces


def engine_for(settings, root=None, factory=None):
    graph = GraphEngine(root, settings=settings, factory=factory, entity_extractor=extract)
    rag = RAGEngine(root, settings=settings, factory=factory, embedder=embed, reranker=rank)
    return HybridEngine(settings=settings, graph_engine=graph, rag_engine=rag, factory=factory)


def outputs(engine):
    result = engine.query("现在", rag_top_k=3)
    assert [row["node_id"] for row in result["entities"]] == ["n2"]
    assert [row["group_id"] for row in result["communities"]] == ["g2"]
    assert [row["node_id"] for row in result["graph"]["hit_nodes"]] == ["n2"]
    assert [row["node_id"] for row in result["graph"]["expanded_nodes"]] == ["leaf"]
    assert [row["chunk_id"] for row in result["rag"]["results"]] == ["direct", "peer", "plain"]
    nodes = {"n2", "leaf", "invalid", "n1"}
    assert engine._candidate_anchors({"direct", "peer", "plain"}, nodes) == {"direct": 1., "peer": .5}
    assert engine._anchor_weights(nodes) == {"direct": 1., "peer": .5, "outside": 1.}
    assert engine.get_anchored_chunk_ids(nodes) == {"direct", "peer", "outside"}
    return result


def lite_reference(root):
    settings = config(root)
    with LiteFactory.open(settings, root) as lite:
        lite.initialize()
        with lite.write({"sources"}) as tx:
            tx.sources.put(SOURCE)
            lite.publish()
        with lite.write({"graph"}) as tx:
            put_graph(tx.graph)
            lite.publish()
        with lite.write({"rag"}) as tx:
            spaces = put_rag(tx)
            lite.publish()
        worker = LiteVectorIndex(settings, root)
        for space in spaces:
            assert worker.replay_one(monotonic() + 15, space)
        old, new = engine_for(settings, root), engine_for(settings, factory=lite)
        for engine in (old, new):
            assert {r["node_id"] for r in engine.rag_engine.search_entities("现在")} == {"n1", "n2", "invalid"}
            assert {r["group_id"] for r in engine.rag_engine.search_communities("现在")} == {"g1", "g2"}
        expected = outputs(old)
        assert outputs(new) == expected
        return expected


def test_same_lite_dataset_matches_all_fields(tmp_path):
    lite_reference(tmp_path)


def test_empty_lite_and_provider_errors(tmp_path):
    settings = config(tmp_path)
    with LiteFactory.open(settings, tmp_path) as lite:
        lite.initialize()
        old, new = engine_for(settings, tmp_path), engine_for(settings, factory=lite)
        result = old.query("空")
        assert result == new.query("空")
        assert not any((result["graph"]["hit_nodes"], result["rag"]["results"],
                        result["entities"], result["communities"]))
        for engine in (old, new):
            for error in (TimeoutError("embedding"), ValueError("embedding")):
                engine.rag_engine._embedder = Mock(side_effect=error)
                with pytest.raises(type(error)) as raised:
                    engine.query("空")
                assert raised.value is error


def forbid_sqlite(monkeypatch):
    forbid_local(monkeypatch)
    for name in ("sqlite3.connect", "core.graph.engine.initialize_databases",
                 "core.graph.engine.connect_current_graph", "core.graph.engine.connect_graph",
                 "core.retrieval.hybrid.filter_candidates", "core.retrieval.hybrid.connect_rag",
                 "core.retrieval.hybrid._anchor_query"):
        monkeypatch.setattr(name, Mock(side_effect=AssertionError(name)))


def test_injection_requires_shared_identity(tmp_path, monkeypatch):
    forbid_sqlite(monkeypatch)
    settings = config(tmp_path, "postgresql")
    factory = object()
    engine = HybridEngine(factory=factory, settings=settings)
    graph, rag = engine.graph_engine, engine.rag_engine
    assert graph._factory is rag._factory is factory
    assert not hasattr(graph, "paths") and not hasattr(rag, "paths")
    assert HybridEngine(graph_engine=graph, rag_engine=rag)._factory is factory
    assert HybridEngine(rag_engine=rag)._factory is factory
    for kwargs in (dict(graph_engine=graph, rag_engine=Mock(_factory=None)),
                   dict(rag_engine=rag, graph_engine=Mock(_factory=None)),
                   dict(graph_engine=graph, rag_engine=Mock(_factory=object())),
                   dict(graph_engine=graph, rag_engine=rag, factory=object()),
                   dict(factory=factory, rag_engine=Mock(_factory=None))):
        with pytest.raises(HybridConfigurationError, match="Factory"):
            HybridEngine(settings=settings, **kwargs)


class SingleConnection:
    read_only = False

    def __init__(self):
        self.lock = Lock()
        self.owner = self.pin = self.deadline = None
        self.opened = self.closed = 0
        self.graph = FakeFactory().graph
        self.graph.visible.side_effect = self.visible
        self.graph.nodes.side_effect = self.nodes
        self.graph.groups.side_effect = self.groups
        self.vectors = self.cache = self
        self.saved = {}
        self.spaces_used, self.verified = [], []
        self.states = [
            SpaceState(space=Space("store", table, "S", "synthetic", 3),
                       live=1, pending=False, epoch=1, state="ready")
            for table in VECTOR_KEYS
        ]
        self.owners = dict(zip(VECTOR_KEYS, ("direct", "z", "ga"), strict=True))
        self.missing = None
        self.drift = {}
        self.failure = None
        self.counts = []
        self.recalled = Event()

    def outside(self):
        assert self.owner != get_ident(), "持有快照时调用外部服务或等待 future"

    def inside(self):
        assert self.owner == get_ident()

    @contextmanager
    def snapshot(self, expected=None, at=None, deadline=None):
        self.outside()
        assert self.lock.acquire(timeout=2), "唯一连接没有归还"
        self.owner = get_ident()
        self.opened += 1
        try:
            if expected is None:
                assert at and deadline > monotonic()
                self.pin = Pin(rev=Revisions("store", 1, 1, 1, 9), at=at, boundary=Boundary(),
                               projections=dict.fromkeys(VECTOR_KEYS, 1))
                self.deadline = deadline
                current = self.pin
            else:
                assert (expected, at, deadline) == (self.pin.rev, self.pin.at, self.deadline)
                current = replace(self.pin, **self.drift)
            yield Read(pin=current, sources=self, graph=self.graph, rag=self)
        finally:
            self.closed += 1
            self.owner = None
            self.lock.release()

    def spaces(self):
        self.inside()
        return self.states

    def search(self, space, queries, limit, filters, pin, deadline):
        self.outside()
        assert pin is self.pin and deadline == self.deadline and queries == [[1., 0., 0.]]
        self.spaces_used.append(space)
        source = "s" if space.table == "embeddings" else None
        payload = Payload(owner=self.owners[space.table], generation=1, source_id=source)
        return [[Scored(id=1, score=.75, payload=payload)]]

    def metadata(self, space, ids):
        self.inside()
        assert ids == [1]
        owner = self.owners[space.table]
        summary = {"z": ROOT.summary, "ga": GROUP.summary}.get(owner)
        return [Meta(space=space, id=1, owner=owner, generation=1,
                     source_id=None if summary else "s",
                     summary_hash=sha256(summary.encode()).hexdigest() if summary else None)]

    def chunks(self, ids):
        self.inside()
        assert tuple(ids) == ("direct",)
        return CHUNKS[:1]

    def lexical(self, *args, **kwargs):
        self.inside()
        return []

    def get(self, key):
        self.inside()
        assert key == SOURCE.source_id
        self.recalled.set()
        return SOURCE

    def nodes(self, ids, *, view):
        self.inside()
        assert tuple(ids) == ("z",)
        return [ROOT]

    def groups(self, ids, *, members, view):
        self.inside()
        return [GROUP]

    def visible(self, nodes, groups):
        self.inside()
        assert (nodes, groups) in ((("z",), ()), ((), ("ga",)))
        return Visibility(nodes=nodes, groups=groups,
                          missing_nodes=nodes if self.missing == "node" else (),
                          missing_groups=groups if self.missing == "group" else ())

    def anchors(self, chunks, nodes):
        self.inside()
        assert chunks == ["direct"] and nodes == ["m", "z"]
        self.counts.append("anchors")
        return {"direct": 1., "outside": 1.}

    def all_anchors(self, *args):
        pytest.fail("普通混合查询不得读取全量锚点")

    def verify(self, pin, spaces=(), deadline=None):
        self.outside()
        assert pin is self.pin and deadline == self.deadline
        self.verified.append(spaces)
        if self.failure and len(spaces) == 3:
            raise self.failure

    def rerank(self, key, documents):
        self.outside()
        return self.saved.get(key)

    def save_ranks(self, key, documents, ranks):
        self.outside()
        self.saved[key] = ranks


@pytest.fixture
def fake(tmp_path, monkeypatch):
    forbid_sqlite(monkeypatch)
    pool = BoundedExecutor(5, "test-hybrid")
    monkeypatch.setattr("core.retrieval.hybrid.HYBRID_POOL", pool)
    factory = SingleConnection()
    settings = config(tmp_path, "postgresql")
    settings.graph_traversal.standard.per_node = 3
    engine = engine_for(settings, factory=factory)
    try:
        yield engine, factory
    finally:
        pool._pool.shutdown(wait=True)
        assert factory.owner is None and factory.opened == factory.closed


def test_shared_pin_plan_deadline_parallelism_and_cache(fake, monkeypatch):
    engine, factory = fake
    rag, graph = engine.rag_engine, engine.graph_engine
    prepared = []
    prepare, result, query = rag.prepare_query, Future.result, rag.query

    def once(text):
        factory.outside()
        assert factory.pin is not None and factory.closed == factory.opened
        prepared.append(prepare(text))
        return prepared[-1]

    def outside(future, *args, **kwargs):
        factory.outside()
        return result(future, *args, **kwargs)

    def overlap(chunks):
        factory.outside()
        assert factory.recalled.wait(2), "Graph 与 RAG 应并行召回"
        return extract(chunks)

    def rerank(*args):
        factory.outside()
        return rank(*args)

    def checked(text, **kwargs):
        weights = kwargs["score_multipliers"]

        def multipliers(candidates):
            assert candidates == {"direct"}
            result = weights(candidates)
            assert result == {"direct": 1.2}
            return result
        return query(text, **{**kwargs, "score_multipliers": multipliers})

    monkeypatch.setattr(Future, "result", outside)
    monkeypatch.setattr(graph, "_entity_extractor", overlap)
    monkeypatch.setattr(rag, "prepare_query", once)
    monkeypatch.setattr(rag, "_reranker", Mock(wraps=rerank))
    for obj, name in ((graph, "query"), (rag, "query"), (rag, "search_entities"), (rag, "search_communities")):
        monkeypatch.setattr(obj, name, Mock(wraps=checked if obj is rag and name == "query" else getattr(obj, name)))
    first = engine.query("Root", graph_depth=1)
    assert first["entities"][0]["node_id"] == "z" and first["communities"][0]["group_id"] == "ga"
    assert len(prepared) == 1 and factory.counts == ["anchors"]
    assert factory.graph.visible.call_count == 2
    assert set(factory.spaces_used) == {s.space for s in factory.states}
    assert factory.verified[-1] == tuple(s.space for s in factory.states)
    for method in (graph.query, rag.query, rag.search_entities, rag.search_communities):
        kwargs = method.call_args.kwargs
        assert kwargs["pin"] is factory.pin and kwargs["deadline"] == factory.deadline
        if method is graph.query:
            assert kwargs["query_plan"] is prepared[0].plan
        else:
            assert kwargs["prepared_query"] is prepared[0]
    assert engine.query("Root", graph_depth=1) == first
    assert len(prepared) == 2
    for error in (ProjectionPending("变更"), RevisionChanged(1, 2)):
        factory.failure = error
        with pytest.raises(type(error)) as raised:
            engine.query("Root", graph_depth=1)
        assert raised.value is error
    rag._reranker.assert_called_once()


@pytest.mark.parametrize("missing", ["node", "group"])
def test_missing_is_not_temporal_filtering(fake, missing):
    engine, factory = fake
    factory.missing = missing
    with pytest.raises(IndexIntegrityError, match="不存在"):
        engine.query("Root", graph_depth=1)


@pytest.mark.parametrize("field", ["rev", "at", "boundary", "projections"])
def test_pinned_snapshot_drift_fails_before_rpc(fake, field):
    engine, factory = fake
    factory.drift = {field: dict(rev=Revisions("store", 1, 2, 1, 9), at="2020-01-01T00:00:00Z",
                                 boundary=Boundary(fact=2), projections={})[field]}
    with pytest.raises(ProjectionPending if field == "projections" else RevisionChanged):
        engine.query("Root", graph_depth=1)
    assert not factory.spaces_used


@pytest.mark.parametrize("error", [TimeoutError("超时"), CancelledError(), RevisionChanged(1, 2),
                                   ProjectionPending("未就绪")])
def test_worker_error_propagates(fake, error):
    engine, factory = fake
    factory.anchors = Mock(side_effect=error)
    with pytest.raises(type(error)) as raised:
        engine.query("Root", graph_depth=1)
    assert raised.value is error


def test_pending_after_cache_hit_is_not_a_complete_result(fake):
    engine, factory = fake
    engine.query("Root", graph_depth=1)
    lookup = factory.rerank

    def cached(*args):
        hit = lookup(*args)
        assert hit
        factory.states[0] = replace(factory.states[0], pending=True)
        return hit

    factory.rerank = cached
    with pytest.raises(ProjectionPending):
        engine.query("Root", graph_depth=1)


def test_timeout_does_not_hold_snapshot(fake):
    engine, factory = fake
    entered, release = Event(), Event()
    engine.settings.hybrid_timeout_seconds = .2

    def blocked(texts):
        entered.set()
        assert release.wait(3)
        return embed(texts)

    engine.rag_engine._embedder = blocked
    try:
        with pytest.raises(TimeoutError):
            engine.query("Root")
        assert entered.is_set() and factory.opened == factory.closed == 1
    finally:
        release.set()
