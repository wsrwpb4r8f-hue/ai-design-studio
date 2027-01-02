"""HTTP API for D7 复杂曲面与高级工程分析（未挂载 router，``MOUNTED_IN_SERVER = False``）。

**本 router 暂不挂载进 ``ais/server.py``**（按 brief 不改 ``ais/server.py``）；
可用 ``create_advanced_d7_app()`` 或把 ``build_advanced_d7_router()`` include 进任意
FastAPI 应用测试 / 预览。前缀 ``/api/v2/advanced``：

  GET  /api/v2/advanced/capabilities
       曲面目录（loft / sweep / revolve / finned_heatsink / spline_extrude /
       fillet_transition / chamfer_transition + 4 基础体）、分析目录、实时 3D 求解器
       诚实探测（``fea_3d_performed=false`` 等恒为 False）。

  POST /api/v2/advanced/surfaces/build
       按 ``{"type": ..., "params": {...}}`` 真实 build123d/OCCT 建模并返回校验报告
       （``is_valid``、闭合水密、绕序/法向、体积、包围盒、自交检测）；``include_quality=true``
       时附离散曲率 / 壁厚采样 / 闭合一致性质量指标。

  POST /api/v2/advanced/surfaces/export?format=step|stl[&meta=1]
       导出真实闭合 STEP / STL（独立回读校验）；默认返回字节流 + ``Content-Disposition``
       + ``X-AIS-Advanced-*`` 响应头，``meta=1`` 返回 JSON 元数据。

  POST /api/v2/advanced/analysis/inertia
       质心与转动惯量张量（OCCT / 闭合网格 × 密度或材料库），主转动惯量 + 主轴。

  POST /api/v2/advanced/analysis/stability
       刚体静力学几何判据：质心投影 vs 支撑点凸包，倾覆裕度 mm、倾覆角。

  POST /api/v2/advanced/analysis/thermal
       一维稳态导热热阻（planar 平壁串联 / cylindrical 圆筒壁，``analytical_estimate=true``）。

  POST /api/v2/advanced/analysis/buckling
       欧拉细长柱临界屈曲载荷 ``Pcr = π²EI/(KL)²``（``analytical_estimate=true``）。

  POST /api/v2/advanced/analysis/overhang
       3D 打印悬垂 / 支撑风险：真实网格面法向面积统计（>45° / >60°）+ 支撑区域 + 6 轴摆放建议。

  POST /api/v2/advanced/fea | /cfd | /modal | /fatigue
       **诚实 503 ``SOLVER_UNAVAILABLE``**：本机无 3D 求解器（或管线未接入），绝不冒充结果。

统一信封：成功 ``{"ok": true, "module": "advanced_d7", ...}``；错误
``{"ok": false, "module": "advanced_d7", "error": {"code", "message", ...details}}``。
"""

from __future__ import annotations

import hashlib
import re
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, FastAPI, Query
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from ais.engineering import advanced_analysis as AA
from ais.engineering import advanced_surfaces as AS

MOUNTED_IN_SERVER = False
API_PREFIX = "/api/v2/advanced"
MODULE = "advanced_d7"
MAX_NAME_LEN = 120
MAX_STEM_LEN = 96
_STEM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,96}$")

_SURFACE_STATUS: dict[str, int] = {
    "INVALID_REQUEST": 400,
    "INVALID_SECTION": 422,
    "INVALID_PROFILE": 422,
    "DEGENERATE_PROFILE": 422,
    "DEGENERATE_SECTION": 422,
    "INVALID_PATH": 422,
    "INVALID_PARAMETER": 422,
    "INVALID_FILLET": 422,
    "INVALID_CHAMFER": 422,
    "INVALID_STEM": 422,
    "MISSING_PARAMETER": 422,
    "UNKNOWN_SURFACE_TYPE": 422,
    "SELF_INTERSECTION": 422,
    "INVALID_GEOMETRY": 422,
    "LOFT_FAILED": 422,
    "SWEEP_FAILED": 422,
    "REVOLVE_FAILED": 422,
    "FILLET_FAILED": 422,
    "CHAMFER_FAILED": 422,
    "SPLINE_EXTRUDE_FAILED": 422,
    "INVALID_INPUT": 422,
    "EMPTY_MESH": 422,
    "THICKNESS_SAMPLING_FAILED": 422,
    "UNSUPPORTED_FORMAT": 422,
    "EXPORT_FAILED": 500,
    "EXPORT_VERIFY_FAILED": 500,
}
_ANALYSIS_STATUS: dict[str, int] = {
    "INVALID_PARAMETER": 422,
    "INVALID_INPUT": 422,
    "INVALID_GEOMETRY": 422,
    "INVALID_LAYER": 422,
    "INVALID_SECTION": 422,
    "INVALID_MATERIAL": 422,
    "UNKNOWN_MATERIAL": 422,
    "UNKNOWN_ANALYSIS_KIND": 422,
    "DENSITY_REQUIRED": 422,
    "CONFLICTING_DENSITY": 422,
    "CONFLICTING_PARAMETERS": 422,
    "MISSING_PARAMETER": 422,
    "EMPTY_MESH": 422,
    "MESH_NOT_CLOSED": 422,
    "DEGENERATE_SUPPORT_POLYGON": 422,
}

