"""以 Markdown/附件目录为根的独立文件端口，不联动数据库和映射。"""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import stat

from core.common import sha256_of, validated_path, write_bytes_atomic
from core.common.windows import isreserved
from core.storage.contracts.repository import Ids, Mapping, Stamp, StorageError
from core.storage.locks import get_knowledge_base_lock

from .file_map import FileMapError, FileMapping, FileMapStore
from .library import _is_link
from .paths import _path_key


class _Map(FileMapStore):
    """只绑定路径。原构造器会在读之前创建目录、初始化甚至覆盖空文件。"""

    def __init__(self, path: Path):
        self.file_path = path


@contextmanager
def _file_errors() -> Iterator[None]:
    try:
        yield
    except (OSError, UnicodeError, FileMapError):
        raise StorageError("文档或映射文件不可用") from None


def _original(value: str) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise ValueError("无效的原始路径")
    return validated_path(value, "original")


def _relative(value: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise ValueError("无效的相对路径")
    value = value.replace("\\", "/")
    if ":" in value or any(part in ("", ".", "..") or isreserved(part) for part in value.split("/")):
        raise ValueError("需要规范的库内相对路径")
    if value.split("/")[0].casefold() == "file_map.json":
        raise ValueError("映射文件只能通过映射接口访问")
    return value


def _identity(path: Path) -> tuple[int, int, str]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise StorageError("需要库内独立的普通文件")
    return info.st_size, info.st_mtime_ns, f"{info.st_dev}:{info.st_ino}"


def _check_hash(actual: str, expected: str | None) -> None:
    if expected is not None and (not isinstance(expected, str) or actual != expected.casefold()):
        raise StorageError("文档摘要不匹配")


class LiteDocumentFiles:
    def __init__(self, root: Path, *, read_only: bool = False):
        self._root = Path(root).absolute()
        self._map = _Map(self._root / "file_map.json")
        self._read_only = read_only
        self._lock = get_knowledge_base_lock(self._root)

    @contextmanager
    def _write(self) -> Iterator[None]:
        if self._read_only:
            raise StorageError("只读知识库不允许修改文件")
        if not self._lock.acquire(blocking=False):
            raise StorageError("文档目录正在修改")
        try:
            with _file_errors():
                yield
        finally:
            self._lock.release()

    def _checked(self, relative: str) -> Path:
        path = self._root / relative
        current = self._root
        for part in ("", *relative.split("/")):
            current = current / part
            try:
                if _is_link(current):
                    raise StorageError("文档路径不允许链接或重解析点")
            except FileNotFoundError:
                break
        if not path.resolve().is_relative_to(self._root.resolve()):
            raise StorageError("路径超出文档目录")
        return path

    def stat(self, relative: str) -> Stamp:
        name = _relative(relative)
        with _file_errors():
            path = self._checked(name)
            before = _identity(path)
            digest = sha256_of(path)
            if _identity(path) != before:
                raise StorageError("读取期间文档已变化")
            size, mtime_ns, file_id = before
            return Stamp(path=name, size=size, mtime_ns=mtime_ns, file_id=file_id, digest=digest)

    def read(self, relative: str, expected_hash: str | None = None) -> bytes:
        with _file_errors():
            path = self._checked(_relative(relative))
            before = _identity(path)
            content = path.read_bytes()
            if _identity(path) != before:
                raise StorageError("读取期间文档已变化")
            if expected_hash is not None:
                _check_hash(hashlib.sha256(content).hexdigest(), expected_hash)
            return content

    def stage(self, relative: str, content: bytes, expected_hash: str | None = None) -> Stamp:
        with self._write():
            name = _relative(relative)
            path = self._checked(name)
            if not isinstance(content, bytes):
                raise ValueError("文档内容必须是字节串")
            if expected_hash is not None:
                _check_hash(self.stat(name).digest, expected_hash)
            elif path.exists():
                _identity(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(self._checked(name), content)
            return self.stat(name)

    def finalize(self, key: str, op: str, paths: Ids) -> None:
        """publish/restore 原子替换，move 不覆盖；均传 (源, 目标)。
        delete 仅接收调用方已确认的逐文件列表。失败计数指输入顺序中已完成的前缀。
        """
        with self._write():
            if not isinstance(key, str) or not key.strip() or op not in ("publish", "move", "delete", "restore"):
                raise ValueError("无效的文件操作身份或类型")
            if not isinstance(paths, Sequence) or isinstance(paths, str) or not paths:
                raise ValueError("需要明确的操作路径")
            names = tuple(_relative(name) for name in paths)
            if len(set(map(_path_key, names))) != len(names) or (op != "delete" and len(names) != 2):
                raise ValueError("文件操作路径重复或数量不符")
            targets = [self._checked(name) for name in names]
            if op == "delete":
                versions = [_identity(path) for path in targets]
                for done, (name, version) in enumerate(zip(names, versions)):
                    try:
                        path = self._checked(name)
                        if _identity(path) != version:
                            raise StorageError("删除前文档已变化")
                        path.unlink()
                    except (OSError, StorageError):
                        raise StorageError(f"删除失败，已按顺序完成 {done}/{len(names)} 项") from None
                return
            source, target = targets
            _identity(source)
            if target.exists():
                if op == "move":
                    raise StorageError("移动目标已存在")
                _identity(target)
            if op == "move":
                source.rename(target)
            else:
                os.replace(source, target)

    def _mappings(self) -> list[FileMapping]:
        path = self._checked("file_map.json")
        try:
            _identity(path)
        except FileNotFoundError:
            return []
        rows = self._map.list()
        for row in rows:
            self._checked(_relative(row.markdown_path))
        return rows

    def mapping(self, original: str | None = None, relative: str | None = None) -> Sequence[Mapping]:
        if original is None and relative is None:
            raise ValueError("至少提供一种映射路径")
        with _file_errors():
            source = _path_key(_original(original)) if original is not None else None
            if relative is not None:
                relative = _relative(relative)
                self._checked(relative)
            target = _path_key(relative) if relative is not None else None
            matches = (Mapping(original=row.original_path, relative=row.markdown_path)
                       for row in self._mappings()
                       if (source is None or _path_key(row.original_path) == source)
                       and (target is None or _path_key(row.markdown_path) == target))
            return tuple(sorted(matches, key=lambda row: (row.original, row.relative)))

    def update_map(self, rows: Sequence[Mapping], remove: Ids = ()) -> None:
        """同批冲突拒绝；对旧表沿用 FileMapStore 的双向替换，一次发布。"""
        with self._write():
            if isinstance(remove, str) or isinstance(rows, str):
                raise ValueError("需要映射和删除路径序列")
            removed = set()
            for value in remove:
                relative = _relative(value)
                self._checked(relative)
                removed.add(_path_key(relative))
            additions = []
            originals, targets = set(), set()
            for row in rows:
                original, relative = _original(row.original), _relative(row.relative)
                self._checked(relative)
                source, target = _path_key(original), _path_key(relative)
                if source in originals or target in targets or target in removed:
                    raise ValueError("同批映射路径冲突")
                originals.add(source)
                targets.add(target)
                additions.append(FileMapping(original, relative))
            current = self._mappings()
            replaced = targets | removed
            retained = [row for row in current if _path_key(row.original_path) not in originals
                        and _path_key(row.markdown_path) not in replaced]
            if retained + additions != current:
                self._root.mkdir(parents=True, exist_ok=True)
                self._checked("file_map.json")
                self._map._write(retained + additions)
