"""B1b-R3：原始词表、可选全文和只读旧库召回。数据库均为测试内的合成副本。"""
from contextlib import closing
import sqlite3

import pytest

from core.settings import AppConfig
from core.storage import connect_graph
from core.storage.contracts.repository import Fallback, StorageError, Term
from core.storage.lite_repository.graph_unit_of_work import LiteGraphUnitOfWork
from core.storage.paths import get_database_paths

from test_lite_graph_repository import AFTER, AT, hashes, node_ids, writer
from test_lite_graph_repository_read2 import prepare, trace


@pytest.fixture
def root(tmp_path):
    return tmp_path / "候选 #%"


@pytest.fixture
def store(root):
    with LiteGraphUnitOfWork.open(AppConfig(), root) as uow:
        uow.initialize()
        yield uow


def assert_no_writes(statements):
    verbs = {sql.lstrip("- ").split()[0].upper() for sql in statements}
    assert {"BEGIN", "SELECT", "ROLLBACK"} <= verbs <= {"BEGIN", "SELECT", "ROLLBACK", "PRAGMA", "WITH"}


@pytest.fixture
def indexed(store, root):
    with closing(connect_graph(get_database_paths(root))) as db, db:
        db.executemany("INSERT INTO nodes(node_id,keyword,aliases,summary) VALUES(?,?,?,?)", [
            ("b", "Alpha", '["知识图谱","别名"]', "SQLite 关系"),
            ("a", "Alpha", '["别名"]', "SQLite 数据"),
            ("c", "知识图谱", '["Alpha"]', "关系"),
            ("d", "知识图谱", '[]', "图"),
            ("e", "知识", '["知识库"]', "图"),
            ("f", "知识库", '["Straße"]', "库"),
            ("g", "其他", '["知识库","StrassePlus"]', "词"),
        ])
        db.execute("INSERT INTO node_sources VALUES('a','s','h',1,NULL)")
        db.execute("UPDATE fact_versions SET valid_from=? WHERE subject_id='a'", (AFTER,))
    return store


def test_exact_per_key_weights_order_and_raw(indexed):
    with indexed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert not g.exact([], 1)
        assert not g.exact(["' OR 1=1 --"], 1)
        assert g.exact(["知识图谱", "alpha", "知识图谱", "别名"], 1) == (
            Term(normalized_term="知识图谱", node_id="c", term_type="keyword", weight=1.0),
            Term(normalized_term="alpha", node_id="a", term_type="keyword", weight=1.0),
            Term(normalized_term="别名", node_id="a", term_type="alias", weight=0.9),
        )
        rows = g.exact(["alpha"], 3)
        assert node_ids(rows) == ("a", "b", "c")
        assert (rows[-1].term_type, rows[-1].weight) == ("alias", 0.9)
        assert node_ids(g.nodes(node_ids(rows), "current")) == ("b", "c")


def test_strict_prefix_unicode_order_and_limit(indexed):
    with indexed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        rows = g.prefix("知识", 20)
        assert [(r.normalized_term, r.node_id, r.weight) for r in rows] == [
            ("知识图谱", "c", 1), ("知识图谱", "d", 1), ("知识图谱", "b", 0.9),
            ("知识库", "f", 1), ("知识库", "e", 0.9), ("知识库", "g", 0.9),
        ]
        assert g.prefix("知识", 2) == rows[:2]
        assert [r.normalized_term for r in g.prefix("strasse", 3)] == ["strasseplus"]
        assert not g.prefix("知识库", 10) and not g.prefix("", 1) and not g.prefix("知", 1)


def test_postings_order_dedup_and_bool(store, root):
    with writer(root) as db:
        db.executemany("INSERT INTO node_grams VALUES('图谱',?,?,?,?,?)", [
            (1, "c", 1, 1, "Z"), (1, "b", 1, 1, "A"), (1, "a", 1, 1, "A"),
            (1, "p", 1, 2, "Z"), (1, "r", 2, 0, "Z"), (1, "r", 0, 0, "X"),
            (0, "name", 0, 0, ""),
        ])
    with store.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.postings("图谱", True, 10) == ("r", "p", "a", "b", "c")
        assert g.postings("图谱", True, 2) == ("r", "p")
        assert g.postings("图谱", False, 1) == ("name",)
        assert not g.postings("", False, 1)
        for bad in (0, 1, None, "true"):
            with pytest.raises(TypeError):
                g.postings("图谱", bad, 1)


def test_optional_fts_and_invalid_text(indexed, root, monkeypatch):
    before = hashes(root)
    statements = trace(monkeypatch)
    with indexed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert not g.text_ids("alpha", 2)
        for text in ("bad\0query", "x" * 1001):
            with pytest.raises(ValueError):
                g.text_ids(text, 2)
        with pytest.raises(StorageError, match="prepare_node_search"):
            g.search("alpha")
    assert_no_writes(statements)
    assert hashes(root) == before


