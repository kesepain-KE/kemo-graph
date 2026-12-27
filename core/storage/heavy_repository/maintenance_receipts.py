"""PG v3 离线快照。只按编译期白名单访问表和文件；不执行清单中的 SQL。"""
from __future__ import annotations

from dataclasses import asdict, replace
from hashlib import sha256
from importlib import import_module
import json
import os
from pathlib import Path
from uuid import uuid4

from core.common import write_bytes_atomic
from core.storage.contracts import HEAVY_TABLES, VECTOR_KEYS, digest
from core.storage.contracts.repository import Counts, Receipt, Report, Space, StorageError
from core.storage.migration import _IDENTITIES, _KEYS
from core.storage.postgresql.schema import migrate

from .common import revisions

# 仅复用路径与回执约定，不调用文件数据库布局、建库或快照入口。
paths = import_module("core.maintenance.receipts")
TABLES = tuple(t for domain in HEAVY_TABLES.values() for t in domain)
SIDE = {
    "graph_origins": "source_id", "node_order": "node_id", "edge_order": "edge_id",
    "vector_outbox": "kind,point_id,space_id,model,dimensions",
    "vector_space_state": "store,kind,epoch",
    "vector_dispatch": "kind,point_id,space_id,model,dimensions,epoch,generation,attempt",
    "maintenance_period_results": "store,period,bucket", "search_cache": "cache_key",
}
ORDER = {**_KEYS, **SIDE, "source_build_steps": 'source_id,pipeline COLLATE "C",position'}
LOAD = ("graph_origins", *TABLES, *(t for t in SIDE if t != "graph_origins"))
BLOCK = 1 << 20


def context_for(ctx, root):
    identity = digest(os.path.normcase(str(root.resolve())))
    return replace(ctx, identity=identity, schema="kg_" + identity[:40])


def report(counts, warnings=(), errors=(), cursor=None):
    return Report(ok=not errors, counts=Counts(values=counts), warnings=tuple(warnings),
                  errors=tuple(errors), next=cursor)


