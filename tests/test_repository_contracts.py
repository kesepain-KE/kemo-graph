"""Repository 离线契约：只检查类型、构造、签名和模块导入边界。"""
import ast
from collections.abc import Sequence
from dataclasses import MISSING, FrozenInstanceError, fields, is_dataclass
import inspect
import json
import subprocess
import sys
from typing import Protocol, get_args, get_type_hints

import pytest

from core.storage import contracts
from core.storage.contracts import repository as repo
from core.storage.contracts.repository import models, protocols


@pytest.mark.parametrize("module", [repo, models, protocols])
def test_import_boundary(module):
    allowed = {
        "__future__", "collections.abc", "dataclasses", "datetime", "pathlib", "typing",
        "core.settings", "core.storage.contracts", ".models", ".protocols",
    }
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.Import):
            assert {alias.name for alias in node.names} <= allowed
        elif isinstance(node, ast.ImportFrom):
            assert "." * node.level + (node.module or "") in allowed
            assert all(alias.name != "*" for alias in node.names)


def test_repository_adds_no_drivers():
    # 其他测试可能已经加载驱动，必须在同一个全新进程里比较两次快照。
    probe = """
import json
import sys

drivers = {"sqlite3", "psycopg", "psycopg_pool", "qdrant_client", "faiss", "numpy"}
import core.storage.contracts
before = sorted(drivers.intersection(sys.modules))
import core.storage.contracts.repository
after = sorted(drivers.intersection(sys.modules))
print(json.dumps([before, after]))
"""
    process = subprocess.run(
        [sys.executable, "-B", "-c", probe], capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr
    before, after = json.loads(process.stdout)
    assert set(before) <= {"sqlite3"}
    assert after == before


REV = repo.Revisions(store="test", sources=1, graph=2, rag=3, vector=4)
SPACE = repo.Space(store="test", table="embeddings", space_id="local", model="m", dimensions=1)
AT = "2026-12-26T00:00:00.000000Z"
PIN = repo.Pin(rev=REV, at=AT, boundary=repo.Boundary(), projections={})
# 句柄字段只传不具备任何能力的占位值，不构造或调用适配器。
READ_FIELDS = dict(pin=PIN, sources=object(), graph=object(), rag=object())


def samples():
    source = repo.Source(source_id="s", original_path="a", relative_path="a", path_hash="p", content_hash="h")
    node = repo.Node(node_id="n", keyword="名", summary="摘要")
    edge = repo.Edge(edge_id="e", source_node_id="n", relation="关系", target_node_id="b")
    chunk = repo.Chunk(chunk_id="c", source_id="s", content="原文")
    blob = dict(vector_id=1, vector_blob=bytes(4), dimensions=1, model_name="m", vector_space_id="local")
    summary = dict(summary="摘要", summary_hash="h")
    fact = repo.Fact(fact_id=1, kind="node", subject_id="n", source_id="s", lineage_key="n",
                     content_hash="h", recorded_at=AT, recorded_basis="binding")
    counts = repo.Counts(values={})
    report = repo.Report(ok=True, counts=counts, warnings=(), errors=())
    payload = repo.Payload(owner="c", generation=1)
    page = repo.Page(items=(), more=False, rev=REV)
    return [
        source,
        repo.Step(source_id="s", pipeline="graph", position=1, step="a", label="构建",
                  content_hash="h", status="ready", started_at=AT),
        repo.Job(job_id="j", kind="audit", status="running", created_at=AT, updated_at=AT),
        repo.JobEvent(event_id="a", job_id="j", message="开始", created_at=AT),
        node,
        repo.NodeLink(node_id="n", source_id="s", content_hash="h"),
        edge,
        repo.EdgeLink(edge_id="e", source_id="s", content_hash="h"),
        repo.Group(group_id="g", summary="摘要"),
        repo.Member(group_id="g", node_id="n"),
        repo.EntityMention(mention_id="m", source_id="s", content_hash="h", local_id="l",
                           keyword="名", summary="摘要", created_at=AT),
        repo.RelationMention(mention_id="r", source_id="s", content_hash="h", source_mention_id="m",
                             relation="关系", target_mention_id="b", created_at=AT),
        repo.Assignment(mention_id="m", node_id="n"),
        chunk,
        repo.Link(chunk_id="c", node_id="n"),
        repo.ChunkBlob(chunk_id="c", source_id="s", **blob),
        repo.EntityBlob(node_id="n", **summary, **blob),
        repo.CommunityBlob(group_id="g", **summary, **blob),
        repo.Cache(cache_key="k", query_mode="graph", query="词", normalized_query="词",
                   result_json="{}", state_hash="h", created_at=AT, updated_at=AT),
        repo.Scan(source_id="s"),
        repo.Term(normalized_term="名", node_id="n", term_type="keyword", weight=1.0),
        repo.Gram(gram="名", descriptive=0, node_id="n", refs=1, priority=1.0, sort_name="名"),
        repo.Pending(node_id="n"),
        fact,
        repo.FactEvent(event_id=1, fact_id=1, changed_at=AT, old_status="current", new_status="invalid"),
        repo.Factory(vectors=object(), cache=object(), files=object(), maintenance=object()),
        repo.Read(**READ_FIELDS),
        repo.Write(**READ_FIELDS),
        PIN.boundary,
        PIN,
        repo.Intent(key="k", kind="test", scope=(), step="a", expected=REV, hashes={}),
        repo.Cursor(revision=REV, order="id", keys=("n",)),
        repo.Window(limit=1),
        page,
        repo.SourceFilter(),
        repo.SourcePage(page=page, builds=()),
        repo.Change(id="s", hash="h", pipeline="graph", prior=None, next="processing"),
        repo.TransitionItem(id="s", pipeline="graph", prior=None, next="processing", actual=None),
        repo.TransitionResult(updated_ids=(), conflict_ids=(), items=()),
        counts,
        repo.Bindings(nodes=(), edges=()),
        repo.Mentions(entities=(), relations=(), assigned=()),
        repo.Effects(counts=counts, nodes=(), edges=(), groups=(), sources=()),
        repo.Pattern(node_id="n", keyword="名"),
        repo.Fallback(exact=(), fulltext=(), partial=(), truncated=False),
        repo.Neighbor(edge=edge, node=node, side="backward", current=True),
        repo.Neighbors(items=(), examined=0),
        repo.Visibility(nodes=(), groups=(), missing_nodes=(), missing_groups=()),
        repo.SearchItem(node=node, rank=1.0, snippet="名"),
        repo.SearchPage(engine="literal", page=page),
        repo.Assertion(kind="node", subject_id="n", source_id="s", valid_from=AT),
        repo.FactFilter(),
        repo.FactItem(fact=fact),
        repo.EvidenceFilter(),
        repo.Hit(chunk_id="c", source_id="s", content="原文"),
        repo.Boost(chunk_id="c", weight=1.0),
        repo.SpaceState(space=SPACE, live=1, pending=False, epoch=1, state="ready"),
        repo.Embedding(owner="c", vector=(0.5,)),
        repo.Meta(space=SPACE, id=1, owner="c", generation=1),
        repo.Delta(added=(), removed=()),
        repo.Ticket(space=SPACE, id=1, generation=1, deleted=False, epoch=1, attempt="a"),
        payload,
        repo.Scored(id=1, score=0.5, payload=payload),
        repo.Rank(index=0, score=0.5),
        repo.Stamp(path="a", size=1, mtime_ns=1, file_id="f"),
        repo.Mapping(original="a", relative="a"),
        repo.Plan(kind="audit", target="test", batch=1, expected=REV, options={}),
        report,
        repo.Receipt(target="test", baseline="b", rev=REV, manifest_hash="h", report=report),
    ]


SAMPLES = samples()


def test_exports():
    assert repo.Revisions is contracts.Revisions
    assert repo.Space is contracts.Space
    assert len(set(repo.__all__)) == len(repo.__all__)
    exported = {getattr(repo, name) for name in repo.__all__}
    dtos = {type(row) for row in SAMPLES}
    assert len(dtos) == 69
    assert {cls for cls in exported if is_dataclass(cls)} == dtos | {contracts.Revisions, contracts.Space}
    assert set(METHODS) <= exported


@pytest.mark.parametrize("row", SAMPLES, ids=lambda row: type(row).__name__)
def test_frozen_keyword_only_dto(row):
    layout = fields(row)
    assert all(field.kw_only for field in layout)
    assert set(get_type_hints(type(row))) == {field.name for field in layout}
    with pytest.raises(FrozenInstanceError):
        setattr(row, layout[0].name, getattr(row, layout[0].name))


def test_defaults_and_required_fields():
    evidence = repo.EvidenceFilter()
    assert evidence.include_unknown is True
    assert evidence.since is evidence.until is None
    assert repo.SourceFilter().status == "all"
    with pytest.raises(TypeError):
        repo.Window()
    window = repo.Window(limit=1)
    assert window.offset == 0 and window.after is None
    assert PIN.gate == 0
    write = repo.Write(**READ_FIELDS)
    assert isinstance(write, repo.Read)
    assert write.key is write.result is None
    assert write.replay is False
    assert [f.name for f in fields(write)] == ["pin", "sources", "graph", "rag", "key", "replay", "result"]
    result = repo.TransitionResult(updated_ids=(), conflict_ids=(), items=())
    assert result.updated_ids == result.conflict_ids == result.items == ()
    assert all(f.default is MISSING and f.default_factory is MISSING for f in fields(result))


def test_page():
    page = repo.Page[int](items=(1, 2), more=True, rev=REV)
    assert [f.name for f in fields(page)] == ["items", "total", "more", "after", "rev"]
    assert page.total is page.after is None
    assert page.items == (1, 2) and page.more is True and page.rev is REV


def test_logical_values_are_not_normalized():
    aliases = '[ "甲", "甲" ]'
    node = repo.Node(node_id="n", keyword=" 名 ", summary="原文", aliases=aliases, weight=None)
    assert (node.keyword, node.aliases, node.weight) == (" 名 ", aliases, None)
    assert repo.Scan(source_id="s", mtime_ns=2**60 + 1).mtime_ns == 2**60 + 1
    assert set(get_args(repo.Blob)) == {repo.ChunkBlob, repo.EntityBlob, repo.CommunityBlob}


METHODS = {
    repo.UnitOfWork: "open initialized initialize revisions snapshot write verify savepoint publish",
    repo.SourceRepository: (
        "get lookup page stream count processing scans steps put put_scans transition progress "
        "tombstone jobs job events put_job prune_jobs"
    ),
    repo.GraphRepository: (
        "nodes edges by_source bindings mentions incident triple counts page_nodes page_edges groups "
        "members top_members search tool_search exact prefix postings text_ids pending legacy window "
        "adjacent induced patterns visible facts latest boundary put_node put_edge bind unbind "
        "put_mentions remove_mentions recalc remove_node remove_edge merge put_group invalidate_groups "
        "refresh_terms record status archive"
    ),
    repo.RagRepository: (
        "chunks by_source children links anchors all_anchors lexical metadata owners spaces vector_page "
        "counts put_chunks remove_chunks bind unlink remap replace remove_owners"
    ),
    repo.VectorReader: "ready search get",
    repo.VectorIndex: "upsert delete replay_one reconcile compact",
    repo.CacheRepository: "get put list clear detail rerank save_ranks invalidate",
    repo.MaintenancePort: "preflight audit backup restore shadow activate refresh_meta bootstrap repair run_period",
    repo.DocumentFiles: "stat read stage finalize mapping update_map",
}


@pytest.mark.parametrize("port", METHODS)
def test_baseline_methods(port):
    assert Protocol in port.__bases__
    expected = set(METHODS[port].split())
    if port is repo.VectorIndex:
        assert repo.VectorReader in port.__bases__
        expected.update(METHODS[repo.VectorReader].split())
    assert {name for name in dir(port) if not name.startswith("_")} == expected
    for name in expected:
        method = getattr(port, name)
        assert not inspect.iscoroutinefunction(method)
        params = inspect.signature(method).parameters
        assert set(get_type_hints(method)) == (set(params) - {"self"}) | {"return"}


def test_port_signatures():
    assert get_type_hints(repo.Factory)["vectors"] is repo.VectorReader
    assert get_type_hints(repo.SourceRepository.transition) == {
        "changes": Sequence[repo.Change], "return": repo.TransitionResult,
    }
    write = inspect.signature(repo.UnitOfWork.write).parameters
    assert list(write) == ["self", "domains", "key", "request_hash", "expected", "deadline"]
    assert write["request_hash"].default is None
    assert get_type_hints(repo.UnitOfWork.write)["request_hash"] == str | None
    period = inspect.signature(repo.MaintenancePort.run_period).parameters
    assert list(period) == ["self", "period", "bucket", "action", "deadline"]
    assert period["deadline"].default is None
    lexical = repo.RagRepository.lexical
    assert inspect.signature(lexical).parameters["evidence"].default is None
    assert get_type_hints(lexical)["evidence"] == repo.EvidenceFilter | None


def test_graph_views():
    graph = repo.GraphRepository
    for method, limit, result in (
        (graph.search, 20, repo.SearchPage),
        (graph.tool_search, 10, Sequence[repo.Node]),
        (graph.top_members, 10, Sequence[repo.Node]),
    ):
        params = inspect.signature(method).parameters
        assert "view" not in params
        assert params["limit"].default == limit
        assert get_type_hints(method)["return"] == result
    assert inspect.signature(graph.search).parameters["offset"].default == 0
    assert set(get_args(repo.View)) == {"raw", "current"}
    for method in (graph.groups, graph.members):
        assert inspect.signature(method).parameters["view"].default is inspect.Parameter.empty
        assert get_type_hints(method)["view"] == repo.View