_HONEST_KINDS = ("fea", "cfd", "modal", "fatigue")


def _ok(body: dict[str, Any]) -> dict[str, Any]:
    out = {"ok": True, "module": MODULE}
    out.update(body)
    return out


def _error_payload(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if details:
        for k, v in details.items():
            if k not in ("code", "message"):
                err[k] = v
    return {"ok": False, "module": MODULE, "error": err}


def _error_response(status_code: int, code: str, message: str, details: dict[str, Any] | None = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=_error_payload(code, message, details))


# --------------------------------------------------------------------------- #
# 请求模型
# --------------------------------------------------------------------------- #
class ShapeSpecIn(BaseModel):
    """Parametric surface spec: ``{"type": ..., "params": {...}, "name": ...}``."""

    type: str = Field(..., max_length=48)
    params: dict[str, Any] = Field(default_factory=dict)
    name: str | None = Field(default=None, max_length=MAX_NAME_LEN)


class SurfaceBuildIn(ShapeSpecIn):
    include_quality: bool = False
    quality_tolerance_mm: float | None = None
    quality_angular_tolerance_rad: float | None = None
    thickness_samples: int | None = None
    thickness_seed: int | None = None


class InertiaIn(BaseModel):
    shape: ShapeSpecIn
    density_g_cm3: float | None = None
    material_id: str | None = Field(default=None, max_length=80)
    source: str = Field(default="auto", max_length=16)
    mesh_tolerance_mm: float | None = None
    mesh_angular_tolerance_rad: float | None = None


class StabilityIn(BaseModel):
    shape: ShapeSpecIn | None = None
    centroid_mm: list[float] | None = None
    support_points: list[list[float]]
    gravity: list[float] | None = None
    tolerance_mm: float | None = None


class ThermalIn(BaseModel):
    mode: str = Field(default="planar", max_length=24)
    layers: list[dict[str, Any]] | None = None
    area_mm2: float | None = None
    delta_t_k: float | None = None
    convection_h_w_m2k: float | None = None
    r_inner_mm: float | None = None
    r_outer_mm: float | None = None
    length_mm: float | None = None
    conductivity_w_mk: float | None = None


class BucklingIn(BaseModel):
    youngs_modulus_mpa: float
    length_mm: float
    second_moment_mm4: float | None = None
    section: dict[str, Any] | None = None
    effective_length_factor: float | None = None
    end_condition: str | None = Field(default=None, max_length=32)
    axis: str = Field(default="weak", max_length=16)
    area_mm2: float | None = None
    yield_strength_mpa: float | None = None


class OverhangIn(BaseModel):
    shape: ShapeSpecIn
    build_direction: list[float] | None = None
    thresholds_deg: list[float] | None = None
    orientation_search: bool = True
    mesh_tolerance_mm: float | None = None
    mesh_angular_tolerance_rad: float | None = None
    support_region_min_area_mm2: float | None = None


# --------------------------------------------------------------------------- #
# 共用处理
# --------------------------------------------------------------------------- #
def _build_from_spec(spec: ShapeSpecIn, *, verify: bool = True) -> AS.SurfaceGeometry:
    data: dict[str, Any] = {"type": spec.type, "params": dict(spec.params)}
    if spec.name:
        data["name"] = spec.name
    return AS.build_surface(data, verify=verify)


def _handle_surface_error(exc: AS.SurfaceGeometryError) -> JSONResponse:
    status = _SURFACE_STATUS.get(exc.code, 422)
    return _error_response(status, exc.code, exc.message, exc.details)


def _handle_analysis_error(exc: AA.AnalysisInputError) -> JSONResponse:
    status = _ANALYSIS_STATUS.get(exc.code, 422)
    return _error_response(status, exc.code, exc.message, exc.details)


# --------------------------------------------------------------------------- #
# Router
# --------------------------------------------------------------------------- #
def build_advanced_d7_router() -> APIRouter:
    """Construct the D7 router (prefix ``/api/v2/advanced``, 12 routes)."""
    api = APIRouter(prefix="/api/v2", tags=["advanced-d7"])

    # ---- capabilities ----------------------------------------------------- #
    @api.get("/advanced/capabilities")
    def capabilities_endpoint() -> JSONResponse:
        surfaces = AS.surface_catalog()
        analyses = AA.analysis_catalog()
        body = _ok(
            {
                "schema_version": AS.SURFACE_SCHEMA_VERSION,
                "api_prefix": API_PREFIX,
                "mounted_in_server": MOUNTED_IN_SERVER,
                "routes": [
                    "GET /api/v2/advanced/capabilities",
                    "POST /api/v2/advanced/surfaces/build",
                    "POST /api/v2/advanced/surfaces/export",
                    "POST /api/v2/advanced/analysis/inertia",
                    "POST /api/v2/advanced/analysis/stability",
                    "POST /api/v2/advanced/analysis/thermal",
                    "POST /api/v2/advanced/analysis/buckling",
                    "POST /api/v2/advanced/analysis/overhang",
                    "POST /api/v2/advanced/fea",
                    "POST /api/v2/advanced/cfd",
                    "POST /api/v2/advanced/modal",
                    "POST /api/v2/advanced/fatigue",
                ],
                "surfaces": surfaces,
                "analyses": analyses,
                "honest_flags": {
                    "fea_3d_performed": False,
                    "cfd_performed": False,
                    "modal_performed": False,
                    "fatigue_performed": False,
                    "simulation_performed": False,
                },
                "honesty_note": AA.HONESTY_NOTE_3D,
            }
        )
        return JSONResponse(status_code=200, content=body)

    # ---- surfaces/build --------------------------------------------------- #
    @api.post("/advanced/surfaces/build")
    def surfaces_build_endpoint(payload: SurfaceBuildIn) -> JSONResponse:
        try:
            geom = _build_from_spec(payload, verify=True)
            validation = AS.validate_surface(geom, check_self_intersection=True)
            body: dict[str, Any] = {
                "surface": geom.basic_report(),
                "validation": validation,
            }
            if payload.include_quality:
                quality_kwargs: dict[str, Any] = {}
                if payload.quality_tolerance_mm is not None:
                    quality_kwargs["tolerance_mm"] = payload.quality_tolerance_mm
                if payload.quality_angular_tolerance_rad is not None:
                    quality_kwargs["angular_tolerance_rad"] = payload.quality_angular_tolerance_rad
                if payload.thickness_samples is not None:
                    quality_kwargs["thickness_samples"] = payload.thickness_samples
                if payload.thickness_seed is not None:
                    quality_kwargs["seed"] = payload.thickness_seed
                body["quality"] = AS.mesh_quality_metrics(geom, **quality_kwargs)
            return JSONResponse(status_code=200, content=_ok(body))
        except AS.SurfaceGeometryError as exc:
            return _handle_surface_error(exc)

    # ---- surfaces/export -------------------------------------------------- #
    @api.post("/advanced/surfaces/export")
    def surfaces_export_endpoint(
        payload: ShapeSpecIn, format: str = Query(default="step"), meta: bool = Query(default=False)
    ) -> Response:
        fmt = str(format).strip().lower()
        if fmt not in ("step", "stl"):
            return _error_response(
                422, "UNSUPPORTED_FORMAT", "format must be step | stl", {"format": fmt, "supported": ["step", "stl"]}
            )
        try:
            geom = _build_from_spec(payload, verify=True)
            stem = payload.name or geom.name or geom.surface_type
            if not _STEM_RE.match(stem):
                raise AS.SurfaceGeometryError(
                    "INVALID_STEM", "name/stem must match ^[A-Za-z0-9_.-]{1,96}$", stem=repr(stem)
                )
            with tempfile.TemporaryDirectory(prefix="ais-d7-export-") as tmp:
                bundle = AS.export_surface(geom, tmp, stem=stem, formats=(fmt,))
                info = bundle["files"][fmt]
                data = Path(info["path"]).read_bytes()
            media_type = "model/step" if fmt == "step" else "model/stl"
            filename = f"{stem}.{fmt}"
            if meta:
                verification = {k: v for k, v in info.items() if k != "path"}
                return JSONResponse(
                    status_code=200,
                    content=_ok(
                        {
                            "format": fmt,
                            "filename": filename,
                            "media_type": media_type,
                            "bytes": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                            "surface": geom.basic_report(),
                            "verification": verification,
                        }
                    ),
                )
            headers = {
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Content-Type-Options": "nosniff",
                "X-AIS-Advanced-Format": fmt,
                "X-AIS-Advanced-Bytes": str(len(data)),
                "X-AIS-Advanced-Sha256": hashlib.sha256(data).hexdigest(),
                "X-AIS-Advanced-Surface-Type": geom.surface_type,
                "X-AIS-Advanced-Volume-Mm3": f"{geom.volume_mm3:.6f}",
            }
            return Response(content=data, media_type=media_type, headers=headers)
        except AS.SurfaceGeometryError as exc:
            return _handle_surface_error(exc)

    # ---- analysis/inertia ------------------------------------------------ #
    @api.post("/advanced/analysis/inertia")
    def analysis_inertia_endpoint(payload: InertiaIn) -> JSONResponse:
        try:
            geom = _build_from_spec(payload.shape, verify=True)
            kwargs: dict[str, Any] = {"density_g_cm3": payload.density_g_cm3, "material_id": payload.material_id, "source": payload.source}
            if payload.mesh_tolerance_mm is not None:
                kwargs["mesh_tolerance_mm"] = payload.mesh_tolerance_mm
            if payload.mesh_angular_tolerance_rad is not None:
                kwargs["mesh_angular_tolerance_rad"] = payload.mesh_angular_tolerance_rad
            result = AA.compute_inertia(geom, **kwargs)
            return JSONResponse(status_code=200, content=_ok({"result": result}))
        except AS.SurfaceGeometryError as exc:
            return _handle_surface_error(exc)
        except AA.AnalysisInputError as exc:
            return _handle_analysis_error(exc)

    # ---- analysis/stability ---------------------------------------------- #
    @api.post("/advanced/analysis/stability")
    def analysis_stability_endpoint(payload: StabilityIn) -> JSONResponse:
        try:
            centroid: Any = payload.centroid_mm
            if payload.shape is not None:
                if centroid is not None:
                    raise AA.AnalysisInputError(
                        "CONFLICTING_PARAMETERS", "provide either shape or centroid_mm, not both"
                    )
                geom = _build_from_spec(payload.shape, verify=False)
                centroid = geom.centroid()
            if centroid is None:
                raise AA.AnalysisInputError("MISSING_PARAMETER", "provide shape or centroid_mm")
            result = AA.stability_analysis(
                centroid,
                payload.support_points,
                gravity=payload.gravity if payload.gravity is not None else (0.0, 0.0, -1.0),
                tolerance_mm=payload.tolerance_mm if payload.tolerance_mm is not None else 0.0,
            )
            return JSONResponse(status_code=200, content=_ok({"result": result}))
        except AS.SurfaceGeometryError as exc:
            return _handle_surface_error(exc)
        except AA.AnalysisInputError as exc:
            return _handle_analysis_error(exc)

    # ---- analysis/thermal ------------------------------------------------- #
    @api.post("/advanced/analysis/thermal")
    def analysis_thermal_endpoint(payload: ThermalIn) -> JSONResponse:
        try:
            mode = str(payload.mode).strip().lower()
            if mode == "planar":
                if payload.layers is None or payload.area_mm2 is None:
                    raise AA.AnalysisInputError("MISSING_PARAMETER", "planar mode requires layers and area_mm2")
                result = AA.thermal_resistance_planar(
                    payload.layers,
                    area_mm2=payload.area_mm2,
                    delta_t_k=payload.delta_t_k,
                    convection_h_w_m2k=payload.convection_h_w_m2k,
                )
            elif mode == "cylindrical":
                missing = [
                    name
                    for name, val in (
                        ("r_inner_mm", payload.r_inner_mm),
                        ("r_outer_mm", payload.r_outer_mm),
                        ("length_mm", payload.length_mm),
                        ("conductivity_w_mk", payload.conductivity_w_mk),
                    )
                    if val is None
                ]
                if missing:
                    raise AA.AnalysisInputError(
                        "MISSING_PARAMETER", "cylindrical mode requires r_inner_mm/r_outer_mm/length_mm/conductivity_w_mk", missing=missing
                    )
                result = AA.thermal_resistance_cylindrical(
                    r_inner_mm=payload.r_inner_mm,
                    r_outer_mm=payload.r_outer_mm,
                    length_mm=payload.length_mm,
                    conductivity_w_mk=payload.conductivity_w_mk,
                    delta_t_k=payload.delta_t_k,
                )
            else:
                raise AA.AnalysisInputError("INVALID_PARAMETER", "mode must be planar | cylindrical", mode=payload.mode)
            return JSONResponse(status_code=200, content=_ok({"result": result}))
        except AA.AnalysisInputError as exc:
            return _handle_analysis_error(exc)

    # ---- analysis/buckling ------------------------------------------------ #
    @api.post("/advanced/analysis/buckling")
    def analysis_buckling_endpoint(payload: BucklingIn) -> JSONResponse:
        try:
            result = AA.euler_buckling(
                youngs_modulus_mpa=payload.youngs_modulus_mpa,
                length_mm=payload.length_mm,
                second_moment_mm4=payload.second_moment_mm4,
                section=payload.section,
                effective_length_factor=payload.effective_length_factor,
                end_condition=payload.end_condition,
                axis=payload.axis,
                area_mm2=payload.area_mm2,
                yield_strength_mpa=payload.yield_strength_mpa,
            )
            return JSONResponse(status_code=200, content=_ok({"result": result}))
        except AA.AnalysisInputError as exc:
            return _handle_analysis_error(exc)

    # ---- analysis/overhang ------------------------------------------------ #
    @api.post("/advanced/analysis/overhang")
    def analysis_overhang_endpoint(payload: OverhangIn) -> JSONResponse:
        try:
            geom = _build_from_spec(payload.shape, verify=False)
            kwargs: dict[str, Any] = {"orientation_search": bool(payload.orientation_search)}
            if payload.build_direction is not None:
                kwargs["build_direction"] = payload.build_direction
            if payload.thresholds_deg is not None:
                kwargs["thresholds_deg"] = payload.thresholds_deg
            if payload.mesh_tolerance_mm is not None:
                kwargs["mesh_tolerance_mm"] = payload.mesh_tolerance_mm
            if payload.mesh_angular_tolerance_rad is not None:
                kwargs["mesh_angular_tolerance_rad"] = payload.mesh_angular_tolerance_rad
            if payload.support_region_min_area_mm2 is not None:
                kwargs["support_region_min_area_mm2"] = payload.support_region_min_area_mm2
            result = AA.overhang_analysis(geom, **kwargs)
            return JSONResponse(status_code=200, content=_ok({"result": result}))
        except AS.SurfaceGeometryError as exc:
            return _handle_surface_error(exc)
        except AA.AnalysisInputError as exc:
            return _handle_analysis_error(exc)

    # ---- honest 3D solver endpoints ---------------------------------------- #
    def _honest_3d(kind: str, payload: dict[str, Any] | None) -> JSONResponse:
        result = AA.request_3d_analysis(kind, request=payload)
        err = _error_payload(
            "SOLVER_UNAVAILABLE",
            f"{result['label']} is honestly unavailable: no 3D solver/pipeline executed; no fabricated results are returned",
            {
                "analysis": kind,
                "available": False,
                "status": "unavailable",
                "performed": False,
                "fea_3d_performed": False,
                "cfd_performed": False,
                "modal_performed": False,
                "fatigue_performed": False,
                "reasons": list(result["reasons"]),
                "solver_binary_detected": result["solver_binary_detected"],
                "detected": result["detected"],
                "execution_pipeline_connected": False,
                "honesty_note": result["honesty_note"],
            },
        )
        return JSONResponse(status_code=503, content=err)

    @api.post("/advanced/fea")
    def advanced_fea_endpoint(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        return _honest_3d("fea", payload)

    @api.post("/advanced/cfd")
    def advanced_cfd_endpoint(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        return _honest_3d("cfd", payload)

    @api.post("/advanced/modal")
    def advanced_modal_endpoint(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        return _honest_3d("modal", payload)

    @api.post("/advanced/fatigue")
    def advanced_fatigue_endpoint(payload: dict[str, Any] | None = Body(default=None)) -> JSONResponse:
        return _honest_3d("fatigue", payload)

    return api


def create_advanced_d7_app() -> FastAPI:
    """Standalone test / preview app containing only the D7 router (not mounted in ais/server.py)."""
    app = FastAPI(title="AI Design Studio - D7 advanced surfaces & analysis (unmounted router)", version="0.1.0")
    app.include_router(build_advanced_d7_router())
    return app


__all__ = [
    "API_PREFIX",
    "MODULE",
    "MOUNTED_IN_SERVER",
    "build_advanced_d7_router",
    "create_advanced_d7_app",
]
