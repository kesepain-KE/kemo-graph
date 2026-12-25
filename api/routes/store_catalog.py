"""Local, explicit web registrations. Never discover stores by walking allowed roots."""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import yaml
from fastapi import Request

from api.routes.dependencies import Context
from api.routes.system import _is_loopback_host
from core.service import KnowledgeBaseService
from core.settings import load_config
from core.storage.portable.manifest import load_store_manifest
from core.storage.portable.models import PortableStoreError
from core.storage.portable.paths import resolve_store_paths, _assert_initialized_layout


DEFAULT = dict(store_id="default", display_name="默认知识库", kind="default",
               scope=None, available=True, read_only=False)


def require_local(request: Request) -> None:
    if not request.client or not _is_loopback_host(request.client.host):
        raise PermissionError


def _overlap(context: Context, paths) -> bool:
    for default in (context.data_dir, context.external_dir, context.external_dir.parent / "originals"):
        default = default.resolve()
        if (default == paths.store_root or default.is_relative_to(paths.storage_root)
                or paths.storage_root.is_relative_to(default)):
            return True
    return False


def catalog(context: Context):
    path = context.config_path.with_name("web-stores.yaml")
    if not path.is_file():
        return {}, []
    try:
        document = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, yaml.YAMLError):
        return {}, ["无法读取知识库登记表"]
    if not isinstance(document, dict) or set(document) != {"stores"} or not isinstance(document["stores"], list):
        return {}, ["知识库登记表格式无效"]
    try:
        settings = load_config(context.config_path, create_missing=False)
    except (OSError, ValueError, RuntimeError):
        return {}, ["无法核对知识库访问范围"]
    if not settings.portable_stores.enabled or not settings.portable_stores.allowed_roots:
        return {}, ["未启用独立知识库或未配置允许访问的根目录"] if document["stores"] else []

    warnings = []
    entries = []
    for index, item in enumerate(document["stores"], 1):
        if (not isinstance(item, dict) or set(item) != {"store_id", "store_root"}
                or not isinstance(item["store_id"], str) or not isinstance(item["store_root"], str)
                or not Path(item["store_root"]).is_absolute()):
            warnings.append(f"第 {index} 项登记格式无效")
            continue
        try:
            key = str(UUID(item["store_id"]))
            if key != item["store_id"].lower():
                raise ValueError
            paths = resolve_store_paths(item["store_root"], settings=settings)
            entries.append((index, key, paths))
        except (ValueError, RuntimeError, OSError):
            warnings.append(f"第 {index} 项身份或访问范围无效")

    ids = Counter(key for _, key, _ in entries)
    roots = Counter(paths.store_root for _, _, paths in entries)
    stores = {}
    for index, key, paths in entries:
        try:
            if ids[key] > 1 or roots[paths.store_root] > 1 or _overlap(context, paths):
                warnings.append(f"第 {index} 项与默认库或其他登记冲突")
                continue
            manifest = load_store_manifest(paths.store_root, settings=settings)
            if str(UUID(manifest.store_id)) != key or Path(manifest.display_name).is_absolute():
                raise PortableStoreError("身份不一致")
            _assert_initialized_layout(paths)
        except (ValueError, TypeError, RuntimeError, OSError):
            warnings.append(f"第 {index} 项清单或存储结构无效")
            continue
        stores[key] = (manifest, paths)
    return stores, warnings


def bind_view(store_id: str, context: Context) -> KnowledgeBaseService:
    if store_id == "default":
        data_dir, external_dir = context.data_dir, context.external_dir
    else:
        stores, _ = catalog(context)
        if store_id not in stores:
            raise FileNotFoundError
        _, paths = stores[store_id]
        data_dir, external_dir = paths.storage_root, paths.external_dir
    service = KnowledgeBaseService(
        settings=context.settings, config_path=context.config_path,
        data_dir=data_dir, external_dir=external_dir,
    )
    service.context.paths = replace(service.paths, read_only=True)
    return service
