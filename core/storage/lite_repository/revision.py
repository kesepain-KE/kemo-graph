"""Lite 版本读取。每个文件独立锚定，不承诺跨文件原子快照。"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic

from core.storage.contracts import TABLES, V2_REVISIONS, Revisions, StorageError, digest
from core.storage.paths import DatabasePaths


def remaining(deadline: float) -> float:
    seconds = deadline - monotonic()
    if not seconds > 0:
        raise StorageError("Lite 存储操作超时")
    return seconds


def busy_timeout(db: sqlite3.Connection, deadline: float) -> None:
    milliseconds = int(min(5.0, remaining(deadline)) * 1000)
    db.execute(f"PRAGMA busy_timeout={milliseconds}").close()


def _read_uri(path: Path, portable: bool, probe: bool) -> str:
    uri = path.as_uri() + "?mode=ro"
    if not portable and not probe:
        return uri
    # 普通探测必须读已提交 WAL；缺失配套文件时不能让 SQLite 补建。
    try:
        wal = path.with_name(path.name + "-wal")
        if not portable and wal.is_file():
            shm = path.with_name(path.name + "-shm")
            if not shm.is_file() or not shm.stat().st_size:
                raise StorageError("WAL 缺少共享内存，不能无副作用探测")
            return uri + "&readonly_shm=1"
        for suffix in ("-wal", "-journal"):
            sidecar = path.with_name(path.name + suffix)
            if sidecar.exists() and sidecar.stat().st_size:
                raise StorageError("只读副本含未确认的 SQLite 日志")
        with path.open("rb") as file:
            header = file.read(20)
    except OSError as exc:
        raise StorageError("无法检查只读数据库") from exc
    return uri + "&immutable=1" if header[18:20] == b"\x02\x02" else uri


@contextmanager
def connection(path: Path, deadline: float, *, write: bool = False,
               portable: bool = False, probe: bool = False) -> Iterator[sqlite3.Connection]:
    remaining(deadline)
    try:
        uri = path.as_uri() + "?mode=rw" if write else _read_uri(path, portable, probe)
        # 3.12+ 显式沿用旧事务控制；3.10/3.11 默认即此模式。两者都用
        # isolation_level=None 禁止隐式 BEGIN，保留下方显式事务的提交和回滚。
        connect_kwargs = {}
        if hasattr(sqlite3, "LEGACY_TRANSACTION_CONTROL"):
            connect_kwargs["autocommit"] = sqlite3.LEGACY_TRANSACTION_CONTROL
        with closing(sqlite3.connect(uri, uri=True, isolation_level=None,
                                     timeout=min(5.0, remaining(deadline)), **connect_kwargs)) as db:
            db.row_factory = sqlite3.Row
            db.set_progress_handler(lambda: monotonic() >= deadline, 1000)
            db.execute("PRAGMA foreign_keys=ON").close()
            db.execute("PRAGMA temp_store=MEMORY").close()
            busy_timeout(db, deadline)
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN").close()
            try:
                yield db
            finally:
                db.set_progress_handler(None, 0)
                if db.in_transaction:
                    db.rollback()
    except sqlite3.Error as exc:
        raise StorageError("Lite 数据库事务失败") from exc


def _revision(db: sqlite3.Connection, domain: str, check_tables: bool) -> sqlite3.Row:
    with closing(db.execute("SELECT instance,version,vector FROM kg_revision WHERE id=1")) as cur:
        row = cur.fetchone()
    if not row or not row["instance"] or any(type(row[k]) is not int for k in ("version", "vector")):
        raise StorageError("Lite 版本记录缺失或无效")
    if check_tables:
        required = set(TABLES[domain])
        if domain == "rag":
            required.update(TABLES["vector"])
        if domain == "graph":
            required.update(V2_REVISIONS["graph"])
        with closing(db.execute("SELECT name FROM sqlite_schema WHERE type='table'")) as cur:
            if required.difference(r[0] for r in cur):
                raise StorageError("Lite 表不完整")
    return row


def read_revisions(paths: DatabasePaths, sources: sqlite3.Connection, deadline: float,
                   *, check_tables: bool = False, probe: bool = False) -> Revisions:
    rows = [_revision(sources, "sources", check_tables)]
    for domain, path in (("graph", paths.graph_db), ("rag", paths.rag_db)):
        with connection(path, deadline, portable=paths.read_only, probe=probe) as db:
            rows.append(_revision(db, domain, check_tables))
    remaining(deadline)
    identity = digest([str(paths.data_dir), *(r["instance"] for r in rows)])
    return Revisions(identity, *(r["version"] for r in rows), rows[-1]["vector"])


def _probe(paths: DatabasePaths, deadline: float, check_tables: bool) -> Revisions:
    with connection(paths.sources_db, deadline, portable=paths.read_only, probe=True) as db:
        return read_revisions(paths, db, deadline, check_tables=check_tables, probe=True)


def probe_revisions(paths: DatabasePaths, deadline: float, *, check_tables: bool = False) -> Revisions:
    files = (paths.sources_db, paths.graph_db, paths.rag_db)
    if paths.read_only or not any(p.with_name(p.name + "-wal").is_file() for p in files):
        return _probe(paths, deadline, check_tables)

    # 同进程 writer 已映射可写 shm 时，SQLite 会复用映射，连只读连接也会
    # 更新 read-mark。仅对带 WAL 的普通库隔离一次短探测，不传递业务连接。
    script = (
        "import json,sys; from dataclasses import asdict; "
        "from core.storage.paths import get_database_paths; "
        "from core.storage.lite_repository.revision import _probe; "
        "print(json.dumps(asdict(_probe(get_database_paths(sys.argv[1]), "
        "float(sys.argv[2]), sys.argv[3]=='1'))))"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, str(paths.data_dir), str(deadline), str(int(check_tables))],
            cwd=Path(__file__).resolve().parents[3], timeout=remaining(deadline), check=True,
            stdin=subprocess.DEVNULL, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return Revisions(**json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise StorageError("无法安全读取 WAL 版本") from exc


def install_scan_triggers(db: sqlite3.Connection) -> None:
    for event in ("INSERT", "UPDATE", "DELETE"):
        db.execute(f"CREATE TRIGGER IF NOT EXISTS kg_source_scan_{event} "
                   f"AFTER {event} ON source_scan BEGIN "
                   "UPDATE kg_revision SET version=version+1 WHERE id=1; END").close()
