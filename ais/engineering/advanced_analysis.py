"""D7 高级工程分析：确定性几何/力学解析分析 + FEA/CFD/模态/疲劳诚实边界。

本模块只读复用仓内既有依赖（``numpy`` / ``trimesh`` / ``build123d`` / ``ais.engineering.materials``），
零新依赖、零外呼、零密钥。

## 能真做的（全部真实计算，带依据/公式/假设/局限）

  * ``compute_inertia`` —— 质心与转动惯量张量：真实 OCCT B-rep 质量属性
    （``Shape.center()`` / ``Shape.matrix_of_inertia``，单位密度 mm⁵）或真实闭合三角网格
    （``trimesh`` 体积分）结合材料密度/调用方密度，输出体积、质量、质心、
    惯性张量（g·mm² 与 kg·m²）、主转动惯量与主轴；附长方体/圆柱/球/圆环体闭式解析对账公式。
  * ``stability_analysis`` —— 刚体静力学几何判据：给定重力方向与支撑底面多边形，
    计算质心在支撑平面的投影是否落入支撑凸包内、到最近边的倾覆裕度（mm）、质心离支撑面高度
    与几何倾覆角。诚实标明「刚体静力学几何判据」，未计摩擦/变形/惯性力/外载。
  * ``thermal_resistance_planar`` / ``thermal_resistance_cylindrical`` —— 一维稳态导热热阻
    闭式公式（串联平壁 ``R_i=t_i/(k_i·A)``；圆筒壁 ``R=ln(r_o/r_i)/(2πkL)``），
    强制 ``analytical_estimate=True`` + 假设 + 局限性。
  * ``euler_buckling`` —— 欧拉细长柱临界屈曲载荷 ``Pcr = π²EI/(KL)²`` 闭式公式，
    支持矩形/圆截面惯性矩、长度系数预设、长细比与临界应力、屈服强度越界告警。
  * ``overhang_analysis`` —— 3D 打印悬垂与支撑风险：真实统计三角网格面法向与成型方向
    （默认 +Z）的悬垂角 ``α = asin(−n·b)``（向下法向 = 90° 最差、竖直壁 = 0°），
    输出 >45° / >60° 悬垂面积与占比、贴床面积、支撑区域连通分量、6 个轴向摆放候选的
    真实悬垂对比与推荐成型方向。诚实标明是网格几何启发式，未做切片器模拟。

## 绝不冒充的（3D FEA / CFD / 模态 / 疲劳）

  * 只用 ``shutil.which`` 探测本机是否有 CalculiX ``ccx`` / Code_Aster ``as_run`` /
    ElmerSolver / GetDP / OpenFOAM ``simpleFoam`` / SU2 等求解器可执行文件；
  * 本模块**不运行**任何 3D 求解器、不划分网格、不输出任何伪造应力/位移/温度/模态/寿命数字；
  * 结果恒为 ``available=False``、``status="unavailable"``、
    ``fea_3d_performed=False`` / ``cfd_performed=False`` / ``modal_performed=False`` /
    ``fatigue_performed=False``，原因 ``fea_solver_not_installed``（或对应原因）；
  * 对应 HTTP 端点一律返回诚实 ``503 SOLVER_UNAVAILABLE``。

所有长度 mm、质量 g、密度 g/cm³、面积 mm²、力 N、应力 MPa（=N/mm²）、热导率 W/(m·K)、
热阻 K/W。异常输入抛出带 ``code`` / ``message`` / ``details`` 的 ``AnalysisInputError``。
"""

from __future__ import annotations

import math
import shutil
from typing import Any, Callable, Mapping, Sequence

import numpy as np
import trimesh

from ais.engineering.advanced_surfaces import (
    QUALITY_MESH_ANGULAR_TOLERANCE_RAD,
    QUALITY_MESH_TOLERANCE_MM,
    SurfaceGeometry,
    mesh_from_shape_with_info,
)
from ais.engineering.errors import EngineeringInputError
from ais.engineering.materials import MATERIAL_DISCLAIMER, get_material, material_ids

MODULE_NAME = "advanced_analysis"
ANALYSIS_SCHEMA_VERSION = "1.0"

# 惯量/质量换算常量
KG_M2_PER_G_MM2 = 1e-9
"""1 g·mm² = 1e-3 kg × 1e-6 m² = 1e-9 kg·m²"""

INERTIA_DISCLAIMER = (
    "几何质量属性由 OCCT B-rep（或真实闭合三角网格）积分得到；材料密度为典型参考值/调用方给定值，"
    "实际零件质量与惯量随批号密度、加工公差、内部空腔/装配件变化。本结果不是动力学仿真。"
)
STABILITY_DISCLAIMER = (
    "刚体静力学几何判据：只判断质心在重力方向的投影是否落在支撑点凸包内并给出几何倾覆裕度；"
    "未计入摩擦力、接触变形、弹性失稳、惯性力/风载/振动、多支撑受力分配等，不构成结构安全认证。"
)
THERMAL_DISCLAIMER = (
    "一维稳态导热解析估算：假设无边缘/侧面漏热、无接触热阻、材料均质且 k 不随温度变化；"
    "瞬态、对流场、辐射、接触界面与三维热扩散需数值求解。"
)
BUCKLING_DISCLAIMER = (
    "欧拉细长柱弹性屈曲闭式解：假设理想直杆、均质弹性小变形、两端理想约束、载荷沿轴线；"
    "未计入初始缺陷、残余应力、塑性屈服、局部板屈曲与扭转屈曲；实际设计须按规范折减与校核。"
)
OVERHANG_DISCLAIMER = (
    "悬垂/支撑风险为真实三角网格几何统计的启发式估计（面法向 × 面积；悬垂角 α = asin(−n·b)）；"
    "未运行切片器/热变形/桥接/支撑可达性分析，打印结果还受材料收缩、桥接长度、喷头与冷却影响。"
)
HONESTY_NOTE_3D = (
    "本模块绝不冒充 3D 有限元/流体/模态/疲劳仿真：未运行任何 3D 求解器，不输出任何伪造的"
    "应力、位移、温度、模态或寿命数字；只诚实探测求解器可执行文件是否存在并如实返回不可用。"
)


