"""Heavy DocumentFiles 与 B0 LiteDocumentFiles 的兼容行为测试。"""
from inspect import signature
import hashlib
import os
from typing import get_protocol_members

import pytest

from core.documents import file_repository as file_module
from core.documents.file_map import FileMapStore
from core.documents.file_repository import LiteDocumentFiles
from core.storage.contracts.repository import DocumentFiles, Mapping, StorageError
from core.storage.heavy_repository.files import HeavyDocumentFiles, create_document_files


def mapping(original, relative):
    return Mapping(original=original, relative=relative)


def test_signatures_factory_and_no_eager_creation(tmp_path):
    names = get_protocol_members(DocumentFiles)
    assert len(names) == 6
    for name in names:
        assert getattr(HeavyDocumentFiles, name) is getattr(LiteDocumentFiles, name)
        assert signature(getattr(HeavyDocumentFiles, name), eval_str=True) == signature(
            getattr(DocumentFiles, name), eval_str=True)
    root = tmp_path / "not-created"
    files = create_document_files(root)
    assert isinstance(files, LiteDocumentFiles)
    ro = create_document_files(root, read_only=True)
    assert ro.mapping(original="unknown") == ()
    with pytest.raises(StorageError, match="只读"):
        ro.stage("blocked", b"")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("field", ["size", "mtime_ns", "file_id"])
def test_stage_read_hash_and_read_during_change(tmp_path, monkeypatch, field):
    root = tmp_path / "docs"
    files = create_document_files(root)
    name = "附件/a.bin"
    content = b"\0\xffabc"
    with pytest.raises(StorageError):
        files.stat(name)
    with pytest.raises(StorageError):
        files.stage(name, b"new", "missing")
    assert not root.exists()
    stamp = files.stage(name, content)
    assert stamp.path == name and stamp.size == len(content)
    assert stamp.digest == hashlib.sha256(content).hexdigest()
    assert files.read(name, stamp.digest.upper()) == content
    with pytest.raises(StorageError):
        files.read(name, "bad")
    with pytest.raises(StorageError):
        files.stage(name, b"new", "bad")
    assert files.read(name) == content
    before = files.stage(name, b"next", stamp.digest)
    assert before.digest == hashlib.sha256(b"next").hexdigest()
    calls = 0
    original_identity = file_module._identity

    def changing_identity(path):
        nonlocal calls
        calls += 1
        size, mtime, identity = original_identity(path)
        if calls == 1:
            return size, mtime, identity
        return (size + (field == "size"), mtime + (field == "mtime_ns"),
                identity + "-changed" if field == "file_id" else identity)

    monkeypatch.setattr(file_module, "_identity", changing_identity)
    with pytest.raises(StorageError, match="读取期间文档已变化"):
        files.read(name)
    monkeypatch.setattr(file_module, "_identity", original_identity)
    assert files.stat(name) == before


def test_invalid_paths_are_value_errors(tmp_path):
    files = create_document_files(tmp_path / "docs")
    invalid = ["", " ", ".", "..", "../outside", "a/../b", r"a\..\b", "/abs",
               r"C:\abs", "D:rel", r"\\host\share", "a//b", "file:stream", "NUL",
               "file_map.json", "a/.. /b", "a\0b"]
    for name in invalid:
        for action in (lambda name=name: files.stage(name, b"x"), lambda name=name: files.read(name),
                       lambda name=name: files.stat(name),
                       lambda name=name: files.finalize("key", "delete", [name]),
                       lambda name=name: files.mapping(relative=name),
                       lambda name=name: files.update_map([mapping("a", name)]),
                       lambda name=name: files.update_map([], [name])):
            with pytest.raises(ValueError):
                action()
    assert not (tmp_path / "docs").exists()


def test_link_or_reparse_point_is_storage_error(tmp_path):
    root = tmp_path / "docs"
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
    files = create_document_files(root)
    for action in (lambda: files.read("linked/secret"), lambda: files.stat("linked/secret"),
                   lambda: files.stage("linked/new", b""),
                   lambda: files.finalize("key", "delete", ["linked/secret"]),
                   lambda: files.mapping(relative="linked/secret"),
                   lambda: files.update_map([mapping("id", "linked/secret")])):
        with pytest.raises(StorageError, match="链接或重解析点"):
            action()
    assert secret.read_bytes() == b"keep" and not (other / "new").exists()
    assert not (root / "file_map.json").exists()


def test_non_independent_file_is_rejected(tmp_path):
    root = tmp_path / "docs"
    root.mkdir()
    original = tmp_path / "outside"
    original.write_bytes(b"keep")
    (root / "alias").hardlink_to(original)
    files = create_document_files(root)
    for action in (lambda: files.read("alias"), lambda: files.stat("alias"),
                   lambda: files.stage("alias", b"changed"),
                   lambda: files.finalize("key", "delete", ["alias"])):
        with pytest.raises(StorageError, match="独立的普通文件"):
            action()
    assert (root / "alias").samefile(original) and original.read_bytes() == b"keep"


