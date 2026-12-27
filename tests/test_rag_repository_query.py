"""Stage 3a：同库双入口与仅允许一个连接的 B0 端口。"""
from contextlib import closing, contextmanager
from dataclasses import replace
from hashlib import sha256
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.documents import plan_query
from core.documents.query_planner import QueryVariant
from core.rag import IndexIntegrityError, RAGEngine, RAGQueryError, loading, repository
from core.rag.vector_repository import LiteVectorIndex
from core.settings import AppConfig
from core.storage import connect_rag, connect_sources
from core.storage.contracts import VECTOR_KEYS
from core.storage.contracts.repository import (
    Boundary, Chunk, Embedding, Group, Hit, Meta, Node, Payload, Pin, ProjectionPending, Read,
    RevisionChanged, Revisions, Scored, Source, Space, SpaceState, StorageError,
)
from core.storage.lite_repository import LiteFactory
from provider.embedding import EmbeddingResult
from provider.rerank_repository import RerankRepository

QUERY = "ＡＢＣ-42？"
SOURCE = Source(source_id="s", original_path="raw.md", library_path="library/s.md",
                relative_path="different.md", path_hash="path", content_hash="hash",
                source_uri="test://s")
PARENT = Chunk(chunk_id="parent", source_id="s", content="整段上下文", granularity="large",
               content_hash="hash")
CHILD = replace(PARENT, chunk_id="child", content="精确片段", granularity="small",
                parent_chunk_id="parent")
VECTORS = {"child": (.81, .1), "sibling": (.72, 0), "a": (.79, -2), "b": (.785, .12),
           "c": (.55, .22), "d": (.47, .32), "e": (.36, .42), "literal": (-1, -1)}
CHUNKS = [PARENT, CHILD, replace(CHILD, chunk_id="sibling", content="同一段"),
          *(replace(PARENT, chunk_id=k, granularity="medium", content=k) for k in "abcde"),
          replace(PARENT, chunk_id="literal", content="设备 abc-42 编号", granularity="medium")]


def config(root, backend="sqlite"):
    return AppConfig(log_dir=str(root / "logs"),
                     storage=dict(backend=backend, pool_size=1, timeout_seconds=30),
                     models=dict(embedding="synthetic", embedding_dimensions=3, rerank="test-rank"),
                     query_planning=dict(candidate_pool_size=5))


def plan(query, *, settings):
    original = plan_query(query, settings=settings)
    return replace(original, variants=original.variants + (
        QueryVariant("扩展词", "synonym", .85), QueryVariant("偏题", "related", .65)))


def embed(texts):
    assert texts[1:] == ["扩展词", "偏题"]
    return EmbeddingResult(vectors=[[1., 0., 0.], [.8, .6, 0.], [0., 0., 1.]], vector_space_id="S")


def rank(query, documents, top_n):
    # a 的原始分略高于 b，但 b 同时命中两路，RRF 应使其反超。
    assert documents.index("b") < documents.index("a")
    assert documents.count(PARENT.content) == 1 and CHILD.content not in documents
    if query == QUERY:
        assert documents[0] == "设备 abc-42 编号"
        scores = [.86 if text == PARENT.content else .04 for text in documents]
    else:
        scores = [.23 - i * .01 for i in range(len(documents))]
    return sorted(enumerate(scores), key=lambda item: -item[1])[:top_n]


def put_graph(graph):
    graph.put_node(Node(node_id="n", keyword="节点", summary="摘要"), create=True)
    graph.put_group(Group(group_id="g", summary="摘要"), ["n"])


def put_rag(tx):
    tx.rag.put_chunks(CHUNKS)
    spaces = [Space(tx.pin.rev.store, table, "S", "synthetic", 3) for table in VECTOR_KEYS]
    points = [Embedding(owner=k, vector=[x, y, 0.]) for k, (x, y) in VECTORS.items()]
    assert len(tx.rag.replace(spaces[0], [], points).added) == len(points)
    for space, owner in zip(spaces[1:], ("n", "g"), strict=True):
        aux = Embedding(owner=owner, vector=[1., 0., 0.], summary="摘要",
                        summary_hash=sha256("摘要".encode()).hexdigest())
        assert tx.rag.replace(space, [], [aux]).added
    return spaces


