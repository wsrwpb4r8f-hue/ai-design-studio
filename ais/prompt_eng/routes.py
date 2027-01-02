"""D2-③ 不同设计路线推荐（Design Route Recommendation）。

按需求特征（工艺 / 成本 / 重量 / 强度 / 可制造性 / 批量）生成 **差异化设计路线**
（默认 3–4 条，高批量或注塑需求时会增加批量注塑路线），并透明打分：

* 5 个准则 ``cost / strength / weight / manufacturability / batch_fit``，权重公开且
  按需求特征做**显式可追溯**的调整（``criteria[].rationale``）；
* 每条路线给出 0–10 的逐项得分、加权贡献、总分、排名、优缺点、适用条件与预估风险；
* **诚实声明**：这是确定性规则打分（heuristic），**不是 FEA / 仿真结果，也不是报价**。
"""

from __future__ import annotations

from typing import Any, Mapping

from ais.prompt_eng.schema import (
    MATERIAL_FAMILY,
    PROCESS_LABELS,
    validate_state,
)

__all__ = ["recommend_routes", "CRITERIA_ORDER", "ROUTE_NAMES", "ROUTE_DISCLAIMER"]

CRITERIA_ORDER: tuple[str, ...] = ("cost", "strength", "weight", "manufacturability", "batch_fit")
CRITERIA_LABELS: dict[str, str] = {
    "cost": "成本",
    "strength": "强度/承载",
    "weight": "重量",
    "manufacturability": "可制造性",
    "batch_fit": "批量适配",
}
BASE_WEIGHTS: dict[str, float] = {c: 0.2 for c in CRITERIA_ORDER}

ROUTE_DISCLAIMER = (
    "路线评分为确定性规则打分（0–10 分，权重公开），不是 FEA/仿真结果，也不是商业报价；"
    "仅用于方案探索与取舍参考，最终方案需按真实工况校核。"
)

ROUTE_NAMES: dict[str, str] = {
    "lightweight_ribbed": "轻量化筋板方案",
    "cost_standard_parts": "成本优先标准件方案",
    "strength_priority_cnc": "强度优先加厚 / CNC 方案",
    "mass_production_injection": "批量注塑方案",
    "sheet_metal_bent": "钣金折弯方案",
}


def _clamp(v: float) -> float:
    return round(max(0.0, min(10.0, float(v))), 2)


def _features(state: Mapping[str, Any]) -> dict[str, Any]:
    load = float(state.get("load_kg") or 0.0)
    pressure = float(state.get("pressure_mpa") or 0.0)
    cost_target = state.get("cost_target_cny")
    weight_target = state.get("weight_target_g")
    batch = state.get("batch_size")
    tol = state.get("tolerance_mm")
    tight_tol = tol is not None and tol <= 0.05
    ultra_tol = tol is not None and tol <= 0.01
    material = state.get("material")
    metal_material = material in MATERIAL_FAMILY and MATERIAL_FAMILY[material] == "metal"
    return {
        "load_kg": load,
        "pressure_mpa": pressure,
        "high_load": load >= 30.0 or pressure >= 0.5,
        "moderate_load": (load >= 8.0 or pressure >= 0.15) and not (load >= 30.0 or pressure >= 0.5),
        "cost_target_cny": cost_target,
        "weight_target_g": weight_target,
        "batch_size": batch,
        "tolerance_mm": tol,
        "tight_tol": tight_tol,
        "ultra_tol": ultra_tol,
        "waterproof": bool(state.get("waterproof")),
        "process": state.get("process"),
        "material": material,
        "metal_material": metal_material,
    }


