from __future__ import annotations
from core.storage.portable.paths import _assert_initialized_layout
from collections import deque
from concurrent.futures import FIRST_COMPLETED, wait
from dataclasses import asdict
from time import monotonic
from pathlib import Path
from typing import Any, Sequence
from core.settings import AppConfig, DEFAULT_CONFIG_PATH
from core.settings import load_config
from core.service.facade import KnowledgeBaseService
from core.retrieval.execution import STORE_POOL, RetrievalBusyError, query_capacity
from core.storage.portable.models import PortableStoreError
from core.storage.portable.paths import resolve_store_paths, _unique_roots
from core.storage.portable.manifest import load_store_manifest

def create_store_service(
    store_root: Path | str,
    *,
    settings: AppConfig | None = None,
    config_path: Path | str | None = None,
) -> KnowledgeBaseService:
    """创建严格绑定到指定分布式 Store 的核心服务。"""

    active_settings = settings or load_config(config_path or DEFAULT_CONFIG_PATH)
    paths = resolve_store_paths(
        store_root,
        settings=active_settings,
        require_initialized=True,
    )
    load_store_manifest(paths.store_root, settings=active_settings)
    _assert_initialized_layout(paths)
    return KnowledgeBaseService(
        settings=active_settings,
        data_dir=paths.storage_root,
        external_dir=paths.external_dir,
        config_path=config_path or DEFAULT_CONFIG_PATH,
    )

def describe_store(
    store_root: Path | str,
    *,
    settings: AppConfig | None = None,
    config_path: Path | str | None = None,
    initialized_now: bool = False,
) -> dict[str, Any]:
    active_settings = settings or load_config(config_path or DEFAULT_CONFIG_PATH)
    paths = resolve_store_paths(
        store_root,
        settings=active_settings,
        require_initialized=True,
    )
    manifest = load_store_manifest(paths.store_root, settings=active_settings)
    status = create_store_service(
        paths.store_root,
        settings=active_settings,
        config_path=config_path,
    ).status()
    return {
        "manifest": asdict(manifest),
        "store_root": str(paths.store_root),
        "storage_root": str(paths.storage_root),
        "data_dir": str(paths.storage_root),
        "external_dir": str(paths.external_dir),
        "originals_dir": str(paths.external_dir.parent / "originals"),
        "initialized_now": initialized_now,
        "status": status,
    }

def _route(roots: list[Path], query: str, limit: int | None) -> tuple[str, list[Path]]:
    # 路由不预读清单，避免挂起的网络盘在单库超时边界之外阻塞查询。
    if limit is None:
        return "all", roots
    text = query.casefold()
    if any(word in text for word in ("所有知识库", "全部知识库", "all stores")):
        return "all", roots
    named = [root for root in roots if len(root.name) > 1 and root.name.casefold() in text]
    if named:
        return "named", named[:limit]
    if any(word in text for word in ("记忆", "上次", "之前说", "remember", "memory")):
        memories = [
            root for root in roots
            if "memory" in root.name.casefold() or "记忆" in root.name
        ]
        if memories:
            return "memory", memories[:limit]
    return "default", roots[:limit]


