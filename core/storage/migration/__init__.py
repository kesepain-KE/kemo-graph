"""离线 Lite -> 空 PG shadow。复制受管表，不修改源，不自动切流。"""
from contextlib import ExitStack
import hashlib
from itertools import zip_longest
import sqlite3

from psycopg.rows import tuple_row

from core.storage.contracts import HEAVY_TABLES, StorageError, digest

# 固定唯一顺序；不使用 rowid，兼容重建过的源库。
_KEYS = {
    "sources": "source_id", "source_build_steps": "source_id,pipeline,position",
    "maintenance_jobs": "job_id", "maintenance_job_events": "event_id",
    "source_scan": "source_id",
    "nodes": "node_id", "node_sources": "node_id,source_id", "edges": "edge_id",
    "edge_sources": "edge_id,source_id", "groups": "group_id", "group_nodes": "group_id,node_id",
    "entity_mentions": "mention_id", "relation_mentions": "mention_id", "mention_nodes": "mention_id",
    "node_terms": "normalized_term,weight DESC,node_id",
    "node_grams": "gram,descriptive,refs DESC,priority DESC,sort_name,node_id",
    "node_terms_pending": "node_id", "fact_versions": "fact_id", "fact_status_events": "event_id",
    "chunks": "chunk_id", "chunk_nodes": "chunk_id,node_id",
    **dict.fromkeys(HEAVY_TABLES["vector"], "vector_id"),
}
_IDENTITIES = {
    **dict.fromkeys(HEAVY_TABLES["vector"], "vector_id"),
    "fact_versions": "fact_id", "fact_status_events": "event_id",
}


def _source(stack, path):
    # WAL 即使只读打开也可能生成共享内存文件；先检查文件头。
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[18:20] != bytes((1, 1)):
        raise StorageError("请先通过 SQLite backup 生成独立、静止的非 WAL 副本")
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    stack.callback(db.close)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    db.execute("SELECT count(*) FROM sqlite_schema").fetchone()
    if db.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
        raise StorageError("请先通过 SQLite backup 生成独立、静止的非 WAL 副本")
    with path.open("rb") as stream:
        checksum = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
        return db, checksum.hexdigest()


def _columns(db, source, table):
    # 以目标白名单为准；发现缺列或额外列都不做有损迁移。
    columns = [c.name for c in db.execute(f"SELECT * FROM {table} LIMIT 0").description]
    kind = source.execute("SELECT type FROM sqlite_schema WHERE name=?", (table,)).fetchone()
    if not kind or kind[0] != "table":
        raise StorageError(f"{table} 缺少物理表，需先在副本上完成 Lite 初始化和扫描")
    actual = [r[1] for r in source.execute(f"PRAGMA table_xinfo({table})")]
    if set(columns) != set(actual):
        raise StorageError(f"{table} 列不匹配，需先在副本上完成 Lite schema 升级")
    return ",".join(columns)


def _key_value(value):
    if isinstance(value, str) and not value.isprintable():
        return "0x" + value.encode("utf-8").hex()
    if isinstance(value, bytes):
        return "0x" + value.hex()
    return repr(value)


def _check_text(source, table):
    # 已核对列白名单。每表一次扫描，只取异常行的稳定键和列名，不把正文或向量拉入 Python。
    fields = [r[1] for r in source.execute(f"PRAGMA table_xinfo({table})") if r[2].upper() == "TEXT"]
    keys = [part.split()[0] for part in _KEYS[table].split(",")]
    cases = " ".join(f"WHEN instr({field},char(0)) THEN '{field}'" for field in fields)
    row = source.execute(
        f"SELECT * FROM (SELECT {','.join(keys)}, CASE {cases} END AS bad_column FROM {table}) "
        "WHERE bad_column IS NOT NULL LIMIT 1"
    ).fetchone()
    if row:
        identity = ", ".join(f"{name}={_key_value(value)}" for name, value in zip(keys, row[:-1], strict=True))
        raise StorageError(f"{table}.{row[-1]} 包含 PostgreSQL 不支持的 NUL: {identity}")