def _compute_weights(f: Mapping[str, Any]) -> tuple[dict[str, float], list[dict[str, Any]]]:
    raw = dict(BASE_WEIGHTS)
    rationale: list[dict[str, Any]] = []

    def _boost(crit: str, amount: float, why: str) -> None:
        raw[crit] += amount
        rationale.append({"criterion": crit, "delta": amount, "reason": why})

    rationales: dict[str, list[str]] = {c: ["基础权重 0.20"] for c in CRITERIA_ORDER}
    if f["cost_target_cny"] is not None:
        _boost("cost", 0.10, "给出目标成本 → 成本权重 +0.10")
        rationales["cost"].append("给出目标成本 → +0.10")
    if f["load_kg"] > 0 or f["pressure_mpa"] > 0:
        _boost("strength", 0.10, "给出承载/压力 → 强度权重 +0.10")
        rationales["strength"].append("给出承载/压力 → +0.10")
    if f["weight_target_g"] is not None:
        _boost("weight", 0.10, "给出重量目标 → 重量权重 +0.10")
        rationales["weight"].append("给出重量目标 → +0.10")
    if f["tight_tol"] or f["waterproof"]:
        why = []
        if f["tight_tol"]:
            why.append("高精度公差")
        if f["waterproof"]:
            why.append("防水要求")
        _boost("manufacturability", 0.10, f"{'、'.join(why)} → 可制造性权重 +0.10")
        rationales["manufacturability"].append(f"{'、'.join(why)} → +0.10")
    if f["batch_size"] is not None and f["batch_size"] >= 100:
        _boost("batch_fit", 0.10, "批量 ≥ 100 件 → 批量适配权重 +0.10")
        rationales["batch_fit"].append("批量 ≥ 100 件 → +0.10")

    total = sum(raw.values())
    weights = {c: round(raw[c] / total, 4) for c in CRITERIA_ORDER}
    # 把四舍五入残差补到最后一项，保证权重和严格为 1.0
    residual = round(1.0 - sum(weights.values()), 4)
    weights[CRITERIA_ORDER[-1]] = round(weights[CRITERIA_ORDER[-1]] + residual, 4)
    criteria = [
        {
            "id": c,
            "label": CRITERIA_LABELS[c],
            "weight": weights[c],
            "base_weight": BASE_WEIGHTS[c],
            "rationale": "；".join(rationales[c]),
        }
        for c in CRITERIA_ORDER
    ]
    return weights, criteria


# --------------------------------------------------------------------------- #
# 各路线打分（纯确定性，输入特征 → 0–10 分）
# --------------------------------------------------------------------------- #
def _score_lightweight_ribbed(f: Mapping[str, Any]) -> dict[str, float]:
    cost = 7.0
    if f["cost_target_cny"] is not None and f["cost_target_cny"] < 20:
        cost -= 2.0
    if f["process"] == "cnc_milling":
        cost -= 1.0
    if f["batch_size"] and f["batch_size"] >= 500:
        cost -= 1.5
    strength = 6.0
    if f["high_load"]:
        strength -= 1.5
    elif f["moderate_load"]:
        strength += 0.5
    if f["process"] in ("cnc_milling", "sheet_metal") or f["metal_material"]:
        strength += 1.0
    weight = 9.5 + (0.5 if f["weight_target_g"] is not None else 0.0)
    manufacturability = 8.0
    if f["tight_tol"]:
        manufacturability -= 2.5
    if f["waterproof"]:
        manufacturability -= 1.5
    if f["process"] == "sheet_metal":
        manufacturability -= 0.5
    batch_fit = 7.0
    if f["batch_size"]:
        if f["batch_size"] >= 500:
            batch_fit -= 2.5
        elif f["batch_size"] >= 100:
            batch_fit -= 1.0
        elif f["batch_size"] <= 20:
            batch_fit += 1.0
    return {
        "cost": _clamp(cost),
        "strength": _clamp(strength),
        "weight": _clamp(weight),
        "manufacturability": _clamp(manufacturability),
        "batch_fit": _clamp(batch_fit),
    }


def _score_cost_standard_parts(f: Mapping[str, Any]) -> dict[str, float]:
    cost = 9.0
    if f["cost_target_cny"] is not None and f["cost_target_cny"] <= 30:
        cost += 0.5
    if f["ultra_tol"]:
        cost -= 4.0
    elif f["tight_tol"]:
        cost -= 2.5
    if f["high_load"]:
        cost -= 0.5
    strength = 5.5
    if f["high_load"]:
        strength -= 1.5
    elif f["moderate_load"]:
        strength -= 0.5
    else:
        strength += 1.0
    weight = 6.5 - (0.5 if f["weight_target_g"] is not None else 0.0)
    manufacturability = 9.0
    if f["waterproof"]:
        manufacturability -= 2.0
    if f["tight_tol"]:
        manufacturability -= 1.5
    batch_fit = 8.0
    if f["batch_size"]:
        if f["batch_size"] >= 500:
            batch_fit -= 1.0
        elif f["batch_size"] <= 20:
            batch_fit += 1.0
    return {
        "cost": _clamp(cost),
        "strength": _clamp(strength),
        "weight": _clamp(weight),
        "manufacturability": _clamp(manufacturability),
        "batch_fit": _clamp(batch_fit),
    }


