"""HTTP API for 选项 B 第三棒：常见零件模板库 + 工程规则知识库（只读）。

Mounted by ``ais.server.create_app`` under ``/api/v2`` (3 stated endpoints + 1 metadata detail):

  GET  /api/v2/templates
       列出全部模板元数据（参数表：名称/类型/单位/默认值/硬边界 min-max、跨参数约束、
       适用工艺标签、工程说明）；不建模、无副作用。
  GET  /api/v2/templates/{template_id}
       单个模板元数据 + 默认参数解析结果 + 解析几何预览（纯数学 bbox/体积，不建模）。
  GET  /api/v2/knowledge-base/rules?category=&severity=&q=
       工程规则知识库（34 条，26 条可机检）：支持按类别（或别名 fdm/cnc/sheet/assembly）、
       严重度（info/warn/critical）与关键词 q 筛选；非法筛选值返回 422 结构化错误。
  POST /api/v2/knowledge-base/check
       请求体::

           {
             "metrics": {"wall_thickness_mm": 0.6, "overhang_angle_deg": 30},
             "categories": ["fdm"],        # 可选：限定类别（含别名）
             "severities": ["warn"],       # 可选：限定严重度
             "rule_ids": ["fdm_min_wall_thickness"]  # 可选：限定规则 id
           }

       对给定参数/几何指标运行所选可机检规则，返回结构化结果（results + hits + summary）。
       空 metrics 或非法筛选返回 422 结构化错误；未知指标键不报错，列在 ignored_metric_keys。

错误信封统一为 ``{"ok": false, "error": {"code", "message", ...}}``。
模板 STEP/STL/GLB 导出不在此模块重复造格式：复用既有 ``ais.api_export`` /
``ais.templates.export_step_bytes`` 等能力。
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.engineering.knowledge_base import (
    KnowledgeBaseFilterError,
    check_metrics,
    knowledge_base_document,
)
from ais.templates import (
    EXPECTED_SOLID_COUNT,
    analytic_geometry,
    default_params,
    get_template,
    templates_document,
)

MODULE_NAME = "templates_and_knowledge_base"


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


class KnowledgeCheckIn(BaseModel):
    metrics: dict[str, Any] = Field(default_factory=dict)
    categories: list[str] | None = None
    severities: list[str] | None = None
    rule_ids: list[str] | None = None


def build_templates_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["templates-knowledge-base"])

    @api.get("/templates")
    def list_templates_endpoint() -> JSONResponse:
        return JSONResponse(status_code=200, content=templates_document())

    @api.get("/templates/{template_id}")
    def get_template_endpoint(template_id: str) -> JSONResponse:
        t = get_template(template_id)
        if t is None:
            return _error(404, "UNKNOWN_TEMPLATE", f"unknown template_id {template_id!r}; GET /api/v2/templates lists valid ids")
        resolved = default_params(t["id"])
        try:
            preview = analytic_geometry(t["id"], resolved)
        except Exception as exc:  # pragma: no cover - defaults are validated by tests
            return _error(500, "ANALYTIC_PREVIEW_FAILED", f"{type(exc).__name__}: {exc}")
        return JSONResponse(
            status_code=200,
            content={
                "ok": True,
                "module": MODULE_NAME,
                "template": t,
                "default_params": resolved,
                "expected_solid_count": EXPECTED_SOLID_COUNT[t["id"]],
                "analytic_default": {
                    "bbox_size_mm": preview["bbox_size_mm"],
                    "volume_mm3": preview["volume_mm3"],
                    "solid_count": preview["solid_count"],
                },
                "note": "解析预览为纯数学值，不含建模；真实建模型测量请走 ais.templates.build_template 或既有导出能力。",
            },
        )

    @api.get("/knowledge-base/rules")
    def list_rules_endpoint(category: str | None = None, severity: str | None = None, q: str | None = None) -> JSONResponse:
        try:
            doc = knowledge_base_document(category=category, severity=severity, q=q)
        except KnowledgeBaseFilterError as exc:
            return _error(422, "INVALID_FILTER", str(exc))
        return JSONResponse(status_code=200, content=doc)

    @api.post("/knowledge-base/check")
    def check_endpoint(payload: KnowledgeCheckIn) -> JSONResponse:
        if not payload.metrics:
            return _error(
                422,
                "MISSING_METRICS",
                "metrics 不能为空：至少提供一个指标（如 {\"wall_thickness_mm\": 0.6}）",
            )
        try:
            report = check_metrics(
                payload.metrics,
                categories=payload.categories,
                severities=payload.severities,
                rule_ids=payload.rule_ids,
            )
        except KnowledgeBaseFilterError as exc:
            return _error(422, "INVALID_FILTER", str(exc))
        return JSONResponse(status_code=200, content=report)

    return api


__all__ = ["KnowledgeCheckIn", "MODULE_NAME", "build_templates_router"]
