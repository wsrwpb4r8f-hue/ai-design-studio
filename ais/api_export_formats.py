"""HTTP API for C2 文件格式补齐：OBJ / 3MF / IGES / DXF 真导出 + 格式可用性清单。

Mounted by ``ais.server.create_app`` under ``/api/v2`` (6 endpoints):

  GET  /api/v2/export/formats   所有格式（step / stl / glb / obj / 3mf / iges / dxf / dwg）的
                                真实可用状态、MIME、扩展名与 ``reasons[]`` / ``limits[]``；
                                ``dwg`` 恒为 ``available=false, status="unavailable"``，
                                ``reasons=["dwg_proprietary_format_no_open_writer"]``
                                （绝不以 DXF 冒充 DWG）
  POST /api/v2/export/obj       Wavefront OBJ（真实 STEP 三角化 / STL 网格）
  POST /api/v2/export/3mf       3MF Core 最小标准包（纯 stdlib zipfile + XML）
  POST /api/v2/export/iges      OCCT IGES B-rep（后端不可用 → 503 EXPORT_BACKEND_UNAVAILABLE）
  POST /api/v2/export/dxf       ASCII DXF R12（OCCT HLRBRep 真实投影 → LINE 实体）
  POST /api/v2/export/dwg       诚实拒收：501 FORMAT_UNAVAILABLE（专有格式，绝不冒充）

请求体（JSON）与既有 ``POST /api/v2/export/glb`` 同构，四选一来源::

    {"step_path": "/abs/path/part.step"}       # 必须在允许根目录内（复用 api_export 白名单）
    {"stl_path": "/abs/path/part.stl"}         # 仅 obj / 3mf；iges / dxf 明确 422 拒绝
    {"project_id": "prj_xxx", "version": 1}    # 已建版本的 part.step / part.stl
    {"fixture": "P01"}                         # 受控夹具 P01..P10（沙箱真建 STEP）

可选参数：``linear_tolerance_mm`` / ``angular_tolerance_rad``（仅 obj / 3mf 的 STEP 源三角化）、
``view``（仅 dxf：``top`` 默认 / ``front`` / ``right`` / ``iso``）、``include_hidden``（仅 dxf）。

响应：默认 **200 字节流**（各格式 media type）+ ``Content-Disposition: attachment`` +
``X-AIS-Export-*`` 元数据响应头；``?meta=1`` 返回 200 JSON 元数据摘要（不返回字节）。
路径安全、大小限制与错误信封与 ``ais/api_export.py`` 完全一致（复用其白名单函数）；
错误消息绝不回显完整路径。既有 ``POST /api/v2/export/glb`` 零改动。
"""

from __future__ import annotations

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.api_export import (
    MAX_PATH_LEN,
    STEP_SUFFIXES,
    STL_SUFFIXES,
    GlbExportError,
    _error,
    _fixture_spec,
    _project_geometry,
    _resolve_allowed_path,
    _STATUS_BY_CODE,
)
from ais.export.dxf import DEFAULT_VIEW as DXF_DEFAULT_VIEW
from ais.export.dxf import DXF_EXTENSION, DXF_MEDIA_TYPE, export_dxf_from_step
from ais.export.formats import (
    C2_EXPORT_FORMATS,
    DWG_UNAVAILABLE_REASONS,
    MODULE_NAME,
    probe_export_formats,
)
from ais.export.geometry_io import ExportFormatError
from ais.export.glb import DEFAULT_ANGULAR_TOLERANCE_RAD, DEFAULT_LINEAR_TOLERANCE_MM
from ais.export.iges import IGES_DEFAULT_EXTENSION, IGES_MEDIA_TYPE, export_iges_from_step
from ais.export.obj import OBJ_EXTENSION, OBJ_MEDIA_TYPE, export_obj_from_step, export_obj_from_stl
from ais.export.threemf import THREEMF_EXTENSION, THREEMF_MEDIA_TYPE, export_3mf_from_step, export_3mf_from_stl

