from __future__ import annotations

import json
import hashlib
import os
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_serializer, model_validator

from core.settings.errors import ConfigLoadError


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config" / "config.yaml"
GRAPH_EXTRACTION_PROFILE_VERSION = "sparse-v2"


class EntityExtractionConfig(BaseModel):
    """实体抽取配置。"""

    model_config = ConfigDict(extra="ignore")

    candidate_l1: int = Field(default=20, ge=1, le=900)
    candidate_l2: int = Field(default=100, ge=1, le=900)
    candidate_l3: int = Field(default=50, ge=0, le=900)
    candidate_l4: int = Field(default=100, ge=1, le=900)
    legacy_scan_limit: int = Field(default=4096, ge=1, le=65536)
    method: str = "llm"
    max_entities: int = Field(default=10, ge=1)

    @field_validator("method")
    @classmethod
    def validate_method(cls, value: str) -> str:
        if value not in {"llm", "rule"}:
            raise ValueError("method 必须为 llm 或 rule")
        return value


class KemoConfig(BaseModel):
    """kemo-adapter-api 网关协议配置。"""

    model_config = ConfigDict(extra="ignore")

    base_url: str = "http://127.0.0.1:7531"
    api_key: str = Field(default="", repr=False)
    api_key_env: str = "KEMO_API_KEY"
    protocol_version: str = "2.0"
    request_timeout: int = Field(default=900, ge=60, le=3600)

    @field_validator("api_key")
    @classmethod
    def normalize_api_key(cls, value: str) -> str:
        return value.strip()

    @field_validator("protocol_version")
    @classmethod
    def validate_protocol_version(cls, value: str) -> str:
        # Existing 1.0 config files are upgraded in memory.  The provider
        # always emits the current Kemo 2.0 wire contract after migration.
        if value not in {"1.0", "2.0"}:
            raise ValueError("kemo.protocol_version 仅支持 2.0")
        return "2.0"


