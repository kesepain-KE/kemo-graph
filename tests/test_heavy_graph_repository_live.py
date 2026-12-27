"""仅在明确授权的 PG18 测试库创建随机隔离 schema；离线收集不连接。"""
from dataclasses import replace
import os
import sqlite3
from uuid import uuid4

import pytest
from psycopg.conninfo import conninfo_to_dict

from core.settings import AppConfig
from core.storage.contracts.repository import (
    Assertion, Assignment, Edge, EdgeLink, EntityMention, FactFilter, Group, Mentions, Node,
    NodeLink, ProjectionPending, RelationMention, StorageError, Window,
)
from core.storage.heavy_repository import HeavyGraphUnitOfWork
from core.storage.heavy_repository.common import connection

pytestmark = pytest.mark.skipif(
    os.getenv("KG_TEST_LIVE") != "1" or not os.getenv("KEMO_GRAPH_PG_DSN"),
    reason="Heavy Graph live tests require explicit KG_TEST_LIVE=1 and DSN",
)
AT = "2026-12-26T00:00:00.000000Z"
NEXT = "2026-12-26T00:00:00.000001Z"
A = Node(node_id="甲", keyword="ÄBCß", summary="知识图谱", aliases='["青山"]')
B = replace(A, node_id="乙", keyword="äBCß", aliases="[]")
C = replace(A, node_id="丙", keyword="abc", aliases="[]")
E = Edge(edge_id="z", source_node_id="甲", relation='关联"词', target_node_id="乙")
# edge_count 由调用方保留，不随拓扑自动重算。
G = Group(group_id="g", summary="群", edge_count=7)
AL = NodeLink(node_id="甲", source_id="manual", content_hash="h", evidence_weight=0.7)
EL = EdgeLink(edge_id="z", source_id="another", content_hash="h")


@pytest.fixture
def live(tmp_path):
    try:
        allowed = conninfo_to_dict(os.environ["KEMO_GRAPH_PG_DSN"]) == {
            "host": "127.0.0.1", "port": "55433", "dbname": "kemo_graph_test", "user": "kemo_test",
        }
    except Exception:
        allowed = False
    if not allowed:
        pytest.fail("未授权的 PostgreSQL 测试连接", pytrace=False)
    settings = AppConfig(storage={"backend": "postgresql", "pool_size": 2, "timeout_seconds": 10})
    with HeavyGraphUnitOfWork.open(settings, tmp_path / uuid4().hex) as uow:
        with connection(uow._context) as db:
            if not 180000 <= db.info.server_version < 190000:
                pytest.fail("需要 PostgreSQL 18")
            if db.execute("SELECT to_regnamespace(%s) IS NOT NULL AS used",
                          (uow._context.schema,)).fetchone()["used"]:
                pytest.fail("隔离 schema 已存在")
        assert not uow.initialized()
        rev = uow.initialize()
        assert uow.initialized() and rev == uow.revisions()
        yield uow


def test_manual_binding_boundary_groups_and_events(live):
    with live.graph_write() as tx:
        g = tx.graph
        for node in (A, B, C):
            g.put_node(node, create=True)
        g.put_edge(E)
        g.bind([AL, replace(AL, source_id="another", evidence_weight=0.2)], [EL], "replace")
        assert not tx._session.all("SELECT source_id FROM sources")
        assert {r["source_id"] for r in tx._session.all("SELECT source_id FROM graph_origins")} >= {
            "manual", "another",
        }
        edge_fact, = g.latest("edge", "z")
        assert edge_fact.lineage_key.encode() == '["甲","关联\\"词"]'.encode()
        g.put_group(G, ["甲", "乙", "乙"])
        g.record(Assertion(kind="edge", subject_id="z", source_id="another", valid_from=AT, valid_until=NEXT))
        g.bind([replace(AL, node_id="丙")], [], "replace")
        g.record(Assertion(kind="node", subject_id="丙", source_id="manual", valid_from=AT, valid_until=AT))
        tx.publish()

    with live.graph_snapshot(at=AT) as tx:
        g = tx.graph
        assert tx.pin.boundary.start == tx.pin.boundary.end == AT
        assert g.nodes(["丙"], "raw") and not g.nodes(["丙"], "current")
        a, = g.nodes(["甲"], "current")
        assert (a.ref_count, a.weight) == (2, 0.7)
        group, = g.groups(None, None, "current")
        assert (group.node_count, group.edge_count) == (2, 7)
        assert len(g.top_members(["g"])) == 2
        assert g.window("甲", "forward", 1).items[0].edge.edge_id == "z"
        assert [i.fact.subject_id for i in g.facts(FactFilter()).items] == ["z"]
        assert len(g.facts(FactFilter(mode="changes", since=AT, until=NEXT)).items) >= 3
        assert len(g.facts(FactFilter(mode="history", kind="edge")).items) == 2

    with live.graph_snapshot(at=NEXT) as tx:
        g = tx.graph
        assert g.edges(["z"], "raw") and not g.edges(["z"], "current")
        assert g.visible(["甲", "乙"], ["g"]).nodes == ("甲", "乙")
        assert not tuple(g.groups(None, None, "current")) and not tuple(g.members(["g"], "current"))
        with pytest.raises(ProjectionPending):
            g.top_members(["g"])
        window = g.window("甲", "forward", 1)
        assert window.examined == 1 and window.after == "1" and not window.items
        assert not g.facts(FactFilter(mode="at", at=NEXT)).items
        event = tx.pin.boundary.event

    with live.graph_write() as tx:
        g = tx.graph
        assert g.archive(NEXT) == 2
        for fact in g.latest("node", "甲"):
            g.status(fact.fact_id, "disputed")
        assert g.boundary(AT).event == event + 4
        assert not g.edges(["z"], "current")
        tx.publish()
    with live.graph_snapshot(at=AT) as tx:
        assert not tx.graph.nodes(["甲"], "current")
        assert len(tx.graph.facts(FactFilter(mode="at", at=AT)).items) == 1


