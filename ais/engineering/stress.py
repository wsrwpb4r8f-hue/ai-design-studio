"""选项 B 第五棒：FEA 求解器诚实探测 + 一阶材料力学解析应力参考（analytical beam theory）。

诚实边界（绝不伪装成 3D 有限元）：

  * ``probe_fea_solvers()`` 只用 ``shutil.which`` 探测常见 FEA 求解器可执行文件
    （CalculiX ``ccx`` / ``ElmerSolver`` / ``GetDP``）是否存在；可注入 ``which`` 便于
    单测 mock。本模块**不运行**任何求解器、不生成网格、不输出云图。
  * 即使探测到求解器，也尚未接入 3D 网格划分/求解管线，因此不会宣称做过有限元分析。
  * 只有调用方显式给出标准解析载荷工况 ``load_case``（悬臂梁端部集中力 / 简支梁跨中
    集中力 / 单轴拉压，含载荷、长度、截面与材料）时，才用经典闭式公式计算名义最大
    弯矩、正应力、挠度与安全系数参考值；结果状态为
    ``status="analytical_estimate"``、``is_estimate=True``、``solver="analytical_beam_theory"``，
    并强制附带声明::

        仅为材料力学一阶解析公式参考，未执行 3D 有限元网格求解，未计入应力集中/圆角/局部屈曲/各向异性

  * 材料弹性模量与强度为公开材料手册/厂商数据表常见**典型参考值**（离线整理，未联网
    逐条复核），不是设计许用值；FDM 打印件强度还受层向与填充率影响。

闭式公式（矩形截面 b×h，A = b·h，I = b·h³/12，Z = I/(h/2) = b·h²/6）::

    cantilever_end_load:            M = F·L;      σ = M / Z;      δ_tip = F·L³ / (3·E·I)
    simply_supported_center_load:   M = F·L / 4;  σ = M / Z;      δ_mid = F·L³ / (48·E·I)
    uniaxial_tension:               σ = F / A;    δ = F·L / (E·A)
    safety_factor:                  n = σ_strength_reference / σ_nominal
"""

from __future__ import annotations

import math
import shutil
from typing import Any, Callable, Mapping

from ais.engineering.errors import EngineeringInputError

ANALYTICAL_DISCLAIMER = (
    "仅为材料力学一阶解析公式参考，未执行 3D 有限元网格求解，未计入应力集中/圆角/局部屈曲/各向异性"
)
ANALYTICAL_SOLVER = "analytical_beam_theory"
ANALYTICAL_STATUS = "analytical_estimate"
ANALYTICAL_CASES: tuple[str, ...] = (
    "cantilever_end_load",
    "simply_supported_center_load",
    "uniaxial_tension",
)
FEA_SOLVER_CANDIDATES: tuple[str, ...] = (
    "ccx",
    "ccx_2.21",
    "ccx_2.20",
    "ccx_2.19",
    "ElmerSolver",
    "GetDP",
)
FEA_EXECUTION_NOTE = (
    "本系统只诚实探测求解器可执行文件是否存在；即使探测到求解器，也尚未接入 3D 网格划分/求解管线，"
    "绝不冒充已执行有限元分析。"
)
MATERIAL_REFERENCE_NOTE = (
    "公开材料手册/厂商数据表常见典型参考值（离线整理，未联网逐条复核具体牌号/状态/温度）；"
    "不构成材料证书或设计许用值，承力/安全关键设计必须按实际材料数据表与标准复核。"
)