def _run_store(
    root: Path, query: str, mode: str, settings: AppConfig, config_path: Path | str | None,
    force: bool, top_k: int | None, graph_depth: int, deadline: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    with query_capacity(settings, deadline, embedding=mode != "graph", store=True):
        manifest = load_store_manifest(root, settings=settings)
        service = create_store_service(root, settings=settings, config_path=config_path)
        if monotonic() >= deadline:
            raise TimeoutError("打开知识库超时")
        result = _query_store(
            service, query, mode=mode, force=force, top_k=top_k, graph_depth=graph_depth,
        )
        if monotonic() >= deadline:
            raise TimeoutError("单库查询超时")
        meta = {
            "store_id": manifest.store_id, "scope": manifest.scope,
            "owner_id": manifest.owner_id, "store_root": manifest.root_path,
        }
        return {"store": meta, "result": result}, _mergeable_items(mode, result, meta)


def federated_query(
    store_roots: Sequence[Path | str],
    query: str,
    *,
    mode: str = "hybrid",
    settings: AppConfig | None = None,
    config_path: Path | str | None = None,
    force: bool = False,
    top_k: int | None = None,
    graph_depth: int = 3,
) -> dict[str, Any]:
    """独立查询多个位置，在内存中融合并隔离单 Store 故障。"""

    if mode not in {"graph", "rag", "hybrid", "global", "answer"}:
        raise PortableStoreError("联合查询 mode 必须为 graph、rag、hybrid、global 或 answer")
    if not isinstance(query, str) or not query.strip():
        raise PortableStoreError("query 不能为空")
    roots = _unique_roots(store_roots)
    if not roots:
        raise PortableStoreError("联合查询至少需要一个 store_root")

    active_settings = settings or load_config(config_path or DEFAULT_CONFIG_PATH)
    config = active_settings.federation
    intent, selected = _route(roots, query, config.route_limit)
    queued = deque(selected)
    workers = min(len(selected), config.max_workers, config.provider_concurrency)
    if mode != "graph":
        workers = min(workers, config.embedding_concurrency)
    running = {}
    completed = {}
    errors = {}

    def failure(root: Path, exc: Exception) -> None:
        errors[root] = {
            "store_root": str(root), "error_type": type(exc).__name__, "message": str(exc),
        }

    try:
        while queued or running:
            while queued and len(running) < workers:
                root = queued.popleft()
                deadline = monotonic() + config.store_timeout_seconds
                try:
                    future = STORE_POOL.submit(
                        _run_store, root, query.strip(), mode, active_settings,
                        config_path, force, top_k, graph_depth, deadline,
                    )
                except RetrievalBusyError as exc:
                    failure(root, exc)
                    continue
                running[future] = root, deadline
            if not running:
                break
            nearest = min(deadline for _, deadline in running.values())
            wait(running, timeout=max(0.0, nearest - monotonic()), return_when=FIRST_COMPLETED)
            for future, (root, deadline) in list(running.items()):
                if not future.done() and monotonic() < deadline:
                    continue
                del running[future]
                try:
                    if not future.done():
                        future.cancel()
                        raise TimeoutError("单库查询超时")
                    completed[root] = future.result()
                except Exception as exc:
                    failure(root, exc)
    finally:
        for future in running:
            future.cancel()
    successes = [completed[root][0] for root in selected if root in completed]
    failures = [errors[root] for root in selected if root in errors]
    merged_items = _fuse_results(list(completed.values()), active_settings.query_planning.rrf_k)
    if top_k is not None:
        merged_items = merged_items[:top_k]
    return {
        "query": query.strip(),
        "mode": mode,
        "stores_requested": len(roots),
        "routing_intent": intent,
        "stores_skipped": [str(root) for root in roots if root not in selected],
        "partial": bool(successes and failures),
        "stores_succeeded": len(successes),
        "stores_failed": failures,
        "stores": successes,
        "merged_results": merged_items,
    }

def _query_store(
    service: KnowledgeBaseService,
    query: str,
    *,
    mode: str,
    force: bool,
    top_k: int | None,
    graph_depth: int,
) -> dict[str, Any]:
    if mode == "graph":
        return service.query_graph(query, depth=graph_depth, force=force)
    if mode == "rag":
        return service.query_rag(query, top_k=top_k, force=force)
    if mode == "hybrid":
        return service.query_hybrid(
            query,
            graph_depth=graph_depth,
            rag_top_k=top_k,
            force=force,
        )
    if mode == "global":
        return service.query_global(query, top_k=top_k or 5, force=force)
    return service.query_answer(
        query,
        graph_depth=graph_depth,
        rag_top_k=top_k,
        force=force,
    )

def _mergeable_items(
    mode: str,
    result: dict[str, Any],
    store: dict[str, Any],
) -> list[dict[str, Any]]:
    if mode == "rag":
        values = result.get("results", [])
    elif mode == "hybrid":
        rag = result.get("rag", {})
        values = rag.get("results", []) if isinstance(rag, dict) else []
    elif mode == "answer":
        retrieval = result.get("retrieval", {})
        rag = retrieval.get("rag", {}) if isinstance(retrieval, dict) else {}
        values = rag.get("results", []) if isinstance(rag, dict) else []
    elif mode == "global":
        values = result.get("communities", [])
    else:
        values = result.get("hit_nodes", [])
    items: list[dict[str, Any]] = []
    for value in values if isinstance(values, list) else []:
        if isinstance(value, dict):
            item = value.copy()
            item["store"] = store
            item["federated_score"] = float(item.get("score", item.get("match_score", 0.0)) or 0.0)
            items.append(item)
    return items


def _fuse_results(
    rankings: list[tuple[dict[str, Any], list[dict[str, Any]]]], k: int,
) -> list[dict[str, Any]]:
    if len(rankings) == 1:
        # 单库以本地最终排序为准，重排后的顺序不一定按原分数单调，也不能去重。
        entry, items = rankings[0]
        for rank, item in enumerate(items, 1):
            item["rrf_score"] = 1.0 / (k + rank)
            item["store_ranks"] = [{"store_id": entry["store"]["store_id"], "rank": rank}]
        return items
    fused = {}
    for entry, items in sorted(rankings, key=lambda value: value[0]["store"]["store_id"]):
        store = entry["store"]
        seen = set()
        for rank, item in enumerate(items, 1):
            identifier = item.get("chunk_id", item.get("node_id", item.get("group_id")))
            content = item.get("content") or item.get("summary")
            # 局部 ID 可碰撞：只有稳定 ID 与正文均相同才跨库累加。
            if identifier is not None and isinstance(content, str) and content:
                key = (str(identifier), content, str(item.get("keyword", "")))
            else:
                key = (store["store_id"], rank)
            if key in seen:
                continue
            seen.add(key)
            if key not in fused:
                fused[key] = {**item, "rrf_score": 0.0, "store_ranks": []}
            hit = fused[key]
            hit["rrf_score"] += 1.0 / (k + rank)
            hit["store_ranks"].append({"store_id": store["store_id"], "rank": rank})
    results = list(fused.values())
    for item in results:
        item["federated_score"] = item["rrf_score"]
    return sorted(results, key=lambda item: (
        -item["rrf_score"], item["store"]["store_id"], item["store_ranks"][0]["rank"],
    ))


from core.common import now_iso as _now_iso
from core.common import write_json_atomic as _write_json_atomic
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4
from core.settings import AppConfig
from core.settings import load_config
from core.storage import initialize_databases
from core.storage.portable.models import STORAGE_DIRECTORY_NAME, STORE_MANIFEST_VERSION, PortableStoreError, PortableStoreManifest
from core.storage.portable.paths import resolve_store_paths
from core.storage.portable.manifest import load_store_manifest, _validated_scope, _optional_text


def initialize_store(
    store_root: Path | str,
    *,
    scope: str,
    owner_id: str | None = None,
    display_name: str | None = None,
    settings: AppConfig | None = None,
) -> dict[str, Any]:
    """初始化独立数据库、索引、规范 Markdown 目录和稳定清单。"""

    active_settings = settings or load_config()
    normalized_scope = _validated_scope(scope)
    normalized_owner = _optional_text(owner_id)
    paths = resolve_store_paths(store_root, settings=active_settings)
    if paths.store_root.exists() and not paths.store_root.is_dir():
        raise PortableStoreError(f"store_root 不是目录：{paths.store_root}")
    paths.store_root.mkdir(parents=True, exist_ok=True)

    if paths.manifest_path.exists():
        manifest = load_store_manifest(paths.store_root, settings=active_settings)
        if manifest.scope != normalized_scope:
            raise PortableStoreError(
                f"知识位置已按 {manifest.scope} 初始化，不能改为 {normalized_scope}"
            )
        if normalized_owner is not None and manifest.owner_id != normalized_owner:
            raise PortableStoreError("知识位置 owner_id 与现有清单不一致")
        paths.external_dir.mkdir(parents=True, exist_ok=True)
        (paths.external_dir.parent / "originals").mkdir(parents=True, exist_ok=True)
        initialize_databases(paths.storage_root, active_settings)
        return describe_store(
            paths.store_root,
            settings=active_settings,
            initialized_now=False,
        )

    if paths.storage_root.exists() and not paths.storage_root.is_dir():
        raise PortableStoreError(f"存储路径不是目录：{paths.storage_root}")
    if paths.storage_root.exists() and any(paths.storage_root.iterdir()):
        raise PortableStoreError(
            f"存储目录非空但缺少 manifest.json：{paths.storage_root}"
        )

    paths.external_dir.mkdir(parents=True, exist_ok=True)
    (paths.external_dir.parent / "originals").mkdir(parents=True, exist_ok=True)
    initialize_databases(paths.storage_root, active_settings)
    now = _now_iso()
    manifest = PortableStoreManifest(
        schema_version=STORE_MANIFEST_VERSION,
        store_id=str(uuid4()),
        display_name=(
            _optional_text(display_name)
            or f"{normalized_scope} @ {paths.store_root.name}"
        ),
        scope=normalized_scope,
        owner_id=normalized_owner,
        root_path=str(paths.store_root),
        storage_directory=STORAGE_DIRECTORY_NAME,
        created_at=now,
        updated_at=now,
    )
    _write_json_atomic(paths.manifest_path, asdict(manifest))
    return describe_store(
        paths.store_root,
        settings=active_settings,
        initialized_now=True,
    )
