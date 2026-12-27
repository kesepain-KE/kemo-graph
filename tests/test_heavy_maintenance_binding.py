from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

from provider.embedding import EmbeddingResult
from core.maintenance import heavy_binding as binding
from core.settings import AppConfig
from core.storage.contracts.repository import Group, Node, RevisionChanged, Revisions, StorageError
from core.storage.heavy_repository.factory import HeavyFactory
from core.storage.heavy_repository.maintenance import HeavyMaintenancePort


REV = Revisions("store", 1, 2, 3, 4)


class Budget:
    deadline = 10**9

    def __init__(self):
        self.checks = 0

    def check(self):
        self.checks += 1


class FakeRead:
    def __init__(self, nodes=(), groups=(), owners=()):
        self.graph = NS(nodes=lambda ids, view: tuple(nodes), groups=lambda ids, members, view: iter(groups))
        self.rag = NS(owners=lambda table, ids: tuple(owners))


class FakeWrite:
    def __init__(self, calls):
        self.calls = calls
        self.rag = NS(replace=lambda space, remove, rows: calls.append(("replace", space, tuple(rows))))
        self.graph = NS(put_node=lambda node, expected_summary=None: calls.append(
            ("put_node", node, expected_summary)))


def heavy_factory(tmp_path, *, nodes=(), groups=(), owners=()):
    settings = AppConfig(storage={"backend": "postgresql"}, models={"embedding_dimensions": 2})
    factory = HeavyFactory.__new__(HeavyFactory)
    factory._closed = False
    factory._files = NS(_root=tmp_path / "external")
    factory._context = NS(settings=settings)
    factory._maintenance = NS()
    factory._read = FakeRead(nodes, groups, owners)
    factory._calls = []
    factory._revisions = replace(REV)

    @contextmanager
    def snapshot(expected=None, deadline=None):
        if expected != factory._revisions:
            raise RevisionChanged(expected, factory._revisions)
        yield factory._read

    @contextmanager
    def write(domains, expected=None, deadline=None):
        assert expected == REV
        factory._calls.append(("domains", domains))
        yield FakeWrite(factory._calls)

    factory.snapshot = snapshot
    factory.write = write
    factory.publish = lambda: factory._calls.append(("publish",))
    factory.revisions = lambda: factory._revisions

    def bind(**kwargs):
        factory._maintenance._ingest = kwargs["ingest"]
        factory._maintenance._refresh_page = kwargs["refresh_page"]
        factory._maintenance._organize = kwargs["organize"]
        factory._maintenance._summarize = kwargs["summarize"]

    factory._maintenance.bind = bind
    return factory


def test_bind_once_read_only_and_non_heavy(tmp_path):
    port = object.__new__(HeavyMaintenancePort)
    port._read_only = False
    port._ingest = port._refresh_page = port._organize = port._summarize = None
    port.bind(ingest=lambda *_: None, refresh_page=lambda *_: None,
              organize=lambda *_: None, summarize=lambda *_: None)
    with pytest.raises(StorageError, match="已绑定"):
        port.bind(ingest=lambda *_: None)

    readonly = object.__new__(HeavyMaintenancePort)
    readonly._read_only = True
    readonly._ingest = readonly._refresh_page = readonly._organize = readonly._summarize = None
    with pytest.raises(StorageError, match="只读"):
        readonly.bind(ingest=lambda *_: None)
    with pytest.raises(StorageError, match="HeavyFactory"):
        binding.bind_heavy(object())


def test_refresh_sources_and_entity_dirty_rows(tmp_path, monkeypatch):
    node = Node(node_id="n1", keyword="N", summary="摘要", has_entity_embedding=0)
    blank = Node(node_id="n2", keyword="B", summary=" ", has_entity_embedding=0)
    factory = heavy_factory(tmp_path, nodes=(node, blank))
    binding.bind_heavy(factory)
    budget = Budget()
    assert factory._maintenance._refresh_page("sources", ("s",), REV, budget) == REV
    monkeypatch.setattr(binding, "embed", lambda texts, **kwargs: EmbeddingResult([[1.0, 2.0]], "space-a"))
    updated = factory._maintenance._refresh_page("entity_embeddings", ("n1", "n2"), REV, budget)
    assert updated == REV
    assert ("domains", frozenset({"graph", "rag"})) in factory._calls
    assert any(call[0] == "replace" and call[2][0].owner == "n1" for call in factory._calls)
    assert any(call[0] == "put_node" and call[1].has_entity_embedding == 1 for call in factory._calls)