FIXTURE_RE = re.compile(r"^P(0[1-9]|10)$")
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

_FORMAT_MEDIA: dict[str, str] = {
    "obj": OBJ_MEDIA_TYPE,
    "3mf": THREEMF_MEDIA_TYPE,
    "iges": IGES_MEDIA_TYPE,
    "dxf": DXF_MEDIA_TYPE,
}
_FORMAT_EXT: dict[str, str] = {
    "obj": OBJ_EXTENSION,
    "3mf": THREEMF_EXTENSION,
    "iges": IGES_DEFAULT_EXTENSION,
    "dxf": DXF_EXTENSION,
}

_STATUS_EXTRA: dict[str, int] = {
    "EXPORT_BACKEND_UNAVAILABLE": 503,
    "EXPORT_FAILED": 500,
    "FORMAT_UNAVAILABLE": 501,
}


class ExportFormatIn(BaseModel):
    step_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    stl_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    fixture: str | None = Field(default=None, max_length=32)
    linear_tolerance_mm: float | None = None
    angular_tolerance_rad: float | None = None
    view: str | None = Field(default=None, max_length=16)
    include_hidden: bool = False


def _status_for(code: str) -> int:
    if code in _STATUS_EXTRA:
        return _STATUS_EXTRA[code]
    return _STATUS_BY_CODE.get(code, 500)


def _download_filename(stem: str, fmt: str) -> str:
    clean = _FILENAME_UNSAFE.sub("_", stem).strip("._-") or "part"
    ext = _FORMAT_EXT[fmt]
    return f"{clean[:60]}{ext}"


def _resolve_source(payload: ExportFormatIn, request: Request, fmt: str) -> tuple[Path, str, str, Path | None]:
    """解析来源；返回 ``(path, kind, download_stem, cleanup_dir)``。"""
    has_step = payload.step_path is not None
    has_stl = payload.stl_path is not None
    has_proj = payload.project_id is not None or payload.version is not None
    has_fixture = payload.fixture is not None
    sources = int(has_step) + int(has_stl) + int(has_proj) + int(has_fixture)
    if sources == 0:
        raise ExportFormatError(
            "MISSING_GEOMETRY_INPUT",
            "请提供 step_path / stl_path / project_id+version / fixture 之一",
        )
    if sources > 1:
        raise ExportFormatError(
            "INVALID_REQUEST",
            "step_path / stl_path / project_id+version / fixture 只能提供其一",
        )
    if has_proj and (payload.project_id is None or payload.version is None):
        raise ExportFormatError("INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")

    step_only = fmt in ("iges", "dxf")

    if has_step:
        p = _resolve_allowed_path(request, payload.step_path, "step_path")
        if p.suffix.lower() not in STEP_SUFFIXES:
            raise ExportFormatError("UNSUPPORTED_FORMAT", "step_path must end with .step or .stp")
        return p, "step", p.stem, None

    if has_stl:
        p = _resolve_allowed_path(request, payload.stl_path, "stl_path")
        if step_only:
            raise ExportFormatError(
                "UNSUPPORTED_FORMAT",
                f"{fmt} export requires a STEP B-rep source (.step/.stp); mesh formats (STL) are not supported",
            )
        if p.suffix.lower() not in STL_SUFFIXES:
            raise ExportFormatError("UNSUPPORTED_FORMAT", "stl_path must end with .stl")
        return p, "stl", p.stem, None

    if has_proj:
        assert payload.project_id is not None
        p, kind, stem = _project_geometry(request, payload.project_id, payload.version)
        if step_only and kind != "step":
            raise ExportFormatError(
                "UNSUPPORTED_FORMAT",
                f"{fmt} export requires a stored STEP B-rep artifact; only STL mesh artifact was found",
            )
        return p, kind, stem, None

    # fixture：受控夹具名 P01..P10，用仓库确定性管线在沙箱里真建 STEP 再导出
    assert payload.fixture is not None
    fixture = payload.fixture.strip().upper()
    if not FIXTURE_RE.match(fixture):
        raise ExportFormatError("FIXTURE_NOT_FOUND", "unknown fixture name; allowed: P01..P10")
    spec, script = _fixture_spec(fixture)
    sandbox_config = getattr(request.app.state, "sandbox_config", None)
    if sandbox_config is None:
        raise ExportFormatError("SANDBOX_UNAVAILABLE", "sandbox config is not available on this server")
    from ais.pipeline.parametric import run_part

    recipe_tmp = Path(tempfile.mkdtemp(prefix="ais-export-fixture-"))
    try:
        run = run_part(spec, script, artifact_dir=str(recipe_tmp), sandbox_config=sandbox_config)
        build = run.build or {}
        step_path = build.get("step_path")
        if not build.get("ok") or not step_path or not Path(step_path).is_file():
            raise ExportFormatError(
                "FIXTURE_BUILD_FAILED",
                f"reference fixture {fixture} did not build a STEP artifact",
                error_code=build.get("error_code"),
            )
        return Path(step_path), "step", f"fixture_{fixture}", recipe_tmp
    except Exception:
        shutil.rmtree(recipe_tmp, ignore_errors=True)
        raise


