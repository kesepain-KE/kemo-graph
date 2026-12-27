"""Stage 3b：直接辅助查询保留 raw 语义，不在向量 RPC 期间占用快照。"""
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.rag import IndexIntegrityError, RAGEngine, RAGQueryError
from core.rag.vector_repository import LiteVectorIndex
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Assertion, Boundary, Embedding, Group, Meta, Node, NodeLink, Payload, Pin,
    ProjectionPending, Read, RevisionChanged, Revisions, Scored, Space, SpaceState,
)
from core.storage.lite_repository import LiteFactory
from test_rag_repository_query import PARENT, QUERY, SOURCE, config, embed, forbid_legacy, plan

NODES = (Node(node_id="n1", keyword="未来", summary="未来实体"),
         Node(node_id="n2", keyword="现在", summary="当前实体"))
GROUPS = (Group(group_id="g1", summary="未来群组", node_count=2),
          Group(group_id="g2", summary="当前群组", node_count=1))


def put_graph(graph):
    for node in NODES:
        graph.put_node(node, create=True)
    graph.bind([NodeLink(node_id="n1", source_id="s", content_hash=SOURCE.content_hash)], [], "replace")
    graph.record(Assertion(kind="node", subject_id="n1", source_id="s",
                           valid_from="2099-01-01T00:00:00.000000Z"))
    graph.put_group(GROUPS[0], ["n1", "n2"])
    graph.put_group(GROUPS[1], ["n2"])


def put_rag(tx):
    tx.rag.put_chunks([PARENT])
    spaces = [Space(tx.pin.rev.store, table, "S", "synthetic", 3) for table in VECTOR_KEYS]
    assert tx.rag.replace(spaces[0], [], [Embedding(owner=PARENT.chunk_id, vector=[1., 0., 0.])]).added
    for space, rows in zip(spaces[1:], (NODES, GROUPS), strict=True):
        points = [Embedding(owner=getattr(row, VECTOR_KEYS[space.table]), vector=vector,
                            summary=row.summary, summary_hash=sha256(row.summary.encode()).hexdigest())
                  for row, vector in zip(rows, ([1., 0., 0.], [.5, 0., 0.]), strict=True)]
        assert len(tx.rag.replace(space, [], points).added) == 2
    return spaces


def check_current(read):
    assert [n.node_id for n in read.graph.nodes(["n1", "n2"], view="current")] == ["n2"]
    assert [g.group_id for g in read.graph.groups(None, members=None, view="current")] == ["g2"]


def outputs(engine):
    prepared = engine.prepare_query(QUERY)
    entities = engine.search_entities(QUERY, top_k=2, prepared_query=prepared)
    communities = engine.search_communities(QUERY, top_k=2, prepared_query=prepared)
    assert [r["node_id"] for r in entities] == ["n1", "n2"]
    assert [r["group_id"] for r in communities] == ["g1", "g2"]
    assert list(entities[0]) == ["node_id", "keyword", "summary", "source", "score"]
    assert list(communities[0]) == ["group_id", "summary", "node_count", "source", "score"]
    assert engine.search_entities(QUERY, top_k=1) == entities[:1]
    assert engine.search_communities(QUERY, top_k=1) == communities[:1]
    return entities, communities


def lite_reference(root):
    settings = config(root)
    with LiteFactory.open(settings, root) as factory:
        factory.initialize()
        with factory.write({"sources"}) as tx:
            tx.sources.put(SOURCE)
            factory.publish()
        with factory.write({"graph"}) as tx:
            put_graph(tx.graph)
            factory.publish()
        with factory.write({"rag"}) as tx:
            spaces = put_rag(tx)
            factory.publish()
        reader = RAGEngine(settings=settings, factory=factory, embedder=embed)
        for search in (reader.search_entities, reader.search_communities):
            with pytest.raises(ProjectionPending):
                search(QUERY)
        worker = LiteVectorIndex(settings, root)
        for space in spaces:
            assert worker.replay_one(monotonic() + 15, space)
        with factory.snapshot() as read:
            check_current(read)
        expected = outputs(RAGEngine(root, settings=settings, embedder=embed))
        assert outputs(reader) == expected
        return expected


def test_same_lite_dataset_includes_future_node_and_group(tmp_path, monkeypatch):
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    lite_reference(tmp_path)


def forbid_local(monkeypatch):
    forbid_legacy(monkeypatch)
    for name in ("engine.RAGAuxiliary", "auxiliary.connect_graph", "auxiliary.connect_rag",
                 "auxiliary.FaissIndexManager"):
        monkeypatch.setattr("core.rag." + name, Mock(side_effect=AssertionError(name)))