def test_refresh_community_and_graph_fences(tmp_path, monkeypatch):
    group = Group(group_id="g1", summary="群摘要")
    factory = heavy_factory(tmp_path, groups=(group,))
    binding.bind_heavy(factory)
    monkeypatch.setattr(binding, "embed", lambda texts, **kwargs: EmbeddingResult([[1.0, 2.0]], "space-a"))
    binding_port = factory._maintenance
    binding_port._refresh_page("community_embeddings", ("g1",), REV, Budget())
    assert ("domains", frozenset({"rag"})) in factory._calls
    before = factory._calls.copy()
    for kind in ("organize", "groups"):
        assert binding_port._refresh_page(kind, ("x",), REV, Budget()) is REV
        with pytest.raises(RevisionChanged):
            binding_port._refresh_page(kind, ("x",), replace(REV, graph=99), Budget())
    assert factory._calls == before


@pytest.mark.parametrize("name", ["organize", "summarize"])
def test_task_binding_checks(name):
    port = object.__new__(HeavyMaintenancePort)
    port._read_only = True
    with pytest.raises(StorageError, match="只读"):
        port.bind(**{name: lambda *_: None})
    port._read_only = False
    with pytest.raises(TypeError, match=name):
        port.bind(**{name: False})
    port.bind(**{name: lambda *_: None})
    with pytest.raises(StorageError, match="已绑定"):
        port.bind(refresh_page=lambda *_: None)


def test_bound_callbacks_forward_mode_and_cancel(tmp_path, monkeypatch):
    from threading import Event

    factory = heavy_factory(tmp_path)
    cancel = Event()
    binding.bind_heavy(factory, cancel=cancel)
    seen = []
    monkeypatch.setattr(binding, "_organize", lambda *a, **kw: seen.append(kw))
    monkeypatch.setattr(binding, "_summarize_groups", lambda *a, **kw: seen.append(kw))
    budget = Budget()
    budget.use_llm = False
    port = factory.maintenance
    port._organize(factory._context, REV, budget)
    port._summarize(factory._context, REV, budget)
    assert seen == [dict(use_llm=False, cancel=cancel), dict(refresh_page=port._refresh_page, cancel=cancel)]
    cancel.set()
    for task in (port._organize, port._summarize):
        with pytest.raises(binding.Cancelled):
            task(factory._context, REV, budget)
    assert len(seen) == 2


def test_ingest_guarded_embedder_and_report(tmp_path, monkeypatch):
    factory = heavy_factory(tmp_path)
    binding.bind_heavy(factory)
    seen = {}

    class FakeIngestor:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def ingest(self, **kwargs):
            seen["ingest"] = kwargs
            return {"processed": 3, "failed": 0}

    monkeypatch.setattr(binding, "Ingestor", FakeIngestor)
    monkeypatch.setattr(binding, "embed", lambda texts, **kwargs: EmbeddingResult([[1.0, 2.0]], "space-a"))
    result = factory._maintenance._ingest(factory._context, None, Budget())
    assert result.ok and result.counts.values == {"processed": 3}
    assert seen["external_dir"] == factory.files._root
    assert seen["ingest"] == {"mode": "both", "retry_failed": True}
    assert seen["embedder"](["x"]).vector_space_id == "space-a"

    class FailedIngestor(FakeIngestor):
        def ingest(self, **kwargs):
            return {"processed": 1, "failed": 1, "details": [{"path": "x", "graph": "failed"}]}

    monkeypatch.setattr(binding, "Ingestor", FailedIngestor)
    with pytest.raises(binding.RebuildError, match="1 个失败项"):
        factory._maintenance._ingest(factory._context, None, Budget())
