from array import array
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from core.documents.chunker.engine import document_chunks
from core.documents.evidence import Sections, source_text
from core.graph.evidence import bind_chunks, repair_chunk_nodes_for_source, source_patterns
from core.graph.organizer import GraphOrganizer
from core.ingest import Ingestor
from core.retrieval.hybrid import HybridEngine
from core.settings import AppConfig
from core.storage import connect_graph, connect_rag, connect_sources, initialize_databases
from core.storage.paths import get_database_paths
from core.storage.schema import GRAPH_SCHEMA, RAG_SCHEMA, _ensure_evidence
from markitdown._sanitizer import sanitize_knowledge_markdown
from test_phase10 import _draft, _embedding, _settings


def anchors(paths, *nodes):
    hybrid = object.__new__(HybridEngine)
    hybrid.rag_engine = SimpleNamespace(paths=paths)
    weights = hybrid._anchor_weights(set(nodes))
    with closing(connect_rag(paths)) as db:
        candidates = {r[0] for r in db.execute("SELECT chunk_id FROM chunks")}
    assert hybrid._candidate_anchors(candidates, set(nodes)) == weights
    ids = hybrid.get_anchored_chunk_ids(set(nodes))
    assert isinstance(weights, dict) and isinstance(ids, set) and ids == set(weights)
    return weights


def test_1000_by_500_sparse_and_unrelated_chunks(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())
    names = [f"item{i}" for i in range(500)]
    with closing(connect_graph(paths)) as graph, graph:
        graph.executemany("INSERT INTO nodes(node_id,keyword,summary) VALUES(?,?,'')",
                          ((n, n) for n in names))
        graph.executemany("INSERT INTO node_sources VALUES(?,'s','hash',1,NULL)",
                          ((n,) for n in names))
    patterns = source_patterns(paths, "s", "hash", set(names))
    with closing(connect_rag(paths)) as db, db:
        db.executemany("""
            INSERT INTO chunks(chunk_id,source_id,content_hash,content,char_start)
            VALUES(?,'s','hash',?,?)
        """, ((str(i), names[i] if i < 500 else "unrelated", 20 * i) for i in range(1000)))
        bind_chunks(db, "s", "hash", patterns)
        rows = list(db.execute("SELECT chunk_id,node_id,weight,char_start FROM chunk_nodes"))
        assert len(rows) == 500
        assert {tuple(r) for r in rows} == {(str(i), n, 1.0, i * 20) for i, n in enumerate(names)}
    assert anchors(paths, *names) == {str(i): 1.0 for i in range(500)}


@pytest.mark.parametrize("order", [("both",), ("rag", "graph"), ("graph", "rag")])
def test_actual_ingest_unicode_offsets_sections_and_no_fabrication(tmp_path, order):
    folder = tmp_path / "external"
    folder.mkdir()
    # Exactly two 128-token chunks under the first heading.
    text = ("# 一\r\n😀 é <!--Alpha--> Alpha relates Beta " + "填 " * 120
            + "续 " * 128 + "\r\n# 二\r\n无关 " + "空 " * 185)
    (folder / "doc.md").write_bytes(text.encode())
    settings = _settings(tmp_path, chunk_size=128, chunk_overlap=0)
    ingestor = Ingestor(tmp_path / "data", folder, settings=settings, embedder=_embedding)
    draft = _draft()
    draft["entities"].append(dict(draft["entities"][1], local_id="c",
                                  keyword="Ghost", evidence="not in document"))
    draft["relations"].append(dict(draft["relations"][0], target="c", evidence="invented"))
    with patch("core.ingest.graph_build.chat_structured", return_value=draft):
        for mode in order:
            result = ingestor.ingest(mode=mode)
            assert not result["failed"], result
    with closing(connect_graph(ingestor.paths)) as graph:
        for table, expected in (("entity_mentions", 2), ("relation_mentions", 1)):
            rows = list(graph.execute(f"SELECT * FROM {table}"))
            direct = [r for r in rows if r["evidence_type"] == "direct"]
            assert len(direct) == expected and len(rows) == expected + 1
            for r in direct:
                assert text[r["char_start"]:r["char_end"]] == r["evidence_text"] == r["evidence"]
                assert r["section_id"] == "h:0"
                assert r["confidence"] == r["evidence_weight"]
            missing, = [r for r in rows if r["evidence_type"] == "document"]
            assert all(missing[key] is None for key in (
                "char_start", "char_end", "section_id", "evidence_text", "confidence"
            ))
        nodes = dict(graph.execute("SELECT keyword,node_id FROM nodes"))
        assert [row[0] for row in graph.execute("SELECT weight FROM document_nodes")] == [0.1] * 3
    with closing(connect_rag(ingestor.paths)) as rag:
        chunks = list(rag.execute("SELECT * FROM chunks ORDER BY chunk_index"))
        assert chunks[0]["evidence_type"] == "fragmented"
        for a, b, raw, _ in json.loads(chunks[0]["source_ranges"]):
            assert chunks[0]["content"][a:b] == text[raw:raw + b - a]
        for c in chunks[1:]:
            assert text[c["char_start"]:c["char_end"]] == c["content"] == c["evidence_text"]
        direct = list(rag.execute("SELECT * FROM chunk_nodes"))
        assert len(direct) == 2
        for r in direct:
            assert r["char_start"] == text.rindex(r["evidence_text"])
            assert text[r["char_start"]:r["char_end"]] == r["evidence_text"]
        assert {r[0] for r in rag.execute("SELECT weight FROM section_nodes")} == {0.5}
    assert anchors(ingestor.paths, nodes["Alpha"]) == {
        chunks[0]["chunk_id"]: 1.0, chunks[1]["chunk_id"]: 0.5,
    }
    assert not anchors(ingestor.paths, nodes["Ghost"])