def test_real_simple_fts_raw_and_shared_search(indexed, root, monkeypatch):
    prepare(root)
    statements = trace(monkeypatch)
    with indexed.graph_snapshot(at=AT) as snap:
        g = snap.graph
        assert g.text_ids("SQLite", 3) == ("b", "a")
        assert g.text_ids("SQLite", 1) == ("b",)
        assert g.text_ids("知识 图谱", 8) == ("b", "c", "d")
        assert all(not g.text_ids(query, 1) for query in ("", "   ", "the and"))
        assert [i.node.node_id for i in g.search("SQLite").page.items] == ["b"]
        assert g.text_ids("SQLite", 3) == ("b", "a")
    assert_no_writes(statements)


def test_existing_fts_load_failure_is_not_empty(indexed, root, monkeypatch):
    prepare(root)

    def fail(db):
        raise RuntimeError("simple unavailable")

    monkeypatch.setattr("core.storage.lite_repository.graph_search.load_simple", fail)
    with indexed.graph_snapshot(at=AT) as snap:
        with pytest.raises(StorageError, match="扩展"):
            snap.graph.text_ids("alpha", 1)


def test_pending_order_limit_and_no_drain(store, root, monkeypatch):
    with writer(root) as db:
        insert(db, [("z", "Z", "[]"), ("a", "A", "[]"), ("m", "M", "[]")])
    before = hashes(root)
    statements = trace(monkeypatch)
    with store.graph_snapshot(at=AT) as snap:
        assert snap.graph.pending(2) == ("a", "m")
        assert snap.graph.pending(10) == ("a", "m", "z")
        assert not snap.graph.exact(["a"], 2)
    assert hashes(root) == before
    assert_no_writes(statements)


def insert(db, rows):
    db.executemany("INSERT INTO nodes(node_id,keyword,aliases,summary) VALUES(?,?,?,'')", rows)


def old_graph(root, rows, indexes=""):
    # 只在临时根创建旧版图文件，三库的版本记录仍来自正常初始化。
    paths = get_database_paths(root)
    with closing(sqlite3.connect(paths.graph_db)) as db:
        revision = db.execute("SELECT * FROM kg_revision").fetchone()
    legacy = root / "legacy"
    target = get_database_paths(legacy)
    target.graph_dir.mkdir(parents=True)
    target.rag_dir.mkdir()
    for original, copy in ((paths.sources_db, target.sources_db), (paths.rag_db, target.rag_db)):
        copy.write_bytes(original.read_bytes())
    with writer(legacy) as db:
        db.execute("CREATE TABLE kg_revision(id INTEGER PRIMARY KEY,instance TEXT,version INTEGER,vector INTEGER)")
        db.execute("CREATE TABLE nodes(node_id TEXT PRIMARY KEY,keyword TEXT,aliases TEXT,summary TEXT,tags TEXT)")
        db.executescript(indexes)
        db.execute("INSERT INTO kg_revision VALUES(?,?,?,?)", revision)
        insert(db, rows)
    return legacy


@pytest.mark.parametrize("index,expected", [
    ("", ()),
    ("CREATE INDEX binary_name ON nodes(keyword)", ("lower",)),
    ('CREATE INDEX binary_name ON nodes(keyword); CREATE INDEX "a""b" ON nodes(keyword COLLATE NOCASE,node_id)',
     ("lower", "upper")),
])
def test_legacy_index_selection_and_bounded_scan(store, root, monkeypatch, index, expected):
    legacy = old_graph(root, [("first", "填充", "[]"), ("upper", "Alpha", "bad"), ("lower", "alpha", "[]")],
                       """CREATE INDEX partial ON nodes(keyword COLLATE NOCASE) WHERE keyword='alpha';
                          CREATE INDEX secondary ON nodes(summary,keyword COLLATE NOCASE);
                          CREATE INDEX incompatible ON nodes(keyword COLLATE RTRIM);""" + index)
    before = hashes(legacy)
    statements = trace(monkeypatch)
    settings = AppConfig(entity_extraction={"legacy_scan_limit": 1})
    with LiteGraphUnitOfWork.open(settings, legacy, read_only=True) as uow:
        with uow.graph_snapshot(at=AT) as snap:
            assert not snap.graph.pending(10)
            result = snap.graph.legacy(["alpha", "alpha"], 5, 2, 99)
            assert result == Fallback(exact=expected, fulltext=(), partial=(), truncated=True)
    scans = [sql for sql in statements if "ORDER BY rowid" in sql]
    assert len(scans) == 1 and scans[0].endswith("LIMIT 2")
    seeks = [sql for sql in statements if "INDEXED BY" in sql]
    assert len(seeks) == int(bool(expected))
    if seeks:
        assert ('"a""b"' if len(expected) == 2 else '"binary_name"') in seeks[0]
        with closing(sqlite3.connect(get_database_paths(legacy).graph_db.as_uri() + "?mode=ro", uri=True)) as db:
            plan = db.execute("EXPLAIN QUERY PLAN " + seeks[0]).fetchall()
            assert any("SEARCH" in row[3] and "keyword=?" in row[3] for row in plan)
    assert_no_writes(statements)
    assert hashes(legacy) == before