def canonical(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def regular(path):
    junction_check = getattr(path, "is_junction", None)
    if (path.resolve() != path or path.is_symlink() or bool(junction_check and junction_check())
            or not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError("维护产物必须是独立普通文件")
    return path


def save(path, data):
    paths.absolute(str(path))
    if path.exists():
        regular(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_bytes_atomic(path, canonical(data))


def _stream(source, control, target=None):
    h = sha256()
    with regular(source).open("rb") as src:
        while block := src.read(BLOCK):
            control.check()
            h.update(block)
            if target is not None:
                target.write(block)
    return h.hexdigest()


def documents(root, control, destination=None):
    """受管内容是 content/ 下的文档、附件和根 file_map.json，不能复制任意配置目录。"""
    files = {}
    pending = [(root / "content", 0), (root / "file_map.json", 0)]
    while pending:
        control.check()
        path, depth = pending.pop()
        junction_check = getattr(path, "is_junction", None)
        if path.is_symlink() or bool(junction_check and junction_check()) or path.resolve() != path:
            raise ValueError("受管文件不允许链接")
        if not path.exists() and not depth:
            continue
        if path.is_dir():
            if depth >= 32 or path.name in {".git", "node_modules", "file_map.json"}:
                raise ValueError("受管目录异常")
            for child in path.iterdir():
                control.check()
                pending.append((child, depth + 1))
            continue
        if path.name.endswith((".tmp", ".pending", ".part")) or not depth and path.name == "content":
            raise StorageError("文件操作未完成或布局异常")
        name = path.relative_to(root).as_posix()
        if destination is None:
            files[name] = _stream(path, control)
        else:
            out = paths.absolute(str(destination / name))
            out.parent.mkdir(parents=True, exist_ok=True)
            with out.open("xb") as dst:
                files[name] = _stream(path, control, dst)
                dst.flush()
                os.fsync(dst.fileno())
    return files


def fingerprint(ctx, rev, files):
    cfg = ctx.settings
    chunking = import_module("core.documents.chunker.engine").chunking_signature
    return digest([ctx.identity, asdict(rev), files, cfg.graph_extraction_signature(), chunking(cfg),
                   cfg.models.embedding, cfg.models.embedding_dimensions,
                   cfg.maintenance.vector_space_id, cfg.maintenance.model_revision])


def checkpoint(key, ops, expected):
    key = paths.absolute(key)
    if key.parent != ops or not key.match("shadow-*.json"):
        raise ValueError("checkpoint 必须位于本库 ops")
    state = json.loads(regular(key).read_bytes())
    if any(state.get(k) != v for k, v in expected.items()) or state.get("phase") != "export":
        raise StorageError("checkpoint 来源、指纹、目标或阶段不匹配")
    done = state["completed"]
    if (not isinstance(done, list) or done != list(LOAD[:len(done)])
            or state["after"] != (done[-1] if done else "") or set(state["tables"]) != set(done)):
        raise StorageError("checkpoint 进度不匹配")
    return key, state


def publish(root, source, kind, rev, result, control, **data):
    control.check()
    manifest = dict(format=3, kind=kind, phase="verified", source=str(source), target=str(root),
                    rev=asdict(rev), report=asdict(result), **data)
    receipt = Receipt(baseline=str(source), target=str(root), rev=rev, report=result,
                      manifest_hash=digest(manifest))
    save(root / paths.MANAGED, manifest)
    save(root / paths.RECEIPT, asdict(receipt))
    return receipt


def verify(root, source, kind, receipt, control):
    control.check()
    raw = regular(root / paths.MANAGED).read_bytes()
    data = json.loads(raw)
    if (sha256(raw).hexdigest() != receipt.manifest_hash or data["kind"] != kind
            or data["format"] != 3 or data["phase"] != "verified"
            or data["source"] != receipt.baseline or receipt.baseline != str(source)
            or data["target"] != receipt.target or receipt.target != str(root)
            or data["rev"] != asdict(receipt.rev) or not receipt.report.ok or receipt.report.errors
            or canonical(data["report"]) != canonical(asdict(receipt.report))
            or regular(root / paths.RECEIPT).read_bytes() != canonical(asdict(receipt))):
        raise StorageError("维护清单或回执摘要不匹配")
    if documents(root, control) != data["files"]:
        raise StorageError("受管文件摘要不匹配")
    check_archive(root, data["archive"], control)
    return data


def check_archive(root, archive, control):
    if (set(archive["tables"]) != set(TABLES) or set(archive["side"]) != set(SIDE)
            or set(archive["identities"]) != set(_IDENTITIES)):
        raise StorageError("快照表集合不符")
    for table, info in {**archive["tables"], **archive["side"]}.items():
        control.check()
        if _stream(root / "copy" / table, control) != info["sha256"]:
            raise StorageError(f"{table} COPY 摘要不匹配")


def lock(db, schema):
    db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (schema,))


def exists(db, schema):
    return db.execute("SELECT to_regnamespace(%s) IS NOT NULL AS present", (schema,)).fetchone()["present"]


def initialize(db, ctx):
    lock(db, ctx.schema)
    if exists(db, ctx.schema):
        raise StorageError("目标 schema 必须不存在")
    migrate(db, ctx.schema, target_version=3)
    return revisions(db, lock=True)


def watermarks(db, control):
    result = {}
    for table, key in _IDENTITIES.items():
        control.check()
        # pg_get_serial_sequence 同时适用于 identity；直接读 is_called，保留 RESTART 后尚未分配的值。
        row = db.execute("""SELECT c.relname AS name FROM pg_class c
            WHERE c.oid=pg_get_serial_sequence(%s,%s)::regclass AND c.relnamespace=current_schema::regnamespace
            AND c.relkind='S'""", (table, key)).fetchone()
        if not row or row["name"] != f"{table}_{key}_seq":
            raise StorageError(f"{table} identity 序列不符")
        extra = ("(SELECT max(point_id) FROM vector_outbox WHERE kind='" + table + "')"
                 if table in VECTOR_KEYS else "0")
        number = db.execute(f"""SELECT greatest(0,(SELECT max({key}) FROM {table}),{extra},
            last_value - CASE WHEN is_called THEN 0 ELSE 1 END) AS n FROM {row['name']}""").fetchone()["n"]
        if not 0 <= number < 2**63 - 1:
            raise StorageError(f"{table} identity 已耗尽")
        result[table] = number
    return result


def _columns(db, table):
    return [[c.name, c.type_code] for c in db.execute(f"SELECT * FROM {table} LIMIT 0").description]


def _export(db, table, control, *, output=None, compare=None):
    """同版 PG binary COPY 的每行均含列数和字段长度；按流比较，不依赖网络包边界。"""
    control.check()
    columns = _columns(db, table)
    h = sha256()
    with db.cursor() as cur:
        with cur.copy(f"COPY (SELECT * FROM {table} ORDER BY {ORDER[table]}) TO STDOUT (FORMAT BINARY)") as stream:
            for block in stream:
                control.check()
                if compare is not None and compare.read(len(block)) != block:
                    raise StorageError(f"{table} 逐行对账失败")
                if output is not None:
                    output.write(block)
                h.update(block)
        count = cur.rowcount
    if count < 0 or compare is not None and compare.read(1):
        raise StorageError(f"{table} COPY 计数或长度不符")
    return dict(columns=columns, count=count, sha256=h.hexdigest())


def snapshot(db, control, root=None, state=None, key=None):
    entries = {}
    marks = watermarks(db, control)
    if state is not None:
        # 这些表不全受 kg_revision 保护。即便断点还未走到旁表也必须检测漂移。
        unversioned = (*SIDE, "node_terms", "node_grams", "node_terms_pending")
        anchor = digest([marks, {t: _export(db, t, control) for t in unversioned}])
        if state.get("anchor", anchor) != anchor or state["completed"] and not state.get("anchor"):
            raise StorageError("断点旁表或 identity 漂移")
        state["anchor"] = anchor
        save(key, state)
    for table in LOAD:
        if root is None:
            entries[table] = _export(db, table, control)
            continue
        out = root / "copy" / table
        paths.absolute(str(out))
        if state and table in state["completed"]:
            with regular(out).open("rb") as f:
                entries[table] = _export(db, table, control, compare=f)
            if entries[table] != state["tables"][table]:
                raise StorageError("断点表摘要漂移")
            continue
        if out.exists():
            raise StorageError("未登记 COPY 文件，拒绝覆盖")
        temp = out.with_suffix("." + uuid4().hex + ".part")
        with temp.open("xb") as f:
            entries[table] = _export(db, table, control, output=f)
            f.flush()
            os.fsync(f.fileno())
        temp.rename(out)
        if state:
            state["completed"].append(table)
            state["tables"][table] = entries[table]
            state["after"] = table
            save(key, state)
    if marks != watermarks(db, control):
        raise StorageError("快照期间 identity 已变化")
    return dict(identities=marks, tables={t: entries[t] for t in TABLES}, side={t: entries[t] for t in SIDE})


def _copy(db, root, table, info, control):
    if info["columns"] != _columns(db, table):
        raise StorageError(f"{table} 列集或类型不匹配")
    name = table
    if table == "vector_outbox":
        # project_vector 已为 BLOB 生成活项。以原意图合并代次和墓碑，禁止触发第二轮 BLOB 写入。
        name = "saved_outbox"
        db.execute("CREATE TEMP TABLE saved_outbox (LIKE vector_outbox) ON COMMIT DROP")
    with regular(root / "copy" / table).open("rb") as src, db.cursor() as cur:
        with cur.copy(f"COPY {name} FROM STDIN (FORMAT BINARY)") as stream:
            while block := src.read(BLOCK):
                control.check()
                stream.write(block)
    if table == "vector_outbox":
        db.execute("""INSERT INTO vector_outbox SELECT * FROM saved_outbox
            ON CONFLICT(kind,point_id,space_id,model,dimensions) DO UPDATE SET
            generation=excluded.generation,delivered=excluded.delivered,deleted=excluded.deleted""")
    with regular(root / "copy" / table).open("rb") as src:
        if _export(db, table, control, compare=src) != info:
            raise StorageError(f"{table} 摘要或计数不匹配")


def load(db, ctx, root, archive, source, control):
    """只在新 schema 的一个事务内装载；中断时从已核验的 COPY 断点重开。"""
    new = initialize(db, ctx)
    if new.store == source.store:
        raise StorageError("未生成新 Store")
    baseline = digest(archive)
    for table, info in {**archive["side"], **archive["tables"]}.items():
        control.check()
        if _columns(db, table) != info["columns"]:
            raise StorageError(f"{table} 不兼容")
    for table in LOAD:
        control.check()
        info = archive["tables" if table in TABLES else "side"][table]
        _copy(db, root, table, info, control)
        if table in _IDENTITIES:
            mark = archive["identities"][table]
            if type(mark) is not int or not 0 <= mark < 2**63 - 1:
                raise StorageError("无效 identity 水位")
            db.execute(f"ALTER TABLE {table} ALTER COLUMN {_IDENTITIES[table]} RESTART WITH {mark + 1}")
        if table in TABLES:
            db.execute("INSERT INTO shadow_progress(table_name,baseline,row_count) VALUES (%s,%s,%s)",
                       (table, baseline, info["count"]))
    if watermarks(db, control) != archive["identities"]:
        raise StorageError("identity 对账失败")
    progress = db.execute("SELECT table_name,row_count FROM shadow_progress WHERE baseline=%s",
                          (baseline,)).fetchall()
    if {row["table_name"]: row["row_count"] for row in progress} != {
            table: info["count"] for table, info in archive["tables"].items()}:
        raise StorageError("shadow_progress 计数不符")
    if db.execute("""SELECT source_id FROM (
            SELECT source_id FROM sources UNION SELECT source_id FROM node_sources
            UNION SELECT source_id FROM edge_sources) s EXCEPT SELECT source_id FROM graph_origins""").fetchone():
        raise StorageError("来源注册表不完整")
    if db.execute("SELECT 1 FROM maintenance_period_results WHERE store<>%s LIMIT 1",
                  (source.store,)).fetchone():
        raise StorageError("周期结果含其他 Store")
    db.execute("UPDATE maintenance_period_results SET store=%s WHERE store=%s", (new.store, source.store))
    routes = renew(db, ctx, source.store, new.store, control)
    return revisions(db), routes


def renew(db, ctx, old, store, control):
    rows = db.execute("""SELECT kind,space_id,model,dimensions FROM vector_outbox
        UNION SELECT kind,space_id,model,dimensions FROM vector_space_state
        WHERE store=%s AND state='active' ORDER BY kind""", (old,)).fetchall()
    if len({r["kind"] for r in rows}) != len(rows):
        raise StorageError("存在多代混合空间，需要独立迁移")
    db.execute("UPDATE vector_space_state SET state='retired' WHERE state<>'retired'")
    db.execute("""UPDATE vector_dispatch SET state='cancelled',finished_at=CURRENT_TIMESTAMP
                  WHERE finished_at IS NULL""")
    db.execute("UPDATE vector_outbox SET delivered=0")
    routes = []
    for row in rows:
        control.check()
        kind = row["kind"]
        space = Space(store, kind, row["space_id"], row["model"], row["dimensions"])
        if (space.dimensions != ctx.settings.models.embedding_dimensions
                or space.model != ctx.settings.models.embedding):
            raise StorageError("恢复模型与配置不符")
        epoch = db.execute("""SELECT greatest(1,(SELECT max(epoch) FROM vector_space_state WHERE kind=%s),
            (SELECT max(epoch) FROM vector_dispatch WHERE kind=%s))+1 AS epoch""", (kind, kind)).fetchone()["epoch"]
        name = f"{space.collection}_e{epoch}"
        db.execute("""INSERT INTO vector_space_state(store,kind,space_id,model,dimensions,
            physical_collection,epoch,state) VALUES (%s,%s,%s,%s,%s,%s,%s,'active')""",
                   (store, kind, space.space_id, space.model, space.dimensions, name, epoch))
        routes.append((space, name))
    return routes