def populate_lite(factory):
    with factory.write({"sources"}) as tx:
        tx.sources.put(SOURCE)
        factory.publish()
    with factory.write({"graph"}) as tx:
        put_graph(tx.graph)
        factory.publish()
    with factory.write({"rag"}) as tx:
        spaces = put_rag(tx)
        factory.publish()
    return spaces


def outputs(engine):
    prepared = engine.prepare_query(QUERY)
    assert prepared.plan.texts == ["ABC-42?", "扩展词"]
    normal = engine.query(QUERY, top_k=2, prepared_query=prepared)
    strict = engine.query(QUERY, top_k=2, threshold=.8)
    rescue = engine.query("低置信", top_k=2)
    explicit = engine.query("低置信", top_k=2, threshold=.6)
    assert [r["chunk_id"] for r in normal["results"]] == ["child", "literal"]
    child, literal = normal["results"]
    assert child["context"]["content"] == PARENT.content
    assert child["source"]["relative_path"] == SOURCE.library_path
    assert literal["score"] == .75 and strict["results"] == [child]
    assert len(rescue["results"]) == 2 and all(r["low_confidence"] for r in rescue["results"])
    assert explicit["results"] == []
    return normal, strict, rescue, explicit


def lite_reference(root):
    settings = config(root)
    with LiteFactory.open(settings, root) as lite:
        lite.initialize()
        spaces = populate_lite(lite)
        reader = RAGEngine(factory=lite, settings=settings, embedder=embed, reranker=rank)
        with pytest.raises(ProjectionPending):
            reader.query(QUERY)
        worker = LiteVectorIndex(settings, root)
        for space in spaces:
            assert worker.replay_one(monotonic() + 15, space)
        legacy = RAGEngine(root, settings=settings, embedder=embed, reranker=rank)
        expected = outputs(legacy)
        assert outputs(reader) == expected
        return expected


def test_same_lite_dataset_matches_sqlite_field_for_field(tmp_path, monkeypatch):
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    lite_reference(tmp_path)


def test_empty_lite(tmp_path, monkeypatch):
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    settings = config(tmp_path)
    with LiteFactory.open(settings, tmp_path) as lite:
        lite.initialize()
        old = RAGEngine(tmp_path, settings=settings, embedder=embed)
        new = RAGEngine(factory=lite, settings=settings, embedder=embed)
        assert old.query(QUERY) == new.query(QUERY) == {"query": QUERY, "results": []}


def test_lite_integrity_failures_on_same_store(tmp_path, monkeypatch):
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    settings = config(tmp_path)
    with LiteFactory.open(settings, tmp_path) as lite:
        lite.initialize()
        populate_lite(lite)
        # 旧入口在初始化时自行重放；新入口不能修复或改写投影。
        old = RAGEngine(tmp_path, settings=settings, embedder=embed, reranker=rank)
        new = RAGEngine(factory=lite, settings=settings, embedder=embed, reranker=rank)
        assert old.query(QUERY, top_k=2) == new.query(QUERY, top_k=2)

        search = lite.vectors.search

        def ghost(*args):
            hits = search(*args)
            hits[0][0] = replace(hits[0][0], id=999)
            return hits

        with monkeypatch.context() as patch:
            patch.setattr(lite.vectors, "search", ghost)
            patch.setattr(old.index, "search", lambda *a, **kw: [[(999, .8)], []])
            for engine in (old, new):
                with pytest.raises(IndexIntegrityError, match="999"):
                    engine.query(QUERY, top_k=2)

        for parent, pattern in (("missing", "parent_chunk_id"), ("child", "循环")):
            with closing(connect_rag(old.paths)) as db, db:
                db.execute("UPDATE chunks SET parent_chunk_id=? WHERE chunk_id='parent'", (parent,))
            for engine in (old, new):
                with pytest.raises(IndexIntegrityError, match=pattern):
                    engine.query(QUERY, top_k=2)
        with closing(connect_rag(old.paths)) as db, db:
            db.execute("UPDATE chunks SET parent_chunk_id=NULL WHERE chunk_id='parent'")
        with closing(connect_sources(old.paths)) as db, db:
            db.execute("UPDATE sources SET source_id='detached' WHERE source_id='s'")
        for engine in (old, new):
            with pytest.raises(IndexIntegrityError, match="source_id"):
                engine.query(QUERY, top_k=2)
        with closing(connect_rag(old.paths)) as db, db:
            db.execute("UPDATE embeddings SET vector_space_id='other' WHERE chunk_id='literal'")
        with pytest.raises(StorageError, match="混合向量空间"):
            new.query(QUERY, top_k=2)
        with pytest.raises(IndexIntegrityError, match="vector_space_id"):
            old.query(QUERY, top_k=2)