class ModelSelectionConfig(BaseModel):
    """统一 Kemo 网关下各项能力使用的模型。"""

    model_config = ConfigDict(extra="ignore")

    llm: str = "deepseek-deepseek-v4-flash"
    embedding: str = "siliconflow-Qwen-Qwen3-VL-Embedding-8B"
    embedding_dimensions: int = Field(default=4096, ge=1)
    rerank: str = "siliconflow-Qwen-Qwen3-VL-Reranker-8B"

    @field_validator("llm", "embedding", "rerank")
    @classmethod
    def validate_model_name(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("模型名称不能为空")
        return normalized


class VectorSearchConfig(BaseModel):
    """实体和群组向量检索的融合参数。"""

    model_config = ConfigDict(extra="ignore")

    entity_weight: float = Field(default=0.8, ge=0.0, le=2.0)
    community_weight: float = Field(default=0.6, ge=0.0, le=2.0)
    entity_top_k: int = Field(default=5, ge=1, le=100)
    community_top_k: int = Field(default=3, ge=1, le=100)
    flat_cache_bytes: int = Field(default=256 * 1024 * 1024, ge=0)
    flat_batch_size: int = Field(default=512, ge=1, le=8192)
    flat_delta_entries: int = Field(default=10000, ge=1)
    flat_delta_ratio: float = Field(default=0.1, gt=0)
    flat_tombstone_ratio: float = Field(default=0.1, gt=0)


class QueryPlanningConfig(BaseModel):
    """查询改写、多路召回与候选融合参数。"""

    model_config = ConfigDict(extra="ignore")

    # 默认模型配置保持关闭，避免库调用方在未显式授权时新增 LLM 请求；
    # 项目的 config.yaml 使用 auto 作为面向用户的推荐档位。
    mode: str = "off"
    max_rewrites: int = Field(default=4, ge=0, le=12)
    max_subqueries: int = Field(default=3, ge=0, le=8)
    max_total_queries: int = Field(default=6, ge=1, le=16)
    semantic_drift_threshold: float = Field(default=0.58, ge=-1.0, le=1.0)
    candidate_pool_size: int = Field(default=40, ge=5, le=200)
    rrf_k: int = Field(default=60, ge=1, le=1000)
    low_confidence_rescue_count: int = Field(default=2, ge=0, le=10)

    @field_validator("mode")
    @classmethod
    def validate_mode(cls, value: str) -> str:
        if value not in {"off", "rule", "llm", "auto"}:
            raise ValueError("query_planning.mode 必须为 off、rule、llm 或 auto")
        return value

    @model_validator(mode="after")
    def validate_query_limits(self) -> "QueryPlanningConfig":
        if self.max_total_queries < 1:
            raise ValueError("max_total_queries 必须大于等于 1")
        return self


class TraversalBudget(BaseModel):
    start_nodes: int = Field(default=8, ge=1)
    max_depth: int = Field(default=2, ge=1, le=10)
    per_node: int = Field(default=20, ge=1)
    max_nodes: int = Field(default=200, ge=1)
    max_edges: int = Field(default=500, ge=1)
    max_paths: int = Field(default=30, ge=1)
    context_tokens: int = Field(default=8000, ge=1)


class GraphTraversalConfig(BaseModel):
    profile: Literal["fast", "standard", "deep"] = "standard"
    fast: TraversalBudget = TraversalBudget(
        start_nodes=3, max_depth=1, per_node=10, max_nodes=50,
        max_edges=100, max_paths=10, context_tokens=2000,
    )
    standard: TraversalBudget = TraversalBudget()
    deep: TraversalBudget = TraversalBudget(
        start_nodes=16, max_depth=4, per_node=50, max_nodes=1000,
        max_edges=3000, max_paths=100, context_tokens=32000,
    )

    @field_validator("fast", "deep", mode="before")
    @classmethod
    def merge_profile(cls, value: Any, info: Any) -> Any:
        if isinstance(value, dict):
            return {**cls.model_fields[info.field_name].default.model_dump(), **value}
        return value

    @property
    def budget(self) -> TraversalBudget:
        return getattr(self, self.profile)


class FederationConfig(BaseModel):
    route_limit: int | None = Field(default=None, ge=1)
    max_workers: int = Field(default=4, ge=1, le=64)
    provider_concurrency: int = Field(default=4, ge=1, le=64)
    embedding_concurrency: int = Field(default=2, ge=1, le=64)
    store_timeout_seconds: float = Field(default=60, gt=0, allow_inf_nan=False)


class PortableStoreConfig(BaseModel):
    """分布式绝对路径知识库存储与 API 访问边界。"""

    model_config = ConfigDict(extra="ignore")

    enabled: bool = True
    allowed_roots: list[str] = Field(default_factory=list)

    @field_validator("allowed_roots")
    @classmethod
    def validate_allowed_roots(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for value in values:
            if not isinstance(value, str) or not value.strip():
                raise ValueError("portable_stores.allowed_roots 不能包含空路径")
            path = Path(value.strip()).expanduser()
            if not path.is_absolute():
                raise ValueError("portable_stores.allowed_roots 必须全部使用绝对路径")
            resolved = str(path.resolve(strict=False))
            key = os.path.normcase(resolved)
            if key not in seen:
                seen.add(key)
                normalized.append(resolved)
        return normalized


class WebConfig(BaseModel):
    """Web 服务监听地址；命令行参数和进程环境变量可覆盖。"""

    host: str = Field(default="127.0.0.1", min_length=1)
    port: int = Field(default=8000, ge=1, le=65535)


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    backend: Literal["sqlite", "postgresql"] = "sqlite"
    pool_size: int = Field(default=4, ge=1)
    timeout_seconds: int = Field(default=15, ge=1)


class MaintenanceConfig(BaseModel):
    """Lite 维护预算；不改变普通检索和入库的默认值。"""

    batch_documents: int = Field(default=32, ge=1, le=1024)
    reserve_disk_mib: int = Field(default=512, ge=0)
    reserve_memory_mib: int = Field(default=256, ge=0)
    vector_capacity: int = Field(default=3_000_000, ge=1)
    connection_limit: int = Field(default=16, ge=1)
    timeout_seconds: int = Field(default=86400, ge=1)
    period_timeouts: dict[str, int] = Field(default_factory=lambda: {
        "realtime": 60, "hourly": 900, "daily": 7200, "weekly": 14400,
        "monthly": 28800, "quarterly": 43200, "yearly": 86400,
    })
    backup_max_age_hours: int = Field(default=36, ge=1)
    vector_space_id: str | None = Field(default=None, min_length=1)
    model_revision: str = Field(default="default", min_length=1)


class AppConfig(BaseModel):
    """config/config.yaml 的权威配置模型。"""

    model_config = ConfigDict(extra="ignore")

    max_query_depth: int = Field(default=5, ge=1, le=10)
    default_confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    max_documents: int = Field(default=250_000, ge=1)
    scan_warn_ratio: float = Field(default=0.8, gt=0, le=1)
    scan_hash_block_bytes: int = Field(default=1024 * 1024, ge=4096, le=16 * 1024 * 1024)
    scan_max_hash_bytes: int | None = Field(default=None, ge=1)
    web_node_load_depth: int = Field(default=2, ge=1, le=5)
    web_node_label_threshold: int = Field(default=3, ge=1, le=100)
    summary_trigger_file_count: int = Field(default=5, ge=1, le=1000)
    summary_trigger_time: str = "03:00"

    rag_similarity_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    default_top_k: int = Field(default=10, ge=1, le=100)
    search_cache_enabled: bool = True
    search_cache_max_entries: int = Field(default=10000, ge=100, le=100000)
    search_cache_max_bytes: int = Field(
        default=256 * 1024 * 1024,
        ge=1024 * 1024,
        le=10 * 1024 * 1024 * 1024,
    )
    chunking_mode: str = "fixed"
    chunking_llm_max_input_chars: int = Field(default=8000, ge=2000, le=50000)
    chunk_small_size: int = Field(default=128, ge=64, le=2048)
    chunk_size: int = Field(default=512, ge=128, le=4096)
    chunk_large_size: int = Field(default=1024, ge=256, le=8192)
    chunk_overlap: int = Field(default=64, ge=0, le=512)
    embedding_batch_size: int = Field(default=8, ge=1, le=256)
    rerank_top_n: int = Field(default=5, ge=1, le=50)
    graph_tool_max_iterations: int = Field(default=40, ge=1, le=200)
    graph_build_mode: str = "auto"
    # 图谱默认采用粗粒度，避免长文档被拆成大量细碎节点和关系。
    graph_extract_granularity: str = "large"
    graph_extract_chunk_size: int = Field(default=12000, ge=2000, le=100000)
    graph_extract_concurrency: int = Field(default=3, ge=1, le=8)
    graph_path_limit: int = Field(default=50, ge=1, le=500)
    graph_traversal: GraphTraversalConfig = Field(default_factory=GraphTraversalConfig)
    federation: FederationConfig = Field(default_factory=FederationConfig)
    hybrid_timeout_seconds: float = Field(default=120, gt=0, allow_inf_nan=False)
    graph_organize_similarity: float = Field(default=0.86, ge=0.5, le=1.0)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    maintenance_job_history_limit: int = Field(default=100, ge=10, le=1000)
    log_dir: str = "log"
    log_level: str = "INFO"
    data_dir: str = "data"
    external_dir: str = "external/markdown"
    web: WebConfig = Field(default_factory=WebConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    kemo: KemoConfig = Field(default_factory=KemoConfig)
    models: ModelSelectionConfig = Field(default_factory=ModelSelectionConfig)
    vector_search: VectorSearchConfig = Field(default_factory=VectorSearchConfig)
    query_planning: QueryPlanningConfig = Field(default_factory=QueryPlanningConfig)
    portable_stores: PortableStoreConfig = Field(default_factory=PortableStoreConfig)

    hybrid_enhancement_factor: float = Field(default=1.2, ge=1.0, le=2.0)
    entity_extraction: EntityExtractionConfig = Field(
        default_factory=EntityExtractionConfig
    )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_api_sections(cls, value: Any) -> Any:
        """兼容旧三段 API 配置，但不把旧结构保留到配置模型中。"""

        if not isinstance(value, dict):
            return value
        migrated = _migrate_legacy_provider_config(value)
        if "storage" in migrated:
            # loader 会逐项回退 ValidationError；存储选择必须整体失败。
            try:
                migrated["storage"] = StorageConfig.model_validate(migrated["storage"])
            except ValidationError:
                raise ConfigLoadError("storage 配置无效，拒绝回退 SQLite") from None
        return migrated

    @model_serializer(mode="wrap")
    def serialize_settings(self, handler):
        result = handler(self)
        if self.storage == StorageConfig():
            result.pop("storage", None)
        return result

    @field_validator("summary_trigger_time")
    @classmethod
    def validate_summary_time(cls, value: str) -> str:
        try:
            hour_text, minute_text = value.split(":", maxsplit=1)
            hour = int(hour_text)
            minute = int(minute_text)
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("summary_trigger_time 必须为 HH:MM") from exc
        if len(value) != 5 or not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("summary_trigger_time 必须为有效的 HH:MM")
        return value

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        if value not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ValueError("log_level 必须为 DEBUG、INFO、WARNING 或 ERROR")
        return value

    @field_validator("chunking_mode")
    @classmethod
    def validate_chunking_mode(cls, value: str) -> str:
        if value not in {"fixed", "hierarchical", "llm", "semantic_hierarchical"}:
            raise ValueError(
                "chunking_mode 必须为 fixed、hierarchical、llm 或 semantic_hierarchical"
            )
        return value

    @field_validator("graph_build_mode")
    @classmethod
    def validate_graph_build_mode(cls, value: str) -> str:
        if value not in {"auto", "structured", "tools"}:
            raise ValueError("graph_build_mode 必须为 auto、structured 或 tools")
        return value

    @field_validator("graph_extract_granularity")
    @classmethod
    def validate_graph_extract_granularity(cls, value: str) -> str:
        normalized = value.strip().casefold()
        # Accept the descriptive names used by older deployment templates,
        # while serializing one stable canonical value for the Web/API config.
        normalized = {
            "fine": "small",
            "balanced": "medium",
            "coarse": "large",
        }.get(normalized, normalized)
        if normalized not in {"small", "medium", "large"}:
            raise ValueError(
                "graph_extract_granularity 必须为 small、medium 或 large"
                "（也接受 fine、balanced、coarse）"
            )
        return normalized

    def effective_graph_extract_chunk_size(self) -> int:
        """返回当前图谱抽取的有效分段字符上限。

        ``graph_extract_chunk_size`` 是用户可调的基准值；粒度档位只对该
        基准值施加稳定倍率，既保留旧配置的精细控制，又让网页端可以用
        ``small/medium/large`` 快速切换抽取密度。最终值始终落在协议允许的
        2,000~100,000 字符范围内。
        """

        factor = {"small": 0.5, "medium": 1.0, "large": 2.0}[
            self.graph_extract_granularity
        ]
        return max(2000, min(100000, round(self.graph_extract_chunk_size * factor)))

    def graph_extraction_signature(self) -> str:
        """返回会改变图谱抽取结果的配置指纹。"""

        payload = {
            "profile": GRAPH_EXTRACTION_PROFILE_VERSION,
            "graph_build_mode": self.graph_build_mode,
            "graph_extract_granularity": self.graph_extract_granularity,
            "graph_extract_chunk_size": self.graph_extract_chunk_size,
            "effective_chunk_size": self.effective_graph_extract_chunk_size(),
            "graph_tool_max_iterations": self.graph_tool_max_iterations,
            "llm_model": self.models.llm,
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def resolve_data_dir(self, project_root: Path = PROJECT_ROOT) -> Path:
        """解析数据目录；进程环境变量优先，相对路径以项目根目录为基准。"""

        return _resolve_runtime_path(
            os.getenv("KEMO_GRAPH_DATA_DIR", self.data_dir), project_root
        )

    def resolve_external_dir(self, project_root: Path = PROJECT_ROOT) -> Path:
        """解析 Markdown 文档目录；相对环境变量以项目根目录为基准。"""

        return _resolve_runtime_path(
            os.getenv("KEMO_GRAPH_EXTERNAL_DIR", self.external_dir), project_root
        )

    def resolve_log_dir(self, project_root: Path = PROJECT_ROOT) -> Path:
        """解析日志目录；相对路径以项目根目录为基准。"""

        return _resolve_runtime_path(self.log_dir, project_root)


def _migrate_legacy_provider_config(values: dict[str, Any]) -> dict[str, Any]:
    """将三套旧 Provider 配置折叠为统一网关和模型选择配置。"""

    migrated = deepcopy(values)
    raw_models = migrated.get("models")
    models = deepcopy(raw_models) if isinstance(raw_models, dict) else {}
    mappings = (
        ("llm_api", "model", "llm"),
        ("embedding_api", "model", "embedding"),
        ("embedding_api", "dimensions", "embedding_dimensions"),
        ("rerank_api", "model", "rerank"),
    )
    for section_name, old_key, new_key in mappings:
        section = migrated.get(section_name)
        if new_key not in models and isinstance(section, dict) and old_key in section:
            models[new_key] = section[old_key]
    if models:
        migrated["models"] = models
    return migrated


def _resolve_runtime_path(value: str, project_root: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = project_root / path
    return path.resolve()