def test_document_binding_active_hash_and_mention_snapshots(live):
    def snapshot(version):
        m = EntityMention(mention_id="m", source_id="s", content_hash=version, local_id="1",
                          keyword="词", summary="", created_at=AT)
        rel = RelationMention(mention_id="r", source_id="s", content_hash=version, relation=E.relation,
                              source_mention_id="m", target_mention_id="n", created_at=AT)
        return Mentions(entities=(m, replace(m, mention_id="n", local_id="2")), relations=(rel,),
                        assigned=(Assignment(mention_id="m", node_id="甲"), Assignment(mention_id="n", node_id="乙")))

    with live.graph_write() as tx:
        g = tx.graph
        for node in (A, B):
            g.put_node(node, create=True)
        g.put_edge(E)
        g.put_group(G, ["甲", "乙"])
        tx._session.run("""INSERT INTO sources(source_id,original_path,relative_path,path_hash,content_hash)
                           VALUES ('s','doc','doc','p','h')""")
        g.bind([replace(AL, source_id="s")], [], "replace")
        g.put_mentions(snapshot("h"))
        assert g.mentions("s", "h") == snapshot("h")
        assert g.patterns("s", "h")[0].keyword == "词"
        assert tuple(g.groups(None, None, "current"))
        tx._session.run("UPDATE sources SET exists_status='missing' WHERE source_id='s'")
        assert not g.nodes(["甲"], "current") and not g.edges(["z"], "current")
        assert not tuple(g.groups(None, None, "current"))
        tx._session.run("UPDATE sources SET exists_status='active',content_hash='next' WHERE source_id='s'")
        assert not g.nodes(["甲"], "current")
        g.bind([replace(AL, source_id="s", content_hash="next")], [], "replace")
        assert g.nodes(["甲"], "current")
        g.put_mentions(snapshot("next"))
        assert not g.mentions("s", "h").entities
        assert g.mentions("s", "next") == snapshot("next")
        g.put_mentions(replace(snapshot("next"), relations=()))
        assert not g.mentions("s", "next").relations
        assert g.remove_mentions("s").values == dict(entities=2, relations=0, assigned=2)
        tx.publish()


def test_merge_redirect_duplicate_self_loop_order_and_terms(live):
    with live.graph_write() as tx:
        g = tx.graph
        for node in (A, B, C):
            g.put_node(node, create=True)
        edges = (E, replace(E, edge_id="1", source_node_id="丙"),
                 replace(E, edge_id="2", source_node_id="丙", target_node_id="甲"),
                 replace(E, edge_id="3", source_node_id="乙", target_node_id="丙"))
        for edge in edges:
            g.put_edge(edge)
        g.bind([replace(AL, node_id="乙")], [replace(EL, edge_id=e.edge_id) for e in edges], "replace")
        g.put_group(G, ["丙", "乙"])
        g.merge(A, "乙")
        assert not g.nodes(["乙"], "raw") and g.by_source("manual").nodes == (AL,)
        assert g.adjacent("甲", "both", None, 10) == ("丙",)
        assert len(g.induced(["甲", "丙"], 10)) == 2
        assert g.window("甲", "backward", 5).items[0].edge.edge_id == "2"
        new = g.triple("甲", E.relation, "丙")
        assert g.latest("edge", new.edge_id)[0].lineage_key == '["甲","关联\\"词"]'
        group, = g.groups(["g"], None, "current")
        assert (group.node_count, group.edge_count) == (2, 7)
        assert g.text_ids("青山", 3) == ("甲",) and not g.pending(1)
        assert g.postings("图谱", True, 3)[0] == "甲"
        assert g.search("图谱").engine == "postgresql-literal"
        tx.publish()


def test_nocase_uses_database_collation_not_unicode_casefold(live):
    with live.graph_write() as tx:
        for node in (A, B, C):
            tx.graph.put_node(node, create=True)
        folded = tx._session.one('SELECT lower(%s::text COLLATE "C") AS folded', (A.keyword,))["folded"]
        assert folded == "Äbcß" and folded != A.keyword.casefold()
        tx.publish()
    lite = sqlite3.connect(":memory:")
    try:
        expected = tuple(row[0] for row in lite.execute(
            "SELECT column1 FROM (VALUES (?),(?),(?)) ORDER BY column1 COLLATE NOCASE",
            (A.keyword, B.keyword, C.keyword)))
    finally:
        lite.close()
    with live.graph_snapshot() as tx:
        page = tx.graph.page_nodes(Window(limit=2), "nocase", "raw")
        rest = tx.graph.page_nodes(Window(limit=2, after=page.after), "nocase", "raw")
        assert tuple(n.keyword for n in (*page.items, *rest.items)) == expected
        assert tx.graph.tool_search("Äbcß") == (A,)


def test_lock_release_savepoint_and_unpublished_rollback(live):
    ctx = live._context

    def available():
        with connection(ctx, write=True) as db:
            return db.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok",
                              (ctx.schema,)).fetchone()["ok"]

    with live.graph_write() as tx:
        assert not available()
        with pytest.raises(RuntimeError), tx.savepoint():
            tx.graph.put_node(A, create=True)
            raise RuntimeError("nested rollback")
        assert not tx.graph.nodes(["甲"], "raw")
        tx.graph.put_node(B, create=True)
    assert available()
    with live.graph_snapshot() as tx:
        assert not tx.graph.nodes(["乙"], "raw")
        with connection(ctx) as other:
            assert other.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
    with pytest.raises(StorageError):
        tx.graph.nodes([], "current")