def _score_strength_priority_cnc(f: Mapping[str, Any]) -> dict[str, float]:
    cost = 4.0
    if f["cost_target_cny"] is None or f["cost_target_cny"] >= 100:
        cost += 1.0
    if f["cost_target_cny"] is not None and f["cost_target_cny"] < 30:
        cost -= 2.0
    if f["batch_size"] and f["batch_size"] >= 500:
        cost -= 1.5
    strength = 9.5 + (0.5 if f["high_load"] else 0.0)
    weight = 5.0 - (1.0 if f["weight_target_g"] is not None else 0.0)
    manufacturability = 8.0
    if f["tight_tol"]:
        manufacturability += 0.5
    if f["batch_size"] and f["batch_size"] >= 500:
        manufacturability -= 1.5
    if f["process"] == "sheet_metal":
        manufacturability -= 1.0
    batch_fit = 6.0
    if f["batch_size"]:
        if f["batch_size"] >= 500:
            batch_fit -= 2.5
        elif f["batch_size"] <= 20:
            batch_fit += 1.5
    return {
        "cost": _clamp(cost),
        "strength": _clamp(strength),
        "weight": _clamp(weight),
        "manufacturability": _clamp(manufacturability),
        "batch_fit": _clamp(batch_fit),
    }


def _score_mass_production_injection(f: Mapping[str, Any]) -> dict[str, float]:
    batch = f["batch_size"] or 0
    cost = 5.0
    if batch >= 1000:
        cost += 4.5
    elif batch >= 300:
        cost += 2.0
    if f["cost_target_cny"] is not None and f["cost_target_cny"] <= 30:
        cost += 0.5
    strength = 6.0 - (1.0 if f["high_load"] else 0.0)
    weight = 7.5 + (0.5 if f["weight_target_g"] is not None else 0.0)
    manufacturability = 8.0 if batch >= 300 else 4.0
    if f["tight_tol"]:
        manufacturability -= 1.0
    batch_fit = 10.0 if batch >= 1000 else (9.0 if batch >= 300 else 3.0)
    return {
        "cost": _clamp(cost),
        "strength": _clamp(strength),
        "weight": _clamp(weight),
        "manufacturability": _clamp(manufacturability),
        "batch_fit": _clamp(batch_fit),
    }


def _score_sheet_metal_bent(f: Mapping[str, Any]) -> dict[str, float]:
    cost = 8.0 + (0.5 if f["cost_target_cny"] is not None and f["cost_target_cny"] <= 30 else 0.0)
    strength = 6.0
    if f["high_load"]:
        strength -= 1.0
    elif f["moderate_load"]:
        strength += 0.5
    weight = 7.0 + (0.5 if f["weight_target_g"] is not None else 0.0)
    manufacturability = 8.0
    if f["waterproof"]:
        manufacturability -= 1.5
    if f["ultra_tol"]:
        manufacturability -= 3.0
    elif f["tight_tol"]:
        manufacturability -= 1.5
    batch_fit = 8.0
    if f["batch_size"]:
        if f["batch_size"] >= 1000:
            batch_fit -= 0.5
        elif f["batch_size"] <= 20:
            batch_fit += 0.5
    return {
        "cost": _clamp(cost),
        "strength": _clamp(strength),
        "weight": _clamp(weight),
        "manufacturability": _clamp(manufacturability),
        "batch_fit": _clamp(batch_fit),
    }


