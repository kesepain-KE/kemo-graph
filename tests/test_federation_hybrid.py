import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event, Lock, current_thread
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.retrieval import HybridEngine, execution, hybrid
from core.service import federation
from core.settings import AppConfig
from core.storage import connect_rag, initialize_databases


@pytest.fixture
def stores(tmp_path, monkeypatch):
    def manifest(root, **kwargs):
        return SimpleNamespace(store_id=root.name, root_path=str(root), scope="knowledge.shared", owner_id=None)

    monkeypatch.setattr(federation, "load_store_manifest", manifest)
    monkeypatch.setattr(federation, "create_store_service", lambda root, **kwargs: root.name)
    return [tmp_path / name for name in ("alpha", "beta", "gamma", "memory-important")]


def test_federation_rrf_keeps_provenance_and_stable_ties(stores, monkeypatch):
    def query(name, *args, **kwargs):
        score = 9999 if name == "beta" else 0.001
        if name == "alpha":
            sleep(0.02)
        return {"results": [
            {"chunk_id": "local", "content": name, "score": score},
            {"chunk_id": "shared", "content": "same", "score": score / 2},
        ]}

    monkeypatch.setattr(federation, "_query_store", query)
    settings = AppConfig(query_planning={"rrf_k": 10})
    for roots in (stores[:2], stores[1::-1]):
        result = federation.federated_query(roots, "question", settings=settings, mode="rag")
        merged = result["merged_results"]
        assert [item["content"] for item in merged] == ["same", "alpha", "beta"]
        assert merged[0]["federated_score"] == pytest.approx(2 / 12)
        assert merged[1]["federated_score"] == pytest.approx(1 / 11)
        assert [row["store_id"] for row in merged[0]["store_ranks"]] == ["alpha", "beta"]


def test_federation_routes_before_opening_and_reports_skips(stores, monkeypatch):
    query = Mock(return_value={"results": []})
    monkeypatch.setattr(federation, "_query_store", query)
    for text, expected in [
        ("上次聊的是什么", ["memory-important"]),
        ("search gamma", ["gamma"]),
        ("q", ["alpha", "beta", "gamma"]),
        ("所有知识库", [path.name for path in stores]),
    ]:
        query.reset_mock()
        settings = AppConfig(federation={"route_limit": 3})
        result = federation.federated_query(stores, text, settings=settings, mode="rag")
        assert [row["store"]["store_id"] for row in result["stores"]] == expected
        assert query.call_count == len(expected)
        assert len(result["stores_skipped"]) == len(stores) - len(expected)
        assert not result["stores_failed"]


@pytest.mark.parametrize("provider, embedding, peak", [(3, 2, 2), (1, 3, 1)])
def test_federation_shares_quotas_across_requests(stores, monkeypatch, provider, embedding, peak):
    active = high = 0
    lock = Lock()

    def query(*args, **kwargs):
        nonlocal active, high
        with lock:
            active += 1
            high = max(high, active)
        sleep(0.04)
        with lock:
            active -= 1
        return {"results": []}

    monkeypatch.setattr(federation, "_query_store", query)
    settings = AppConfig(federation={
        "provider_concurrency": provider, "embedding_concurrency": embedding, "max_workers": 1,
        "route_limit": 3,
    })
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(federation.federated_query, stores, "q", mode="rag", settings=settings)
                for _ in range(2)]
        assert all(job.result()["stores_succeeded"] == 3 for job in jobs)
    assert active == 0 and high == peak


def test_federation_deadline_partial_and_failure_classification(stores, monkeypatch):
    release, finished = Event(), Event()

    def query(name, *args, **kwargs):
        if name == "alpha":
            release.wait(3)
            finished.set()
        if name == "gamma":
            raise ValueError("bad index")
        return {"results": [{"chunk_id": name, "score": 0.4}]}

    monkeypatch.setattr(federation, "_query_store", query)
    settings = AppConfig(federation={"store_timeout_seconds": 0.2})
    start = monotonic()
    try:
        result = federation.federated_query(stores[:3], "q", settings=settings, mode="rag")
        assert monotonic() - start < 1.5 and not finished.is_set()
        assert result["stores_succeeded"] == 1 and result["partial"]
        assert [item["error_type"] for item in result["stores_failed"]] == ["TimeoutError", "ValueError"]
        assert result["merged_results"][0]["chunk_id"] == "beta"
    finally:
        release.set()
        assert finished.wait(1)