# --------------------------------------------------------------------------- #
# 结构化错误
# --------------------------------------------------------------------------- #
class AnalysisInputError(ValueError):
    """Structured analysis input error with stable machine-readable ``code``."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            out["details"] = dict(self.details)
        return out


def _finite(value: Any, field_name: str, *, code: str = "INVALID_PARAMETER") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AnalysisInputError(code, f"{field_name} must be a finite number", field=field_name, value=repr(value))
    out = float(value)
    if not math.isfinite(out):
        raise AnalysisInputError(code, f"{field_name} must be finite (no NaN/Inf)", field=field_name, value=repr(value))
    return out


def _positive(value: Any, field_name: str, *, code: str = "INVALID_PARAMETER") -> float:
    out = _finite(value, field_name, code=code)
    if out <= 0.0:
        raise AnalysisInputError(code, f"{field_name} must be > 0 (got {out})", field=field_name, value=out)
    return out


def _vec3(value: Any, field_name: str, *, code: str = "INVALID_PARAMETER") -> np.ndarray:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 3:
        raise AnalysisInputError(code, f"{field_name} must be a 3-element number list", field=field_name, value=repr(value))
    arr = np.array([_finite(value[i], f"{field_name}[{i}]", code=code) for i in range(3)], dtype=float)
    return arr


def _round_list(values: Any, ndigits: int = 10) -> list[float]:
    return [round(float(v), ndigits) for v in np.asarray(values, dtype=float).ravel()]


# --------------------------------------------------------------------------- #
# 密度解析（复用既有材料库）
# --------------------------------------------------------------------------- #
def resolve_density(*, density_g_cm3: Any = None, material_id: Any = None) -> dict[str, Any]:
    """Resolve material density (g/cm³) from explicit value or the existing material library."""
    if density_g_cm3 is None and material_id is None:
        raise AnalysisInputError(
            "DENSITY_REQUIRED",
            "provide density_g_cm3 or material_id (mass and inertia need a density)",
        )
    if density_g_cm3 is not None and material_id is not None:
        raise AnalysisInputError(
            "CONFLICTING_DENSITY",
            "provide either density_g_cm3 or material_id, not both",
        )
    if material_id is not None:
        if not isinstance(material_id, str) or not material_id.strip():
            raise AnalysisInputError("INVALID_MATERIAL", "material_id must be a non-empty string", value=repr(material_id))
        try:
            mat = get_material(material_id.strip())
        except EngineeringInputError as exc:  # pragma: no cover - get_material currently returns None
            raise AnalysisInputError("UNKNOWN_MATERIAL", exc.message, material_id=material_id, **exc.details) from None
        if mat is None:
            raise AnalysisInputError(
                "UNKNOWN_MATERIAL",
                f"unknown material_id {material_id!r}; use a material from the library or pass density_g_cm3",
                material_id=material_id,
                available=list(material_ids()),
            )
        rho = float(mat["density_g_cm3"])
        return {
            "density_g_cm3": rho,
            "density_source": "material_library",
            "material_id": mat.get("id"),
            "material_name": mat.get("name"),
            "density_range_g_cm3": list(mat.get("density_range_g_cm3") or []),
            "density_uncertainty": mat.get("density_uncertainty"),
            "material_disclaimer": mat.get("disclaimer", MATERIAL_DISCLAIMER),
        }
    rho = _positive(density_g_cm3, "density_g_cm3")
    return {
        "density_g_cm3": rho,
        "density_source": "caller_supplied",
        "material_id": None,
        "material_name": None,
        "density_range_g_cm3": None,
        "density_uncertainty": "由调用方给定，未经材料库复核",
        "material_disclaimer": None,
    }


# --------------------------------------------------------------------------- #
# 1) 质心与转动惯量张量
# --------------------------------------------------------------------------- #
def _symmetrize(m: np.ndarray) -> np.ndarray:
    return 0.5 * (m + m.T)


def compute_inertia(
    geometry: Any,
    *,
    density_g_cm3: Any = None,
    material_id: Any = None,
    source: str = "auto",
    mesh_tolerance_mm: float = 0.001,
    mesh_angular_tolerance_rad: float = 0.02,
) -> dict[str, Any]:
    """Mass, centroid and inertia tensor of a solid about its centroid.

    ``geometry`` may be a :class:`SurfaceGeometry`, a build123d/OCCT shape or a
    closed ``trimesh.Trimesh``. OCCT source uses ``Shape.center()`` /
    ``Shape.matrix_of_inertia`` (unit-density mm⁵ about centroid); mesh source
    uses trimesh volume integration on a closed watertight mesh.
    """
    dens = resolve_density(density_g_cm3=density_g_cm3, material_id=material_id)
    rho = dens["density_g_cm3"]
    src = str(source).strip().lower()
    if src not in ("auto", "occt", "mesh"):
        raise AnalysisInputError("INVALID_PARAMETER", "source must be auto | occt | mesh", field="source", value=source)

    is_mesh_input = isinstance(geometry, trimesh.Trimesh)
    if src == "auto":
        src = "mesh" if is_mesh_input else "occt"
    if src == "occt" and is_mesh_input:
        raise AnalysisInputError("INVALID_INPUT", "source='occt' requires a build123d/OCCT shape, not a mesh")

    if src == "occt":
        shape = geometry.shape if isinstance(geometry, SurfaceGeometry) else geometry
        if not hasattr(shape, "volume") or not hasattr(shape, "matrix_of_inertia"):
            raise AnalysisInputError("INVALID_INPUT", "expected SurfaceGeometry or build123d shape")
        try:
            is_valid_v = shape.is_valid
            valid = bool(is_valid_v() if callable(is_valid_v) else is_valid_v)
            volume = float(shape.volume)
            center = shape.center()
            centroid = np.array([float(center.X), float(center.Y), float(center.Z)], dtype=float)
            moi = np.array(shape.matrix_of_inertia, dtype=float).reshape(3, 3)
        except Exception as exc:  # noqa: BLE001
            raise AnalysisInputError("INVALID_GEOMETRY", f"could not read OCCT mass properties: {type(exc).__name__}") from None
        if not valid or not math.isfinite(volume) or volume <= 0.0:
            raise AnalysisInputError(
                "INVALID_GEOMETRY", "OCCT shape is not a valid positive-volume solid", valid=valid, volume_mm3=volume
            )
        method = "occt_shape_mass_properties"
        basis = (
            "OCCT B-rep 质量属性：Shape.volume / Shape.center() / Shape.matrix_of_inertia"
            "（单位密度、关于质心、单位 mm⁵）× 密度（g/mm³ = g/cm³ ÷ 1000）"
        )
        extra = {"occt_is_valid": valid}
    else:
        if isinstance(geometry, trimesh.Trimesh):
            mesh = geometry
        elif isinstance(geometry, SurfaceGeometry):
            mesh, _info = mesh_from_shape_with_info(geometry.shape, mesh_tolerance_mm, mesh_angular_tolerance_rad)
        else:
            mesh, _info = mesh_from_shape_with_info(geometry, mesh_tolerance_mm, mesh_angular_tolerance_rad)
        if not (bool(mesh.is_watertight) and bool(mesh.is_volume) and float(mesh.volume) > 0.0):
            raise AnalysisInputError(
                "MESH_NOT_CLOSED",
                "mesh inertia requires a closed, watertight, positive-volume mesh",
                watertight=bool(mesh.is_watertight),
                is_volume=bool(mesh.is_volume),
                volume_mm3=float(mesh.volume),
            )
        volume = float(mesh.volume)
        centroid = np.asarray(mesh.center_mass, dtype=float).reshape(3)
        moi = np.asarray(mesh.moment_inertia, dtype=float).reshape(3, 3)
        method = "trimesh_mesh_integration"
        basis = (
            "闭合三角网格体积分（trimesh center_mass / moment_inertia，单位密度、关于质心、单位 mm⁵）"
            "× 密度（g/mm³ = g/cm³ ÷ 1000）；网格由 OCCT 三角化得到"
        )
        extra = {
            "mesh_watertight": True,
            "mesh_vertices": int(len(mesh.vertices)),
            "mesh_faces": int(len(mesh.faces)),
        }

    moi = _symmetrize(moi)
    volume_cm3 = volume / 1000.0
    mass_g = volume_cm3 * rho
    tensor_g_mm2 = moi * (rho / 1000.0)
    tensor_kg_m2 = tensor_g_mm2 * KG_M2_PER_G_MM2
    eigvals, eigvecs = np.linalg.eigh(_symmetrize(tensor_g_mm2))
    order = np.argsort(eigvals)
    eigvals = eigvals[order]
    eigvecs = eigvecs[:, order]
    for i in range(3):
        v = eigvecs[:, i]
        if v[np.argmax(np.abs(v))] < 0:
            eigvecs[:, i] = -v
    principal_g_mm2 = [float(v) for v in eigvals]
    principal_kg_m2 = [float(v) * KG_M2_PER_G_MM2 for v in eigvals]
    principal_axes = [[round(float(x), 10) for x in eigvecs[:, i]] for i in range(3)]
    # physical validity: symmetric positive semidefinite + triangle inequality
    psd = bool(np.all(eigvals >= -1e-9 * max(1.0, float(abs(eigvals).max()))))
    tri_ok = bool(principal_g_mm2[0] + principal_g_mm2[1] >= principal_g_mm2[2] * (1.0 - 1e-9))

    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "inertia_tensor",
        "executed": True,
        "simulation_performed": False,
        "method": method,
        "source": src,
        "density": dens,
        "density_g_cm3": rho,
        "volume_mm3": round(volume, 9),
        "volume_cm3": round(volume_cm3, 9),
        "mass_g": round(mass_g, 9),
        "mass_kg": round(mass_g / 1000.0, 12),
        "centroid_mm": _round_list(centroid, 9),
        "inertia_tensor_g_mm2": [[round(float(v), 6) for v in row] for row in tensor_g_mm2],
        "inertia_tensor_kg_m2": [[float(f"{v:.12e}") for v in row] for row in tensor_kg_m2],
        "diagonal_moments_g_mm2": {
            "Ixx": round(float(tensor_g_mm2[0, 0]), 6),
            "Iyy": round(float(tensor_g_mm2[1, 1]), 6),
            "Izz": round(float(tensor_g_mm2[2, 2]), 6),
        },
        "principal_moments_g_mm2": {
            "I1": round(principal_g_mm2[0], 6),
            "I2": round(principal_g_mm2[1], 6),
            "I3": round(principal_g_mm2[2], 6),
            "sorted_ascending": [round(v, 6) for v in principal_g_mm2],
        },
        "principal_moments_kg_m2": {
            "I1": float(f"{principal_kg_m2[0]:.12e}"),
            "I2": float(f"{principal_kg_m2[1]:.12e}"),
            "I3": float(f"{principal_kg_m2[2]:.12e}"),
            "sorted_ascending": [float(f"{v:.12e}") for v in principal_kg_m2],
        },
        "principal_axes": principal_axes,
        "checks": {
            "positive_definite": psd,
            "principal_triangle_inequality": tri_ok,
            "centroid_finite": bool(np.all(np.isfinite(centroid))),
        },
        "units": {
            "volume": "mm^3",
            "mass": "g (kg also given)",
            "centroid": "mm",
            "inertia_g_mm2": "g·mm^2",
            "inertia_kg_m2": "kg·m^2",
        },
        "basis": basis,
        "assumptions": [
            "均质等密度刚体（密度取材料库典型值或调用方给定值），未计装配件/内部空腔/涂层",
            "惯性张量关于质心（非关于原点）；OCCT/trimesh 均以单位密度积分为 mm^5 再乘密度",
            "单位换算：mass_g = volume_mm³ × ρ(g/cm³) / 1000；I(g·mm²) = I_mm⁵ × ρ / 1000；1 g·mm² = 1e-9 kg·m²",
        ],
        "limitations": [INERTIA_DISCLAIMER],
        "extra": extra,
    }


def analytic_box_inertia(length_mm: float, width_mm: float, height_mm: float, density_g_cm3: float) -> dict[str, Any]:
    """Closed-form mass properties of a solid cuboid centered at the origin (X=length, Y=width, Z=height)."""
    l = _positive(length_mm, "length_mm")
    w = _positive(width_mm, "width_mm")
    h = _positive(height_mm, "height_mm")
    rho = _positive(density_g_cm3, "density_g_cm3")
    volume = l * w * h
    mass = volume * rho / 1000.0
    ixx = mass * (w * w + h * h) / 12.0
    iyy = mass * (l * l + h * h) / 12.0
    izz = mass * (l * l + w * w) / 12.0
    return {
        "shape": "box",
        "volume_mm3": volume,
        "mass_g": mass,
        "centroid_mm": [0.0, 0.0, 0.0],
        "inertia_tensor_g_mm2": [[ixx, 0.0, 0.0], [0.0, iyy, 0.0], [0.0, 0.0, izz]],
        "formulas": {
            "volume": "L·W·H",
            "Ixx": "m(W² + H²)/12",
            "Iyy": "m(L² + H²)/12",
            "Izz": "m(L² + W²)/12",
        },
    }


def analytic_cylinder_inertia(radius_mm: float, height_mm: float, density_g_cm3: float) -> dict[str, Any]:
    """Closed-form mass properties of a solid cylinder with axis along Z, centered at the origin."""
    r = _positive(radius_mm, "radius_mm")
    h = _positive(height_mm, "height_mm")
    rho = _positive(density_g_cm3, "density_g_cm3")
    volume = math.pi * r * r * h
    mass = volume * rho / 1000.0
    ixx = mass * (3.0 * r * r + h * h) / 12.0
    izz = mass * r * r / 2.0
    return {
        "shape": "cylinder",
        "volume_mm3": volume,
        "mass_g": mass,
        "centroid_mm": [0.0, 0.0, 0.0],
        "inertia_tensor_g_mm2": [[ixx, 0.0, 0.0], [0.0, ixx, 0.0], [0.0, 0.0, izz]],
        "formulas": {
            "volume": "πr²h",
            "Ixx=Iyy": "m(3r² + h²)/12",
            "Izz": "m·r²/2",
        },
    }


def analytic_sphere_inertia(radius_mm: float, density_g_cm3: float) -> dict[str, Any]:
    """Closed-form mass properties of a solid sphere: I = 2/5·m·r²."""
    r = _positive(radius_mm, "radius_mm")
    rho = _positive(density_g_cm3, "density_g_cm3")
    volume = 4.0 / 3.0 * math.pi * r**3
    mass = volume * rho / 1000.0
    i = 0.4 * mass * r * r
    return {
        "shape": "sphere",
        "volume_mm3": volume,
        "mass_g": mass,
        "centroid_mm": [0.0, 0.0, 0.0],
        "inertia_tensor_g_mm2": [[i, 0.0, 0.0], [0.0, i, 0.0], [0.0, 0.0, i]],
        "formulas": {"volume": "4/3·πr³", "Ixx=Iyy=Izz": "2/5·m·r²"},
    }


def analytic_torus_inertia(major_radius_mm: float, minor_radius_mm: float, density_g_cm3: float) -> dict[str, Any]:
    """Closed-form mass properties of a torus about Z (axis): V=2π²Rr², Izz=m(R²+3r²/4), Ixx=Iyy=m(R²/2+5r²/8)."""
    big = _positive(major_radius_mm, "major_radius_mm")
    small = _positive(minor_radius_mm, "minor_radius_mm")
    rho = _positive(density_g_cm3, "density_g_cm3")
    if small >= big:
        raise AnalysisInputError("INVALID_PARAMETER", "torus minor_radius_mm must be < major_radius_mm")
    volume = 2.0 * math.pi**2 * big * small * small
    mass = volume * rho / 1000.0
    izz = mass * (big * big + 3.0 * small * small / 4.0)
    ixx = mass * (big * big / 2.0 + 5.0 * small * small / 8.0)
    return {
        "shape": "torus",
        "volume_mm3": volume,
        "mass_g": mass,
        "centroid_mm": [0.0, 0.0, 0.0],
        "inertia_tensor_g_mm2": [[ixx, 0.0, 0.0], [0.0, ixx, 0.0], [0.0, 0.0, izz]],
        "formulas": {"volume": "2π²Rr²", "Izz": "m(R² + 3r²/4)", "Ixx=Iyy": "m(R²/2 + 5r²/8)"},
    }


# --------------------------------------------------------------------------- #
# 2) 稳定性 / 静平衡（刚体静力学几何判据）
# --------------------------------------------------------------------------- #
def _convex_hull_2d(points: np.ndarray) -> list[int]:
    """Monotone-chain convex hull; returns indices in CCW order."""
    n = len(points)
    order = sorted(range(n), key=lambda i: (float(points[i, 0]), float(points[i, 1])))

    def _cross(o: np.ndarray, a: np.ndarray, b: np.ndarray) -> float:
        return float((a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]))

    lower: list[int] = []
    for i in order:
        while len(lower) >= 2 and _cross(points[lower[-2]], points[lower[-1]], points[i]) <= 1e-12:
            lower.pop()
        lower.append(i)
    upper: list[int] = []
    for i in reversed(order):
        while len(upper) >= 2 and _cross(points[upper[-2]], points[upper[-1]], points[i]) <= 1e-12:
            upper.pop()
        upper.append(i)
    hull = lower[:-1] + upper[:-1]
    return hull


def stability_analysis(
    centroid_mm: Sequence[float],
    support_points: Sequence[Sequence[float]],
    *,
    gravity: Sequence[float] = (0.0, 0.0, -1.0),
    tolerance_mm: float = 0.0,
) -> dict[str, Any]:
    """Rigid-body static geometric tipping criterion: COM projection vs support convex hull.

    ``support_points`` are the support/contact points (3D, or 2D treated as z=0)
    that define the support footprint. ``gravity`` is the gravity direction in
    the model frame. The centroid is projected along ``gravity`` onto the
    support plane; the signed distance from that projection to the convex hull
    of the support points is the tipping margin in mm (positive = inside).
    """
    c = _vec3(centroid_mm, "centroid_mm")
    g = _vec3(gravity, "gravity")
    tol = _finite(tolerance_mm, "tolerance_mm")
    if tol < 0:
        raise AnalysisInputError("INVALID_PARAMETER", "tolerance_mm must be >= 0", tolerance_mm=tol)
    g_norm = float(np.linalg.norm(g))
    if g_norm <= 1e-12:
        raise AnalysisInputError("INVALID_PARAMETER", "gravity must be a non-zero 3D vector", gravity=list(gravity))
    g_hat = g / g_norm
    up = -g_hat

    if not isinstance(support_points, Sequence) or isinstance(support_points, (str, bytes)) or len(support_points) < 3:
        raise AnalysisInputError(
            "DEGENERATE_SUPPORT_POLYGON", "support_points must contain at least 3 points", count=len(support_points) if isinstance(support_points, Sequence) else 0
        )
    pts = []
    for i, p in enumerate(support_points):
        if not isinstance(p, Sequence) or isinstance(p, (str, bytes)) or len(p) not in (2, 3):
            raise AnalysisInputError("INVALID_PARAMETER", f"support_points[{i}] must be [x,y] or [x,y,z]", index=i)
        if len(p) == 2:
            pts.append([_finite(p[0], f"support_points[{i}][0]"), _finite(p[1], f"support_points[{i}][1]"), 0.0])
        else:
            pts.append([_finite(p[j], f"support_points[{i}][{j}]") for j in range(3)])
    P = np.array(pts, dtype=float)
    if len(P) < 3:
        raise AnalysisInputError("DEGENERATE_SUPPORT_POLYGON", "support_points must contain at least 3 points")

    # orthonormal basis (u, v) perpendicular to up, right-handed with up
    helper = np.array([1.0, 0.0, 0.0]) if abs(float(up[0])) < 0.9 else np.array([0.0, 1.0, 0.0])
    u = np.cross(up, helper)
    u = u / np.linalg.norm(u)
    v = np.cross(up, u)
    pts2 = np.stack([P @ u, P @ v], axis=1)
    hull_idx = _convex_hull_2d(pts2)
    if len(hull_idx) < 3:
        raise AnalysisInputError(
            "DEGENERATE_SUPPORT_POLYGON", "support points are collinear in the plane perpendicular to gravity", hull_vertices=len(hull_idx)
        )
    hull = pts2[hull_idx]
    # signed area (should be > 0 for CCW)
    area = 0.5 * sum(
        float(hull[i, 0] * hull[(i + 1) % len(hull), 1] - hull[(i + 1) % len(hull), 0] * hull[i, 1])
        for i in range(len(hull))
    )
    if abs(area) <= 1e-9:
        raise AnalysisInputError("DEGENERATE_SUPPORT_POLYGON", "support convex hull has zero area", area=area)
    if area < 0:
        hull = hull[::-1]
        area = -area

    c2 = np.array([float(c @ u), float(c @ v)])
    margins: list[float] = []
    for i in range(len(hull)):
        a = hull[i]
        b = hull[(i + 1) % len(hull)]
        edge = b - a
        elen = float(np.linalg.norm(edge))
        if elen <= 1e-12:
            continue
        # CCW polygon: inward normal is left of edge
        inward = np.array([-edge[1], edge[0]]) / elen
        margins.append(float((c2 - a) @ inward))
    margin = float(min(margins))

    heights = P @ up
    plane_height = float(np.mean(heights))
    coplanarity_residual = float(np.max(heights) - np.min(heights))
    height = float(c @ up - plane_height)
    inside = bool(margin >= 0.0)
    if margin > max(tol, 1e-12):
        status = "stable"
    elif margin >= -max(tol, 1e-12):
        status = "marginal"
    else:
        status = "unstable"
    tipping_angle = None
    if height > 1e-12 and margin >= 0.0:
        tipping_angle = round(math.degrees(math.atan2(margin, height)), 6)
    closest_edge = None
    if margins:
        k = int(np.argmin(margins))
        closest_edge = {
            "edge_index": k,
            "from_hull_point": [round(float(hull[k, 0]), 6), round(float(hull[k, 1]), 6)],
            "to_hull_point": [round(float(hull[(k + 1) % len(hull), 0]), 6), round(float(hull[(k + 1) % len(hull), 1]), 6)],
        }

    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "stability_static_geometric",
        "criterion": "rigid_body_static_geometric_criterion",
        "analytical_estimate": True,
        "status": status,
        "stable": bool(status == "stable"),
        "inside_support_polygon": inside,
        "tipping_margin_mm": round(margin, 6),
        "tolerance_mm": tol,
        "centroid_mm": _round_list(c, 6),
        "gravity_direction": _round_list(g_hat, 9),
        "up_direction": _round_list(up, 9),
        "support_points_count": int(len(P)),
        "support_hull_vertices": int(len(hull)),
        "support_hull_area_mm2": round(float(area), 6),
        "support_hull_2d_local": [[round(float(x), 6), round(float(y), 6)] for x, y in hull],
        "centroid_projection_2d_local": [round(float(c2[0]), 6), round(float(c2[1]), 6)],
        "height_above_support_plane_mm": round(height, 6),
        "support_plane_coplanarity_residual_mm": round(coplanarity_residual, 6),
        "tipping_angle_deg": tipping_angle,
        "closest_edge": closest_edge,
        "basis": "质心沿重力方向投影到支撑平面的二维坐标，与支撑点凸包逐边有向距离（内正外负）取最小值；倾覆角 = atan(裕度 / 质心离支撑面高度)",
        "assumptions": [
            "支撑点为刚体与支撑面的接触点，忽略摩擦力与接触变形",
            "支撑点近似共面（残差见 support_plane_coplanarity_residual_mm）",
            "质心高度 = 质心沿 −gravity 到支撑面平均高度的距离",
        ],
        "limitations": [STABILITY_DISCLAIMER],
    }


# --------------------------------------------------------------------------- #
# 3) 一维稳态导热热阻
# --------------------------------------------------------------------------- #
def thermal_resistance_planar(
    layers: Sequence[Mapping[str, Any]],
    *,
    area_mm2: float,
    delta_t_k: float | None = None,
    convection_h_w_m2k: float | None = None,
) -> dict[str, Any]:
    """1D steady-state series conduction resistance through planar layers.

    ``R_i = t_i/(k_i·A)`` with t_i in mm, k_i in W/(m·K), A in mm²; optional
    convective boundary ``R_conv = 1/(h·A)``; ``Q = ΔT / R_total``.
    """
    area = _positive(area_mm2, "area_mm2")
    if not isinstance(layers, Sequence) or isinstance(layers, (str, bytes)) or len(layers) < 1:
        raise AnalysisInputError("INVALID_LAYER", "layers must be a non-empty list")
    if len(layers) > 64:
        raise AnalysisInputError("INVALID_LAYER", "layers supports at most 64 layers", count=len(layers))
    area_m2 = area * 1e-6
    total = 0.0
    out_layers: list[dict[str, Any]] = []
    for i, layer in enumerate(layers):
        if not isinstance(layer, Mapping):
            raise AnalysisInputError("INVALID_LAYER", f"layers[{i}] must be a mapping", index=i)
        t = _positive(layer.get("thickness_mm"), f"layers[{i}].thickness_mm", code="INVALID_LAYER")
        k = _positive(layer.get("conductivity_w_mk"), f"layers[{i}].conductivity_w_mk", code="INVALID_LAYER")
        r_i = (t / 1000.0) / (k * area_m2)
        total += r_i
        out_layers.append(
            {
                "index": i,
                "name": str(layer.get("name", f"layer_{i}")),
                "thickness_mm": t,
                "conductivity_w_mk": k,
                "resistance_k_per_w": round(r_i, 12),
                "formula": "R = (t/1000) / (k · A_m2) = t_mm · 1000 / (k · A_mm2)",
            }
        )
    r_conv = None
    if convection_h_w_m2k is not None:
        h = _positive(convection_h_w_m2k, "convection_h_w_m2k")
        r_conv = 1.0 / (h * area_m2)
        total += r_conv
    if total <= 0.0:  # pragma: no cover - guarded by positive layers
        raise AnalysisInputError("INVALID_LAYER", "total thermal resistance must be > 0")
    out: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "thermal_resistance_1d",
        "mode": "planar_series",
        "analytical_estimate": True,
        "simulation_performed": False,
        "formula": "R_i = t_i/(k_i·A); R_conv = 1/(h·A); R_total = ΣR_i (+ R_conv); Q = ΔT / R_total",
        "area_mm2": area,
        "area_m2": area_m2,
        "layers": out_layers,
        "layer_resistances_k_per_w": [ly["resistance_k_per_w"] for ly in out_layers],
        "convection_resistance_k_per_w": round(r_conv, 12) if r_conv is not None else None,
        "total_resistance_k_per_w": round(total, 12),
        "units": {"resistance": "K/W", "conductivity": "W/(m·K)", "area": "mm^2", "thickness": "mm"},
    }
    if delta_t_k is not None:
        dt = _finite(delta_t_k, "delta_t_k")
        q = dt / total
        out["delta_t_k"] = dt
        out["heat_flow_w"] = round(q, 12)
        out["heat_flux_w_per_m2"] = round(q / area_m2, 12)
        out["heat_flux_w_per_mm2"] = round(q / area, 12)
    out["basis"] = "一维稳态串联热阻网络（傅里叶导热定律 R=L/(kA)）；实测 k 与厚度为输入值"
    out["assumptions"] = [
        "一维稳态导热：热流垂直穿过各层，忽略边缘/侧面漏热",
        "材料均质、各向同性，导热系数 k 不随温度变化，界面无接触热阻",
        "可选对流边界仅按牛顿冷却 h·A 处理，且与导热串联",
    ]
    out["limitations"] = [THERMAL_DISCLAIMER]
    return out


def thermal_resistance_cylindrical(
    *,
    r_inner_mm: float,
    r_outer_mm: float,
    length_mm: float,
    conductivity_w_mk: float,
    delta_t_k: float | None = None,
) -> dict[str, Any]:
    """Radial steady-state conduction resistance of a hollow cylinder: R = ln(r_o/r_i)/(2πkL)."""
    ri = _positive(r_inner_mm, "r_inner_mm")
    ro = _positive(r_outer_mm, "r_outer_mm")
    length = _positive(length_mm, "length_mm")
    k = _positive(conductivity_w_mk, "conductivity_w_mk")
    if ro <= ri:
        raise AnalysisInputError(
            "INVALID_PARAMETER", "r_outer_mm must be > r_inner_mm", r_inner_mm=ri, r_outer_mm=ro
        )
    length_m = length / 1000.0
    resistance = math.log(ro / ri) / (2.0 * math.pi * k * length_m)
    out: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "thermal_resistance_1d",
        "mode": "cylindrical_radial",
        "analytical_estimate": True,
        "simulation_performed": False,
        "formula": "R = ln(r_o / r_i) / (2π · k · L)",
        "r_inner_mm": ri,
        "r_outer_mm": ro,
        "length_mm": length,
        "length_m": length_m,
        "conductivity_w_mk": k,
        "total_resistance_k_per_w": round(resistance, 12),
        "units": {"resistance": "K/W", "length": "mm", "conductivity": "W/(m·K)"},
        "basis": "圆筒壁一维径向稳态导热解析解 R = ln(r_o/r_i)/(2πkL)（傅里叶定律积分形式）",
        "assumptions": [
            "无限长/绝热端面圆筒壁一维径向稳态导热，忽略轴向与端部漏热",
            "材料均质、k 不随温度变化，界面无接触热阻",
        ],
        "limitations": [THERMAL_DISCLAIMER],
    }
    if delta_t_k is not None:
        dt = _finite(delta_t_k, "delta_t_k")
        out["delta_t_k"] = dt
        out["heat_flow_w"] = round(dt / resistance, 12)
    return out


# --------------------------------------------------------------------------- #
# 4) 欧拉干细长柱临界屈曲载荷
# --------------------------------------------------------------------------- #
END_CONDITION_FACTORS: dict[str, float] = {
    "pinned_pinned": 1.0,
    "fixed_fixed": 0.5,
    "fixed_pinned": 0.7,
    "fixed_free": 2.0,
}


def second_moment_rectangle(width_mm: float, height_mm: float) -> dict[str, Any]:
    """Area moments of inertia of a solid rectangle: I = b·h³/12 about each centroidal axis."""
    b = _positive(width_mm, "width_mm")
    h = _positive(height_mm, "height_mm")
    i_about_x = b * h**3 / 12.0  # bending about x (deflection along y, height h)
    i_about_y = h * b**3 / 12.0
    return {
        "shape": "rectangle",
        "width_mm": b,
        "height_mm": h,
        "area_mm2": b * h,
        "I_weak_mm4": min(i_about_x, i_about_y),
        "I_strong_mm4": max(i_about_x, i_about_y),
        "I_about_x_mm4": i_about_x,
        "I_about_y_mm4": i_about_y,
        "formula": "A = b·h; I = b·h³/12 (about centroidal axis)",
    }


def second_moment_circle(diameter_mm: float) -> dict[str, Any]:
    """Area moment of inertia of a solid circle: I = π·d⁴/64, A = π·d²/4."""
    d = _positive(diameter_mm, "diameter_mm")
    return {
        "shape": "circle",
        "diameter_mm": d,
        "area_mm2": math.pi * d * d / 4.0,
        "I_weak_mm4": math.pi * d**4 / 64.0,
        "I_strong_mm4": math.pi * d**4 / 64.0,
        "formula": "A = πd²/4; I = πd⁴/64",
    }


def euler_buckling(
    *,
    youngs_modulus_mpa: float,
    length_mm: float,
    second_moment_mm4: float | None = None,
    section: Mapping[str, Any] | None = None,
    effective_length_factor: float | None = None,
    end_condition: str | None = None,
    axis: str = "weak",
    area_mm2: float | None = None,
    yield_strength_mpa: float | None = None,
) -> dict[str, Any]:
    """Euler critical buckling load of a slender column: Pcr = π²·E·I / (K·L)²."""
    e = _positive(youngs_modulus_mpa, "youngs_modulus_mpa")
    length = _positive(length_mm, "length_mm")
    if effective_length_factor is not None and end_condition is not None:
        raise AnalysisInputError(
            "CONFLICTING_PARAMETERS", "provide either effective_length_factor or end_condition, not both"
        )
    k_note = "default pinned_pinned K=1.0"
    if end_condition is not None:
        key = str(end_condition).strip().lower()
        if key not in END_CONDITION_FACTORS:
            raise AnalysisInputError(
                "INVALID_PARAMETER",
                "end_condition must be one of pinned_pinned | fixed_fixed | fixed_pinned | fixed_free",
                field="end_condition",
                value=end_condition,
            )
        k = END_CONDITION_FACTORS[key]
        k_note = f"end_condition={key}"
    elif effective_length_factor is not None:
        k = _positive(effective_length_factor, "effective_length_factor")
        k_note = "caller supplied effective_length_factor"
    else:
        k = 1.0

    section_info: dict[str, Any] | None = None
    i_val: float
    a_val: float | None = _positive(area_mm2, "area_mm2") if area_mm2 is not None else None
    if section is not None:
        if second_moment_mm4 is not None:
            raise AnalysisInputError("CONFLICTING_PARAMETERS", "provide either second_moment_mm4 or section, not both")
        if not isinstance(section, Mapping):
            raise AnalysisInputError("INVALID_SECTION", "section must be a mapping")
        stype = str(section.get("shape", "")).strip().lower()
        if stype == "rectangle":
            section_info = second_moment_rectangle(section.get("width_mm"), section.get("height_mm"))
        elif stype == "circle":
            section_info = second_moment_circle(section.get("diameter_mm"))
        else:
            raise AnalysisInputError("INVALID_SECTION", "section.shape must be rectangle | circle", shape=stype)
        ax = str(axis).strip().lower()
        if ax not in ("weak", "strong"):
            raise AnalysisInputError("INVALID_PARAMETER", "axis must be weak | strong", field="axis", value=axis)
        i_val = float(section_info["I_weak_mm4"] if ax == "weak" else section_info["I_strong_mm4"])
        if a_val is None:
            a_val = float(section_info["area_mm2"])
        section_info["axis_used"] = ax
    else:
        if second_moment_mm4 is None:
            raise AnalysisInputError("MISSING_PARAMETER", "provide second_moment_mm4 or section")
        i_val = _positive(second_moment_mm4, "second_moment_mm4")

    kl = k * length
    pcr = math.pi**2 * e * i_val / (kl * kl)
    out: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "euler_buckling",
        "analytical_estimate": True,
        "simulation_performed": False,
        "formula": "Pcr = π² · E · I / (K · L)²",
        "youngs_modulus_mpa": e,
        "second_moment_mm4": i_val,
        "length_mm": length,
        "effective_length_factor": k,
        "effective_length_factor_source": k_note,
        "effective_length_mm": round(kl, 9),
        "pcr_n": round(pcr, 9),
        "pcr_kn": round(pcr / 1000.0, 9),
        "section": section_info,
        "units": {"E": "MPa (N/mm²)", "I": "mm^4", "L": "mm", "Pcr": "N"},
    }
    warnings: list[str] = []
    if a_val is not None and a_val > 0.0:
        r_g = math.sqrt(i_val / a_val)
        slenderness = kl / r_g
        sigma_cr = pcr / a_val
        out["area_mm2"] = a_val
        out["radius_of_gyration_mm"] = round(r_g, 9)
        out["slenderness_ratio"] = round(slenderness, 9)
        out["critical_stress_mpa"] = round(sigma_cr, 9)
        if slenderness < 100.0:
            warnings.append(
                "slenderness_ratio < 100: 可能先发生屈服/弹塑性失稳而非弹性屈曲，欧拉公式结果偏不安全（100 为常用经验界，非唯一标准）"
            )
        if yield_strength_mpa is not None:
            sy = _positive(yield_strength_mpa, "yield_strength_mpa")
            out["yield_strength_mpa"] = sy
            out["euler_stress_over_yield"] = bool(sigma_cr > sy)
            if sigma_cr > sy:
                warnings.append(
                    "critical_stress_mpa > yield_strength_mpa: 欧拉弹性屈曲应力超过材料屈服强度，欧拉公式不适用，需按弹塑性屈曲/规范校核"
                )
    elif yield_strength_mpa is not None:
        _positive(yield_strength_mpa, "yield_strength_mpa")
    out["warnings"] = warnings
    out["basis"] = "经典欧拉细长柱弹性屈曲闭式解 Pcr = π²EI/(KL)²（E 单位 MPa=N/mm²，I 单位 mm⁴，L 单位 mm → Pcr 单位 N）"
    out["assumptions"] = [
        "理想直杆、均质各向同性线弹性、小变形、轴向受压，载荷沿轴线无偏心",
        "两端约束理想化为长度系数 K（pinned_pinned 1.0 / fixed_fixed 0.5 / fixed_pinned 0.7 / fixed_free 2.0）",
        "截面惯性矩取最小（weak）或指定轴；正应力不超过比例极限/屈服强度时公式才成立",
    ]
    out["limitations"] = [BUCKLING_DISCLAIMER]
    return out


# --------------------------------------------------------------------------- #
# 5) 3D 打印悬垂 / 支撑风险分析
# --------------------------------------------------------------------------- #
OVERHANG_RISK_RULE = (
    "fraction_of_total_area(>45°) == 0 -> none; < 5% -> low; < 20% -> moderate; >= 20% -> high"
)


def _coerce_mesh(geometry: Any, *, mesh_tolerance_mm: float, mesh_angular_tolerance_rad: float) -> tuple[trimesh.Trimesh, str]:
    if isinstance(geometry, trimesh.Trimesh):
        return geometry, "trimesh_mesh"
    if isinstance(geometry, SurfaceGeometry):
        mesh, _info = mesh_from_shape_with_info(geometry.shape, mesh_tolerance_mm, mesh_angular_tolerance_rad)
        return mesh, f"surface_geometry:{geometry.surface_type}"
    if hasattr(geometry, "tessellate") and hasattr(geometry, "volume"):
        mesh, _info = mesh_from_shape_with_info(geometry, mesh_tolerance_mm, mesh_angular_tolerance_rad)
        return mesh, "build123d_shape"
    raise AnalysisInputError("INVALID_INPUT", "expected SurfaceGeometry, build123d shape or trimesh.Trimesh", got=type(geometry).__name__)


def _overhang_stats(
    mesh: trimesh.Trimesh, build_dir: np.ndarray, thresholds_deg: Sequence[float]
) -> dict[str, Any]:
    normals = np.asarray(mesh.face_normals, dtype=float)
    areas = np.asarray(mesh.area_faces, dtype=float)
    tris = np.asarray(mesh.triangles, dtype=float)
    if normals.size == 0 or areas.size == 0:
        raise AnalysisInputError("EMPTY_MESH", "mesh has no triangles")
    b = build_dir / np.linalg.norm(build_dir)
    proj = tris @ b  # (F, 3)
    z_min = float(proj.min())
    diag = float(np.linalg.norm(mesh.bounds[1] - mesh.bounds[0]))
    eps = max(1e-4, 1e-6 * diag)
    on_bed = (proj <= z_min + eps).all(axis=1)
    # overhang angle from vertical: alpha = asin(-n·b); downward ceiling -> 90°, vertical wall -> 0°
    nb = np.clip(-(normals @ b), -1.0, 1.0)
    alpha_deg = np.degrees(np.arcsin(nb))
    total_area = float(areas.sum())
    on_bed_area = float(areas[on_bed].sum())
    non_bed_area = max(total_area - on_bed_area, 0.0)
    out: dict[str, Any] = {
        "build_direction": [round(float(x), 9) for x in b],
        "total_surface_area_mm2": round(total_area, 6),
        "on_bed_area_mm2": round(on_bed_area, 6),
        "on_bed_face_count": int(on_bed.sum()),
        "non_bed_area_mm2": round(non_bed_area, 6),
        "by_threshold": {},
    }
    for thr in thresholds_deg:
        t = float(thr)
        mask = (alpha_deg > t) & (~on_bed)
        a = float(areas[mask].sum())
        out["by_threshold"][f"{t:g}"] = {
            "threshold_deg": t,
            "rule": f"悬垂角 α=asin(−n·b) > {t:g}°（向下法向=90° 最差；竖直壁=0°）且非贴床面",
            "area_mm2": round(a, 6),
            "fraction_of_total_area": round(a / total_area, 6) if total_area > 0 else 0.0,
            "fraction_of_non_bed_area": round(a / non_bed_area, 6) if non_bed_area > 0 else 0.0,
            "face_count": int(mask.sum()),
        }
    out["_mask_45"] = None  # placeholder (filled by caller for support regions when 45 is requested)
    for thr in thresholds_deg:
        if abs(float(thr) - 45.0) < 1e-9:
            out["_mask_45"] = (alpha_deg > 45.0) & (~on_bed)
    return out


def _connected_support_regions(
    mesh: trimesh.Trimesh, mask: np.ndarray, build_dir: np.ndarray, *, min_area_mm2: float, max_regions: int = 20
) -> list[dict[str, Any]]:
    faces = np.asarray(mesh.faces, dtype=np.int64)
    areas = np.asarray(mesh.area_faces, dtype=float)
    tris = np.asarray(mesh.triangles, dtype=float)
    sel = np.flatnonzero(mask)
    if sel.size == 0:
        return []
    n_verts = len(mesh.vertices)
    parent = np.arange(n_verts)

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = int(parent[x])
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for f in sel:
        v0, v1, v2 = int(faces[f, 0]), int(faces[f, 1]), int(faces[f, 2])
        union(v0, v1)
        union(v1, v2)
    groups: dict[int, list[int]] = {}
    for f in sel:
        root = find(int(faces[f, 0]))
        groups.setdefault(root, []).append(int(f))
    b = build_dir / np.linalg.norm(build_dir)
    regions = []
    for members in groups.values():
        idx = np.array(members, dtype=np.int64)
        area = float(areas[idx].sum())
        if area < min_area_mm2:
            continue
        pts = tris[idx].reshape(-1, 3)
        mn = pts.min(axis=0)
        mx = pts.max(axis=0)
        elev = pts @ b
        regions.append(
            {
                "face_count": int(idx.size),
                "area_mm2": round(area, 6),
                "bbox_min_mm": [round(float(v), 6) for v in mn],
                "bbox_max_mm": [round(float(v), 6) for v in mx],
                "centroid_mm": [round(float(v), 6) for v in pts.mean(axis=0)],
                "elevation_range_mm": [round(float(elev.min()), 6), round(float(elev.max()), 6)],
            }
        )
    regions.sort(key=lambda r: r["area_mm2"], reverse=True)
    return regions[:max_regions]


def overhang_analysis(
    geometry: Any,
    *,
    build_direction: Sequence[float] = (0.0, 0.0, 1.0),
    thresholds_deg: Sequence[float] = (45.0, 60.0),
    mesh_tolerance_mm: float = QUALITY_MESH_TOLERANCE_MM,
    mesh_angular_tolerance_rad: float = QUALITY_MESH_ANGULAR_TOLERANCE_RAD,
    orientation_search: bool = True,
    support_region_min_area_mm2: float = 0.5,
) -> dict[str, Any]:
    """Real triangle-mesh overhang / support-risk analysis with 6-axis orientation advice."""
    if not isinstance(thresholds_deg, Sequence) or isinstance(thresholds_deg, (str, bytes)) or len(thresholds_deg) == 0:
        raise AnalysisInputError("INVALID_PARAMETER", "thresholds_deg must be a non-empty list of angles in (0, 90]")
    thrs: list[float] = []
    for i, t in enumerate(thresholds_deg):
        v = _finite(t, f"thresholds_deg[{i}]")
        if v <= 0.0 or v >= 90.0:
            raise AnalysisInputError("INVALID_PARAMETER", "thresholds must be within (0, 90)", index=i, value=v)
        thrs.append(v)
    b = _vec3(build_direction, "build_direction")
    if float(np.linalg.norm(b)) <= 1e-12:
        raise AnalysisInputError("INVALID_PARAMETER", "build_direction must be a non-zero 3D vector")
    mesh, source_desc = _coerce_mesh(
        geometry, mesh_tolerance_mm=mesh_tolerance_mm, mesh_angular_tolerance_rad=mesh_angular_tolerance_rad
    )
    if not (bool(mesh.is_watertight) and bool(mesh.is_volume)):
        raise AnalysisInputError(
            "MESH_NOT_CLOSED",
            "overhang analysis requires a closed watertight mesh",
            watertight=bool(mesh.is_watertight),
            is_volume=bool(mesh.is_volume),
        )
    base = _overhang_stats(mesh, b, thrs)
    mask_45 = base.pop("_mask_45")
    regions = (
        _connected_support_regions(
            mesh, mask_45, b, min_area_mm2=float(support_region_min_area_mm2)
        )
        if mask_45 is not None
        else []
    )
    primary = base["by_threshold"].get("45") or base["by_threshold"][f"{thrs[0]:g}"]
    frac_primary = float(primary["fraction_of_total_area"])
    if frac_primary <= 0.0:
        risk = "none"
    elif frac_primary < 0.05:
        risk = "low"
    elif frac_primary < 0.20:
        risk = "moderate"
    else:
        risk = "high"

    advice: dict[str, Any] = {
        "performed": False,
        "search_space": "6 axis-aligned model directions (+X, -X, +Y, -Y, +Z, -Z)",
        "not_global_optimum": True,
        "evaluated": [],
        "recommended_build_direction": [round(float(x), 9) for x in (b / np.linalg.norm(b))],
        "recommended_overhang_fraction_45": round(frac_primary, 6),
        "recommended_overhang_area_45_mm2": round(float(primary["area_mm2"]), 6),
        "improvement_vs_requested": 0.0,
    }
    if orientation_search:
        candidates = [
            np.array([0.0, 0.0, 1.0]),
            np.array([0.0, 0.0, -1.0]),
            np.array([1.0, 0.0, 0.0]),
            np.array([-1.0, 0.0, 0.0]),
            np.array([0.0, 1.0, 0.0]),
            np.array([0.0, -1.0, 0.0]),
        ]
        evaluated = []
        b_req = b / np.linalg.norm(b)
        for cand in candidates:
            st = _overhang_stats(mesh, cand, thrs)
            st.pop("_mask_45", None)
            e45 = st["by_threshold"].get("45") or st["by_threshold"][f"{thrs[0]:g}"]
            e60 = st["by_threshold"].get("60") or st["by_threshold"][f"{thrs[-1]:g}"]
            evaluated.append(
                {
                    "build_direction": [round(float(x), 9) for x in cand],
                    "overhang_area_45_mm2": e45["area_mm2"],
                    "overhang_fraction_45": e45["fraction_of_total_area"],
                    "overhang_area_60_mm2": e60["area_mm2"],
                    "overhang_fraction_60": e60["fraction_of_total_area"],
                    "on_bed_area_mm2": st["on_bed_area_mm2"],
                    "same_as_requested": bool(np.allclose(cand, b_req)),
                }
            )
        best = min(
            evaluated,
            key=lambda e: (
                round(e["overhang_fraction_45"], 9),
                round(e["overhang_fraction_60"], 9),
                -e["on_bed_area_mm2"],
                0 if e["same_as_requested"] else 1,
                e["build_direction"],
            ),
        )
        advice.update(
            {
                "performed": True,
                "evaluated": evaluated,
                "recommended_build_direction": best["build_direction"],
                "recommended_overhang_fraction_45": best["overhang_fraction_45"],
                "recommended_overhang_area_45_mm2": best["overhang_area_45_mm2"],
                "improvement_vs_requested": round(frac_primary - float(best["overhang_fraction_45"]), 6),
            }
        )

    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": "overhang_and_support_risk",
        "heuristic": True,
        "simulation_performed": False,
        "slicer_verification_performed": False,
        "geometry_source": source_desc,
        "mesh": {
            "vertices": int(len(mesh.vertices)),
            "triangles": int(len(mesh.faces)),
            "watertight": bool(mesh.is_watertight),
            "is_volume": bool(mesh.is_volume),
        },
        **base,
        "thresholds_deg": thrs,
        "overhang_angle_definition": "α = asin(−n·b)（n=三角形外法向单位向量，b=成型方向单位向量，默认 +Z）；α=90° 为水平朝下最差，α=0° 为竖直壁；α>阈值 且非贴床面计为需支撑悬垂",
        "support_risk": risk,
        "support_risk_rule": OVERHANG_RISK_RULE,
        "support_regions": regions,
        "support_region_count": len(regions),
        "orientation_advice": advice,
        "basis": "真实三角网格面法向与成型方向点积统计（面积加权），支撑区域为共享顶点的悬垂面连通分量",
        "assumptions": [
            "网格为闭合水密体；面法向朝外（由 OCCT 三角化/trimesh 保证）",
            "贴床面 = 三个顶点沿成型方向的投影均处于最低投影面 ±max(1e-4, 1e-6·对角线) mm 内，贴床面不计悬垂",
            "摆放建议只评估 6 个与模型轴对齐的成型方向，不做任意角度全局优化",
        ],
        "limitations": [OVERHANG_DISCLAIMER],
    }


# --------------------------------------------------------------------------- #
# 6) FEA / CFD / 模态 / 疲劳 —— 诚实边界（绝不冒充 3D 求解器）
# --------------------------------------------------------------------------- #
SOLVER_PROBES: dict[str, dict[str, Any]] = {
    "fea": {
        "label": "3D 有限元 FEA（应力/变形）",
        "candidates": ("ccx", "ccx_2.21", "ccx_2.20", "ccx_2.19", "calculix", "ElmerSolver", "GetDP", "as_run", "aster"),
        "missing_reason": "fea_solver_not_installed",
        "not_connected_reason": "fea_execution_pipeline_not_connected",
        "flag": "fea_3d_performed",
    },
    "cfd": {
        "label": "3D 计算流体力学 CFD",
        "candidates": ("simpleFoam", "foamRun", "icoFoam", "pimpleFoam", "rhopimpleFoam", "SU2_CFD"),
        "missing_reason": "cfd_solver_not_installed",
        "not_connected_reason": "cfd_execution_pipeline_not_connected",
        "flag": "cfd_performed",
    },
    "modal": {
        "label": "3D 模态/振动分析",
        "candidates": ("ccx", "ccx_2.21", "ccx_2.20", "ccx_2.19", "calculix", "ElmerSolver", "GetDP", "as_run"),
        "missing_reason": "modal_solver_not_installed",
        "not_connected_reason": "modal_execution_pipeline_not_connected",
        "flag": "modal_performed",
    },
    "fatigue": {
        "label": "疲劳寿命分析",
        "candidates": ("fe-safe", "fesafe", "nCode", "fatigue"),
        "missing_reason": "fatigue_solver_not_installed",
        "not_connected_reason": "fatigue_execution_pipeline_not_connected",
        "flag": "fatigue_performed",
    },
}
ANALYSIS_3D_KINDS: tuple[str, ...] = tuple(SOLVER_PROBES.keys())


def probe_3d_solvers(which: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Honest probe of local 3D solver binaries (shutil.which only, injectable).

    Even when a binary is present, no meshing/solving pipeline is connected, so
    every capability stays ``available=False`` / ``status="unavailable"`` and
    the performed flags remain ``False``.
    """
    finder = which if which is not None else shutil.which
    out: dict[str, Any] = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "document": "analysis_solver_capabilities",
        "fea_3d_performed": False,
        "cfd_performed": False,
        "modal_performed": False,
        "fatigue_performed": False,
        "honesty_note": HONESTY_NOTE_3D,
    }
    for kind, spec in SOLVER_PROBES.items():
        detected: list[dict[str, str]] = []
        for name in spec["candidates"]:
            try:
                path = finder(name)
            except Exception:  # pragma: no cover - defensive
                path = None
            if path:
                detected.append({"name": name, "executable": str(path)})
        reasons = [] if detected else [spec["missing_reason"]]
        if detected:
            reasons = [spec["not_connected_reason"]]
        out[kind] = {
            "kind": kind,
            "label": spec["label"],
            "available": False,
            "status": "unavailable",
            "performed": False,
            spec["flag"]: False,
            "solver_binary_detected": bool(detected),
            "detected": detected,
            "reasons": reasons,
            "execution_pipeline_connected": False,
            "note": (
                "本机探测到求解器可执行文件，但本模块未接入网格划分/求解管线，仍不执行、不输出任何结果"
                if detected
                else f"本机未探测到可用求解器（{spec['missing_reason']}）；不执行、不输出任何伪造结果"
            ),
        }
    return out