@pytest.mark.parametrize("mode", ["fixed", "llm", "hierarchical", "semantic_hierarchical"])
def test_chunk_modes_are_half_open_and_handle_repeated_text(mode):
    text = "   😀重复\r\n" + "字 " * 350 + "\n\n   😀重复\r\n" + "字 " * 350 + "  "
    boundary = text.index("\n\n") + 2
    with patch("core.documents.chunker.engine._llm_chunk_ranges",
               return_value=[(0, boundary), (boundary, len(text))]):
        chunks = document_chunks(text, settings=AppConfig(chunking_mode=mode))
    assert len(chunks) >= 2
    for c in chunks:
        assert text[c.char_start:c.char_end] == c.content
    assert chunks[0].char_start == 3


def test_generated_text_repeated_quote_and_joined_fragments_have_no_position():
    text = source_text("甲<!--secret-->乙 ![tag](a.png) 同词 同词")
    sections = Sections(text)
    for quote in ["甲乙", "secret", "图片", "同词", ""]:
        assert sections.mention(quote, 1) == (None, None, None, None, "document", None)


def test_sanitizer_offsets_map_every_unchanged_code_point():
    # Expected runs are independent of regex matches; None means unchanged.
    pieces = [
        ("中文😀é\r\n", None), ("<script>1</script><style>2</style>", ""),
        ("<!--甲--><!--乙-->", ""), ("重复", None), (chr(65532) + chr(65534) + chr(65535), ""),
        ("重复", None), ("![图](a.png)", "[图片：图]"), ("![图][b]", "[图片：图]"),
        ('<img alt="猫"/>', "[图片：猫]"), ("<video>视频</video>", "[媒体内容已清理]"),
        ("data:image/png;base64,abc", "[二进制内容已清理]"), ("\r\n", None),
        ("a" * 2100 + "\r\n", None),  # long-line replacement returns its input
        ("AbcDef0123456789+/" * 130 + "\r", "[二进制内容已清理]"),
        ("\n", None), ("中文" * 1070 + "\r\n尾", None),
    ]
    raw = clean = ""
    expected = []
    for original, replacement in pieces:
        if replacement is None:
            expected.extend(range(len(raw), len(raw) + len(original)))
            clean += original
        else:
            expected.extend([-1] * len(replacement))
            clean += replacement
        raw += original
    offsets = array("q")
    assert sanitize_knowledge_markdown(raw, offsets=offsets) == clean == source_text(raw)
    assert offsets.tolist() == expected
    sections = Sections(source_text(raw))
    for index, (char, offset) in enumerate(zip(clean, expected, strict=True)):
        assert sections.offset(index) == offset
        if offset >= 0:
            assert raw[offset] == char
    assert source_text("<!--空--><script>空</script>") == ""
    assert Sections(source_text("中文😀")).offset(2) == 2


