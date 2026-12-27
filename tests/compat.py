"""Small test helpers for behavior shared across supported Python versions."""
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory


def sqlite_snapshot(connection) -> bytes:
    """Return logical database content, including state visible through WAL."""
    serialize = getattr(connection, "serialize", None)
    if serialize is not None:
        return serialize()
    # 3.10：在线备份读取已提交的 WAL 页，且不要求遍历 contentless FTS 表。
    with TemporaryDirectory() as directory:
        path = Path(directory) / "snapshot.db"
        with closing(sqlite3.connect(path)) as target:
            connection.backup(target)
        return path.read_bytes()
