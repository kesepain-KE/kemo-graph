"""B0 组合入口；只选择后端，不加载配置或迁移数据库。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, ContextManager

from core.settings import AppConfig
from core.storage.contracts import StorageError
from core.storage.portable import STORAGE_DIRECTORY_NAME

if TYPE_CHECKING:
    from core.storage.heavy_repository import HeavyFactory
    from core.storage.lite_repository import LiteFactory


def open_factory(
    settings: AppConfig, root: Path | str, read_only: bool = False, *,
    external_dir: Path | str | None = None,
) -> ContextManager[LiteFactory | HeavyFactory]:
    root = Path(root).expanduser().resolve()
    # Heavy 受管目录也有 manifest.json；只有明确的 Portable 布局走只读 Lite。
    if root.name.casefold() == STORAGE_DIRECTORY_NAME.casefold():
        storage = settings.storage.model_copy(update={"backend": "sqlite"})
        settings = settings.model_copy(update={"storage": storage})
        read_only = True
        if external_dir is None:
            external_dir = root / "content" / "markdown"

    backend = settings.storage.backend
    if backend == "postgresql":
        for name in ("KEMO_GRAPH_PG_DSN", "KEMO_GRAPH_QDRANT_URL"):
            if not os.getenv(name, "").strip():
                raise StorageError(f"Heavy 需要 {name}，禁止回退 sqlite")
        try:
            from core.storage.heavy_repository import HeavyFactory
        except ImportError:
            raise StorageError("Heavy 需要 requirements-heavy.txt，禁止回退 sqlite") from None
        return HeavyFactory.open(settings, root, read_only, external_dir=external_dir)
    if backend != "sqlite":
        raise StorageError(f"B0 Factory 不支持后端 {backend!r}，禁止回退 sqlite")

    from core.storage.lite_repository import LiteFactory

    return LiteFactory.open(settings, root, read_only, external_dir=external_dir)
