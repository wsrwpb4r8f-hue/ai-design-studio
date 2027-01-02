"""HTTP API for D3 导出补齐：PNG / JPG / SVG / PDF 真导出 + MP4 诚实状态 + 原生工程文件。

**本 router 暂未挂载进 ``ais/server.py``**（``MOUNTED_IN_SERVER = False``；按 brief 不改
``ais/server.py``）；可用 ``create_export_d3_app()`` 或把 ``build_export_d3_router()``
include 进任意 FastAPI 应用测试 / 预览。前缀 ``/api/v2/export-d3``，11 条路由：

  GET  /api/v2/export-d3/capabilities
       如实列出 10 种格式（svg / png / jpg / pdf / mp4 / scad / fcstd / fcmacro / blend /
       blender_py）的 ``available`` / ``kind``（binary | source_script）/ ``reason`` /
       ``verified_in_env`` / ``cli_verified`` 与实时环境探测结果。
  POST /api/v2/export-d3/svg       真实 STEP B-rep → 二维工程图 SVG（复用受保护 drawing_svg）
  POST /api/v2/export-d3/png       真实几何 → 软件光栅 → 无损 PNG
  POST /api/v2/export-d3/jpg       真实几何 → 软件光栅 → JPEG（写明 quality 与有损说明）
  POST /api/v2/export-d3/pdf       reportlab A4 横向 PDF（嵌入真实 PNG 光栅 + 可提取文本）
  POST /api/v2/export-d3/mp4       **诚实 503** ``MP4_PIPELINE_UNAVAILABLE``（绝不产占位视频）
  POST /api/v2/export-d3/scad      OpenSCAD 参数化 ``.scad`` 源码（词法白名单校验）
  POST /api/v2/export-d3/fcstd     **诚实 503** ``FREECAD_UNAVAILABLE``（本机无 FreeCAD）
  POST /api/v2/export-d3/fcmacro   FreeCAD 参数化 ``.FCMacro`` 源码（ast.parse）
  POST /api/v2/export-d3/blend     **诚实 503** ``BLENDER_UNAVAILABLE``（本机无 Blender）
  POST /api/v2/export-d3/blender-py Blender 工程包 zip（render_scene.py 过 ast.parse + manifest）

几何来源（svg / png / jpg / pdf / blender-py，四选一）::

    {"step_path": "/abs/path/part.step"}      # 必须在允许根目录白名单内（复用 api_export）
    {"stl_path": "/abs/path/part.stl"}        # svg 只接受 STEP；其余接受 STEP/STL
    {"project_id": "prj_xxx", "version": 1}   # 已建版本产物
    {"fixture": "P01"}                        # 受控夹具 P01..P10（沙箱真建 STEP）

原生脚本来源（scad / fcmacro）::

    {"shape": "mounting_plate", "params": {"plate_length": 100, ...}}
    # shape ∈ box / cylinder / mounting_plate；参数经 C5 严格数值白名单（拒注入/越界）

响应：默认 200 字节流 + ``Content-Disposition: attachment`` + ``X-AIS-Export-*`` 响应头；
``?meta=1`` 返回 200 JSON 元数据（不返回字节）。错误信封与 ``ais/api_export.py`` 一致：
``{"ok": false, "error": {"code", "message", ...}}``，消息不回显完整本机路径。
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import shutil
from pathlib import Path
from typing import Any

from fastapi import APIRouter, FastAPI, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.api_export import (
    MAX_PATH_LEN,
    STEP_SUFFIXES,
    STL_SUFFIXES,
    _STATUS_BY_CODE,
    _error,
)
from ais.api_export_formats import ExportFormatIn, _resolve_source
from ais.export.geometry_io import ExportFormatError
from ais.export.glb import GlbExportError
from ais.export.media_and_native import (
    D3_ENDPOINTS,
    D3_EXTENSIONS,
    D3_EXPORT_ORDER,
    D3_GENERATOR,
    D3_KINDS,
    D3_MEDIA_TYPES,
    D3ExportError,
    D3ExportResult,
    DEFAULT_AZIMUTH_DEG,
    DEFAULT_ELEVATION_DEG,
    DEFAULT_HEIGHT,
    DEFAULT_JPEG_QUALITY,
    DEFAULT_SUPERSAMPLE,
    DEFAULT_WIDTH,
    JPEG_QUALITY_MAX,
    JPEG_QUALITY_MIN,
    MODULE_NAME,
    PDF_DEFAULT_HEIGHT,
    PDF_DEFAULT_WIDTH,
    export_blender_py_bundle,
    export_fcmacro,
    export_jpg_from_source,
    export_pdf_from_source,
    export_png_from_source,
    export_scad,
    export_svg_from_step,
    probe_blend,
    probe_capabilities,
    probe_fcstd,
    probe_mp4,
)

MOUNTED_IN_SERVER = False
API_PREFIX = "/api/v2/export-d3"
MAX_NAME_LEN = 120

STATUS_EXTRA: dict[str, int] = {
    "INVALID_PARAMS": 422,
    "MISSING_NATIVE_INPUT": 422,
    "MEDIA_BACKEND_UNAVAILABLE": 503,
    "PDF_BACKEND_UNAVAILABLE": 503,
    "MP4_PIPELINE_UNAVAILABLE": 503,
    "BLENDER_UNAVAILABLE": 503,
    "FREECAD_UNAVAILABLE": 503,
    "EXPORT_FAILED": 500,
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_ROUTE_BY_FORMAT: dict[str, str] = {
    fmt: ("blender-py" if fmt == "blender_py" else fmt) for fmt in D3_EXPORT_ORDER
}


def _status_for(code: str) -> int:
    if code in STATUS_EXTRA:
        return STATUS_EXTRA[code]
    return _STATUS_BY_CODE.get(code, 500)


class ExportD3In(BaseModel):
    """D3 导出请求体（几何来源字段与原生脚本字段互斥）。"""

    # ---- 几何来源（四选一） ----
    step_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    stl_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    fixture: str | None = Field(default=None, max_length=32)

    # ---- svg ----
    part_name: str | None = Field(default=None, max_length=MAX_NAME_LEN)
    material: str | None = Field(default=None, max_length=80)
    material_id: str | None = Field(default=None, max_length=80)
    scale: float | str | None = None
    drawing_number: str | None = Field(default=None, max_length=64)
    projection: str | None = Field(default=None, max_length=16)
    include_iso: bool = True
    date: str | None = Field(default=None, max_length=10)
    page: str | None = Field(default=None, max_length=16)

    # ---- png / jpg / pdf ----
    width: int | None = None
    height: int | None = None
    azimuth_deg: float | None = None
    elevation_deg: float | None = None
    background: str | None = Field(default=None, max_length=16)
    material_color: str | None = Field(default=None, max_length=16)
    supersample: int | None = None
    jpeg_quality: int | None = None
    linear_tolerance_mm: float | None = None
    angular_tolerance_rad: float | None = None

    # ---- scad / fcmacro ----
    shape: str | None = Field(default=None, max_length=32)
    params: dict[str, Any] | None = None

    # ---- blender-py ----
    blender_material: str | None = Field(default=None, max_length=80)
    mode: str | None = Field(default=None, max_length=16)
    resolution_x: int | None = None
    resolution_y: int | None = None
    samples: int | None = None


def _has_geometry_source(p: ExportD3In) -> bool:
    return any(x is not None for x in (p.step_path, p.stl_path, p.project_id, p.version, p.fixture))


def _validate_parameters(p: ExportD3In, fmt: str) -> None:
    """参数归属校验（错用字段 → 422 INVALID_PARAMETER，绝不静默忽略）。"""
    if p.date is not None:
        if not _DATE_RE.match(p.date):
            raise D3ExportError("INVALID_PARAMETER", "date must be YYYY-MM-DD")
        try:
            _dt.date.fromisoformat(p.date)
        except ValueError:
            raise D3ExportError("INVALID_PARAMETER", "date is not a valid calendar date") from None
    if p.scale is not None and not isinstance(p.scale, (int, float)) and p.scale != "auto":
        raise D3ExportError("INVALID_PARAMETER", "scale must be 'auto' or a positive number")
    if p.supersample is not None and p.supersample not in (1, 2):
        raise D3ExportError("INVALID_PARAMETER", "supersample must be 1 or 2")
    if p.jpeg_quality is not None:
        if fmt != "jpg":
            raise D3ExportError("INVALID_PARAMETER", "jpeg_quality applies to jpg export only")
        if isinstance(p.jpeg_quality, bool) or p.jpeg_quality < JPEG_QUALITY_MIN or p.jpeg_quality > JPEG_QUALITY_MAX:
            raise D3ExportError(
                "INVALID_PARAMETER", f"jpeg_quality must be within [{JPEG_QUALITY_MIN}, {JPEG_QUALITY_MAX}]"
            )
    svg_only = ("projection", "include_iso", "scale", "drawing_number", "material", "material_id")
    for field in svg_only:
        val = getattr(p, field)
        is_default = (field == "include_iso" and val is True and fmt != "svg")
        if fmt != "svg" and val is not None and not is_default:
            raise D3ExportError("INVALID_PARAMETER", f"{field} applies to svg export only")
    if fmt != "pdf" and p.page is not None:
        raise D3ExportError("INVALID_PARAMETER", "page applies to svg export only")
    if fmt == "pdf" and p.page not in (None, "A4"):
        raise D3ExportError("INVALID_PARAMETER", "pdf export supports page 'A4' only")
    if p.date is not None and fmt not in ("svg", "pdf"):
        raise D3ExportError("INVALID_PARAMETER", "date applies to svg/pdf export only")
    if fmt not in ("png", "jpg", "pdf") and p.material_color is not None:
        raise D3ExportError("INVALID_PARAMETER", "material_color applies to png/jpg/pdf export only")
    if fmt not in ("png", "jpg", "pdf") and p.background is not None:
        raise D3ExportError("INVALID_PARAMETER", "background applies to png/jpg/pdf export only")
    if fmt not in ("png", "jpg", "pdf") and (
        p.width is not None or p.height is not None or p.azimuth_deg is not None or p.elevation_deg is not None
    ):
        raise D3ExportError("INVALID_PARAMETER", "width/height/azimuth_deg/elevation_deg apply to png/jpg/pdf export only")
    if fmt not in ("png", "jpg", "pdf") and p.supersample is not None:
        raise D3ExportError("INVALID_PARAMETER", "supersample applies to png/jpg/pdf export only")
    if fmt == "svg" and (p.linear_tolerance_mm is not None or p.angular_tolerance_rad is not None):
        raise D3ExportError("INVALID_PARAMETER", "linear_tolerance_mm / angular_tolerance_rad do not apply to svg export")
    if fmt not in ("svg", "png", "jpg", "pdf", "blender_py") and (p.step_path or p.stl_path or p.project_id or p.fixture):
        raise D3ExportError("INVALID_REQUEST", f"{fmt} export does not take a geometry source; provide shape + params")
    if fmt in ("scad", "fcmacro") and _has_geometry_source(p):
        raise D3ExportError("INVALID_REQUEST", f"{fmt} export does not take a geometry source; provide shape + params")
    if fmt not in ("scad", "fcmacro") and (p.shape is not None or p.params is not None):
        raise D3ExportError("INVALID_REQUEST", "shape / params apply to scad / fcmacro export only")
    if fmt != "blender_py" and (
        p.blender_material is not None or p.mode is not None or p.resolution_x is not None or p.resolution_y is not None or p.samples is not None
    ):
        raise D3ExportError("INVALID_PARAMETER", "blender settings apply to blender-py export only")


def _resolve_geometry(p: ExportD3In, request: Request, fmt: str) -> tuple[Path, str, str, Path | None]:
    """复用 C2 ``_resolve_source``（白名单路径 / 符号链接 / 夹具沙箱真建）。"""
    src = ExportFormatIn(
        step_path=p.step_path,
        stl_path=p.stl_path,
        project_id=p.project_id,
        version=p.version,
        fixture=p.fixture,
        linear_tolerance_mm=p.linear_tolerance_mm,
        angular_tolerance_rad=p.angular_tolerance_rad,
    )
    try:
        path, kind, stem, cleanup_dir = _resolve_source(src, request, fmt)
    except GlbExportError as exc:
        raise D3ExportError(exc.code, exc.message, **exc.details) from None
    except ExportFormatError as exc:  # pragma: no cover - ExportFormatError subclasses GlbExportError
        raise D3ExportError(exc.code, exc.message, **exc.details) from None
    if fmt == "svg" and kind != "step":
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
        raise D3ExportError("UNSUPPORTED_FORMAT", "svg engineering drawing requires a STEP B-rep source (.step/.stp)")
    return path, kind, stem, cleanup_dir


def _run_export(fmt: str, p: ExportD3In, request: Request) -> D3ExportResult:
    """执行单格式导出（mp4 / fcstd / blend 不在此，路由直接 503）。"""
    _validate_parameters(p, fmt)
    if fmt in ("scad", "fcmacro"):
        if p.shape is None:
            raise D3ExportError("MISSING_NATIVE_INPUT", f"{fmt} export requires shape (box | cylinder | mounting_plate)")
        if fmt == "scad":
            return export_scad(p.shape, p.params, part_name=p.part_name)
        return export_fcmacro(p.shape, p.params, part_name=p.part_name)

    path, kind, stem, cleanup_dir = _resolve_geometry(p, request, fmt)
    try:
        width = p.width if p.width is not None else (PDF_DEFAULT_WIDTH if fmt == "pdf" else DEFAULT_WIDTH)
        height = p.height if p.height is not None else (PDF_DEFAULT_HEIGHT if fmt == "pdf" else DEFAULT_HEIGHT)
        az = p.azimuth_deg if p.azimuth_deg is not None else DEFAULT_AZIMUTH_DEG
        el = p.elevation_deg if p.elevation_deg is not None else DEFAULT_ELEVATION_DEG
        ss = p.supersample if p.supersample is not None else DEFAULT_SUPERSAMPLE
        if fmt == "svg":
            return export_svg_from_step(
                path,
                part_name=p.part_name,
                material=p.material,
                material_id=p.material_id,
                scale=p.scale if p.scale is not None else "auto",
                drawing_number=p.drawing_number,
                projection=p.projection if p.projection is not None else "third",
                include_iso=bool(p.include_iso),
                date=p.date,
                page=p.page if p.page is not None else "A3",
                stem=stem,
            )
        if fmt == "png":
            return export_png_from_source(
                path,
                width=width,
                height=height,
                azimuth_deg=az,
                elevation_deg=el,
                background=p.background,
                material_color=p.material_color,
                linear_tolerance_mm=p.linear_tolerance_mm,
                angular_tolerance_rad=p.angular_tolerance_rad,
                supersample=ss,
                stem=stem,
            )
        if fmt == "jpg":
            return export_jpg_from_source(
                path,
                width=width,
                height=height,
                quality=p.jpeg_quality if p.jpeg_quality is not None else DEFAULT_JPEG_QUALITY,
                azimuth_deg=az,
                elevation_deg=el,
                background=p.background,
                material_color=p.material_color,
                linear_tolerance_mm=p.linear_tolerance_mm,
                angular_tolerance_rad=p.angular_tolerance_rad,
                supersample=ss,
                stem=stem,
            )
        if fmt == "pdf":
            return export_pdf_from_source(
                path,
                part_name=p.part_name,
                page=p.page if p.page is not None else "A4",
                width=width,
                height=height,
                azimuth_deg=az,
                elevation_deg=el,
                background=p.background,
                material_color=p.material_color,
                linear_tolerance_mm=p.linear_tolerance_mm,
                angular_tolerance_rad=p.angular_tolerance_rad,
                supersample=ss,
                stem=stem,
                date_text=p.date,
            )
        if fmt == "blender_py":
            return export_blender_py_bundle(
                path,
                material=p.blender_material if p.blender_material is not None else "aluminum_6061",
                mode=p.mode if p.mode is not None else "preview",
                resolution_x=p.resolution_x if p.resolution_x is not None else 1280,
                resolution_y=p.resolution_y if p.resolution_y is not None else 720,
                samples=p.samples if p.samples is not None else 32,
                linear_tolerance_mm=p.linear_tolerance_mm,
                angular_tolerance_rad=p.angular_tolerance_rad,
                stem=stem,
            )
    finally:
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
    raise D3ExportError("FORMAT_UNAVAILABLE", f"unsupported export format {fmt!r}")  # pragma: no cover


def _export_headers(result: D3ExportResult) -> dict[str, str]:
    headers = result.headers()
    headers["Content-Disposition"] = f'attachment; filename="{result.filename}"'
    headers["X-Content-Type-Options"] = "nosniff"
    return headers


def _meta_body(result: D3ExportResult) -> dict[str, Any]:
    body = dict(result.metadata)
    body["ok"] = True
    body["format"] = result.fmt
    body["download"] = {
        "filename": result.filename,
        "media_type": result.media_type,
        "bytes": len(result.data),
        "sha256": result.headers()["X-AIS-Export-Sha256"],
    }
    return body


def _handle_export(fmt: str, payload: ExportD3In, request: Request, meta_only: bool) -> Response:
    try:
        result = _run_export(fmt, payload, request)
    except GlbExportError as exc:
        extra: dict[str, Any] = dict(exc.details)
        if "code_detail" in extra:
            extra["detail_code"] = extra.pop("code_detail")
        return _error(_status_for(exc.code), exc.code, exc.message, format=fmt, **extra)
    except Exception as exc:  # noqa: BLE001 - 防御：不回显可能含路径的异常文本
        return _error(500, "EXPORT_ERROR", f"{type(exc).__name__}", format=fmt)
    if meta_only:
        return JSONResponse(status_code=200, content=_meta_body(result))
    return Response(content=result.data, media_type=result.media_type, headers=_export_headers(result))


def _unavailable_response(fmt: str, status_code: int, code: str, message: str, probe: dict[str, Any]) -> JSONResponse:
    return _error(
        status_code,
        code,
        message,
        format=fmt,
        reasons=list(probe.get("reasons") or []),
        probe=probe.get("probe"),
        honesty_note=probe.get("note"),
        produced_bytes=0,
    )


def build_export_d3_router() -> APIRouter:
    """构造 D3 导出 router（11 条路由，前缀 ``/api/v2/export-d3``）。"""

    api = APIRouter(prefix="/api/v2", tags=["export-d3"])

    @api.get("/export-d3/capabilities")
    def capabilities_endpoint() -> JSONResponse:
        doc = probe_capabilities()
        doc["mounted_in_server"] = MOUNTED_IN_SERVER
        doc["routes"] = [f"GET {API_PREFIX}/capabilities", *list(D3_ENDPOINTS.values())] 
        return JSONResponse(status_code=200, content=doc)

    @api.post("/export-d3/svg")
    def export_svg_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("svg", payload, request, meta)

    @api.post("/export-d3/png")
    def export_png_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("png", payload, request, meta)

    @api.post("/export-d3/jpg")
    def export_jpg_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("jpg", payload, request, meta)

    @api.post("/export-d3/pdf")
    def export_pdf_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("pdf", payload, request, meta)

    @api.post("/export-d3/mp4")
    def export_mp4_endpoint() -> JSONResponse:
        probe = probe_mp4()
        return _unavailable_response(
            "mp4",
            503,
            "MP4_PIPELINE_UNAVAILABLE",
            "no real 3D renderer/encoder pipeline (Blender) is available on this host and this module does not "
            "emit placeholder or silent .mp4 files; MP4 export is honestly unavailable",
            probe,
        )

    @api.post("/export-d3/scad")
    def export_scad_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("scad", payload, request, meta)

    @api.post("/export-d3/fcstd")
    def export_fcstd_endpoint() -> JSONResponse:
        probe = probe_fcstd()
        return _unavailable_response(
            "fcstd",
            503,
            "FREECAD_UNAVAILABLE",
            "FreeCAD is not installed on this host; refusing to emit a fake .FCStd binary (use fcmacro for parametric source)",
            probe,
        )

    @api.post("/export-d3/fcmacro")
    def export_fcmacro_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("fcmacro", payload, request, meta)

    @api.post("/export-d3/blend")
    def export_blend_endpoint() -> JSONResponse:
        probe = probe_blend()
        return _unavailable_response(
            "blend",
            503,
            "BLENDER_UNAVAILABLE",
            "Blender is not installed on this host; refusing to emit a fake .blend binary (use blender-py for an offline bundle)",
            probe,
        )

    @api.post("/export-d3/blender-py")
    def export_blender_py_endpoint(payload: ExportD3In, request: Request, meta: bool = False) -> Response:
        return _handle_export("blender_py", payload, request, meta)

    return api


def create_export_d3_app(*, sandbox_config: Any = None, export_allowed_roots: list[str | Path] | None = None) -> FastAPI:
    """独立测试 / 预览应用（仅含 D3 router，未挂进主 ``ais/server.py``）。"""
    app = FastAPI(title="AI Design Studio - D3 export bundle (unmounted router)", version="0.1.0")
    if sandbox_config is not None:
        app.state.sandbox_config = sandbox_config
    if export_allowed_roots is not None:
        app.state.export_allowed_roots = [Path(r) for r in export_allowed_roots]
    app.include_router(build_export_d3_router())
    return app


__all__ = [
    "API_PREFIX",
    "ExportD3In",
    "MAX_NAME_LEN",
    "MOUNTED_IN_SERVER",
    "MODULE_NAME",
    "STATUS_EXTRA",
    "build_export_d3_router",
    "create_export_d3_app",
]