@pytest.mark.parametrize("stage", ["graph", "rag", "timeout"])
def test_hybrid_does_not_cache_incomplete_success(tmp_path, stage):
    graph, rag = Mock(), Mock()
    graph.paths.data_dir = rag.paths.data_dir = tmp_path
    graph.query.return_value = {"hit_nodes": [], "expanded_nodes": []}
    rag.query.return_value = {"results": []}
    rag.search_entities.return_value = rag.search_communities.return_value = []
    release = Event()
    if stage == "graph":
        graph.query.side_effect = ValueError("graph")
    elif stage == "rag":
        rag.query.side_effect = ValueError("rag")
    else:
        graph.query.side_effect = lambda *args, **kwargs: release.wait(3)
    engine = HybridEngine(
        settings=AppConfig(hybrid_timeout_seconds=0.2), graph_engine=graph, rag_engine=rag,
    )
    start = monotonic()
    try:
        with pytest.raises(TimeoutError if stage == "timeout" else ValueError):
            engine.query("q")
        assert monotonic() - start < 1.5
    finally:
        release.set()


def test_federation_all_failed_including_invalid_score(stores, monkeypatch):
    def query(name, *args, **kwargs):
        if name == "alpha":
            raise OSError("unavailable")
        return {"results": [{"score": "bad"}]}

    monkeypatch.setattr(federation, "_query_store", query)
    result = federation.federated_query(stores[:2], "q", mode="rag", settings=AppConfig())
    assert result["stores_succeeded"] == 0 and not result["merged_results"]
    assert [item["error_type"] for item in result["stores_failed"]] == ["OSError", "ValueError"]


def test_hybrid_graph_overlaps_candidate_recall(tmp_path):
    graph, rag = Mock(), Mock()
    rag.search_entities.return_value = rag.search_communities.return_value = []
    graph.paths.data_dir = rag.paths.data_dir = tmp_path
    started = Event()

    def graph_query(*args, **kwargs):
        assert started.wait(1), "不应等待图查询完成才召回候选"
        return {"hit_nodes": [], "expanded_nodes": []}

    def rag_query(*args, **kwargs):
        started.set()
        assert kwargs["score_multipliers"]({"candidate"}) == {}
        return {"results": []}

    graph.query.side_effect = graph_query
    rag.query.side_effect = rag_query
    engine = HybridEngine(settings=AppConfig(), graph_engine=graph, rag_engine=rag)
    assert engine.query("q")["rag"] == {"results": []}

def test_anchor_intersection_is_chunk_driven_across_parameter_batches(tmp_path, monkeypatch):
    settings = AppConfig()
    paths = initialize_databases(tmp_path, settings)
    graph, rag = Mock(), Mock()
    graph.paths = rag.paths = paths
    engine = HybridEngine(settings=settings, graph_engine=graph, rag_engine=rag)
    with closing(connect_rag(paths)) as db, db:
        db.executemany(
            "INSERT INTO chunks(chunk_id,source_id,chunk_index,content) VALUES (?, 's', ?, 'x')",
            [(str(i), i) for i in range(2000)],
        )
        db.executemany(
            """INSERT INTO chunk_nodes(chunk_id,node_id,evidence_type,weight,char_start,char_end,evidence_text)
               VALUES (?, 'hub','direct',1.0,0,1,'x')""",
            [(str(i),) for i in range(2000)],
        )
    statements = []

    def observed(paths):
        db = connect_rag(paths)
        if hasattr(db, "setlimit"):
            db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 400)
        db.set_trace_callback(lambda sql: statements.append(sql) if "WITH candidates" in sql else None)
        return db

    monkeypatch.setattr("core.retrieval.hybrid.connect_rag", observed)
    candidates = {str(i) for i in range(401)} | {"absent"}
    nodes = {"hub"} | {str(i) for i in range(401)}
    assert engine._candidate_anchors(candidates, nodes) == dict.fromkeys(candidates - {"absent"}, 1.0)
    assert len(statements) == 9
    with closing(connect_rag(paths)) as db:
        for stmt in statements:
            plan = " ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + stmt))
            assert "SEARCH cn" in plan and "chunk_id=?" in plan
            assert "SCAN cn" not in plan
            assert "SEARCH peer" in plan and "section_id=?" in plan
            assert "SCAN peer" not in plan


