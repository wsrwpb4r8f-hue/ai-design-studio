"""选项 B 第六棒：同零件多方案深度对比（口径一致 / 诚实覆盖率 / 透明打分 / 帕累托前沿）。

本模块在既有 ``variant_workspace.VariantManager``（真 build123d 沙箱建模 + 工程顾问
真实报告）之上，深化「同零件多方案并排对比」：

1. **统一指标口径（同一套字段名、同一单位、同一舍入规则）**：每个方案输出同一个
   ``metrics`` 扁平结构（外加分块明细），包含：
     * 几何：``volume_mm3`` / ``surface_area_mm2`` / ``bbox_mm`` / ``mass_g``（标注 ``material_id``）；
     * 工艺/可制造性：``process`` / ``dfm_warn_count`` / ``dfm_critical_count`` /
       ``key_rule_ids``（工程顾问 warn 项 + 工程规则知识库触发规则）；
     * 成本参考估算：联动 ``cost_estimator``，强制 ``is_estimate=true`` /
       ``is_price_quote=false`` / ``disclaimer``；``cost_mid_cny`` / ``cost_range_cny``
       按**统一 quantity** 对比（单件成本 + 总价同时给出）；
     * 解析应力参考：仅在传入统一 ``load_case`` 时联动 ``stress.compute_analytical_stress``，
       强制 ``status="analytical_estimate"`` + 免责声明；无载荷时诚实 ``unavailable`` + reason；
     * 干涉检查：仅在传入统一 ``mating_parts`` 时联动装配干涉；无配对件时诚实
       ``unavailable`` + reason。

2. **诚实覆盖率 + 公平归一化打分**：每套方案给出 ``available_metrics`` /
   ``unavailable_metrics``（含机器可读 ``reason``）/ ``coverage_ratio``（同时给出
   计数口径 ``"7/13"`` 与权重口径 ``available_weight / total_weight``）。``unavailable``
   的项**绝不按 0 分计**：从分母排除、剩余有效权重归一化到 1。跨方案可用指标集合
   不一致时，额外给出「仅按共同可用指标」的 ``common_metric_keys`` 与 ``common_score``，
   并挂 ``partial_coverage_warning``；此时排名改用 ``common_score``（公平口径）。

3. **帕累托前沿 + 多目标权衡**：对同零件多方案计算非支配解集（``mass_g`` /
   ``cost_mid_cny`` / ``dfm_warn_count`` / ``dfm_critical_count`` 均为越小越好），
   标注 ``is_pareto_optimal`` 与 ``dominated_by``；给出相对基线方案的
   ``delta_vs_baseline``（体积% / 质量% / 表面积% / 成本%）；并导出 JSON 与可直接
   粘贴阅读的 Markdown 对比表。

4. **硬校验**：不同 ``quantity``、不同工艺或量纲不一致的方案**绝对不混排打分**
   （结构化报错 ``QUANTITY_MISMATCH`` / ``MIXED_PROCESS_NOT_COMPARABLE`` /
   ``UNIT_MISMATCH``）。

零外部服务、零网络、零新依赖（仅 stdlib + 仓内既有模块）。
"""

from __future__ import annotations

import copy
from typing import Any, Mapping, Sequence

from ais.engineering.cost_estimator import (
    COST_BASIS,
    COST_CURRENCY,
    COST_DISCLAIMER,
    COST_SOURCE_NOTE,
)
from ais.engineering.errors import EngineeringInputError
from ais.engineering.knowledge_base import check_metrics as kb_check_metrics
from ais.engineering.materials import PROCESS_LABELS
from ais.engineering.stress import (
    ANALYTICAL_DISCLAIMER,
    ANALYTICAL_SOLVER,
    ANALYTICAL_STATUS,
    compute_analytical_stress,
)
from ais.engineering.variant_workspace import VariantError
from ais.engineering.variants import (
    FAMILIES,
    GOAL_IDS,
    GOAL_LABELS,
    SCORING_RUBRIC,
    WEIGHT_PROFILES,
    default_params,
    score_advisor_report,
)

COMPARE_DEEP_SCHEMA_VERSION = "1.0"
COMPARE_DEEP_MODULE = "variant_compare_deep"

# --------------------------------------------------------------------------- #
# 计分指标全集（13 项；每一项在每个 goal 权重档案里权重都 > 0）
# --------------------------------------------------------------------------- #
BASE_ADVISOR_METRIC_IDS: tuple[str, ...] = (
    "geometry_validity",
    "mass_g",
    "cnc_envelope",
    "cnc_deep_hole_ratio",
    "cnc_internal_corner_fillet",
    "cnc_multi_setup",
    "fdm_build_volume",
    "fdm_wall_thickness",
    "fdm_overhang_support",
    "fdm_small_holes",
)
SPECIAL_METRIC_IDS: tuple[str, ...] = ("fea_stress", "interference_check", "cost_estimate")
SCORED_METRIC_IDS: tuple[str, ...] = BASE_ADVISOR_METRIC_IDS + SPECIAL_METRIC_IDS

METRIC_TITLES: dict[str, str] = {
    "geometry_validity": "几何有效性 / 水密性",
    "mass_g": "质量效率（材料利用率）",
    "cnc_envelope": "CNC 包络 / 毛坯尺寸",
    "cnc_deep_hole_ratio": "CNC 深孔径比",
    "cnc_internal_corner_fillet": "CNC 内角圆角",
    "cnc_multi_setup": "CNC 多面装夹",
    "fdm_build_volume": "FDM 成型空间",
    "fdm_wall_thickness": "FDM 薄壁 / 细特征",
    "fdm_overhang_support": "FDM 悬垂 / 支撑风险",
    "fdm_small_holes": "FDM 小孔缩孔",
    "fea_stress": "应力/变形一阶解析参考（非 3D 有限元）",
    "interference_check": "装配干涉检查",
    "cost_estimate": "成本参考估算（非实时报价）",
}

METRIC_SCORE_FORMULAS: dict[str, str] = {
    "cost_estimate": (
        "score = 100 × min(cost_mid_cny over 本组可用方案) / cost_mid_cny；"
        "同 quantity、同工艺同材料口径；仅本组内相对比较（越高越省），不构成报价"
    ),
    "fea_stress": (
        "score = 100 × min(max_stress_mpa over 本组可用方案) / max_stress_mpa；"
        "统一 load_case 的一阶材料力学解析参考（非 3D 有限元），同一 load_case 下各方案数值相同"
    ),
    "interference_check": (
        "pass → 100；warn（检测到干涉）→ max(0, 100 − 25 × interference_count)；"
        "unavailable → 不参与、不计 0 分"
    ),
}

# 指标量纲（硬校验用；记录里的 units 必须与此一致）
CANONICAL_UNITS: dict[str, str] = {
    "volume_mm3": "mm^3",
    "surface_area_mm2": "mm^2",
    "bbox_mm": "mm",
    "mass_g": "g",
    "cost_mid_cny": "CNY",
    "cost_range_cny": "CNY",
    "total_cost_mid_cny": "CNY",
    "total_cost_range_cny": "CNY",
    "stress_max_mpa": "MPa",
    "stress_max_deflection_mm": "mm",
    "stress_safety_factor": "1",
    "dfm_warn_count": "count",
    "dfm_critical_count": "count",
    "interference_count": "count",
    "total_score": "score_0_100",
    "common_score": "score_0_100",
}

ROUNDING_RULES: dict[str, int] = {
    "volume_mm3": 4,
    "surface_area_mm2": 4,
    "bbox_mm": 4,
    "mass_g": 4,
    "cost_cny": 4,
    "stress_mpa": 4,
    "deflection_mm": 6,
    "safety_factor": 4,
    "delta_percent": 4,
    "score_0_100": 2,
    "weight": 8,
    "ratio": 6,
}

PARETO_OBJECTIVES: tuple[str, ...] = ("mass_g", "cost_mid_cny", "dfm_warn_count", "dfm_critical_count")
_PARETO_OBJECTIVE_META: dict[str, dict[str, str]] = {
    "mass_g": {"source": "metrics.mass_g", "unit": "g", "direction": "min"},
    "cost_mid_cny": {"source": "metrics.cost_mid_cny", "unit": "CNY（单件，统一 quantity）", "direction": "min"},
    "dfm_warn_count": {"source": "metrics.dfm_warn_count", "unit": "count", "direction": "min"},
    "dfm_critical_count": {"source": "metrics.dfm_critical_count", "unit": "count", "direction": "min"},
}

GENERAL_DISCLAIMER = (
    "所有几何数值来自真实 build123d/OCCT B-rep + trimesh 实测；打分只覆盖可验证指标，"
    "unavailable 项从分母排除、绝不按 0 分计。成本为公开经验参考估算（非实时报价），"
    "应力为一阶材料力学解析参考（非 3D 有限元）；二者均不构成报价、强度或许用结论。"
)


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _is_num(v: Any) -> bool:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return False
    f = float(v)
    return f == f and f not in (float("inf"), float("-inf"))


def _r(x: Any, nd: int) -> float | None:
    if not _is_num(x):
        return None
    v = round(float(x), nd)
    return 0.0 if v == 0 else v


def _rlist(vals: Any, nd: int = 4) -> list[float] | None:
    if not isinstance(vals, (list, tuple)) or not vals:
        return None
    out: list[float] = []
    for x in vals:
        if not _is_num(x):
            return None
        out.append(_r(x, nd))  # type: ignore[arg-type]
    return out


def _validate_quantity(q: Any) -> int:
    if isinstance(q, bool) or not isinstance(q, int) or q < 1:
        raise VariantError(
            "INVALID_QUANTITY",
            f"quantity 必须是整数且 ≥ 1，收到 {q!r}；不同 quantity 不得混排对比",
            422,
            quantity=q,
        )
    return int(q)


def _declared_min_wall(family: str, variant_id: str, params: Mapping[str, Any]) -> float | None:
    if family == "mounting_plate":
        t = params.get("thickness")
        return float(t) if _is_num(t) and float(t) > 0 else None
    if family == "l_bracket":
        vals: list[float] = []
        for key in ("base_thickness", "plate_thickness"):
            v = params.get(key)
            if _is_num(v) and float(v) > 0:
                vals.append(float(v))
        g = params.get("gusset_thickness")
        if variant_id == "l_bracket_gusset" and _is_num(g) and float(g) > 0:
            vals.append(float(g))
        return min(vals) if vals else None
    return None


def _kb_metrics_from_geometry(
    family: str,
    variant_id: str,
    params: Mapping[str, Any],
    measurement: Mapping[str, Any],
    bbox: Sequence[float] | None,
) -> dict[str, float]:
    """Derive honest DFM metric inputs from real measurement / declared params (no guessing)."""
    m: dict[str, float] = {}
    if isinstance(bbox, (list, tuple)) and len(bbox) == 3 and all(_is_num(x) and float(x) > 0 for x in bbox):
        m["bbox_x_mm"] = float(bbox[0])
        m["bbox_y_mm"] = float(bbox[1])
        m["bbox_z_mm"] = float(bbox[2])
    wall = _declared_min_wall(family, variant_id, params)
    if wall is not None:
        m["wall_thickness_mm"] = wall
    holes = measurement.get("holes") if isinstance(measurement.get("holes"), (list, tuple)) else []
    diams: list[float] = []
    lens: list[float] = []
    for h in holes:
        if not isinstance(h, Mapping):
            continue
        d = h.get("diameter")
        if _is_num(d) and float(d) > 0:
            diams.append(float(d))
        ln = h.get("length")
        if not _is_num(ln) and isinstance(h.get("span"), (list, tuple)) and len(h["span"]) == 2:
            a, b = h["span"]
            if _is_num(a) and _is_num(b):
                ln = abs(float(b) - float(a))
        if _is_num(ln) and float(ln) > 0:
            lens.append(float(ln))
    if diams:
        m["hole_diameter_mm"] = min(diams)
    if lens:
        m["hole_depth_mm"] = max(lens)
    radii = [float(r) for r in (measurement.get("fillet_radii") or []) if _is_num(r) and float(r) > 0]
    if radii:
        m["internal_corner_radius_mm"] = min(radii)
    if family == "mounting_plate":
        inset = params.get("hole_inset")
        if _is_num(inset) and float(inset) > 0:
            m["hole_center_to_edge_mm"] = float(inset)
        if variant_id == "lightweight_pocket":
            try:
                L, W = float(params["length"]), float(params["width"])
                d, rib = float(params["hole_d"]), float(params["pocket_rib"])
                t = float(params["thickness"])
                pw = L - 2.0 * (float(inset) + d / 2.0 + rib)  # type: ignore[arg-type]
                ph = W - 2.0 * (float(inset) + d / 2.0 + rib)  # type: ignore[arg-type]
                if pw > 0 and ph > 0 and t > 0:
                    m["pocket_depth_mm"] = t
                    m["pocket_min_width_mm"] = min(pw, ph)
            except (KeyError, TypeError, ValueError):
                pass
    return m