def _run_export(fmt: str, payload: ExportFormatIn, request: Request) -> tuple[bytes, dict[str, Any], str]:
    """执行单格式导出；返回 ``(payload_bytes, metadata, filename)``。"""
    if fmt not in C2_EXPORT_FORMATS:
        raise ExportFormatError("FORMAT_UNAVAILABLE", f"unsupported export format {fmt!r}")

    # 仅 dxf 接受 view / include_hidden；仅 obj/3mf 接受 STEP 三角化容差
    if fmt != "dxf":
        if payload.view is not None:
            raise ExportFormatError("INVALID_PARAMETER", "view applies to dxf export only")
        if payload.include_hidden:
            raise ExportFormatError("INVALID_PARAMETER", "include_hidden applies to dxf export only")
    tol_given = payload.linear_tolerance_mm is not None or payload.angular_tolerance_rad is not None
    if fmt in ("iges", "dxf") and tol_given:
        raise ExportFormatError(
            "INVALID_PARAMETER",
            "linear_tolerance_mm / angular_tolerance_rad apply to tessellated exports (obj, 3mf) only",
        )

    path, kind, stem, cleanup_dir = _resolve_source(payload, request, fmt)
    try:
        if kind == "stl" and tol_given:
            raise ExportFormatError(
                "INVALID_PARAMETER",
                "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only (STL is already a mesh)",
            )
        lin = payload.linear_tolerance_mm if payload.linear_tolerance_mm is not None else DEFAULT_LINEAR_TOLERANCE_MM
        ang = (
            payload.angular_tolerance_rad
            if payload.angular_tolerance_rad is not None
            else DEFAULT_ANGULAR_TOLERANCE_RAD
        )
        if fmt == "obj":
            if kind == "step":
                res = export_obj_from_step(path, name=stem, linear_tolerance_mm=lin, angular_tolerance_rad=ang)
            else:
                res = export_obj_from_stl(path, name=stem)
            raw, meta = res.obj, res.metadata
        elif fmt == "3mf":
            if kind == "step":
                res3 = export_3mf_from_step(path, name=stem, linear_tolerance_mm=lin, angular_tolerance_rad=ang)
            else:
                res3 = export_3mf_from_stl(path, name=stem)
            raw, meta = res3.threemf, res3.metadata
        elif fmt == "iges":
            resi = export_iges_from_step(path, name=stem)
            raw, meta = resi.iges, resi.metadata
        else:  # dxf
            view = payload.view if payload.view is not None else DXF_DEFAULT_VIEW
            resd = export_dxf_from_step(path, view=view, include_hidden=bool(payload.include_hidden), name=stem)
            raw, meta = resd.dxf, resd.metadata
    finally:
        if cleanup_dir is not None:
            shutil.rmtree(cleanup_dir, ignore_errors=True)

    return raw, meta, _download_filename(stem, fmt)


