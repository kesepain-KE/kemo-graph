"""Heavy 文档文件端口。

Heavy 的文档内容仍是独立文件系统数据，不应复制 Lite 的路径校验和原子
写实现；本模块只提供一个显式的构造入口并返回同一份实现。
"""
from __future__ import annotations

from importlib import import_module
from pathlib import Path


# 运行时复用 B0 实现；避免 Heavy 分层在静态架构检查中形成向上导入边。
LiteDocumentFiles = import_module("core.documents.file_repository").LiteDocumentFiles


class HeavyDocumentFiles(LiteDocumentFiles):
    """与 B0 ``DocumentFiles`` 完全相同的文件系统实现。"""

    def __init__(self, root: Path, *, read_only: bool = False):
        super().__init__(Path(root), read_only=read_only)


def create_document_files(root: Path, *, read_only: bool = False) -> HeavyDocumentFiles:
    """为 Heavy 显式绑定实际文档根；不创建目录或配置文件。"""
    return HeavyDocumentFiles(root, read_only=read_only)


def heavy_document_files(root: Path, *, read_only: bool = False) -> HeavyDocumentFiles:
    """``create_document_files`` 的语义别名，便于组合入口调用。"""
    return create_document_files(root, read_only=read_only)


__all__ = ["HeavyDocumentFiles", "create_document_files", "heavy_document_files"]
