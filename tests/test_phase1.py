"""Phase 1 基础设施验收测试。"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from collections import OrderedDict
import yaml
from pathlib import Path
from unittest.mock import patch

from core.settings import AppConfig
from core.settings import ConfigLoadError
from core.settings import load_config
from core.settings import write_config
from core.storage import initialize_databases
from core.storage import schema
from core.storage import read_graph_meta, read_rag_meta, write_graph_meta, write_rag_meta
from core.documents import FileMapStore


class ConfigTests(unittest.TestCase):
    def test_missing_config_is_created_with_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            config_path = Path(temporary_dir) / "config" / "config.yaml"
            settings = load_config(config_path=config_path)

            self.assertTrue(config_path.exists())
            self.assertEqual(settings.max_query_depth, 5)
            self.assertEqual(settings.models.embedding_dimensions, 4096)
            self.assertEqual(
                yaml.safe_load(config_path.read_text(encoding="utf-8")),
                AppConfig().model_dump(mode="json"),
            )

    def test_missing_and_invalid_values_fall_back_independently(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            config_path = Path(temporary_dir) / "config.yaml"
            config_path.write_text(
                yaml.safe_dump(
                    {
                        "max_query_depth": 99,
                        "default_top_k": 25,
                        "models": {"embedding_dimensions": -1},
                        "graph_tool_max_iterations": 0,
                        "log_level": "TRACE",
                        "kemo": {
                            "protocol_version": "2.0",
                            "request_timeout": 10,
                        },
                    }
                ),
                encoding="utf-8",
            )

            settings = load_config(config_path=config_path)

            self.assertEqual(settings.max_query_depth, 5)
            self.assertEqual(settings.default_top_k, 25)
            self.assertEqual(settings.models.embedding_dimensions, 4096)
            self.assertEqual(
                settings.models.embedding,
                "siliconflow-Qwen-Qwen3-VL-Embedding-8B",
            )
            self.assertEqual(settings.kemo.api_key_env, "KEMO_API_KEY")
            self.assertEqual(settings.kemo.api_key, "")
            self.assertEqual(settings.graph_tool_max_iterations, 40)
            self.assertEqual(settings.log_level, "INFO")
            self.assertEqual(settings.kemo.protocol_version, "2.0")
            self.assertEqual(settings.kemo.request_timeout, 900)

    def test_legacy_provider_sections_are_migrated_without_being_exported(self) -> None:
        settings = AppConfig.model_validate(
            {
                "kemo": {
                    "base_url": "https://gateway.test",
                    "api_key_env": "ONE_KEY",
                },
                "llm_api": {"model": "legacy-llm"},
                "embedding_api": {
                    "model": "legacy-embedding",
                    "dimensions": 8,
                },
                "rerank_api": {"model": "legacy-rerank"},
            }
        )

        self.assertEqual(settings.models.llm, "legacy-llm")
        self.assertEqual(settings.models.embedding, "legacy-embedding")
        self.assertEqual(settings.models.embedding_dimensions, 8)
        self.assertEqual(settings.models.rerank, "legacy-rerank")
        exported = settings.model_dump(mode="json")
        self.assertNotIn("llm_api", exported)
        self.assertNotIn("embedding_api", exported)
        self.assertNotIn("rerank_api", exported)

    def test_yaml_runtime_paths_and_environment_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            config_path = root / "config.yaml"
            config_path.write_text(
                "data_dir: custom-data\nexternal_dir: custom-markdown\n"
                "web:\n  host: 0.0.0.0\n  port: 8123\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {}, clear=True):
                settings = load_config(config_path)
                self.assertEqual(
                    settings.resolve_data_dir(root), (root / "custom-data").resolve()
                )
                self.assertEqual(
                    settings.resolve_external_dir(root),
                    (root / "custom-markdown").resolve(),
                )
                self.assertEqual(settings.web.host, "0.0.0.0")
                self.assertEqual(settings.web.port, 8123)
            with patch.dict(os.environ, {"KEMO_GRAPH_DATA_DIR": "override-data"}):
                self.assertEqual(settings.resolve_data_dir(root), (root / "override-data").resolve())

    def test_yaml_round_trip_keeps_unicode_time_and_string_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "config.yaml"
            settings = AppConfig(
                data_dir="知识库/数据",
                summary_trigger_time="03:00",
                kemo={"api_key": "0123: # literal", "base_url": "https://gateway.test"},
                query_planning={"mode": "off"},
            )
            write_config(path, settings)
            self.assertEqual(load_config(path).model_dump(), settings.model_dump())
            self.assertIn("知识库", path.read_text(encoding="utf-8"))

    def test_invalid_yaml_and_non_mapping_are_rejected_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            path = Path(temporary_dir) / "config.yaml"
            for content in ("kemo: [secret-value", "- not-a-mapping", "!!python/object:os.system {}"):
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(ConfigLoadError) as caught:
                    load_config(path)
                self.assertNotIn("secret-value", str(caught.exception))
                self.assertEqual(path.read_text(encoding="utf-8"), content)
            with self.assertRaises(ConfigLoadError):
                load_config(path.with_suffix(".json"))


class DatabaseTests(unittest.TestCase):
    def test_schema_cache_evicts_least_recently_used_identity(self) -> None:
        with tempfile.TemporaryDirectory() as directory, patch.object(
            schema, "_INITIALIZED_DB_IDS", OrderedDict()
        ), patch.object(schema, "_SCHEMA_CACHE_MAX_ENTRIES", 2):
            first, second, third = [Path(directory) / name for name in ("a.db", "b.db", "c.db")]
            for path in (first, second, third):
                path.write_bytes(b"test")
            schema._mark_db_schema_initialized(first)
            schema._mark_db_schema_initialized(second)
            self.assertTrue(schema._is_db_schema_initialized(first))
            schema._mark_db_schema_initialized(third)
            self.assertFalse(schema._is_db_schema_initialized(second))
            self.assertTrue(schema._is_db_schema_initialized(first))
            self.assertTrue(schema._is_db_schema_initialized(third))
            schema._mark_db_schema_initialized(first)
            schema._mark_db_schema_initialized(second)
            self.assertFalse(schema._is_db_schema_initialized(third))
            self.assertEqual(len(schema._INITIALIZED_DB_IDS), 2)

    def test_initialization_creates_all_schemas_and_meta(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            paths = initialize_databases(temporary_dir, AppConfig())
            initialize_databases(temporary_dir, AppConfig())  # 幂等验收

            self.assertEqual(
                _table_names(paths.sources_db),
                {"sources", "source_build_steps", "maintenance_jobs", "maintenance_job_events"},
            )
            self.assertEqual(
                _table_names(paths.graph_db),
                {
                    "nodes",
                    "node_sources",
                    "edges",
                    "edge_sources",
                    "groups",
                    "group_nodes",
                    "entity_mentions",
                    "relation_mentions",
                    "mention_nodes",
                    "node_terms",
                    "node_grams",
                    "node_terms_pending",
                    "fact_versions",
                    "fact_status_events",
                },
            )
            self.assertEqual(
                _table_names(paths.rag_db),
                {
                    "chunks",
                    "chunk_nodes",
                    "embeddings",
                    "entity_embeddings",
                    "community_embeddings",
                    "chunk_fts_v1",
                    "chunk_simple", "chunk_simple_data", "chunk_simple_idx",
                    "chunk_simple_docsize", "chunk_simple_config",
                    "chunk_trigram", "chunk_trigram_data", "chunk_trigram_idx",
                    "chunk_trigram_docsize", "chunk_trigram_config",
                    "chunk_short", "chunk_short_data", "chunk_short_idx", "chunk_short_config",
                },
            )
            self.assertIn(
                "has_entity_embedding",
                _column_names(paths.graph_db, "nodes"),
            )
            self.assertEqual(
                _column_names(paths.sources_db, "sources"),
                {
                    "source_id",
                    "original_path",
                    "library_path",
                    "relative_path",
                    "path_hash",
                    "content_hash",
                    "graph_hash",
                    "rag_hash",
                    "graph_status",
                    "rag_status",
                    "exists_status",
                    "origin_hash",
                    "origin_size",
                    "origin_modified_at",
                    "source_uri",
                    "source_type",
                    "source_revision",
                    "source_updated_at",
                    "source_metadata_json",
                    "external_content_hash",
                    "last_synced_at",
                    "created_at",
                    "updated_at",
                },
            )
            self.assertEqual(
                _column_names(paths.graph_db, "edges"),
                {
                    "edge_id",
                    "source_node_id",
                    "relation",
                    "target_node_id",
                    "weight",
                    "support_count",
                    "created_at",
                },
            )
            self.assertEqual(
                _column_names(paths.rag_db, "embeddings"),
                {
                    "vector_id",
                    "chunk_id",
                    "source_id",
                    "vector_blob",
                    "dimensions",
                    "model_name",
                    "vector_space_id",
                    "created_at",
                },
            )

            self.assertEqual(
                _index_names(paths.sources_db),
                {
                    "idx_sources_path_hash",
                    "idx_sources_graph_status",
                    "idx_sources_rag_status",
                    "idx_sources_exists_rel",
                    "idx_sources_exists_statuses",
                    "idx_sources_source_uri",
                    "idx_sources_source_type",
                    "idx_sources_library_path",
                    "idx_maintenance_jobs_updated",
                    "idx_maintenance_job_events_job",
                },
            )
            self.assertTrue(
                {
                    "idx_nodes_keyword",
                    "idx_node_sources_node",
                    "idx_node_sources_source",
                    "idx_edges_source",
                    "idx_edges_target",
                    "idx_edge_sources_edge",
                    "idx_edge_sources_source",
                    "idx_group_nodes_group",
                    "idx_group_nodes_node",
                }.issubset(_index_names(paths.graph_db))
            )
            self.assertTrue(
                {
                    "idx_chunks_source",
                    "idx_chunks_source_order",
                    "idx_chunk_nodes_chunk",
                    "idx_chunk_nodes_node",
                    "idx_embeddings_chunk",
                    "idx_embeddings_source",
                    "idx_embeddings_vector_id",
                    "idx_entity_embeddings_node",
                    "idx_community_embeddings_group",
                }.issubset(_index_names(paths.rag_db))
            )

            self.assertEqual(
                set(read_graph_meta(paths)),
                {
                    "total_nodes",
                    "total_edges",
                    "total_groups",
                    "last_summary_at",
                    "changed_since_summary",
                    "extraction_signature",
                },
            )
            self.assertEqual(read_rag_meta(paths)["vector_dimensions"], 4096)
            self.assertEqual(
                read_rag_meta(paths)["faiss_index_type"],
                "IndexIDMap2+IndexFlatIP",
            )
            self.assertTrue(paths.vector_index_dir.is_dir())
            self.assertTrue(paths.rerank_cache.is_file())

    def test_meta_read_write_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            paths = initialize_databases(temporary_dir, AppConfig())
            graph_meta = read_graph_meta(paths)
            graph_meta["total_nodes"] = 3
            write_graph_meta(paths, graph_meta)
            rag_meta = read_rag_meta(paths)
            rag_meta["total_chunks"] = 8
            write_rag_meta(paths, rag_meta)

            self.assertEqual(read_graph_meta(paths)["total_nodes"], 3)
            self.assertEqual(read_rag_meta(paths)["total_chunks"], 8)


class FileMapTests(unittest.TestCase):
    def test_file_map_crud_and_one_to_one_constraint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_dir:
            file_path = Path(temporary_dir) / "markdown" / "file_map.json"
            store = FileMapStore(file_path)

            created = store.upsert("C:/docs/a.docx", "a.md")
            self.assertEqual(store.get_by_original("C:/docs/a.docx"), created)
            self.assertEqual(store.get_by_markdown("a.md"), created)

            updated = store.upsert("C:/docs/a.docx", "renamed/a.md")
            self.assertEqual(store.list(), [updated])
            self.assertIsNone(store.get_by_markdown("a.md"))

            replacement = store.upsert("C:/docs/b.docx", "renamed/a.md")
            self.assertEqual(store.list(), [replacement])
            self.assertIsNone(store.get_by_original("C:/docs/a.docx"))

            self.assertTrue(store.delete_by_markdown("renamed/a.md"))
            self.assertFalse(store.delete_by_markdown("renamed/a.md"))
            self.assertEqual(store.list(), [])


def _table_names(database_path: Path) -> set[str]:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows if not row[0].startswith("sqlite_")}


def _index_names(database_path: Path) -> set[str]:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        ).fetchall()
    finally:
        connection.close()
    return {row[0] for row in rows if not row[0].startswith("sqlite_")}


def _column_names(database_path: Path, table_name: str) -> set[str]:
    connection = sqlite3.connect(database_path)
    try:
        rows = connection.execute(f"PRAGMA table_info({table_name})").fetchall()
    finally:
        connection.close()
    return {row[1] for row in rows}


if __name__ == "__main__":
    unittest.main()