# 弹性模量 E(MPa) 与强度参考值 σ(MPa) —— 典型公开参考口径
MATERIAL_MECHANICAL_REFERENCES: dict[str, dict[str, Any]] = {
    "aluminum_6061_t6": {
        "name": "6061-T6 铝合金",
        "youngs_modulus_mpa": 68900.0,
        "strength_mpa": 276.0,
        "strength_label": "屈服强度参考值",
        "note": "6061-T6 常见 E≈68.9 GPa、屈服强度≈276 MPa（公开数据表典型口径）",
    },
    "steel_304": {
        "name": "304 不锈钢",
        "youngs_modulus_mpa": 193000.0,
        "strength_mpa": 215.0,
        "strength_label": "屈服强度参考值",
        "note": "退火态 304 常见 E≈193 GPa、屈服强度≈205–215 MPa，本表取 215 MPa",
    },
    "steel_q235": {
        "name": "Q235 碳素结构钢",
        "youngs_modulus_mpa": 206000.0,
        "strength_mpa": 235.0,
        "strength_label": "屈服强度参考值",
        "note": "Q235 常见 E≈206 GPa、屈服强度≈235 MPa（厚度相关）",
    },
    "brass_c360": {
        "name": "C360 易切削黄铜",
        "youngs_modulus_mpa": 97000.0,
        "strength_mpa": 124.0,
        "strength_label": "屈服强度参考值",
        "note": "C36000 常见 E≈97 GPa、屈服强度≈124 MPa（冷加工态，随状态波动大）",
    },
    "titanium_gr5": {
        "name": "TC4 / Ti-6Al-4V 钛合金（Gr5）",
        "youngs_modulus_mpa": 113800.0,
        "strength_mpa": 880.0,
        "strength_label": "屈服强度参考值",
        "note": "Ti-6Al-4V 退火态常见 E≈113.8 GPa、屈服强度≈830–880 MPa，本表取 880 MPa",
    },
    "pla": {
        "name": "PLA（FDM 3D 打印）",
        "youngs_modulus_mpa": 3500.0,
        "strength_mpa": 50.0,
        "strength_label": "抗拉强度参考值（无明显屈服点）",
        "note": "PLA 实心样条常见 E≈2–4 GPa、抗拉强度≈40–60 MPa；FDM 打印件层间更弱",
    },
    "petg": {
        "name": "PETG（FDM 3D 打印）",
        "youngs_modulus_mpa": 2000.0,
        "strength_mpa": 50.0,
        "strength_label": "抗拉强度参考值（无明显屈服点）",
        "note": "PETG 常见 E≈1.7–2.3 GPa、抗拉强度≈45–55 MPa；FDM 打印件层间更弱",
    },
    "abs": {
        "name": "ABS（FDM 3D 打印）",
        "youngs_modulus_mpa": 2300.0,
        "strength_mpa": 40.0,
        "strength_label": "抗拉强度参考值（无明显屈服点）",
        "note": "ABS 常见 E≈2.0–2.5 GPa、抗拉强度≈35–45 MPa；FDM 打印件层间更弱",
    },
    "nylon_pa12": {
        "name": "PA12 尼龙（FDM/SLS 3D 打印）",
        "youngs_modulus_mpa": 1700.0,
        "strength_mpa": 45.0,
        "strength_label": "抗拉强度参考值（无明显屈服点）",
        "note": "PA12 干燥态常见 E≈1.5–2.0 GPa、抗拉强度≈40–50 MPa；吸湿与层向影响大",
    },
}