def _dfm_summary(
    family: str,
    variant_id: str,
    params: Mapping[str, Any],
    measurement: Mapping[str, Any],
    report: Mapping[str, Any],
    bbox: Sequence[float] | None,
    resolved_process: str | None,
) -> dict[str, Any]:
    warnings = []
    if isinstance(report.get("summary"), Mapping) and isinstance(report["summary"].get("warnings"), (list, tuple)):
        warnings = [str(x) for x in report["summary"]["warnings"]]
    advisor_warn_items = sorted(set(warnings))
    kb_metrics = _kb_metrics_from_geometry(family, variant_id, params, measurement, bbox)
    categories = {"cnc_milling": ["cnc_milling"], "fdm_3d_print": ["fdm_3d_print"]}
    kb_out: dict[str, Any] | None = None
    kb_warn: list[str] = []
    kb_crit: list[str] = []
    kb_info: list[str] = []
    if resolved_process in categories and kb_metrics:
        kb_out = kb_check_metrics(kb_metrics, categories=categories[resolved_process])
        for hit in kb_out.get("hits") or []:
            sev = hit.get("severity")
            rid = str(hit.get("rule_id"))
            if sev == "critical":
                kb_crit.append(rid)
            elif sev == "warn":
                kb_warn.append(rid)
            elif sev == "info":
                kb_info.append(rid)
    kb_warn = sorted(set(kb_warn))
    kb_crit = sorted(set(kb_crit))
    kb_info = sorted(set(kb_info))
    # 同一规则/项只计一次：advisor warn 项 id 与知识库 rule_id 命名空间不同（cnc_multi_setup vs cnc_xxx）
    combined_warn = sorted(set(advisor_warn_items) | set(kb_warn))
    combined_crit = sorted(set(kb_crit))
    key_rule_ids = sorted(set(combined_warn) | set(combined_crit))
    return {
        "process": resolved_process,
        "warn_count": len(combined_warn),
        "critical_count": len(combined_crit),
        "key_rule_ids": key_rule_ids,
        "advisor_warn_items": advisor_warn_items,
        "kb_triggered_warn": kb_warn,
        "kb_triggered_critical": kb_crit,
        "kb_triggered_info": kb_info,
        "kb_considered": int((kb_out or {}).get("considered_count", 0)),
        "kb_missing_input": int(((kb_out or {}).get("summary") or {}).get("missing_input", 0)),
        "kb_input_metrics": sorted(kb_metrics.keys()),
        "note": (
            "DFM 告警计数 = 工程顾问 warn 项（如 cnc_multi_setup/cnc_internal_corner_fillet）"
            "与工程规则知识库（按实测/声明指标机检）触发的 warn+critical 规则去重计数；"
            "缺失输入的规则记 missing_input 不计告警，绝不凭空判 pass"
        ),
    }


def _cost_block(item: Mapping[str, Any] | None, quantity: int) -> dict[str, Any]:
    details = item.get("details") if isinstance(item, Mapping) and isinstance(item.get("details"), Mapping) else {}
    unit = details.get("unit_cost") if isinstance(details.get("unit_cost"), Mapping) else None
    total = details.get("total_cost") if isinstance(details.get("total_cost"), Mapping) else None
    ok = (
        isinstance(item, Mapping)
        and item.get("status") == "info"
        and isinstance(unit, Mapping)
        and all(_is_num(unit.get(k)) for k in ("min", "mid", "max"))
    )
    if ok:
        umin, umid, umax = float(unit["min"]), float(unit["mid"]), float(unit["max"])  # type: ignore[index]
        if not (umin <= umid + 1e-9 and umid <= umax + 1e-9):
            raise VariantError("NON_MONOTONIC_COST_TIERS", "成本参考估算 min<=mid<=max 被破坏", 500)
        tmin = _r(total.get("min"), 4) if isinstance(total, Mapping) else None
        tmid = _r(total.get("mid"), 4) if isinstance(total, Mapping) else None
        tmax = _r(total.get("max"), 4) if isinstance(total, Mapping) else None
        est = details.get("estimate") if isinstance(details.get("estimate"), Mapping) else {}
        return {
            "available": True,
            "status": "reference_estimate",
            "reason": None,
            "is_estimate": True,
            "is_price_quote": False,
            "basis": COST_BASIS,
            "currency": details.get("currency") or COST_CURRENCY,
            "quantity": int(est.get("quantity") or quantity),
            "cost_mid_cny": _r(umid, 4),
            "cost_range_cny": {"min": _r(umin, 4), "mid": _r(umid, 4), "max": _r(umax, 4)},
            "total_cost_mid_cny": tmid,
            "total_cost_range_cny": {"min": tmin, "mid": tmid, "max": tmax} if tmin is not None else None,
            "price_basis": "unit_cost_cny_per_piece_at_unified_quantity",
            "disclaimer": COST_DISCLAIMER,
            "source_note": est.get("source_note") or COST_SOURCE_NOTE,
            "formula": details.get("formula"),
            "assumptions": list(item.get("assumptions") or []) if isinstance(item, Mapping) else [],
            "message": item.get("message") if isinstance(item, Mapping) else None,
        }
    reason = None
    msg = None
    if isinstance(item, Mapping):
        msg = item.get("message")
        reason = details.get("reason") or item.get("reason")
    if not reason:
        reason = "cost_estimate_not_requested" if item is not None else "cost_estimate_unavailable"
    return {
        "available": False,
        "status": "unavailable",
        "reason": str(reason),
        "is_estimate": True,
        "is_price_quote": False,
        "basis": COST_BASIS,
        "currency": COST_CURRENCY,
        "quantity": quantity,
        "cost_mid_cny": None,
        "cost_range_cny": None,
        "total_cost_mid_cny": None,
        "total_cost_range_cny": None,
        "price_basis": "unit_cost_cny_per_piece_at_unified_quantity",
        "disclaimer": COST_DISCLAIMER,
        "source_note": COST_SOURCE_NOTE,
        "formula": None,
        "assumptions": [],
        "message": msg,
    }


def _stress_block(item: Mapping[str, Any] | None) -> dict[str, Any]:
    details = item.get("details") if isinstance(item, Mapping) and isinstance(item.get("details"), Mapping) else {}
    if isinstance(item, Mapping) and item.get("status") == ANALYTICAL_STATUS and isinstance(details.get("results"), Mapping):
        res = details["results"]
        return {
            "available": True,
            "status": ANALYTICAL_STATUS,
            "reason": None,
            "is_estimate": True,
            "solver": details.get("solver") or ANALYTICAL_SOLVER,
            "fea_executed": False,
            "load_case_type": details.get("load_case_type"),
            "max_stress_mpa": _r(res.get("max_stress_mpa"), 4),
            "max_deflection_mm": _r(res.get("max_deflection_mm"), 6),
            "deflection_label": res.get("deflection_label"),
            "safety_factor": _r(res.get("safety_factor"), 4),
            "stress_type": res.get("stress_type"),
            "material_id": (details.get("inputs") or {}).get("material", {}).get("material_id")
            if isinstance(details.get("inputs"), Mapping) and isinstance((details["inputs"] or {}).get("material"), Mapping)
            else None,
            "disclaimer": ANALYTICAL_DISCLAIMER,
            "message": item.get("message"),
            "note": (
                "统一 load_case 的一阶材料力学解析参考：所有方案使用同一载荷/长度/截面输入，"
                "结果数值与方案拓扑无关（各方案相同），仅作数量级参考，不构成方案间刚度/强度排序"
            ),
        }
    reason = None
    reasons: list[str] = []
    msg = None
    if isinstance(item, Mapping):
        msg = item.get("message")
        reason = details.get("reason") or item.get("reason")
        rs = details.get("reasons")
        if isinstance(rs, (list, tuple)):
            reasons = [str(x) for x in rs]
    if not reason:
        reason = "no_load_case_provided"
    if not reasons:
        reasons = [str(reason)]
    return {
        "available": False,
        "status": "unavailable",
        "reason": str(reason),
        "reasons": reasons,
        "is_estimate": False,
        "solver": None,
        "fea_executed": False,
        "load_case_type": None,
        "max_stress_mpa": None,
        "max_deflection_mm": None,
        "deflection_label": None,
        "safety_factor": None,
        "stress_type": None,
        "material_id": None,
        "disclaimer": None,
        "message": msg,
        "note": "未提供统一 load_case（或载荷无效），未执行任何应力/变形分析，不输出任何应力数字",
    }


def _interference_block(item: Mapping[str, Any] | None) -> dict[str, Any]:
    details = item.get("details") if isinstance(item, Mapping) and isinstance(item.get("details"), Mapping) else {}
    status = item.get("status") if isinstance(item, Mapping) else None
    if status in ("pass", "warn") and isinstance(details, Mapping) and details.get("status") in ("ok", "incomplete"):
        cnt = int(details.get("interference_count") or 0)
        direct = 100.0 if status == "pass" else max(0.0, 100.0 - 25.0 * cnt)
        return {
            "available": True,
            "status": str(status),
            "reason": None,
            "check_status": details.get("check_status") or details.get("status"),
            "interference_count": cnt,
            "contact_count": int(details.get("contact_count") or 0),
            "clear_count": int(details.get("clear_count") or 0),
            "unavailable_count": int(details.get("unavailable_count") or 0),
            "max_penetration_mm": _r(details.get("max_penetration_mm"), 4),
            "min_clearance_mm": _r(details.get("min_clearance_mm"), 4),
            "overlap_volume_mm3": _r(details.get("overlap_volume_mm3"), 4),
            "mating_part_count": int(details.get("mating_part_count") or 0),
            "direct_score": round(direct, 2),
            "message": item.get("message") if isinstance(item, Mapping) else None,
            "note": "真实 B-rep 装配干涉检查（AABB 预筛 + OCCT B-rep 布尔求交/BRepExtrema 最小距离）",
        }
    reason = None
    msg = None
    if isinstance(item, Mapping):
        msg = item.get("message")
        reason = details.get("reason") or item.get("reason")
    if not reason:
        reason = "single_part_no_mating_geometry"
    return {
        "available": False,
        "status": "unavailable",
        "reason": str(reason),
        "check_status": None,
        "interference_count": None,
        "contact_count": None,
        "clear_count": None,
        "unavailable_count": None,
        "max_penetration_mm": None,
        "min_clearance_mm": None,
        "overlap_volume_mm3": None,
        "mating_part_count": int(details.get("mating_part_count") or 0) if isinstance(details, Mapping) else 0,
        "direct_score": None,
        "message": msg,
        "note": "未提供统一 mating_parts（配对零件几何），未执行装配干涉检查，不输出任何干涉结论",
    }


