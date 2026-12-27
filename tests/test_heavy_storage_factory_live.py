"""正式组合入口的隔离 PG18/Qdrant 测试；保留每例的临时根和 schema。"""
from contextlib import contextmanager
import os
from time import monotonic
from uuid import uuid4

import pytest

from core.settings import AppConfig
from core.storage.contracts.repository import Chunk, Node, RevisionChanged, Source, StorageError
from core.storage.facade import open_factory

DOMAINS = frozenset({"sources", "graph", "rag"})
SOURCE = Source(source_id="s", original_path="s.md", library_path="library/s.md",
                relative_path="s.md", path_hash="path-s", content_hash="hash-s")
NODE = Node(node_id="n", keyword="节点", summary="摘要")
CHUNK = Chunk(chunk_id="c", source_id=SOURCE.source_id, content="正文", content_hash=SOURCE.content_hash)


def _authorized():
    if os.getenv("KG_TEST_LIVE") != "1":
        return False
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    try:
        dsn = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"])
    except (KeyError, ValueError, psycopg.Error):
        return False
    return (dsn == dict(host="127.0.0.1", port="55433", dbname="kemo_graph_test", user="kemo_test")
            and os.getenv("KEMO_GRAPH_QDRANT_URL") in ("http://172.31.242.173:56335", "http://172.31.242.173:56335/")
            and not os.getenv("KEMO_GRAPH_QDRANT_API_KEY"))


pytestmark = pytest.mark.skipif(not _authorized(), reason="需要显式授权的隔离 PG18/Qdrant scratch")


@pytest.fixture
def scratch(tmp_path):
    root = tmp_path / uuid4().hex
    root.mkdir()
    settings = AppConfig(storage=dict(backend="postgresql", pool_size=1, timeout_seconds=30))
    return settings, root


@contextmanager
def _open(settings, root, *, read_only=False):
    from core.storage.heavy_repository import HeavyFactory
    from core.storage.heavy_repository.common import connection

    with open_factory(settings, root, read_only=read_only, external_dir=root / "content" / "markdown") as unit:
        assert isinstance(unit, HeavyFactory) and unit.read_only is read_only
        ctx = unit._context
        client = unit.vectors._client
        assert not ctx.pool.closed and not client._client.closed
        assert client.info().version == "1.21.0"
        with connection(ctx) as db:
            assert 180000 <= db.info.server_version < 190000
            row = db.execute("""SELECT current_database()='kemo_graph_test'
                AND current_user='kemo_test' AS allowed, to_regnamespace(%s) IS NOT NULL AS present""",
                             (ctx.schema,)).fetchone()
            assert row["allowed"] and row["present"] is read_only
        if not read_only:
            assert not unit.initialized()
            unit.initialize()
        assert unit.initialized()
        yield unit
    assert ctx.pool.closed and client._client.closed


@pytest.fixture
def live(scratch):
    with _open(*scratch) as unit:
        yield unit


def _put(tx):
    tx.sources.put(SOURCE)
    tx.graph.put_node(NODE, create=True)
    tx.rag.put_chunks([CHUNK])


def _assert_rows(view):
    assert view.sources.get("s") == SOURCE
    assert tuple(view.graph.nodes(["n"], "raw")) == (NODE,)
    assert tuple(view.rag.chunks(["c"])) == (CHUNK,)


def test_live_shared_context_and_resource_lifetime(live):
    ctx = live._context
    assert ctx.pool.max_size == 1
    assert ctx is live._sources._context is live._graph._context is live._rag._context
    assert ctx is live.cache._context is live.vectors._context is live.maintenance._ctx
    assert live.vectors._client is live.maintenance._client


def test_live_single_repeatable_read_snapshot(live):
    with live.write(DOMAINS) as tx:
        _put(tx)
        live.publish()
    with live.snapshot(expected=live.revisions()) as view:
        session = view.sources._tx
        assert session is view.graph._tx is view.rag._tx
        assert view.pin is view.graph._pin is view.rag._pin
        assert view.sources._rev is view.pin.rev
        assert session.one("SHOW transaction_isolation")["transaction_isolation"] == "repeatable read"
        assert session.one("SHOW transaction_read_only")["transaction_read_only"] == "on"
        _assert_rows(view)


def test_live_multi_domain_commit(live):
    before = live.revisions()
    with live.write(DOMAINS, expected=before) as tx:
        assert tx.sources._tx is tx.graph._tx is tx.rag._tx
        _put(tx)
        live.publish()
    with live.snapshot() as view:
        after = view.pin.rev
        assert all(getattr(after, domain) > getattr(before, domain) for domain in DOMAINS)
        _assert_rows(view)


def test_live_unpublished_rollback(live):
    before = live.revisions()
    with live.write(DOMAINS) as tx:
        _put(tx)
        _assert_rows(tx)
    with live.snapshot(expected=before) as view:
        assert view.sources.get("s") is None
        assert not view.graph.nodes(["n"], "raw")
        assert not view.rag.chunks(["c"])


def test_live_savepoint_after_publish(live):
    before = live.revisions()
    with live.write(DOMAINS) as tx:
        tx.sources.put(SOURCE)
        live.publish()
        with pytest.raises(ValueError, match="撤销局部写入"), live.savepoint():
            tx.graph.put_node(NODE, create=True)
            tx.rag.put_chunks([CHUNK])
            _assert_rows(tx)
            raise ValueError("撤销局部写入")
    with live.snapshot() as view:
        assert view.sources.get("s") == SOURCE
        assert not view.graph.nodes(["n"], "raw")
        assert not view.rag.chunks(["c"])
        assert view.pin.rev.sources > before.sources
        assert (view.pin.rev.graph, view.pin.rev.rag) == (before.graph, before.rag)


def test_live_stale_expected_revision(live):
    before = live.revisions()
    with live.write({"sources"}, expected=before) as tx:
        tx.sources.put(SOURCE)
        live.publish()
    after = live.revisions()
    assert after != before
    for operation in (live.snapshot(expected=before), live.write(DOMAINS, expected=before)):
        with pytest.raises(RevisionChanged) as error, operation:
            pytest.fail("过期版本不得进入事务体")
        assert error.value.expected == before and error.value.current == after
    assert live.revisions() == after


def test_live_read_only_reopen(scratch):
    with _open(*scratch) as unit:
        with unit.write(DOMAINS) as tx:
            _put(tx)
            unit.publish()
        rev = unit.revisions()
    with _open(*scratch, read_only=True) as unit:
        with unit.snapshot(expected=rev) as view:
            _assert_rows(view)
        with pytest.raises(StorageError, match="只读"), unit.write(DOMAINS):
            pytest.fail("只读工厂不得进入写事务")
        with pytest.raises(StorageError, match="只读"):
            unit.initialize()
        with pytest.raises(StorageError, match="只读"):
            unit.cache.clear()
        with pytest.raises(StorageError, match="只读"):
            unit.vectors.replay_one(monotonic() + 5)
        assert unit.revisions() == rev
