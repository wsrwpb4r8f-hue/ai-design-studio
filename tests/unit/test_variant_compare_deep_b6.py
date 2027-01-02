"""选项 B 第六棒：同零件多方案深度对比（口径一致 / 诚实覆盖率 / 帕累托前沿）单测。

覆盖（全部真 build123d 沙箱建模，非 mock 几何；纯函数用受控 stub 单测数学）：
  * 统一指标口径：同一套字段名 / 单位 / 舍入规则；几何、质量、DFM 计数、成本、应力、干涉；
  * 成本参考估算：统一 quantity（q=1 vs q=20）、min<=mid<=max、总价=单件×q、
    强制 is_estimate=true / is_price_quote=false / disclaimer；
  * 诚实覆盖率：available_metrics / unavailable_metrics（reason）/ coverage_ratio
    （计数口径 "7/13" 与权重口径 available_weight/total_weight）/ 权重归一化自洽、
    unavailable 绝不计 0 分；
  * 跨方案共同覆盖集 common_metric_keys / common_score / partial_coverage_warning 公平分；
  * 帕累托前沿数学正确性（非支配、dominated_by、缺值保守、全缺值不评估）；
  * delta_vs_baseline 精度（4 位小数）；Markdown 对比表；可解释推荐与 honesty_note；
  * 两组真实样例：mounting_plate（baseline_solid/lightweight_pocket/stiffened_boss，q=1/20）
    与 l_bracket（plain/gusset，lightweight/balanced 两套权重档案并排）；
  * 合法联动：load_case（status=analytical_estimate）与 mating_parts（真实干涉 pass/warn）；
  * 量纲/数量/工艺一致性硬校验与非法参数结构化报错；
  * 新 API POST /api/v2/variants/compare-matrix 与旧端点向后兼容。
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path

import pytest

from ais.engineering import (
    ANALYTICAL_DISCLAIMER,
    ANALYTICAL_SOLVER,
    ANALYTICAL_STATUS,
    COST_DISCLAIMER,
    analyze,  # noqa: F401  (ensure engineering package fully imported before sandbox)
)
from ais.engineering.variant_compare_deep import (
    BASE_ADVISOR_METRIC_IDS,
    CANONICAL_UNITS,
    METRIC_SCORE_FORMULAS,
    PARETO_OBJECTIVES,
    SCORED_METRIC_IDS,
    compare_deep,
    pareto_front,
    render_compare_markdown,
    score_and_compare,
)
from ais.engineering.variant_workspace import VariantError, VariantManager
from ais.engineering.variants import WEIGHT_PROFILES

ROOT = Path(__file__).resolve().parents[2]

# --------------------------------------------------------------------------- #
# 解析式几何参考值（mm³ / g）
# --------------------------------------------------------------------------- #
PLATE_L, PLATE_W, PLATE_T = 100.0, 60.0, 8.0
PLATE_BASE_VOL = (
    PLATE_L * PLATE_W * PLATE_T
    - 4 * math.pi * (6 / 2) ** 2 * PLATE_T
    - (4 - math.pi) * 5**2 * PLATE_T
)
PLATE_POCKET_VOL = PLATE_BASE_VOL - (62 * 22 - (4 - math.pi) * 4**2) * PLATE_T
PLATE_BOSS_VOL = PLATE_BASE_VOL + 4 * (math.pi / 4) * (14**2 - 6**2) * 3.0
L_BRACKET_PLAIN_VOL = (80 * 50 * 8 + 80 * 8 * 60 - 80 * 8 * 8) - 4 * math.pi * (5 / 2) ** 2 * 8
L_BRACKET_GUSSET_VOL = L_BRACKET_PLAIN_VOL + 0.5 * 25 * 25 * 6
AL_DENSITY = 2.70  # g/cm³ typical for 6061-T6


def _rel_err(actual: float, expected: float) -> float:
    return abs(float(actual) - float(expected)) / abs(float(expected))


# --------------------------------------------------------------------------- #
# 受控 stub（只测纯函数数学：覆盖率 / 共同覆盖集 / 帕累托 / 校验）
# --------------------------------------------------------------------------- #
def _stub(
    variant_id: str,
    *,
    label: str | None = None,
    status: str = "passed",
    quantity: int = 1,
    process: str = "cnc_milling",
    material_id: str = "aluminum_6061_t6",
    volume_mm3: float = 1000.0,
    surface_area_mm2: float = 600.0,
    bbox_mm: tuple[float, float, float] = (10.0, 10.0, 10.0),
    mass_g: float = 2.7,
    dfm_warn_count: int = 0,
    dfm_critical_count: int = 0,
    base_scores: dict[str, float] | None = None,
    base_unavailable: dict[str, str] | None = None,
    cost_mid: float | None = 10.0,
    cost_reason: str = "cost_estimate_not_requested",
    stress_mpa: float | None = None,
    stress_reason: str = "no_load_case_provided",
    inter_count: int | None = None,
    inter_reason: str = "single_part_no_mating_geometry",
    units_override: dict[str, str] | None = None,
    cost_block_quantity: int | None = None,
) -> dict:
    b_scores = dict(base_scores or {})
    b_unavail = dict(base_unavailable or {})
    base = {}
    for mid in BASE_ADVISOR_METRIC_IDS:
        if mid in b_unavail:
            base[mid] = {
                "available": False,
                "score": None,
                "value": None,
                "advisor_status": "unavailable",
                "reason": b_unavail[mid],
            }
        else:
            base[mid] = {
                "available": True,
                "score": float(b_scores.get(mid, 80.0)),
                "value": 1.0,
                "advisor_status": "pass",
                "reason": None,
            }
    cost_avail = cost_mid is not None
    stress_avail = stress_mpa is not None
    inter_avail = inter_count is not None
    if inter_avail:
        direct = 100.0 if inter_count == 0 else max(0.0, 100.0 - 25.0 * int(inter_count))
        inter_status = "pass" if inter_count == 0 else "warn"
    else:
        direct = None
        inter_status = "unavailable"
    metrics = {
        "volume_mm3": volume_mm3,
        "surface_area_mm2": surface_area_mm2,
        "bbox_mm": list(bbox_mm),
        "mass_g": mass_g,
        "material_id": material_id,
        "process": process,
        "dfm_warn_count": dfm_warn_count,
        "dfm_critical_count": dfm_critical_count,
        "key_rule_ids": [],
        "cost_mid_cny": cost_mid if cost_avail else None,
        "cost_range_cny": {"min": cost_mid * 0.5, "mid": cost_mid, "max": cost_mid * 2.0} if cost_avail else None,
        "cost_quantity": quantity,
        "cost_status": "available" if cost_avail else "unavailable",
        "cost_reason": None if cost_avail else cost_reason,
        "stress_status": ANALYTICAL_STATUS if stress_avail else "unavailable",
        "stress_max_mpa": stress_mpa,
        "stress_max_deflection_mm": None,
        "stress_safety_factor": None,
        "stress_reason": None if stress_avail else stress_reason,
        "interference_status": inter_status,
        "interference_count": inter_count,
        "interference_reason": None if inter_avail else inter_reason,
    }
    units = dict(CANONICAL_UNITS)
    if units_override:
        units.update(units_override)
    return {
        "variant_id": variant_id,
        "label": label or variant_id,
        "description": "",
        "topology_features": [],
        "workspace_id": None,
        "version_id": "v1",
        "status": status,
        "params": {},
        "material_id": material_id,
        "process": process,
        "process_label": None,
        "quantity": quantity,
        "units": units,
        "geometry": {
            "volume_mm3": volume_mm3,
            "surface_area_mm2": surface_area_mm2,
            "bbox_mm": list(bbox_mm),
            "mass_g": mass_g,
            "mass_range_g": None,
            "material_id": material_id,
        },
        "dfm": {"warn_count": dfm_warn_count, "critical_count": dfm_critical_count, "key_rule_ids": []},
        "cost": {
            "available": cost_avail,
            "status": "reference_estimate" if cost_avail else "unavailable",
            "reason": None if cost_avail else cost_reason,
            "quantity": cost_block_quantity if cost_block_quantity is not None else quantity,
            "currency": "CNY",
            "cost_mid_cny": cost_mid if cost_avail else None,
            "cost_range_cny": metrics["cost_range_cny"],
            "total_cost_range_cny": None,
            "disclaimer": COST_DISCLAIMER,
        },
        "stress": {
            "available": stress_avail,
            "status": ANALYTICAL_STATUS if stress_avail else "unavailable",
            "reason": None if stress_avail else stress_reason,
            "max_stress_mpa": stress_mpa,
            "max_deflection_mm": None,
            "safety_factor": None,
            "disclaimer": ANALYTICAL_DISCLAIMER if stress_avail else None,
        },
        "interference": {
            "available": inter_avail,
            "status": inter_status,
            "reason": None if inter_avail else inter_reason,
            "interference_count": inter_count,
            "direct_score": direct,
        },
        "metrics": metrics,
        "advisor_summary": None,
        "artifacts": {},
        "build_error": None,
        "scoring_inputs": {
            "base_metric_scores": base,
            "cost": {"available": cost_avail, "value": cost_mid, "reason": None if cost_avail else cost_reason},
            "stress": {"available": stress_avail, "value": stress_mpa, "reason": None if stress_avail else stress_reason},
            "interference": {
                "available": inter_avail,
                "value": inter_count,
                "direct_score": direct,
                "reason": None if inter_avail else inter_reason,
            },
        },
    }


# --------------------------------------------------------------------------- #
# 真实沙箱 fixtures（模块级只建一次）
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def deep_mgr(tmp_path_factory, sandbox_config):
    root = tmp_path_factory.mktemp("b6-deep-root")
    return VariantManager(root / "variants", sandbox_config=sandbox_config)


@pytest.fixture(scope="module")
def plate_q1(deep_mgr):
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        quantity=1,
    )


@pytest.fixture(scope="module")
def plate_q20(deep_mgr):
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        quantity=20,
    )


@pytest.fixture(scope="module")
def plate_no_cost(deep_mgr):
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        variants=["baseline_solid"],
        quantity=1,
        include_cost_estimate=False,
    )


@pytest.fixture(scope="module")
def lb_profiles(deep_mgr):
    return deep_mgr.compare_deep_profiles(
        family="l_bracket",
        goals=["lightweight", "balanced"],
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        quantity=1,
    )


@pytest.fixture(scope="module")
def mate_clear(tmp_path_factory):
    """Real mating box 40×30×10 translated far away (+300 mm) → clear (pass)."""
    import build123d as bd

    d = tmp_path_factory.mktemp("b6-mate-clear")
    step = d / "mate_box.step"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    return [
        {
            "part_id": "B",
            "name": "mate_box_clear",
            "step_path": str(step),
            "transform": {"translation": [300.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]},
        }
    ]


@pytest.fixture(scope="module")
def plate_extended(deep_mgr, mate_clear):
    load_case = {
        "type": "cantilever_end_load",
        "load_n": 100.0,
        "length_mm": 80.0,
        "section": {"type": "rectangle", "b_mm": 20.0, "h_mm": 8.0},
        "material_id": "aluminum_6061_t6",
    }
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        variants=["baseline_solid", "lightweight_pocket"],
        quantity=1,
        load_case=load_case,
        mating_parts=mate_clear,
    )


@pytest.fixture(scope="module")
def plate_partial_failed(deep_mgr):
    """真实部分失败：pocket_rib=40 使 lightweight_pocket 参数校验失败（不构建），其余两方案真建。"""
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        quantity=1,
        params={"pocket_rib": 40.0},
    )


@pytest.fixture(scope="module")
def plate_overlap(deep_mgr, tmp_path_factory):
    """Real interfering mating box overlapping the mounting plate → warn (count 1)."""
    import build123d as bd

    d = tmp_path_factory.mktemp("b6-mate-overlap")
    step = d / "mate_box_overlap.step"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    mate = [
        {
            "part_id": "B",
            "name": "mate_box_overlap",
            "step_path": str(step),
            "transform": {"translation": [35.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]},
        }
    ]
    return deep_mgr.compare_deep(
        family="mounting_plate",
        goal="balanced",
        material_id="aluminum_6061_t6",
        process="cnc_milling",
        variants=["baseline_solid"],
        quantity=1,
        mating_parts=mate,
    )


# --------------------------------------------------------------------------- #
# A. 组 1：mounting_plate 三方案（6061 铝 CNC，q=1 / q=20）
# --------------------------------------------------------------------------- #
def test_plate_unified_metric_schema_and_units_identical(plate_q1):
    res = plate_q1
    assert res["ok"] is True and res["module"] == "variant_compare_deep"
    assert res["family"] == "mounting_plate" and res["quantity"] == 1
    assert res["variant_count"] == 3
    ids = [v["variant_id"] for v in res["variants"]]
    assert ids == ["baseline_solid", "lightweight_pocket", "stiffened_boss"]
    # 同一套字段名 / 单位（每个方案 units 完全一致）
    units_list = [v["units"] for v in res["variants"]]
    assert units_list[0] == units_list[1] == units_list[2] == dict(CANONICAL_UNITS)
    assert res["metric_contract"]["scored_metric_ids"] == list(SCORED_METRIC_IDS)
    assert res["metric_contract"]["units"] == dict(CANONICAL_UNITS)
    required_flat_keys = {
        "volume_mm3", "surface_area_mm2", "bbox_mm", "mass_g", "material_id", "process",
        "dfm_warn_count", "dfm_critical_count", "key_rule_ids", "cost_mid_cny", "cost_range_cny",
        "cost_quantity", "cost_status", "cost_is_estimate", "cost_is_price_quote",
        "stress_status", "stress_max_mpa", "interference_status", "interference_count",
    }
    for v in res["variants"]:
        assert v["status"] == "passed" and v["build_error"] is None
        assert v["material_id"] == "aluminum_6061_t6"
        assert v["quantity"] == 1
        assert required_flat_keys <= set(v["metrics"].keys())
        assert set(v["metrics"].keys()) == set(res["variants"][0]["metrics"].keys())  # 同字段名
        for key in ("volume_mm3", "surface_area_mm2", "mass_g", "cost_mid_cny"):
            val = v["metrics"][key]
            assert val is None or round(float(val), 4) == float(val)  # 统一 4 位舍入
    by = {v["variant_id"]: v for v in res["variants"]}
    vb = by["baseline_solid"]["metrics"]["volume_mm3"]
    vp = by["lightweight_pocket"]["metrics"]["volume_mm3"]
    vs = by["stiffened_boss"]["metrics"]["volume_mm3"]
    assert _rel_err(vb, PLATE_BASE_VOL) < 0.002
    assert _rel_err(vp, PLATE_POCKET_VOL) < 0.002
    assert _rel_err(vs, PLATE_BOSS_VOL) < 0.002
    assert vp < vb < vs
    # 质量 = 真实体积 × 6061 密度 2.70 g/cm³
    for vid, vol in (("baseline_solid", PLATE_BASE_VOL), ("lightweight_pocket", PLATE_POCKET_VOL), ("stiffened_boss", PLATE_BOSS_VOL)):
        assert abs(by[vid]["metrics"]["mass_g"] - vol / 1000.0 * AL_DENSITY) < 0.02
    # 包围盒 mm（stiffened_boss 因凸台高 3mm → Z=11）
    assert by["baseline_solid"]["metrics"]["bbox_mm"] == [100.0, 60.0, 8.0]
    assert by["lightweight_pocket"]["metrics"]["bbox_mm"] == [100.0, 60.0, 8.0]
    assert by["stiffened_boss"]["metrics"]["bbox_mm"] == [100.0, 60.0, 11.0]


def test_plate_cost_reference_estimates_uniform_quantity_and_disclaimers(plate_q1, plate_q20):
    for res, q in ((plate_q1, 1), (plate_q20, 20)):
        assert res["quantity"] == q
        for v in res["variants"]:
            c = v["cost"]
            assert c["available"] is True and c["status"] == "reference_estimate"
            assert c["is_estimate"] is True and c["is_price_quote"] is False
            assert c["disclaimer"] == COST_DISCLAIMER == "公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准"
            assert c["currency"] == "CNY" and c["quantity"] == q
            rng = c["cost_range_cny"]
            assert rng["min"] <= rng["mid"] <= rng["max"]
            assert c["cost_mid_cny"] == rng["mid"]
            trng = c["total_cost_range_cny"]
            assert trng["min"] <= trng["mid"] <= trng["max"]
            # 单件与总价同 q 口径：总价 mid ≈ 单件 mid × q（cost_estimator 各自 4 位舍入，容差 ±0.01）
            assert abs(trng["mid"] - rng["mid"] * q) < 0.01
            # 扁平指标与 cost 分块严格一致（同一字段/同一数值）
            m = v["metrics"]
            assert m["cost_mid_cny"] == rng["mid"]
            assert m["cost_range_cny"] == rng
            assert m["cost_quantity"] == q and m["cost_status"] == "available"
            assert m["cost_is_estimate"] is True and m["cost_is_price_quote"] is False
            # 全部方案 quantity 相同（硬口径）
            assert v["quantity"] == q
        assert res["comparison_scope"]["same_quantity"] is True
        assert res["comparison_scope"]["quantity"] == q


def test_plate_quantity_20_lower_unit_cost_than_quantity_1(plate_q1, plate_q20):
    by1 = {v["variant_id"]: v for v in plate_q1["variants"]}
    by20 = {v["variant_id"]: v for v in plate_q20["variants"]}
    for vid in ("baseline_solid", "lightweight_pocket", "stiffened_boss"):
        # 几何与质量与 quantity 无关（真实实测）；成本按数量摊薄 → q=20 单件更低
        assert by1[vid]["metrics"]["volume_mm3"] == by20[vid]["metrics"]["volume_mm3"]
        assert by1[vid]["metrics"]["mass_g"] == by20[vid]["metrics"]["mass_g"]
        assert by20[vid]["metrics"]["cost_mid_cny"] < by1[vid]["metrics"]["cost_mid_cny"]
        assert by20[vid]["metrics"]["total_cost_mid_cny"] > by1[vid]["metrics"]["total_cost_mid_cny"]
        assert by1[vid]["coverage_ratio"]["fraction"] == by20[vid]["coverage_ratio"]["fraction"] == "7/13"


def test_plate_optional_stress_and_interference_honest_unavailable(plate_q1):
    for v in plate_q1["variants"]:
        st = v["stress"]
        assert st["available"] is False and st["status"] == "unavailable"
        assert st["max_stress_mpa"] is None and st["max_deflection_mm"] is None and st["safety_factor"] is None
        assert st["reason"] and st["disclaimer"] is None
        assert "no_load_case_provided" in st["reasons"]
        itf = v["interference"]
        assert itf["available"] is False and itf["status"] == "unavailable"
        assert itf["interference_count"] is None and itf["reason"] == "single_part_no_mating_geometry"
        m = v["metrics"]
        # 绝不以 0 冒充 unavailable
        assert m["stress_status"] == "unavailable" and m["stress_max_mpa"] is None
        assert m["interference_status"] == "unavailable" and m["interference_count"] is None
        assert m["cost_mid_cny"] is not None  # 但成本可用


def test_plate_coverage_ratio_and_weight_normalization_math(plate_q1):
    res = plate_q1
    prof = WEIGHT_PROFILES["balanced"]
    total_w = round(sum(float(prof[m]) for m in SCORED_METRIC_IDS), 6)
    assert total_w == 1.42
    for v in res["variants"]:
        sc = v["scoring"]
        rows = sc["metric_scores"]
        avail = [r for r in rows if r["available"]]
        unavail = [r for r in rows if not r["available"]]
        assert len(rows) == 13 and len(avail) == 7 and len(unavail) == 6
        assert sc["available_metrics"] == [r["metric_id"] for r in avail]
        assert all(r["metric_id"] not in sc["available_metrics"] for r in unavail)
        cov = v["coverage_ratio"]
        assert cov["fraction"] == "7/13" and cov["available_count"] == 7 and cov["total_count"] == 13
        aw = sum(float(prof[r["metric_id"]]) for r in avail)
        assert abs(cov["available_weight"] - aw) < 1e-9 and cov["available_weight"] == 0.80
        assert cov["total_weight"] == 1.42
        assert abs(cov["ratio"] - round(aw / total_w, 6)) < 1e-12
        assert abs(cov["ratio"] - 0.56338) < 1e-6
        # unavailable 项：score=None、weight_effective=0、weighted_points=0、带机器可读 reason、绝不计 0
        unavail_reasons = {u["metric_id"]: u["reason"] for u in v["unavailable_metrics"]}
        assert set(unavail_reasons) == {
            "fdm_build_volume", "fdm_wall_thickness", "fdm_overhang_support",
            "fdm_small_holes", "fea_stress", "interference_check",
        }
        assert all(isinstance(x, str) and x for x in unavail_reasons.values())
        for r in unavail:
            assert r["score"] is None and r["status"] == "unavailable"
            assert r["available"] is False
            assert r["weight_effective"] == 0.0 and r["weighted_points"] == 0.0
            assert r["reason"]
        # 有效权重归一化到 1；总分可复算
        assert abs(sum(r["weight_effective"] for r in avail) - 1.0) < 1e-6
        assert sc["weight_normalization"]["normalized_effective_weight_sum"] == 1.0
        assert sc["weight_normalization"]["raw_weight_sum_available"] == 0.80
        assert sc["weight_normalization"]["raw_weight_sum_unavailable_excluded"] == 0.62
        recomputed = sum(float(r["score"]) * float(r["weight_effective"]) for r in avail)
        assert abs(sc["total_score"] - round(recomputed, 2)) <= 0.01
        assert abs(sum(r["weighted_points"] for r in avail) - sc["total_score"]) <= 0.02
        # 若错误地把 unavailable 当 0 计入分母（0.62 权重），总分会被拉低
        naive_zero_fill = sum(float(r["score"]) * float(r["weight_configured"]) for r in avail)
        assert sc["total_score"] > naive_zero_fill + 10.0
        # 分项无 unavailable 计 0 分：所有 score 非 None 的项都在 available 列表里
        assert all(r["score"] is not None for r in avail)


def test_plate_common_coverage_equal_when_availability_identical(plate_q1):
    res = plate_q1
    num_variants = [set(v["available_metrics"]) for v in res["variants"]]
    assert num_variants[0] == num_variants[1] == num_variants[2]
    assert res["common_metric_keys"] == [m for m in SCORED_METRIC_IDS if m in num_variants[0]]
    assert res["common_weight"] == 0.80
    pw = res["partial_coverage_warning"]
    assert pw["present"] is False and pw["message"] is None and pw["differing_metric_keys"] == []
    for v in res["variants"]:
        assert v["common_score"] == v["total_score"]
        assert v["scoring"]["common_effective_weight_sum"] == 1.0
    assert res["scoring"]["ranking_basis"] == "total_score"


def test_plate_pareto_front_math_and_dominated_by(plate_q1):
    res = plate_q1
    obj = {v["variant_id"]: v["pareto"]["objective_values"] for v in res["variants"]}
    assert [o["key"] for o in res["pareto"]["objectives"]] == list(PARETO_OBJECTIVES)
    assert all(o["direction"] == "min" for o in res["pareto"]["objectives"])
    # 直接按目标值核对：base 支配 boss（质量更轻、成本更低、DFM 相同）
    assert obj["baseline_solid"]["mass_g"] < obj["stiffened_boss"]["mass_g"]
    assert obj["baseline_solid"]["cost_mid_cny"] < obj["stiffened_boss"]["cost_mid_cny"]
    assert obj["baseline_solid"]["dfm_warn_count"] == obj["stiffened_boss"]["dfm_warn_count"]
    # pocket 支配 boss（质量更轻、成本更低）
    assert obj["lightweight_pocket"]["mass_g"] < obj["stiffened_boss"]["mass_g"]
    assert obj["lightweight_pocket"]["cost_mid_cny"] < obj["stiffened_boss"]["cost_mid_cny"]
    # pocket vs base：质量更轻但成本更高 → 互不支配
    assert obj["lightweight_pocket"]["mass_g"] < obj["baseline_solid"]["mass_g"]
    assert obj["lightweight_pocket"]["cost_mid_cny"] > obj["baseline_solid"]["cost_mid_cny"]
    by = {v["variant_id"]: v for v in res["variants"]}
    assert by["baseline_solid"]["pareto"]["is_pareto_optimal"] is True
    assert by["lightweight_pocket"]["pareto"]["is_pareto_optimal"] is True
    assert by["stiffened_boss"]["pareto"]["is_pareto_optimal"] is False
    assert by["stiffened_boss"]["pareto"]["dominated_by"] == ["baseline_solid", "lightweight_pocket"]
    assert set(res["pareto"]["front"]) == {"baseline_solid", "lightweight_pocket"}
    assert any("互不支配" in t for t in res["pareto"]["tradeoff_summary"])


def test_plate_delta_vs_baseline_precision(plate_q1):
    res = plate_q1
    by = {v["variant_id"]: v for v in res["variants"]}
    base = by["baseline_solid"]["metrics"]
    for vid, v in by.items():
        d = v["delta_vs_baseline"]
        m = v["metrics"]
        exp_v = round((m["volume_mm3"] - base["volume_mm3"]) / base["volume_mm3"] * 100.0, 4)
        exp_m = round((m["mass_g"] - base["mass_g"]) / base["mass_g"] * 100.0, 4)
        exp_c = round((m["cost_mid_cny"] - base["cost_mid_cny"]) / base["cost_mid_cny"] * 100.0, 4)
        assert d["volume_delta_pct"] == exp_v
        assert d["mass_delta_pct"] == exp_m
        assert d["cost_mid_delta_pct"] == exp_c
        assert d["volume_delta_reason"] is None and d["mass_delta_reason"] is None
        if vid == "baseline_solid":
            assert d["is_baseline"] is True
            assert d["volume_delta_pct"] == 0.0 and d["mass_delta_pct"] == 0.0 and d["cost_mid_delta_pct"] == 0.0
        else:
            assert d["is_baseline"] is False
    assert by["lightweight_pocket"]["delta_vs_baseline"]["volume_delta_pct"] < -20.0
    assert by["lightweight_pocket"]["delta_vs_baseline"]["cost_mid_delta_pct"] > 0.0
    assert by["stiffened_boss"]["delta_vs_baseline"]["volume_delta_pct"] > 0.0
    assert res["delta_vs_baseline"]["baseline_variant_id"] == "baseline_solid"
    assert res["delta_vs_baseline"]["precision_percent_decimals"] == 4


def test_plate_ranking_and_explainable_recommendation(plate_q1):
    res = plate_q1
    scoring = res["scoring"]
    assert scoring["ranking_basis"] == "total_score"
    order = [r["variant_id"] for r in scoring["ranking"]]
    assert order == ["lightweight_pocket", "baseline_solid", "stiffened_boss"]
    scores = [r["score_used"] for r in scoring["ranking"]]
    assert scores == sorted(scores, reverse=True)
    assert scores[0] > scores[1] > scores[2]
    rec = scoring["recommendation"]
    assert rec["variant_id"] == "lightweight_pocket"
    assert rec["basis"] == "total_score" and rec["score"] == scores[0]
    assert rec["is_pareto_optimal"] is True
    assert "lightweight_pocket" in rec["summary"]
    assert "参考成本" in rec["summary"] and "非报价" in rec["summary"]
    assert "帕累托前沿" in rec["summary"]
    caveats = " ".join(rec["caveats"])
    assert "load_case" in caveats and "mating_parts" in caveats and "fea_stress" in caveats


def test_plate_dfm_summary_consistent(plate_q1):
    for v in plate_q1["variants"]:
        dfm = v["dfm"]
        m = v["metrics"]
        assert isinstance(dfm["warn_count"], int) and dfm["warn_count"] >= 0
        assert isinstance(dfm["critical_count"], int) and dfm["critical_count"] >= 0
        assert dfm["warn_count"] == len(_unique(dfm["key_rule_ids"]))
        assert dfm["critical_count"] <= len(dfm["key_rule_ids"])
        assert m["dfm_warn_count"] == dfm["warn_count"]
        assert m["dfm_critical_count"] == dfm["critical_count"]
        assert m["key_rule_ids"] == dfm["key_rule_ids"]
        assert dfm["process"] == "cnc_milling"
        # 知识库输入来自实测/声明指标（包围盒/壁厚/孔径等），缺失输入不凭空判 pass
        assert {"bbox_x_mm", "bbox_y_mm", "bbox_z_mm", "wall_thickness_mm", "hole_diameter_mm"} <= set(dfm["kb_input_metrics"])
        assert dfm["kb_considered"] == 8  # CNC 机加工可机检规则数
        # 安装板三方案均无 DFM 告警
        assert dfm["warn_count"] == 0 and dfm["critical_count"] == 0 and dfm["key_rule_ids"] == []


def _unique(xs):
    """Dedup preserving order."""
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def test_plate_markdown_table_export_and_json_serializable(plate_q1):
    res = plate_q1
    md = res["markdown"]
    assert md == render_compare_markdown(res)
    assert md.startswith("# 多方案深度对比：带孔安装板（mounting_plate）")
    assert "| 方案 | 状态 | 体积 mm³" in md
    assert "| --- | --- | ---:" in md
    for label in ("baseline_solid", "lightweight_pocket", "stiffened_boss"):
        assert label in md
    assert "7/13" in md
    assert "前沿" in md and "被支配" in md
    assert "公开经验参考估算" in md and "非实时商业报价" in md
    assert "analytical_estimate" in md
    assert "相对基线变化" in md and "+" in md and "%" in md
    assert res["disclaimers"]["cost"] == COST_DISCLAIMER
    assert res["disclaimers"]["stress"] == ANALYTICAL_DISCLAIMER
    # JSON 可序列化且无 NaN/Infinity（allow_nan=False 会拒绝 NaN）
    dumped = json.dumps(res, ensure_ascii=False, allow_nan=False)
    assert len(dumped) > 1000
    # 内部打分输入不泄露到结果
    assert all("scoring_inputs" not in v for v in res["variants"])


# --------------------------------------------------------------------------- #
# B. 组 2：l_bracket（plain vs gusset；lightweight / balanced 两套档案并排）
# --------------------------------------------------------------------------- #
def test_lbracket_two_weight_profiles_side_by_side(lb_profiles):
    out = lb_profiles
    assert out["ok"] is True and out["module"] == "variant_compare_deep_profiles"
    assert out["family"] == "l_bracket" and out["quantity"] == 1
    assert out["goals"] == ["lightweight", "balanced"]
    assert set(out["profiles"].keys()) == {"lightweight", "balanced"}
    for g in ("lightweight", "balanced"):
        p = out["profiles"][g]
        assert p["ok"] is True and p["goal"] == g
        assert p["variant_count"] == 2
        assert [v["variant_id"] for v in p["variants"]] == ["l_bracket_plain", "l_bracket_gusset"]
        assert p["scoring"]["goal"] == g
        assert p["scoring"]["ranking_basis"] == "total_score"
        assert p["scoring"]["weights_profile"]["mass_g"] == WEIGHT_PROFILES[g]["mass_g"]
    assert out["profiles_summary"]["lightweight"]["recommended_variant_id"] == "l_bracket_plain"
    assert out["profiles_summary"]["balanced"]["recommended_variant_id"] == "l_bracket_plain"
    # 两套档案并排在同一个 markdown 里
    assert "goal=lightweight" in out["markdown"] and "goal=balanced" in out["markdown"]


def test_lbracket_gusset_heavier_and_delta_accuracy(lb_profiles):
    p = lb_profiles["profiles"]["lightweight"]
    by = {v["variant_id"]: v for v in p["variants"]}
    plain, gusset = by["l_bracket_plain"]["metrics"], by["l_bracket_gusset"]["metrics"]
    assert _rel_err(plain["volume_mm3"], L_BRACKET_PLAIN_VOL) < 0.002
    assert _rel_err(gusset["volume_mm3"], L_BRACKET_GUSSET_VOL) < 0.002
    assert gusset["volume_mm3"] > plain["volume_mm3"]
    assert gusset["mass_g"] > plain["mass_g"]
    d_g = by["l_bracket_gusset"]["delta_vs_baseline"]
    assert d_g["is_baseline"] is False
    exp_vol = round((gusset["volume_mm3"] - plain["volume_mm3"]) / plain["volume_mm3"] * 100.0, 4)
    exp_mass = round((gusset["mass_g"] - plain["mass_g"]) / plain["mass_g"] * 100.0, 4)
    assert d_g["volume_delta_pct"] == exp_vol
    assert d_g["mass_delta_pct"] == exp_mass
    assert abs(d_g["mass_delta_pct"] - 2.90) < 0.05  # 真实加强筋使质量 +~2.9%
    # 带筋略省加工时间（去料少）→ 参考成本略低；两者均可用
    assert gusset["cost_status"] == "available" and plain["cost_status"] == "available"
    assert gusset["cost_mid_cny"] < plain["cost_mid_cny"]
    # 基线自身 0.0
    d_p = by["l_bracket_plain"]["delta_vs_baseline"]
    assert d_p["is_baseline"] is True and d_p["volume_delta_pct"] == 0.0 and d_p["mass_delta_pct"] == 0.0
    assert p["delta_vs_baseline"]["baseline_variant_id"] == "l_bracket_plain"


def test_lbracket_lightweight_honesty_note_explains_gusset_lower_score(lb_profiles):
    p = lb_profiles["profiles"]["lightweight"]
    by = {v["variant_id"]: v for v in p["variants"]}
    plain, gusset = by["l_bracket_plain"], by["l_bracket_gusset"]
    # 带筋在 lightweight 档案下总分低于无筋（仅因 mass_g 权重 0.55 + 更重）
    assert gusset["total_score"] < plain["total_score"]
    assert p["scoring"]["weights_profile"]["mass_g"] == 0.55
    gm = next(r for r in gusset["scoring"]["metric_scores"] if r["metric_id"] == "mass_g")
    pm = next(r for r in plain["scoring"]["metric_scores"] if r["metric_id"] == "mass_g")
    assert gm["score"] < pm["score"]
    # honesty_note 必须解释原因且明确「不代表带筋方案更差」+ 未做 FEA
    note = p["honesty_note"]
    assert "l_bracket_gusset" in note and "l_bracket_plain" in note
    assert "0.55" in note and "mass_g" in note
    assert "绝不代表带筋方案更差" in note or "不代表带筋方案更差" in note
    assert "FEA" in note
    assert "2.90" in note or "2.9" in note
    assert any("绝不代表带筋方案更差" in n for n in p["honesty_notes"])
    # 诚实说明同时提醒：成本为参考估算、fea/interference 未参与计分、不按 0 分
    assert "is_estimate=true" in note and "fea_stress" in note and "不计 0 分" in note


def test_lbracket_balanced_vs_lightweight_weights_and_scores_differ(lb_profiles):
    lw = lb_profiles["profiles"]["lightweight"]
    bal = lb_profiles["profiles"]["balanced"]
    assert WEIGHT_PROFILES["lightweight"]["mass_g"] == 0.55
    assert WEIGHT_PROFILES["balanced"]["mass_g"] == 0.20
    for vid in ("l_bracket_plain", "l_bracket_gusset"):
        v_lw = next(v for v in lw["variants"] if v["variant_id"] == vid)
        v_bal = next(v for v in bal["variants"] if v["variant_id"] == vid)
        eff_lw = next(r["weight_effective"] for r in v_lw["scoring"]["metric_scores"] if r["metric_id"] == "mass_g")
        eff_bal = next(r["weight_effective"] for r in v_bal["scoring"]["metric_scores"] if r["metric_id"] == "mass_g")
        assert eff_lw > eff_bal
        # 权重变了 → 同一实测几何的总分不同；但原始分项分数不变（口径一致）
        assert v_lw["total_score"] != v_bal["total_score"]
        for r_lw in v_lw["scoring"]["metric_scores"]:
            if r_lw["available"]:
                r_bal = next(r for r in v_bal["scoring"]["metric_scores"] if r["metric_id"] == r_lw["metric_id"])
                assert r_lw["score"] == r_bal["score"]
    # 两档案的排序/推荐都可复算
    for p in (lw, bal):
        for v in p["variants"]:
            avail = [r for r in v["scoring"]["metric_scores"] if r["available"]]
            recomputed = sum(float(r["score"]) * float(r["weight_effective"]) for r in avail)
            assert abs(v["total_score"] - round(recomputed, 2)) <= 0.01


def test_lbracket_dfm_warns_counted_with_rule_ids(lb_profiles):
    for g in ("lightweight", "balanced"):
        p = lb_profiles["profiles"][g]
        for v in p["variants"]:
            dfm = v["dfm"]
            # l_bracket 无圆角（warn）+ 两轴孔需两面装夹（warn）→ 2 条 warn，0 条 critical
            assert dfm["warn_count"] == 2
            assert dfm["critical_count"] == 0
            assert dfm["advisor_warn_items"] == ["cnc_internal_corner_fillet", "cnc_multi_setup"]
            assert set(dfm["key_rule_ids"]) == {"cnc_internal_corner_fillet", "cnc_multi_setup"}
            m = v["metrics"]
            assert m["dfm_warn_count"] == 2 and m["dfm_critical_count"] == 0
            # 与工程顾问真实报告一致（同一口径）
            assert v["advisor_summary"]["warnings"] == dfm["advisor_warn_items"]
            # cnc_internal_corner_fillet（warn→30 分）与 cnc_multi_setup（warn→轴数 2→50 分）已计分且非 0
            rows = {r["metric_id"]: r for r in v["scoring"]["metric_scores"]}
            assert rows["cnc_internal_corner_fillet"]["available"] is True
            assert rows["cnc_internal_corner_fillet"]["score"] == 30.0
            assert rows["cnc_multi_setup"]["available"] is True and rows["cnc_multi_setup"]["score"] == 50.0


def test_lbracket_pareto_tradeoff_mass_vs_cost(lb_profiles):
    p = lb_profiles["profiles"]["lightweight"]
    by = {v["variant_id"]: v for v in p["variants"]}
    plain, gusset = by["l_bracket_plain"], by["l_bracket_gusset"]
    assert plain["pareto"]["is_pareto_optimal"] is True
    assert gusset["pareto"]["is_pareto_optimal"] is True
    assert plain["pareto"]["dominated_by"] == [] and gusset["pareto"]["dominated_by"] == []
    assert set(p["pareto"]["front"]) == {"l_bracket_plain", "l_bracket_gusset"}
    # 权衡：plain 质量更轻；gusset 参考成本更低 → 互不支配
    assert plain["pareto"]["objective_values"]["mass_g"] < gusset["pareto"]["objective_values"]["mass_g"]
    assert gusset["pareto"]["objective_values"]["cost_mid_cny"] < plain["pareto"]["objective_values"]["cost_mid_cny"]
    ts = p["pareto"]["tradeoff_summary"]
    assert any("互不支配" in t and "mass_g" in t and "cost_mid_cny" in t for t in ts)


# --------------------------------------------------------------------------- #
# C. 可选指标真实联动：load_case / mating_parts / 关闭成本估算
# --------------------------------------------------------------------------- #
def test_extended_stress_analytical_estimate_honest_status_and_disclaimer(plate_extended):
    res = plate_extended
    assert res["ok"] is True and res["variant_count"] == 2
    # 一阶解析公式：M=F·L=100×80=8000 N·mm；Z=b·h²/6=20×8²/6；σ=M/Z=37.5 MPa
    exp_sigma = 8000.0 / (20.0 * 8.0**2 / 6.0)
    exp_delta = 100.0 * 80.0**3 / (3.0 * 68900.0 * (20.0 * 8.0**3 / 12.0))
    exp_sf = 276.0 / exp_sigma
    for v in res["variants"]:
        st = v["stress"]
        assert st["available"] is True and st["status"] == "analytical_estimate"
        assert st["is_estimate"] is True and st["solver"] == ANALYTICAL_SOLVER == "analytical_beam_theory"
        assert st["fea_executed"] is False and st["load_case_type"] == "cantilever_end_load"
        assert st["max_stress_mpa"] == pytest.approx(exp_sigma, rel=1e-4)
        assert st["max_deflection_mm"] == pytest.approx(exp_delta, rel=1e-4)
        assert st["safety_factor"] == pytest.approx(exp_sf, rel=1e-4)
        assert st["disclaimer"] == ANALYTICAL_DISCLAIMER
        assert "未执行 3D 有限元" in st["disclaimer"]
        assert "未执行 3D 有限元" in st["message"]
        m = v["metrics"]
        assert m["stress_status"] == "analytical_estimate"
        assert m["stress_max_mpa"] == st["max_stress_mpa"]
        rows = {r["metric_id"]: r for r in v["scoring"]["metric_scores"]}
        assert rows["fea_stress"]["available"] is True and rows["fea_stress"]["score"] == 100.0
        assert "非 3D 有限元" in rows["fea_stress"]["formula"]
        assert "fea_stress" in v["available_metrics"]
    # 各方案使用统一 load_case → 一阶解析值相同（与拓扑无关），诚实写明
    vals = {v["stress"]["max_stress_mpa"] for v in res["variants"]}
    assert len(vals) == 1
    assert "与方案拓扑无关" in res["variants"][0]["stress"]["note"]
    assert "一阶材料力学解析参考" in res["honesty_note"]


def test_extended_interference_real_pass_and_scoring(plate_extended):
    res = plate_extended
    for v in res["variants"]:
        it = v["interference"]
        assert it["available"] is True and it["status"] == "pass"
        assert it["interference_count"] == 0 and it["check_status"] == "ok"
        assert it["mating_part_count"] == 1 and it["direct_score"] == 100.0
        rows = {r["metric_id"]: r for r in v["scoring"]["metric_scores"]}
        assert rows["interference_check"]["available"] is True
        assert rows["interference_check"]["score"] == 100.0
        assert "interference_check" in v["available_metrics"]
        # 覆盖 9/13：6 个 CNC 基础项 + 成本 + 解析应力 + 干涉
        assert v["coverage_ratio"]["fraction"] == "9/13"
        assert v["coverage_ratio"]["available_weight"] == 1.00
        assert v["coverage_ratio"]["ratio"] == 0.704225
        # 未提供的 FDM 4 项仍诚实 unavailable（不适用工艺），不按 0 分
        unavail = {u["metric_id"]: u["reason"] for u in v["unavailable_metrics"]}
        assert set(unavail) == {"fdm_build_volume", "fdm_wall_thickness", "fdm_overhang_support", "fdm_small_holes"}
        assert all(r == "not_applicable_process_non_fdm" for r in unavail.values())
    assert res["partial_coverage_warning"]["present"] is False
    assert len(res["common_metric_keys"]) == 9
    assert res["common_weight"] == 1.00
    assert "真实 B-rep 装配干涉" in res["honesty_note"]


def test_extended_interference_overlap_warn_real(plate_overlap):
    res = plate_overlap
    assert res["ok"] is True and res["variant_count"] == 1
    v = res["variants"][0]
    it = v["interference"]
    assert it["available"] is True and it["status"] == "warn"
    assert it["interference_count"] >= 1
    assert it["max_penetration_mm"] is not None and it["max_penetration_mm"] > 0
    exp_direct = max(0.0, 100.0 - 25.0 * it["interference_count"])
    row = next(r for r in v["scoring"]["metric_scores"] if r["metric_id"] == "interference_check")
    assert row["available"] is True and row["score"] == round(exp_direct, 2)
    assert v["metrics"]["interference_status"] == "warn"
    assert v["metrics"]["interference_count"] == it["interference_count"]
    # 单方案（无 load_case）：6 个 CNC 基础项 + 成本 + 干涉 = 8/13
    assert res["partial_coverage_warning"]["present"] is False
    assert v["coverage_ratio"]["fraction"] == "8/13"
    assert v["coverage_ratio"]["available_weight"] == 0.85


def test_cost_disabled_is_honest_unavailable_not_zero(plate_no_cost):
    res = plate_no_cost
    assert res["ok"] is True and res["variant_count"] == 1
    v = res["variants"][0]
    c = v["cost"]
    assert c["available"] is False and c["status"] == "unavailable"
    assert c["reason"] == "cost_estimate_not_requested"
    assert c["cost_mid_cny"] is None and c["cost_range_cny"] is None
    assert c["is_estimate"] is True and c["is_price_quote"] is False and c["disclaimer"] == COST_DISCLAIMER
    m = v["metrics"]
    assert m["cost_status"] == "unavailable" and m["cost_mid_cny"] is None and m["cost_reason"] == "cost_estimate_not_requested"
    # 仅 6 个 CNC 基础项可用 → 6/13，权重 0.75/1.42
    assert v["coverage_ratio"]["fraction"] == "6/13"
    assert v["coverage_ratio"]["available_weight"] == 0.75
    assert abs(v["coverage_ratio"]["ratio"] - round(0.75 / 1.42, 6)) < 1e-12
    rows = {r["metric_id"]: r for r in v["scoring"]["metric_scores"]}
    for mid in ("cost_estimate", "fea_stress", "interference_check"):
        assert rows[mid]["available"] is False and rows[mid]["score"] is None
        assert rows[mid]["weight_effective"] == 0.0 and rows[mid]["weighted_points"] == 0.0
        assert rows[mid]["reason"]
    # 成本没被当 0 分：总分只按 6 个可用项归一化
    avail = [r for r in v["scoring"]["metric_scores"] if r["available"]]
    assert len(avail) == 6
    assert abs(sum(r["weight_effective"] for r in avail) - 1.0) < 1e-6
    recomputed = sum(float(r["score"]) * float(r["weight_effective"]) for r in avail)
    assert abs(v["total_score"] - round(recomputed, 2)) <= 0.01
    assert "未生成成本参考估算" in res["honesty_note"] and "不计 0 分" in res["honesty_note"]


# --------------------------------------------------------------------------- #
# D. 纯函数：部分覆盖公平分 / unavailable 不计 0 / 帕累托 / 硬校验
# --------------------------------------------------------------------------- #
def test_partial_coverage_common_metric_keys_and_fair_common_score():
    common_scores = {
        "geometry_validity": 90.0, "mass_g": 90.0, "cnc_envelope": 90.0,
        "cnc_deep_hole_ratio": 90.0, "cnc_internal_corner_fillet": 90.0,
    }
    fdm_unavail = {m: "not_applicable_process_non_fdm" for m in BASE_ADVISOR_METRIC_IDS if m.startswith("fdm_")}
    a = _stub(
        "A", base_scores={**common_scores, "cnc_multi_setup": 60.0},
        base_unavailable=fdm_unavail, cost_mid=20.0, volume_mm3=1000.0, mass_g=2.7,
    )
    b = _stub(
        "B", base_scores=common_scores,
        base_unavailable={**fdm_unavail, "cnc_multi_setup": "scoring_input_missing"},
        cost_mid=30.0, volume_mm3=1100.0, mass_g=2.9,
    )
    res = score_and_compare([a, b], goal="balanced", family="mounting_plate")
    # 可用集合不一致 → 警告 + 差异指标 = cnc_multi_setup
    pw = res["partial_coverage_warning"]
    assert pw["present"] is True
    assert pw["differing_metric_keys"] == ["cnc_multi_setup"]
    assert "cnc_multi_setup" not in res["common_metric_keys"]
    assert res["common_metric_keys"] == [
        "geometry_validity", "mass_g", "cnc_envelope", "cnc_deep_hole_ratio",
        "cnc_internal_corner_fillet", "cost_estimate",
    ]
    assert res["common_weight"] == 0.72
    assert "部分覆盖警告" in pw["message"] and "不按 0 分" in pw["message"]
    # 排名改用 common_score（公平口径）
    assert res["scoring"]["ranking_basis"] == "common_score"
    by = {v["variant_id"]: v for v in res["variants"]}
    # A 含 cnc_multi_setup（60 分）被拉低 total_score；但共同覆盖分只按共同指标 → A 更高
    assert by["A"]["total_score"] < by["B"]["total_score"]
    assert by["A"]["common_score"] > by["B"]["common_score"]
    assert res["scoring"]["ranking"][0]["variant_id"] == "A"
    # 手工复算 total_score 与 common_score
    prof = WEIGHT_PROFILES["balanced"]
    # A: 可用权重 geometry .13+mass .20+cnv_env .13+deep .11+fillet .10+multi .08+cost .05 = .80
    exp_a_total = round(
        (0.13 * 90 + 0.20 * 90 + 0.13 * 90 + 0.11 * 90 + 0.10 * 90 + 0.08 * 60 + 0.05 * 100) / 0.80, 2
    )
    # B: cnc_multi_setup 缺失 → 不进分母（不按 0 分）；可用权重 .72
    exp_b_total = round((0.67 * 90 + 0.05 * round(100 * 20 / 30, 2)) / 0.72, 2)
    exp_a_common = round((0.67 * 90 + 0.05 * 100) / 0.72, 2)
    exp_b_common = exp_b_total
    assert by["A"]["total_score"] == pytest.approx(exp_a_total, abs=0.02)
    assert by["B"]["total_score"] == pytest.approx(exp_b_total, abs=0.02)
    assert by["A"]["common_score"] == pytest.approx(exp_a_common, abs=0.02)
    assert by["B"]["common_score"] == pytest.approx(exp_b_common, abs=0.02)
    # B 缺指标绝不计 0：若按 0 分计入分母（.80），总分会被拉低很多
    naive_b_zero_fill = (0.67 * 90 + 0.05 * round(100 * 20 / 30, 2)) / 0.80
    assert by["B"]["total_score"] > naive_b_zero_fill + 5.0
    # B 的 unavailable 列表含原因
    unavail_b = {u["metric_id"]: u["reason"] for u in by["B"]["unavailable_metrics"]}
    assert unavail_b["cnc_multi_setup"] == "scoring_input_missing"
    # B 的 cnc_multi_setup 分项行标为不可用、不计分
    b_multi = next(r for r in by["B"]["scoring"]["metric_scores"] if r["metric_id"] == "cnc_multi_setup")
    assert b_multi["available"] is False and b_multi["score"] is None
    assert b_multi["in_common_metric_set"] is False and b_multi["weight_effective_common"] == 0.0
    # 每项 common effective weight 之和 = 1
    assert by["A"]["scoring"]["common_effective_weight_sum"] == 1.0
    assert by["B"]["scoring"]["common_effective_weight_sum"] == 1.0
    # markdown 里醒目警告 + 共同分
    md = res["markdown"]
    assert "⚠️ 部分覆盖警告" in md
    assert "共同可用指标" in md
    assert "common_score" in md


def test_partial_coverage_warning_absent_when_availability_equal():
    a = _stub("A", cost_mid=20.0)
    b = _stub("B", cost_mid=30.0, volume_mm3=1200.0, mass_g=3.2)
    res = score_and_compare([a, b], goal="balanced")
    pw = res["partial_coverage_warning"]
    assert pw["present"] is False and pw["message"] is None
    assert pw["differing_metric_keys"] == []
    # 两个 stub 的可用集相同：10 个基础项 + cost = 11 项（fea/interference 都未提供）
    assert len(res["common_metric_keys"]) == 11
    assert res["common_weight"] == pytest.approx(1.22, abs=1e-9)
    assert res["scoring"]["total_weight_configured"] == 1.42
    for v in res["variants"]:
        assert v["common_score"] == v["total_score"]
    assert res["scoring"]["ranking_basis"] == "total_score"


def test_unavailable_never_counted_as_zero_in_total_score():
    unavail = {m: "not_applicable_process_non_fdm" for m in BASE_ADVISOR_METRIC_IDS if m.startswith("fdm_")}
    unavail["fea_stress"] = "no_load_case_provided"
    s = _stub("S", base_scores={m: 100.0 for m in BASE_ADVISOR_METRIC_IDS}, base_unavailable=unavail,
              cost_mid=10.0, stress_mpa=None)
    res = score_and_compare([s], goal="balanced")
    v = res["variants"][0]
    # 可用：6 个 CNC/几何基础项（满分 100）+ 成本（100）→ 总分必须 100，绝不是被拉低的值
    assert v["total_score"] == 100.0
    assert v["coverage_ratio"]["fraction"] == "7/13"
    naive = sum(float(r["score"] if r["score"] is not None else 0.0) * float(r["weight_configured"])
                for r in v["scoring"]["metric_scores"])
    assert naive == pytest.approx(80.0, abs=0.01)  # 可用权重和 0.80 × 100 分
    assert v["total_score"] >= naive + 20.0 - 1e-9  # 归一化后满分 100，绝不被 unavailable 拉低
    for r in v["scoring"]["metric_scores"]:
        if not r["available"]:
            assert r["score"] is None and r["weighted_points"] == 0.0 and r["weight_effective"] == 0.0


def test_pareto_front_pure_math_including_duplicates_and_missing():
    values = {
        "A": {"mass_g": 1.0, "cost_mid_cny": 10.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "B": {"mass_g": 2.0, "cost_mid_cny": 5.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "C": {"mass_g": 3.0, "cost_mid_cny": 20.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "D": {"mass_g": 2.0, "cost_mid_cny": 5.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "E": {"mass_g": 0.5, "cost_mid_cny": 100.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "F": {"mass_g": 1.0, "cost_mid_cny": 10.0, "dfm_warn_count": 1, "dfm_critical_count": 0},
        "G": {"mass_g": None, "cost_mid_cny": None, "dfm_warn_count": None, "dfm_critical_count": None},
    }
    out = pareto_front(values, PARETO_OBJECTIVES)
    r = out["results"]
    # 非支配：A、B、D（与 B 完全相同 → 无严格更优，互不支配）、E（质量最轻）
    assert out["front"] == ["A", "B", "D", "E"]
    assert r["A"]["is_pareto_optimal"] is True and r["A"]["dominated_by"] == []
    assert r["B"]["is_pareto_optimal"] is True and r["B"]["dominated_by"] == []
    assert r["D"]["is_pareto_optimal"] is True and r["D"]["dominated_by"] == []
    assert r["E"]["is_pareto_optimal"] is True and r["E"]["dominated_by"] == []
    # C 被 A、B、D 支配；F 被 A 支配（warn 1 > 0，其余相同）
    assert r["C"]["is_pareto_optimal"] is False and r["C"]["dominated_by"] == ["A", "B", "D"]
    assert r["F"]["is_pareto_optimal"] is False and r["F"]["dominated_by"] == ["A"]
    # 全缺值：不评估、不进前沿
    assert r["G"]["evaluated"] is False and r["G"]["is_pareto_optimal"] is None and r["G"]["dominated_by"] == []
    assert "G" not in out["front"]
    # 单方案：自己是前沿
    single = pareto_front({"solo": values["A"]}, PARETO_OBJECTIVES)
    assert single["front"] == ["solo"] and single["results"]["solo"]["is_pareto_optimal"] is True


def test_pareto_dominance_with_missing_values_is_conservative():
    # Y 有 X 缺的成本值：在共同目标（mass 1<=2）上严格更优 → Y 支配 X
    vals1 = {
        "X": {"mass_g": 2.0, "cost_mid_cny": None, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "Y": {"mass_g": 1.0, "cost_mid_cny": 1.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
    }
    r1 = pareto_front(vals1, PARETO_OBJECTIVES)["results"]
    assert r1["X"]["is_pareto_optimal"] is False and r1["X"]["dominated_by"] == ["Y"]
    assert r1["Y"]["is_pareto_optimal"] is True
    # M 有成本值但 N 缺：N 只有在共享目标上更优不能宣称支配（因为 M 有的信息 N 没有）
    vals2 = {
        "M": {"mass_g": 2.0, "cost_mid_cny": 1.0, "dfm_warn_count": 0, "dfm_critical_count": 0},
        "N": {"mass_g": 1.0, "cost_mid_cny": None, "dfm_warn_count": 0, "dfm_critical_count": 0},
    }
    r2 = pareto_front(vals2, PARETO_OBJECTIVES)["results"]
    assert r2["M"]["dominated_by"] == [] and r2["M"]["is_pareto_optimal"] is True
    assert r2["N"]["dominated_by"] == [] and r2["N"]["is_pareto_optimal"] is True


def test_quantity_mismatch_between_variants_rejected():
    a = _stub("A", quantity=1)
    b = _stub("B", quantity=20)
    with pytest.raises(VariantError) as ei:
        score_and_compare([a, b], goal="balanced")
    assert ei.value.code == "QUANTITY_MISMATCH" and ei.value.status_code == 422
    # 成本分块与对比 quantity 不一致 → 同样拒收
    bad = _stub("C", quantity=1, cost_block_quantity=20)
    with pytest.raises(VariantError) as ei2:
        score_and_compare([_stub("D", quantity=1), bad], goal="balanced")
    assert ei2.value.code == "QUANTITY_MISMATCH"
    # 非法 quantity 值
    for q in (0, -1, 1.5, True, "5"):
        with pytest.raises(VariantError) as ei3:
            score_and_compare([_stub("Q", quantity=q)], goal="balanced")
        assert ei3.value.code == "INVALID_QUANTITY"


def test_mixed_process_rejected():
    a = _stub("A", process="cnc_milling")
    b = _stub("B", process="fdm_3d_print",
              base_unavailable={m: "not_applicable_process_non_cnc" for m in BASE_ADVISOR_METRIC_IDS if m.startswith("cnc_")})
    with pytest.raises(VariantError) as ei:
        score_and_compare([a, b], goal="balanced")
    assert ei.value.code == "MIXED_PROCESS_NOT_COMPARABLE" and ei.value.status_code == 422


def test_unit_mismatch_and_missing_units_rejected():
    a = _stub("A", units_override={"volume_mm3": "cm^3"})
    with pytest.raises(VariantError) as ei:
        score_and_compare([a, _stub("B")], goal="balanced")
    assert ei.value.code == "UNIT_MISMATCH" and ei.value.status_code == 422
    assert ei.value.extra.get("metric") == "volume_mm3"
    no_units = _stub("C")
    del no_units["units"]
    with pytest.raises(VariantError) as ei2:
        score_and_compare([no_units], goal="balanced")
    assert ei2.value.code == "UNIT_MISMATCH"
    bad_bbox = _stub("D")
    bad_bbox["metrics"]["bbox_mm"] = [1.0, 2.0]
    with pytest.raises(VariantError) as ei3:
        score_and_compare([bad_bbox], goal="balanced")
    assert ei3.value.code == "INVALID_METRIC_VALUE"


def test_invalid_goal_baseline_duplicates_and_empty_records():
    with pytest.raises(VariantError) as ei:
        score_and_compare([_stub("A")], goal="nope")
    assert ei.value.code == "UNKNOWN_GOAL"
    with pytest.raises(VariantError) as ei2:
        score_and_compare([_stub("A")], goal="balanced", baseline_variant_id="missing")
    assert ei2.value.code == "UNKNOWN_BASELINE"
    with pytest.raises(VariantError) as ei3:
        score_and_compare([_stub("A"), _stub("A")], goal="balanced")
    assert ei3.value.code == "DUPLICATE_VARIANT_IDS"
    with pytest.raises(VariantError) as ei4:
        score_and_compare([], goal="balanced")
    assert ei4.value.code == "INVALID_RECORDS"


def test_compare_deep_invalid_arguments_fail_fast_without_building(deep_mgr):
    cases = [
        ({"quantity": 0}, "INVALID_QUANTITY"),
        ({"quantity": -3}, "INVALID_QUANTITY"),
        ({"quantity": 1.5}, "INVALID_QUANTITY"),
        ({"quantity": True}, "INVALID_QUANTITY"),
        ({"family": "nope"}, "UNKNOWN_FAMILY"),
        ({"goal": "nope"}, "UNKNOWN_GOAL"),
        ({"material_id": "nope"}, "UNKNOWN_MATERIAL"),
        ({"process": "nope"}, "INVALID_PROCESS"),
        ({"variants": ["nope"]}, "UNKNOWN_VARIANT"),
        ({"variants": []}, "INVALID_VARIANTS"),
        ({"variants": ["baseline_solid", "baseline_solid"]}, "INVALID_VARIANTS"),
        ({"params": {"nonsense": 1}}, "UNKNOWN_PARAMETER"),
        ({"params": {"thickness": "ten"}}, "INVALID_PARAMETER_VALUE"),
        ({"load_case": {}}, "INVALID_LOAD_CASE"),
        ({"load_case": {"type": "bogus", "load_n": 1, "length_mm": 1}}, "INVALID_LOAD_CASE"),
        ({"load_case": "not-an-object"}, "INVALID_LOAD_CASE"),
        ({"mating_parts": "not-a-list"}, "INVALID_MATING_PART"),
        ({"mating_parts": [123]}, "INVALID_MATING_PART"),
    ]
    for kwargs, code in cases:
        with pytest.raises(VariantError) as ei:
            deep_mgr.compare_deep(family=kwargs.pop("family", "mounting_plate"), **kwargs)
        assert ei.value.code == code, (kwargs, ei.value.code)
        assert ei.value.status_code == 422
    for goals, code in (([], "INVALID_GOALS"), (["nope"], "UNKNOWN_GOAL"), (["balanced", "balanced"], "INVALID_GOALS")):
        with pytest.raises(VariantError) as ei:
            deep_mgr.compare_deep_profiles(family="mounting_plate", goals=goals)
        assert ei.value.code == code


def test_real_partial_coverage_via_failed_variant_is_honest(plate_partial_failed):
    res = plate_partial_failed
    assert res["ok"] is False
    assert res["failed_variants"] == ["lightweight_pocket"]
    by = {v["variant_id"]: v for v in res["variants"]}
    failed = by["lightweight_pocket"]
    assert failed["status"] == "failed"
    assert failed["build_error"]["code"] == "PARAM_VALIDATION_FAILED"
    assert failed["metrics"]["volume_mm3"] is None and failed["metrics"]["mass_g"] is None
    assert failed["coverage_ratio"]["fraction"] == "0/13"
    assert failed["total_score"] is None and failed["common_score"] is None
    assert failed["pareto"]["is_pareto_optimal"] is None and failed["pareto"]["evaluated"] is False
    assert all(u["reason"] == "variant_build_failed" for u in failed["unavailable_metrics"])
    # 失败方案所有指标 unavailable：不影响其他方案的归一化打分（不按 0 分乱拉低）
    base = by["baseline_solid"]
    assert base["status"] == "passed" and base["coverage_ratio"]["fraction"] == "7/13"
    assert base["total_score"] is not None
    # 跨方案覆盖不一致 → 醒目警告；共同可用指标为空 → 无法公平比较，退回 total_score 且明确 caveat
    pw = res["partial_coverage_warning"]
    assert pw["present"] is True
    assert "lightweight_pocket" in pw["message"]
    assert res["common_metric_keys"] == []
    assert res["common_weight"] == 0.0
    assert base["common_score"] is None
    assert res["scoring"]["ranking_basis"] == "total_score"
    assert "部分覆盖" in res["scoring"]["recommendation"]["caveats"][0]
    # 失败方案不评估帕累托，绝不声称它被支配
    assert failed["pareto"]["dominated_by"] == []
    assert "failed" in res["markdown"]
    assert "⚠️ 部分覆盖警告" in res["markdown"]
    # 结果仍可 JSON 序列化
    json.dumps(res, ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------------- #
# E. HTTP API：POST /api/v2/variants/compare-matrix + 旧端点向后兼容
# --------------------------------------------------------------------------- #
def test_api_compare_matrix_contract_and_backward_compatibility(tmp_path, sandbox_config):
    from fastapi.testclient import TestClient

    from ais.server import create_app

    app = create_app(data_dir=tmp_path / "data", sandbox_config=sandbox_config)
    c = TestClient(app)

    # OpenAPI 同时保留旧 /compare 与新 /compare-matrix
    spec = c.get("/api/openapi.json").json()
    assert "/api/v2/variants/compare" in spec["paths"]
    assert "/api/v2/variants/compare-matrix" in spec["paths"]
    r = c.get("/api/v2/variants/families")
    assert r.status_code == 200 and r.json()["count"] == 2

    # 新端点：多权重档案并排（l_bracket，q=1）
    r = c.post(
        "/api/v2/variants/compare-matrix",
        json={
            "family": "l_bracket",
            "goals": ["lightweight", "balanced"],
            "material_id": "aluminum_6061_t6",
            "process": "cnc_milling",
            "quantity": 1,
        },
    )
    assert r.status_code == 200, r.text[:400]
    j = r.json()
    assert j["ok"] is True and j["module"] == "variant_compare_deep_profiles"
    assert j["quantity"] == 1 and set(j["profiles"]) == {"lightweight", "balanced"}
    p = j["profiles"]["lightweight"]
    assert p["ok"] is True and p["variant_count"] == 2 and p["goal"] == "lightweight"
    assert p["coverage"]["common_metric_keys"] == p["common_metric_keys"]
    assert p["partial_coverage_warning"]["present"] is False
    assert p["disclaimers"]["cost"] == COST_DISCLAIMER
    assert p["scoring"]["ranking_basis"] == "total_score"
    for v in p["variants"]:
        assert v["status"] == "passed" and v["quantity"] == 1
        assert v["cost"]["is_estimate"] is True and v["cost"]["is_price_quote"] is False
        assert v["coverage_ratio"]["fraction"] == "7/13"
        assert v["pareto"]["is_pareto_optimal"] is True
    assert "goal=lightweight" in j["markdown"] and "goal=balanced" in j["markdown"]

    # 新端点：单 goal 且关闭成本估算（单方案，快速）→ 6/13 诚实 unavailable
    r = c.post(
        "/api/v2/variants/compare-matrix",
        json={
            "family": "mounting_plate",
            "goal": "balanced",
            "variants": ["baseline_solid"],
            "material_id": "aluminum_6061_t6",
            "process": "cnc_milling",
            "include_cost_estimate": False,
        },
    )
    assert r.status_code == 200
    s = r.json()
    assert s["ok"] is True and s["module"] == "variant_compare_deep"
    sv = s["variants"][0]
    assert sv["cost"]["available"] is False and sv["cost"]["reason"] == "cost_estimate_not_requested"
    assert sv["coverage_ratio"]["fraction"] == "6/13"

    # 参数错误统一结构化 422/400，不 500
    err_cases = [
        ({"family": "l_bracket", "quantity": 0}, 422, "INVALID_QUANTITY"),
        ({"family": "nope"}, 422, "UNKNOWN_FAMILY"),
        ({"family": "l_bracket", "goal": "nope"}, 422, "UNKNOWN_GOAL"),
        ({"family": "l_bracket", "variants": ["nope"]}, 422, "UNKNOWN_VARIANT"),
        ({"family": "l_bracket", "goals": []}, 422, "INVALID_GOALS"),
        ({"family": "l_bracket", "goals": ["nope"]}, 422, "UNKNOWN_GOAL"),
        ({"family": "l_bracket", "load_case": {"type": "bogus"}}, 422, "INVALID_LOAD_CASE"),
        ({"family": "l_bracket", "params": {"nonsense": 1}}, 422, "UNKNOWN_PARAMETER"),
        ({"family": "l_bracket", "material_id": "nope"}, 422, "UNKNOWN_MATERIAL"),
        ({"family": "l_bracket", "process": "nope"}, 422, "INVALID_PROCESS"),
        ({"family": "l_bracket", "mating_parts": [{"part_id": "B", "step_path": "relative.step"}]}, 400, "INVALID_PATH"),
    ]
    for body, status, code in err_cases:
        rr = c.post("/api/v2/variants/compare-matrix", json=body)
        assert rr.status_code == status, (body, rr.status_code, rr.text[:300])
        assert rr.json()["ok"] is False and rr.json()["error"]["code"] == code, (body, rr.json())

    # 新端点失败诚实 422：校验失败方案 → VARIANT_BUILD_FAILED，不追造结果
    r_fail = c.post(
        "/api/v2/variants/compare-matrix",
        json={"family": "mounting_plate", "variants": ["baseline_solid"], "params": {"thickness": -1}},
    )
    assert r_fail.status_code == 422
    jf = r_fail.json()
    assert jf["ok"] is False and jf["error"]["code"] == "VARIANT_BUILD_FAILED"
    assert jf["failed_variants"] == ["baseline_solid"]

    # 旧端点契约不动：/compare 仍返回 module=multi_variant_compare 且结构不变
    r = c.post(
        "/api/v2/variants/compare",
        json={"family": "l_bracket", "goal": "lightweight", "include_advisor_report": False},
    )
    assert r.status_code == 200
    old = r.json()
    assert old["ok"] is True and old["module"] == "multi_variant_compare"
    assert old["variant_count"] == 2 and len(old["comparison_table"]) == 2
    assert "scoring" in old["variants"][0] and "distinctness" in old
    r_bad = c.post("/api/v2/variants/compare", json={"family": "nope"})
    assert r_bad.status_code == 422 and r_bad.json()["error"]["code"] == "UNKNOWN_FAMILY"


# --------------------------------------------------------------------------- #
# F. 文件卫生：新/改代码不含本机绝对路径或密钥
# --------------------------------------------------------------------------- #
def test_new_and_modified_files_have_no_local_paths_or_secrets():
    forbidden = ["/workspace/", ".scratch", "/Users/", "C:\\\\", "API_KEY", "Bearer "]
    for rel in ("ais/engineering/variant_compare_deep.py", "ais/api_variants.py", "ais/engineering/variant_workspace.py"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        for tok in forbidden:
            assert tok not in text, f"{rel} contains forbidden token {tok!r}"
