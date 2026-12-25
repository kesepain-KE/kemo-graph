"""Explicit read-only routes; the legacy store_root API is not mounted here."""
from __future__ import annotations

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import AwareDatetime, Field, StrictBool, field_validator, model_validator

from api.errors import error_payload, success_response
from api.routes.dependencies import Context
from api.routes.store_catalog import DEFAULT, bind_view, catalog, require_local
from api.schemas.common import StrictRequest
from core.documents import build, library
from core.documents.errors import DocumentNotFoundError
from core.graph import GraphNodeNotFoundError, GraphRevisionChangedError
from core.maintenance.jobs import JobNotFoundError, read_job, read_jobs
from core.service import KnowledgeBaseNotInitializedError, KnowledgeBaseProcessingError, KnowledgeBaseService
from core.service.views import evidence, processed_tree, relative_name


class ViewRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def safe_view(request: Request):
            try:
                if {"store_id", "store_root"} & request.query_params.keys():
                    raise ValueError
                response = await handler(request)
                response.headers["Cache-Control"] = "no-store"
                return response
            except PermissionError:
                error = 403, "STORE_ACCESS_DENIED", "不允许访问该知识库"
            except GraphRevisionChangedError:
                error = 409, "GRAPH_CHANGED", "图谱版本已变化，请重新读取"
            except KnowledgeBaseProcessingError:
                error = 409, "PROCESSING", "知识库记录处理中"
            except KnowledgeBaseNotInitializedError:
                error = 503, "NOT_INITIALIZED", "知识库尚未初始化"
            except (FileNotFoundError, DocumentNotFoundError, GraphNodeNotFoundError, JobNotFoundError):
                error = 404, "NOT_FOUND", "知识库或所选记录不存在或不可用"
            except (RequestValidationError, ValueError):
                error = 422, "INVALID_PARAM", "请检查参数、库内路径或时间范围"
            except Exception as exc:
                logging.getLogger(__name__).warning("只读视图读取失败: %s", type(exc).__name__)
                error = 503, "STORE_UNAVAILABLE", "知识库暂时不可读，请检查存储状态"
            status, code, message = error
            return JSONResponse(error_payload(code, message), status_code=status,
                                headers={"Cache-Control": "no-store"})

        return safe_view


router = APIRouter(route_class=ViewRoute, dependencies=[Depends(require_local)])
View = Annotated[KnowledgeBaseService, Depends(bind_view)]
Revision = Annotated[str | None, Query(min_length=64, max_length=64)]


def response(store_id: str, result) -> dict:
    return success_response({"store_id": store_id, "result": result})


@router.get("/stores")
def stores(context: Context):
    registered, warnings = catalog(context)
    items = [DEFAULT]
    for key, (manifest, _) in registered.items():
        items.append(dict(store_id=key, kind="portable", display_name=manifest.display_name,
                          scope=manifest.scope, available=True, read_only=True))
    return success_response({"stores": items, "warnings": warnings})


@router.get("/views/{store_id}/library")
def get_library(store_id: str, service: View, view: Literal["originals", "processed"] = "originals",
                directory: str = "", search: str = ""):
    if directory:
        relative_name(directory)
    data = (library.list_library(service, directory, search) if view == "originals"
            else processed_tree(service.paths, directory, search))
    return response(store_id, {"view": view, **data})


def _source(item: dict):
    relative_name(item["relative_path"])
    for key in ("original_path", "processed_path", "source_uri", "source_metadata", "source_revision", "source_type"):
        item.pop(key, None)
    if item.get("source_path"):
        relative_name(item["source_path"])


@router.get("/views/{store_id}/documents")
def documents(store_id: str, service: View, page: int = Query(1, ge=1),
              page_size: int = Query(20, ge=1, le=100), status: str | None = None,
              directory: str | None = None, search: str | None = None, graph_status: str | None = None,
              rag_status: str | None = None, include_summary: bool = False):
    if directory:
        relative_name(directory)
    data = service.list_documents(status=status, page=page, page_size=page_size, directory=directory,
                                  search=search, graph_status=graph_status, rag_status=rag_status,
                                  include_summary=include_summary)
    for item in data["documents"]:
        _source(item)
        for pipeline in item["builds"].values():
            for step in pipeline["steps"]:
                if step.get("error"):
                    step["error"] = "构建未完成，请在维护端检查"
    return response(store_id, data)


