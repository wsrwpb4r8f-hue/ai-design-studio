"""HTTP API for Phase 3 第一棒：装配体干涉检查 + 二维工程图 SVG + BOM。

Mounted by ``ais.server.create_app`` under ``/api/v2`` (3 endpoints):

  POST /api/v2/assembly/interference
       装配体两级真实干涉检测（AABB 预筛 + OCCT B-rep 求交 / 最小距离）
       请求体: {"parts": [AssemblyPart, ...]} 或 {"project_id": "...", "version": 1}
       每个 part 也可用 {"project_id": "...", "version": 1} 引用已存版本的 part.step。

  POST /api/v2/assembly/bom
       物料清单。请求体同上 + "format": "json" | "csv"（CSV 为 UTF-8 BOM）。

  POST /api/v2/drawing/svg
       从真实 STEP 生成二维工程图 SVG + 元数据。
       请求体: {"step_path": "..."} 或 {"project_id": "...", "version": 1}
       + 可选 part_name / material_id / material / scale / drawing_number /
         projection ("third"|"first") / include_iso / date / page。

错误码：400 INVALID_ARTIFACT_REQUEST；404 PROJECT_NOT_FOUND / VERSION_NOT_FOUND /
GEOMETRY_NOT_FOUND / STEP_NOT_FOUND / STEP_FILE_NOT_FOUND；422 MISSING_GEOMETRY_INPUT /
INVALID_REQUEST / INVALID_PROJECT_REFERENCE / INVALID_PART / INVALID_PARAMETER /
UNKNOWN_MATERIAL / GEOMETRY_LOAD_FAILED；503 STORE_UNAVAILABLE。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.assembly.bom import bom_to_csv, bom_to_json, build_bom
from ais.assembly.drawing_svg import DrawingSvgError, generate_drawing_svg
from ais.assembly.interference import check_interference


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


class InterferenceIn(BaseModel):
    parts: list[dict[str, Any]] | None = None
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None


class BomIn(BaseModel):
    parts: list[dict[str, Any]] | None = None
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    format: str = Field(default="json", max_length=16)


class DrawingSvgIn(BaseModel):
    step_path: str | None = Field(default=None, max_length=1024)
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    part_name: str | None = Field(default=None, max_length=200)
    material: str | None = Field(default=None, max_length=120)
    material_id: str | None = Field(default=None, max_length=80)
    scale: float | str | None = "auto"
    drawing_number: str | None = Field(default=None, max_length=120)
    projection: str = Field(default="third", max_length=16)
    include_iso: bool = True
    date: str | None = Field(default=None, max_length=32)
    page: str = Field(default="A3", max_length=8)


def _resolve_project_artifacts(
    request: Request, project_id: str, version: int | None
) -> tuple[dict[str, str | None] | None, JSONResponse | None]:
    """Resolve a stored project version's whitelisted STEP/STL artifact paths."""
    if version is None:
        return None, _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
    store = getattr(request.app.state, "store", None)
    if store is None:
        return None, _error(503, "STORE_UNAVAILABLE", "project store is not configured")
    if not store.project_exists(project_id):
        return None, _error(404, "PROJECT_NOT_FOUND", f"project {project_id!r} not found")
    try:
        v = int(version)
    except Exception:
        return None, _error(422, "INVALID_PROJECT_REFERENCE", f"invalid version {version!r}")
    if v < 1 or not store.version_exists(project_id, v):
        return None, _error(404, "VERSION_NOT_FOUND", f"version v{v} not found in project {project_id!r}")
    try:
        step_p = store.artifact_path(project_id, v, "step")
        stl_p = store.artifact_path(project_id, v, "stl")
    except ValueError as exc:  # pragma: no cover - whitelisted kinds, defensive
        return None, _error(400, "INVALID_ARTIFACT_REQUEST", str(exc))
    return {
        "step_path": str(step_p) if step_p.is_file() else None,
        "stl_path": str(stl_p) if stl_p.is_file() else None,
    }, None


def _resolve_parts(
    request: Request,
    parts: list[dict[str, Any]] | None,
    project_id: str | None,
    version: int | None,
) -> tuple[list[dict[str, Any]] | None, JSONResponse | None]:
    """Normalize the parts input, resolving per-part or top-level project references."""
    if parts is not None and (project_id is not None or version is not None):
        return None, _error(422, "INVALID_REQUEST", "provide either parts or project_id+version, not both")
    if parts is None:
        if project_id is None and version is None:
            return None, _error(
                422,
                "MISSING_GEOMETRY_INPUT",
                "请提供 parts 零件列表，或用 project_id+version 引用已有项目版本的 part.step",
            )
        if project_id is None or version is None:
            return None, _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
        arts, err = _resolve_project_artifacts(request, project_id, version)
        if err is not None:
            return None, err
        assert arts is not None
        if arts["step_path"] is None and arts["stl_path"] is None:
            return None, _error(
                404,
                "GEOMETRY_NOT_FOUND",
                f"project {project_id!r} version v{version} has no stored part.step / part.stl artifact",
            )
        return (
            [
                {
                    "part_id": f"{project_id}-v{version}",
                    "name": project_id,
                    "step_path": arts["step_path"],
                    "stl_path": arts["stl_path"],
                }
            ],
            None,
        )

    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(parts):
        if not isinstance(entry, dict):
            return None, _error(422, "INVALID_PART", f"parts[{idx}] must be an object")
        item = dict(entry)
        pid = item.get("project_id")
        ver = item.get("version")
        if pid is not None or ver is not None:
            if pid is None or ver is None:
                return None, _error(
                    422, "INVALID_PROJECT_REFERENCE", f"parts[{idx}]: project_id 和 version 必须同时提供"
                )
            arts, err = _resolve_project_artifacts(request, str(pid), ver)
            if err is not None:
                return None, err
            assert arts is not None
            if item.get("step_path") is None and arts["step_path"] is not None:
                item["step_path"] = arts["step_path"]
            if item.get("stl_path") is None and arts["stl_path"] is not None:
                item["stl_path"] = arts["stl_path"]
            item.pop("project_id", None)
            item.pop("version", None)
        out.append(item)
    return out, None