def _empty_metric_record(
    *,
    variant_id: str,
    label: str,
    description: str,
    topology_features: list[str],
    workspace_id: str | None,
    version_id: str | None,
    status: str,
    params: Mapping[str, Any] | None,
    material_id: str | None,
    resolved_process: str | None,
    quantity: int,
    family: str,
    build_error: Any = None,
    artifacts: Mapping[str, Any] | None = None,
    reason: str = "variant_build_failed",
) -> dict[str, Any]:
    empty_base = {
        mid: {
            "available": False,
            "score": None,
            "value": None,
            "advisor_status": None,
            "reason": reason,
            "title": METRIC_TITLES[mid],
            "formula": SCORING_RUBRIC.get(mid, {}).get("formula"),
        }
        for mid in BASE_ADVISOR_METRIC_IDS
    }
    cost = {
        "available": False, "status": "unavailable", "reason": reason, "is_estimate": True,
        "is_price_quote": False, "basis": COST_BASIS, "currency": COST_CURRENCY, "quantity": quantity,
        "cost_mid_cny": None, "cost_range_cny": None, "total_cost_mid_cny": None,
        "total_cost_range_cny": None, "price_basis": "unit_cost_cny_per_piece_at_unified_quantity",
        "disclaimer": COST_DISCLAIMER, "source_note": COST_SOURCE_NOTE, "formula": None,
        "assumptions": [], "message": None,
    }
    stress = _stress_block(None)
    stress["reason"] = reason
    stress["reasons"] = [reason]
    interference = _interference_block(None)
    interference["reason"] = reason
    dfm = {
        "process": resolved_process, "warn_count": None, "critical_count": None, "key_rule_ids": [],
        "advisor_warn_items": [], "kb_triggered_warn": [], "kb_triggered_critical": [],
        "kb_triggered_info": [], "kb_considered": 0, "kb_missing_input": 0,
        "kb_input_metrics": [], "note": "方案构建失败，未生成 DFM 指标",
    }
    metrics = {
        "volume_mm3": None, "surface_area_mm2": None, "bbox_mm": None, "mass_g": None,
        "mass_range_g": None, "material_id": material_id, "process": resolved_process,
        "process_label": PROCESS_LABELS.get(resolved_process) if resolved_process else None,
        "dfm_warn_count": None, "dfm_critical_count": None, "key_rule_ids": [],
        "cost_mid_cny": None, "cost_range_cny": None, "cost_quantity": quantity,
        "total_cost_mid_cny": None, "total_cost_range_cny": None,
        "cost_status": "unavailable", "cost_reason": reason,
        "cost_is_estimate": True, "cost_is_price_quote": False,
        "stress_status": "unavailable", "stress_max_mpa": None,
        "stress_max_deflection_mm": None, "stress_safety_factor": None, "stress_reason": reason,
        "interference_status": "unavailable", "interference_count": None,
        "interference_reason": reason,
    }
    return {
        "variant_id": variant_id,
        "label": label,
        "description": description,
        "topology_features": list(topology_features),
        "workspace_id": workspace_id,
        "version_id": version_id,
        "status": status,
        "params": copy.deepcopy(dict(params or {})),
        "material_id": material_id,
        "process": resolved_process,
        "process_label": PROCESS_LABELS.get(resolved_process) if resolved_process else None,
        "quantity": quantity,
        "family": family,
        "units": dict(CANONICAL_UNITS),
        "geometry": {
            "volume_mm3": None, "surface_area_mm2": None, "bbox_mm": None,
            "mass_g": None, "mass_range_g": None, "material_id": material_id,
        },
        "dfm": dfm,
        "cost": cost,
        "stress": stress,
        "interference": interference,
        "metrics": metrics,
        "advisor_summary": None,
        "artifacts": dict(artifacts or {}),
        "build_error": copy.deepcopy(build_error),
        "scoring_inputs": {
            "base_metric_scores": empty_base,
            "cost": {"available": False, "value": None, "reason": reason},
            "stress": {"available": False, "value": None, "reason": reason},
            "interference": {"available": False, "value": None, "direct_score": None, "reason": reason},
        },
    }


def build_variant_record(
    *,
    family: str,
    variant_id: str,
    quantity: int,
    rec: Mapping[str, Any],
    workspace_id: str | None,
    include_advisor_report: bool = False,
) -> dict[str, Any]:
    """Turn one built version record into a unified deep-comparison variant record."""
    fam = FAMILIES[family]
    meta = fam["variants"][variant_id]
    status = str(rec.get("status") or "failed")
    params = rec.get("params") if isinstance(rec.get("params"), Mapping) else {}
    material_id = rec.get("material_id") or "aluminum_6061_t6"
    report = rec.get("advisor_report") if isinstance(rec.get("advisor_report"), Mapping) else {}
    measurement = rec.get("measurement") if isinstance(rec.get("measurement"), Mapping) else {}
    process_info = report.get("process") if isinstance(report.get("process"), Mapping) else {}
    resolved_process = process_info.get("resolved")
    if resolved_process is None and rec.get("process") not in (None, "", "auto"):
        resolved_process = rec.get("process")
    items = report.get("items") if isinstance(report.get("items"), Mapping) else {}
    geom = report.get("geometry") if isinstance(report.get("geometry"), Mapping) else {}

    if status != "passed" or not report:
        empty = _empty_metric_record(
            variant_id=variant_id,
            label=meta["label"],
            description=meta["description"],
            topology_features=list(meta["topology_features"]),
            workspace_id=workspace_id,
            version_id=rec.get("version_id"),
            status=status,
            params=params,
            material_id=material_id,
            resolved_process=resolved_process,
            quantity=quantity,
            family=family,
            build_error=rec.get("build_error"),
            artifacts={"step_path": rec.get("step_path"), "stl_path": rec.get("stl_path")},
            reason="variant_build_failed",
        )
        return empty

    vol = geom.get("volume_mm3", measurement.get("volume"))
    area = geom.get("surface_area_mm2", measurement.get("area"))
    bbox = geom.get("bbox_size_mm", measurement.get("bbox_size"))
    bbox_list = _rlist(bbox, 4)
    mass_item = items.get("mass_g") if isinstance(items.get("mass_g"), Mapping) else {}
    mass_details = mass_item.get("details") if isinstance(mass_item.get("details"), Mapping) else {}
    mass_val = mass_item.get("value")
    mass_range = mass_details.get("range_g")
    if isinstance(mass_range, Mapping) and _is_num(mass_range.get("low")) and _is_num(mass_range.get("high")):
        mass_range_out = [_r(mass_range["low"], 4), _r(mass_range["high"], 4)]
    elif isinstance(mass_range, (list, tuple)) and len(mass_range) == 2:
        mass_range_out = _rlist(mass_range, 4)
    else:
        mass_range_out = None

    dfm = _dfm_summary(family, variant_id, params, measurement, report, bbox_list, resolved_process)
    cost = _cost_block(items.get("cost_estimate"), quantity)
    stress = _stress_block(items.get("fea_stress"))
    interference = _interference_block(items.get("interference_check"))

    # 基础 10 项：复用既有透明打分（score 与 goal 无关，权重才随 goal 变）
    base_scoring = score_advisor_report(report, goal="balanced", family=family, params=params)
    rows = {r["id"]: r for r in base_scoring.get("items") or []}
    base_scores: dict[str, dict[str, Any]] = {}
    for mid in BASE_ADVISOR_METRIC_IDS:
        row = rows.get(mid)
        item = items.get(mid) if isinstance(items.get(mid), Mapping) else None
        item_status = item.get("status") if isinstance(item, Mapping) else None
        details = item.get("details") if isinstance(item, Mapping) and isinstance(item.get("details"), Mapping) else {}
        entry = {
            "available": False,
            "score": None,
            "value": None,
            "advisor_status": item_status,
            "reason": None,
            "title": METRIC_TITLES[mid],
            "formula": (row or {}).get("formula") or SCORING_RUBRIC.get(mid, {}).get("formula"),
        }
        if row is not None and row.get("included_in_denominator") is True and _is_num(row.get("score")):
            entry["available"] = True
            entry["score"] = round(float(row["score"]), 2)
            entry["value"] = row.get("advisor_value")
            entry["reason"] = None
        elif item is not None and item_status == "unavailable":
            entry["reason"] = str(details.get("reason") or item.get("reason") or "advisor_unavailable")
        elif item is None:
            if mid.startswith("cnc_"):
                entry["reason"] = "not_applicable_process_non_cnc" if resolved_process != "cnc_milling" else "metric_not_provided"
            elif mid.startswith("fdm_"):
                entry["reason"] = "not_applicable_process_non_fdm" if resolved_process != "fdm_3d_print" else "metric_not_provided"
            else:
                entry["reason"] = "metric_not_provided_by_advisor"
        elif row is not None and row.get("advisor_status") == "unavailable":
            entry["reason"] = "advisor_unavailable"
        elif row is not None and row.get("reason"):
            entry["reason"] = "scoring_input_missing"
        else:
            entry["reason"] = "unavailable"
        base_scores[mid] = entry

    metrics = {
        "volume_mm3": _r(vol, 4),
        "surface_area_mm2": _r(area, 4),
        "bbox_mm": bbox_list,
        "mass_g": _r(mass_val, 4),
        "mass_range_g": mass_range_out,
        "material_id": material_id,
        "process": resolved_process,
        "process_label": PROCESS_LABELS.get(resolved_process) if resolved_process else None,
        "dfm_warn_count": dfm["warn_count"],
        "dfm_critical_count": dfm["critical_count"],
        "key_rule_ids": list(dfm["key_rule_ids"]),
        "cost_mid_cny": cost["cost_mid_cny"],
        "cost_range_cny": cost["cost_range_cny"],
        "cost_quantity": quantity,
        "total_cost_mid_cny": cost["total_cost_mid_cny"],
        "total_cost_range_cny": cost["total_cost_range_cny"],
        "cost_status": "available" if cost["available"] else "unavailable",
        "cost_reason": cost["reason"],
        "cost_is_estimate": True,
        "cost_is_price_quote": False,
        "stress_status": stress["status"],
        "stress_max_mpa": stress["max_stress_mpa"],
        "stress_max_deflection_mm": stress["max_deflection_mm"],
        "stress_safety_factor": stress["safety_factor"],
        "stress_reason": stress["reason"],
        "interference_status": interference["status"],
        "interference_count": interference["interference_count"],
        "interference_reason": interference["reason"],
    }

    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    record: dict[str, Any] = {
        "variant_id": variant_id,
        "label": meta["label"],
        "description": meta["description"],
        "topology_features": list(meta["topology_features"]),
        "workspace_id": workspace_id,
        "version_id": rec.get("version_id"),
        "status": status,
        "params": copy.deepcopy(dict(params)),
        "material_id": material_id,
        "process": resolved_process,
        "process_label": PROCESS_LABELS.get(resolved_process) if resolved_process else None,
        "quantity": quantity,
        "family": family,
        "units": dict(CANONICAL_UNITS),
        "geometry": {
            "volume_mm3": _r(vol, 4),
            "surface_area_mm2": _r(area, 4),
            "bbox_mm": bbox_list,
            "mass_g": _r(mass_val, 4),
            "mass_range_g": mass_range_out,
            "material_id": material_id,
        },
        "dfm": dfm,
        "cost": cost,
        "stress": stress,
        "interference": interference,
        "metrics": metrics,
        "advisor_summary": {
            "item_count": int(summary.get("item_count") or len(items)),
            "counts": copy.deepcopy(summary.get("counts")),
            "warnings": list(summary.get("warnings") or []),
            "unavailable": list(summary.get("unavailable") or []),
        },
        "artifacts": {"step_path": rec.get("step_path"), "stl_path": rec.get("stl_path")},
        "build_error": copy.deepcopy(rec.get("build_error")),
        "scoring_inputs": {
            "base_metric_scores": base_scores,
            "cost": {
                "available": bool(cost["available"]),
                "value": cost["cost_mid_cny"],
                "reason": cost["reason"],
            },
            "stress": {
                "available": bool(stress["available"]),
                "value": stress["max_stress_mpa"],
                "reason": stress["reason"],
            },
            "interference": {
                "available": bool(interference["available"]),
                "value": interference["interference_count"],
                "direct_score": interference["direct_score"],
                "reason": interference["reason"],
            },
        },
    }
    if include_advisor_report:
        record["advisor_report"] = copy.deepcopy(report)
        record["base_scoring_balanced"] = copy.deepcopy(base_scoring)
    return record


