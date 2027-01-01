"""Phase 2 模块 E：AI 工程设计顾问 MVP —— 真实几何工程计算与制造性检查器。

规范约束（用户总规范 模块 E）：
    「对于需要精确计算的项目，必须调用实际计算或仿真工具。所有分析都应显示
    依据、假设和不确定性。」

本模块做什么（全部真实计算，零假数据）：
  * 几何输入优先级：``step_path``（build123d/OCCT B-rep 实测，复用
    ``ais.engines.build123d_adapter.Build123dAdapter.measure``）→ ``stl_path``
    （trimesh 网格实测：体积/表面积/包围盒/质心/水密性/悬垂面）→ 调用方传入的
    实测 ``measurement``（如 ``measure.json``）。STEP 与 STL 同时给出时以 STEP
    为准并记录两者一致性；缺几何时诚实 ``unavailable``，绝不编造 ``[0,0,0]``。
  * 质量估算：``mass_g = volume_cm3 × density_g_cm3``，给典型值 + 密度区间
    的 min/max；FDM 工艺额外区分「100% 实心」与「典型 20% 填充」简化估算区间，
    并写明模型假设（非切片结果）。
  * 质心与包络检查：直接取真实 B-rep / 网格质心；无几何数据则 unavailable。
  * FDM 打印适配检查：常见桌面机 220×220×250 mm 包络、薄壁/细特征、悬垂/支撑
    风险（有 STL 网格面法向分析则实测，否则诚实 ``not_checked_yet``）、小孔缩孔提示。
  * CNC 加工适配检查：包络、深孔径比（depth/diameter > 4 提示排屑/钻头偏斜）、
    内角圆角提醒（无圆角则提醒立铣刀半径限制）、多面装夹提示。
  * 选项 B 第五棒补齐的 3 项（默认单件调用保持旧行为与旧文案，100% 向后兼容）：
      - ``interference_check``：传入 ``mating_parts`` 时真实联动
        ``ais.assembly.interference``（AABB + OCCT B-rep 求交/最小距离）；未提供配对
        几何/STL-only/坏文件时诚实 ``unavailable`` + 机器可读 ``reason``。
      - ``cost_estimate``：``include_estimates=True`` 时调用
        ``ais.engineering.cost_estimator`` 公开经验参考参数化估算（is_estimate=true，
        非实时报价）；默认不计算（``reason=cost_estimate_not_requested``）。
      - ``fea_stress``：只读探测本机 FEA 求解器（``shutil.which``）；显式提供
        ``load_case`` 时用一阶材料力学闭式公式给出 ``status="analytical_estimate"``、
        ``solver="analytical_beam_theory"`` 的解析参考（绝不伪装 3D 有限元）；否则
        诚实 ``unavailable`` + ``fea_solver_not_installed`` / ``no_load_case_provided``。
  * 默认（未传 mating_parts / include_estimates / load_case）下三项统一保持
    ``status="unavailable"`` + 原诚实说明文案（向后兼容），仍附机器可读 ``reason``。

每个报告项（item）统一结构::

    {
      "id": str, "title": str,
      "status": "pass" | "warn" | "info" | "unavailable",
      "value": Any | None, "unit": str | None,
      "basis": str,            # 计算依据（公式/工具/数据来源）
      "assumptions": [str],    # 显式假设
      "uncertainty": str,      # 不确定性说明
      "message": str,          # 一句话人话结论
      "details": {...}         # 可选明细
    }
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from ais.engines.cylinders import axis_name as _axis_name
from ais.engineering.cost_estimator import COST_BASIS, COST_DISCLAIMER, estimate_cost
from ais.engineering.errors import EngineeringInputError
from ais.engineering.materials import PROCESS_LABELS, get_material
from ais.engineering.stress import (
    ANALYTICAL_DISCLAIMER,
    ANALYTICAL_SOLVER,
    ANALYTICAL_STATUS,
    compute_analytical_stress,
    probe_fea_solvers,
)

# ---------------------------------------------------------------------------
# 可配置阈值 / 参考基准（全部是「显式写明的假设」，不是标准门限）
# ---------------------------------------------------------------------------
FDM_DESKTOP_BUILD_VOLUME_MM: tuple[float, float, float] = (220.0, 220.0, 250.0)
"""常见桌面 FDM 打印机成型空间参考值 (X×Y×Z mm)，如 Ender-3 系口径；未计边距/裙边。"""
FDM_MIN_WALL_MM: float = 0.8
"""FDM 典型最小可打印壁厚：2 圈 × 0.4 mm 喷嘴线宽。"""
FDM_RECOMMENDED_WALL_MM: float = 1.2
"""FDM 推荐最小壁厚：3 圈 × 0.4 mm 线宽。"""
FDM_SMALL_HOLE_MM: float = 3.0
"""孔径小于约 3 mm 时 FDM 缩孔/椭圆更明显（经验提示阈值）。"""
FDM_OVERHANG_ANGLE_DEG: float = 45.0
"""悬垂角阈值：面法向与竖直方向夹角 > 45° 的向下表面通常需要支撑。"""
FDM_INFILL_DEFAULT: float = 0.20
"""典型 FDM 填充率 20%。"""
FDM_SHELL_THICKNESS_MM: float = 1.2
"""简化壳层模型壳厚（3 圈 × 0.4 mm 线宽，含顶/底层近似）。"""
CNC_REFERENCE_ENVELOPE_MM: tuple[float, float, float] = (500.0, 400.0, 200.0)
"""小型三轴 CNC 参考行程 (X×Y×Z mm)，非特定机型；用于包络超限提醒。"""
CNC_DEEP_HOLE_RATIO: float = 4.0
"""深径比 depth/diameter > 4 提示排屑困难/钻头偏斜（经验值）。"""
CNC_STOCK_MARGIN_MM: float = 5.0
"""估算毛坯/装夹余量：每边 5 mm（假设值）。"""

PROCESS_IDS: tuple[str, ...] = ("auto", "fdm_3d_print", "cnc_milling")
IMPLEMENTED_PROCESSES: tuple[str, ...] = ("fdm_3d_print", "cnc_milling")

NOT_IMPLEMENTED_ITEMS: dict[str, dict[str, str]] = {
    "fea_stress": {
        "title": "应力/变形 FEA 分析",
        "message": "待后续阶段接入真实 FEA 数据源（如 CalculiX/OCCT 求解）；当前模块不给出任何应力、安全系数或变形数字。",
    },
    "interference_check": {
        "title": "装配干涉检查",
        "message": "待后续阶段接入真实装配数据源（多零件装配与干涉检查）；当前单零件 MVP 不做干涉判断。",
    },
    "cost_estimate": {
        "title": "成本/工时报价估算",
        "message": "待后续阶段接入真实报价数据源（加工工时/材料单价）；当前不给出任何成本数字。",
    },
}

_WALL_NAME_RE = re.compile(r"wall|thick|rib|web|skin", re.IGNORECASE)
_HOLE_D_NAME_RE = re.compile(r"^(hole|bore|bolt)(_?(d|diameter|dia))$", re.IGNORECASE)
_FILLET_NAME_RE = re.compile(r"(corner_r|fillet|corner_radius|fillet_r)", re.IGNORECASE)

_STATUSES = ("pass", "warn", "info", "unavailable")
_ALL_STATUSES = _STATUSES + (ANALYTICAL_STATUS,)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _as_float(v: Any) -> float | None:
    return float(v) if _is_num(v) else None


def _as_vec3(v: Any) -> list[float] | None:
    if isinstance(v, (list, tuple)) and len(v) == 3 and all(_is_num(x) for x in v):
        return [float(x) for x in v]
    return None


def _item(
    item_id: str,
    title: str,
    *,
    status: str,
    value: Any = None,
    unit: str | None = None,
    basis: str = "",
    assumptions: Sequence[str] | None = None,
    uncertainty: str = "",
    message: str = "",
    details: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if status not in _ALL_STATUSES:  # pragma: no cover - programming guard
        raise ValueError(f"invalid item status {status!r}")
    out: dict[str, Any] = {
        "id": item_id,
        "title": title,
        "status": status,
        "value": value,
        "unit": unit,
        "basis": basis,
        "assumptions": list(assumptions or []),
        "uncertainty": uncertainty,
        "message": message,
    }
    if details is not None:
        out["details"] = dict(details)
    if extra:
        for k, v in extra.items():
            out[k] = v
    return out


def _unavailable(item_id: str, title: str, message: str, *, basis: str = "", details: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return _item(
        item_id,
        title,
        status="unavailable",
        value=None,
        unit=None,
        basis=basis or "缺少必要输入，未计算",
        assumptions=[],
        uncertainty="不适用（未计算）",
        message=message,
        details=details,
    )


def _spec_parameters(part_spec: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Extract numeric PartSpec parameters as [{name, value, unit}]."""
    out: list[dict[str, Any]] = []
    if not isinstance(part_spec, Mapping):
        return out
    for p in part_spec.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        name = p.get("name")
        val = p.get("value")
        if isinstance(name, str) and _is_num(val):
            out.append({"name": name, "value": float(val), "unit": str(p.get("unit") or "mm")})
    return out