@router.get("/views/{store_id}/documents/{source_id}/processed")
def processed(store_id: str, source_id: str, service: View):
    data = build.read_processed(service, source_id)
    _source(data)
    return response(store_id, data)


@router.get("/views/{store_id}/status")
def status(store_id: str, service: View):
    return response(store_id, service.status())


def _job(job: dict):
    job["result"] = None
    job["detail"] = {
        "queued": "已排队", "running": "记录运行中", "completed": "已完成",
        "failed": "执行失败", "interrupted": "服务重启，任务已中断",
    }[job["status"]]
    job["error"] = job["detail"] if job["error"] else None
    return job


@router.get("/views/{store_id}/jobs")
def jobs(store_id: str, service: View, limit: int = Query(30, ge=1, le=1000),
         status: Literal["queued", "running", "completed", "failed", "interrupted"] | None = None):
    records = read_jobs(service.paths, limit, status) if service.paths.sources_db.is_file() else []
    return response(store_id, {"jobs": [_job(row) for row in records]})


@router.get("/views/{store_id}/jobs/{job_id}")
def job(store_id: str, job_id: str, service: View):
    if not service.paths.sources_db.is_file():
        raise JobNotFoundError
    return response(store_id, _job(read_job(service.paths, job_id)))


@router.get("/views/{store_id}/graph/visualization/meta")
def meta(store_id: str, service: View):
    return response(store_id, service.get_graph_visualization_meta())


@router.get("/views/{store_id}/graph/visualization/nodes")
def nodes(store_id: str, service: View, page: int = 1, page_size: int = 1000,
          expected_revision: Revision = None):
    return response(store_id, service.list_graph_visualization_nodes(
        page=page, page_size=page_size, expected_revision=expected_revision))


@router.get("/views/{store_id}/graph/visualization/edges")
def edges(store_id: str, service: View, page: int = 1, page_size: int = 2000,
          expected_revision: Revision = None):
    return response(store_id, service.list_graph_visualization_edges(
        page=page, page_size=page_size, expected_revision=expected_revision))


@router.get("/views/{store_id}/graph/neighborhood/{node_id}")
def neighborhood(store_id: str, node_id: str, service: View, depth: int = 2,
                 direction: Literal["forward", "backward", "both"] = "both",
                 limit: int = 2000, edge_limit: int = 10000, expected_revision: Revision = None):
    return response(store_id, service.get_graph_neighborhood(
        node_id, depth=depth, direction=direction, limit=limit, edge_limit=edge_limit,
        expected_revision=expected_revision))


@router.get("/views/{store_id}/nodes/{node_id}")
def node(store_id: str, node_id: str, service: View):
    data = service.get_node(node_id)
    for source in data["sources"]:
        source.pop("original_path", None)
        for key in ("source_path", "relative_path"):
            if source.get(key):
                relative_name(source[key])
    return response(store_id, data)


@router.get("/views/{store_id}/graph/search")
def search(store_id: str, service: View, query: str = Query(min_length=1, max_length=1000),
           limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return response(store_id, service.graph.search_nodes(query, limit=limit, offset=offset))


class EvidenceRequest(StrictRequest):
    query: str = Field(min_length=1, max_length=128, pattern=r"\S")
    mode: Literal["literal"] = "literal"
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    include_unknown: StrictBool = True
    limit: int = Field(10, strict=True, ge=1, le=50)

    @field_validator("since", "until", mode="before")
    @classmethod
    def iso_time(cls, value):
        if value is not None and (not isinstance(value, str) or "T" not in value):
            raise ValueError("需要带时区的 ISO 时间")
        return value

    @model_validator(mode="after")
    def ordered(self):
        if self.since and self.until and self.since >= self.until:
            raise ValueError("时间范围无效")
        return self


@router.post("/views/{store_id}/evidence")
def find_evidence(store_id: str, service: View, payload: EvidenceRequest):
    return response(store_id, evidence(service.paths, **payload.model_dump(exclude={"mode"})))