# --------------------------------------------------------------------------- #
# 一致性校验（量纲 / quantity / 工艺）
# --------------------------------------------------------------------------- #
def _validate_records_consistent(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    if not isinstance(records, (list, tuple)) or len(records) == 0:
        raise VariantError("INVALID_RECORDS", "records 必须是非空方案列表", 422)
    ids = [str(r.get("variant_id")) for r in records]
    if len(set(ids)) != len(ids):
        raise VariantError("DUPLICATE_VARIANT_IDS", f"方案 id 重复：{ids}", 422, variant_ids=ids)
    quantities: list[Any] = []
    for r in records:
        q = r.get("quantity")
        if isinstance(q, bool) or not isinstance(q, int) or q < 1:
            raise VariantError("INVALID_QUANTITY", f"方案 {r.get('variant_id')!r} 的 quantity 非法：{q!r}", 422)
        quantities.append(q)
    if len(set(quantities)) != 1:
        raise VariantError(
            "QUANTITY_MISMATCH",
            f"禁止把不同 quantity 的方案混排打分：收到 {dict(zip(ids, quantities))}",
            422,
            quantities=dict(zip(ids, quantities)),
        )
    processes = set()
    materials = []
    for r in records:
        m = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else {}
        processes.add(m.get("process"))
        materials.append(m.get("material_id"))
        cost_q = m.get("cost_quantity")
        if cost_q is not None and cost_q != quantities[0]:
            raise VariantError(
                "QUANTITY_MISMATCH",
                f"方案 {r.get('variant_id')!r} 的成本估算 quantity={cost_q} 与对比 quantity={quantities[0]} 不一致",
                422,
            )
        cblock = r.get("cost") if isinstance(r.get("cost"), Mapping) else {}
        if cblock.get("available") and cblock.get("quantity") not in (None, quantities[0]):
            raise VariantError(
                "QUANTITY_MISMATCH",
                f"方案 {r.get('variant_id')!r} 的成本 quantity={cblock.get('quantity')} 与对比 quantity={quantities[0]} 不一致",
                422,
            )
    if len(processes) != 1:
        raise VariantError(
            "MIXED_PROCESS_NOT_COMPARABLE",
            f"禁止把不同工艺（process）的方案混排打分：收到 {sorted(str(p) for p in processes)}",
            422,
            processes=sorted(str(p) for p in processes),
        )
    # 量纲一致性：每个记录的 units 必须与规范单位一致（存在的指标键逐个核对）
    for r in records:
        units = r.get("units")
        if not isinstance(units, Mapping):
            raise VariantError("UNIT_MISMATCH", f"方案 {r.get('variant_id')!r} 缺少 units 量纲声明", 422)
        m = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else {}
        for key, unit in CANONICAL_UNITS.items():
            if key not in m:
                continue
            got = units.get(key)
            if got != unit:
                raise VariantError(
                    "UNIT_MISMATCH",
                    f"方案 {r.get('variant_id')!r} 指标 {key} 量纲不一致：期望 {unit!r}，收到 {got!r}；禁止混排打分",
                    422,
                    metric=key,
                    expected=unit,
                    got=got,
                )
        bbox = m.get("bbox_mm")
        if bbox is not None and not (isinstance(bbox, (list, tuple)) and len(bbox) == 3 and all(_is_num(x) for x in bbox)):
            raise VariantError("INVALID_METRIC_VALUE", f"方案 {r.get('variant_id')!r} 的 bbox_mm 必须是 3 个数值（mm）", 422)
    resolved_process = next(iter(processes))
    return {
        "quantity": quantities[0],
        "resolved_process": resolved_process,
        "material_ids": sorted({str(x) for x in materials if x is not None}),
        "mixed_materials": len({x for x in materials if x is not None}) > 1,
    }


# --------------------------------------------------------------------------- #
# 帕累托前沿（纯函数，可独立单测）
# --------------------------------------------------------------------------- #
def _dominates(b_vals: Mapping[str, Any], a_vals: Mapping[str, Any], objectives: Sequence[str]) -> bool:
    """True when b dominates a for all-minimization objectives (honest about missing values)."""
    strict = False
    comparable = False
    for obj in objectives:
        av = a_vals.get(obj)
        bv = b_vals.get(obj)
        a_ok = _is_num(av)
        b_ok = _is_num(bv)
        if a_ok and not b_ok:
            return False  # b lacks a value that a has → cannot claim dominance
        if not a_ok and not b_ok:
            continue
        if not a_ok and b_ok:
            comparable = True
            continue
        comparable = True
        if float(bv) > float(av) + 1e-12:  # type: ignore[arg-type]
            return False
        if float(bv) < float(av) - 1e-12:  # type: ignore[arg-type]
            strict = True
    return bool(strict and comparable)


def pareto_front(
    objective_values: Mapping[str, Mapping[str, Any]],
    objectives: Sequence[str] = PARETO_OBJECTIVES,
) -> dict[str, Any]:
    """Compute non-dominated set (all objectives minimized) with dominated_by lists."""
    ids = list(objective_values.keys())
    results: dict[str, dict[str, Any]] = {}
    for a in ids:
        av = objective_values.get(a) or {}
        evaluated = any(_is_num(av.get(o)) for o in objectives)
        if not evaluated:
            results[a] = {
                "is_pareto_optimal": None,
                "evaluated": False,
                "dominated_by": [],
                "objective_values": {o: av.get(o) for o in objectives},
                "reason": "no_numeric_objectives",
            }
            continue
        dominated_by = [b for b in ids if b != a and _dominates(objective_values.get(b) or {}, av, objectives)]
        results[a] = {
            "is_pareto_optimal": len(dominated_by) == 0,
            "evaluated": True,
            "dominated_by": sorted(dominated_by),
            "objective_values": {o: _r(av.get(o), 4) if _is_num(av.get(o)) else av.get(o) for o in objectives},
        }
    front = [v for v in ids if results[v].get("is_pareto_optimal") is True]
    return {"objectives": list(objectives), "results": results, "front": front}


# --------------------------------------------------------------------------- #
# 核心：评分 + 覆盖率 + 共同覆盖集 + 帕累托 + 相对基线 + 可解释推荐
# --------------------------------------------------------------------------- #
def _default_baseline_variant_id(ids: Sequence[str]) -> str:
    for preferred in ("baseline_solid", "l_bracket_plain"):
        if preferred in ids:
            return preferred
    return ids[0]


def _delta_block(
    record: Mapping[str, Any], baseline: Mapping[str, Any]
) -> dict[str, Any]:
    m = record.get("metrics") if isinstance(record.get("metrics"), Mapping) else {}
    bm = baseline.get("metrics") if isinstance(baseline.get("metrics"), Mapping) else {}

    def pct(key: str) -> tuple[float | None, str | None]:
        v, b = m.get(key), bm.get(key)
        if not _is_num(v) or not _is_num(b) or float(b) == 0.0:
            if not _is_num(b):
                return None, "baseline_value_unavailable"
            return None, f"variant_{key}_unavailable"
        return round((float(v) - float(b)) / float(b) * 100.0, 4), None

    vol, vol_r = pct("volume_mm3")
    mass, mass_r = pct("mass_g")
    area, area_r = pct("surface_area_mm2")
    cost, cost_r = pct("cost_mid_cny")
    return {
        "baseline_variant_id": baseline.get("variant_id"),
        "is_baseline": record.get("variant_id") == baseline.get("variant_id"),
        "volume_delta_pct": vol,
        "mass_delta_pct": mass,
        "surface_area_delta_pct": area,
        "cost_mid_delta_pct": cost,
        "volume_delta_reason": vol_r,
        "mass_delta_reason": mass_r,
        "surface_area_delta_reason": area_r,
        "cost_delta_reason": cost_r,
        "formula": "delta_pct = (variant_value − baseline_value) / baseline_value × 100，保留 4 位小数；基线自身为 0.0",
    }


def _fmt_num(x: Any, nd: int = 2) -> str:
    if not _is_num(x):
        return "—"
    return f"{float(x):.{nd}f}"


def _fmt_pct(x: Any) -> str:
    if not _is_num(x):
        return "—"
    v = float(x)
    return f"{v:+.2f}%"


def render_compare_markdown(result: Mapping[str, Any]) -> str:
    """Render a paste-ready Markdown comparison report from a deep-compare result."""
    lines: list[str] = []
    family_title = result.get("family_title") or result.get("family") or "part"
    goal = result.get("goal")
    goal_label = result.get("goal_label") or GOAL_LABELS.get(goal, goal)
    process = result.get("process") if isinstance(result.get("process"), Mapping) else {}
    q = result.get("quantity")
    mat_ids = result.get("material_ids") or ([result.get("material_id")] if result.get("material_id") else [])
    variants: list[dict[str, Any]] = list(result.get("variants") or [])
    baseline_id = (result.get("delta_vs_baseline") or {}).get("baseline_variant_id")
    lines.append(f"# 多方案深度对比：{family_title} — {goal_label}")
    lines.append("")
    lines.append(
        f"- 对比口径：材料 `{', '.join(str(x) for x in mat_ids)}` / 工艺 `{process.get('resolved')}` / "
        f"统一数量 `quantity={q}` / 权重档案 `goal={goal}`"
    )
    lines.append(
        "- 重要声明：成本为公开经验参考估算（`is_estimate=true`、`is_price_quote=false`，非实时报价）；"
        "应力为一阶材料力学解析参考（`status=analytical_estimate`，非 3D 有限元）。"
    )
    cov = result.get("coverage") if isinstance(result.get("coverage"), Mapping) else {}
    partial = result.get("partial_coverage_warning") if isinstance(result.get("partial_coverage_warning"), Mapping) else {}
    if partial.get("present"):
        lines.append(f"- {partial.get('message')}")
    lines.append("")

    lines.append("## 1. 指标并排对比（同一字段 / 同一单位 / 同一舍入规则）")
    lines.append("")
    lines.append(
        "| 方案 | 状态 | 体积 mm³ | 表面积 mm² | 包围盒 mm | 质量 g | 成本参考 元/件（min–mid–max） | 总价参考 元（min–mid–max） | DFM warn/critical | 覆盖 | 总分 | 共同覆盖分 | 帕累托 |"
    )
    lines.append("| --- | --- | ---: | ---: | --- | ---: | --- | --- | --- | --- | ---: | ---: | --- |")
    for v in variants:
        m = v.get("metrics") or {}
        bbox = m.get("bbox_mm")
        bbox_txt = "×".join(_fmt_num(x, 2) for x in bbox) if isinstance(bbox, (list, tuple)) and len(bbox) == 3 else "—"
        cr = m.get("cost_range_cny")
        cost_txt = (
            f"{_fmt_num(cr.get('min'), 2)}–{_fmt_num(cr.get('mid'), 2)}–{_fmt_num(cr.get('max'), 2)}"
            if isinstance(cr, Mapping)
            else f"—（{m.get('cost_reason') or 'unavailable'}）"
        )
        tc = (v.get("cost") or {}).get("total_cost_range_cny") if isinstance(v.get("cost"), Mapping) else None
        total_txt = (
            f"{_fmt_num(tc.get('min'), 2)}–{_fmt_num(tc.get('mid'), 2)}–{_fmt_num(tc.get('max'), 2)}"
            if isinstance(tc, Mapping)
            else "—"
        )
        dfm = v.get("dfm") or {}
        dfm_txt = f"{dfm.get('warn_count')}/{dfm.get('critical_count')}" if dfm.get("warn_count") is not None else "—"
        par = v.get("pareto") or {}
        par_txt = "前沿 ✅" if par.get("is_pareto_optimal") is True else ("—" if par.get("is_pareto_optimal") is None else "被支配")
        cov_txt = (v.get("coverage_ratio") or {}).get("fraction", "—")
        lines.append(
            f"| {v.get('label')} | {v.get('status')} | {_fmt_num(m.get('volume_mm3'), 2)} | "
            f"{_fmt_num(m.get('surface_area_mm2'), 2)} | {bbox_txt} | {_fmt_num(m.get('mass_g'), 2)} | "
            f"{cost_txt} | {total_txt} | {dfm_txt} | {cov_txt} | {_fmt_num(v.get('total_score'), 2)} | "
            f"{_fmt_num(v.get('common_score'), 2)} | {par_txt} |"
        )
    lines.append("")
    lines.append("> 表中数字按 2 位小数显示；精确值（4/6 位小数舍入）见 JSON 对应字段。")
    lines.append("")

    lines.append("## 2. 可选指标状态与覆盖率")
    lines.append("")
    lines.append("| 方案 | 成本参考估算 | 解析应力参考（非 FEA） | 干涉检查 | 可用指标 | coverage_ratio（计数） | coverage_ratio（权重） |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for v in variants:
        cost = v.get("cost") or {}
        stress = v.get("stress") or {}
        inter = v.get("interference") or {}
        covr = v.get("coverage_ratio") or {}
        if cost.get("available"):
            cost_txt = f"可用（{cost.get('currency')}，q={cost.get('quantity')}，参考估算）"
        else:
            cost_txt = f"unavailable（{cost.get('reason')}）"
        if stress.get("available"):
            stress_txt = f"analytical_estimate：{_fmt_num(stress.get('max_stress_mpa'), 3)} MPa（安全系数 {_fmt_num(stress.get('safety_factor'), 2)}）"
        else:
            stress_txt = f"unavailable（{stress.get('reason')}）"
        if inter.get("available"):
            inter_txt = f"{inter.get('status')}：干涉 {inter.get('interference_count')} 对"
        else:
            inter_txt = f"unavailable（{inter.get('reason')}）"
        avail_txt = ", ".join(v.get("available_metrics") or []) or "—"
        lines.append(
            f"| {v.get('variant_id')} | {cost_txt} | {stress_txt} | {inter_txt} | {avail_txt} | "
            f"{covr.get('fraction', '—')} | {_fmt_num(covr.get('available_weight'), 4)}/{_fmt_num(covr.get('total_weight'), 4)}"
            f" = {_fmt_num(covr.get('ratio'), 4)} |"
        )
    lines.append("")

    lines.append("## 3. 相对基线变化（基线：`" + str(baseline_id) + "`）")
    lines.append("")
    lines.append("| 方案 | Δ体积% | Δ质量% | Δ表面积% | Δ成本%（单件参考） |")
    lines.append("| --- | ---: | ---: | ---: | ---: |")
    for v in variants:
        d = v.get("delta_vs_baseline") or {}
        lines.append(
            f"| {v.get('variant_id')} | {_fmt_pct(d.get('volume_delta_pct'))} | {_fmt_pct(d.get('mass_delta_pct'))} | "
            f"{_fmt_pct(d.get('surface_area_delta_pct'))} | {_fmt_pct(d.get('cost_mid_delta_pct'))} |"
        )
    lines.append("")
    lines.append("> Δ公式：(方案值 − 基线值) / 基线值 × 100，保留 4 位小数；「—」表示该指标在基线或方案上不可用。")
    lines.append("")

    lines.append("## 4. 打分、帕累托与可解释推荐")
    lines.append("")
    scoring = result.get("scoring") if isinstance(result.get("scoring"), Mapping) else {}
    for r in scoring.get("ranking") or []:
        lines.append(
            f"{r.get('rank')}. **{r.get('label')}** — {scoring.get('ranking_basis')} = {_fmt_num(r.get('score_used'), 2)}"
            f"（总分 {_fmt_num(r.get('total_score'), 2)} / 共同覆盖分 {_fmt_num(r.get('common_score'), 2)}；"
            f"覆盖 {r.get('coverage_fraction')}；帕累托={'是' if r.get('is_pareto_optimal') else ('未评估' if r.get('is_pareto_optimal') is None else '否')}）"
        )
    lines.append("")
    rec = scoring.get("recommendation") if isinstance(scoring.get("recommendation"), Mapping) else {}
    if rec:
        lines.append(f"- **推荐（透明解释）**：{rec.get('summary')}")
        for caveat in rec.get("caveats") or []:
            lines.append(f"  - 注意：{caveat}")
        lines.append("")
    pareto = result.get("pareto") if isinstance(result.get("pareto"), Mapping) else {}
    lines.append("帕累托目标（均为越小越好）：" + "、".join(
        f"`{o.get('key')}`({o.get('unit')})" for o in pareto.get("objectives") or [] if isinstance(o, Mapping)
    ))
    for t in pareto.get("tradeoff_summary") or []:
        lines.append(f"- {t}")
    for v in variants:
        p = v.get("pareto") or {}
        if p.get("is_pareto_optimal") is False and p.get("dominated_by"):
            lines.append(f"- ⚠️ `{v.get('variant_id')}` 被 {', '.join('`' + str(x) + '`' for x in p.get('dominated_by'))} 支配（在全部共同可用的最小化目标上均不更优且至少一项更差）。")
    lines.append("")

    lines.append("## 5. 诚实说明（必读）")
    lines.append("")
    hn = result.get("honesty_notes") or []
    if isinstance(hn, list) and hn:
        for note in hn:
            lines.append(f"- {note}")
    else:
        one = result.get("honesty_note")
        if one:
            lines.append(f"- {one}")
    lines.append("")
    lines.append("## 6. 口径与免责声明")
    lines.append("")
    disc = result.get("disclaimers") if isinstance(result.get("disclaimers"), Mapping) else {}
    lines.append(f"- 成本：{disc.get('cost', COST_DISCLAIMER)}")
    lines.append(f"- 应力：{disc.get('stress', ANALYTICAL_DISCLAIMER)}")
    lines.append(f"- 通用：{disc.get('general', GENERAL_DISCLAIMER)}")
    lines.append("")
    return "\n".join(lines)


def _build_honesty_notes(
    *,
    family: str | None,
    goal: str,
    variants: list[dict[str, Any]],
    weight_profile: Mapping[str, float],
    partial_warning: Mapping[str, Any],
    by_id: Mapping[str, dict[str, Any]],
) -> list[str]:
    notes: list[str] = []
    q = variants[0].get("quantity") if variants else None
    notes.append(
        "unavailable 的指标绝不按 0 分计：已从分母排除、剩余有效权重归一化到 1；"
        "每项权重、分项分数、公式与原因均逐项摊开可复算（见 scoring.metric_scores）。"
    )
    any_cost = any((v.get("cost") or {}).get("available") for v in variants)
    if any_cost:
        notes.append(
            f"成本列为公开经验参考估算（is_estimate=true、is_price_quote=false），非实时商业报价；"
            f"所有方案统一按 quantity={q} 摊薄一次性费用后同口径对比，实际价格以加工厂核价为准。"
        )
    else:
        reasons = sorted({str((v.get("cost") or {}).get("reason")) for v in variants})
        notes.append(f"本组未生成成本参考估算（reason={reasons}），cost_estimate 已从分母排除、不计 0 分。")
    any_stress = any((v.get("stress") or {}).get("available") for v in variants)
    if any_stress:
        notes.append(
            "应力为一阶材料力学解析参考（status=analytical_estimate、solver=analytical_beam_theory），"
            "未执行 3D 有限元网格求解；统一 load_case 下各方案数值相同，不构成方案间刚度/强度排序。"
        )
    else:
        reasons = sorted({str((v.get("stress") or {}).get("reason")) for v in variants})
        notes.append(
            f"fea_stress（权重 {weight_profile.get('fea_stress')}）未参与计分：未提供统一 load_case"
            f"（reason={reasons}），已从分母排除、不计 0 分；本对比不给出刚度/强度结论。"
        )
    any_inter = any((v.get("interference") or {}).get("available") for v in variants)
    if any_inter:
        notes.append("干涉检查为真实 B-rep 装配干涉结果（AABB 预筛 + OCCT B-rep 布尔求交），仅针对传入的统一 mating_parts。")
    else:
        reasons = sorted({str((v.get("interference") or {}).get("reason")) for v in variants})
        notes.append(
            f"interference_check（权重 {weight_profile.get('interference_check')}）未参与计分：未提供统一 mating_parts"
            f"（reason={reasons}），已从分母排除、不计 0 分。"
        )
    if partial_warning.get("present"):
        notes.append(str(partial_warning.get("message")))

    # l_bracket 带筋 vs 无筋的诚实说明（brief 明确要求：不能让人误读成「带筋更差」）
    if family == "l_bracket" or ({"l_bracket_plain", "l_bracket_gusset"} <= set(by_id.keys())):
        plain = by_id.get("l_bracket_plain")
        gusset = by_id.get("l_bracket_gusset")
        if plain is not None and gusset is not None:
            pm, gm = plain.get("metrics") or {}, gusset.get("metrics") or {}
            if _is_num(pm.get("mass_g")) and _is_num(gm.get("mass_g")) and float(pm["mass_g"]) > 0:
                delta = (float(gm["mass_g"]) - float(pm["mass_g"])) / float(pm["mass_g"]) * 100.0
            else:
                delta = None
            ps, gs = plain.get("total_score"), gusset.get("total_score")
            mass_w = weight_profile.get("mass_g")
            if delta is not None and ps is not None and gs is not None and gs < ps:
                pmass_score = next(
                    (r.get("score") for r in ((gusset.get("scoring") or {}).get("metric_scores") or []) if r.get("metric_id") == "mass_g"),
                    None,
                )
                notes.append(
                    f"带筋方案 l_bracket_gusset 在 goal={goal} 下总分（{gs}）低于无筋 l_bracket_plain（{ps}），"
                    f"原因是真实三角形加强筋使体积/质量比无筋方案增加 {delta:.2f}%，在 mass_g 权重 {mass_w} 的档案下"
                    f"「材料效率」分项得分更低（gusset 分项 {pmass_score}）；这反映的是「{goal} 档案更偏好少材料」，"
                    "绝不代表带筋方案更差——加强筋的刚度/强度收益未经真实 FEA 验证，本对比不作强度结论。"
                )
            elif delta is not None:
                notes.append(
                    f"l_bracket_gusset 因真实三角形加强筋使质量比 l_bracket_plain 增加 {delta:.2f}%；"
                    "带筋的刚度/强度收益未经真实 FEA 验证，本对比不作强度结论。"
                )
    return notes


def score_and_compare(
    records: Sequence[Mapping[str, Any]],
    *,
    goal: str = "balanced",
    family: str | None = None,
    baseline_variant_id: str | None = None,
) -> dict[str, Any]:
    """Score + coverage + common coverage + Pareto + delta vs baseline for same-part variants.

    Pure/deterministic: consumes variant records (see ``build_variant_record``) and returns a
    full deep-comparison result (without family title/summary header extras).
    """
    if goal not in WEIGHT_PROFILES:
        raise VariantError("UNKNOWN_GOAL", f"unknown goal {goal!r}; allowed: {list(GOAL_IDS)}", 422)
    scope = _validate_records_consistent(records)
    quantity = scope["quantity"]
    resolved_process = scope["resolved_process"]
    recs = [copy.deepcopy(dict(r)) for r in records]
    ids = [str(r["variant_id"]) for r in recs]
    by_id = {str(r["variant_id"]): r for r in recs}
    if baseline_variant_id is None:
        baseline_variant_id = _default_baseline_variant_id(ids)
    if baseline_variant_id not in by_id:
        raise VariantError(
            "UNKNOWN_BASELINE",
            f"baseline_variant_id {baseline_variant_id!r} 不在方案列表 {ids} 中",
            422,
            variant_ids=ids,
        )

    profile = {mid: float(WEIGHT_PROFILES[goal][mid]) for mid in SCORED_METRIC_IDS}
    total_weight = round(sum(profile.values()), 6)
    if total_weight <= 0:
        raise VariantError("INVALID_WEIGHT_PROFILE", f"goal {goal!r} 权重合计必须 > 0", 422)

    # ---- 第一遍：跨方案相对分值（成本 / 应力）所需的 min 值
    def _si(r: Mapping[str, Any]) -> Mapping[str, Any]:
        si = r.get("scoring_inputs")
        return si if isinstance(si, Mapping) else {}

    cost_vals: dict[str, float] = {}
    stress_vals: dict[str, float] = {}
    for r in recs:
        vid = str(r["variant_id"])
        si = _si(r)
        c = si.get("cost") if isinstance(si.get("cost"), Mapping) else {}
        if c.get("available") and _is_num(c.get("value")) and float(c["value"]) > 0:
            cost_vals[vid] = float(c["value"])
        s = si.get("stress") if isinstance(si.get("stress"), Mapping) else {}
        if s.get("available") and _is_num(s.get("value")) and float(s["value"]) > 0:
            stress_vals[vid] = float(s["value"])
    min_cost = min(cost_vals.values()) if cost_vals else None
    min_stress = min(stress_vals.values()) if stress_vals else None

    # ---- 第二遍：逐方案逐指标
    for r in recs:
        vid = str(r["variant_id"])
        si = _si(r)
        base = si.get("base_metric_scores") if isinstance(si.get("base_metric_scores"), Mapping) else {}
        c_in = si.get("cost") if isinstance(si.get("cost"), Mapping) else {}
        s_in = si.get("stress") if isinstance(si.get("stress"), Mapping) else {}
        i_in = si.get("interference") if isinstance(si.get("interference"), Mapping) else {}

        metric_rows: list[dict[str, Any]] = []
        for mid in SCORED_METRIC_IDS:
            w = profile[mid]
            title = METRIC_TITLES[mid]
            formula = SCORING_RUBRIC.get(mid, {}).get("formula") or METRIC_SCORE_FORMULAS.get(mid, "")
            available = False
            score: float | None = None
            reason: str | None = None
            raw_value: Any = None
            raw_unit: str | None = None
            if mid == "cost_estimate":
                formula = METRIC_SCORE_FORMULAS["cost_estimate"]
                if c_in.get("available") and _is_num(c_in.get("value")) and float(c_in["value"]) > 0 and min_cost is not None:
                    available = True
                    raw_value = _r(c_in.get("value"), 4)
                    raw_unit = "CNY"
                    score = round(100.0 * min_cost / float(c_in["value"]), 2)
                else:
                    reason = str(c_in.get("reason") or "cost_estimate_unavailable")
            elif mid == "fea_stress":
                formula = METRIC_SCORE_FORMULAS["fea_stress"]
                if s_in.get("available") and _is_num(s_in.get("value")) and float(s_in["value"]) > 0 and min_stress is not None:
                    available = True
                    raw_value = _r(s_in.get("value"), 4)
                    raw_unit = "MPa"
                    score = round(100.0 * min_stress / float(s_in["value"]), 2)
                else:
                    reason = str(s_in.get("reason") or "no_load_case_provided")
            elif mid == "interference_check":
                formula = METRIC_SCORE_FORMULAS["interference_check"]
                if i_in.get("available") and _is_num(i_in.get("direct_score")):
                    available = True
                    raw_value = i_in.get("value")
                    raw_unit = "count"
                    score = round(max(0.0, min(100.0, float(i_in["direct_score"]))), 2)
                else:
                    reason = str(i_in.get("reason") or "single_part_no_mating_geometry")
            else:
                entry = base.get(mid) if isinstance(base.get(mid), Mapping) else {}
                if entry.get("available") and _is_num(entry.get("score")):
                    available = True
                    score = round(float(entry["score"]), 2)
                    raw_value = entry.get("value")
                    raw_unit = "score_input"
                    reason = None
                else:
                    reason = str(entry.get("reason") or "unavailable")
            metric_rows.append(
                {
                    "metric_id": mid,
                    "title": title,
                    "status": "available" if available else "unavailable",
                    "available": available,
                    "score": score if available else None,
                    "weight_configured": round(w, 6),
                    "weight_effective": 0.0,
                    "weighted_points": 0.0,
                    "in_common_metric_set": False,
                    "weight_effective_common": 0.0,
                    "weighted_points_common": 0.0,
                    "reason": None if available else (reason or "unavailable"),
                    "raw_value": raw_value,
                    "raw_unit": raw_unit,
                    "formula": formula,
                }
            )
        available_rows = [x for x in metric_rows if x["available"]]
        unavailable_rows = [x for x in metric_rows if not x["available"]]
        aw = sum(x["weight_configured"] for x in available_rows)
        uw = sum(x["weight_configured"] for x in unavailable_rows)
        total_score: float | None = None
        if aw > 0:
            running = 0.0
            for x in available_rows:
                eff = x["weight_configured"] / aw
                x["weight_effective"] = round(eff, 8)
                x["weighted_points"] = round(float(x["score"]) * eff, 4)
                running += float(x["score"]) * eff
            total_score = round(running, 2)
        eff_sum = sum(x["weight_effective"] for x in available_rows)
        avail_ids = [x["metric_id"] for x in available_rows]
        unavail_list = [
            {"metric_id": x["metric_id"], "title": x["title"], "reason": x["reason"], "weight_configured": x["weight_configured"]}
            for x in unavailable_rows
        ]
        cov_ratio = {
            "fraction": f"{len(available_rows)}/{len(SCORED_METRIC_IDS)}",
            "available_count": len(available_rows),
            "total_count": len(SCORED_METRIC_IDS),
            "available_weight": round(aw, 6),
            "unavailable_weight": round(uw, 6),
            "total_weight": total_weight,
            "ratio": round(aw / total_weight, 6) if total_weight > 0 else None,
            "definition": (
                "fraction = 可用计分指标数 / 全部 13 项计分指标数；"
                "ratio = 可用指标配置权重之和 / 全部计分指标配置权重之和（当前 goal 权重档案）；"
                "unavailable 项从分母排除、绝不按 0 分计"
            ),
        }
        r["scoring"] = {
            "goal": goal,
            "goal_label": GOAL_LABELS.get(goal, goal),
            "metric_scores": metric_rows,
            "available_metrics": avail_ids,
            "unavailable_metrics": unavail_list,
            "coverage_ratio": cov_ratio,
            "available_weight": round(aw, 6),
            "unavailable_weight": round(uw, 6),
            "total_weight": total_weight,
            "total_score": total_score,
            "common_score": None,
            "common_weight": None,
            "weight_normalization": {
                "raw_weight_sum_available": round(aw, 6),
                "raw_weight_sum_unavailable_excluded": round(uw, 6),
                "total_weight_configured": total_weight,
                "normalized_effective_weight_sum": round(eff_sum, 6),
                "note": "分母只含可用计分指标：unavailable 项配置权重整数排除、剩余有效权重归一化到 1；unavailable 绝不计 0 分",
            },
        }

    # ---- 跨方案共同覆盖集
    avail_sets = {str(r["variant_id"]): set(r["scoring"]["available_metrics"]) for r in recs}
    common_metric_keys = [mid for mid in SCORED_METRIC_IDS if all(mid in avail_sets[str(r["variant_id"])] for r in recs)]
    common_weight = round(sum(profile[mid] for mid in common_metric_keys), 6)
    all_equal = len({frozenset(s) for s in avail_sets.values()}) <= 1
    union_keys = set().union(*avail_sets.values()) if avail_sets else set()
    differing_keys = [mid for mid in SCORED_METRIC_IDS if mid in union_keys and mid not in common_metric_keys]

    for r in recs:
        vid = str(r["variant_id"])
        rows = r["scoring"]["metric_scores"]
        for x in rows:
            if x["available"] and x["metric_id"] in common_metric_keys:
                x["in_common_metric_set"] = True
        if common_weight > 0:
            running = 0.0
            for x in rows:
                if x["metric_id"] in common_metric_keys and x["available"]:
                    eff = x["weight_configured"] / common_weight
                    x["weight_effective_common"] = round(eff, 8)
                    x["weighted_points_common"] = round(float(x["score"]) * eff, 4)
                    running += float(x["score"]) * eff
            common_score: float | None = round(running, 2)
        else:
            common_score = None
        r["scoring"]["common_score"] = common_score
        r["scoring"]["common_weight"] = common_weight
        r["scoring"]["common_effective_weight_sum"] = round(
            sum(x["weight_effective_common"] for x in rows if x["in_common_metric_set"]), 6
        )
        r["total_score"] = r["scoring"]["total_score"]
        r["common_score"] = common_score
        r["score"] = r["scoring"]["total_score"]
        r["available_metrics"] = list(r["scoring"]["available_metrics"])
        r["unavailable_metrics"] = copy.deepcopy(r["scoring"]["unavailable_metrics"])
        r["coverage_ratio"] = copy.deepcopy(r["scoring"]["coverage_ratio"])
        r["coverage"] = {
            "fraction": r["coverage_ratio"]["fraction"],
            "ratio": r["coverage_ratio"]["ratio"],
            "available_weight": r["coverage_ratio"]["available_weight"],
            "total_weight": total_weight,
        }

    partial_present = not all_equal
    if partial_present:
        covered = ", ".join(
            f"{vid}={len(avail_sets[vid])}/{len(SCORED_METRIC_IDS)}" for vid in ids
        )
        if common_weight > 0:
            partial_msg = (
                f"⚠️ 部分覆盖警告：各方案可用指标集合不一致（{covered}；差异指标：{', '.join(differing_keys) or '无'}）；"
                f"仅按跨方案共同可用指标 {common_metric_keys}（共同权重 {common_weight}/{total_weight}）计算的 "
                "common_score 才是公平对比；缺指标的方案不按 0 分计，排名已改用 common_score。"
            )
        else:
            partial_msg = (
                f"⚠️ 部分覆盖警告：各方案可用指标集合不一致（{covered}；差异指标：{', '.join(differing_keys) or '无'}）；"
                f"无共同可用指标（共同权重 0/{total_weight}），无法按共同指标公平比较；"
                "缺指标的方案不按 0 分计，本次仅给出各方案自身可用指标归一化的 total_score，排名仅供参考。"
            )
    else:
        partial_msg = None
    partial_warning = {
        "present": partial_present,
        "message": partial_msg,
        "differing_metric_keys": differing_keys,
        "available_sets_by_variant": {vid: sorted(s) for vid, s in avail_sets.items()},
        "common_metric_keys": list(common_metric_keys),
        "common_weight": common_weight,
        "common_weight_fraction": round(common_weight / total_weight, 6) if total_weight > 0 else None,
        "policy": "不完整覆盖绝不按 0 分补齐；只按共同可用指标比较，并给出 common_score 与醒目警告",
    }

    # ---- 帕累托前沿
    obj_values: dict[str, dict[str, Any]] = {}
    for r in recs:
        m = r.get("metrics") if isinstance(r.get("metrics"), Mapping) else {}
        obj_values[str(r["variant_id"])] = {o: m.get(o) for o in PARETO_OBJECTIVES}
    pareto = pareto_front(obj_values, PARETO_OBJECTIVES)
    pareto["objectives"] = [
        {"key": o, "direction": _PARETO_OBJECTIVE_META[o]["direction"], "unit": _PARETO_OBJECTIVE_META[o]["unit"],
         "source": _PARETO_OBJECTIVE_META[o]["source"]}
        for o in PARETO_OBJECTIVES
    ]
    pareto["note"] = (
        "非支配解（帕累托前沿）：在所有共同可用的最小化目标上均不劣于对方、且至少一项严格更优才构成支配；"
        "任一方缺目标值时绝不判支配；全部目标均缺值的方案标 is_pareto_optimal=null（未评估）。"
    )
    for r in recs:
        vid = str(r["variant_id"])
        res = pareto["results"][vid]
        r["pareto"] = {
            "is_pareto_optimal": res["is_pareto_optimal"],
            "evaluated": res["evaluated"],
            "dominated_by": list(res["dominated_by"]),
            "objective_values": res["objective_values"],
        }
    # 权衡说明（前沿成员两两比较）
    tradeoffs: list[str] = []
    front = pareto["front"]
    for i in range(len(front)):
        for j in range(i + 1, len(front)):
            a, b = front[i], front[j]
            ov_a, ov_b = obj_values[a], obj_values[b]
            better_a = [o for o in PARETO_OBJECTIVES if _is_num(ov_a.get(o)) and _is_num(ov_b.get(o)) and float(ov_a[o]) < float(ov_b[o]) - 1e-12]
            better_b = [o for o in PARETO_OBJECTIVES if _is_num(ov_a.get(o)) and _is_num(ov_b.get(o)) and float(ov_b[o]) < float(ov_a[o]) - 1e-12]
            if better_a and better_b:
                def describe(who: str, objs: list[str], vals: Mapping[str, Any]) -> str:
                    parts = []
                    for o in objs:
                        unit = {"mass_g": " g", "cost_mid_cny": " 元/件", "dfm_warn_count": "", "dfm_critical_count": ""}[o]
                        parts.append(f"{o}={_fmt_num(vals.get(o), 2)}{unit}")
                    return f"{who} 更优（{'、'.join(parts)}）"
                tradeoffs.append(
                    f"`{a}` 与 `{b}` 互不支配：{describe(a, better_a, ov_a)}，{describe(b, better_b, ov_b)}"
                )
    pareto["tradeoff_summary"] = tradeoffs

    # ---- 相对基线变化
    baseline = by_id[baseline_variant_id]
    for r in recs:
        d = _delta_block(r, baseline)
        r["delta_vs_baseline"] = d
    delta_block = {
        "baseline_variant_id": baseline_variant_id,
        "definition": "delta_pct = (variant_value − baseline_value) / baseline_value × 100，四舍五入 4 位小数；基线自身各项为 0.0；缺值时为 null 并给 reason",
        "precision_percent_decimals": 4,
        "by_variant": {str(r["variant_id"]): r["delta_vs_baseline"] for r in recs},
    }

    # ---- 排名与可解释推荐
    use_common = bool(partial_present and common_weight > 0)
    ranking_basis = "common_score" if use_common else "total_score"
    score_key = "common_score" if use_common else "total_score"
    scored = [r for r in recs if _is_num(r.get(score_key))]
    ranked = sorted(scored, key=lambda x: (-float(x[score_key]), str(x["variant_id"])))
    ranking = []
    for rank, r in enumerate(ranked, start=1):
        p = r["pareto"]
        ranking.append(
            {
                "rank": rank,
                "variant_id": r["variant_id"],
                "label": r.get("label"),
                "score_used": r.get(score_key),
                "total_score": r.get("total_score"),
                "common_score": r.get("common_score"),
                "coverage_fraction": (r.get("coverage_ratio") or {}).get("fraction"),
                "goodness": {
                    "total_score": r.get("total_score"),
                    "common_score": r.get("common_score"),
                },
                "is_pareto_optimal": p.get("is_pareto_optimal"),
                "dominated_by": list(p.get("dominated_by") or []),
            }
        )

    recommendation: dict[str, Any] = {}
    if ranked:
        top = ranked[0]
        tm = top.get("metrics") or {}
        td = top.get("delta_vs_baseline") or {}
        parts = [
            f"在 goal={goal}（{GOAL_LABELS.get(goal, goal)}）权重档案下，按 {ranking_basis} 归一化得分最高的是 "
            f"{top.get('label')}（{ranking_basis}={top.get(score_key)}）"
        ]
        if td.get("is_baseline"):
            parts.append("它本身就是基线方案")
        elif _is_num(td.get("mass_delta_pct")) or _is_num(td.get("volume_delta_pct")):
            seg = []
            if _is_num(td.get("volume_delta_pct")):
                seg.append(f"体积 {td['volume_delta_pct']:+.2f}%")
            if _is_num(td.get("mass_delta_pct")):
                seg.append(f"质量 {td['mass_delta_pct']:+.2f}%")
            if _is_num(td.get("cost_mid_delta_pct")):
                seg.append(f"单件参考成本 {td['cost_mid_delta_pct']:+.2f}%")
            parts.append("相对基线 " + "、".join(seg))
        p = top.get("pareto") or {}
        if p.get("is_pareto_optimal") is True:
            parts.append("且位于帕累托前沿（没有方案在所有最小化目标上同时不劣于它）")
        elif p.get("is_pareto_optimal") is False:
            parts.append(f"但注意它被 {p.get('dominated_by')} 帕累托支配")
        cr = tm.get("cost_range_cny")
        if isinstance(cr, Mapping):
            parts.append(
                f"单件参考成本约 {cr.get('mid')} 元（区间 {cr.get('min')}–{cr.get('max')} 元，quantity={quantity}，非报价）"
            )
        covr = top.get("coverage_ratio") or {}
        parts.append(f"指标覆盖 {covr.get('fraction')}")
        caveats: list[str] = []
        if partial_present:
            if common_weight > 0:
                caveats.append(f"部分覆盖：仅按共同可用指标 {common_metric_keys} 公平比较；缺指标项未按 0 分计")
            else:
                caveats.append("部分覆盖：无共同可用指标，无法按共同指标公平比较；缺指标项未按 0 分计，排名仅供参考")
        if not top.get("cost") or not (top.get("cost") or {}).get("available"):
            caveats.append("成本参考估算不可用，未参与打分")
        if not (top.get("stress") or {}).get("available"):
            caveats.append("未提供统一 load_case，fea_stress 未参与打分，结论不含刚度/强度判断")
        if not (top.get("interference") or {}).get("available"):
            caveats.append("未提供统一 mating_parts，interference_check 未参与打分")
        if family == "l_bracket" and goal == "lightweight" and "l_bracket_gusset" in by_id:
            caveats.append("lightweight 档案权重偏向少材料；带筋方案的刚度收益未经 FEA 验证，不能据此判定带筋更差")
        recommendation = {
            "variant_id": top["variant_id"],
            "label": top.get("label"),
            "basis": ranking_basis,
            "score": top.get(score_key),
            "total_score": top.get("total_score"),
            "common_score": top.get("common_score"),
            "is_pareto_optimal": p.get("is_pareto_optimal"),
            "summary": "；".join(parts) + "。",
            "caveats": caveats,
            "note": (
                "推荐只在本次对比的同零件、同材料、同工艺、同 quantity 口径内成立；"
                "不含未提供的强度/装配/成本报价结论。"
            ),
        }

    weight_profile = {mid: round(profile[mid], 6) for mid in SCORED_METRIC_IDS}
    honesty_notes = _build_honesty_notes(
        family=family,
        goal=goal,
        variants=recs,
        weight_profile=weight_profile,
        partial_warning=partial_warning,
        by_id=by_id,
    )
    honesty_note = "；".join(honesty_notes)

    # ---- 速查对比表（扁平）
    comparison_table = []
    for r in recs:
        m = r.get("metrics") or {}
        d = r.get("delta_vs_baseline") or {}
        p = r.get("pareto") or {}
        covr = r.get("coverage_ratio") or {}
        comparison_table.append(
            {
                "variant_id": r["variant_id"],
                "label": r.get("label"),
                "status": r.get("status"),
                "volume_mm3": m.get("volume_mm3"),
                "surface_area_mm2": m.get("surface_area_mm2"),
                "bbox_mm": m.get("bbox_mm"),
                "mass_g": m.get("mass_g"),
                "material_id": m.get("material_id"),
                "process": m.get("process"),
                "dfm_warn_count": m.get("dfm_warn_count"),
                "dfm_critical_count": m.get("dfm_critical_count"),
                "key_rule_ids": m.get("key_rule_ids"),
                "cost_mid_cny": m.get("cost_mid_cny"),
                "cost_range_cny": m.get("cost_range_cny"),
                "cost_status": m.get("cost_status"),
                "stress_status": m.get("stress_status"),
                "stress_max_mpa": m.get("stress_max_mpa"),
                "interference_status": m.get("interference_status"),
                "coverage_fraction": covr.get("fraction"),
                "coverage_ratio": covr.get("ratio"),
                "total_score": r.get("total_score"),
                "common_score": r.get("common_score"),
                "is_pareto_optimal": p.get("is_pareto_optimal"),
                "dominated_by": p.get("dominated_by"),
                "volume_delta_pct": d.get("volume_delta_pct"),
                "mass_delta_pct": d.get("mass_delta_pct"),
                "cost_mid_delta_pct": d.get("cost_mid_delta_pct"),
            }
        )

    # ---- 剥离打分输入（结果里不重复暴露内部 scoring_inputs）
    variants_out: list[dict[str, Any]] = []
    for r in recs:
        r.pop("scoring_inputs", None)
        r.pop("family", None)
        variants_out.append(r)

    result: dict[str, Any] = {
        "schema_version": COMPARE_DEEP_SCHEMA_VERSION,
        "module": COMPARE_DEEP_MODULE,
        "family": family,
        "goal": goal,
        "goal_label": GOAL_LABELS.get(goal, goal),
        "material_id": scope["material_ids"][0] if scope["material_ids"] else None,
        "material_ids": scope["material_ids"],
        "mixed_materials": scope["mixed_materials"],
        "process": {"resolved": resolved_process, "label": PROCESS_LABELS.get(resolved_process) if resolved_process else None},
        "quantity": quantity,
        "variant_count": len(variants_out),
        "comparison_scope": {
            "same_quantity": True,
            "quantity": quantity,
            "same_process": True,
            "resolved_process": resolved_process,
            "material_ids": scope["material_ids"],
            "mixed_materials": scope["mixed_materials"],
            "rejected_combinations": ["不同 quantity", "不同 process", "量纲 units 不一致"],
            "note": "绝对禁止把不同单位或不同 quantity 的方案混排打分；不一致直接结构化报错",
        },
        "metric_contract": {
            "schema_version": "1.0",
            "scored_metric_ids": list(SCORED_METRIC_IDS),
            "base_advisor_metric_ids": list(BASE_ADVISOR_METRIC_IDS),
            "special_metric_ids": list(SPECIAL_METRIC_IDS),
            "units": dict(CANONICAL_UNITS),
            "rounding": dict(ROUNDING_RULES),
            "notes": [
                "所有方案使用同一套字段名与单位：体积 mm^3、表面积 mm^2、包围盒 mm、质量 g、成本 CNY、应力 MPa、计数 count、得分 score_0_100",
                "几何/质量/DFM 来自真实 build123d/OCCT B-rep 实测 + 工程顾问 + 工程规则知识库",
                "成本/应力为参考估算并强制带 is_estimate=true 与 disclaimer；unavailable 项一律 null + reason，绝不以 0 代替",
            ],
        },
        "variants": variants_out,
        "comparison_table": comparison_table,
        "coverage": {
            "total_metric_count": len(SCORED_METRIC_IDS),
            "metric_ids": list(SCORED_METRIC_IDS),
            "by_variant": {
                str(v["variant_id"]): {
                    "available_metrics": list(v.get("available_metrics") or []),
                    "unavailable_metrics": copy.deepcopy(v.get("unavailable_metrics") or []),
                    "coverage_ratio": copy.deepcopy(v.get("coverage_ratio") or {}),
                }
                for v in variants_out
            },
            "common_metric_keys": list(common_metric_keys),
            "common_weight": common_weight,
            "total_weight": total_weight,
            "common_weight_fraction": round(common_weight / total_weight, 6) if total_weight > 0 else None,
            "partial_coverage_warning": copy.deepcopy(partial_warning),
            "definition": "coverage_ratio 同时给出计数口径 fraction（可用/13）与权重口径 ratio（可用配置权重/总配置权重）；二者均不含 unavailable 计 0",
        },
        "partial_coverage_warning": copy.deepcopy(partial_warning),
        "common_metric_keys": list(common_metric_keys),
        "common_weight": common_weight,
        "scoring": {
            "goal": goal,
            "goal_label": GOAL_LABELS.get(goal, goal),
            "weights_profile": weight_profile,
            "total_weight_configured": total_weight,
            "metric_rubric": {
                mid: {
                    "title": METRIC_TITLES[mid],
                    "unit": "score_0_100",
                    "weight_configured": weight_profile[mid],
                    "formula": METRIC_SCORE_FORMULAS.get(mid) or SCORING_RUBRIC.get(mid, {}).get("formula", ""),
                    "assumption": SCORING_RUBRIC.get(mid, {}).get("assumption", ""),
                }
                for mid in SCORED_METRIC_IDS
            },
            "by_variant": {
                str(v["variant_id"]): copy.deepcopy(v["scoring"]) for v in variants_out
            },
            "formula": (
                "total_score = Σ(score_i × weight_effective_i)，weight_effective_i = w_i / Σ(w over 可用指标)，"
                "unavailable 指标不进分母、不计 0 分；common_score = Σ(score_i × w_i / common_weight) 仅按跨方案共同可用指标"
            ),
            "ranking": ranking,
            "ranking_basis": ranking_basis,
            "recommendation": recommendation,
            "honesty_note": honesty_note,
            "honesty_notes": honesty_notes,
        },
        "pareto": pareto,
        "delta_vs_baseline": delta_block,
        "honesty_note": honesty_note,
        "honesty_notes": honesty_notes,
        "disclaimers": {
            "cost": COST_DISCLAIMER,
            "stress": ANALYTICAL_DISCLAIMER,
            "general": GENERAL_DISCLAIMER,
        },
    }
    result["markdown"] = render_compare_markdown(result)
    return result


# --------------------------------------------------------------------------- #
# 编排：真建方案 + 深度对比
# --------------------------------------------------------------------------- #
def _resolve_family_and_variants(
    manager: Any,
    *,
    family: str,
    variants: list[str] | None,
    params: Mapping[str, Any] | None,
) -> tuple[list[str], dict[str, dict[str, float]], list[str]]:
    if family not in FAMILIES:
        raise VariantError("UNKNOWN_FAMILY", f"unknown family {family!r}; allowed: {sorted(FAMILIES)}", 422)
    fam = FAMILIES[family]
    if variants is None:
        selected = list(fam["variant_order"])
    else:
        if not isinstance(variants, list) or not variants:
            raise VariantError("INVALID_VARIANTS", "variants must be a non-empty list of variant ids", 422)
        if len(set(variants)) != len(variants):
            raise VariantError("INVALID_VARIANTS", "variants contains duplicates", 422)
        bad = [v for v in variants if v not in fam["variants"]]
        if bad:
            raise VariantError(
                "UNKNOWN_VARIANT",
                f"unknown variant(s) {bad} for family {family!r}; allowed: {list(fam['variant_order'])}",
                422,
            )
        selected = list(variants)
    family_allowed: set[str] = set(fam["base_params"].keys())
    for vmeta in fam["variants"].values():
        family_allowed |= set(vmeta["extra_params"].keys())
    overrides: dict[str, float] = {}
    if params is not None:
        if not isinstance(params, Mapping):
            raise VariantError("INVALID_PARAMS", "params must be an object {name: number}", 422)
        for k, v in params.items():
            if k not in family_allowed:
                raise VariantError(
                    "UNKNOWN_PARAMETER",
                    f"unknown parameter {k!r} for family {family!r}; allowed: {sorted(family_allowed)}",
                    422,
                )
            if not _is_num(v):
                raise VariantError("INVALID_PARAMETER_VALUE", f"parameter {k!r} must be a finite number, got {v!r}", 422)
            overrides[k] = float(v)
    merged_by_variant: dict[str, dict[str, float]] = {}
    skipped_by_variant: dict[str, list[str]] = {}
    for vid in selected:
        merged = default_params(family, vid)
        skipped = sorted(set(overrides.keys()) - set(merged.keys()))
        for k, v in overrides.items():
            if k in merged:
                merged[k] = v
        merged_by_variant[vid] = merged
        if skipped:
            skipped_by_variant[vid] = skipped
    return selected, merged_by_variant, skipped_by_variant  # type: ignore[return-value]


def _validate_load_case(load_case: Any, material_id: str) -> None:
    if load_case is None:
        return
    if not isinstance(load_case, Mapping):
        raise VariantError("INVALID_LOAD_CASE", "load_case 必须是非空对象（见 stress.ANALYTICAL_CASES）", 422)
    try:
        compute_analytical_stress(load_case, material_id=material_id)
    except EngineeringInputError as exc:
        raise VariantError("INVALID_LOAD_CASE", f"load_case 无效：{exc}", 422, upstream_code=exc.code) from exc


def _validate_mating_parts(mating_parts: Any) -> None:
    if mating_parts is None:
        return
    if isinstance(mating_parts, (str, bytes, Mapping)) or not isinstance(mating_parts, (list, tuple)):
        raise VariantError("INVALID_MATING_PART", "mating_parts 必须是配对零件对象/路径的列表", 422)
    for idx, entry in enumerate(mating_parts):
        if not isinstance(entry, (Mapping, str)):
            raise VariantError("INVALID_MATING_PART", f"mating_parts[{idx}] 必须是对象或字符串", 422)


def _build_records(
    manager: Any,
    *,
    family: str,
    goal: str,
    material_id: str | None,
    process: str | None,
    variants: list[str] | None,
    params: Mapping[str, Any] | None,
    quantity: int,
    include_cost_estimate: bool,
    load_case: Mapping[str, Any] | None,
    mating_parts: Sequence[Any] | None,
    include_advisor_report: bool,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    qty = _validate_quantity(quantity)
    goal, mat, proc, defaults_applied = manager._resolve_context(goal, material_id, process)
    selected, merged_by_variant, skipped_by_variant = _resolve_family_and_variants(
        manager, family=family, variants=variants, params=params
    )
    _validate_load_case(load_case, mat)
    _validate_mating_parts(mating_parts)
    records: list[dict[str, Any]] = []
    for vid in selected:
        ws = manager.start_workspace(
            family=family,
            variant_id=vid,
            params=merged_by_variant[vid],
            goal=goal,
            material_id=mat,
            process=proc,
            include_estimates=bool(include_cost_estimate),
            cost_quantity=qty,
            load_case=load_case,
            mating_parts=mating_parts,
        )
        rec = ws.current_version()
        record = build_variant_record(
            family=family,
            variant_id=vid,
            quantity=qty,
            rec=rec,
            workspace_id=ws.workspace_id,
            include_advisor_report=include_advisor_report,
        )
        if vid in skipped_by_variant:
            record["params_not_applicable_to_variant"] = skipped_by_variant[vid]
        records.append(record)
    # 失败的方案（未解析出工艺）继承已解析的同组工艺，保证「同工艺口径」校验不被失败方案破坏
    resolved_known = next((r.get("process") for r in records if r.get("process")), None)
    for record in records:
        if record.get("process") is None:
            record["process"] = resolved_known
            record["process_label"] = PROCESS_LABELS.get(resolved_known) if resolved_known else None
            record["metrics"]["process"] = resolved_known
            record["metrics"]["process_label"] = record["process_label"]
        if record.get("material_id") is None:
            record["material_id"] = mat
            record["metrics"]["material_id"] = mat
            record["geometry"]["material_id"] = mat
    meta = {
        "goal": goal,
        "material_id": mat,
        "process_requested": proc,
        "defaults_applied": defaults_applied,
        "quantity": qty,
        "family_title": FAMILIES[family]["title"],
        "family_summary": FAMILIES[family]["summary"],
    }
    return records, meta


def _apply_header(result: dict[str, Any], meta: Mapping[str, Any], family: str) -> dict[str, Any]:
    result["family_title"] = meta.get("family_title")
    result["family_summary"] = meta.get("family_summary")
    result["process_requested"] = meta.get("process_requested")
    result["defaults_applied"] = list(meta.get("defaults_applied") or [])
    failed = [v["variant_id"] for v in result.get("variants") or [] if v.get("status") != "passed"]
    result["ok"] = len(failed) == 0
    if failed:
        result["failed_variants"] = failed
    result["markdown"] = render_compare_markdown(result)
    return result


def compare_deep(
    manager: Any,
    *,
    family: str = "mounting_plate",
    goal: str = "balanced",
    material_id: str | None = None,
    process: str | None = None,
    variants: list[str] | None = None,
    params: Mapping[str, Any] | None = None,
    quantity: int = 1,
    include_cost_estimate: bool = True,
    load_case: Mapping[str, Any] | None = None,
    mating_parts: Sequence[Any] | None = None,
    baseline_variant_id: str | None = None,
    include_advisor_report: bool = False,
) -> dict[str, Any]:
    """Build every selected variant for real, then return the full deep comparison for one goal."""
    records, meta = _build_records(
        manager,
        family=family,
        goal=goal,
        material_id=material_id,
        process=process,
        variants=variants,
        params=params,
        quantity=quantity,
        include_cost_estimate=include_cost_estimate,
        load_case=load_case,
        mating_parts=mating_parts,
        include_advisor_report=include_advisor_report,
    )
    result = score_and_compare(records, goal=meta["goal"], family=family, baseline_variant_id=baseline_variant_id)
    return _apply_header(result, meta, family)


def compare_deep_profiles(
    manager: Any,
    *,
    goals: Sequence[str],
    family: str = "mounting_plate",
    material_id: str | None = None,
    process: str | None = None,
    variants: list[str] | None = None,
    params: Mapping[str, Any] | None = None,
    quantity: int = 1,
    include_cost_estimate: bool = True,
    load_case: Mapping[str, Any] | None = None,
    mating_parts: Sequence[Any] | None = None,
    baseline_variant_id: str | None = None,
    include_advisor_report: bool = False,
) -> dict[str, Any]:
    """Build variants ONCE, then score the same real measurements under multiple weight profiles."""
    if not isinstance(goals, (list, tuple)) or not goals:
        raise VariantError("INVALID_GOALS", "goals 必须是非空权重档案列表，例如 ['lightweight','balanced']", 422)
    if len(set(goals)) != len(goals):
        raise VariantError("INVALID_GOALS", "goals contains duplicates", 422)
    for g in goals:
        if g not in WEIGHT_PROFILES:
            raise VariantError("UNKNOWN_GOAL", f"unknown goal {g!r}; allowed: {list(GOAL_IDS)}", 422)
    first_goal = str(goals[0])
    records, meta = _build_records(
        manager,
        family=family,
        goal=first_goal,
        material_id=material_id,
        process=process,
        variants=variants,
        params=params,
        quantity=quantity,
        include_cost_estimate=include_cost_estimate,
        load_case=load_case,
        mating_parts=mating_parts,
        include_advisor_report=include_advisor_report,
    )
    profiles: dict[str, Any] = {}
    for g in goals:
        # base metric scores do not depend on goal weights, but recompute nothing: reuse deep copies
        res = score_and_compare(copy.deepcopy(records), goal=str(g), family=family, baseline_variant_id=baseline_variant_id)
        profiles[str(g)] = _apply_header(res, meta, family)
    ok = all(p.get("ok") for p in profiles.values())
    md_parts = []
    for g in goals:
        md_parts.append(profiles[str(g)].get("markdown", ""))
    summary = {
        str(g): {
            "ranking": [{"rank": r["rank"], "variant_id": r["variant_id"], "score_used": r["score_used"], "basis": profiles[str(g)]["scoring"]["ranking_basis"]} for r in profiles[str(g)]["scoring"]["ranking"]],
            "recommended_variant_id": (profiles[str(g)]["scoring"]["recommendation"] or {}).get("variant_id"),
            "ranking_basis": profiles[str(g)]["scoring"]["ranking_basis"],
        }
        for g in goals
    }
    out: dict[str, Any] = {
        "ok": ok,
        "schema_version": COMPARE_DEEP_SCHEMA_VERSION,
        "module": "variant_compare_deep_profiles",
        "family": family,
        "family_title": meta.get("family_title"),
        "family_summary": meta.get("family_summary"),
        "material_id": meta.get("material_id"),
        "process_requested": meta.get("process_requested"),
        "quantity": meta.get("quantity"),
        "goals": [str(g) for g in goals],
        "profiles": profiles,
        "profiles_summary": summary,
        "markdown": "\n\n---\n\n".join(md_parts),
    }
    failed = [v["variant_id"] for v in profiles[str(goals[0])].get("variants") or [] if v.get("status") != "passed"]
    if failed:
        out["failed_variants"] = failed
    return out


__all__ = [
    "BASE_ADVISOR_METRIC_IDS",
    "CANONICAL_UNITS",
    "COMPARE_DEEP_MODULE",
    "COMPARE_DEEP_SCHEMA_VERSION",
    "GENERAL_DISCLAIMER",
    "METRIC_SCORE_FORMULAS",
    "METRIC_TITLES",
    "PARETO_OBJECTIVES",
    "ROUNDING_RULES",
    "SCORED_METRIC_IDS",
    "SPECIAL_METRIC_IDS",
    "build_variant_record",
    "compare_deep",
    "compare_deep_profiles",
    "pareto_front",
    "render_compare_markdown",
    "score_and_compare",
]