def test_finalize_publish_move_delete_restore_and_preflight(tmp_path):
    root = tmp_path / "docs"
    files = create_document_files(root)
    files.stage("old", b"old")
    files.stage("staged", b"new")
    files.stage("backup", b"backup")
    files.finalize("1", "publish", ["staged", "old"])
    assert files.read("old") == b"new" and not (root / "staged").exists()
    with pytest.raises(StorageError, match="移动目标已存在"):
        files.finalize("2", "move", ["old", "backup"])
    assert files.read("old") == b"new" and files.read("backup") == b"backup"
    files.finalize("2", "move", ["old", "next"])
    assert files.read("next") == b"new" and not (root / "old").exists()
    files.finalize("3", "restore", ["backup", "next"])
    assert files.read("next") == b"backup" and not (root / "backup").exists()
    files.stage("keep", b"safe")
    files.finalize("4", "delete", ["next"])
    assert not (root / "next").exists() and files.read("keep") == b"safe"
    for args in (("", "delete", ["keep"]), ("k", "other", ["keep"]),
                 ("k", "delete", []), ("k", "delete", ["keep", "keep"]),
                 ("k", "move", ["keep"]), ("k", "delete", "keep")):
        with pytest.raises(ValueError):
            files.finalize(*args)
    with pytest.raises(StorageError):
        files.finalize("k", "delete", ["keep", "missing"])
    assert files.read("keep") == b"safe"


def test_mapping_bidirectional_replace_conflict_and_legacy(tmp_path):
    root = tmp_path / "docs"
    files = create_document_files(root)
    with pytest.raises(ValueError):
        files.mapping()
    assert files.mapping(original="unknown") == () and not root.exists()
    legacy = FileMapStore(root / "file_map.json")
    legacy.upsert("a", "x.md")
    assert files.mapping(relative="x.md") == (mapping("a", "x.md"),)
    files.update_map([mapping(" b ", "dir/y.md")])
    assert files.mapping(original="b", relative=r"dir\y.md") == (mapping("b", "dir/y.md"),)
    files.update_map([mapping("a", "dir/y.md")])
    assert files.mapping(original="b") == files.mapping(relative="x.md") == ()
    assert files.mapping(original="a") == files.mapping(relative="dir/y.md") == (mapping("a", "dir/y.md"),)
    files.update_map([mapping("c", "z.md")], remove=["dir/y.md"])
    assert files.mapping(original="a") == ()
    assert files.mapping(relative="z.md") == (mapping("c", "z.md"),)
    files.update_map([mapping("d", "d.md")])
    before = (root / "file_map.json").read_bytes()
    for additions, remove in (([mapping("x", "1"), mapping("x", "2")], []),
                              ([mapping("x", "1"), mapping("y", "1")], []),
                              ([mapping("x", "z.md")], ["z.md"])):
        with pytest.raises(ValueError, match="同批映射路径冲突"):
            files.update_map(additions, remove)
        assert (root / "file_map.json").read_bytes() == before


def test_read_only_zero_write_and_damaged_map(tmp_path):
    root = tmp_path / "docs"
    files = create_document_files(root)
    files.stage("a", b"safe")
    files.update_map([mapping("original", "a")])

    def snapshot():
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.iterdir()}

    before = snapshot()
    ro = create_document_files(root, read_only=True)
    assert ro.read("a", ro.stat("a").digest) == b"safe"
    assert ro.mapping(relative="a") == (mapping("original", "a"),)
    for action in (lambda: ro.stage("b", b"x"), lambda: ro.finalize("k", "delete", ["a"]),
                   lambda: ro.update_map([mapping("a", "a")])):
        with pytest.raises(StorageError, match="只读"):
            action()
    assert snapshot() == before
    damaged = root / "file_map.json"
    damaged.write_bytes(b"{")
    with pytest.raises(StorageError):
        ro.mapping(original="a")
    assert damaged.read_bytes() == b"{"


def test_heavy_and_lite_use_same_file_semantics(tmp_path):
    heavy = create_document_files(tmp_path / "heavy")
    lite = LiteDocumentFiles(tmp_path / "lite")
    for files in (heavy, lite):
        stamp = files.stage("a.md", b"abc")
        assert files.read("a.md", stamp.digest) == b"abc"
        files.update_map([mapping("source", "a.md")])
        assert files.mapping(original="source") == (mapping("source", "a.md"),)
        files.finalize("publish", "move", ["a.md", "b.md"])
        assert files.read("b.md") == b"abc"