def forbid_legacy(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("Factory 查询不得打开旧 SQLite/FAISS 或文件缓存")

    for name in ("core.rag.engine.initialize_databases", "core.rag.engine.FaissIndexManager",
                 "core.rag.engine.RAGEngine._init_indexes_verified", "core.rag.loading.connect_rag",
                 "core.rag.loading.connect_sources", "core.rag.loading.open_chunk_search",
                 "provider.rerank.get_database_paths", "provider.rerank._get_cached_results",
                 "provider.rerank._put_cached_results"):
        monkeypatch.setattr(name, fail)


class SingleConnection:
    read_only = False

    def __init__(self):
        self.events = []
        self.active = None
        self.space = Space("store", "embeddings", "S", "synthetic", 3)
        self.state = SpaceState(space=self.space, live=2, pending=False, epoch=1, state="ready")
        self.pin = Pin(rev=Revisions("store", 1, 1, 1, 9), at="2026-01-01T00:00:00.000000Z",
                       boundary=Boundary(), projections={"embeddings": 1})
        self.states = [replace(self.state, space=replace(self.space, table="entity_embeddings"),
                               pending=True), self.state]
        self.rows = {"child": CHILD, "parent": PARENT}
        self.source = SOURCE
        self.metas = [Meta(space=self.space, id=i, owner="child", source_id="s", generation=2)
                      for i in (1, 2)]
        self.vectors = self
        self.cache = self
        self.saved = {}
        self.verified = []

    def outside(self, event):
        assert self.active is None, "唯一连接仍在快照内"
        self.events.append(event)

    @contextmanager
    def snapshot(self, expected=None, at=None):
        phase = "spaces" if expected is None else "rows"
        self.outside("open:" + phase)
        if expected is not None:
            assert expected == self.pin.rev and at == self.pin.at
        token = self.active = object()

        def checked(name, method):
            def call(*args, **kwargs):
                assert self.active is token
                assert phase == ("spaces" if name == "spaces" else "rows")
                self.events.append(name)
                return method(*args, **kwargs)
            return call

        rag = SimpleNamespace(
            spaces=checked("spaces", lambda: self.states),
            metadata=checked("metadata", lambda space, ids: self.metas),
            chunks=checked("chunks", lambda ids: [self.rows[i] for i in ids if i in self.rows]),
            lexical=checked("lexical", self.lexical),
        )
        sources = SimpleNamespace(get=checked("source", lambda key: self.source))
        try:
            yield Read(pin=self.pin, graph=None, rag=rag, sources=sources)
        finally:
            self.active = None
            self.events.append("close:" + phase)

    def lexical(self, text, limit, *, embedded):
        assert embedded and limit == 3 and text in ("ABC-42", "扩展词")
        return []

    def search(self, space, queries, limit, filters, pin, deadline):
        self.outside("search")
        assert pin is self.pin and space == self.space and deadline > monotonic()
        assert queries == [[1., 0., 0.], [.8, .6, 0.]] and limit == 5 and filters == {}
        payload = Payload(owner="child", source_id="s", generation=2)
        return [[Scored(id=2, score=.8, payload=payload), Scored(id=1, score=.3, payload=payload)],
                [Scored(id=1, score=.4, payload=payload)]]

    def rerank(self, key, documents):
        self.outside("cache")
        return self.saved.get(key)

    def save_ranks(self, key, documents, ranks):
        self.outside("save")
        self.saved[key] = ranks

    def verify(self, pin, spaces):
        self.outside("verify")
        assert pin is self.pin
        self.verified.append(spaces)


@pytest.fixture
def fake(tmp_path, monkeypatch):
    forbid_legacy(monkeypatch)
    monkeypatch.setattr("core.rag.query.plan_query", plan)
    factory = SingleConnection()

    def embedding(texts):
        factory.outside("embed")
        return embed(texts)

    def reranker(query, documents, top_n):
        factory.outside("rank")
        assert documents == [factory.rows["parent"].content] and top_n == 1
        return [(0, .91)]

    engine = RAGEngine(factory=factory, settings=config(tmp_path, "postgresql"),
                       embedder=embedding, reranker=reranker)
    return factory, engine


def test_snapshot_order_one_connection_prepared_and_cached(fake, tmp_path):
    factory, engine = fake
    assert not any(hasattr(engine, name) for name in ("paths", "index", "entity_index", "community_index"))
    prepared = engine.prepare_query(QUERY)
    assert factory.events == ["embed"]
    with pytest.raises(RAGQueryError):
        engine.query("其他问题", prepared_query=prepared)
    with pytest.raises(RAGQueryError):
        engine.query(QUERY, top_k=0)
    assert factory.events == ["embed"]

    def weights(ids):
        factory.outside("weights")
        assert ids == {"child"}
        return {"child": 1.1}

    first = engine.query(QUERY, prepared_query=prepared, top_k=1, score_multipliers=weights)
    steps = ["open:spaces", "spaces", "close:spaces", "search", "open:rows", "metadata",
             "chunks", "lexical", "lexical", "chunks", "source", "close:rows"]
    assert factory.events == ["embed", *steps, "weights", "cache", "rank", "save", "verify"]
    assert first["results"][0]["score"] == .91
    key = RerankRepository(tmp_path / "unused", "store", "test-rank").key_for(
        QUERY, 1, ["child"], [PARENT.content], 9)
    assert list(factory.saved) == [key]
    factory.events.clear()
    assert engine.query(QUERY, prepared_query=prepared, top_k=1) == first
    assert factory.events == [*steps, "cache", "verify"]
    assert factory.verified == [(factory.space,), (factory.space,)]
    factory.rows["parent"] = replace(PARENT, content="新上下文")
    engine.query(QUERY, prepared_query=prepared, top_k=1)
    factory.pin = replace(factory.pin, rev=replace(factory.pin.rev, vector=10))
    engine.query(QUERY, prepared_query=prepared, top_k=1)
    assert len(factory.saved) == 3


def test_maximum_per_chunk_after_rrf(fake):
    factory, engine = fake
    recall = repository.recall(factory, engine.settings, engine.prepare_query(QUERY), 5)
    candidate, = recall.candidates
    assert candidate.vector_id == 2 and candidate.faiss_score == pytest.approx(.8 + 1 / 61)


def test_lexical_bounds_normalization_and_internal_score(fake):
    _, engine = fake
    prepared = engine.prepare_query(QUERY)
    variants = tuple(QueryVariant(term, "synonym", weight) for term, weight in (
        ("【ＡＢ】", .8), ("ab", .9), ("字", 1.), ("x" * 128, .6), ("y" * 129, .7)))
    terms = loading._lexical_terms(replace(prepared.plan, variants=variants), 5)
    search = Mock(return_value=[Hit(chunk_id="same", content="ab", vector_id=1,
                                    source_id="s", granularity="medium")])
    candidate, = loading._lexical_pool(terms, 5, search)
    assert [call.args[0] for call in search.call_args_list] == ["AB", "x" * 128]
    assert all(call.kwargs == {"limit": 3} for call in search.call_args_list)
    assert candidate.faiss_score == pytest.approx(.908)


def test_empty_space_skips_search_but_still_verifies(fake):
    factory, engine = fake
    factory.states[-1] = replace(factory.state, live=0)
    assert engine.query(QUERY) == {"query": QUERY, "results": []}
    assert factory.events == ["embed", "open:spaces", "spaces", "close:spaces", "verify"]
    assert factory.verified == [(factory.space,)]


def test_projection_switch_before_hydration(fake):
    factory, engine = fake
    search = factory.search

    def switch(*args):
        hits = search(*args)
        factory.pin = replace(factory.pin, projections={"embeddings": 2})
        return hits

    factory.search = switch
    with pytest.raises(ProjectionPending):
        engine.query(QUERY, top_k=1)
    assert "metadata" not in factory.events and factory.active is None


@pytest.mark.parametrize("defect", ["missing", "owner", "source_id", "generation", "summary_hash",
                                    "chunk", "chunk_source", "parent", "cycle", "source"])
def test_integrity_including_lower_ranked_points(fake, defect):
    factory, engine = fake
    if defect == "missing":
        factory.metas.pop(0)
    elif defect in ("owner", "source_id", "generation", "summary_hash"):
        value = 3 if defect == "generation" else "bad"
        factory.metas[0] = replace(factory.metas[0], **{defect: value})
    elif defect == "chunk_source":
        factory.rows["child"] = replace(CHILD, source_id="bad")
    elif defect in ("chunk", "parent"):
        factory.rows.pop("child" if defect == "chunk" else "parent")
    elif defect == "cycle":
        factory.rows["parent"] = replace(PARENT, parent_chunk_id="child")
    else:
        factory.source = None
    with pytest.raises(IndexIntegrityError):
        engine.query(QUERY, top_k=1)
    assert factory.active is None and "rank" not in factory.events


@pytest.mark.parametrize("defect,error", [("pending", ProjectionPending), ("mixed", IndexIntegrityError),
                                          ("space_id", RAGQueryError), ("model", RAGQueryError),
                                          ("dimensions", RAGQueryError), ("store", RAGQueryError)])
def test_space_guards(fake, defect, error):
    factory, engine = fake
    if defect == "mixed":
        factory.states.append(replace(factory.state, space=replace(factory.space, space_id="X")))
    elif defect == "pending":
        factory.states[-1] = replace(factory.state, pending=True)
    else:
        other = replace(factory.space, **{defect: 4 if defect == "dimensions" else "X"})
        factory.states[-1] = replace(factory.state, space=other)
    with pytest.raises(error):
        engine.query(QUERY, top_k=1)
    assert factory.events == ["embed", "open:spaces", "spaces", "close:spaces"]


@pytest.mark.parametrize("operation", ["search", "rerank", "save_ranks", "verify"])
@pytest.mark.parametrize("error", [RevisionChanged(1, 2), ProjectionPending("变更")])
def test_version_errors_propagate_even_on_cache_hit(fake, operation, error):
    factory, engine = fake
    if operation == "verify":
        engine.query(QUERY, top_k=1)
    setattr(factory, operation, Mock(side_effect=error))
    with pytest.raises(type(error)):
        engine.query(QUERY, top_k=1)
    assert factory.events.count("rank") <= 1 and factory.active is None


def test_cache_io_failure_and_no_old_file_cache(fake, monkeypatch):
    factory, engine = fake
    factory.rerank = Mock(side_effect=OSError())
    factory.save_ranks = Mock(side_effect=StorageError())
    engine._reranker = None
    engine.settings.kemo.api_key = "offline"
    post = Mock(return_value={"results": [
        {"rank": 1, "document_id": "child", "relevance_score": .92}]})
    monkeypatch.setattr("provider.rerank.request_json", post)
    result = engine.query(QUERY, top_k=1)
    assert result["results"][0]["score"] == .92
    assert post.call_args.kwargs["payload"]["documents"] == [{"id": "child", "text": PARENT.content}]
    factory.save_ranks.assert_called_once()
