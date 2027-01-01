"""HTTP API for 选项 B 第二棒：GLB（glTF 2.0 Binary）3D 导出。

Mounted by ``ais.server.create_app`` under ``/api/v2`` (1 endpoint):

  POST /api/v2/export/glb
       从真实几何导出规范 ``.glb``。请求体（JSON，四选一来源）::

            {"step_path": "/abs/path/part.step"}          # 服务器本机路径，必须在允许根目录内
            {"stl_path":  "/abs/path/part.stl"}
            {"project_id": "prj_xxx", "version": 1}       # 已建版本（job）的 part.step / part.stl
            {"fixture": "P01"}                            # 受控夹具名 P01..P10（仓内参考件，沙箱真建）

       可选参数：``material``（PBR 预设，默认 ``aluminum_6061``）、``unit_scale``
       （默认 0.001 = mm→m；1.0 保留 mm）、``up_axis``（``"Z"`` 默认保持 CAD Z-up；``"Y"``
       转 glTF 惯例 +Y up）、``linear_tolerance_mm`` / ``angular_tolerance_rad``（仅 STEP）。

       默认响应：**200 ``model/gltf-binary`` 字节流**（``Content-Disposition: attachment;
       filename="<name>.glb"``），并带 ``X-AIS-GLB-*`` 元数据响应头（字节数 / SHA-256 /
       顶点数 / 三角面数 / 材质 / 源包围盒 mm）。``?meta=1`` 时返回 200 JSON 元数据摘要
       （不返回字节）。

       路径安全：``step_path`` / ``stl_path`` 必须是绝对路径、无控制字符、无 ``..`` 片段、
       扩展名匹配（``.step/.stp`` 或 ``.stl``），且 ``resolve()`` 后必须落在允许根目录内
       （默认 = 服务器 ``data_dir``；可用环境变量 ``AIS_EXPORT_ALLOWED_ROOTS``（``os.pathsep``
       分隔）或 ``app.state.export_allowed_roots`` 显式白名单）。符号链接逃逸同样被拒。
       错误消息**绝不回显完整路径**（仅文件名）。

错误（与 Phase 2/3/4 一致的信封 ``{"ok": false, "error": {"code", "message", ...}}``）：
  400 ``PATH_TRAVERSAL_DETECTED`` / ``INVALID_PATH``；403 ``PATH_NOT_ALLOWED``；
  404 ``FILE_NOT_FOUND`` / ``PROJECT_NOT_FOUND`` / ``VERSION_NOT_FOUND`` /
  ``GEOMETRY_NOT_FOUND`` / ``FIXTURE_NOT_FOUND``；413 ``FILE_TOO_LARGE``；
  422 ``MISSING_GEOMETRY_INPUT`` / ``INVALID_REQUEST`` / ``INVALID_PROJECT_REFERENCE`` /
  ``UNSUPPORTED_FORMAT`` / ``EMPTY_FILE`` / ``GEOMETRY_LOAD_FAILED`` / ``EMPTY_MESH`` /
  ``INVALID_MESH`` / ``MESH_TOO_LARGE`` / ``UNKNOWN_MATERIAL`` / ``INVALID_PARAMETER`` /
  ``FIXTURE_BUILD_FAILED``；503 ``STORE_UNAVAILABLE`` / ``SANDBOX_UNAVAILABLE``。

现有 ``STEP`` / ``STL`` / ``SVG`` / ``BOM`` 端点零改动。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.export.glb import (
    DEFAULT_ANGULAR_TOLERANCE_RAD,
    DEFAULT_LINEAR_TOLERANCE_MM,
    DEFAULT_MATERIAL,
    DEFAULT_UNIT_SCALE,
    GLB_MEDIA_TYPE,
    GlbExportError,
    GlbExportResult,
    export_glb_from_step,
    export_glb_from_stl,
)

MODULE_NAME = "glb_export"
ALLOWED_ROOTS_ENV = "AIS_EXPORT_ALLOWED_ROOTS"
MAX_PATH_LEN = 1024
STEP_SUFFIXES = frozenset({".step", ".stp"})
STL_SUFFIXES = frozenset({".stl"})
FIXTURE_RE = re.compile(r"^P(0[1-9]|10)$")
_SAFE_PROJECT_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_\-]{0,63}$")
_FILENAME_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")

_STATUS_BY_CODE: dict[str, int] = {
    "PATH_TRAVERSAL_DETECTED": 400,
    "INVALID_PATH": 400,
    "PATH_NOT_ALLOWED": 403,
    "FILE_NOT_FOUND": 404,
    "PROJECT_NOT_FOUND": 404,
    "VERSION_NOT_FOUND": 404,
    "GEOMETRY_NOT_FOUND": 404,
    "FIXTURE_NOT_FOUND": 404,
    "FILE_TOO_LARGE": 413,
    "MISSING_GEOMETRY_INPUT": 422,
    "INVALID_REQUEST": 422,
    "INVALID_PROJECT_REFERENCE": 422,
    "UNSUPPORTED_FORMAT": 422,
    "EMPTY_FILE": 422,
    "GEOMETRY_LOAD_FAILED": 422,
    "EMPTY_MESH": 422,
    "INVALID_MESH": 422,
    "MESH_TOO_LARGE": 422,
    "UNKNOWN_MATERIAL": 422,
    "INVALID_PARAMETER": 422,
    "FIXTURE_BUILD_FAILED": 422,
    "STORE_UNAVAILABLE": 503,
    "SANDBOX_UNAVAILABLE": 503,
}


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


class ExportGlbIn(BaseModel):
    step_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    stl_path: str | None = Field(default=None, max_length=MAX_PATH_LEN)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    fixture: str | None = Field(default=None, max_length=32)
    material: str | None = Field(default=None, max_length=80)
    unit_scale: float = Field(default=DEFAULT_UNIT_SCALE)
    up_axis: str = Field(default="Z", max_length=8)
    linear_tolerance_mm: float | None = None
    angular_tolerance_rad: float | None = None


# --------------------------------------------------------------------------- #
# 路径安全
# --------------------------------------------------------------------------- #
def _allowed_roots(request: Request) -> list[Path]:
    """允许导出的根目录白名单：app.state.export_allowed_roots > 环境变量 > data_dir。"""
    roots: list[Path] = []
    state_roots = getattr(request.app.state, "export_allowed_roots", None)
    if state_roots:
        roots = [Path(r) for r in state_roots]
    elif os.environ.get(ALLOWED_ROOTS_ENV, "").strip():
        roots = [Path(p) for p in os.environ[ALLOWED_ROOTS_ENV].split(os.pathsep) if p.strip()]
    else:
        settings = getattr(request.app.state, "settings", None)
        data_dir = getattr(settings, "data_dir", None) if settings is not None else None
        if data_dir is not None:
            roots = [Path(data_dir)]
    resolved: list[Path] = []
    for r in roots:
        try:
            resolved.append(r.expanduser().resolve())
        except OSError:  # pragma: no cover - 防御
            continue
    return resolved


def _validate_path_text(value: Any, field: str) -> str:
    """协议层路径文本校验（不做文件系统访问；错误消息不回显路径值）。"""
    if not isinstance(value, str) or not value.strip():
        raise GlbExportError("INVALID_PATH", f"{field} must be a non-empty absolute path string")
    if len(value) > MAX_PATH_LEN:
        raise GlbExportError("INVALID_PATH", f"{field} exceeds {MAX_PATH_LEN} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise GlbExportError("PATH_TRAVERSAL_DETECTED", f"{field} contains NUL/CR/LF or other control characters")
    parts = re.split(r"[\\/]+", value)
    if ".." in parts:
        raise GlbExportError("PATH_TRAVERSAL_DETECTED", f"{field} contains a '..' traversal segment")
    if not (value.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith("\\\\")):
        raise GlbExportError("INVALID_PATH", f"{field} must be an absolute path")
    return value


def _resolve_allowed_path(request: Request, value: Any, field: str) -> Path:
    text = _validate_path_text(value, field)
    try:
        candidate = Path(text).resolve()
    except OSError:  # pragma: no cover - 防御
        raise GlbExportError("INVALID_PATH", f"{field} cannot be resolved") from None
    roots = _allowed_roots(request)
    inside = any(candidate == root or root in candidate.parents for root in roots)
    if not inside:
        raise GlbExportError(
            "PATH_NOT_ALLOWED",
            f"{field} is outside the export allowed roots "
            f"(whitelist directories via {ALLOWED_ROOTS_ENV} or app.state.export_allowed_roots)",
        )
    return candidate


# --------------------------------------------------------------------------- #
# 来源解析
# --------------------------------------------------------------------------- #
def _project_geometry(request: Request, project_id: str, version: int | None) -> tuple[Path, str, str]:
    """解析已建版本（job）的 step/stl 产物路径；返回 (path, kind, download_stem)。"""
    if version is None:
        raise GlbExportError("INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
    if not isinstance(project_id, str) or not _SAFE_PROJECT_ID.match(project_id):
        raise GlbExportError("INVALID_PROJECT_REFERENCE", "invalid project_id")
    store = getattr(request.app.state, "store", None)
    if store is None:
        raise GlbExportError("STORE_UNAVAILABLE", "project store is not configured")
    if not store.project_exists(project_id):
        raise GlbExportError("PROJECT_NOT_FOUND", f"project {project_id!r} not found")
    try:
        v = int(version)
    except Exception:  # pragma: no cover - pydantic 已限制为 int
        raise GlbExportError("INVALID_PROJECT_REFERENCE", "invalid version") from None
    if v < 1 or not store.version_exists(project_id, v):
        raise GlbExportError("VERSION_NOT_FOUND", f"version v{v} not found in project {project_id!r}")
    try:
        step_p = store.artifact_path(project_id, v, "step")
        stl_p = store.artifact_path(project_id, v, "stl")
    except ValueError as exc:  # pragma: no cover - 白名单 kind，防御
        raise GlbExportError("INVALID_REQUEST", str(exc)) from None
    if step_p.is_file():
        return step_p, "step", f"{project_id}_v{v}_part"
    if stl_p.is_file():
        return stl_p, "stl", f"{project_id}_v{v}_part"
    raise GlbExportError(
        "GEOMETRY_NOT_FOUND",
        f"project {project_id!r} version v{v} has no stored part.step / part.stl artifact",
    )


def _fixtures_dir() -> Path:
    # 仓库布局：<repo>/ais/api_export.py -> <repo>/tests/parts
    return Path(__file__).resolve().parents[1] / "tests" / "parts"


def _fixture_spec(name: str) -> tuple[dict[str, Any], str]:
    fixtures = _fixtures_dir()
    spec_file = fixtures / f"{name}.json"
    script_file = fixtures / "scripts" / f"{name}.py"
    if not spec_file.is_file() or not script_file.is_file():
        raise GlbExportError(
            "FIXTURE_NOT_FOUND",
            f"reference fixture {name!r} is not available in this installation (tests/parts missing)",
            available=["P01", "P02", "P03", "P04", "P05", "P06", "P07", "P08", "P09", "P10"],
        )
    try:
        spec = json.loads(spec_file.read_text(encoding="utf-8"))
        script = script_file.read_text(encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        raise GlbExportError("FIXTURE_NOT_FOUND", f"reference fixture {name!r} could not be read: {type(exc).__name__}") from None
    return spec, script


def _download_filename(stem: str) -> str:
    clean = _FILENAME_UNSAFE.sub("_", stem).strip("._-") or "part"
    return f"{clean[:64]}.glb"


# --------------------------------------------------------------------------- #
# 导出执行
# --------------------------------------------------------------------------- #
def _run_export(payload: ExportGlbIn, request: Request) -> tuple[GlbExportResult, str]:
    has_step = payload.step_path is not None
    has_stl = payload.stl_path is not None
    has_proj = payload.project_id is not None or payload.version is not None
    has_fixture = payload.fixture is not None
    sources = int(has_step) + int(has_stl) + int(has_proj) + int(has_fixture)
    if sources == 0:
        raise GlbExportError(
            "MISSING_GEOMETRY_INPUT",
            "请提供 step_path / stl_path / project_id+version / fixture 之一",
        )
    if sources > 1:
        raise GlbExportError(
            "INVALID_REQUEST",
            "step_path / stl_path / project_id+version / fixture 只能提供其一",
        )

    if has_proj and (payload.project_id is None or payload.version is None):
        raise GlbExportError("INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")

    material = payload.material if payload.material is not None else DEFAULT_MATERIAL
    lin = DEFAULT_LINEAR_TOLERANCE_MM if payload.linear_tolerance_mm is None else payload.linear_tolerance_mm
    ang = DEFAULT_ANGULAR_TOLERANCE_RAD if payload.angular_tolerance_rad is None else payload.angular_tolerance_rad
    tolerance_given = payload.linear_tolerance_mm is not None or payload.angular_tolerance_rad is not None
    common = dict(material=material, unit_scale=payload.unit_scale, up_axis=payload.up_axis)

    if has_step:
        p = _resolve_allowed_path(request, payload.step_path, "step_path")
        if p.suffix.lower() not in STEP_SUFFIXES:
            raise GlbExportError("UNSUPPORTED_FORMAT", "step_path must end with .step or .stp")
        result = export_glb_from_step(
            p, name=p.stem, linear_tolerance_mm=lin, angular_tolerance_rad=ang, **common
        )
        return result, _download_filename(p.stem)

    if has_stl:
        if tolerance_given:
            raise GlbExportError("INVALID_PARAMETER", "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only")
        p = _resolve_allowed_path(request, payload.stl_path, "stl_path")
        if p.suffix.lower() not in STL_SUFFIXES:
            raise GlbExportError("UNSUPPORTED_FORMAT", "stl_path must end with .stl")
        result = export_glb_from_stl(p, name=p.stem, **common)
        return result, _download_filename(p.stem)

    if has_proj:
        assert payload.project_id is not None
        p, kind, stem = _project_geometry(request, payload.project_id, payload.version)
        if kind == "step":
            result = export_glb_from_step(p, name=stem, linear_tolerance_mm=lin, angular_tolerance_rad=ang, **common)
        else:
            if tolerance_given:
                raise GlbExportError(
                    "INVALID_PARAMETER",
                    "linear_tolerance_mm / angular_tolerance_rad apply to STEP input only",
                )
            result = export_glb_from_stl(p, name=stem, **common)
        return result, _download_filename(stem)

    # fixture：受控夹具名 P01..P10，用仓库确定性管线在沙箱里真建 STEP 再导出
    assert payload.fixture is not None
    fixture = payload.fixture.strip().upper()
    if not FIXTURE_RE.match(fixture):
        raise GlbExportError("FIXTURE_NOT_FOUND", "unknown fixture name; allowed: P01..P10")
    spec, script = _fixture_spec(fixture)
    sandbox_config = getattr(request.app.state, "sandbox_config", None)
    if sandbox_config is None:
        raise GlbExportError("SANDBOX_UNAVAILABLE", "sandbox config is not available on this server")
    from ais.pipeline.parametric import run_part

    recipe_tmp = Path(tempfile.mkdtemp(prefix="ais-export-fixture-"))
    try:
        run = run_part(spec, script, artifact_dir=str(recipe_tmp), sandbox_config=sandbox_config)
        build = run.build or {}
        step_path = build.get("step_path")
        if not build.get("ok") or not step_path or not Path(step_path).is_file():
            raise GlbExportError(
                "FIXTURE_BUILD_FAILED",
                f"reference fixture {fixture} did not build a STEP artifact",
                error_code=build.get("error_code"),
            )
        result = export_glb_from_step(
            step_path,
            name=f"fixture_{fixture}",
            linear_tolerance_mm=lin,
            angular_tolerance_rad=ang,
            **common,
        )
    finally:
        shutil.rmtree(recipe_tmp, ignore_errors=True)
    return result, _download_filename(f"fixture_{fixture}")


def _response_headers(result: GlbExportResult, filename: str) -> dict[str, str]:
    meta = result.metadata
    glb = meta["glb"]
    mesh = meta["mesh"]
    bbox_mm = meta["bbox_source_mm"]["size"]
    return {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "X-Content-Type-Options": "nosniff",
        "X-AIS-GLB-Bytes": str(glb["bytes"]),
        "X-AIS-GLB-SHA256": str(glb["sha256"]),
        "X-AIS-GLB-Vertices": str(mesh["vertices"]),
        "X-AIS-GLB-Triangles": str(mesh["triangles"]),
        "X-AIS-GLB-Material": str(meta["material"]["preset"]),
        "X-AIS-GLB-Bbox-Mm": ",".join(f"{float(x):.6g}" for x in bbox_mm),
    }


def build_export_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["export-glb"])

    @api.post("/export/glb")
    def export_glb_endpoint(payload: ExportGlbIn, request: Request, meta: bool = False) -> Response:
        try:
            result, filename = _run_export(payload, request)
        except GlbExportError as exc:
            status = _STATUS_BY_CODE.get(exc.code, 500)
            return _error(status, exc.code, exc.message, **exc.details)
        except Exception as exc:  # noqa: BLE001 - 防御：不回显可能含路径的异常文本
            return _error(500, "EXPORT_ERROR", f"{type(exc).__name__}")
        if meta:
            body = dict(result.metadata)
            body["ok"] = True
            body["module"] = MODULE_NAME
            body["download"] = {"filename": filename, "media_type": GLB_MEDIA_TYPE}
            return JSONResponse(status_code=200, content=body)
        return Response(
            content=result.glb,
            media_type=GLB_MEDIA_TYPE,
            headers=_response_headers(result, filename),
        )

    return api


__all__ = ["ExportGlbIn", "ALLOWED_ROOTS_ENV", "MODULE_NAME", "build_export_router"]