def _restart_identity(db, source, table):
    key = _IDENTITIES[table]
    highest = db.execute(f"SELECT max({key}) AS n FROM {table}").fetchone()["n"]
    # 向量 AUTOINCREMENT 可能已删除最高 ID；事实 INTEGER PRIMARY KEY 不依赖 sqlite_sequence。
    watermark = 0
    if source.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        row = source.execute("SELECT seq FROM sqlite_sequence WHERE name=?", (table,)).fetchone()
        if row:
            watermark = int(row[0])
    next_id = max(0, highest or 0, watermark) + 1
    if next_id > 2**63 - 1:
        raise StorageError(f"{table}.{key} 无可用的后续 BIGINT")
    db.execute(f"ALTER TABLE {table} ALTER COLUMN {key} RESTART WITH {next_id}")


def _copy_table(store, source, table, baseline):
    with store.connection() as db:
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (store.schema,))
        progress = db.execute("SELECT * FROM shadow_progress").fetchall()
        if any(r["baseline"] != baseline for r in progress):
            raise StorageError("shadow 基线已改变，请使用新目标")
        if any(r["table_name"] == table for r in progress):
            return
        if not progress:
            if any(db.execute(f"SELECT 1 FROM {name} LIMIT 1").fetchone()
                   for name in (*_KEYS, "vector_outbox", "search_cache")):
                raise StorageError("shadow 必须为空")
        db.execute(f"LOCK TABLE {table} IN SHARE ROW EXCLUSIVE MODE")
        if db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            raise StorageError(f"shadow {table} 不为空")
        columns = _columns(db, source, table)
        count = 0
        with db.cursor().copy(f"COPY {table} ({columns}) FROM STDIN") as target:
            for row in source.execute(f"SELECT {columns} FROM {table} ORDER BY {_KEYS[table]}"):
                target.write_row(row)
                count += 1
        if table in _IDENTITIES:
            _restart_identity(db, source, table)
        db.execute("INSERT INTO shadow_progress(table_name,baseline,row_count) VALUES (%s,%s,%s)",
                   (table, baseline, count))


def _compare(db, source, table, columns, lite_order, pg_order):
    local = source.execute(f"SELECT {columns} FROM {table} ORDER BY {lite_order}")
    with db.cursor(name="reconcile", row_factory=tuple_row) as remote:
        remote.execute(f"SELECT {columns} FROM {table} ORDER BY {pg_order}")
        count = 0
        for left, right in zip_longest(local, remote):
            if left != right:
                raise StorageError(f"{table} 对账失败，位置 {count}")
            count += 1
        return count


def migrate_shadow(paths, store):
    """持有静态源读锁；按表重入。目标必须离线专用，结果不代表 Qdrant 已追平。"""
    with ExitStack() as stack:
        sources, fingerprints = {}, {}
        for domain, path in (("sources", paths.sources_db), ("graph", paths.graph_db), ("rag", paths.rag_db)):
            sources[domain], fingerprints[domain] = _source(stack, path)
        baseline = digest(fingerprints)
        sources["vector"] = sources["rag"]
        # 先检查所有列，再开始按表提交，避免末表缺列后留下不可续跑的旧基线。
        with store.connection(snapshot=True) as db:
            for domain, tables in HEAVY_TABLES.items():
                for table in tables:
                    _columns(db, sources[domain], table)
        for domain, tables in HEAVY_TABLES.items():
            for table in tables:
                _check_text(sources[domain], table)
        for domain, tables in HEAVY_TABLES.items():
            for table in tables:
                _copy_table(store, sources[domain], table, baseline)
        counts = {}
        with store.connection(snapshot=True) as db:
            for domain, tables in HEAVY_TABLES.items():
                source = sources[domain]
                for table in tables:
                    columns = _columns(db, source, table)
                    order = _KEYS[table]
                    pg_order = 'source_id,pipeline COLLATE "C",position' if table == "source_build_steps" else order
                    counts[table] = _compare(db, source, table, columns, order, pg_order)
            recorded = {r["table_name"]: r["row_count"] for r in db.execute(
                "SELECT table_name,row_count FROM shadow_progress WHERE baseline=%s", (baseline,)
            )}
            if recorded != counts:
                raise StorageError("shadow_progress 计数对账失败")
            _compare(db, sources["graph"], "nodes", "node_id,keyword",
                     "keyword COLLATE NOCASE,node_id", "lower(keyword),node_id")
            pending = db.execute("SELECT count(*) AS n FROM vector_outbox WHERE delivered < generation").fetchone()
        return {"baseline": baseline, "counts": counts, "pending": pending["n"]}