def _spec_features(part_spec: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(part_spec, Mapping):
        return []
    return [dict(f) for f in (part_spec.get("features") or []) if isinstance(f, Mapping)]


# ---------------------------------------------------------------------------
# 真实几何测量
# ---------------------------------------------------------------------------
def _measure_step(step_path: str, sandbox_config: Any | None = None) -> dict[str, Any]:
    """Exact B-rep measurement of a STEP file (re-uses Build123dAdapter.measure)."""
    from ais.engines.build123d_adapter import Build123dAdapter
    from ais.sandbox.base import SandboxConfig

    adapter = Build123dAdapter(sandbox_config or SandboxConfig.from_env())
    mr = adapter.measure(step_path)

    notes = list(mr.notes)
    com: list[float] | None = None
    try:
        from build123d import CenterOf, import_step

        shape = import_step(step_path)
        solids = list(shape.solids())
        total_v = sum(float(s.volume) for s in solids)
        if solids and total_v > 0:
            acc = [0.0, 0.0, 0.0]
            for s in solids:
                v = float(s.volume)
                c = s.center(CenterOf.MASS)
                acc[0] += v * float(c.X)
                acc[1] += v * float(c.Y)
                acc[2] += v * float(c.Z)
            com = [acc[0] / total_v, acc[1] / total_v, acc[2] / total_v]
    except Exception as exc:  # pragma: no cover - engine edge case
        notes.append(f"STEP center_of_mass 计算失败: {type(exc).__name__}: {exc}")

    return {
        "volume_mm3": float(mr.volume),
        "surface_area_mm2": float(mr.area),
        "bbox_size_mm": [float(x) for x in mr.bbox_size],
        "bbox_min_mm": [float(x) for x in mr.bbox_min],
        "bbox_max_mm": [float(x) for x in mr.bbox_max],
        "center_of_mass_mm": com,
        "shape_valid": bool(mr.shape_valid),
        "shells_manifold": bool(mr.shells_manifold),
        "solid_count": int(mr.solid_count),
        "holes": [dict(h) for h in mr.holes],
        "bosses": [dict(b) for b in mr.bosses],
        "fillet_radii": [float(r) for r in mr.fillet_radii],
        "fillet_face_count": int(mr.fillet_face_count),
        "wall": dict(mr.wall),
        "notes": notes,
    }


def _overhang_from_mesh(mesh: Any, angle_deg: float = FDM_OVERHANG_ANGLE_DEG) -> dict[str, Any] | None:
    """Face-normal overhang analysis on a triangle mesh (assumes +Z is build direction)."""
    try:
        import numpy as np

        normals = np.asarray(mesh.face_normals, dtype=float)
        areas = np.asarray(mesh.area_faces, dtype=float)
        tris = np.asarray(mesh.triangles, dtype=float)
        bounds = np.asarray(mesh.bounds, dtype=float)
    except Exception:  # pragma: no cover - defensive
        return None
    if normals.size == 0 or areas.size == 0:
        return None
    z_min = float(bounds[0][2])
    diag = float(np.linalg.norm(bounds[1] - bounds[0]))
    eps = max(1e-4, 1e-6 * diag)
    on_bed = (tris[:, :, 2] <= z_min + eps).all(axis=1)
    cos_thr = math.cos(math.radians(float(angle_deg)))
    down = normals[:, 2] < -cos_thr - 1e-9
    needs = down & ~on_bed
    total_area = float(areas.sum())
    overhang_area = float(areas[needs].sum())
    return {
        "evaluated": True,
        "build_direction": "+Z",
        "threshold_overhang_angle_deg": float(angle_deg),
        "total_area_mm2": round(total_area, 4),
        "overhang_area_mm2": round(overhang_area, 4),
        "overhang_area_fraction": round(overhang_area / total_area, 6) if total_area > 0 else 0.0,
        "overhang_face_count": int(needs.sum()),
        "mesh_face_count": int(len(areas)),
        "basis": "trimesh 三角网格面法向：normal_z < -cos(阈值) 且非贴床面（z≈z_min）计为需支撑悬垂面；假设建模 +Z 为打印方向",
    }


def _measure_stl(stl_path: str) -> dict[str, Any]:
    """Mesh measurement of an STL file via trimesh (volume/area/bbox/COM/watertight/overhang)."""
    import trimesh

    try:
        mesh = trimesh.load(stl_path, force="mesh")
    except Exception as exc:
        raise ValueError(f"failed to load STL {stl_path!r}: {type(exc).__name__}: {exc}") from exc
    if mesh is None or len(getattr(mesh, "faces", [])) == 0:
        raise ValueError(f"STL {stl_path!r} contains no triangles")
    bounds = [[float(x) for x in mesh.bounds[0]], [float(x) for x in mesh.bounds[1]]]
    bbox_size = [bounds[1][i] - bounds[0][i] for i in range(3)]
    watertight = bool(mesh.is_watertight)
    winding = bool(mesh.is_winding_consistent)
    area = float(mesh.area)
    volume = float(mesh.volume) if watertight else None
    com: list[float] | None = None
    if watertight and volume is not None and volume > 0:
        try:
            com = [float(x) for x in mesh.center_mass]
        except Exception:  # pragma: no cover - degenerate mesh
            com = None
    overhang = _overhang_from_mesh(mesh)
    return {
        "volume_mm3": volume,
        "surface_area_mm2": area,
        "bbox_size_mm": bbox_size,
        "bbox_min_mm": bounds[0],
        "bbox_max_mm": bounds[1],
        "center_of_mass_mm": com,
        "watertight": watertight,
        "winding_consistent": winding,
        "faces": int(len(mesh.faces)),
        "vertices": int(len(mesh.vertices)),
        "overhang": overhang,
    }


def _norm_measurement(measurement: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a caller-supplied measurement dict (supports measure.json shape and aliases)."""

    def first_num(*keys: str) -> float | None:
        for k in keys:
            v = measurement.get(k)
            if _is_num(v):
                return float(v)
        return None

    volume = first_num("volume_mm3", "volume")
    area = first_num("surface_area_mm2", "surface_area", "area")
    bbox = _as_vec3(measurement.get("bbox_size_mm", measurement.get("bbox_size")))
    bmin = _as_vec3(measurement.get("bbox_min_mm", measurement.get("bbox_min")))
    bmax = _as_vec3(measurement.get("bbox_max_mm", measurement.get("bbox_max")))
    if bbox is None and bmin is not None and bmax is not None:
        bbox = [bmax[i] - bmin[i] for i in range(3)]
    if bmin is None and bmax is None and bbox is not None:
        # Bounding box size is known but not its offset; COM (if given) stays in whatever
        # frame the caller used. We do NOT invent a bbox_min.
        bmin = None
        bmax = None

    com = _as_vec3(measurement.get("center_of_mass_mm", measurement.get("center_of_mass")))

    holes = [dict(h) for h in (measurement.get("holes") or []) if isinstance(h, Mapping)]
    for h in holes:
        if "axis_name" not in h:
            h["axis_name"] = _axis_name(h.get("axis_dir") or [0.0, 0.0, 1.0])
    bosses = [dict(b) for b in (measurement.get("bosses") or []) if isinstance(b, Mapping)]
    wall = dict(measurement["wall"]) if isinstance(measurement.get("wall"), Mapping) else {}
    fillet_radii = [float(r) for r in (measurement.get("fillet_radii") or []) if _is_num(r) and float(r) > 0]
    shape_valid = measurement.get("shape_valid") if isinstance(measurement.get("shape_valid"), bool) else None
    shells_manifold = (
        measurement.get("shells_manifold") if isinstance(measurement.get("shells_manifold"), bool) else None
    )
    watertight = measurement.get("watertight") if isinstance(measurement.get("watertight"), bool) else None
    if watertight is None and shape_valid is not None and shells_manifold is not None:
        watertight = bool(shape_valid and shells_manifold)
    solid_count = measurement.get("solid_count") if isinstance(measurement.get("solid_count"), int) else None
    return {
        "volume_mm3": volume,
        "surface_area_mm2": area,
        "bbox_size_mm": bbox,
        "bbox_min_mm": bmin,
        "bbox_max_mm": bmax,
        "center_of_mass_mm": com,
        "shape_valid": shape_valid,
        "shells_manifold": shells_manifold,
        "watertight": watertight,
        "solid_count": solid_count,
        "holes": holes,
        "holes_available": "holes" in measurement and isinstance(measurement.get("holes"), list),
        "bosses": bosses,
        "fillet_radii": fillet_radii,
        "wall": wall,
        "notes": [str(n) for n in (measurement.get("notes") or [])],
    }


def _has_geometry_data(norm: Mapping[str, Any] | None) -> bool:
    if not norm:
        return False
    vol = norm.get("volume_mm3")
    bbox = norm.get("bbox_size_mm")
    return bool((vol is not None and vol > 0) or (bbox is not None and all(x > 0 for x in bbox)))


def _build_geometry(
    *,
    step_path: str | None = None,
    stl_path: str | None = None,
    measurement: Mapping[str, Any] | None = None,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    """Build the unified geometry section from STEP / STL / measurement (priority STEP > STL > measurement)."""
    notes: list[str] = []
    consistency: dict[str, Any] = {}
    step: dict[str, Any] | None = None
    stl: dict[str, Any] | None = None
    norm_meas: dict[str, Any] | None = None

    if step_path is not None:
        p = Path(step_path)
        if not p.is_file():
            raise ValueError(f"step_path does not exist: {step_path!r}")
        step = _measure_step(str(p), sandbox_config)
    if stl_path is not None:
        p = Path(stl_path)
        if not p.is_file():
            raise ValueError(f"stl_path does not exist: {stl_path!r}")
        stl = _measure_stl(str(p))
    if measurement is not None:
        if not isinstance(measurement, Mapping):
            raise ValueError("measurement must be a JSON object")
        norm_meas = _norm_measurement(measurement)

    if step is not None and stl is not None and step.get("volume_mm3") and stl.get("volume_mm3"):
        sv, tv = float(step["volume_mm3"]), float(stl["volume_mm3"])
        if sv > 0:
            consistency["step_vs_stl_volume_rel_diff"] = round(abs(tv - sv) / sv, 6)

    if step is None and stl is None and not _has_geometry_data(norm_meas):
        return {
            "status": "unavailable",
            "source": "none",
            "message": "未提供 STEP/STL 几何，也未提供含有效体积或包络的 measurement；不编造任何几何数值（不返回假质心 [0,0,0]）。",
            "volume_mm3": None,
            "volume_cm3": None,
            "surface_area_mm2": None,
            "bbox_size_mm": None,
            "bbox_min_mm": None,
            "bbox_max_mm": None,
            "center_of_mass_mm": None,
            "center_of_mass_basis": None,
            "watertight": None,
            "shape_valid": None,
            "shells_manifold": None,
            "solid_count": None,
            "holes": [],
            "holes_available": False,
            "bosses": [],
            "fillet_radii": [],
            "fillet_face_count": None,
            "wall": {},
            "overhang": None,
            "mesh": None,
            "consistency": consistency,
            "notes": notes,
        }

    geometry: dict[str, Any] = {
        "status": "ok",
        "source": "none",
        "volume_mm3": None,
        "volume_cm3": None,
        "surface_area_mm2": None,
        "bbox_size_mm": None,
        "bbox_min_mm": None,
        "bbox_max_mm": None,
        "center_of_mass_mm": None,
        "center_of_mass_basis": None,
        "watertight": None,
        "shape_valid": None,
        "shells_manifold": None,
        "solid_count": None,
        "holes": [],
        "holes_available": False,
        "bosses": [],
        "fillet_radii": [],
        "fillet_face_count": None,
        "wall": {},
        "overhang": None,
        "mesh": None,
        "consistency": consistency,
        "notes": notes,
    }

    if step is not None:
        geometry["source"] = "step+stl" if stl is not None else "step"
        geometry["volume_mm3"] = step["volume_mm3"]
        geometry["surface_area_mm2"] = step["surface_area_mm2"]
        geometry["bbox_size_mm"] = step["bbox_size_mm"]
        geometry["bbox_min_mm"] = step["bbox_min_mm"]
        geometry["bbox_max_mm"] = step["bbox_max_mm"]
        geometry["center_of_mass_mm"] = step["center_of_mass_mm"]
        if step["center_of_mass_mm"] is not None:
            geometry["center_of_mass_basis"] = (
                "build123d/OCCT STEP B-rep 实体质心（CenterOf.MASS，按体积加权、均匀密度假设）"
            )
        geometry["shape_valid"] = step["shape_valid"]
        geometry["shells_manifold"] = step["shells_manifold"]
        geometry["solid_count"] = step["solid_count"]
        geometry["watertight"] = bool(step["shape_valid"] and step["shells_manifold"] and step["solid_count"] > 0)
        geometry["holes"] = step["holes"]
        geometry["holes_available"] = True
        geometry["bosses"] = step["bosses"]
        geometry["fillet_radii"] = step["fillet_radii"]
        geometry["fillet_face_count"] = step["fillet_face_count"]
        geometry["wall"] = step["wall"]
        notes.extend(step["notes"])
    elif stl is not None:
        geometry["source"] = "stl"
        geometry["volume_mm3"] = stl["volume_mm3"]
        geometry["surface_area_mm2"] = stl["surface_area_mm2"]
        geometry["bbox_size_mm"] = stl["bbox_size_mm"]
        geometry["bbox_min_mm"] = stl["bbox_min_mm"]
        geometry["bbox_max_mm"] = stl["bbox_max_mm"]
        geometry["center_of_mass_mm"] = stl["center_of_mass_mm"]
        if stl["center_of_mass_mm"] is not None:
            geometry["center_of_mass_basis"] = (
                "trimesh STL 网格质心（center_mass，水密网格、均匀密度假设；三角化近似）"
            )
        geometry["watertight"] = stl["watertight"]
        geometry["solid_count"] = 1 if stl["watertight"] else None
        geometry["holes_available"] = False
        geometry["mesh"] = {
            "watertight": stl["watertight"],
            "winding_consistent": stl["winding_consistent"],
            "faces": stl["faces"],
            "vertices": stl["vertices"],
            "volume_mm3": stl["volume_mm3"],
            "surface_area_mm2": stl["surface_area_mm2"],
        }
        notes.append("仅提供 STL 网格：体积/质心为三角化近似，无法做精确 B-rep 孔/壁厚识别（需 STEP）")
    else:  # measurement only
        assert norm_meas is not None
        geometry["source"] = "measurement"
        geometry["volume_mm3"] = norm_meas["volume_mm3"]
        geometry["surface_area_mm2"] = norm_meas["surface_area_mm2"]
        geometry["bbox_size_mm"] = norm_meas["bbox_size_mm"]
        geometry["bbox_min_mm"] = norm_meas["bbox_min_mm"]
        geometry["bbox_max_mm"] = norm_meas["bbox_max_mm"]
        geometry["center_of_mass_mm"] = norm_meas["center_of_mass_mm"]
        if norm_meas["center_of_mass_mm"] is not None:
            geometry["center_of_mass_basis"] = "调用方 measurement 提供的 center_of_mass（未由本模块重算）"
        geometry["shape_valid"] = norm_meas["shape_valid"]
        geometry["shells_manifold"] = norm_meas["shells_manifold"]
        geometry["solid_count"] = norm_meas["solid_count"]
        geometry["watertight"] = norm_meas["watertight"]
        geometry["holes"] = norm_meas["holes"]
        geometry["holes_available"] = bool(norm_meas["holes_available"])
        geometry["bosses"] = norm_meas["bosses"]
        geometry["fillet_radii"] = norm_meas["fillet_radii"]
        geometry["wall"] = norm_meas["wall"]
        notes.extend(norm_meas["notes"])

    # STL mesh richness (overhang / watertight cross-check) when STEP was authoritative
    if stl is not None and step is not None:
        geometry["overhang"] = stl["overhang"]
        geometry["mesh"] = {
            "watertight": stl["watertight"],
            "winding_consistent": stl["winding_consistent"],
            "faces": stl["faces"],
            "vertices": stl["vertices"],
            "volume_mm3": stl["volume_mm3"],
            "surface_area_mm2": stl["surface_area_mm2"],
        }
        if not stl["watertight"]:
            notes.append("STL 网格不水密：网格体积/悬垂结果仅供参考")
    elif stl is not None:
        geometry["overhang"] = stl["overhang"]

    # Supplied measurement vs re-measured STEP consistency
    if norm_meas is not None and step is not None and _has_geometry_data(norm_meas):
        mv, sv = norm_meas.get("volume_mm3"), step.get("volume_mm3")
        if mv is not None and sv:
            consistency["measurement_vs_step_volume_rel_diff"] = round(abs(mv - sv) / sv, 6)
        mb, sb = norm_meas.get("bbox_size_mm"), step.get("bbox_size_mm")
        if mb is not None and sb is not None:
            consistency["measurement_vs_step_bbox_max_abs_diff_mm"] = round(
                max(abs(mb[i] - sb[i]) for i in range(3)), 6
            )

    if geometry["volume_mm3"] is not None:
        geometry["volume_cm3"] = float(geometry["volume_mm3"]) / 1000.0

    return geometry


# ---------------------------------------------------------------------------
# 工艺判定
# ---------------------------------------------------------------------------
def resolve_process(process: str | None, material: Mapping[str, Any] | None) -> tuple[str | None, str]:
    """Resolve requested process ('auto' | 'fdm_3d_print' | 'cnc_milling') to a concrete process.

    Returns ``(resolved_or_None, basis)``. Raises ValueError for unknown process ids.
    """
    proc = "auto" if process in (None, "") else str(process)
    if proc not in PROCESS_IDS:
        raise ValueError(f"invalid process {process!r}; allowed: {list(PROCESS_IDS)}")
    if proc != "auto":
        return proc, f"调用方显式指定工艺 {proc}"
    if material is None:
        return None, "process=auto 但未提供材料，无法自动判定工艺（未执行工艺适配检查）"
    procs = list(material.get("typical_processes") or [])
    for candidate in ("fdm_3d_print", "cnc_milling"):
        if candidate in procs:
            return candidate, f"process=auto：材料 {material['id']} 的典型工艺为 {candidate}（{PROCESS_LABELS.get(candidate, candidate)}）"
    return None, f"process=auto：材料 {material['id']} 未标注可自动判定的典型工艺（{procs}）"


# ---------------------------------------------------------------------------
# 通用报告项
# ---------------------------------------------------------------------------
def _mass_item(
    geometry: Mapping[str, Any],
    material: Mapping[str, Any] | None,
    resolved_process: str | None,
    *,
    infill_fraction: float,
    shell_thickness_mm: float,
) -> dict[str, Any]:
    title = "质量估算"
    vol_mm3 = geometry.get("volume_mm3")
    if geometry.get("status") != "ok" or vol_mm3 is None or float(vol_mm3) <= 0:
        return _unavailable(item_id="mass_g", title=title, message="缺少有效体积（未提供 STEP/STL，measurement 也无 volume），无法估算质量。")
    if material is None:
        return _unavailable(
            item_id="mass_g",
            title=title,
            message="未提供有效 material_id（或 material_id 未知），无法估算质量；不猜测材料密度。",
            details={"volume_cm3": round(float(vol_mm3) / 1000.0, 6)},
        )

    vol_cm3 = float(vol_mm3) / 1000.0
    rho = float(material["density_g_cm3"])
    lo, hi = (float(x) for x in material["density_range_g_cm3"])
    typical = vol_cm3 * rho
    min_g = vol_cm3 * lo
    max_g = vol_cm3 * hi
    source_text = {
        "step": "STEP B-rep 实测体积",
        "step+stl": "STEP B-rep 实测体积（STL 仅作交叉核对）",
        "stl": "STL 三角网格体积（三角化近似）",
        "measurement": "调用方 measurement 提供的体积",
    }.get(str(geometry.get("source")), str(geometry.get("source")))

    basis = (
        f"mass_g = volume_cm3 × density_g_cm3 = {vol_cm3:.4f} cm³ × {rho} g/cm³ = {typical:.3f} g"
        f"（体积来源：{source_text}；密度来源：材料库 {material['id']} 典型参考值）"
    )
    assumptions = [
        "均匀密度、实心无内部缺陷/孔隙（100% 实心按实体体积计）",
        f"密度取 {material['name']} 典型参考值 {rho} g/cm³（材料库 id={material['id']}）",
        "典型参考值，实际批号有波动；未计加工余量、倒角/表面处理增重、装配附件",
    ]
    uncertainty = (
        f"密度区间 [{lo:g}, {hi:g}] g/cm³ → 质量区间 [{min_g:.3f}, {max_g:.3f}] g"
        f"（半宽约 ±{(hi - lo) / 2.0 / rho * 100.0:.1f}%）"
    )
    details: dict[str, Any] = {
        "volume_mm3": round(float(vol_mm3), 4),
        "volume_cm3": round(vol_cm3, 6),
        "density_g_cm3": rho,
        "density_range_g_cm3": [lo, hi],
        "typical_g": round(typical, 4),
        "range_g": [round(min_g, 4), round(max_g, 4)],
        "volume_source": source_text,
        "material_id": material["id"],
    }
    message = f"典型质量约 {typical:.2f} g（密度区间对应 {min_g:.2f}–{max_g:.2f} g）。"

    if resolved_process == "fdm_3d_print":
        area = geometry.get("surface_area_mm2")
        fdm_est: dict[str, Any] = {
            "solid_100pct": {
                "typical_g": round(typical, 4),
                "range_g": [round(min_g, 4), round(max_g, 4)],
                "assumption": "100% 实心：按实体体积 × 材料密度",
            }
        }
        infill_pct = int(round(infill_fraction * 100))
        if area is not None and float(area) > 0:
            shell_vol = min(float(vol_mm3), float(area) * float(shell_thickness_mm))
            core_vol = max(0.0, float(vol_mm3) - shell_vol)
            eff_vol = shell_vol + float(infill_fraction) * core_vol
            eff_cm3 = eff_vol / 1000.0
            inf_typ, inf_min, inf_max = eff_cm3 * rho, eff_cm3 * lo, eff_cm3 * hi
            fdm_est["infill_estimate"] = {
                "infill_fraction": float(infill_fraction),
                "shell_thickness_mm": float(shell_thickness_mm),
                "effective_volume_cm3": round(eff_cm3, 6),
                "typical_g": round(inf_typ, 4),
                "range_g": [round(inf_min, 4), round(inf_max, 4)],
                "assumption": (
                    f"简化壳层模型：壳层体积 ≈ surface_area × {shell_thickness_mm:g} mm（默认 3 圈 × 0.4 mm 线宽，上限=实体体积），"
                    f"芯部按 {infill_fraction:.0%} 填充；不是切片结果"
                ),
            }
            assumptions.append(
                f"FDM 工艺另给 {infill_pct}% 填充估算：壳厚 {shell_thickness_mm:g} mm，芯部 {infill_fraction:.0%} 填充（简化壳层模型，非切片）"
            )
            uncertainty += (
                f"；FDM {infill_pct}% 填充估算区间 [{inf_min:.2f}, {inf_max:.2f}] g（典型 {inf_typ:.2f} g），"
                "实际切片受壁数/顶底层/填充图案/支撑影响通常再差 ±15–30%"
            )
            details["fdm_estimates"] = fdm_est
            message += f" FDM {infill_pct}% 填充估算约 {inf_typ:.2f} g（{inf_min:.2f}–{inf_max:.2f} g），100% 实心约 {typical:.2f} g。"
        else:
            fdm_est["infill_estimate"] = None
            assumptions.append("缺少表面积，无法做 FDM 填充估算（仅给出 100% 实心质量）")
            details["fdm_estimates"] = fdm_est
            message += " 缺少表面积，未做 FDM 填充估算。"

    return _item(
        "mass_g",
        title,
        status="info",
        value=round(typical, 4),
        unit="g",
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=message,
        details=details,
    )


def _com_item(geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "质心（Center of Mass）"
    com = geometry.get("center_of_mass_mm")
    if geometry.get("status") != "ok" or com is None:
        return _unavailable(
            item_id="center_of_mass",
            title=title,
            message="无真实几何/质心数据（仅给 measurement 且不含质心字段，或未给 STEP/STL）；不编造 [0,0,0]。",
            details={"not_fabricated": True},
        )
    return _item(
        "center_of_mass",
        title,
        status="info",
        value=[round(float(x), 4) for x in com],
        unit="mm",
        basis=str(geometry.get("center_of_mass_basis") or ""),
        assumptions=["均匀密度假设（质心 = 体积加权几何质心）", "坐标系与建模/导出文件一致"],
        uncertainty=(
            "B-rep（OCCT）解析计算，数值精度高"
            if str(geometry.get("source")) in ("step", "step+stl")
            else "三角网格近似（STL）或调用方提供值（未重算）"
        ),
        message="质心 = [" + ", ".join(f"{float(x):.3f}" for x in com) + "] mm。",
    )


def _bbox_item(geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "包络尺寸与表面积"
    bbox = geometry.get("bbox_size_mm")
    if geometry.get("status") != "ok" or bbox is None:
        return _unavailable(item_id="bounding_box", title=title, message="缺少包络尺寸（bbox_size）数据，未计算。")
    details: dict[str, Any] = {
        "bbox_size_mm": [round(float(x), 4) for x in bbox],
        "bbox_min_mm": geometry.get("bbox_min_mm"),
        "bbox_max_mm": geometry.get("bbox_max_mm"),
        "surface_area_mm2": (
            round(float(geometry["surface_area_mm2"]), 4)
            if geometry.get("surface_area_mm2") is not None
            else None
        ),
        "source": geometry.get("source"),
        "consistency": geometry.get("consistency") or {},
    }
    return _item(
        "bounding_box",
        title,
        status="info",
        value=[round(float(x), 4) for x in bbox],
        unit="mm",
        basis="轴对齐包围盒（AABB）"
        + (
            "，来自 STEP B-rep 实测 bounding_box"
            if str(geometry.get("source")).startswith("step")
            else "，来自 STL 网格或调用方 measurement"
        ),
        assumptions=["建模坐标系下的轴对齐包络，不一定是任意摆放下的最小包络"],
        uncertainty=(
            "B-rep 精确计算"
            if str(geometry.get("source")).startswith("step")
            else "网格/调用方数据近似（STL 三角化公差约 0.05 mm）"
        ),
        message="包络尺寸 "
        + " × ".join(f"{float(x):.3f}" for x in bbox)
        + " mm"
        + (
            f"，表面积 {float(geometry['surface_area_mm2']):.1f} mm²。"
            if geometry.get("surface_area_mm2") is not None
            else "。"
        ),
        details=details,
    )


def _validity_item(geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "几何有效性 / 水密性"
    if geometry.get("status") != "ok":
        return _unavailable(item_id="geometry_validity", title=title, message="无几何数据，未检查水密性/有效性。")
    wt = geometry.get("watertight")
    if wt is None:
        return _unavailable(item_id="geometry_validity", title=title, message="所给 measurement 不含水密/有效性字段，未检查。")
    valid = geometry.get("shape_valid")
    manifold = geometry.get("shells_manifold")
    details = {
        "watertight": wt,
        "shape_valid": valid,
        "shells_manifold": manifold,
        "solid_count": geometry.get("solid_count"),
        "mesh": geometry.get("mesh"),
    }
    basis = (
        "B-rep：solid.is_valid + shell.is_manifold + 体积>0（build123d/OCCT）"
        if str(geometry.get("source")).startswith("step")
        else (
            "trimesh mesh.is_watertight + is_winding_consistent"
            if geometry.get("source") == "stl"
            else "调用方 measurement 字段（shape_valid / shells_manifold / watertight）"
        )
    )
    if wt:
        return _item(
            "geometry_validity",
            title,
            status="pass",
            value=True,
            unit=None,
            basis=basis,
            assumptions=["实体封闭、流形、无自交/开口边（按工具定义）"],
            uncertainty="几何拓扑检查为确定性判断，不含配合/公差含义",
            message="几何有效且水密（实体封闭）。",
            details=details,
        )
    return _item(
        "geometry_validity",
        title,
        status="warn",
        value=False,
        unit=None,
        basis=basis,
        assumptions=["实体封闭、流形、无自交/开口边（按工具定义）"],
        uncertainty="几何拓扑检查为确定性判断，不含配合/公差含义",
        message="几何不有效或不水密：质量/体积结果可能不可靠，建议修复几何后重算。",
        details=details,
    )


# ---------------------------------------------------------------------------
# FDM 3D 打印适配检查
# ---------------------------------------------------------------------------
def _fdm_build_volume_item(geometry: Mapping[str, Any], ref_volume: Sequence[float]) -> dict[str, Any]:
    title = "FDM 成型空间检查（打印床包络）"
    bbox = geometry.get("bbox_size_mm")
    if geometry.get("status") != "ok" or bbox is None:
        return _unavailable(item_id="fdm_build_volume", title=title, message="缺少包络尺寸（bbox_size），未检查打印床。")
    rx, ry, rz = (float(x) for x in ref_volume)
    bx, by, bz = (float(x) for x in bbox)
    eps = 1e-6
    fits_as_modeled = bx <= rx + eps and by <= ry + eps and bz <= rz + eps
    fits_sorted = all(s <= r + eps for s, r in zip(sorted([bx, by, bz]), sorted([rx, ry, rz])))
    details = {
        "bbox_size_mm": [round(bx, 4), round(by, 4), round(bz, 4)],
        "reference_build_volume_mm": [rx, ry, rz],
        "fits_as_modeled": bool(fits_as_modeled),
        "fits_when_reoriented": bool(fits_sorted),
    }
    basis = f"包络尺寸 [{bx:.2f}, {by:.2f}, {bz:.2f}] mm 对比常见桌面 FDM 成型空间 {rx:g}×{ry:g}×{rz:g} mm（X×Y×Z）"
    assumptions = [
        f"参考打印床 {rx:g}×{ry:g}×{rz:g} mm 是常见桌面机典型参考值（非特定机型）",
        "未预留边距/裙边/擦拭塔空间（通常每边还需 5–10 mm）",
        "按建模方向（+Z 为成型高度）比较；另判断仅靠旋转摆放能否放入",
    ]
    uncertainty = "机型差异大（如 220×220×250、256×256×256、300×300×300 等）；临界尺寸需按实际机器与边距留余量复核"
    if fits_as_modeled:
        return _item(
            "fdm_build_volume",
            title,
            status="pass",
            value=True,
            unit=None,
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"按建模方向可放入 {rx:g}×{ry:g}×{rz:g} mm 参考打印床。",
            details=details,
        )
    if fits_sorted:
        msg = f"按建模方向超出 {rx:g}×{ry:g}×{rz:g} mm 参考打印床，但旋转摆放后可能放入（需改朝向并复核）。"
    else:
        msg = f"超出常见桌面 FDM 打印床 {rx:g}×{ry:g}×{rz:g} mm：无法整体打印（需分割/改用更大机型）。"
    return _item(
        "fdm_build_volume",
        title,
        status="warn",
        value=False,
        unit=None,
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=msg,
        details=details,
    )


def _wall_candidates(part_spec: Mapping[str, Any] | None, geometry: Mapping[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in _spec_parameters(part_spec):
        if p["unit"].lower() in ("mm", "") and _WALL_NAME_RE.search(p["name"]):
            out.append({"source": f"part_spec.parameters.{p['name']}", "value_mm": p["value"]})
    wall = geometry.get("wall") or {}
    if isinstance(wall, Mapping):
        for key in ("min_planar_wall", "min_radial_wall"):
            v = wall.get(key)
            if _is_num(v) and float(v) > 0:
                out.append({"source": f"geometry.wall.{key}", "value_mm": float(v)})
        for w in wall.get("planar_walls") or []:
            if isinstance(w, Mapping) and _is_num(w.get("thickness")) and float(w["thickness"]) > 0:
                out.append({"source": "geometry.wall.planar_walls", "value_mm": float(w["thickness"])})
        for w in wall.get("radial_walls") or []:
            if isinstance(w, Mapping) and _is_num(w.get("thickness")) and float(w["thickness"]) > 0:
                out.append({"source": "geometry.wall.radial_walls", "value_mm": float(w["thickness"])})
    # de-duplicate identical (source, value) pairs
    seen: set[tuple[str, float]] = set()
    uniq: list[dict[str, Any]] = []
    for c in out:
        key = (c["source"], round(c["value_mm"], 6))
        if key not in seen:
            seen.add(key)
            uniq.append(c)
    return uniq


def _fdm_wall_item(
    part_spec: Mapping[str, Any] | None,
    geometry: Mapping[str, Any],
    *,
    min_wall_mm: float,
    recommended_mm: float,
) -> dict[str, Any]:
    title = "FDM 薄壁 / 细特征检查"
    cands = _wall_candidates(part_spec, geometry)
    if not cands:
        return _unavailable(
            item_id="fdm_wall_thickness",
            title=title,
            message="part_spec 未声明壁厚/筋厚/板厚参数，且 measurement 无壁厚候选 → 未检查薄壁。",
        )
    min_c = min(cands, key=lambda c: c["value_mm"])
    t = float(min_c["value_mm"])
    details = {"min_wall_mm": round(t, 4), "candidates": cands}
    basis = (
        f"最小候选壁厚 {t:.3f} mm 对比 FDM 典型最小可打印壁厚 {min_wall_mm:g} mm（2 圈 × 0.4 mm 喷嘴线宽）"
        f"与推荐最小壁厚 {recommended_mm:g} mm（3 圈）"
    )
    assumptions = [
        "壁厚候选取自 part_spec 参数名匹配 wall/thick/rib/web/skin，或 B-rep 平面/径向壁厚候选",
        "这是薄壁提示，不是工程级全模型最小壁厚（不做滚动球/中轴求解）",
        "喷嘴 0.4 mm、常见层高 0.2 mm 下的 FDM 经验阈值",
    ]
    uncertainty = "喷嘴直径、壁数、层高不同会改变可打印下限；薄壁处强度/致密性还受层间结合影响"
    if t < min_wall_mm:
        return _item(
            "fdm_wall_thickness",
            title,
            status="warn",
            value=round(t, 4),
            unit="mm",
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"最小壁厚 {t:.2f} mm < {min_wall_mm:g} mm：FDM 难以稳定成型（可能缺料/断层），建议加厚或换工艺。",
            details=details,
        )
    if t < recommended_mm:
        return _item(
            "fdm_wall_thickness",
            title,
            status="info",
            value=round(t, 4),
            unit="mm",
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"最小壁厚 {t:.2f} mm 介于 {min_wall_mm:g}–{recommended_mm:g} mm：可打印但偏薄，建议 ≥ {recommended_mm:g} mm。",
            details=details,
        )
    return _item(
        "fdm_wall_thickness",
        title,
        status="pass",
        value=round(t, 4),
        unit="mm",
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"最小壁厚 {t:.2f} mm ≥ 推荐最小壁厚 {recommended_mm:g} mm。",
        details=details,
    )


def _fdm_overhang_item(geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "FDM 悬垂 / 支撑风险"
    if geometry.get("status") != "ok":
        return _unavailable(item_id="fdm_overhang_support", title=title, message="无几何数据，未检查悬垂。")
    ov = geometry.get("overhang")
    if not isinstance(ov, Mapping) or not ov.get("evaluated"):
        return _unavailable(
            item_id="fdm_overhang_support",
            title=title,
            message="未提供 STL 网格（仅 measurement 或仅 STEP）：悬垂/支撑风险尚未检测（not_checked_yet）。",
            details={"check_state": "not_checked_yet", "required_input": "part.stl 三角网格"},
        )
    area = float(ov["overhang_area_mm2"])
    frac = float(ov["overhang_area_fraction"])
    details = dict(ov)
    assumptions = [
        "假设建模 +Z 方向为 FDM 打印方向",
        f"悬垂阈值 {ov['threshold_overhang_angle_deg']:g}°：向下表面法向低于 -cos(阈值) 且不贴床面计为需支撑",
        "贴床面（z = 最低点平面）由热床支撑，不计入悬垂",
    ]
    uncertainty = "基于 STL 三角网格面法向（三角化公差约 0.05 mm）；未做真实切片，未考虑桥接（bridging）可免支撑的情况"
    basis = str(ov.get("basis") or "")
    if area >= 1.0 and frac >= 0.01:
        return _item(
            "fdm_overhang_support",
            title,
            status="warn",
            value=round(area, 4),
            unit="mm²",
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"检测到需支撑悬垂面约 {area:.1f} mm²（占表面积 {frac * 100:.1f}%）：FDM 通常需加支撑或改朝向/倒角。",
            details=details,
        )
    return _item(
        "fdm_overhang_support",
        title,
        status="pass",
        value=round(area, 4),
        unit="mm²",
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"未检测到明显需支撑悬垂面（{area:.2f} mm²，占 {frac * 100:.2f}%）。",
        details=details,
    )


def _hole_diameters(part_spec: Mapping[str, Any] | None, geometry: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Return hole diameter candidates and their source description."""
    cands: list[dict[str, Any]] = []
    if geometry.get("holes_available") and geometry.get("holes"):
        for h in geometry["holes"]:
            if isinstance(h, Mapping) and _is_num(h.get("diameter")):
                cands.append({"source": "geometry.holes", "diameter_mm": float(h["diameter"])})
        return cands, "geometry.holes（B-rep/measurement 实测孔）"
    for p in _spec_parameters(part_spec):
        if p["unit"].lower() in ("mm", "") and _HOLE_D_NAME_RE.match(p["name"]):
            cands.append({"source": f"part_spec.parameters.{p['name']}", "diameter_mm": p["value"]})
    return cands, "part_spec 孔径参数"


def _fdm_small_holes_item(
    part_spec: Mapping[str, Any] | None,
    geometry: Mapping[str, Any],
    *,
    small_hole_mm: float,
) -> dict[str, Any]:
    title = "FDM 小孔缩孔提示"
    cands, src = _hole_diameters(part_spec, geometry)
    if not cands:
        return _unavailable(
            item_id="fdm_small_holes",
            title=title,
            message="无孔数据（未提供实测 holes 且 part_spec 未声明孔径参数），未检查小孔缩孔。",
        )
    min_c = min(cands, key=lambda c: c["diameter_mm"])
    d = float(min_c["diameter_mm"])
    small = [c for c in cands if c["diameter_mm"] < small_hole_mm]
    details = {"min_hole_mm": round(d, 4), "threshold_mm": small_hole_mm, "holes": cands, "small_holes": small, "source": src}
    basis = f"最小孔径 {d:.3f} mm 对比 FDM 小孔缩孔提示阈值 {small_hole_mm:g} mm（来源：{src}）"
    assumptions = [
        f"{small_hole_mm:g} mm 为 FDM 经验提示阈值（孔径越小缩孔/椭圆越明显），非合格门",
        "FDM 小孔通常缩小约 0.2–0.4 mm，取决于喷嘴、材料收缩与打印参数",
    ]
    uncertainty = "实际收缩量随材料（PLA/PETG/ABS）、喷嘴直径、冷却与层高变化；精密配合孔建议打印后铰/钻或做补偿"
    if d < small_hole_mm:
        return _item(
            "fdm_small_holes",
            title,
            status="warn",
            value=round(d, 4),
            unit="mm",
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"存在 Ø{d:.2f} mm 小孔（< {small_hole_mm:g} mm）：FDM 易缩孔变小，建议预留 0.2–0.4 mm 补偿或打印后钻孔。",
            details=details,
        )
    return _item(
        "fdm_small_holes",
        title,
        status="pass",
        value=round(d, 4),
        unit="mm",
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"最小孔径 Ø{d:.2f} mm ≥ {small_hole_mm:g} mm：小孔缩孔风险较低（仍可能有 0.1–0.2 mm 偏差）。",
        details=details,
    )


# ---------------------------------------------------------------------------
# CNC 加工适配检查
# ---------------------------------------------------------------------------
def _cnc_envelope_item(geometry: Mapping[str, Any], ref_envelope: Sequence[float], margin_mm: float) -> dict[str, Any]:
    title = "CNC 包络 / 毛坯尺寸检查"
    bbox = geometry.get("bbox_size_mm")
    if geometry.get("status") != "ok" or bbox is None:
        return _unavailable(item_id="cnc_envelope", title=title, message="缺少包络尺寸（bbox_size），未检查 CNC 包络。")
    ex, ey, ez = (float(x) for x in ref_envelope)
    bx, by, bz = (float(x) for x in bbox)
    eps = 1e-6
    fits = bx <= ex + eps and by <= ey + eps and bz <= ez + eps
    stock = [round(b + 2.0 * margin_mm, 3) for b in (bx, by, bz)]
    details = {
        "bbox_size_mm": [round(bx, 4), round(by, 4), round(bz, 4)],
        "reference_envelope_mm": [ex, ey, ez],
        "fits_reference_envelope": bool(fits),
        "suggested_stock_bbox_mm": stock,
        "stock_margin_per_side_mm": margin_mm,
    }
    basis = (
        f"包络尺寸 [{bx:.2f}, {by:.2f}, {bz:.2f}] mm 对比小型三轴 CNC 参考行程 {ex:g}×{ey:g}×{ez:g} mm；"
        f"建议毛坯包络 ≈ 包络 + 每边 {margin_mm:g} mm 余量"
    )
    assumptions = [
        f"参考行程 {ex:g}×{ey:g}×{ez:g} mm 为小型三轴 CNC 的典型参考假设（非特定机型）",
        f"毛坯余量按每边 {margin_mm:g} mm 估算（装夹/去料假设），实际按工艺留量",
        "仅校核整体包络，未校核具体夹具/刀柄干涉",
    ]
    uncertainty = "机床行程与夹具占位差异大；超出参考值不等于不可加工（可换更大机床）"
    if fits:
        return _item(
            "cnc_envelope",
            title,
            status="pass",
            value=True,
            unit=None,
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"可放入 {ex:g}×{ey:g}×{ez:g} mm 参考行程；建议毛坯约 "
            + " × ".join(f"{v:g}" for v in stock)
            + " mm。",
            details=details,
        )
    return _item(
        "cnc_envelope",
        title,
        status="warn",
        value=False,
        unit=None,
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"超出 {ex:g}×{ey:g}×{ez:g} mm 小型三轴 CNC 参考行程：需更大机床或分体加工/拼接。",
        details=details,
    )


def _hole_depth(h: Mapping[str, Any]) -> float | None:
    if _is_num(h.get("length")):
        return float(h["length"])
    span = h.get("span")
    if isinstance(span, (list, tuple)) and len(span) == 2 and all(_is_num(x) for x in span):
        return abs(float(span[1]) - float(span[0]))
    return None


def _cnc_deep_hole_item(geometry: Mapping[str, Any], ratio_limit: float) -> dict[str, Any]:
    title = "CNC 深孔径比检查"
    if geometry.get("status") != "ok" or not geometry.get("holes_available"):
        return _unavailable(
            item_id="cnc_deep_hole_ratio",
            title=title,
            message="无孔特征数据（需 STEP 实测 holes 或含 holes 的 measurement），未检查深径比。",
        )
    entries: list[dict[str, Any]] = []
    for h in geometry.get("holes") or []:
        if not isinstance(h, Mapping):
            continue
        d = _as_float(h.get("diameter"))
        depth = _hole_depth(h)
        if d is None or d <= 0 or depth is None or depth <= 0:
            continue
        entries.append(
            {
                "diameter_mm": round(d, 4),
                "depth_mm": round(depth, 4),
                "depth_over_diameter": round(depth / d, 4),
                "axis": h.get("axis_name") or _axis_name(h.get("axis_dir") or [0.0, 0.0, 1.0]),
                "center_mm": h.get("center"),
            }
        )
    if not entries:
        return _item(
            "cnc_deep_hole_ratio",
            title,
            status="pass",
            value=0.0,
            unit=None,
            basis="B-rep/measurement 实测孔列表为空：无孔特征需要检查深径比",
            assumptions=["孔深取圆柱面轴向长度（通孔=穿透厚度）"],
            uncertainty="无孔时无不确定性",
            message="无孔特征，无需深孔检查。",
            details={"holes": [], "threshold": ratio_limit},
        )
    worst = max(entries, key=lambda e: e["depth_over_diameter"])
    ratio = float(worst["depth_over_diameter"])
    deep = [e for e in entries if e["depth_over_diameter"] > ratio_limit]
    details = {"max_ratio": ratio, "threshold": ratio_limit, "deep_holes": deep, "holes": entries}
    basis = f"深径比 = 孔深 / 孔径，逐孔计算（{len(entries)} 个孔）；最大 {ratio:.2f} 对比阈值 {ratio_limit:g}"
    assumptions = [
        "孔深取 B-rep 圆柱面轴向长度（通孔 = 板厚）；未区分钻孔/铰孔/铣孔工艺",
        f"深径比 > {ratio_limit:g} 为排屑困难/钻头偏斜的经验提示阈值，非标准合格门限",
    ]
    uncertainty = "未考虑材料（不锈钢/钛更难排屑）、冷却方式、啄钻（peck drilling）与枪钻等工艺能力"
    if deep:
        return _item(
            "cnc_deep_hole_ratio",
            title,
            status="warn",
            value=round(ratio, 4),
            unit=None,
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"{len(deep)} 个孔深径比 > {ratio_limit:g}（最大 {ratio:.2f}，Ø{worst['diameter_mm']:g}×深 {worst['depth_mm']:g} mm）：注意排屑与钻头偏斜，建议啄钻/分级钻或改工艺。",
            details=details,
        )
    return _item(
        "cnc_deep_hole_ratio",
        title,
        status="pass",
        value=round(ratio, 4),
        unit=None,
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"最大深径比 {ratio:.2f} ≤ {ratio_limit:g}：深孔风险低。",
        details=details,
    )


def _spec_fillets(part_spec: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in _spec_parameters(part_spec):
        if p["unit"].lower() in ("mm", "") and _FILLET_NAME_RE.search(p["name"]) and p["value"] > 0:
            out.append({"source": f"part_spec.parameters.{p['name']}", "radius_mm": p["value"]})
    return out


def _cnc_internal_corner_item(part_spec: Mapping[str, Any] | None, geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "CNC 内角圆角 / 刀具半径提醒"
    measured = [float(r) for r in (geometry.get("fillet_radii") or []) if _is_num(r) and float(r) > 0]
    spec_fillets = _spec_fillets(part_spec)
    assumptions = [
        "B-rep 圆柱面圆角测量不区分外棱圆角与内凹内角（需图纸/CAM 复核）",
        "立铣刀无法加工尖内角：可加工的最小内圆角半径 ≥ 刀具半径（刀具直径 ≤ 2 × 圆角半径）",
    ]
    uncertainty = "未读取具体 CAM 刀路/圆角所在面；实际以图纸内角要求与刀具库为准"
    if measured:
        rmin = min(measured)
        details = {"min_fillet_radius_mm": round(rmin, 4), "measured_fillet_radii_mm": sorted(set(round(r, 4) for r in measured)), "spec_fillets": spec_fillets}
        return _item(
            "cnc_internal_corner_fillet",
            title,
            status="info",
            value=round(rmin, 4),
            unit="mm",
            basis=f"STEP B-rep 实测 {len(measured)} 处圆角，最小半径 R{rmin:g} mm（来自 fillet_radii）",
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"检测到圆角特征，最小 R{rmin:g} mm：若为内凹内角，刀具半径须 ≤ R{rmin:g}（刀具直径 ≤ Ø{2 * rmin:g} mm）。",
            details=details,
        )
    if spec_fillets:
        rmin = min(f["radius_mm"] for f in spec_fillets)
        details = {"min_fillet_radius_mm": round(rmin, 4), "measured_fillet_radii_mm": [], "spec_fillets": spec_fillets}
        return _item(
            "cnc_internal_corner_fillet",
            title,
            status="info",
            value=round(rmin, 4),
            unit="mm",
            basis=f"part_spec 声明圆角参数，最小 R{rmin:g} mm（无 STEP 实测圆角数据）",
            assumptions=assumptions + ["圆角半径来自 part_spec 参数声明，未经几何实测核对"],
            uncertainty=uncertainty,
            message=f"规格声明圆角最小 R{rmin:g} mm：若为内凹内角，刀具半径须 ≤ R{rmin:g}（刀具直径 ≤ Ø{2 * rmin:g} mm）。",
            details=details,
        )
    has_any_geom = geometry.get("status") == "ok"
    has_spec = isinstance(part_spec, Mapping) and bool(_spec_parameters(part_spec))
    if has_any_geom or has_spec:
        return _item(
            "cnc_internal_corner_fillet",
            title,
            status="warn",
            value=None,
            unit="mm",
            basis="B-rep 实测 fillet_radii 为空且 part_spec 未声明圆角参数",
            assumptions=assumptions,
            uncertainty=uncertainty,
            message="未检测到圆角特征：若存在内凹内角，立铣刀只能加工 ≥ 刀具半径的圆角（如 Ø6 立铣刀 → R3），尖内角需加圆角或改电火花/线切割。",
            details={"min_fillet_radius_mm": None, "measured_fillet_radii_mm": [], "spec_fillets": []},
        )
    return _unavailable(
        item_id="cnc_internal_corner_fillet",
        title=title,
        message="无几何与规格数据，未检查内角圆角。",
    )


def _axes_from_measurement(geometry: Mapping[str, Any]) -> set[str]:
    axes: set[str] = set()
    for key in ("holes", "bosses"):
        for h in geometry.get(key) or []:
            if not isinstance(h, Mapping):
                continue
            name = h.get("axis_name") or _axis_name(h.get("axis_dir") or [0.0, 0.0, 1.0])
            if name in ("x", "y", "z"):
                axes.add(name)
    return axes


def _axes_from_spec_features(part_spec: Mapping[str, Any] | None) -> set[str]:
    axes: set[str] = set()
    for f in _spec_features(part_spec):
        if f.get("type") in ("through_hole", "hole", "counterbore", "threaded_hole", "tube"):
            a = str(f.get("axis") or "z").lower()
            if a in ("x", "y", "z"):
                axes.add(a)
    return axes


def _cnc_multi_setup_item(part_spec: Mapping[str, Any] | None, geometry: Mapping[str, Any]) -> dict[str, Any]:
    title = "CNC 多面装夹提示"
    axes = _axes_from_measurement(geometry)
    src = "B-rep/measurement 实测孔/凸台方向"
    if not axes:
        axes = _axes_from_spec_features(part_spec)
        src = "part_spec 特征声明的 axis 方向"
    if not axes:
        return _unavailable(
            item_id="cnc_multi_setup",
            title=title,
            message="无孔/特征方向数据，未判断装夹次数。",
        )
    ordered = sorted(axes)
    n = len(ordered)
    details = {"axes": ordered, "axis_count": n, "source": src}
    basis = f"按孔/特征轴向（{src}）统计需加工方向：{', '.join(ordered)} → {n} 个方向"
    assumptions = [
        "每个非平行轴向通常至少需要一次装夹/翻面（3 轴 CNC）",
        "未考虑一次装夹多轴（4/5 轴）或专用夹具",
    ]
    uncertainty = "具体装夹方案取决于零件结构与公差要求；同轴但不同面也可能需要翻面"
    if n > 1:
        return _item(
            "cnc_multi_setup",
            title,
            status="warn",
            value=ordered,
            unit=None,
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=f"孔/特征分布在 {n} 个方向（{', '.join(ordered)}）：至少需 {n} 次装夹（多面加工），注意基准统一与翻面误差。",
            details=details,
        )
    return _item(
        "cnc_multi_setup",
        title,
        status="pass",
        value=ordered,
        unit=None,
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"孔/特征方向单一（{ordered[0]} 轴）：可单次装夹完成。",
        details=details,
    )


# ---------------------------------------------------------------------------
# 选项 B 第五棒：3 项原 unavailable 能力的诚实补齐
# ---------------------------------------------------------------------------
def _normalize_mating_entries(mating_parts: Any) -> list[dict[str, Any]]:
    """Normalize mating_parts entries (dicts or path/name strings) for check_interference."""
    if mating_parts is None:
        return []
    if isinstance(mating_parts, (str, bytes, Mapping)):
        raise EngineeringInputError("INVALID_MATING_PART", "mating_parts must be a list of part objects or strings")
    if not isinstance(mating_parts, Sequence):
        raise EngineeringInputError("INVALID_MATING_PART", f"mating_parts must be a list, got {type(mating_parts).__name__}")
    out: list[dict[str, Any]] = []
    for idx, entry in enumerate(mating_parts):
        if isinstance(entry, str):
            text = entry.strip()
            if not text:
                raise EngineeringInputError("INVALID_MATING_PART", f"mating_parts[{idx}] must not be an empty string")
            lower = text.lower()
            if lower.endswith((".step", ".stp")):
                out.append({"part_id": f"mate_{idx + 1}", "step_path": text})
            elif lower.endswith(".stl"):
                out.append({"part_id": f"mate_{idx + 1}", "stl_path": text})
            else:
                out.append({"part_id": f"mate_{idx + 1}", "name": text})
            continue
        if isinstance(entry, Mapping):
            item = dict(entry)
            item.pop("project_id", None)
            item.pop("version", None)
            item.setdefault("part_id", f"mate_{idx + 1}")
            if str(item.get("part_id")) == "main":
                raise EngineeringInputError("INVALID_MATING_PART", "mating_parts[].part_id must not be 'main' (reserved for the analyzed part)")
            out.append(item)
            continue
        raise EngineeringInputError(
            "INVALID_MATING_PART", f"mating_parts[{idx}] must be an object or string, got {type(entry).__name__}"
        )
    return out


def _classify_interference_reason(pairs: Sequence[Mapping[str, Any]], *, main_has_step: bool) -> tuple[str, list[str]]:
    reasons: list[str] = []
    texts: list[str] = []
    for p in pairs:
        if p.get("status") != "unavailable":
            continue
        text = str(p.get("reason") or "").lower()
        texts.append(text)
    if not texts:
        return "mating_geometry_unavailable", ["mating_geometry_unavailable"]
    if not main_has_step:
        reasons.append("missing_step_for_exact_brep")
    for t in texts:
        if "intersection/distance failed" in t or "failed during occt" in t:
            code = "brep_narrow_phase_failed"
        elif "stl mesh only" in t or "no step b-rep" in t or "step b-rep not provided" in t:
            code = "missing_step_for_exact_brep"
        elif "import failed" in t or "step file not found" in t or "no step or stl" in t or "contains no" in t:
            code = "invalid_mating_geometry"
        else:
            code = "mating_geometry_unavailable"
        if code not in reasons:
            reasons.append(code)
    if not reasons:
        reasons.append("mating_geometry_unavailable")
    return reasons[0], reasons


def _interference_pair_summary(pair: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "part_a": pair.get("part_a"),
        "part_b": pair.get("part_b"),
        "part_a_name": pair.get("part_a_name"),
        "part_b_name": pair.get("part_b_name"),
        "broad_phase": pair.get("broad_phase"),
        "narrow_phase_executed": bool(pair.get("narrow_phase_executed")),
        "status": pair.get("status"),
        "overlap_volume_mm3": pair.get("overlap_volume_mm3"),
        "penetration_depth_mm": pair.get("penetration_depth_mm"),
        "min_clearance_mm": pair.get("min_clearance_mm"),
        "aabb_min_gap_mm": pair.get("aabb_min_gap_mm"),
        "reason": pair.get("reason"),
    }


def _interference_item(*, step_path: str | None, stl_path: str | None, mating_parts: Any) -> dict[str, Any]:
    """Real assembly interference check linked to ais.assembly.interference (honest unavailable otherwise)."""
    title = "装配干涉检查（真实 B-rep 联动）"
    entries = _normalize_mating_entries(mating_parts)
    if not entries:
        reason = "single_part_no_mating_geometry"
        return _item(
            "interference_check",
            title,
            status="unavailable",
            value=None,
            unit=None,
            basis="装配干涉检查需要配对零件几何（mating_parts）；单件分析未提供配对几何，未执行干涉判定",
            assumptions=[],
            uncertainty="不适用（未计算）",
            message=(
                "单件分析未提供配对零件几何（mating_parts），无法做装配干涉检查；"
                "不给出任何干涉结论（reason=single_part_no_mating_geometry）。"
            ),
            details={
                "implemented": True,
                "integrated": True,
                "reason": reason,
                "reasons": [reason],
                "mating_part_count": 0,
                "required_input": "mating_parts（配对 STEP 几何）",
            },
            extra={"reason": reason},
        )
    from ais.assembly.interference import CONTACT_TOLERANCE_MM, OVERLAP_VOLUME_THRESHOLD_MM3, check_interference

    main_part: dict[str, Any] = {"part_id": "main", "name": "main"}
    if step_path is not None:
        main_part["step_path"] = step_path
    if stl_path is not None:
        main_part["stl_path"] = stl_path
    try:
        report = check_interference([main_part, *entries])
    except ValueError as exc:
        raise EngineeringInputError("INVALID_MATING_PART", f"invalid mating_parts: {exc}") from exc

    s = report["summary"]
    counts = s["counts"]
    pairs = report["pairs"]
    interference_count = int(counts.get("interference", 0))
    contact_count = int(counts.get("contact", 0))
    clear_count = int(counts.get("clear", 0))
    unavailable_count = int(counts.get("unavailable", 0))
    interference_pairs = [p for p in pairs if p.get("status") == "interference"]
    penetration_vals = [
        float(p["penetration_depth_mm"]) for p in interference_pairs if p.get("penetration_depth_mm") is not None
    ]
    clearance_vals = [float(p["min_clearance_mm"]) for p in pairs if p.get("min_clearance_mm") is not None]
    max_penetration = round(max(penetration_vals), 4) if penetration_vals else None
    min_clearance = round(min(clearance_vals), 4) if clearance_vals else None
    overlap_total = round(sum(float(p.get("overlap_volume_mm3") or 0.0) for p in interference_pairs), 4)

    details: dict[str, Any] = {
        "implemented": True,
        "integrated": True,
        "status": "ok" if unavailable_count == 0 else "incomplete",
        "check_status": "ok" if unavailable_count == 0 else "incomplete",
        "result": s.get("result"),
        "interference_count": interference_count,
        "contact_count": contact_count,
        "clear_count": clear_count,
        "unavailable_count": unavailable_count,
        "max_penetration_mm": max_penetration,
        "min_clearance_mm": min_clearance,
        "overlap_volume_mm3": overlap_total,
        "mating_part_count": len(entries),
        "pair_count": int(s.get("pair_count", len(pairs))),
        "contact_tolerance_mm": float(CONTACT_TOLERANCE_MM),
        "overlap_volume_threshold_mm3": float(OVERLAP_VOLUME_THRESHOLD_MM3),
        "tolerances": report.get("tolerances"),
        "pairs": [_interference_pair_summary(p) for p in pairs],
        "reason": None,
    }
    assumptions = [
        "配对件为刚体，按 transform（先绕全局 X/Y/Z 旋转再平移，p_world = Rz@Ry@Rx@p + t）装配",
        f"AABB 预筛（候选容差 {CONTACT_TOLERANCE_MM:g} mm）+ OCCT B-rep 布尔求交（体积 > {OVERLAP_VOLUME_THRESHOLD_MM3:g} mm³ 判干涉）与 BRepExtrema 最小距离",
        f"最小间隙 ≤ {CONTACT_TOLERANCE_MM:g} mm 记 contact（贴合/容差内微间隙，保留原始真值不钳 0），不判为干涉",
        "未计入公差带、过盈配合与热变形；未检查运动包络/扫掠干涉",
    ]
    uncertainty = (
        "B-rep 布尔求交与最小距离为 OCCT 解析计算（数值精度高）；穿透深度=交集包围盒最小轴向跨度（估计值）；"
        "配对件坐标系与建模/导出文件一致"
    )
    basis = (
        "ais.assembly.interference.check_interference：AABB 预筛 + OCCT B-rep 布尔求交（build123d A & B）"
        "+ BRepExtrema 最小距离；CONTACT_TOLERANCE_MM=0.05，OVERLAP_VOLUME_THRESHOLD_MM3=0.001"
    )

    if unavailable_count > 0:
        primary_reason, reasons = _classify_interference_reason(pairs, main_has_step=step_path is not None)
        details["reason"] = primary_reason
        details["reasons"] = reasons
        if interference_count > 0:
            return _item(
                "interference_check",
                title,
                status="warn",
                value=interference_count,
                unit="count",
                basis=basis,
                assumptions=assumptions,
                uncertainty=uncertainty + f"；另有 {unavailable_count} 对零件无法精确判定（{', '.join(reasons)}），结论不完整",
                message=(
                    f"检测到 {interference_count} 对干涉（合计重叠 {overlap_total:g} mm³，最大穿透 {max_penetration} mm），"
                    f"但另有 {unavailable_count} 对无法精确判定（{primary_reason}）：结论不完整，请补齐 STEP 几何。"
                ),
                details=details,
                extra={"reason": primary_reason},
            )
        return _item(
            "interference_check",
            title,
            status="unavailable",
            value=None,
            unit=None,
            basis=basis,
            assumptions=assumptions,
            uncertainty="不适用（零件对无法完成精确 B-rep 求交）",
            message=(
                f"配对几何无法完成精确 B-rep 干涉判定（reason={primary_reason}）："
                f"{unavailable_count} 对零件不可用，未给出通过/干涉结论。"
            ),
            details=details,
            extra={"reason": primary_reason},
        )

    if interference_count > 0:
        worst = max(interference_pairs, key=lambda p: float(p.get("overlap_volume_mm3") or 0.0))
        return _item(
            "interference_check",
            title,
            status="warn",
            value=interference_count,
            unit="count",
            basis=basis,
            assumptions=assumptions,
            uncertainty=uncertainty,
            message=(
                f"检测到 {interference_count} 对零件干涉：最大重叠体积 {float(worst.get('overlap_volume_mm3') or 0.0):g} mm³"
                f"（合计 {overlap_total:g} mm³），最大穿透 {max_penetration} mm；"
                f"{contact_count} 对接触、{clear_count} 对分离。"
            ),
            details=details,
        )
    contact_note = (
        f"，其中 {contact_count} 对为接触/微间隙（最小间隙 {min_clearance} mm，容差 {CONTACT_TOLERANCE_MM:g} mm）"
        if contact_count
        else ""
    )
    return _item(
        "interference_check",
        title,
        status="pass",
        value=0,
        unit="count",
        basis=basis,
        assumptions=assumptions,
        uncertainty=uncertainty,
        message=f"未检测到干涉（0 对干涉，{contact_count} 对接触，{clear_count} 对分离{contact_note}）。",
        details=details,
    )


def _derive_setup_count(part_spec: Mapping[str, Any] | None, geometry: Mapping[str, Any]) -> int:
    axes = _axes_from_measurement(geometry)
    if not axes:
        axes = _axes_from_spec_features(part_spec)
    return max(1, len(axes))


def _cost_item(
    geometry: Mapping[str, Any],
    material: Mapping[str, Any] | None,
    resolved_process: str | None,
    *,
    part_spec: Mapping[str, Any] | None,
    infill_fraction: float,
    shell_thickness_mm: float,
    quantity: int,
    requested: bool,
) -> dict[str, Any]:
    """Parametric reference cost estimate item (explicit opt-in; never a real quote)."""
    title = "成本/工时报价估算（参数化参考）"
    if not requested:
        reason = "cost_estimate_not_requested"
        return _item(
            "cost_estimate",
            title,
            status="unavailable",
            value=None,
            unit=None,
            basis="参数化成本参考估算需要调用方显式请求（include_estimates=True）",
            assumptions=[],
            uncertainty="不适用（未计算）",
            message=(
                "未请求成本估算（reason=cost_estimate_not_requested）：默认单件分析不输出任何成本数字；"
                "显式传 include_estimates=True 或调用 POST /api/v2/engineering/cost-estimate 可获透明参数化参考估算（非实时报价）。"
            ),
            details={
                "implemented": True,
                "integrated": True,
                "reason": reason,
                "reasons": [reason],
                "required_input": "include_estimates=True（或 POST /api/v2/engineering/cost-estimate）",
            },
            extra={"reason": reason},
        )

    def _skip(reason: str, message: str) -> dict[str, Any]:
        return _item(
            "cost_estimate",
            title,
            status="unavailable",
            value=None,
            unit=None,
            basis=f"{COST_BASIS}（参数化参考估算）",
            assumptions=[],
            uncertainty="不适用（输入不足/不匹配，未计算）",
            message=f"未能生成成本参考估算（reason={reason}）：{message}",
            details={"implemented": True, "integrated": True, "reason": reason, "reasons": [reason]},
            extra={"reason": reason},
        )

    if resolved_process is None:
        return _skip("process_not_resolved", "未能判定工艺（process=auto 且无材料），无法选择 FDM 或 CNC 估算模型。")
    if material is None:
        return _skip("material_required_for_cost", "未提供有效 material_id，无法选择材料参考单价与密度。")
    vol = geometry.get("volume_mm3") if geometry.get("status") == "ok" else None
    if vol is None or float(vol) <= 0:
        return _skip("insufficient_geometry_for_cost", "缺少有效体积（需要 STEP/STL 或含 volume 的 measurement）。")
    bbox = geometry.get("bbox_size_mm")
    surface = geometry.get("surface_area_mm2")
    setup_count = _derive_setup_count(part_spec, geometry) if resolved_process == "cnc_milling" else 1
    try:
        est = estimate_cost(
            process=resolved_process,
            material_id=material["id"],
            volume_mm3=float(vol),
            bbox_size_mm=bbox,
            surface_area_mm2=surface,
            infill_fraction=infill_fraction,
            shell_thickness_mm=shell_thickness_mm,
            quantity=quantity,
            setup_count=setup_count,
        )
    except EngineeringInputError as exc:
        return _skip(exc.code, exc.message)

    u = est["unit_cost"]
    t = est["total_cost"]
    basis = (
        f"{COST_BASIS}：{est['breakdown']['formula']}；单价/费率为公开经验参考区间（离线整理），"
        "非实时商业报价，实际价格以加工厂核价为准"
    )
    return _item(
        "cost_estimate",
        title,
        status="info",
        value=u["mid"],
        unit=est["currency"],
        basis=basis,
        assumptions=est["assumptions"],
        uncertainty=est["uncertainty"],
        message=(
            f"参数化参考估算（{est['process_label']}，{est['material_id']}，q={quantity}）："
            f"单价约 {u['mid']:.2f} 元（区间 {u['min']:.2f}–{u['max']:.2f} 元），"
            f"总价约 {t['mid']:.2f} 元（区间 {t['min']:.2f}–{t['max']:.2f} 元）。"
            f"{COST_DISCLAIMER}。"
        ),
        details={
            "implemented": True,
            "integrated": True,
            "is_estimate": True,
            "basis": COST_BASIS,
            "currency": est["currency"],
            "disclaimer": COST_DISCLAIMER,
            "formula": est["breakdown"]["formula"],
            "unit_cost": u,
            "total_cost": t,
            "breakdown": est["breakdown"],
            "estimate": est,
        },
    )


def _fea_stress_item(
    material: Mapping[str, Any] | None,
    *,
    load_case: Mapping[str, Any] | None,
    probe: Mapping[str, Any],
) -> dict[str, Any]:
    """Honest FEA probe + first-order analytical beam theory reference when load_case is explicit."""
    title = "应力/变形 FEA 分析"
    if load_case is not None:
        if not isinstance(load_case, Mapping):
            raise EngineeringInputError("INVALID_LOAD_CASE", "load_case must be an object")
        mid = load_case.get("material_id")
        mat_id = mid if isinstance(mid, str) and mid.strip() else (material["id"] if material else None)
        report = compute_analytical_stress(load_case, material_id=mat_id, fea_probe=probe)
        r = report["results"]
        return _item(
            "fea_stress",
            "应力/变形 FEA 分析（一阶解析参考，非 3D 有限元）",
            status=ANALYTICAL_STATUS,
            value=float(r["max_stress_mpa"]),
            unit="MPa",
            basis=(
                f"{ANALYTICAL_SOLVER}：{report['formulas']}（一阶材料力学闭式公式；未执行 3D 有限元网格求解）"
            ),
            assumptions=report["assumptions"],
            uncertainty=report["uncertainty"],
            message=report["message"],
            details=report,
            extra={
                "is_estimate": True,
                "solver": ANALYTICAL_SOLVER,
                "disclaimer": ANALYTICAL_DISCLAIMER,
                "fea_solver_available": bool(probe.get("available")),
                "fea_executed": False,
            },
        )
    reasons: list[str] = []
    if not probe.get("available"):
        reasons.append("fea_solver_not_installed")
    reasons.append("no_load_case_provided")
    primary = reasons[0]
    probe_summary = {
        "available": bool(probe.get("available")),
        "solvers": list(probe.get("solvers") or []),
        "checked_candidates": list(probe.get("checked_candidates") or []),
        "reasons": list(probe.get("reasons") or []),
        "execution_note": probe.get("execution_note"),
    }
    message = (
        "未执行任何应力/变形分析："
        + ("本机未探测到 FEA 求解器（ccx/ElmerSolver 等），" if not probe.get("available") else "")
        + f"且未提供显式解析载荷工况 load_case；不给出任何应力、安全系数或变形数字（reason={'/'.join(reasons)}）。"
    )
    return _item(
        "fea_stress",
        title,
        status="unavailable",
        value=None,
        unit=None,
        basis="FEA 求解器诚实探测（shutil.which）+ 显式解析载荷工况 load_case 才可给一阶解析参考",
        assumptions=[],
        uncertainty="不适用（未计算）",
        message=message,
        details={
            "implemented": True,
            "integrated": True,
            "reason": primary,
            "reasons": reasons,
            "fea_probe": probe_summary,
            "required_input": "load_case（cantilever_end_load / simply_supported_center_load / uniaxial_tension）",
        },
        extra={
            "reason": primary,
            "reasons": reasons,
            "fea_solver_available": bool(probe.get("available")),
            "is_estimate": False,
        },
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def analyze(
    *,
    measurement: Mapping[str, Any] | None = None,
    material_id: str | None = None,
    process: str = "auto",
    part_spec: Mapping[str, Any] | None = None,
    step_path: str | None = None,
    stl_path: str | None = None,
    sandbox_config: Any | None = None,
    infill_fraction: float = FDM_INFILL_DEFAULT,
    fdm_shell_thickness_mm: float = FDM_SHELL_THICKNESS_MM,
    fdm_build_volume_mm: Sequence[float] = FDM_DESKTOP_BUILD_VOLUME_MM,
    cnc_reference_envelope_mm: Sequence[float] = CNC_REFERENCE_ENVELOPE_MM,
    mating_parts: Sequence[Any] | None = None,
    include_estimates: bool = False,
    load_case: Mapping[str, Any] | None = None,
    cost_quantity: int = 1,
) -> dict[str, Any]:
    """Run the Phase 2 Module E engineering advisor MVP and return a structured report.

    Parameters
    ----------
    measurement : dict, optional
        Measured geometry dict (e.g. ``measure.json``: ``volume``/``volume_mm3``,
        ``area``/``surface_area_mm2``, ``bbox_size``, ``holes``, ``wall`` ...).
    material_id : str, optional
        Material library id (see ``ais.engineering.materials``). Unknown id raises ValueError.
    process : str
        ``"auto"`` | ``"fdm_3d_print"`` | ``"cnc_milling"``.
    part_spec : dict, optional
        PartSpec dict (used for declared wall/hole/fillet parameters and feature axes).
    step_path / stl_path : str, optional
        Real geometry files. STEP is authoritative (exact B-rep); STL adds mesh-based
        overhang/watertight analysis.
    sandbox_config : optional
        Passed to ``Build123dAdapter`` (only needed for non-default env).
    mating_parts : sequence, optional
        配对零件对象/路径列表（传给 ``ais.assembly.interference`` 做真实 B-rep 干涉
        检查）。提供后 ``interference_check`` 变成真实结果；None 时保持旧 unavailable。
    include_estimates : bool
        True 时用 ``ais.engineering.cost_estimator`` 给出参数化成本参考估算
        （is_estimate=true，非实时报价）；默认 False 保持旧 unavailable。
    load_case : dict, optional
        显式一阶材料力学解析载荷工况（cantilever_end_load /
        simply_supported_center_load / uniaxial_tension）；提供后 ``fea_stress`` 变成
        ``status="analytical_estimate"``（非 3D 有限元）；默认 None 保持旧 unavailable。
    cost_quantity : int
        成本估算批量（≥1，默认 1），起步/编程费按数量摊薄。

    Raises
    ------
    ValueError
        Invalid process id, unknown material id, non-object measurement, or missing geometry file.
    """
    if process is not None and str(process) not in PROCESS_IDS:
        raise ValueError(f"invalid process {process!r}; allowed: {list(PROCESS_IDS)}")
    material = None
    if material_id is not None:
        material = get_material(material_id)
        if material is None:
            raise ValueError(f"unknown material_id {material_id!r}; see ais.engineering.materials")
    if not _is_num(infill_fraction) or not (0.0 <= float(infill_fraction) <= 1.0):
        raise ValueError(f"infill_fraction must be a number in [0, 1], got {infill_fraction!r}")
    if not _is_num(fdm_shell_thickness_mm) or float(fdm_shell_thickness_mm) <= 0:
        raise ValueError(f"fdm_shell_thickness_mm must be > 0, got {fdm_shell_thickness_mm!r}")
    if not (isinstance(fdm_build_volume_mm, Sequence) and len(fdm_build_volume_mm) == 3 and all(_is_num(x) and float(x) > 0 for x in fdm_build_volume_mm)):
        raise ValueError("fdm_build_volume_mm must be 3 positive numbers")
    if not (
        isinstance(cnc_reference_envelope_mm, Sequence)
        and len(cnc_reference_envelope_mm) == 3
        and all(_is_num(x) and float(x) > 0 for x in cnc_reference_envelope_mm)
    ):
        raise ValueError("cnc_reference_envelope_mm must be 3 positive numbers")
    if isinstance(cost_quantity, bool) or not isinstance(cost_quantity, int) or cost_quantity < 1:
        raise ValueError(f"cost_quantity must be a positive integer >= 1, got {cost_quantity!r}")
    if mating_parts is not None and isinstance(mating_parts, (str, bytes, Mapping)):
        raise EngineeringInputError("INVALID_MATING_PART", "mating_parts must be a list of part objects or strings")
    if load_case is not None and not isinstance(load_case, Mapping):
        raise EngineeringInputError("INVALID_LOAD_CASE", "load_case must be an object")

    resolved_process, process_basis = resolve_process(process, material)

    geometry = _build_geometry(
        step_path=step_path,
        stl_path=stl_path,
        measurement=measurement,
        sandbox_config=sandbox_config,
    )

    items: dict[str, dict[str, Any]] = {}
    items["mass_g"] = _mass_item(
        geometry,
        material,
        resolved_process,
        infill_fraction=float(infill_fraction),
        shell_thickness_mm=float(fdm_shell_thickness_mm),
    )
    items["center_of_mass"] = _com_item(geometry)
    items["bounding_box"] = _bbox_item(geometry)
    items["geometry_validity"] = _validity_item(geometry)

    if resolved_process == "fdm_3d_print":
        items["fdm_build_volume"] = _fdm_build_volume_item(geometry, fdm_build_volume_mm)
        items["fdm_wall_thickness"] = _fdm_wall_item(
            part_spec,
            geometry,
            min_wall_mm=FDM_MIN_WALL_MM,
            recommended_mm=FDM_RECOMMENDED_WALL_MM,
        )
        items["fdm_overhang_support"] = _fdm_overhang_item(geometry)
        items["fdm_small_holes"] = _fdm_small_holes_item(part_spec, geometry, small_hole_mm=FDM_SMALL_HOLE_MM)
    elif resolved_process == "cnc_milling":
        items["cnc_envelope"] = _cnc_envelope_item(geometry, cnc_reference_envelope_mm, CNC_STOCK_MARGIN_MM)
        items["cnc_deep_hole_ratio"] = _cnc_deep_hole_item(geometry, CNC_DEEP_HOLE_RATIO)
        items["cnc_internal_corner_fillet"] = _cnc_internal_corner_item(part_spec, geometry)
        items["cnc_multi_setup"] = _cnc_multi_setup_item(part_spec, geometry)

    extended_mode = bool(include_estimates) or (mating_parts is not None) or (load_case is not None)
    fea_probe = probe_fea_solvers()

    if extended_mode:
        items["interference_check"] = _interference_item(
            step_path=step_path, stl_path=stl_path, mating_parts=mating_parts
        )
        items["cost_estimate"] = _cost_item(
            geometry,
            material,
            resolved_process,
            part_spec=part_spec,
            infill_fraction=float(infill_fraction),
            shell_thickness_mm=float(fdm_shell_thickness_mm),
            quantity=int(cost_quantity),
            requested=bool(include_estimates),
        )
        items["fea_stress"] = _fea_stress_item(material, load_case=load_case, probe=fea_probe)
    else:
        for nid, meta in NOT_IMPLEMENTED_ITEMS.items():
            if nid == "interference_check":
                reason = "single_part_no_mating_geometry"
                extra: dict[str, Any] = {"reason": reason}
                details: dict[str, Any] = {
                    "implemented": False,
                    "reason": reason,
                    "how_to_enable": "analyze(mating_parts=[...]) 或 POST /api/v2/engineering/analyze 传入 mating_parts",
                }
            elif nid == "cost_estimate":
                reason = "cost_estimate_not_requested"
                extra = {"reason": reason}
                details = {
                    "implemented": False,
                    "reason": reason,
                    "how_to_enable": "analyze(include_estimates=True) 或 POST /api/v2/engineering/cost-estimate",
                }
            else:  # fea_stress
                reasons = ([] if fea_probe.get("available") else ["fea_solver_not_installed"]) + [
                    "no_load_case_provided"
                ]
                extra = {"reason": reasons[0], "reasons": reasons}
                details = {
                    "implemented": False,
                    "reason": reasons[0],
                    "reasons": reasons,
                    "required_input": "load_case（标准解析载荷工况）或真实 FEA 求解器接入",
                    "fea_probe_available": bool(fea_probe.get("available")),
                }
            items[nid] = _item(
                nid,
                meta["title"],
                status="unavailable",
                value=None,
                unit=None,
                basis="未实现：待后续阶段接入真实数据源",
                assumptions=[],
                uncertainty="不适用（未计算）",
                message=meta["message"],
                details=details,
                extra=extra,
            )

    counts: dict[str, int] = {s: 0 for s in _STATUSES}
    for it in items.values():
        counts[it["status"]] = counts.get(it["status"], 0) + 1
    warnings = [k for k, v in items.items() if v["status"] == "warn"]
    unavailable = [k for k, v in items.items() if v["status"] == "unavailable"]

    process_info: dict[str, Any] = {
        "requested": "auto" if process in (None, "") else str(process),
        "resolved": resolved_process,
        "resolved_label": PROCESS_LABELS.get(resolved_process) if resolved_process else None,
        "basis": process_basis,
        "assumptions": ["process=auto 时按材料库 typical_processes 自动选择（金属→CNC 铣削、塑料→FDM 打印）；可显式指定 process 覆盖"],
        "implemented_processes": list(IMPLEMENTED_PROCESSES),
    }
    if resolved_process is None:
        process_info["message"] = "未能判定工艺（process=auto 且无材料）；未执行 FDM/CNC 工艺适配检查。"

    report: dict[str, Any] = {
        "schema_version": "1.0",
        "module": "engineering_advisor",
        "title": "AI 工程设计顾问（Phase 2 模块 E MVP）",
        "disclaimer": (
            "所有数值基于真实几何测量（build123d/OCCT B-rep 或 trimesh 网格）与材料典型参考值；"
            "每条结论均附计算依据、显式假设与不确定性；未实现项标 unavailable，不伪造数字。"
        ),
        "inputs": {
            "material_id": material["id"] if material else None,
            "process_requested": "auto" if process in (None, "") else str(process),
            "has_measurement": measurement is not None,
            "has_part_spec": isinstance(part_spec, Mapping),
            "has_step": step_path is not None,
            "has_stl": stl_path is not None,
            "infill_fraction": float(infill_fraction) if resolved_process == "fdm_3d_print" else None,
            "include_estimates": bool(include_estimates),
            "has_mating_parts": mating_parts is not None,
            "mating_part_count": len(mating_parts) if isinstance(mating_parts, (list, tuple)) else None,
            "has_load_case": load_case is not None,
            "cost_quantity": int(cost_quantity),
        },
        "geometry": geometry,
        "material": material,
        "process": process_info,
        "items": items,
        "summary": {
            "item_count": len(items),
            "counts": counts,
            "warnings": warnings,
            "unavailable": unavailable,
        },
    }
    return report


__all__ = [
    "CNC_DEEP_HOLE_RATIO",
    "CNC_REFERENCE_ENVELOPE_MM",
    "FDM_DESKTOP_BUILD_VOLUME_MM",
    "FDM_INFILL_DEFAULT",
    "FDM_MIN_WALL_MM",
    "FDM_OVERHANG_ANGLE_DEG",
    "FDM_RECOMMENDED_WALL_MM",
    "FDM_SHELL_THICKNESS_MM",
    "FDM_SMALL_HOLE_MM",
    "IMPLEMENTED_PROCESSES",
    "NOT_IMPLEMENTED_ITEMS",
    "PROCESS_IDS",
    "analyze",
    "resolve_process",
]
