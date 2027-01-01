"""HTTP API for Phase 2 模块 E：AI 工程设计顾问（Engineering Advisor）MVP.

Mounted by ``ais.server.create_app`` under ``/api/v2/engineering``:

  GET  /api/v2/engineering/materials   材料密度与机械参考库（典型参考值，实际批号有波动）
  POST /api/v2/engineering/analyze     真实几何工程计算与制造性检查报告
                                       （质量/质心/包络 + FDM 或 CNC 适配检查 +
                                       未实现项诚实 unavailable）

POST 请求体（JSON）::

    {
      "material_id": "aluminum_6061_t6",     # 可选；未知 id → 422 UNKNOWN_MATERIAL
      "process": "auto",                     # auto | fdm_3d_print | cnc_milling
      "measurement": {...},                  # 可选：实测 measurement（measure.json 形状）
      "part_spec": {...},                    # 可选：PartSpec（声明壁厚/孔径/圆角参数）
      "project_id": "prj_xxx", "version": 1, # 可选：引用已有项目版本的 part.step / part.stl
      "infill_fraction": 0.2,                # 可选：FDM 填充估算（默认 0.2）
      "fdm_shell_thickness_mm": 1.2          # 可选：FDM 简化壳层模型壳厚
    }

几何来源优先级：项目版本的 STEP（build123d/OCCT B-rep 实测）> STL（trimesh 网格）>
请求体里的 ``measurement``；同时提供时以 STEP 为准并记录一致性。
缺必要几何输入（既没有可用 project 版本的 STEP/STL，也没有含 volume/bbox 的
measurement）时诚实返回 **422 MISSING_GEOMETRY_INPUT**，绝不用假数字凑报告。

现有端点（``ais.server`` / ``ais.api_v2_contract`` / ``ais.api_drawing``）不受影响。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.engineering import PROCESS_IDS, analyze, get_material, materials_document


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


class AnalyzeIn(BaseModel):
    material_id: str | None = Field(default=None, max_length=80)
    process: str = Field(default="auto", max_length=40)
    measurement: dict[str, Any] | None = None
    part_spec: dict[str, Any] | None = None
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    infill_fraction: float | None = None
    fdm_shell_thickness_mm: float | None = None


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def measurement_has_geometry(m: Any) -> bool:
    """True when a measurement dict carries at least a positive volume or a positive bbox."""
    if not isinstance(m, dict):
        return False
    vol = m.get("volume_mm3", m.get("volume"))
    if _is_num(vol) and float(vol) > 0:
        return True
    bbox = m.get("bbox_size_mm", m.get("bbox_size"))
    if isinstance(bbox, (list, tuple)) and len(bbox) == 3 and all(_is_num(x) and float(x) > 0 for x in bbox):
        return True
    return False


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def build_engineering_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2/engineering", tags=["engineering-advisor"])

    @api.get("/materials")
    def get_materials() -> JSONResponse:
        return JSONResponse(status_code=200, content=materials_document())

    @api.post("/analyze")
    def analyze_part(payload: AnalyzeIn, request: Request) -> JSONResponse:
        process = payload.process if payload.process not in (None, "") else "auto"
        if process not in PROCESS_IDS:
            return _error(
                422,
                "INVALID_PROCESS",
                f"invalid process {payload.process!r}; allowed: {list(PROCESS_IDS)}",
            )
        if payload.material_id is not None and get_material(payload.material_id) is None:
            return _error(
                422,
                "UNKNOWN_MATERIAL",
                f"unknown material_id {payload.material_id!r}; GET /api/v2/engineering/materials lists valid ids",
            )

        measurement = payload.measurement
        part_spec = payload.part_spec
        step_path: str | None = None
        stl_path: str | None = None

        # Optional reference to a stored project version's STEP/STL (whitelisted artifact paths only)
        if payload.project_id is not None or payload.version is not None:
            if not payload.project_id or payload.version is None:
                return _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
            store = getattr(request.app.state, "store", None)
            if store is None:
                return _error(503, "STORE_UNAVAILABLE", "project store is not configured")
            pid = payload.project_id
            if not store.project_exists(pid):
                return _error(404, "PROJECT_NOT_FOUND", f"project {pid!r} not found")
            version = int(payload.version)
            if version < 1 or not store.version_exists(pid, version):
                return _error(404, "VERSION_NOT_FOUND", f"version v{version} not found in project {pid!r}")
            try:
                step_p = store.artifact_path(pid, version, "step")
                stl_p = store.artifact_path(pid, version, "stl")
                measure_p = store.artifact_path(pid, version, "measure")
                spec_p = store.artifact_path(pid, version, "spec")
            except ValueError as exc:  # pragma: no cover - whitelisted kinds, defensive
                return _error(400, "INVALID_ARTIFACT_REQUEST", str(exc))
            if step_p.is_file():
                step_path = str(step_p)
            if stl_p.is_file():
                stl_path = str(stl_p)
            if measurement is None and measure_p.is_file():
                measurement = _read_json(measure_p)
            if part_spec is None and spec_p.is_file():
                part_spec = _read_json(spec_p)

        if not (step_path or stl_path or measurement_has_geometry(measurement)):
            return _error(
                422,
                "MISSING_GEOMETRY_INPUT",
                "缺必要几何输入：请提供含 volume/bbox_size 的 measurement、"
                "或用 project_id+version 引用已有版本的 part.step / part.stl；"
                "part_spec 仅声明参数，不能替代实际几何。",
                provided={
                    "measurement": payload.measurement is not None,
                    "part_spec": payload.part_spec is not None,
                    "project_reference": payload.project_id is not None,
                },
            )

        kwargs: dict[str, Any] = {
            "measurement": measurement,
            "material_id": payload.material_id,
            "process": process,
            "part_spec": part_spec,
            "step_path": step_path,
            "stl_path": stl_path,
            "sandbox_config": getattr(request.app.state, "sandbox_config", None),
        }
        if payload.infill_fraction is not None:
            kwargs["infill_fraction"] = payload.infill_fraction
        if payload.fdm_shell_thickness_mm is not None:
            kwargs["fdm_shell_thickness_mm"] = payload.fdm_shell_thickness_mm

        try:
            report = analyze(**kwargs)
        except ValueError as exc:
            msg = str(exc)
            if "infill_fraction" in msg or "fdm_shell_thickness_mm" in msg:
                return _error(422, "INVALID_PARAMETER", msg)
            if "unknown material_id" in msg:
                return _error(422, "UNKNOWN_MATERIAL", msg)
            if "invalid process" in msg:
                return _error(422, "INVALID_PROCESS", msg)
            if "does not exist" in msg or "failed to load" in msg:
                return _error(422, "GEOMETRY_LOAD_FAILED", msg)
            return _error(422, "INVALID_REQUEST", msg)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "ENGINEERING_ANALYSIS_ERROR", f"{type(exc).__name__}: {exc}")

        return JSONResponse(status_code=200, content=report)

    return api


__all__ = ["AnalyzeIn", "build_engineering_router", "measurement_has_geometry"]