class SingleConnection:
    def __init__(self, kind):
        self.events = []
        self.active = None
        self.vectors = self
        self.space = Space("store", kind + "_embeddings", "S", "synthetic", 3)
        self.pin = Pin(rev=Revisions("store", 1, 1, 1, 9), at="2026-01-01T00:00:00.000000Z",
                       boundary=Boundary(), projections={self.space.table: 1})
        self.rows_pin = self.pin
        state = SpaceState(space=self.space, live=2, pending=False, epoch=1, state="ready")
        self.states = [replace(state, space=replace(self.space, table="embeddings"), pending=True), state]
        self.rows = list(NODES if kind == "entity" else GROUPS)
        self.metas = [Meta(space=self.space, id=i, owner=getattr(row, VECTOR_KEYS[self.space.table]),
                           generation=i, summary_hash=sha256(row.summary.encode()).hexdigest())
                      for i, row in enumerate(self.rows, 1)]
        first, second = [Scored(id=m.id, score=score, payload=Payload(owner=m.owner, generation=m.generation))
                         for m, score in zip(self.metas, (.8, .795), strict=True)]
        self.hits = [[first, second], [replace(second, score=.9)]]
        self.limits = []
        self.verified = []

    def outside(self, event):
        assert self.active is None, "唯一连接仍在快照内"
        self.events.append(event)

    @contextmanager
    def snapshot(self, expected=None, at=None):
        phase = "A" if expected is None else "B"
        self.outside("open:" + phase)
        if phase == "B":
            assert expected == self.pin.rev and at == self.pin.at
        token = self.active = object()

        def check(name):
            assert self.active is token and phase == ("A" if name == "spaces" else "B")
            self.events.append(name)

        def spaces():
            check("spaces")
            return self.states

        def metadata(space, ids):
            check("metadata")
            assert space == self.space and list(ids) == [1, 2]
            return self.metas

        def nodes(ids, *, view):
            check("nodes")
            assert list(ids) == ["n1", "n2"] and view == "raw"
            return self.rows

        def groups(ids, *, members, view):
            check("groups")
            assert list(ids) == ["g1", "g2"] and members is None and view == "raw"
            yield from self.rows

        try:
            yield Read(pin=self.pin if phase == "A" else self.rows_pin, sources=None,
                       rag=SimpleNamespace(spaces=spaces, metadata=metadata),
                       graph=SimpleNamespace(nodes=nodes, groups=groups))
        finally:
            self.active = None
            self.events.append("close:" + phase)

    def search(self, space, queries, limit, filters, pin, deadline):
        self.outside("search")
        assert space == self.space and pin is self.pin and filters == {} and deadline > monotonic()
        assert queries == [[1., 0., 0.], [.8, .6, 0.]][:len(queries)]
        self.limits.append(limit)
        return [group[:limit] for group in self.hits[:len(queries)]]

    def verify(self, pin, spaces=()):
        self.outside("verify")
        assert pin is self.pin
        self.verified.append(spaces)


@pytest.fixture(params=["entity", "community"])
def fake(request, tmp_path, monkeypatch):
    forbid_local(monkeypatch)
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    factory = SingleConnection(request.param)

    def embedding(texts):
        factory.outside("embed")
        return embed(texts)

    engine = RAGEngine(factory=factory, settings=config(tmp_path, "postgresql"), embedder=embedding)
    assert not any(hasattr(engine, name) for name in (
        "paths", "index", "entity_index", "community_index", "auxiliary"))
    search = engine.search_entities if request.param == "entity" else engine.search_communities
    return factory, engine, search


def test_single_connection_rrf_prepared_and_limits(fake):
    factory, engine, search = fake
    entity = factory.space.table == "entity_embeddings"
    steps = ["open:A", "spaces", "close:A", "search", "open:B", "metadata",
             "nodes" if entity else "groups", "close:B", "verify"]
    result = search(QUERY, top_k=1)
    assert factory.events == ["embed", *steps]
    # 第二名在扩展查询中再次命中，RRF 反超；只返回第一名。
    winner = (dict(node_id="n2", keyword="现在", summary="当前实体", source="entity") if entity else
              dict(group_id="g2", summary="当前群组", node_count=1, source="community"))
    winner["score"] = pytest.approx((.795 + 1 / 62 + .85 / 61) * (.8 if entity else .6))
    assert result == [winner]

    prepared = engine.prepare_query(QUERY)
    factory.events.clear()
    assert search(QUERY, top_k=3, prepared_query=prepared)[:1] == result
    single = replace(prepared, plan=replace(prepared.plan, variants=prepared.plan.variants[:1]),
                     embedding=replace(prepared.embedding, vectors=prepared.embedding.vectors[:1]))
    assert search(QUERY, top_k=2, prepared_query=single)[0]["summary"] == factory.rows[0].summary
    assert factory.events == steps * 2
    assert factory.limits == [5, 6, 2]
    assert factory.verified == [(factory.space,)] * 3


