"""HTTP API for Phase 2 模块 E：AI 工程设计顾问（Engineering Advisor）MVP + 选项 B 第五棒补齐。

Mounted by ``ais.server.create_app`` under ``/api/v2/engineering``:

  GET  /api/v2/engineering/materials        材料密度与机械参考库（典型参考值）
  POST /api/v2/engineering/analyze          真实几何工程计算与制造性检查报告
                                            （可选 mating_parts / include_estimates /
                                             load_case / cost_quantity，默认保持旧行为）
  POST /api/v2/engineering/cost-estimate    透明参数化成本参考估算（FDM / CNC）
                                            is_estimate=true、basis=parametric_reference_model、
                                            currency=CNY、强制 disclaimer；非实时报价
  POST /api/v2/engineering/analytical-stress 一阶材料力学解析应力参考（非 3D 有限元）
                                            status=analytical_estimate、solver=analytical_beam_theory
  GET  /api/v2/engineering/fea-status       本机 FEA 求解器诚实探测（shutil.which）

POST /api/v2/engineering/analyze 请求体（JSON）::

    {
      "material_id": "aluminum_6061_t6",     # 可选；未知 id → 422 UNKNOWN_MATERIAL
      "process": "auto",                     # auto | fdm_3d_print | cnc_milling
      "measurement": {...},                  # 可选：实测 measurement（measure.json 形状）
      "part_spec": {...},                    # 可选：PartSpec（声明壁厚/孔径/圆角参数）
      "project_id": "prj_xxx", "version": 1, # 可选：引用已有项目版本的 part.step / part.stl
      "infill_fraction": 0.2,                # 可选：FDM 填充估算（默认 0.2）
      "fdm_shell_thickness_mm": 1.2,         # 可选：FDM 简化壳层模型壳厚
      "mating_parts": [                      # 可选：配对零件；提供后 interference_check 真实联动
        {"part_id": "mate1", "project_id": "prj_y", "version": 1,
         "transform": {"translation": [35, 0, 0], "rotation_deg": [0, 0, 0]}}
      ],
      "include_estimates": false,            # 可选：true 时给参数化成本参考估算
      "load_case": {...},                    # 可选：显式解析载荷工况 → 一阶解析应力参考
      "cost_quantity": 1                     # 可选：成本估算批量（≥1）
    }

配对零件几何来源（安全：绝不越权读任意路径）：
  * ``project_id + version`` → 从 ProjectStore 白名单产物（part.step / part.stl）解析；
  * 直接给 ``step_path`` / ``stl_path`` → 必须是绝对路径、无控制字符/无 ``..`` 段，
    且解析后落在允许根目录白名单内（``app.state.export_allowed_roots`` >
    环境变量 ``AIS_EXPORT_ALLOWED_ROOTS`` > 服务器 ``data_dir``）；越界 403
    ``PATH_NOT_ALLOWED``，穿越 400 ``PATH_TRAVERSAL_DETECTED``，不存在 404 ``FILE_NOT_FOUND``。
  * 字符串条目：像 ``.step/.stp/.stl`` 路径的按路径校验；否则视为零件名（无几何 → 诚实 unavailable）。

错误信封与既有端点一致：``{"ok": false, "error": {"code", "message", ...}}``。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from ais.engineering import (
    PROCESS_IDS,
    analyze,
    compute_analytical_stress,
    estimate_cost,
    get_material,
    materials_document,
    probe_fea_solvers,
    resolve_process,
)
from ais.engineering.advisor import _build_geometry, _norm_measurement
from ais.engineering.errors import EngineeringInputError

ALLOWED_ROOTS_ENV = "AIS_EXPORT_ALLOWED_ROOTS"
MAX_PATH_LEN = 1024
STEP_SUFFIXES = (".step", ".stp")
STL_SUFFIXES = (".stl",)

_CODE_STATUS: dict[str, int] = {
    "PATH_NOT_ALLOWED": 403,
    "INVALID_PATH": 400,
    "PATH_TRAVERSAL_DETECTED": 400,
    "FILE_NOT_FOUND": 404,
    "PROJECT_NOT_FOUND": 404,
    "VERSION_NOT_FOUND": 404,
    "GEOMETRY_NOT_FOUND": 404,
    "STORE_UNAVAILABLE": 503,
}


def _error(status_code: int, code: str, message: str, **extra: Any) -> JSONResponse:
    body: dict[str, Any] = {"ok": False, "error": {"code": code, "message": message}}
    if extra:
        body["error"].update(extra)
    return JSONResponse(status_code=status_code, content=body)


def _error_from_input(exc: EngineeringInputError) -> JSONResponse:
    return _error(_CODE_STATUS.get(exc.code, 422), exc.code, str(exc))


class AnalyzeIn(BaseModel):
    material_id: str | None = Field(default=None, max_length=80)
    process: str = Field(default="auto", max_length=40)
    measurement: dict[str, Any] | None = None
    part_spec: dict[str, Any] | None = None
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    infill_fraction: float | None = None
    fdm_shell_thickness_mm: float | None = None
    mating_parts: list[dict[str, Any] | str] | None = None
    include_estimates: bool = False
    load_case: dict[str, Any] | None = None
    cost_quantity: int = 1


class CostEstimateIn(BaseModel):
    process: str = Field(default="auto", max_length=40)
    material_id: str = Field(max_length=80)
    volume_mm3: float | None = None
    surface_area_mm2: float | None = None
    bbox_size_mm: list[float] | None = None
    measurement: dict[str, Any] | None = None
    project_id: str | None = Field(default=None, max_length=64)
    version: int | None = None
    infill_fraction: float | None = None
    shell_thickness_mm: float | None = None
    quantity: int = 1
    setup_count: int | None = None
    currency: str = Field(default="CNY", max_length=8)


class AnalyticalStressIn(BaseModel):
    load_case: dict[str, Any] | None = None
    material_id: str | None = Field(default=None, max_length=80)
    # 扁平别名（未包在 load_case 里时使用）
    type: str | None = Field(default=None, max_length=60)
    load_n: float | None = None
    length_mm: float | None = None
    section: dict[str, Any] | None = None
    direction: str | None = Field(default=None, max_length=20)
    youngs_modulus_mpa: float | None = None
    yield_strength_mpa: float | None = None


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


# --------------------------------------------------------------------------- #
# Path whitelist (same policy as ais/api_export.py; never reads arbitrary paths)
# --------------------------------------------------------------------------- #
def _allowed_roots(request: Request) -> list[Path]:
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
        except OSError:  # pragma: no cover - defensive
            continue
    return resolved


def _validate_path_text(value: Any, field: str) -> str:
    """Protocol-level path text validation (no filesystem access; message never echoes the path)."""
    if not isinstance(value, str) or not value.strip():
        raise EngineeringInputError("INVALID_PATH", f"{field} must be a non-empty absolute path string")
    if len(value) > MAX_PATH_LEN:
        raise EngineeringInputError("INVALID_PATH", f"{field} exceeds {MAX_PATH_LEN} characters")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise EngineeringInputError("PATH_TRAVERSAL_DETECTED", f"{field} contains control characters")
    parts = re.split(r"[\\/]+", value)
    if ".." in parts:
        raise EngineeringInputError("PATH_TRAVERSAL_DETECTED", f"{field} contains a '..' traversal segment")
    if not (value.startswith("/") or re.match(r"^[A-Za-z]:[\\/]", value) or value.startswith("\\\\")):
        raise EngineeringInputError("INVALID_PATH", f"{field} must be an absolute path")
    return value


def _resolve_allowed_path(request: Request, value: Any, field: str) -> Path:
    text = _validate_path_text(value, field)
    try:
        candidate = Path(text).resolve()
    except OSError:  # pragma: no cover - defensive
        raise EngineeringInputError("INVALID_PATH", f"{field} cannot be resolved") from None
    roots = _allowed_roots(request)
    inside = any(candidate == root or root in candidate.parents for root in roots)
    if not inside:
        raise EngineeringInputError(
            "PATH_NOT_ALLOWED",
            f"{field} is outside the allowed roots (whitelist via {ALLOWED_ROOTS_ENV} or app.state.export_allowed_roots)",
        )
    return candidate


# --------------------------------------------------------------------------- #
# Project store helpers
# --------------------------------------------------------------------------- #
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


def _resolve_mating_parts(
    request: Request, entries: list[Any] | None
) -> tuple[list[dict[str, Any]] | None, JSONResponse | None]:
    """Resolve/validate mating_parts for the analyze endpoint (whitelist-guarded)."""
    if entries is None:
        return None, None
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(entries):
        field = f"mating_parts[{idx}]"
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                return None, _error(422, "INVALID_MATING_PART", f"{field} must not be an empty string")
            low = text.lower()
            if low.endswith(STEP_SUFFIXES) or low.endswith(STL_SUFFIXES):
                item: dict[str, Any] = {"part_id": f"mate_{idx + 1}"}
                item["stl_path" if low.endswith(STL_SUFFIXES) else "step_path"] = text
            else:
                out.append({"part_id": f"mate_{idx + 1}", "name": text})
                continue
        elif isinstance(entry, dict):
            item = dict(entry)
            pid = item.get("project_id")
            ver = item.get("version")
            if pid is not None or ver is not None:
                if pid is None or ver is None:
                    return None, _error(422, "INVALID_PROJECT_REFERENCE", f"{field}: project_id 和 version 必须同时提供")
                arts, err = _resolve_project_artifacts(request, str(pid), ver)
                if err is not None:
                    return None, err
                assert arts is not None
                if item.get("step_path") is None and arts["step_path"] is not None:
                    item["step_path"] = arts["step_path"]
                if item.get("stl_path") is None and arts["stl_path"] is not None:
                    item["stl_path"] = arts["stl_path"]
                if item.get("step_path") is None and item.get("stl_path") is None:
                    return None, _error(
                        404, "GEOMETRY_NOT_FOUND",
                        f"{field}: project {pid!r} version v{ver} has no stored part.step / part.stl artifact",
                    )
                item.pop("project_id", None)
                item.pop("version", None)
            item.setdefault("part_id", f"mate_{idx + 1}")
        else:
            return None, _error(422, "INVALID_MATING_PART", f"{field} must be an object or string")

        for key in ("step_path", "stl_path"):
            if item.get(key) is not None:
                try:
                    p = _resolve_allowed_path(request, item[key], f"{field}.{key}")
                except EngineeringInputError as exc:
                    return None, _error_from_input(exc)
                if not p.is_file():
                    return None, _error(
                        404, "FILE_NOT_FOUND", f"{field}.{key} file not found: {Path(str(item[key])).name}"
                    )
                item[key] = str(p)
        out.append(item)
    return out, None


def build_engineering_router() -> APIRouter:
    api = APIRouter(prefix="/api/v2/engineering", tags=["engineering-advisor"])

    @api.get("/materials")
    def get_materials() -> JSONResponse:
        return JSONResponse(status_code=200, content=materials_document())

    @api.get("/fea-status")
    def get_fea_status() -> JSONResponse:
        return JSONResponse(status_code=200, content=probe_fea_solvers())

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
        if isinstance(payload.cost_quantity, bool) or payload.cost_quantity is None or payload.cost_quantity < 1:
            return _error(422, "INVALID_PARAMETER", f"cost_quantity must be an integer >= 1, got {payload.cost_quantity!r}")

        measurement = payload.measurement
        part_spec = payload.part_spec
        step_path: str | None = None
        stl_path: str | None = None

        # Optional reference to a stored project version's STEP/STL (whitelisted artifact paths only)
        if payload.project_id is not None or payload.version is not None:
            if not payload.project_id or payload.version is None:
                return _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
            arts, err = _resolve_project_artifacts(request, payload.project_id, payload.version)
            if err is not None:
                return err
            assert arts is not None
            if arts["step_path"] is not None:
                step_path = arts["step_path"]
            if arts["stl_path"] is not None:
                stl_path = arts["stl_path"]
            store = request.app.state.store
            version = int(payload.version)
            try:
                measure_p = store.artifact_path(payload.project_id, version, "measure")
                spec_p = store.artifact_path(payload.project_id, version, "spec")
            except ValueError as exc:  # pragma: no cover - whitelisted kinds, defensive
                return _error(400, "INVALID_ARTIFACT_REQUEST", str(exc))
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

        mating_parts, mtg_err = _resolve_mating_parts(request, payload.mating_parts)
        if mtg_err is not None:
            return mtg_err

        kwargs: dict[str, Any] = {
            "measurement": measurement,
            "material_id": payload.material_id,
            "process": process,
            "part_spec": part_spec,
            "step_path": step_path,
            "stl_path": stl_path,
            "sandbox_config": getattr(request.app.state, "sandbox_config", None),
            "mating_parts": mating_parts,
            "include_estimates": bool(payload.include_estimates),
            "load_case": payload.load_case,
            "cost_quantity": int(payload.cost_quantity),
        }
        if payload.infill_fraction is not None:
            kwargs["infill_fraction"] = payload.infill_fraction
        if payload.fdm_shell_thickness_mm is not None:
            kwargs["fdm_shell_thickness_mm"] = payload.fdm_shell_thickness_mm

        try:
            report = analyze(**kwargs)
        except EngineeringInputError as exc:
            return _error_from_input(exc)
        except ValueError as exc:
            msg = str(exc)
            if "infill_fraction" in msg or "fdm_shell_thickness_mm" in msg or "cost_quantity" in msg:
                return _error(422, "INVALID_PARAMETER", msg)
            if "unknown material_id" in msg:
                return _error(422, "UNKNOWN_MATERIAL", msg)
            if "invalid process" in msg.lower():
                return _error(422, "INVALID_PROCESS", msg)
            if "does not exist" in msg or "failed to load" in msg:
                return _error(422, "GEOMETRY_LOAD_FAILED", msg)
            if "mating" in msg.lower():
                return _error(422, "INVALID_MATING_PART", msg)
            return _error(422, "INVALID_REQUEST", msg)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "ENGINEERING_ANALYSIS_ERROR", f"{type(exc).__name__}: {exc}")

        return JSONResponse(status_code=200, content=report)

    @api.post("/cost-estimate")
    def cost_estimate_endpoint(payload: CostEstimateIn, request: Request) -> JSONResponse:
        material = get_material(payload.material_id)
        if material is None:
            return _error(
                422,
                "UNKNOWN_MATERIAL",
                f"unknown material_id {payload.material_id!r}; GET /api/v2/engineering/materials lists valid ids",
            )
        try:
            resolved, _basis = resolve_process(payload.process if payload.process not in (None, "") else "auto", material)
        except ValueError as exc:
            return _error(422, "INVALID_PROCESS", str(exc))
        if resolved is None:
            return _error(
                422, "INVALID_PROCESS", f"cannot resolve process from {payload.process!r}; specify fdm_3d_print or cnc_milling"
            )

        volume = payload.volume_mm3
        surface = payload.surface_area_mm2
        bbox: list[float] | None = list(payload.bbox_size_mm) if payload.bbox_size_mm is not None else None
        if payload.measurement is not None:
            nm = _norm_measurement(payload.measurement)
            if volume is None:
                volume = nm.get("volume_mm3")
            if surface is None:
                surface = nm.get("surface_area_mm2")
            if bbox is None:
                bbox = nm.get("bbox_size_mm")

        if payload.project_id is not None or payload.version is not None:
            if not payload.project_id or payload.version is None:
                return _error(422, "INVALID_PROJECT_REFERENCE", "project_id 和 version 必须同时提供")
            arts, err = _resolve_project_artifacts(request, payload.project_id, payload.version)
            if err is not None:
                return err
            assert arts is not None
            if arts["step_path"] is None and arts["stl_path"] is None:
                return _error(
                    404, "GEOMETRY_NOT_FOUND",
                    f"project {payload.project_id!r} version v{payload.version} has no stored part.step / part.stl artifact",
                )
            try:
                geom = _build_geometry(
                    step_path=arts["step_path"],
                    stl_path=arts["stl_path"],
                    measurement=payload.measurement,
                    sandbox_config=getattr(request.app.state, "sandbox_config", None),
                )
            except ValueError as exc:
                return _error(422, "GEOMETRY_LOAD_FAILED", str(exc))
            if geom.get("status") == "ok":
                if volume is None and geom.get("volume_mm3") is not None:
                    volume = float(geom["volume_mm3"])
                if surface is None and geom.get("surface_area_mm2") is not None:
                    surface = float(geom["surface_area_mm2"])
                if bbox is None and geom.get("bbox_size_mm") is not None:
                    bbox = [float(x) for x in geom["bbox_size_mm"]]

        if volume is None:
            return _error(
                422,
                "MISSING_GEOMETRY_INPUT",
                "缺 volume_mm3：请提供 volume_mm3、含体积的 measurement，或 project_id+version 引用已有几何。",
            )

        try:
            result = estimate_cost(
                process=resolved,
                material_id=payload.material_id,
                volume_mm3=volume,
                bbox_size_mm=bbox,
                surface_area_mm2=surface,
                infill_fraction=payload.infill_fraction,
                shell_thickness_mm=payload.shell_thickness_mm,
                quantity=payload.quantity,
                setup_count=payload.setup_count if payload.setup_count is not None else 1,
                currency=payload.currency,
            )
        except EngineeringInputError as exc:
            return _error_from_input(exc)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "COST_ESTIMATE_ERROR", f"{type(exc).__name__}: {exc}")
        return JSONResponse(status_code=200, content=result)

    @api.post("/analytical-stress")
    def analytical_stress_endpoint(payload: AnalyticalStressIn) -> JSONResponse:
        if payload.load_case is not None:
            load_case: dict[str, Any] = dict(payload.load_case)
            if payload.material_id is not None and load_case.get("material_id") is None:
                load_case["material_id"] = payload.material_id
        else:
            load_case = {
                k: v
                for k, v in payload.model_dump(exclude_none=True).items()
                if k not in ("load_case", "material_id")
            }
            if payload.material_id is not None:
                load_case["material_id"] = payload.material_id
        if not load_case:
            return _error(
                422,
                "MISSING_LOAD_CASE",
                "请提供 load_case（type/load_n/length_mm/section 与 material_id 或材料参数），或用扁平字段给同样内容。",
            )
        try:
            report = compute_analytical_stress(load_case, material_id=payload.material_id)
        except EngineeringInputError as exc:
            return _error_from_input(exc)
        except Exception as exc:  # pragma: no cover - defensive
            return _error(500, "ANALYTICAL_STRESS_ERROR", f"{type(exc).__name__}: {exc}")
        return JSONResponse(status_code=200, content=report)

    return api


__all__ = [
    "ALLOWED_ROOTS_ENV",
    "AnalyzeIn",
    "AnalyticalStressIn",
    "CostEstimateIn",
    "build_engineering_router",
    "measurement_has_geometry",
]
