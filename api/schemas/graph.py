from __future__ import annotations
from typing import Literal
from pydantic import ConfigDict, Field

from api.schemas.common import StrictRequest


class FactStatusRequest(StrictRequest):
    status: Literal["current", "historical", "disputed", "invalid"]


class FactPeriod(StrictRequest):
    valid_from: str
    valid_until: str | None = None
    confidence: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False, strict=True)
    last_verified_at: str | None = None
    status: Literal["current", "historical", "disputed", "invalid"] = "current"
    supersedes: int | None = Field(default=None, gt=0, lt=2**63, strict=True)


class FactCreateRequest(FactPeriod):
    kind: Literal["node", "edge"]
    subject_id: str = Field(min_length=1)
    source_id: str = Field(min_length=1, max_length=200)


class NodeCreateRequest(StrictRequest):
    model_config = ConfigDict(str_strip_whitespace=True)

    keyword: str = Field(min_length=2, max_length=20)
    summary: str = Field(min_length=1, max_length=200_000)
    aliases: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    source_id: str = Field(default="manual", min_length=1, max_length=200)
    content_hash: str = Field(default="manual", min_length=1)
    temporal: FactPeriod | None = None


class RelationCreateRequest(StrictRequest):
    model_config = ConfigDict(str_strip_whitespace=True)

    source_node_id: str = Field(min_length=1)
    relation: str = Field(min_length=1, max_length=100)
    target_node_id: str = Field(min_length=1)
    evidence_weight: float = Field(ge=0, le=1, allow_inf_nan=False, strict=True)
    source_id: str = Field(default="manual", min_length=1, max_length=200)
    content_hash: str = Field(default="manual", min_length=1)
    temporal: FactPeriod | None = None


class NodeSummaryUpdateRequest(StrictRequest):
    summary: str = Field(max_length=200_000)
    expected_summary: str = Field(max_length=200_000)