def _route(
    route_id: str,
    summary: str,
    process_suggestion: str,
    material_suggestion: str,
    scores: dict[str, float],
    pros: list[str],
    cons: list[str],
    applicable_when: list[str],
    risks: list[dict[str, str]],
    cost_tier: str,
    weights: dict[str, float],
) -> dict[str, Any]:
    contributions = {c: round(weights[c] * scores[c], 4) for c in CRITERIA_ORDER}
    total = round(sum(contributions.values()), 4)
    return {
        "route_id": route_id,
        "name": ROUTE_NAMES[route_id],
        "summary": summary,
        "process_suggestion": process_suggestion,
        "material_suggestion": material_suggestion,
        "scores": scores,
        "weights": dict(weights),
        "weighted_contributions": contributions,
        "total_score": total,
        "rank": 0,
        "pros": pros,
        "cons": cons,
        "applicable_when": applicable_when,
        "risks": risks,
        "estimated_cost_tier": cost_tier,
        "rule_based": True,
        "simulation_performed": False,
        "fea_performed": False,
    }


def recommend_routes(state: Mapping[str, Any]) -> dict[str, Any]:
    """按需求特征生成差异化设计路线并透明打分排序（不修改输入状态）。"""
    canonical = validate_state(dict(state) if isinstance(state, Mapping) else state)
    f = _features(canonical)
    weights, criteria = _compute_weights(f)

    routes: list[dict[str, Any]] = [
        _route(
            "lightweight_ribbed",
            "薄壁 + 加强筋/拓扑筋承担弯曲与扭转，尽量降低重量",
            "FDM 3D 打印（小批量）或 CNC 铝合金（需强度/精度时）",
            "PETG / PLA+（FDM）或 6061 铝合金（CNC）",
            _score_lightweight_ribbed(f),
            pros=["重量最低，材料用量省", "筋板可在不整体加厚的情况下提高刚度", "改型迭代快"],
            cons=["薄壁 + 筋根易应力集中", "对高承载/高压上限有限", "FDM 层间强度各向异性"],
            applicable_when=["重量敏感、中低载荷", "手持/外壳/支架类零件", "小中批量"],
            risks=[
                {"risk": "筋根圆角不足导致应力集中", "level": "medium", "mitigation": "筋根加 R 角并做圆滑过渡，关键处局部加厚"},
                {"risk": "薄壁在打印/加工中变形", "level": "medium", "mitigation": "提高壁圈数或改用 CNC 铝，必要时加临时支撑筋"},
            ],
            cost_tier="low",
            weights=weights,
        ),
        _route(
            "cost_standard_parts",
            "用标准型材/紧固件/简单折弯件拼装，省去复杂机加与开模",
            "标准型材 + 紧固件装配（可含简单钣金）",
            "Q235 碳钢 / 304 不锈钢 / 6061 铝型材 + 标准紧固件",
            _score_cost_standard_parts(f),
            pros=["单件成本最低、采购快", "无复杂加工与开模", "维修替换方便"],
            cons=["精度一般（难达 ±0.05 mm 内）", "结构自由度低、外观较粗糙", "连接点易松动"],
            applicable_when=["低成本/快速验证", "低载荷、无防水或易拆结构", "小批量或备件"],
            risks=[
                {"risk": "装配公差累积导致同轴度/间隙超差", "level": "medium", "mitigation": "关键配合处加定位销或改一体加工件"},
                {"risk": "紧固件松动", "level": "low", "mitigation": "加防松垫圈/螺纹胶并按扭矩装配"},
            ],
            cost_tier="low",
            weights=weights,
        ),
        _route(
            "strength_priority_cnc",
            "整体加厚 + 圆角过渡，CNC 6061 铝一体铣削，强度和精度优先",
            "CNC 铣削（金属一体件）",
            "6061-T6 铝合金（高载荷/耐蚀可改 304 不锈钢或 TC4 钛合金）",
            _score_strength_priority_cnc(f),
            pros=["强度/刚度最高，适合高承载与高压", "精度高（±0.01 mm 级可实现）", "可做密封槽与可靠螺纹孔"],
            cons=["单件成本高、加工周期长", "重量偏大（相对塑料/薄壁方案）", "小批量以外不经济"],
            applicable_when=["高承载/高压/高精度", "防水密封机加工结构", "小批量高价值零件"],
            risks=[
                {"risk": "成本超预算/交期长", "level": "medium", "mitigation": "减少装夹次数与非关键公差数量，或关键部位局部加厚"},
                {"risk": "尖角/薄壁处应力集中与加工振颤", "level": "low", "mitigation": "内角加 R 角，薄壁处预留工艺筋"},
            ],
            cost_tier="high",
            weights=weights,
        ),
    ]
    if (f["batch_size"] is not None and f["batch_size"] >= 300) or f["process"] == "injection_molding":
        routes.append(
            _route(
                "mass_production_injection",
                "开模注塑成型，批量越大单件成本越低，可一体成型筋板与密封槽",
                "注塑成型（需开模）",
                "ABS / PETG / PA12 等注塑级粒料",
                _score_mass_production_injection(f),
                pros=["大批量单件成本最低", "可一体成型复杂筋板/卡扣/密封槽", "一致性好"],
                cons=["模具费一次性投入高", "小批量不经济", "改型需改模"],
                applicable_when=["批量 ≥ 300–1000 件", "结构适合拔模与均匀壁厚", "需要防水密封槽一体成型"],
                risks=[
                    {"risk": "模具费摊销不足（批量 < 500）", "level": "medium", "mitigation": "先小批量验证结构，再按 ≥ 500 件开模"},
                    {"risk": "收缩/翘曲导致尺寸超差", "level": "medium", "mitigation": "均匀壁厚、加筋与工艺补偿；关键尺寸后加工或留余量"},
                ],
                cost_tier="low",
                weights=weights,
            )
        )
    routes.append(
        _route(
            "sheet_metal_bent",
            "激光下料 + 折弯 + 焊接/铆接的钣金结构，轻且便宜",
            "钣金折弯（激光切割 + 折弯 + 压铆/焊接）",
            "Q235 碳钢 / 304 不锈钢 / 6061 铝板",
            _score_sheet_metal_bent(f),
            pros=["轻、成本低、制造快", "适合外壳/盖板/支架", "大批量可冲压提速"],
            cons=["适合等壁厚板件，复杂三维特征受限", "高精度与防水需要额外结构", "折弯半径/孔边距有工艺限制"],
            applicable_when=["薄板外壳/盖板/安装板", "中低载荷", "成本与重量敏感"],
            risks=[
                {"risk": "折弯回弹导致尺寸偏差", "level": "medium", "mitigation": "预留折弯补偿，关键尺寸以折弯后加工保证"},
                {"risk": "薄板刚度不足易振", "level": "medium", "mitigation": "增加折边/压筋/加强板"},
            ],
            cost_tier="medium",
            weights=weights,
        )
    )

    routes.sort(key=lambda r: (-r["total_score"], r["route_id"]))
    for idx, r in enumerate(routes, start=1):
        r["rank"] = idx

    return {
        "recommendation_basis": "rule_based_heuristic_not_simulation",
        "rule_based": True,
        "simulation_performed": False,
        "fea_performed": False,
        "llm_used": False,
        "disclaimer": ROUTE_DISCLAIMER,
        "weights": weights,
        "criteria": criteria,
        "feature_snapshot": {
            "process": f["process"],
            "material": f["material"],
            "load_kg": f["load_kg"],
            "pressure_mpa": f["pressure_mpa"],
            "high_load": f["high_load"],
            "moderate_load": f["moderate_load"],
            "cost_target_cny": f["cost_target_cny"],
            "weight_target_g": f["weight_target_g"],
            "batch_size": f["batch_size"],
            "tolerance_mm": f["tolerance_mm"],
            "tight_tol": f["tight_tol"],
            "ultra_tol": f["ultra_tol"],
            "waterproof": f["waterproof"],
            "process_label": PROCESS_LABELS.get(f["process"], None) if f["process"] else None,
        },
        "route_count": len(routes),
        "ranking": [r["route_id"] for r in routes],
        "recommended_route_id": routes[0]["route_id"],
        "recommended_route_name": routes[0]["name"],
        "routes": routes,
        "differentiation_note": "各路线在工艺、材料、成本/强度/重量取向上明显不同；总分为 5 个准则的加权和，得分与权重均可逐项复核。",
    }