def _response_headers(fmt: str, raw: bytes, meta: dict[str, Any], filename: str) -> dict[str, str]:
    import hashlib

    headers: dict[str, str] = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
        "X-AIS-Export-Format": fmt,
        "X-AIS-Export-Bytes": str(len(raw)),
        "X-AIS-Export-Sha256": hashlib.sha256(raw).hexdigest(),
    }
    if fmt in ("obj", "3mf"):
        mesh = meta["mesh"]
        bbox = meta["bbox_source_mm"]["size"]
        headers["X-AIS-Export-Vertices"] = str(mesh["vertices"])
        headers["X-AIS-Export-Triangles"] = str(mesh["faces"] if fmt == "obj" else mesh["triangles"])
    elif fmt == "iges":
        brep = meta["brep_source"]
        bbox = meta["bbox_source_mm"]["size"]
        headers["X-AIS-Export-Faces"] = str(brep["faces"])
        headers["X-AIS-Export-Solids"] = str(brep["solids"])
    else:  # dxf
        d = meta["dxf"]
        bbox2 = meta["bbox_2d_mm"]["size"]
        headers["X-AIS-Export-Lines"] = str(d["line_count"])
        headers["X-AIS-Export-View"] = str(meta["projection"]["view"])
        headers["X-AIS-Export-Bbox-Mm"] = ",".join(f"{float(x):.6g}" for x in bbox2)
        return headers
    headers["X-AIS-Export-Bbox-Mm"] = ",".join(f"{float(x):.6g}" for x in bbox)
    return headers


def _handle_format(fmt: str, payload: ExportFormatIn, request: Request, meta_only: bool) -> Response:
    try:
        raw, meta, filename = _run_export(fmt, payload, request)
    except GlbExportError as exc:
        return _error(_status_for(exc.code), exc.code, exc.message, **exc.details)
    except Exception as exc:  # noqa: BLE001 - 防御：不回显可能含路径的异常文本
        return _error(500, "EXPORT_ERROR", f"{type(exc).__name__}", format=fmt)
    if meta_only:
        body = dict(meta)
        body["ok"] = True
        body["download"] = {"filename": filename, "media_type": _FORMAT_MEDIA[fmt]}
        return JSONResponse(status_code=200, content=body)
    return Response(
        content=raw,
        media_type=_FORMAT_MEDIA[fmt],
        headers=_response_headers(fmt, raw, meta, filename),
    )


def build_export_formats_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["export-formats"])

    @api.get("/export/formats")
    def export_formats() -> JSONResponse:
        return JSONResponse(status_code=200, content=probe_export_formats())

    @api.post("/export/obj")
    def export_obj_endpoint(payload: ExportFormatIn, request: Request, meta: bool = False) -> Response:
        return _handle_format("obj", payload, request, meta)

    @api.post("/export/3mf")
    def export_3mf_endpoint(payload: ExportFormatIn, request: Request, meta: bool = False) -> Response:
        return _handle_format("3mf", payload, request, meta)

    @api.post("/export/iges")
    def export_iges_endpoint(payload: ExportFormatIn, request: Request, meta: bool = False) -> Response:
        return _handle_format("iges", payload, request, meta)

    @api.post("/export/dxf")
    def export_dxf_endpoint(payload: ExportFormatIn, request: Request, meta: bool = False) -> Response:
        return _handle_format("dxf", payload, request, meta)

    @api.post("/export/dwg")
    def export_dwg_endpoint() -> JSONResponse:
        return _error(
            501,
            "FORMAT_UNAVAILABLE",
            "DWG is a proprietary Autodesk binary format and no open writer is bundled in this project; "
            "DXF R12 is a different format and is never written as .dwg",
            format="dwg",
            reasons=list(DWG_UNAVAILABLE_REASONS),
        )

    return api


__all__ = ["ExportFormatIn", "build_export_formats_router", "MODULE_NAME"]
