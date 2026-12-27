import hashlib
from inspect import signature
import ntpath
import os
from pathlib import Path
from typing import get_protocol_members

import pytest

from core.common.windows import isreserved
from core.documents.file_map import FileMapStore
from core.documents.file_repository import LiteDocumentFiles
from core.storage.contracts.repository import DocumentFiles, Mapping, StorageError


@pytest.fixture
def root(tmp_path):
    return tmp_path / "markdown"


@pytest.fixture
def files(root):
    return LiteDocumentFiles(root)


def row(original, relative):
    return Mapping(original=original, relative=relative)


def test_signatures():
    names = get_protocol_members(DocumentFiles)
    assert len(names) == 6
    for name in names:
        assert signature(getattr(LiteDocumentFiles, name), eval_str=True) == signature(
            getattr(DocumentFiles, name), eval_str=True)


def test_reserved_paths_without_native_api(monkeypatch):
    monkeypatch.delattr(ntpath, "isreserved", raising=False)
    for name in ("con.txt", "PrN .md", "AUX", "nul", "CONIN$", "conout$.log", "end.", "end ",
                 "a:b:c", "a?b", "x" + chr(31)):
        assert isreserved(f"C:/root/{name}/normal.md")
    for prefix in ("COM", "lpt"):
        for digit in "123456789¹²³":
            assert isreserved(f"{prefix}{digit}.txt")
    for name in (".", "..", ".txt", "com0", "lpt10", "COM⁴", "console.txt", "//?/UNC/s/NUL/file"):
        assert not isreserved(name)


def test_stamp_hash_guard_and_atomic_failure(files, root, monkeypatch):
    path = root / "附件" / "a.bin"
    name = "附件/a.bin"
    with pytest.raises(StorageError) as error:
        files.stat(name)
    assert str(root) not in str(error.value)
    with pytest.raises(StorageError):
        files.stage(name, b"a", "missing")
    assert not root.exists()
    content = b"\0\xffabc"
    stamp = files.stage(name, content)
    info = path.stat()
    assert stamp.path == name and stamp.mtime_ns == info.st_mtime_ns and stamp.size == len(content)
    assert stamp.file_id == f"{info.st_dev}:{info.st_ino}"
    assert stamp.digest == hashlib.sha256(content).hexdigest()
    assert files.read(name, stamp.digest.upper()) == content
    with pytest.raises(StorageError):
        files.read(name, "bad")
    with pytest.raises(StorageError):
        files.stage(name, b"new", "bad")
    assert files.stat(name) == stamp
    new = files.stage(name, b"new", stamp.digest)
    assert new == files.stat(name) and new.digest != stamp.digest
    assert not (root / "file_map.json").exists()

    def fail(fd):
        raise OSError(str(root))

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(StorageError) as error:
        files.stage(name, b"third")
    assert str(root) not in str(error.value)
    assert files.stat(name) == new and list(path.parent.iterdir()) == [path]


@pytest.mark.parametrize("name", ["", " ", ".", "..", "../outside", "a/../b", r"a\..\b", "/abs",
                                  r"C:\abs", "D:rel", r"\\host\share", "a//b", "file:stream", "NUL",
                                  "file_map.json", "a/.. /b", "a\0b"])
def test_invalid_paths_everywhere(files, root, name):
    for action in (lambda: files.stage(name, b"x"), lambda: files.read(name), lambda: files.stat(name),
                   lambda: files.finalize("key", "delete", [name]), lambda: files.mapping(relative=name),
                   lambda: files.update_map([row("a", name)]), lambda: files.update_map([], [name])):
        with pytest.raises(ValueError) as error:
            action()
        assert str(root) not in str(error.value)
    assert not root.exists()