def request_3d_analysis(kind: str, *, which: Callable[[str], str | None] | None = None, request: Any = None) -> dict[str, Any]:
    """Honest unavailable response for a requested 3D FEA / CFD / modal / fatigue analysis."""
    key = str(kind).strip().lower()
    if key not in SOLVER_PROBES:
        raise AnalysisInputError(
            "UNKNOWN_ANALYSIS_KIND",
            f"unknown 3D analysis kind {kind!r}",
            kind=kind,
            supported=list(ANALYSIS_3D_KINDS),
        )
    probe = probe_3d_solvers(which=which)
    spec = SOLVER_PROBES[key]
    entry = probe[key]
    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "analysis": key,
        "label": spec["label"],
        "available": False,
        "status": "unavailable",
        "performed": False,
        "fea_3d_performed": False,
        "cfd_performed": False,
        "modal_performed": False,
        "fatigue_performed": False,
        "solver_binary_detected": entry["solver_binary_detected"],
        "detected": entry["detected"],
        "reasons": list(entry["reasons"]),
        "execution_pipeline_connected": False,
        "external_solver_executed": False,
        "message": (
            f"{spec['label']} 需要真实的 3D 网格划分与求解器管线；本机状态："
            + ("检测到求解器二进制但管线未接入" if entry["solver_binary_detected"] else "未安装求解器")
            + "，诚实返回不可用，绝不冒充已执行分析或给出伪造数字。"
        ),
        "honesty_note": HONESTY_NOTE_3D,
        "request_echo": request if isinstance(request, (dict, list, str, int, float, bool)) or request is None else str(type(request).__name__),
    }