def test_legacy_alias_contains_ratio_and_truncation(store, root, monkeypatch):
    legacy = old_graph(root, [
        ("alias", "ab", '["Ｓｔｒａßｅ"]'), ("long", "abcdefghi", "[]"),
        ("short", "bc", "[]"), ("near", "abxd", "[]"), ("one", "a", "[]"),
        ("exact", "ＡＢＣＤ", "[]"),
    ])
    statements = trace(monkeypatch)
    with LiteGraphUnitOfWork.open(AppConfig(), legacy, True) as uow:
        with uow.graph_snapshot(at=AT) as snap:
            g = snap.graph
            assert g.legacy([], 1, 1, 1) == Fallback(exact=(), fulltext=(), partial=(), truncated=False)
            result = g.legacy(["strasse", "abcd", "strasse"], 3, 4, 6)
            assert result == Fallback(exact=("alias", "exact"), fulltext=(),
                                      partial=("long", "short", "near", "one"), truncated=False)
            limited = g.legacy(["abcd"], 1, 2, 5)
            assert limited.truncated and not limited.exact and limited.partial == ("alias", "long")
            assert not g.legacy(["abcd"], 1, 1, 6).truncated
    assert_no_writes(statements)


def test_legacy_interleaves_fts_without_writes(store, root, monkeypatch):
    legacy = old_graph(root, [("a", "alpha", "[]"), ("b", "alpha beta", "[]"),
                              ("c", "beta", "[]"), ("d", "alpha", "[]")])
    prepare(legacy)
    before = hashes(legacy)
    statements = trace(monkeypatch)
    with LiteGraphUnitOfWork.open(AppConfig(), legacy, True) as uow:
        with uow.graph_snapshot(at=AT) as snap:
            result = snap.graph.legacy(["beta", "alpha", "beta"], 2, 3, 4)
            assert result.fulltext == ("b", "a", "c")
            assert result.exact == ("c", "a") and not result.truncated
    assert_no_writes(statements)
    assert hashes(legacy) == before


@pytest.mark.parametrize("aliases", ["bad", "{}", '["ok",2]', "null", ""])
def test_legacy_rejects_corrupt_aliases(store, root, aliases):
    legacy = old_graph(root, [("node", "word", aliases)])
    with LiteGraphUnitOfWork.open(AppConfig(), legacy, True) as uow:
        with uow.graph_snapshot(at=AT) as snap:
            with pytest.raises(StorageError, match="aliases"):
                snap.graph.legacy(["word"], 1, 1, 1)


def test_portable_candidate_reads_preserve_files(indexed, root, monkeypatch):
    prepare(root)
    before = hashes(root)
    statements = trace(monkeypatch)
    with LiteGraphUnitOfWork.open(AppConfig(), root, True) as uow:
        with uow.graph_snapshot(at=AT) as snap:
            g = snap.graph
            assert g.exact(["alpha"], 2) and g.prefix("知识", 2)
            assert g.postings("al", False, 1) == ("a",)
            assert g.text_ids("SQLite", 4) == ("b", "a")
            assert not g.pending(1)
            assert hashes(root) == before
    assert_no_writes(statements)
    assert hashes(root) == before


def test_candidate_input_validation_and_lifetime(store):
    with store.graph_snapshot(at=AT) as snap:
        g = snap.graph
        calls = (
            lambda n: g.exact([], n), lambda n: g.prefix("", n), lambda n: g.postings("", False, n),
            lambda n: g.text_ids("", n), g.pending, lambda n: g.legacy([], n, 1, 1),
            lambda n: g.legacy([], 1, n, 1), lambda n: g.legacy([], 1, 1, n),
        )
        for call in calls:
            for bad in (True, False, 0, -1, 1.0, "1", None):
                with pytest.raises(ValueError):
                    call(bad)
        for call in (lambda: g.exact([1], 1), lambda: g.prefix(None, 1), lambda: g.postings(0, True, 1),
                     lambda: g.text_ids(False, 1), lambda: g.legacy([1], 1, 1, 1)):
            with pytest.raises(TypeError):
                call()
    for call in calls:
        with pytest.raises(StorageError):
            call(1)
