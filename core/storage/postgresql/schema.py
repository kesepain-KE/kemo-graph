from pathlib import Path
import re

from psycopg import sql

from core.storage.contracts import TABLES, StorageError, V2_REVISIONS

# 只绑定该版本新增的失效源。派生词表和 shadow_progress 不参与 revision。
_MIGRATIONS = (TABLES, V2_REVISIONS, {})


def _apply(db, version, revisions):
    db.execute(Path(__file__).with_name(f"v{version}.sql").read_text(encoding="utf-8"))
    for domain, tables in revisions.items():
        for table in tables:
            db.execute(f"CREATE TRIGGER revision AFTER INSERT OR UPDATE OR DELETE OR TRUNCATE ON {table} "
                       f"FOR EACH STATEMENT EXECUTE FUNCTION bump_revision('{domain}')")
            if domain == "vector":
                db.execute(f"CREATE TRIGGER project AFTER INSERT OR UPDATE OR DELETE ON {table} "
                           "FOR EACH ROW EXECUTE FUNCTION project_vector()")
                db.execute(f"CREATE TRIGGER protect BEFORE TRUNCATE ON {table} "
                           "FOR EACH STATEMENT EXECUTE FUNCTION project_vector()")
    db.execute("""INSERT INTO schema_version(version) VALUES (%s)
                  ON CONFLICT (singleton) DO UPDATE SET version=excluded.version, applied_at=now()""",
               (version,))


def migrate(db, schema, target_version=None):
    """隔离 schema 默认升级到最新版本；显式停版不允许降级。外层事务内使用保存点。"""
    if not re.fullmatch("kg_[a-f0-9]{40}", schema):
        raise ValueError("未识别的 schema")
    if target_version is None:
        target_version = len(_MIGRATIONS)
    if type(target_version) is not int or not 1 <= target_version <= len(_MIGRATIONS):
        raise ValueError(f"不支持的目标版本: {target_version}")
    with db.transaction():
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (schema,))
        db.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        db.execute(sql.SQL("SET LOCAL search_path TO {}, pg_temp").format(sql.Identifier(schema)))
        db.execute("""CREATE TABLE IF NOT EXISTS schema_version (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            version integer NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())""")
        current = db.execute("SELECT version FROM schema_version").fetchone()
        if current and not 1 <= current["version"] <= target_version:
            raise StorageError(f"不支持此 PostgreSQL schema 版本: {current['version']}")
        applied = current["version"] if current else 0
        for version in range(applied + 1, target_version + 1):
            _apply(db, version, _MIGRATIONS[version - 1])