# --------------------------------------------------------------------------- #
# 能力目录
# --------------------------------------------------------------------------- #
def analysis_catalog(which: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Static catalogue of deterministic analyses plus live honest solver probe."""
    return {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "module": MODULE_NAME,
        "deterministic_analyses": [
            {
                "id": "inertia_tensor",
                "title": "质心与转动惯量张量",
                "method": "OCCT Shape.center()/matrix_of_inertia 或闭合网格 trimesh 体积分 × 密度",
                "units": "mm, g, g·mm² / kg·m²",
            },
            {
                "id": "stability_static_geometric",
                "title": "稳定性 / 静平衡（刚体静力学几何判据）",
                "method": "质心投影 vs 支撑点凸包有向距离（倾覆裕度 mm）",
                "units": "mm, deg",
            },
            {
                "id": "thermal_resistance_1d",
                "title": "一维稳态导热热阻",
                "method": "平壁串联 R=Σt/(kA) / 圆筒壁 R=ln(ro/ri)/(2πkL)",
                "units": "K/W, W",
                "analytical_estimate": True,
            },
            {
                "id": "euler_buckling",
                "title": "欧拉细长柱临界屈曲载荷",
                "method": "Pcr = π²EI/(KL)²",
                "units": "N, MPa",
                "analytical_estimate": True,
            },
            {
                "id": "overhang_and_support_risk",
                "title": "3D 打印悬垂与支撑风险",
                "method": "真实三角网格面法向悬垂角 α=asin(−n·b) 面积统计 + 6 轴摆放对比",
                "units": "mm², %",
            },
        ],
        "three_d_solvers": probe_3d_solvers(which=which),
        "explicitly_not_performed": ["fea_3d", "cfd", "modal", "fatigue"],
    }


__all__ = [
    "ANALYSIS_3D_KINDS",
    "ANALYSIS_SCHEMA_VERSION",
    "AnalysisInputError",
    "BUCKLING_DISCLAIMER",
    "END_CONDITION_FACTORS",
    "HONESTY_NOTE_3D",
    "INERTIA_DISCLAIMER",
    "KG_M2_PER_G_MM2",
    "MODULE_NAME",
    "OVERHANG_DISCLAIMER",
    "OVERHANG_RISK_RULE",
    "SOLVER_PROBES",
    "STABILITY_DISCLAIMER",
    "THERMAL_DISCLAIMER",
    "analysis_catalog",
    "analytic_box_inertia",
    "analytic_cylinder_inertia",
    "analytic_sphere_inertia",
    "analytic_torus_inertia",
    "compute_inertia",
    "euler_buckling",
    "overhang_analysis",
    "probe_3d_solvers",
    "request_3d_analysis",
    "resolve_density",
    "second_moment_circle",
    "second_moment_rectangle",
    "stability_analysis",
    "thermal_resistance_cylindrical",
    "thermal_resistance_planar",
]
