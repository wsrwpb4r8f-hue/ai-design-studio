"""HTTP API for Phase 2 收口：多方案对比 + 透明打分 + 参数版本回退。

Mounted by ``ais.server.create_app`` under ``/api/v2/variants``:

  GET  /api/v2/variants/families                    已支持的方案族与结构方案清单
  POST /api/v2/variants/compare                     生成并真建 2–3 套结构不同方案，返回实测对比表 + 透明打分
  POST /api/v2/variants/compare-matrix              （B6 新增，向后兼容）同零件多方案深度对比：统一口径指标 + 诚实覆盖率 + 帕累托前沿 + Markdown 对比表
  POST /api/v2/variants/{workspace_id}/edit         改参生成新版本（自然语言 text 或结构化 edits；失败诚实返回且可回退）
  POST /api/v2/variants/{workspace_id}/rollback     回退到上一通过版本或指定通过版本
  GET  /api/v2/variants/{workspace_id}              查看完整版本历史（含失败版本与回退日志）

约定：
  * 每套方案是一个独立 ``workspace_id``（版本栈 v1 = 初始构建）。改参/回退都在该工作区上操作。
  * 改参失败（解析失败 / 参数校验失败 / 沙箱构建失败）返回 HTTP 422，body 里带
    ``error``、失败版本记录 ``new_version``（status=failed）与未变的 ``active_version``。
  * 回退只移动生效指针，所有历史版本与 STEP/STL 文件完整保留。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.api_engineering import _resolve_mating_parts
from ais.engineering.variant_workspace import VariantError, VariantManager
from ais.engineering.variants import list_families


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


class CompareIn(BaseModel):
    family: str = Field(default="mounting_plate", max_length=64)
    goal: str = Field(default="balanced", max_length=40)
    material_id: str | None = Field(default=None, max_length=80)
    process: str | None = Field(default=None, max_length=40)
    variants: list[str] | None = None
    params: dict[str, Any] | None = None
    include_advisor_report: bool = True


class CompareMatrixIn(BaseModel):
    """B6 深度对比请求：同一零件多方案、统一材料/工艺/quantity 口径。"""

    family: str = Field(default="mounting_plate", max_length=64)
    goal: str = Field(default="balanced", max_length=40)
    goals: list[str] | None = None
    material_id: str | None = Field(default=None, max_length=80)
    process: str | None = Field(default=None, max_length=40)
    variants: list[str] | None = None
    params: dict[str, Any] | None = None
    quantity: int = 1
    include_cost_estimate: bool = True
    load_case: dict[str, Any] | None = None
    mating_parts: list[dict[str, Any] | str] | None = None
    baseline_variant_id: str | None = Field(default=None, max_length=80)
    include_advisor_report: bool = False


class EditIn(BaseModel):
    text: str | None = Field(default=None, max_length=500)
    edits: dict[str, Any] | None = None
    edit_summary: str | None = Field(default=None, max_length=300)
    goal: str | None = Field(default=None, max_length=40)
    material_id: str | None = Field(default=None, max_length=80)
    process: str | None = Field(default=None, max_length=40)


class RollbackIn(BaseModel):
    version_id: str | None = Field(default=None, max_length=32)


def _get_manager(request: Request) -> VariantManager:
    mgr = getattr(request.app.state, "variant_manager", None)
    if isinstance(mgr, VariantManager):
        return mgr
    settings = getattr(request.app.state, "settings", None)
    base = getattr(settings, "data_dir", None) if settings is not None else None
    root = Path(base) / "variants" if base is not None else Path("data") / "variants"
    mgr = VariantManager(root, sandbox_config=getattr(request.app.state, "sandbox_config", None))
    request.app.state.variant_manager = mgr
    return mgr


def build_variants_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2/variants", tags=["multi-variant-compare"])

    @api.get("/families")
    def get_families() -> JSONResponse:
        fams = list_families()
        return JSONResponse(
            status_code=200,
            content={"ok": True, "schema_version": "1.0", "module": "variant_families", "count": len(fams), "families": fams},
        )

    @api.post("/compare")
    def compare_variants(payload: CompareIn, request: Request) -> JSONResponse:
        mgr = _get_manager(request)
        try:
            result = mgr.compare(
                family=payload.family,
                goal=payload.goal,
                material_id=payload.material_id,
                process=payload.process,
                variants=payload.variants,
                params=payload.params,
                include_advisor_report=bool(payload.include_advisor_report),
            )
        except VariantError as exc:
            return _error(exc.status_code, exc.code, exc.message, **exc.extra)
        except ValueError as exc:
            return _error(422, "INVALID_REQUEST", str(exc))
        if not result.get("ok"):
            body = dict(result)
            body["error"] = {
                "code": "VARIANT_BUILD_FAILED",
                "message": f"部分或全部方案构建/校验失败：{result.get('failed_variants')}（诚实返回，不伪造结果）",
                "failed_variants": result.get("failed_variants"),
            }
            return JSONResponse(status_code=422, content=body)
        return JSONResponse(status_code=200, content=result)

    @api.post("/compare-matrix")
    def compare_matrix(payload: CompareMatrixIn, request: Request) -> JSONResponse:
        mgr = _get_manager(request)
        if isinstance(payload.quantity, bool) or payload.quantity is None or payload.quantity < 1:
            return _error(422, "INVALID_QUANTITY", f"quantity 必须是整数且 ≥ 1，收到 {payload.quantity!r}；不同 quantity 不得混排对比")
        mating_parts, mtg_err = _resolve_mating_parts(request, payload.mating_parts)
        if mtg_err is not None:
            return mtg_err
        common_kwargs: dict[str, Any] = {
            "family": payload.family,
            "material_id": payload.material_id,
            "process": payload.process,
            "variants": payload.variants,
            "params": payload.params,
            "quantity": int(payload.quantity),
            "include_cost_estimate": bool(payload.include_cost_estimate),
            "load_case": payload.load_case,
            "mating_parts": mating_parts,
            "baseline_variant_id": payload.baseline_variant_id,
            "include_advisor_report": bool(payload.include_advisor_report),
        }
        try:
            if payload.goals is not None:
                result = mgr.compare_deep_profiles(goals=payload.goals, **common_kwargs)
            else:
                result = mgr.compare_deep(goal=payload.goal, **common_kwargs)
        except VariantError as exc:
            return _error(exc.status_code, exc.code, exc.message, **exc.extra)
        except ValueError as exc:
            return _error(422, "INVALID_REQUEST", str(exc))
        if not result.get("ok"):
            body = dict(result)
            body["error"] = {
                "code": "VARIANT_BUILD_FAILED",
                "message": f"部分或全部方案构建/校验失败：{result.get('failed_variants')}（诚实返回，不伪造结果）",
                "failed_variants": result.get("failed_variants"),
            }
            return JSONResponse(status_code=422, content=body)
        return JSONResponse(status_code=200, content=result)

    @api.post("/{workspace_id}/edit")
    def edit_variant(workspace_id: str, payload: EditIn, request: Request) -> JSONResponse:
        mgr = _get_manager(request)
        ws = mgr.get_workspace(workspace_id)
        if ws is None:
            return _error(404, "WORKSPACE_NOT_FOUND", f"workspace {workspace_id!r} not found")
        try:
            res = ws.edit(
                text=payload.text,
                edits=payload.edits,
                edit_summary=payload.edit_summary,
                goal=payload.goal,
                material_id=payload.material_id,
                process=payload.process,
            )
        except VariantError as exc:
            return _error(exc.status_code, exc.code, exc.message, **exc.extra)
        except ValueError as exc:
            return _error(422, "INVALID_REQUEST", str(exc))
        return JSONResponse(status_code=200 if res.get("ok") else 422, content=res)

    @api.post("/{workspace_id}/rollback")
    def rollback_variant(workspace_id: str, request: Request, payload: RollbackIn | None = None) -> JSONResponse:
        mgr = _get_manager(request)
        ws = mgr.get_workspace(workspace_id)
        if ws is None:
            return _error(404, "WORKSPACE_NOT_FOUND", f"workspace {workspace_id!r} not found")
        try:
            res = ws.rollback(version_id=payload.version_id if payload is not None else None)
        except VariantError as exc:
            return _error(exc.status_code, exc.code, exc.message, **exc.extra)
        return JSONResponse(status_code=200, content=res)

    @api.get("/{workspace_id}")
    def get_variant_workspace(workspace_id: str, request: Request) -> JSONResponse:
        mgr = _get_manager(request)
        ws = mgr.get_workspace(workspace_id)
        if ws is None:
            return _error(404, "WORKSPACE_NOT_FOUND", f"workspace {workspace_id!r} not found")
        return JSONResponse(status_code=200, content=ws.history())

    return api


__all__ = ["CompareIn", "CompareMatrixIn", "EditIn", "RollbackIn", "build_variants_router"]