# --------------------------------------------------------------------------- #
# FEA solver probe
# --------------------------------------------------------------------------- #
def probe_fea_solvers(which: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Read-only probe for local FEA solver binaries (shutil.which only; injectable)."""
    finder = which if which is not None else shutil.which
    found: list[dict[str, str]] = []
    for name in FEA_SOLVER_CANDIDATES:
        try:
            path = finder(name)
        except Exception:  # pragma: no cover - defensive
            path = None
        if path:
            found.append({"name": name, "executable": str(path)})
    available = bool(found)
    reasons = [] if available else ["fea_solver_not_installed"]
    return {
        "schema_version": "1.0",
        "module": "engineering_fea_status",
        "title": "FEA 求解器探测（诚实状态）",
        "available": available,
        "solvers": found,
        "checked_candidates": list(FEA_SOLVER_CANDIDATES),
        "reasons": reasons,
        "execution_note": FEA_EXECUTION_NOTE,
        "fea_executed": False,
        "analytical_note": (
            "显式提供 load_case 时可用一阶材料力学解析公式给出参考估算"
            "（status=analytical_estimate, solver=analytical_beam_theory, is_estimate=true）。"
        ),
        "disclaimer": ANALYTICAL_DISCLAIMER,
    }


# --------------------------------------------------------------------------- #
# Validation helpers
# --------------------------------------------------------------------------- #
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _positive_field(mapping: Mapping[str, Any], keys: tuple[str, ...], code_missing: str, code_invalid: str, field: str) -> float:
    for k in keys:
        if k in mapping and mapping[k] is not None:
            v = mapping[k]
            if not _is_num(v) or float(v) <= 0.0:
                raise EngineeringInputError(code_invalid, f"{field} must be a finite number > 0, got {v!r}", field=field)
            return float(v)
    raise EngineeringInputError(code_missing, f"{field} is required (one of {list(keys)})", field=field)


def _parse_section(load_case: Mapping[str, Any], case_type: str) -> dict[str, Any]:
    """Return normalized section properties: area_mm2, second_moment_mm4, section_modulus_mm3."""
    raw = load_case.get("section")
    flat_rect = load_case.get("b_mm") is not None or load_case.get("h_mm") is not None
    if raw is None and flat_rect:
        raw = {"type": "rectangle", "b_mm": load_case.get("b_mm"), "h_mm": load_case.get("h_mm")}
    if raw is None:
        raise EngineeringInputError(
            "MISSING_SECTION",
            "section is required: rectangle {b_mm, h_mm} or custom {area_mm2, second_moment_mm4, section_modulus_mm3}",
            field="section",
        )
    if not isinstance(raw, Mapping):
        raise EngineeringInputError("INVALID_SECTION", "section must be an object", field="section")
    stype = str(raw.get("type") or "").strip().lower()
    if stype == "rectangle":
        b = raw.get("b_mm")
        h = raw.get("h_mm")
        if not (_is_num(b) and float(b) > 0 and _is_num(h) and float(h) > 0):
            raise EngineeringInputError(
                "INVALID_SECTION",
                f"rectangle section requires b_mm > 0 and h_mm > 0, got b_mm={b!r}, h_mm={h!r}",
                field="section",
            )
        bf, hf = float(b), float(h)
        area = bf * hf
        i_xx = bf * hf**3 / 12.0
        c = hf / 2.0
        z = i_xx / c  # = b·h²/6
        return {
            "type": "rectangle",
            "b_mm": bf,
            "h_mm": hf,
            "area_mm2": area,
            "second_moment_mm4": i_xx,
            "section_modulus_mm3": z,
            "extreme_fiber_mm": c,
            "basis": "矩形截面：A=b·h，I=b·h³/12，Z=I/(h/2)=b·h²/6",
        }
    if stype == "custom":
        area = raw.get("area_mm2")
        if not (_is_num(area) and float(area) > 0):
            raise EngineeringInputError("INVALID_SECTION", f"custom section requires area_mm2 > 0, got {area!r}", field="section")
        out: dict[str, Any] = {"type": "custom", "area_mm2": float(area), "second_moment_mm4": None, "section_modulus_mm3": None}
        if case_type != "uniaxial_tension":
            i_xx = raw.get("second_moment_mm4")
            if not (_is_num(i_xx) and float(i_xx) > 0):
                raise EngineeringInputError(
                    "INVALID_SECTION",
                    f"custom bending section requires second_moment_mm4 > 0, got {i_xx!r}",
                    field="section",
                )
            out["second_moment_mm4"] = float(i_xx)
            z = raw.get("section_modulus_mm3")
            if z is not None:
                if not (_is_num(z) and float(z) > 0):
                    raise EngineeringInputError("INVALID_SECTION", f"section_modulus_mm3 must be > 0, got {z!r}", field="section")
                out["section_modulus_mm3"] = float(z)
            else:
                c = raw.get("c_mm", raw.get("extreme_fiber_mm"))
                if not (_is_num(c) and float(c) > 0):
                    raise EngineeringInputError(
                        "INVALID_SECTION",
                        "custom bending section needs section_modulus_mm3 or c_mm (extreme fiber distance) > 0",
                        field="section",
                    )
                out["extreme_fiber_mm"] = float(c)
                out["section_modulus_mm3"] = float(i_xx) / float(c)
        out["basis"] = "自定义截面：使用调用方给出的面积/惯性矩/截面模量（未由本模块重算）"
        return out
    raise EngineeringInputError(
        "INVALID_SECTION",
        f"unsupported section type {raw.get('type')!r}; allowed: 'rectangle', 'custom'",
        field="section",
    )


def _resolve_material(load_case: Mapping[str, Any], material_id: str | None) -> tuple[str | None, float, float, dict[str, Any]]:
    mid = load_case.get("material_id") or material_id
    mid_norm: str | None = None
    ref: dict[str, Any] | None = None
    if mid is not None:
        if not isinstance(mid, str) or not mid.strip():
            raise EngineeringInputError("INVALID_MATERIAL", f"material_id must be a non-empty string, got {mid!r}", field="material_id")
        mid_norm = mid.strip().lower()
        ref = MATERIAL_MECHANICAL_REFERENCES.get(mid_norm)
        if ref is None:
            raise EngineeringInputError(
                "UNKNOWN_MATERIAL",
                f"unknown material_id {mid!r}; reference materials: {sorted(MATERIAL_MECHANICAL_REFERENCES)}",
                field="material_id",
            )
    e_override = load_case.get("youngs_modulus_mpa")
    s_override = load_case.get("yield_strength_mpa")
    e_val = e_override if e_override is not None else (ref["youngs_modulus_mpa"] if ref else None)
    s_val = s_override if s_override is not None else (ref["strength_mpa"] if ref else None)
    if e_val is None or s_val is None:
        raise EngineeringInputError(
            "MISSING_MATERIAL_PROPERTIES",
            "material_id (known reference material) or explicit youngs_modulus_mpa + yield_strength_mpa is required",
            field="material",
        )
    if not (_is_num(e_val) and float(e_val) > 0.0):
        raise EngineeringInputError("INVALID_MATERIAL_PROPERTIES", f"youngs_modulus_mpa must be > 0, got {e_val!r}", field="youngs_modulus_mpa")
    if not (_is_num(s_val) and float(s_val) > 0.0):
        raise EngineeringInputError("INVALID_MATERIAL_PROPERTIES", f"yield_strength_mpa must be > 0, got {s_val!r}", field="yield_strength_mpa")
    info: dict[str, Any] = {
        "material_id": mid_norm,
        "name": ref["name"] if ref else "custom_material",
        "youngs_modulus_mpa": float(e_val),
        "youngs_modulus_source": "load_case override" if e_override is not None else "MATERIAL_MECHANICAL_REFERENCES 典型参考值",
        "strength_mpa": float(s_val),
        "strength_source": "load_case override" if s_override is not None else "MATERIAL_MECHANICAL_REFERENCES 典型参考值",
        "strength_label": ref["strength_label"] if ref else "屈服/强度参考值",
        "reference_note": MATERIAL_REFERENCE_NOTE,
    }
    if ref and "note" in ref:
        info["material_note"] = ref["note"]
    return mid_norm, float(e_val), float(s_val), info


# --------------------------------------------------------------------------- #
# Analytical stress calculation
# --------------------------------------------------------------------------- #
def compute_analytical_stress(
    load_case: Mapping[str, Any] | None,
    *,
    material_id: str | None = None,
    fea_probe: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """First-order mechanics-of-materials analytical stress reference (NOT 3D FEA).

    Raises ``EngineeringInputError`` with a stable machine-readable code for missing/
    invalid load cases, sections, lengths or materials.
    """
    if load_case is None or not isinstance(load_case, Mapping) or not load_case:
        raise EngineeringInputError("MISSING_LOAD_CASE", "load_case is required (non-empty object)")
    case_raw = load_case.get("type", load_case.get("case", load_case.get("load_case_type")))
    if case_raw is None:
        raise EngineeringInputError(
            "INVALID_LOAD_CASE_TYPE",
            f"load_case.type is required; allowed: {list(ANALYTICAL_CASES)}",
            field="type",
        )
    case_type = str(case_raw).strip().lower()
    if case_type not in ANALYTICAL_CASES:
        raise EngineeringInputError(
            "INVALID_LOAD_CASE_TYPE",
            f"unknown load_case type {case_raw!r}; allowed: {list(ANALYTICAL_CASES)}",
            field="type",
        )

    load_n = _positive_field(load_case, ("load_n",), "MISSING_LOAD", "INVALID_LOAD", "load_n")
    length_mm = _positive_field(
        load_case, ("length_mm", "L_mm", "length"), "MISSING_LENGTH", "INVALID_LENGTH", "length_mm"
    )
    direction = str(load_case.get("direction") or "tension").strip().lower()
    if case_type == "uniaxial_tension" and direction not in ("tension", "compression"):
        raise EngineeringInputError(
            "INVALID_LOAD_DIRECTION",
            f"direction must be 'tension' or 'compression', got {load_case.get('direction')!r}",
            field="direction",
        )

    section = _parse_section(load_case, case_type)
    mid_norm, e_mpa, strength_mpa, mat_info = _resolve_material(load_case, material_id)
    area = float(section["area_mm2"])
    probe = dict(fea_probe) if fea_probe is not None else probe_fea_solvers()

    formulas: dict[str, str] = {}
    results: dict[str, Any] = {
        "max_bending_moment_nmm": None,
        "max_stress_mpa": None,
        "max_deflection_mm": None,
        "deflection_label": None,
        "safety_factor": None,
        "stress_type": None,
        "axial_direction": direction if case_type == "uniaxial_tension" else None,
    }

    if case_type == "cantilever_end_load":
        i_xx = float(section["second_moment_mm4"])
        z = float(section["section_modulus_mm3"])
        moment = load_n * length_mm
        sigma = moment / z
        deflection = load_n * length_mm**3 / (3.0 * e_mpa * i_xx)
        formulas = {
            "max_bending_moment": "M = F · L",
            "max_stress": "σ = M / Z",
            "max_deflection": "δ_tip = F · L³ / (3 · E · I)",
            "safety_factor": "n = σ_strength_reference / σ_nominal",
        }
        results.update(
            {
                "max_bending_moment_nmm": moment,
                "max_stress_mpa": sigma,
                "max_deflection_mm": deflection,
                "deflection_label": "cantilever_tip_deflection_mm",
                "safety_factor": strength_mpa / sigma,
                "stress_type": "bending",
            }
        )
    elif case_type == "simply_supported_center_load":
        i_xx = float(section["second_moment_mm4"])
        z = float(section["section_modulus_mm3"])
        moment = load_n * length_mm / 4.0
        sigma = moment / z
        deflection = load_n * length_mm**3 / (48.0 * e_mpa * i_xx)
        formulas = {
            "max_bending_moment": "M = F · L / 4",
            "max_stress": "σ = M / Z",
            "max_deflection": "δ_mid = F · L³ / (48 · E · I)",
            "safety_factor": "n = σ_strength_reference / σ_nominal",
        }
        results.update(
            {
                "max_bending_moment_nmm": moment,
                "max_stress_mpa": sigma,
                "max_deflection_mm": deflection,
                "deflection_label": "simply_supported_center_deflection_mm",
                "safety_factor": strength_mpa / sigma,
                "stress_type": "bending",
            }
        )
    else:  # uniaxial_tension
        sigma = load_n / area
        elongation = load_n * length_mm / (e_mpa * area)
        formulas = {
            "max_stress": "σ = F / A",
            "max_deflection": "δ = F · L / (E · A)",
            "safety_factor": "n = σ_strength_reference / σ_nominal",
        }
        results.update(
            {
                "max_bending_moment_nmm": None,
                "max_stress_mpa": sigma,
                "max_deflection_mm": elongation,
                "deflection_label": "axial_elongation_mm",
                "safety_factor": strength_mpa / sigma,
                "stress_type": "axial",
            }
        )

    sigma_val = float(results["max_stress_mpa"])
    assessment = "nominal_stress_below_reference" if sigma_val <= strength_mpa else "nominal_stress_exceeds_reference"
    warnings: list[str] = []
    if sigma_val > strength_mpa:
        warnings.append(
            f"名义最大应力 {sigma_val:.3f} MPa 超过材料强度参考值 {strength_mpa:.1f} MPa（安全系数 < 1）：仅为一阶名义应力提示。"
        )

    assumptions = [
        "一阶材料力学闭式公式：小变形、线弹性、均质各向同性、截面平截面假定",
        "载荷为静载集中力，沿梁主轴/截面主轴作用（无偏心、无扭矩、无组合载荷）",
        (
            "矩形截面 b×h：A=b·h、I=b·h³/12、Z=b·h²/6；h 为弯曲平面内高度，b 为宽度"
            if section["type"] == "rectangle"
            else "自定义截面：面积/惯性矩/截面模量取调用方给定值，未由本模块重算"
        ),
        "材料弹性模量与强度为公开手册典型参考值（或调用方显式覆盖值），非设计许用值",
        "未计入应力集中、圆角、孔/缺口、局部屈曲、剪切变形、残余应力、各向异性与层间强度（FDM）",
    ]

    message = (
        f"{case_type} 一阶解析参考：名义最大应力 {sigma_val:.4f} MPa，"
        f"最大挠度/伸长 {float(results['max_deflection_mm']):.6g} mm，"
        f"安全系数（对比强度参考值 {strength_mpa:g} MPa）{float(results['safety_factor']):.4g}。"
        "仅为材料力学一阶解析公式参考，未执行 3D 有限元网格求解。"
    )

    return {
        "schema_version": "1.0",
        "module": "engineering_analytical_stress",
        "title": "一阶材料力学解析应力参考（非 3D 有限元）",
        "status": ANALYTICAL_STATUS,
        "is_estimate": True,
        "basis": "analytical_beam_theory",
        "solver": ANALYTICAL_SOLVER,
        "fea_solver_available": bool(probe.get("available")),
        "fea_executed": False,
        "disclaimer": ANALYTICAL_DISCLAIMER,
        "load_case_type": case_type,
        "inputs": {
            "load_case_type": case_type,
            "load_n": load_n,
            "length_mm": length_mm,
            "direction": direction if case_type == "uniaxial_tension" else None,
            "section": section,
            "material": mat_info,
        },
        "results": results,
        "formulas": formulas,
        "assessment": assessment,
        "warnings": warnings,
        "assumptions": assumptions,
        "uncertainty": (
            "一阶解析公式与真实 3D 有限元/实测的差异可达数倍（尤其是应力集中、约束方式、"
            "薄壁/局部屈曲、打印层向各向异性与非线性材料）；结果只能作数量级初判与方案对比"
        ),
        "message": message,
        "material_reference": mat_info,
        "fea_probe": {
            "available": bool(probe.get("available")),
            "solvers": list(probe.get("solvers") or []),
            "execution_note": probe.get("execution_note"),
        },
    }


__all__ = [
    "ANALYTICAL_CASES",
    "ANALYTICAL_DISCLAIMER",
    "ANALYTICAL_SOLVER",
    "ANALYTICAL_STATUS",
    "FEA_EXECUTION_NOTE",
    "FEA_SOLVER_CANDIDATES",
    "MATERIAL_MECHANICAL_REFERENCES",
    "MATERIAL_REFERENCE_NOTE",
    "compute_analytical_stress",
    "probe_fea_solvers",
]
