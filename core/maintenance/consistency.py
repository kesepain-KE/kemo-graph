from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import numpy as np

from core.common.normalization import norm_key
from core.maintenance.extensions import extension_checks
from core.maintenance.control import Control
from core.rag import FaissIndexManager, flat_delta, vector_journal as journal
from core.rag.auxiliary_records import _summary_hash
from core.retrieval.cache.keys import CACHE_FORMAT_VERSION, compute_state_hash
from core.settings import AppConfig
from core.storage import DatabasePaths, get_knowledge_base_lock
from core.storage.fulltext import load_simple
from core.storage.paths import get_database_paths
from core.storage.lite_snapshot import INDEXES, snapshot_hashes
from core.storage.contracts import require_lite

CHECKS = {
    "orphan_nodes": """SELECT node_id FROM g.nodes n WHERE NOT EXISTS
        (SELECT 1 FROM g.node_sources s WHERE s.node_id=n.node_id)""",
    "orphan_edges": """SELECT e.edge_id FROM g.edges e
        LEFT JOIN g.nodes a ON a.node_id=e.source_node_id
        LEFT JOIN g.nodes b ON b.node_id=e.target_node_id
        WHERE a.node_id IS NULL OR b.node_id IS NULL OR NOT EXISTS
        (SELECT 1 FROM g.edge_sources s WHERE s.edge_id=e.edge_id)""",
    "orphan_chunks": """SELECT c.chunk_id FROM r.chunks c
        LEFT JOIN sources s ON c.source_id=s.source_id AND s.exists_status='active'
        LEFT JOIN r.chunks p ON p.chunk_id=c.parent_chunk_id AND p.source_id=c.source_id
        WHERE s.source_id IS NULL OR (c.parent_chunk_id IS NOT NULL AND p.chunk_id IS NULL)""",
    "orphan_chunk_nodes": """SELECT c.chunk_id FROM r.chunk_nodes c
        LEFT JOIN g.nodes n USING(node_id) WHERE n.node_id IS NULL""",
    "duplicate_entities": """SELECT min(node_id) FROM g.nodes
        GROUP BY normalized(keyword) HAVING count(*)>1""",
    "index_backlog": """SELECT source_id FROM sources WHERE exists_status='active' AND
        (graph_status IS NOT 'ready' OR rag_status IS NOT 'ready'
        OR graph_hash IS NOT content_hash OR rag_hash IS NOT content_hash)""",
    "index_failures": """SELECT source_id FROM sources WHERE exists_status='active'
        AND (graph_status='failed' OR rag_status='failed')""",
    "vector_lag": """SELECT c.chunk_id FROM r.chunks c LEFT JOIN r.embeddings e
        ON e.chunk_id=c.chunk_id GROUP BY c.chunk_id
        HAVING count(e.vector_id)<>1 OR min(e.source_id)<>c.source_id""",
    "entity_lag": """SELECT e.node_id FROM r.entity_embeddings e LEFT JOIN g.nodes n
        USING(node_id) WHERE n.node_id IS NULL OR e.summary_hash<>sha(n.summary)
        OR e.summary_hash<>sha(e.summary)""",
    "community_lag": """SELECT e.group_id FROM r.community_embeddings e LEFT JOIN g.groups n
        USING(group_id) WHERE n.group_id IS NULL OR e.summary_hash<>sha(n.summary)
        OR e.summary_hash<>sha(e.summary)""",
    "entity_flag_lag": """SELECT n.node_id FROM g.nodes n LEFT JOIN r.entity_embeddings e
        USING(node_id) WHERE n.has_entity_embedding=1 AND e.node_id IS NULL""",
    "missing_entity_vectors": """SELECT n.node_id FROM g.nodes n LEFT JOIN r.entity_embeddings e
        USING(node_id) WHERE e.node_id IS NULL AND trim(n.summary)<>''""",
    "missing_community_vectors": """SELECT n.group_id FROM g.groups n LEFT JOIN r.community_embeddings e
        USING(group_id) WHERE e.group_id IS NULL AND trim(n.summary)<>''""",
}
for table in ("node_sources", "edge_sources", "entity_mentions", "relation_mentions"):
    CHECKS[table] = f"""SELECT b.source_id FROM g.{table} b LEFT JOIN sources s
        ON b.source_id=s.source_id AND s.exists_status='active' AND b.content_hash=s.content_hash
        WHERE s.source_id IS NULL"""

WARNINGS = {
    "duplicate_entities",
    "index_backlog",
    "index_failures",
    "entity_flag_lag",
    "missing_entity_vectors",
    "missing_community_vectors",
}