def test_link_escape(files, root, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    secret = other / "secret"
    secret.write_bytes(b"keep")
    root.mkdir()
    link = root / "linked"
    try:
        link.symlink_to(other, target_is_directory=True)
    except OSError:
        if os.name != "nt":
            raise
        import _winapi
        _winapi.CreateJunction(str(other), str(link))
    name = "linked/secret"
    for action in (lambda: files.read(name), lambda: files.stat(name), lambda: files.stage(name, b""),
                   lambda: files.finalize("key", "delete", [name]), lambda: files.mapping(relative=name),
                   lambda: files.update_map([row("id", name)])):
        with pytest.raises(StorageError) as error:
            action()
        assert str(tmp_path) not in str(error.value)
    assert secret.read_bytes() == b"keep" and not (root / "file_map.json").exists()


def test_finalize_explicit_operations(files, root):
    files.stage("old", b"old")
    files.stage("staged", b"new")
    files.stage("backup", b"backup")
    files.finalize("1", "publish", ["staged", "old"])
    assert files.read("old") == b"new" and not (root / "staged").exists()
    with pytest.raises(StorageError):
        files.finalize("2", "move", ["old", "backup"])
    files.finalize("2", "move", ["old", "next"])
    assert files.read("next") == b"new" and not (root / "old").exists()
    files.finalize("3", "restore", ["backup", "next"])
    assert files.read("next") == b"backup" and not (root / "backup").exists()
    files.stage("keep", b"safe")
    files.finalize("4", "delete", ["next"])
    assert list(root.iterdir()) == [root / "keep"]


def test_finalize_preflight_and_partial_failure(files, root, monkeypatch):
    for name in ("a", "b", "dir/c"):
        files.stage(name, b"keep")
    for args in (("", "delete", ["a"]), ("k", "other", ["a"]), ("k", "move", ["a"]),
                 ("k", "delete", []), ("k", "delete", ["a", "a"]), ("k", "delete", "ab"),
                 ("k", "delete", ["a", "../b"]), ("k", "delete", ["a", "dir"]),
                 ("k", "delete", ["a", "missing"])):
        with pytest.raises((StorageError, ValueError)):
            files.finalize(*args)
    assert files.read("a") == b"keep"
    unlink = Path.unlink

    def fail_second(path):
        if path == root / "b":
            raise PermissionError(str(path))
        unlink(path)

    monkeypatch.setattr(Path, "unlink", fail_second)
    with pytest.raises(StorageError, match="1/3") as error:
        files.finalize("approved", "delete", ["a", "b", "dir/c"])
    assert str(root) not in str(error.value)
    assert not (root / "a").exists() and files.read("b") == files.read("dir/c") == b"keep"


def test_mapping_legacy_upsert_intersection_remove(files, root):
    with pytest.raises(ValueError):
        files.mapping()
    assert files.mapping(original="unknown") == () and not root.exists()
    legacy = FileMapStore(root / "file_map.json")
    legacy.upsert("a", "x.md")
    files.update_map([row(" b ", "dir/y.md")])
    assert files.mapping(original="b", relative=r"dir\y.md") == (row("b", "dir/y.md"),)
    assert files.mapping(original="a", relative="dir/y.md") == ()
    files.update_map([row("a", "dir/y.md")])
    assert files.mapping(original="b") == files.mapping(relative="x.md") == ()
    assert legacy.get_by_original("a").markdown_path == "dir/y.md"
    files.update_map([row("c", "z.md")], remove=["dir/y.md"])
    assert files.mapping(relative="z.md") == (row("c", "z.md"),)
    assert files.mapping(original="a") == ()


def test_mapping_conflicts_and_atomic_failure(files, root, monkeypatch):
    files.update_map([row("a", "1")])
    path = root / "file_map.json"
    before = path.read_bytes()
    for original, relative in (("b", "3"), ("c", "2"), ("c", "../outside")):
        with pytest.raises(ValueError):
            files.update_map([row("b", "2"), row(original, relative)], remove=["1"])
    assert path.read_bytes() == before

    def fail(src, dst):
        assert Path(src).parent == root and dst == path and path.read_bytes() == before
        raise PermissionError(str(path))

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(StorageError) as error:
        files.update_map([row("a", "2")])
    assert str(root) not in str(error.value)
    assert path.read_bytes() == before and list(root.iterdir()) == [path]


def test_readonly_missing_and_damaged_map(root):
    files = LiteDocumentFiles(root, read_only=True)
    assert files.mapping(relative="x") == ()
    for action in (lambda: files.update_map([row("a", "x")]), lambda: files.stage("x", b""),
                   lambda: files.finalize("approved", "delete", ["x"]), lambda: files.read("x")):
        with pytest.raises(StorageError):
            action()
    assert not root.exists()
    root.mkdir()
    path = root / "file_map.json"
    path.write_bytes(b"{")
    with pytest.raises(StorageError) as error:
        files.mapping(original="a")
    assert str(root) not in str(error.value) and path.read_bytes() == b"{"