def test_legacy_replay_and_external_writer_queue(tmp_path):
    paths = get_database_paths(tmp_path)
    paths.graph_dir.mkdir()
    paths.rag_dir.mkdir()
    with closing(sqlite3.connect(paths.graph_db)) as db, db:
        db.executescript(GRAPH_SCHEMA)
        db.execute("INSERT INTO nodes(node_id,keyword,summary) VALUES('n','Ｓtraße','图谱')")
        db.execute("""INSERT INTO entity_mentions
            (mention_id,source_id,content_hash,local_id,keyword,summary,evidence,created_at)
            VALUES('m','s','h','a','A','','quote','now')""")
    with closing(sqlite3.connect(paths.rag_db)) as db, db:
        db.executescript(RAG_SCHEMA)
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('c','s','quote')")
        db.execute("INSERT INTO chunk_nodes VALUES('c','n')")
    assert not anchors(paths, "n")
    initialize_databases(tmp_path, AppConfig())
    for _ in range(2):
        _ensure_evidence(paths.graph_db, graph=True)
        _ensure_evidence(paths.rag_db, graph=False)
        with closing(connect_graph(paths)) as db:
            assert tuple(db.execute("SELECT normalized_term,node_id FROM node_terms").fetchone()) == (
                "strasse", "n")
            row = db.execute("SELECT * FROM entity_mentions").fetchone()
            assert row["evidence"] == "quote" and row["evidence_type"] == "legacy"
            assert row["char_start"] is None and row["evidence_text"] is None
        with closing(connect_rag(paths)) as db:
            assert tuple(db.execute("""
                SELECT chunk_id,node_id,evidence_type,weight,char_start FROM chunk_nodes
            """).fetchone()) == ("c", "n", "legacy", 0.1, None)
            assert not db.execute("PRAGMA foreign_key_check").fetchall()
        assert not anchors(paths, "n")
    with closing(sqlite3.connect(paths.graph_db)) as db, db:
        db.execute("UPDATE nodes SET keyword='After' WHERE node_id='n'")
        assert db.execute("SELECT count(*) FROM node_terms_pending").fetchone()[0] == 1
    _ensure_evidence(paths.graph_db, graph=True)
    with closing(connect_graph(paths)) as db:
        assert db.execute("SELECT normalized_term FROM node_terms").fetchone()[0] == "after"
        assert db.execute("SELECT count(*) FROM node_terms_pending").fetchone()[0] == 0


@pytest.mark.parametrize("text, expected", [("version-one", 0), ("version-one Alpha Beta", 2)])
def test_tools_do_not_upgrade_a_document_or_invent_a_relation(tmp_path, text, expected):
    from test_phase4 import _versioned_tool_graph

    folder = tmp_path / "external"
    folder.mkdir()
    (folder / "doc.md").write_text(text, encoding="utf-8")
    ingestor = Ingestor(tmp_path / "data", folder,
                        settings=_settings(tmp_path, graph_build_mode="tools"), embedder=_embedding)
    with patch("core.ingest.graph_build.chat_with_tools", side_effect=_versioned_tool_graph):
        assert ingestor.ingest(mode="both")["failed"] == 0
    with closing(connect_graph(ingestor.paths)) as db:
        assert db.execute("SELECT count(*) FROM document_nodes").fetchone()[0] == 2
        assert db.execute("""
            SELECT count(*) FROM entity_mentions WHERE evidence_type='direct'
        """).fetchone()[0] == expected
        assert tuple(db.execute("""
            SELECT evidence_type,char_start,evidence_text FROM relation_mentions
        """).fetchone()) == ("document", None, None)
    with closing(connect_rag(ingestor.paths)) as db:
        assert db.execute("SELECT count(*) FROM chunk_nodes").fetchone()[0] == expected


def test_overlaps_exclude_ambiguous_and_partial_ascii_names():
    from core.graph.evidence import direct_links

    patterns = {
        "A": {("one", None, 1.0)},
        "LongName": {("two", None, 1.0)},
        "Alias": {("one", None, 1.0), ("two", None, 1.0)},
    }
    chunks = [
        dict(chunk_id="1", content="Alias LongName", char_start=0, section_id=None,
             source_ranges=None),
        dict(chunk_id="2", content="LongName here", char_start=6, section_id=None,
             source_ranges=None),
    ]
    assert list(direct_links(chunks, patterns)) == [
        (key, "two", None, 6, 14, "LongName", 1.0) for key in ("1", "2")
    ]


