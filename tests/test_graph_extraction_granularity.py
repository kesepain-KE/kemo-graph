from __future__ import annotations

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from core.settings import AppConfig
from core.storage import read_graph_meta
from core.graph import DraftEntity, DraftRelation, GraphDraft
from core.ingest import Ingestor
from core.documents.errors import IngestError
from core.ingest.graph_build import _DraftNodeIndex, _match_or_create_draft_node, _sparsify_graph_relations
from core.storage.schema import GRAPH_SCHEMA


class DraftNodeIndexTests(unittest.TestCase):
    def test_tags_are_validated_only_for_a_unique_match(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(GRAPH_SCHEMA)
            db.executemany(
                "INSERT INTO nodes(node_id, keyword, summary, aliases, tags) VALUES (?, ?, '', ?, ?)",
                [("bad", "其他", '["同名"]', "not-json"), ("ok", "目标", '["同名","别名"]', '["原标签"]')],
            )
            index = _DraftNodeIndex(db)

            def match(keyword: str) -> str:
                entity = DraftEntity("n", keyword, "摘要", (), ("新标签",), 0.9, "证据")
                return _match_or_create_draft_node(db, entity, node_index=index)

            self.assertEqual(match("别名"), "ok")
            self.assertEqual(match("目标"), "ok")
            self.assertIn("原标签", db.execute("SELECT tags FROM nodes WHERE node_id='ok'").fetchone()[0])
            self.assertNotIn(match("同名"), {"bad", "ok"})
            with self.assertRaisesRegex(IngestError, r"nodes\.tags.*node_id=bad"):
                match("其他")

    def test_invalid_aliases_still_reject_index_creation(self) -> None:
        with closing(sqlite3.connect(":memory:")) as db:
            db.row_factory = sqlite3.Row
            db.executescript(GRAPH_SCHEMA)
            db.execute("INSERT INTO nodes(node_id,keyword,summary,aliases) VALUES('bad','其他','','broken')")
            with self.assertRaisesRegex(IngestError, r"nodes\.aliases.*node_id=bad"):
                _DraftNodeIndex(db)


class GraphExtractionGranularityTests(unittest.TestCase):
    def test_large_profile_filters_weak_and_overdense_relations(self) -> None:
        entities = tuple(
            DraftEntity(f"n{index}", f"概念{index}", "摘要", (), (), 0.9, "证据")
            for index in range(2)
        )
        draft = GraphDraft(
            entities,
            tuple(
                DraftRelation("n0", f"关系{index}", "n1", weight, "证据")
                for index, weight in enumerate((0.99, 0.95, 0.9, 0.85, 0.79))
            ),
        )

        sparse = _sparsify_graph_relations(draft, "large")

        self.assertEqual(len(sparse.relations), 3)
        self.assertEqual(
            [relation.evidence_weight for relation in sparse.relations],
            [0.99, 0.95, 0.9],
        )

    def test_granularity_scales_the_existing_chunk_size_without_breaking_old_config(self) -> None:
        default = AppConfig()
        self.assertEqual(default.graph_extract_granularity, "large")
        self.assertEqual(default.effective_graph_extract_chunk_size(), 24000)
        base = AppConfig(
            graph_extract_chunk_size=12000,
            graph_extract_granularity="medium",
        )
        self.assertEqual(base.effective_graph_extract_chunk_size(), 12000)
        self.assertEqual(
            AppConfig(
                graph_extract_chunk_size=12000,
                graph_extract_granularity="fine",
            ).graph_extract_granularity,
            "small",
        )
        self.assertEqual(
            AppConfig(
                graph_extract_chunk_size=12000,
                graph_extract_granularity="coarse",
            ).graph_extract_granularity,
            "large",
        )
        self.assertEqual(
            AppConfig(
                graph_extract_chunk_size=12000,
                graph_extract_granularity="small",
            ).effective_graph_extract_chunk_size(),
            6000,
        )
        self.assertEqual(
            AppConfig(
                graph_extract_chunk_size=12000,
                graph_extract_granularity="large",
            ).effective_graph_extract_chunk_size(),
            24000,
        )

    def test_tools_mode_extracts_long_documents_in_configured_sections(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            external = root / "external" / "markdown"
            external.mkdir(parents=True)
            document = external / "long.md"
            document.write_text(
                "# 第一节\n\n" + "甲" * 2400 + "\n\n"
                "# 第二节\n\n" + "乙" * 2400,
                encoding="utf-8",
            )
            settings = AppConfig(
                graph_build_mode="tools",
                graph_extract_granularity="small",
                graph_extract_chunk_size=2000,
                log_dir=str(root / "log"),
            )
            ingestor = Ingestor(root / "data", external, settings=settings)

            def finish_section(*, system, user, tools, tool_handler, **kwargs):
                del user, tools, kwargs
                self.assertIn('"section_count"', system)
                self.assertIn('"max_entities"', system)
                self.assertIn('"max_relations"', system)
                self.assertIn("summary", system)
                tool_handler("finish", {})
                return "done"

            with patch(
                "core.ingest.graph_build.chat_with_tools", side_effect=finish_section
            ) as chat:
                result = ingestor.ingest(mode="graph")

            self.assertEqual(result["graph_updated"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertGreaterEqual(chat.call_count, 2)
            self.assertTrue(
                all(
                    len(call.kwargs["user"]) <= 2000
                    for call in chat.call_args_list
                )
            )
            self.assertTrue(
                all(
                    call.kwargs["parallel_tool_calls"] is True
                    for call in chat.call_args_list
                )
            )

    def test_structured_mode_receives_coarse_budget_schema_and_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            external = root / "external" / "markdown"
            external.mkdir(parents=True)
            (external / "coarse.md").write_text(
                "# 主题\n\n这是一个稳定主题及其主要对象的说明。",
                encoding="utf-8",
            )
            settings = AppConfig(
                graph_build_mode="structured",
                graph_extract_granularity="large",
                graph_extract_chunk_size=12000,
                log_dir=str(root / "log"),
            )
            ingestor = Ingestor(root / "data", external, settings=settings)
            payload = {
                "schema_version": "1.0",
                "entities": [
                    {
                        "local_id": "n1",
                        "keyword": "稳定主题",
                        "summary": "文档中反复说明的核心主题。",
                        "aliases": [],
                        "tags": ["主题"],
                        "evidence_weight": 0.9,
                        "evidence": "稳定主题",
                    }
                ],
                "relations": [],
            }
            with patch("core.ingest.graph_build.chat_structured", return_value=payload) as chat:
                result = ingestor.ingest(mode="graph")

            self.assertEqual(result["failed"], 0)
            self.assertEqual(chat.call_count, 1)
            system_prompt = chat.call_args.args[0]
            schema = chat.call_args.args[2]
            self.assertIn('"extract_granularity": "large"', system_prompt)
            self.assertIn('"max_entities": 12', system_prompt)
            self.assertIn('"max_relations": 16', system_prompt)
            self.assertTrue(any(word in system_prompt for word in ("碎片", "示例", "单步")))
            self.assertEqual(schema["properties"]["entities"]["maxItems"], 12)
            self.assertEqual(schema["properties"]["relations"]["maxItems"], 16)

    def test_tools_mode_enforces_the_coarse_entity_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            external = root / "external" / "markdown"
            external.mkdir(parents=True)
            (external / "budget.md").write_text(
                "# 稳定主题\n\n只保留少量核心概念。",
                encoding="utf-8",
            )
            settings = AppConfig(
                graph_build_mode="tools",
                graph_extract_granularity="large",
                log_dir=str(root / "log"),
            )
            ingestor = Ingestor(root / "data", external, settings=settings)
            errors: list[str] = []

            def over_budget(*, tool_handler, **kwargs):
                del kwargs
                for index in range(20):
                    try:
                        tool_handler(
                            "add_entity",
                            {
                                "keyword": f"概念{index}",
                                "summary": "用于验证预算的稳定概念。",
                                "aliases": [],
                                "tags": [],
                            },
                        )
                    except Exception as exc:
                        errors.append(str(exc))
                        break
                tool_handler("finish", {})
                return "done"

            with patch("core.ingest.graph_build.chat_with_tools", side_effect=over_budget):
                result = ingestor.ingest(mode="graph")

            self.assertEqual(result["failed"], 0)
            self.assertTrue(any("budget_exhausted" in message for message in errors))
            db = sqlite3.connect(ingestor.paths.graph_db)
            try:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM nodes").fetchone()[0], 12)
            finally:
                db.close()

    def test_changing_graph_profile_marks_built_sources_pending(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            external = root / "external" / "markdown"
            external.mkdir(parents=True)
            (external / "profile.md").write_text("# 主题\n\n核心说明。", encoding="utf-8")
            first_settings = AppConfig(
                graph_build_mode="tools",
                graph_extract_granularity="small",
                log_dir=str(root / "log"),
            )
            first_ingestor = Ingestor(root / "data", external, settings=first_settings)
            with patch("core.ingest.graph_build.chat_with_tools") as chat:
                chat.side_effect = lambda *, tool_handler, **kwargs: (
                    tool_handler("finish", {})
                )
                first = first_ingestor.ingest(mode="graph")
            self.assertEqual(first["failed"], 0)

            second_settings = first_settings.model_copy(
                update={"graph_extract_granularity": "large"}
            )
            second_ingestor = Ingestor(root / "data", external, settings=second_settings)
            scan = second_ingestor.scan_sources()

            self.assertEqual(len(scan.changed_source_ids), 1)
            connection = sqlite3.connect(second_ingestor.paths.sources_db)
            try:
                status = connection.execute(
                    "SELECT graph_status FROM sources"
                ).fetchone()[0]
            finally:
                connection.close()
            self.assertEqual(status, "pending")

    def test_failed_scan_does_not_publish_new_graph_signature(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            external = root / "external" / "markdown"
            external.mkdir(parents=True)
            (external / "one.md").write_text("# 主题\n\n说明。", encoding="utf-8")
            first_settings = AppConfig(
                graph_build_mode="tools",
                graph_extract_granularity="small",
                max_documents=1,
                log_dir=str(root / "log"),
            )
            first = Ingestor(root / "data", external, settings=first_settings)
            with patch("core.ingest.graph_build.chat_with_tools") as chat:
                chat.side_effect = lambda *, tool_handler, **kwargs: tool_handler("finish", {})
                self.assertEqual(first.ingest(mode="graph")["failed"], 0)
            old_signature = read_graph_meta(first.paths)["extraction_signature"]

            (external / "two.md").write_text("# 第二主题\n\n说明。", encoding="utf-8")
            second_settings = first_settings.model_copy(
                update={"graph_extract_granularity": "large"}
            )
            second = Ingestor(root / "data", external, settings=second_settings)
            with self.assertRaisesRegex(Exception, "超过配置上限"):
                second.scan_sources()

            self.assertEqual(
                read_graph_meta(second.paths)["extraction_signature"],
                old_signature,
            )


if __name__ == "__main__":
    unittest.main()