def test_validation_before_snapshot(fake):
    factory, engine, search = fake
    prepared = engine.prepare_query(QUERY)
    for query, top_k, invalid in (("", 1, None), (QUERY, False, None), (QUERY, 0, None),
                                  ("另一个问题", 1, prepared), (QUERY, 1, False),
                                  (QUERY, 1, replace(prepared, embedding=replace(prepared.embedding, vectors=[])))):
        with pytest.raises(RAGQueryError):
            search(query, top_k=top_k, prepared_query=invalid)
    assert factory.events == ["embed"]


@pytest.mark.parametrize("missing", [True, False])
def test_empty_space_still_verifies(fake, missing):
    factory, _, search = fake
    if missing:
        factory.states.pop()
    else:
        factory.states[-1] = replace(factory.states[-1], live=0)
    assert search(QUERY) == []
    assert factory.events == ["embed", "open:A", "spaces", "close:A", "verify"]
    assert factory.verified == [()]


@pytest.mark.parametrize("defect,error", [
    ("pending", ProjectionPending), ("blocked", ProjectionPending), ("mixed", IndexIntegrityError),
    ("model", RAGQueryError), ("dimensions", RAGQueryError), ("space_id", RAGQueryError),
    ("store", RAGQueryError), ("vector", RAGQueryError),
])
def test_space_guards(fake, defect, error):
    factory, engine, search = fake
    state = factory.states[-1]
    prepared = engine.prepare_query(QUERY)
    if defect == "mixed":
        factory.states.append(replace(state, space=replace(state.space, space_id="other")))
    elif defect == "pending":
        factory.states[-1] = replace(state, pending=True)
    elif defect == "blocked":
        factory.states[-1] = replace(state, state="blocked")
    elif defect == "vector":
        prepared.embedding.vectors[1] = [1., 0.]
    else:
        other = replace(state.space, **{defect: 4 if defect == "dimensions" else "other"})
        factory.states[-1] = replace(state, space=other)
    with pytest.raises(error):
        search(QUERY, prepared_query=prepared)
    assert factory.events == ["embed", "open:A", "spaces", "close:A"]


@pytest.mark.parametrize("defect", [
    "missing", "duplicate", "extra", "space", "owner", "generation", "source_id",
    "both_sources", "second_payload", "no_hash", "empty_hash", "stale", "object",
])
def test_checks_all_hits_before_top_k(fake, defect):
    factory, _, search = fake
    meta = factory.metas[0]  # RRF 后落在 top_k 之外
    if defect == "missing":
        factory.metas.pop(0)
    elif defect in ("duplicate", "extra"):
        factory.metas.append(meta if defect == "duplicate" else replace(meta, id=99))
    elif defect == "object":
        factory.rows.pop(0)
    elif defect == "stale":
        factory.rows[0] = replace(factory.rows[0], summary=factory.rows[0].summary + " ")
    elif defect == "second_payload":
        hit = factory.hits[1][0]
        factory.hits[1][0] = replace(hit, payload=replace(hit.payload, generation=77))
    elif defect == "both_sources":
        hit = factory.hits[0][0]
        factory.hits[0][0] = replace(hit, payload=replace(hit.payload, source_id="s"))
        factory.metas[0] = replace(meta, source_id="s")
    else:
        changes = {"space": dict(space=replace(meta.space, space_id="X")), "owner": dict(owner="X"),
                   "generation": dict(generation=99), "source_id": dict(source_id="s"),
                   "no_hash": dict(summary_hash=None), "empty_hash": dict(summary_hash="")}
        factory.metas[0] = replace(meta, **changes[defect])
    with pytest.raises(IndexIntegrityError):
        search(QUERY, top_k=1)
    assert factory.active is None and factory.events[-1] == "close:B"


@pytest.mark.parametrize("error", [ProjectionPending, RevisionChanged])
def test_pin_change_prevents_hydration(fake, error):
    factory, _, search = fake
    factory.rows_pin = (replace(factory.pin, projections={}) if error is ProjectionPending else
                        replace(factory.pin, rev=replace(factory.pin.rev, vector=10)))
    with pytest.raises(error):
        search(QUERY)
    assert factory.active is None and "metadata" not in factory.events


@pytest.mark.parametrize("operation,error", [("search", ProjectionPending("pending")),
                                              ("verify", RevisionChanged(1, 2))])
def test_errors_propagate(fake, operation, error):
    factory, _, search = fake
    setattr(factory, operation, Mock(side_effect=error))
    with pytest.raises(type(error)) as raised:
        search(QUERY)
    assert raised.value is error and factory.active is None