def test_evidence_scope_changes_cache_even_with_identical_ids(tmp_path):
    from core.retrieval.cache.keys import compute_state_hash

    config = AppConfig()
    paths = initialize_databases(tmp_path, config)
    with closing(connect_rag(paths)) as db:
        with db:
            db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('c','s','Alpha')")
            db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES('c','a')")
        before = compute_state_hash(paths, config)
        with db:
            db.execute("""
                UPDATE chunk_nodes SET evidence_type='direct', weight=1.0,
                char_start=0, char_end=5, evidence_text='Alpha'
            """)
        assert compute_state_hash(paths, config) != before


def test_unranked_postings_replay_before_node_updates(tmp_path):
    paths = get_database_paths(tmp_path)
    paths.graph_dir.mkdir()
    with closing(sqlite3.connect(paths.graph_db)) as db, db:
        db.executescript(GRAPH_SCHEMA)
        db.executescript("""
            CREATE TABLE node_grams(gram TEXT, descriptive INTEGER, node_id TEXT,
                PRIMARY KEY(gram, descriptive, node_id)) WITHOUT ROWID;
            CREATE TABLE node_terms_pending(node_id TEXT PRIMARY KEY) WITHOUT ROWID;
            CREATE TRIGGER node_terms_priority AFTER UPDATE OF ref_count,weight ON nodes
            BEGIN UPDATE node_grams SET refs=NEW.ref_count WHERE node_id=NEW.node_id; END;
            INSERT INTO nodes(node_id,keyword,summary,ref_count) VALUES('n','Alpha','中文介绍',4);
        """)
    initialize_databases(tmp_path, AppConfig())
    with closing(connect_graph(paths)) as db:
        assert tuple(db.execute("""
            SELECT refs,priority,sort_name FROM node_grams WHERE descriptive=1 AND gram='中文'
        """).fetchone()) == (4, 1.0, "Alpha")
        assert not db.execute("SELECT * FROM node_terms_pending").fetchall()


@pytest.fixture
def ready_source(tmp_path):
    settings = _settings(tmp_path)
    paths = initialize_databases(tmp_path / "data", settings)
    with closing(connect_sources(paths)) as db, db:
        db.execute("""
            INSERT INTO sources(source_id, original_path, relative_path, path_hash,
                content_hash, graph_hash, rag_hash, graph_status, rag_status, exists_status)
            VALUES('s','doc.md','doc.md','p','h','h','h','ready','ready','active')
        """)
    with closing(connect_graph(paths)) as db, db:
        db.executemany("""
            INSERT INTO nodes(node_id, keyword, summary, aliases, weight, ref_count)
            VALUES(?, ?, 'summary', ?, ?, 1)
        """, [("keep", "Alpha", '["Alias"]', 1.0), ("old", "Alias", "[]", 0.6)])
        db.executemany("INSERT INTO node_sources VALUES(?,'s','h',1,NULL)", [("keep",), ("old",)])
    return paths, settings


def test_organizer_conflicts_move_whole_evidence_rows(ready_source):
    paths, settings = ready_source
    # (keep confidence, old confidence, winning node); None = unlocated legacy.
    cases = [(None, 0.4, "old"), (0.4, None, "keep"), (0.8, 0.8, "keep"),
             (0.5, 0.9, "old"), (0.9, 0.5, "keep")]
    expected = []
    with closing(connect_rag(paths)) as db, db:
        for i, (left, right, winner) in enumerate(cases):
            chunk, offset = f"c{i}", i * 40
            db.execute("""
                INSERT INTO chunks(chunk_id, source_id, content_hash, content, char_start)
                VALUES(?, 's', 'h', 'Alpha Alias', ?)
            """, (chunk, offset))
            for node, confidence, name, start in (
                ("keep", left, "Alpha", offset), ("old", right, "Alias", offset + 6),
            ):
                if confidence is None:
                    db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES(?,?)", (chunk, node))
                    continue
                evidence = (f"h:{start}", start, start + 5, name, confidence, "direct", 1.0)
                db.execute("""
                    INSERT INTO chunk_nodes(chunk_id,node_id,section_id,char_start,char_end,
                        evidence_text,confidence,evidence_type,weight) VALUES(?,?,?,?,?,?,?,?,?)
                """, (chunk, node, *evidence))
                if node == winner:
                    expected.append((chunk, "keep", *evidence))
    result = GraphOrganizer(paths.data_dir, settings=settings).organize(use_llm=False)
    assert result["merged_nodes"] == 1 and result["chunk_links"] == len(cases)
    with closing(connect_rag(paths)) as db:
        assert list(map(tuple, db.execute("""
            SELECT chunk_id,node_id,section_id,char_start,char_end,evidence_text,
                   confidence,evidence_type,weight FROM chunk_nodes ORDER BY chunk_id
        """))) == expected
        assert {r[0] for r in db.execute("SELECT section_id FROM section_nodes")} == {
            row[2] for row in expected
        }