@contextmanager
def projection(paths: DatabasePaths, control: Control):
    with (
        closing(sqlite3.connect(paths.sources_db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db,
        control.monitor(db),
    ):
        load_simple(db)
        for name, path in (
            ("g", paths.graph_db),
            ("r", paths.rag_db),
            ("cache", paths.search_cache_db),
        ):
            db.execute(f"ATTACH DATABASE ? AS {name}", (path.as_uri() + "?mode=ro",))
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        db.create_function("normalized", 1, norm_key)
        db.create_function("sha", 1, _summary_hash)
        yield db


def _index_probe(paths, table, settings, control):
    path = getattr(paths, INDEXES[table])
    dims = settings.models.embedding_dimensions
    batch = settings.vector_search.flat_batch_size
    # 独立只读连接：允许在磁盘 TEMP 中去重，不安装 FTS 写触发器，不调用 ensure/compact。
    with flat_delta.reader(paths.rag_db) as db, control.monitor(db):
        db.row_factory = sqlite3.Row
        count = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        current = journal.state(db, table)
        side_path = path.with_suffix(".delta-v1.sqlite")
        if not path.is_file():
            if not count and current is None and not side_path.exists():
                return dict(count=0, base=0, delta=0, tombstones=0, ranking=[])
            raise ValueError(f"{table} 缺少 FAISS 主索引")
        # detached 模式会核验主文件摘要、manifest 以及 outbox 的每个增量和墓碑。
        manager = FaissIndexManager(path, dims)
        base = manager.flat.count()
        added = deleted = 0
        if current is None:
            journal.verify_base(
                db,
                table,
                settings.models.embedding,
                manager.flat,
                journal.first_space(db, table),
                batch,
                ordered=False,
            )
        else:
            if base != current["base"] or current["live"] != count:
                raise ValueError(f"{table} 主库计数与 manifest 不一致")
            db.execute("PRAGMA temp_store=FILE")
            db.execute("CREATE TEMP TABLE seen(id INTEGER PRIMARY KEY)")
            visible = 0
            with flat_delta.reader(side_path) as side, control.monitor(side):
                if side.execute("PRAGMA integrity_check(1)").fetchone()[0] != "ok":
                    raise ValueError(f"{table} delta 损坏")
                if side.execute("SELECT count(*) FROM manifest").fetchone()[0] != 1:
                    raise ValueError(f"{table} delta 清单不唯一")
                added, deleted = side.execute(
                    "SELECT count(code),count(*)-count(code) FROM delta"
                ).fetchone()
                for ids, codes in manager.flat.blocks(batch):
                    control.check()
                    for pos, value in enumerate(ids):
                        vid = int(value)
                        db.execute("INSERT INTO seen VALUES(?)", (vid,))
                        if side.execute("SELECT 1 FROM delta WHERE id=?", (vid,)).fetchone():
                            continue
                        row = db.execute(f"SELECT * FROM {table} WHERE vector_id=?", (vid,)).fetchone()
                        start = pos * manager.flat.stride
                        if (
                            not row
                            or journal.validate(row, current["model"], dims, current["space"])
                            != (codes[start : start + manager.flat.stride])
                        ):
                            raise ValueError(f"{table} 未被增量覆盖的主索引 ID 或内容不符：{vid}")
                        visible += 1
            if visible + added != count:
                raise ValueError(f"{table} 主索引和增量未覆盖全部存活向量")
        ranking = []
        if count:
            blob = db.execute(f"SELECT vector_blob FROM {table} ORDER BY vector_id LIMIT 1").fetchone()[
                0
            ]
            hits = manager.search([np.frombuffer(blob, "<f4")], min(10, count))[0]
            ranking = [[i, round(score, 6)] for i, score in hits]
        control.check()
        return dict(count=count, base=base, delta=added, tombstones=deleted, ranking=ranking)


def vector_identity(db, paths, settings):
    models = settings.models
    meta = json.loads(paths.rag_meta.read_text(encoding="utf-8"))
    revision = settings.maintenance.model_revision
    expected = settings.maintenance.vector_space_id
    if (
        meta.get("embedding_model") != models.embedding
        or meta.get("metric", "IP") != "IP"
        or meta.get("normalization", "provider") != "provider"
        or meta.get("vector_dimensions") != models.embedding_dimensions
        or meta.get("model_revision", "default") != revision
    ):
        raise ValueError("向量模型、修订或维度不匹配，需要独立重建")
    manifests = {}
    if db.execute("SELECT 1 FROM r.sqlite_schema WHERE name='flat_manifest_v1'").fetchone():
        rows = db.execute("SELECT * FROM r.flat_manifest_v1")
        for row in rows:
            item = dict(zip((c[0] for c in rows.description), row, strict=True))
            kind = item["kind"]
            if (
                kind not in INDEXES
                or item["model"] != models.embedding
                or item["dimensions"] != models.embedding_dimensions
                or item["version"] != journal.VERSION
                or not item["epoch"]
                or not isinstance(item["revision"], int)
                or item["revision"] < 0
            ):
                raise ValueError(f"{kind} 向量 manifest 模型、维度或代际不符")
            for event in ("INSERT", "UPDATE", "DELETE"):
                trigger = f"flat_{kind}_{event}_v1"
                if not db.execute(
                    "SELECT 1 FROM r.sqlite_schema WHERE type='trigger' AND name=? AND tbl_name=?",
                    (trigger, kind),
                ).fetchone():
                    raise ValueError(f"向量 outbox 触发器缺失：{trigger}")
            manifests[kind] = flat_delta.projection(item)
        if db.execute("""
            SELECT 1 FROM r.flat_outbox_v1 o LEFT JOIN r.flat_manifest_v1 m USING(kind)
            WHERE m.kind IS NULL OR o.revision IS NULL OR o.revision<=0 OR o.revision>m.revision
            LIMIT 1
        """).fetchone():
            raise ValueError("向量 outbox 孤立或水位越界")
    space = None
    for table in INDEXES:
        table_space = None
        for model, dims, value in db.execute(
            f"SELECT DISTINCT model_name,dimensions,vector_space_id FROM r.{table}"
        ):
            if (
                model != models.embedding
                or dims != models.embedding_dimensions
                or not isinstance(value, str)
                or not value.strip()
                or value == "unknown"
                or value != value.strip()
                or value != (expected or space or value)
            ):
                raise ValueError(f"{table} 模型、维度或向量空间不一致：{model}/{dims}/{value}")
            table_space = space = value
        if table in manifests and manifests[table]["space"] != table_space:
            raise ValueError(f"{table} 向量空间与 manifest 不匹配")
    count = db.execute("SELECT count(*) FROM r.embeddings").fetchone()[0]
    if count and meta.get("vector_space_id") != space:
        raise ValueError("向量空间与 rag_meta 不匹配")
    if (
        meta.get("total_vectors") != count
        or meta.get("total_chunks") != db.execute("SELECT count(*) FROM r.chunks").fetchone()[0]
    ):
        raise ValueError("切片或向量计数与 rag_meta 不匹配")
    return dict(
        manifests=manifests,
        model=models.embedding,
        revision=revision,
        dimensions=models.embedding_dimensions,
        vector_space_id=space,
        metric="IP",
        dtype="float32",
        normalization="provider",
    )


def audit(paths, settings, control, *, cache=True):
    checks = {}
    with projection(paths, control) as db:
        for schema in ("main", "g", "r", "cache"):
            result = db.execute(f"PRAGMA {schema}.integrity_check(1)").fetchone()[0]
            foreign = db.execute(f"PRAGMA {schema}.foreign_key_check").fetchone()
            if result != "ok" or foreign:
                checks[schema] = dict(status="error", integrity=result, foreign_key=foreign)
        checks.update(extension_checks(db))
        for key, query in CHECKS.items():
            control.check()
            count, sample = db.execute(
                f"WITH problems(id) AS ({query}) SELECT count(*), min(id) FROM problems"
            ).fetchone()
            severity = "warning" if key in WARNINGS else "error"
            checks[key] = dict(status=severity if count else "healthy", count=count, sample=sample)
        try:
            identity = vector_identity(db, paths, settings)
            checks["space"] = dict(status="healthy", **identity)
            for table in INDEXES:
                probe = _index_probe(paths, table, settings, control)
                checks[table] = dict(status="healthy", **probe)
        except (ValueError, RuntimeError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
            control.check()
            checks["projection"] = dict(status="error", detail=str(exc))
        if cache:
            stale = 0
            if db.execute("SELECT 1 FROM cache.search_cache LIMIT 1").fetchone():
                version = compute_state_hash(replace(paths, read_only=True), settings)
                stale = db.execute(
                    "SELECT count(*) FROM cache.search_cache WHERE state_hash<>?", (version,)
                ).fetchone()[0]
            checks["cache_version"] = dict(
                status="warning" if stale else "healthy", format=CACHE_FORMAT_VERSION, count=stale
            )
    control.check()
    return checks


def inspect_consistency(
    paths: DatabasePaths, settings: AppConfig, *, backup: Path | None = None, cancel=None, deadline=None
) -> dict:
    """只读巡检；无最近一次成功备份证据时不能报告健康。"""
    require_lite(settings)
    control = Control.start(settings, cancel, deadline)
    with (
        control.locked(get_knowledge_base_lock(paths.data_dir)),
        control.locked(get_knowledge_base_lock(paths.vector_index_dir)),
    ):
        try:
            checks = audit(paths, settings, control)
        except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
            control.check()
            checks = {"storage": dict(status="error", detail=str(exc))}
    age = None
    if backup is not None:
        try:
            receipt = json.loads((backup / "lite-backup.json").read_text(encoding="utf-8"))
            if (
                receipt["source"] == str(paths.data_dir)
                and receipt["format"] == 1
                and receipt["files"] == snapshot_hashes(get_database_paths(backup), control.check)
            ):
                age = round(time.time() - receipt["created_at"], 2)
        except (OSError, KeyError, ValueError, TypeError):
            control.check()
    control.check()
    fresh = age is not None and 0 <= age <= settings.maintenance.backup_max_age_hours * 3600
    checks["backup_freshness"] = dict(status="healthy" if fresh else "warning", age_seconds=age)
    status = max(
        (item["status"] for item in checks.values()), key=("healthy", "warning", "error").index
    )
    return {"status": status, "checks": checks}