def build_phase3_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2", tags=["phase3-assembly-drawing-bom"])

    @api.post("/assembly/interference")
    def assembly_interference(payload: InterferenceIn, request: Request) -> JSONResponse:
        parts, err = _resolve_parts(request, payload.parts, payload.project_id, payload.version)
        if err is not None:
            return err
        assert parts is not None
        try:
            report = check_interference(parts)
        except ValueError as exc:
            msg = str(exc)
            code = "INVALID_PART" if ("part" in msg.lower() or "quantity" in msg or "transform" in msg) else "INVALID_REQUEST"
            if "parts is required" in msg or "at least one part" in msg:
                code = "INVALID_REQUEST"
            return _error(422, code, msg)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "INTERFERENCE_ERROR", f"{type(exc).__name__}: {exc}")
        return JSONResponse(status_code=200, content=report)

    @api.post("/assembly/bom")
    def assembly_bom(payload: BomIn, request: Request) -> Response:
        fmt = (payload.format or "json").strip().lower()
        if fmt not in ("json", "csv"):
            return _error(422, "INVALID_PARAMETER", f"format must be 'json' or 'csv', got {payload.format!r}")
        parts, err = _resolve_parts(request, payload.parts, payload.project_id, payload.version)
        if err is not None:
            return err
        assert parts is not None
        try:
            bom = build_bom(parts, sandbox_config=getattr(request.app.state, "sandbox_config", None))
        except ValueError as exc:
            msg = str(exc)
            code = "INVALID_PART" if ("part" in msg.lower() or "quantity" in msg or "transform" in msg) else "INVALID_REQUEST"
            if "parts is required" in msg or "at least one part" in msg:
                code = "INVALID_REQUEST"
            return _error(422, code, msg)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "BOM_ERROR", f"{type(exc).__name__}: {exc}")
        if fmt == "csv":
            csv_text = bom_to_csv(bom)
            return Response(
                content=csv_text.encode("utf-8"),
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": 'attachment; filename="bom.csv"'},
            )
        return JSONResponse(status_code=200, content=bom)

    @api.post("/drawing/svg")
    def drawing_svg(payload: DrawingSvgIn, request: Request) -> JSONResponse:
        if payload.step_path is not None and (payload.project_id is not None or payload.version is not None):
            return _error(422, "INVALID_REQUEST", "provide either step_path or project_id+version, not both")
        step_path = payload.step_path
        if step_path is None:
            if payload.project_id is None and payload.version is None:
                return _error(
                    422,
                    "MISSING_GEOMETRY_INPUT",
                    "请提供 step_path，或用 project_id+version 引用已有项目版本的 part.step",
                )
            if payload.project_id is None or payload.version is None:
                return _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
            arts, err = _resolve_project_artifacts(request, payload.project_id, payload.version)
            if err is not None:
                return err
            assert arts is not None
            step_path = arts["step_path"]
            if step_path is None:
                return _error(
                    404,
                    "GEOMETRY_NOT_FOUND",
                    f"project {payload.project_id!r} version v{payload.version} has no stored part.step artifact",
                )

        scale_in: Any = payload.scale
        if scale_in is None:
            scale_in = "auto"
        try:
            result = generate_drawing_svg(
                step_path,
                part_name=payload.part_name,
                material=payload.material,
                material_id=payload.material_id,
                scale=scale_in,
                drawing_number=payload.drawing_number,
                projection=payload.projection,
                include_iso=bool(payload.include_iso),
                date=payload.date,
                page=payload.page,
            )
        except FileNotFoundError as exc:
            return _error(404, "STEP_FILE_NOT_FOUND", str(exc))
        except DrawingSvgError as exc:
            msg = str(exc)
            if "unknown material_id" in msg:
                return _error(422, "UNKNOWN_MATERIAL", msg)
            if "failed to load STEP" in msg or "no B-rep" in msg:
                return _error(422, "GEOMETRY_LOAD_FAILED", msg)
            return _error(422, "INVALID_PARAMETER", msg)
        except ValueError as exc:
            msg = str(exc)
            if "unknown material_id" in msg:
                return _error(422, "UNKNOWN_MATERIAL", msg)
            return _error(422, "INVALID_PARAMETER", msg)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "DRAWING_ERROR", f"{type(exc).__name__}: {exc}")

        return JSONResponse(status_code=200, content=json.loads(json.dumps(result, ensure_ascii=False)))

    return api


__all__ = ["InterferenceIn", "BomIn", "DrawingSvgIn", "build_phase3_router"]