def test_prune_does_not_expand_and_targeted_repair_is_atomic(ready_source):
    paths, settings = ready_source
    with closing(connect_rag(paths)) as db, db:
        db.executemany("""
            INSERT INTO chunks(chunk_id,source_id,content_hash,content,char_start)
            VALUES(?,'s',?,?,?)
        """, [("a", "h", "Alpha", 0), ("b", "h", "Alias", 8),
              ("c", "h", "unrelated", 16), ("d", "stale", "Alpha", 0)])
        db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES('d','keep')")
    result = GraphOrganizer(paths.data_dir, settings=settings).organize(use_llm=False)
    assert result["merged_nodes"] == 1 and result["chunk_links"] == 0
    with pytest.raises(ValueError, match="只读"):
        repair_chunk_nodes_for_source(replace(paths, read_only=True), "s")
    with closing(connect_rag(paths)) as db, db:
        db.execute("""
            CREATE TRIGGER fail_repair BEFORE INSERT ON chunk_nodes
            WHEN EXISTS(SELECT 1 FROM chunk_nodes)
            BEGIN SELECT RAISE(ABORT, 'interrupted'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="interrupted"):
        repair_chunk_nodes_for_source(paths, "s")
    with closing(connect_rag(paths)) as db, db:
        assert not db.execute("SELECT 1 FROM chunk_nodes").fetchone()
        db.execute("DROP TRIGGER fail_repair")
    assert repair_chunk_nodes_for_source(paths, "s") == 2
    with closing(connect_rag(paths)) as db, db:
        db.execute("UPDATE chunk_nodes SET confidence=0.7 WHERE chunk_id='a'")
        db.execute("DELETE FROM chunk_nodes WHERE chunk_id='b'")
    assert repair_chunk_nodes_for_source(paths, "s") == 1
    assert repair_chunk_nodes_for_source(paths, "s") == 0
    with closing(connect_rag(paths)) as db:
        assert list(map(tuple, db.execute("""
            SELECT chunk_id,node_id,char_start,evidence_text,confidence
            FROM chunk_nodes ORDER BY chunk_id
        """))) == [("a", "keep", 0, "Alpha", 0.7), ("b", "keep", 8, "Alias", 1.0)]
    with closing(connect_sources(paths)) as db, db:
        db.execute("UPDATE sources SET graph_hash='other'")
    with pytest.raises(ValueError, match="版本不一致"):
        repair_chunk_nodes_for_source(paths, "s")


def test_hybrid_weights_are_candidate_only_and_take_max_across_batches(tmp_path):
    config = AppConfig(hybrid_enhancement_factor=1.8)
    paths = initialize_databases(tmp_path, config)
    graph, rag = Mock(), Mock()
    graph.paths = rag.paths = paths
    engine = HybridEngine(settings=config, graph_engine=graph, rag_engine=rag)
    with closing(connect_rag(paths)) as db, db:
        db.executemany('''
            INSERT INTO chunks(chunk_id,source_id,content_hash,section_id,content)
            VALUES(?,?,?,?,'x')
        ''', [
            ("outside", "s", "v", None), ("direct", "s", "v", "h:0"),
            ("section", "s", "v", "h:0"), ("legacy", "s", "v", "h:1"),
            ("doc", "s", "v", "h:2"), ("wrong-version", "s", "old", "h:0"),
            ("wrong-source", "t", "v", "h:0"), ("unmatched", "s", "v", None),
        ])
        db.executemany('''
            INSERT INTO chunk_nodes(chunk_id,node_id,section_id,evidence_type,weight,char_start,char_end,evidence_text)
            VALUES(?,?,?,'direct',1,0,1,'x')
        ''', [
            ("outside", "a", "h:0"), ("outside", "b", "h:0"),
            ("direct", "z", "h:0"), ("unmatched", "other", None),
        ])
        db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES('legacy','a')")
        db.execute("INSERT INTO chunk_nodes(chunk_id,node_id,evidence_type) VALUES('doc','a','document')")
        assert [r[0] for r in db.execute("SELECT weight FROM chunk_nodes WHERE node_id='a' AND chunk_id!='outside'")] == [0.1, 0.1]

    nodes = ["a", "b", *(f"f{i}" for i in range(198))]
    rag.search_entities.return_value = rag.search_communities.return_value = []
    graph.query.return_value = {
        "hit_nodes": [{"node_id": n} for n in nodes], "expanded_nodes": [{"node_id": "z"}],
    }
    candidates = {"direct", "section", "legacy", "doc", "wrong-version", "wrong-source", "unmatched"}
    # 第一批只有跨章切片的两条章节路径，第二批才带来更强的 direct。
    assert engine._candidate_anchors(candidates, set(nodes)) == {"direct": 0.5, "section": 0.5}
    events = []

    def recall(query, **kwargs):
        events.append("candidates")
        assert kwargs["score_multipliers"](candidates) == {"direct": 1.8, "section": 1.4}
        return {"results": []}

    def connect(paths):
        events.append("join")
        return connect_rag(paths)

    rag.query.side_effect = recall
    with (
        patch("core.retrieval.hybrid.connect_rag", side_effect=connect),
        patch.object(engine, "_anchor_weights", side_effect=AssertionError("不得预取锚点")),
        patch.object(engine, "get_anchored_chunk_ids", side_effect=AssertionError("不得预取锚点")),
    ):
        assert engine.query("x")["rag"] == {"results": []}
    assert events == ["candidates", "join"]
    assert engine._candidate_anchors(set(), {"a"}) == {}
    assert engine._candidate_anchors(candidates, set()) == {}


def test_unlocated_direct_label_cannot_boost_itself_or_peers(tmp_path):
    paths = initialize_databases(tmp_path, AppConfig())
    with closing(connect_rag(paths)) as db, db:
        db.executemany("""
            INSERT INTO chunks(chunk_id,source_id,content_hash,section_id,content)
            VALUES(?,'s','v','h:0','Alpha')
        """, [(key,) for key in ("missing", "empty", "reversed", "peer")])
        db.executemany("""
            INSERT INTO chunk_nodes(chunk_id,node_id,section_id,evidence_type,weight,
                                    char_start,char_end,evidence_text)
            VALUES(?,'n','h:0','direct',1,?,?,?)
        """, [("missing", None, None, "Alpha"), ("empty", 0, 5, ""), ("reversed", 5, 0, "Alpha")])
    assert not anchors(replace(paths, read_only=True), "n")
    with closing(connect_rag(paths)) as db:
        assert not db.execute("SELECT * FROM section_nodes").fetchall()


def test_read_only_rag_hash_handles_partial_schema_without_pragma(tmp_path):
    from core.retrieval.cache.keys import _compute_state_hash_uncached

    paths = replace(get_database_paths(tmp_path), read_only=True)
    paths.rag_dir.mkdir()
    with closing(sqlite3.connect(paths.rag_db)) as db, db:
        db.executescript(RAG_SCHEMA)
        db.execute("ALTER TABLE chunk_nodes ADD COLUMN evidence_type TEXT DEFAULT 'legacy'")
        db.execute("INSERT INTO chunks(chunk_id,source_id,content) VALUES('c','s','x')")
        db.execute("INSERT INTO chunk_nodes(chunk_id,node_id) VALUES('c','n')")

    def no_pragma(paths):
        db = connect_rag(paths)
        db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_PRAGMA else sqlite3.SQLITE_OK)
        return db

    before = paths.rag_db.read_bytes()
    with patch("core.retrieval.cache.keys.connect_rag", side_effect=no_pragma):
        assert _compute_state_hash_uncached(paths, AppConfig())
    assert not anchors(paths, "n")
    assert paths.rag_db.read_bytes() == before