@pytest.mark.parametrize("text", ["question", "search gamma", "上次说过的记忆"])
def test_default_route_keeps_all_requested_roots(stores, monkeypatch, text):
    query = Mock(return_value={"results": []})
    monkeypatch.setattr(federation, "_query_store", query)
    settings = AppConfig()
    result = federation.federated_query(stores, text, settings=settings, mode="rag")
    assert settings.federation.route_limit is None
    assert result["stores_skipped"] == [] and result["stores_succeeded"] == len(stores)
    assert [entry["store"]["store_id"] for entry in result["stores"]] == [s.name for s in stores]
    assert query.call_count == len(stores)


def test_single_success_preserves_local_order_duplicates_and_scores(stores, monkeypatch):
    values = [
        {"chunk_id": "x", "content": "A", "score": 0.2},
        {"chunk_id": "y", "content": "B", "score": 0.99},
        {"chunk_id": "x", "content": "A", "score": 0.3},
    ]

    def query(name, *args, **kwargs):
        if name == "beta":
            raise OSError("offline")
        return {"results": values}

    monkeypatch.setattr(federation, "_query_store", query)
    for count in (1, 2):
        result = federation.federated_query(stores[:count], "q", settings=AppConfig(), mode="rag")
        assert result["stores_succeeded"] == 1
        merged = result["merged_results"]
        assert [item["chunk_id"] for item in merged] == ["x", "y", "x"]
        assert [item["federated_score"] for item in merged] == [0.2, 0.99, 0.3]
        assert result["stores"][0]["result"]["results"] == values


def wait_for_release(settings):
    provider = settings.kemo.base_url
    with execution._QUOTA:
        assert execution._QUOTA.wait_for(
            lambda: (provider,) not in execution._IN_USE
            and (provider, settings.models.embedding) not in execution._IN_USE,
            timeout=3,
        )


@pytest.mark.parametrize("layer", ["hybrid", "store"])
def test_timeout_storm_is_bounded_and_refuses_extra_work(layer, stores, monkeypatch):
    pool = execution.BoundedExecutor(2, f"test-{layer}")
    release = Event()
    threads = []

    def block(*args, **kwargs):
        threads.append(current_thread().ident)
        assert release.wait(6)

    settings = AppConfig(
        kemo={"base_url": f"test://bounded-{layer}"}, hybrid_timeout_seconds=0.12,
        federation={"store_timeout_seconds": 0.12, "provider_concurrency": 8, "embedding_concurrency": 8},
    )
    if layer == "hybrid":
        monkeypatch.setattr(hybrid, "HYBRID_POOL", pool)
        graph, rag = Mock(), Mock()
        graph.paths.data_dir = rag.paths.data_dir = stores[0]
        rag.prepare_query.side_effect = block
        engine = HybridEngine(settings=settings, graph_engine=graph, rag_engine=rag)

        def run(expected):
            with pytest.raises(expected):
                engine.query("q")
    else:
        monkeypatch.setattr(federation, "STORE_POOL", pool)
        monkeypatch.setattr(federation, "_query_store", block)

        def run(expected):
            result = federation.federated_query(stores[:1], "q", settings=settings, mode="rag")
            assert result["stores_succeeded"] == 0
            assert result["stores_failed"][0]["error_type"] == expected.__name__

    try:
        run(TimeoutError)
        run(TimeoutError)
        assert len(set(threads)) == 2
        for _ in range(24):
            run(execution.RetrievalBusyError)
        assert len(threads) == 2
        with execution._QUOTA:
            assert len(execution._IN_USE[(settings.kemo.base_url,)]) == 2
            assert len(execution._IN_USE[(settings.kemo.base_url, settings.models.embedding)]) == 2
    finally:
        release.set()
        pool._pool.shutdown(wait=True)
        wait_for_release(settings)


