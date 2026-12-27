"""图谱整理工具定义与提示词；不初始化存储。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from core.graph.errors import GraphOrganizerError
from core.settings import PROJECT_ROOT

DEFAULT_ORGANIZER_PROMPT_PATH = PROJECT_ROOT / "config" / "graph_organizer.md"

ORGANIZER_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "get_entity",
        "description": "读取节点、来源证据以及正反向关系。合并前必须先读取两个节点。",
        "parameters": {
            "type": "object",
            "properties": {"node_id": {"type": "string", "minLength": 1}},
            "required": ["node_id"],
            "additionalProperties": False,
        },
        "strict": True,
        "permission": "read",
        "metadata": {"purpose": "graph_organization"},
        "extensions": {},
    },
    {
        "type": "function",
        "name": "merge_entities",
        "description": "把 merge_node_id 的全部事实、来源和关系合并到 keep_node_id。",
        "parameters": {
            "type": "object",
            "properties": {
                "keep_node_id": {"type": "string", "minLength": 1},
                "merge_node_id": {"type": "string", "minLength": 1},
                "keyword": {"type": ["string", "null"], "maxLength": 100},
                "summary": {"type": ["string", "null"], "maxLength": 10000},
            },
            "required": ["keep_node_id", "merge_node_id", "keyword", "summary"],
            "additionalProperties": False,
        },
        "strict": True,
        "permission": "write",
        "metadata": {"purpose": "graph_organization"},
        "extensions": {},
    },
    {
        "type": "function",
        "name": "keep_separate",
        "description": "确认两个候选节点语义不同，本轮不合并。",
        "parameters": {
            "type": "object",
            "properties": {
                "left_node_id": {"type": "string", "minLength": 1},
                "right_node_id": {"type": "string", "minLength": 1},
                "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
            },
            "required": ["left_node_id", "right_node_id", "reason"],
            "additionalProperties": False,
        },
        "strict": True,
        "permission": "write",
        "metadata": {"purpose": "graph_organization"},
        "extensions": {},
    },
    {
        "type": "function",
        "name": "finish",
        "description": "候选已检查完成，结束本轮图谱整理。",
        "parameters": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "maxLength": 2000},
            },
            "required": ["note"],
            "additionalProperties": False,
        },
        "strict": True,
        "permission": "write",
        "metadata": {"purpose": "graph_organization"},
        "extensions": {},
    },
]


def build_system_prompt(prompt_path: Path = DEFAULT_ORGANIZER_PROMPT_PATH) -> str:
    try:
        base = prompt_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise GraphOrganizerError(f"无法读取图谱整理提示词：{prompt_path}") from exc
    if not base:
        raise GraphOrganizerError("图谱整理提示词为空")
    return (
        f"{base}\n\n"
        "必须对候选的两个节点分别调用 get_entity 后才能 merge_entities 或 "
        "keep_separate。不要凭名称直接合并；处理结束必须调用 finish。"
    )