@pytest.mark.parametrize("stage", ["prepare", "rerank", "store"])
def test_provider_lease_survives_nested_timeout_until_worker_exit(stores, monkeypatch, stage):
    settings = AppConfig(
        kemo={"base_url": f"test://nested-{stage}"}, hybrid_timeout_seconds=0.15,
        federation={"store_timeout_seconds": 0.25, "provider_concurrency": 1, "embedding_concurrency": 1},
    )
    graph, rag = Mock(), Mock()
    graph.paths.data_dir = rag.paths.data_dir = stores[0]
    graph.query.return_value = {"hit_nodes": [], "expanded_nodes": []}
    rag.query.return_value = {"results": []}
    rag.search_entities.return_value = rag.search_communities.return_value = []
    entered, release = Event(), Event()

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return {"results": []}

    if stage == "prepare":
        rag.prepare_query.side_effect = block
    elif stage == "rerank":
        rag.query.side_effect = block
    engine = HybridEngine(settings=settings, graph_engine=graph, rag_engine=rag)
    query = Mock(side_effect=block if stage == "store" else lambda *a, **kw: engine.query("q"))
    monkeypatch.setattr(federation, "_query_store", query)

    def request():
        return federation.federated_query(stores[:1], "q", settings=settings, mode="hybrid")

    try:
        assert request()["stores_failed"][0]["error_type"] == "TimeoutError"
        assert entered.is_set()
        with execution._QUOTA:
            assert len(execution._IN_USE[(settings.kemo.base_url,)]) == 1
            assert len(execution._IN_USE[(settings.kemo.base_url, settings.models.embedding)]) == 1
        for _ in range(6):
            assert request()["stores_failed"][0]["error_type"] == "RetrievalBusyError"
        assert query.call_count == 1
    finally:
        release.set()
        wait_for_release(settings)
    monkeypatch.setattr(federation, "_query_store", lambda *a, **kw: {"rag": {"results": []}})
    assert request()["stores_succeeded"] == 1



def test_store_waiting_for_quota_also_counts_toward_pool_limit(stores, monkeypatch):
    pool = execution.BoundedExecutor(2, "test-quota-wait")
    monkeypatch.setattr(federation, "STORE_POOL", pool)
    settings = AppConfig(
        kemo={"base_url": "test://quota-wait"},
        federation={"provider_concurrency": 1, "store_timeout_seconds": 4},
    )
    first, second, release = Event(), Event(), Event()
    original = federation._run_store

    def observed(root, *args, **kwargs):
        if root == stores[1]:
            second.set()
        return original(root, *args, **kwargs)

    def run(name, *args, **kwargs):
        if name == "alpha":
            first.set()
            assert release.wait(5)
        return {"results": []}

    def request(root):
        return federation.federated_query([root], "q", settings=settings, mode="rag")

    monkeypatch.setattr(federation, "_run_store", observed)
    monkeypatch.setattr(federation, "_query_store", run)
    try:
        with ThreadPoolExecutor(max_workers=2) as callers:
            try:
                active = callers.submit(request, stores[0])
                assert first.wait(2)
                waiting = callers.submit(request, stores[1])
                assert second.wait(2)
                for _ in range(12):
                    error = request(stores[2])["stores_failed"][0]
                    assert error["error_type"] == "RetrievalBusyError"
                    assert "执行器" in error["message"]
                assert not waiting.done()
            finally:
                release.set()
            assert active.result()["stores_succeeded"] == 1
            assert waiting.result()["stores_succeeded"] == 1
    finally:
        pool._pool.shutdown(wait=True)
        wait_for_release(settings)


def test_temporal_filter_timeout_keeps_child_lease(tmp_path, monkeypatch):
    settings = AppConfig(
        kemo={"base_url": "test://temporal-filter"}, hybrid_timeout_seconds=0.25,
        federation={"provider_concurrency": 1, "embedding_concurrency": 1},
    )
    graph, rag = Mock(), Mock()
    graph.paths.data_dir = rag.paths.data_dir = tmp_path
    graph.query.return_value = {"hit_nodes": [], "expanded_nodes": []}
    rag.query.return_value = {"results": []}
    rag.search_entities.return_value = [{"node_id": "n"}]
    rag.search_communities.return_value = []
    entered, release = Event(), Event()

    def blocked(paths, entities, communities):
        if entities:
            entered.set()
            assert release.wait(5)
        return entities, communities

    monkeypatch.setattr(hybrid, "filter_candidates", blocked)
    engine = HybridEngine(settings=settings, graph_engine=graph, rag_engine=rag)
    try:
        with pytest.raises(TimeoutError, match="entities"):
            engine.query("q")
        assert entered.is_set()
        with execution._QUOTA:
            assert len(execution._IN_USE[(settings.kemo.base_url,)]) == 1
            assert len(execution._IN_USE[(settings.kemo.base_url, settings.models.embedding)]) == 1
    finally:
        release.set()
        wait_for_release(settings)
