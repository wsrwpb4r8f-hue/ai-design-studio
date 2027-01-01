"""Phase 2 收口：多方案结构对比 + 工程顾问透明打分 + 参数版本回退 —— 真单测。

覆盖神里绫华 #445 三条硬验收要求（全部真实 build123d 沙箱建模，非 mock）：

  1. 2–3 套**结构上真不同**的方案：
       - mounting_plate：A 基准实心型 / B 轻量化减重槽型 / C 加强凸台型
       - l_bracket：无加强筋 / 带三角形加强筋（gusset）
     每套真走 build123d 沙箱导出 part.step + part.stl，B-rep/trimesh 实测体积/表面积/
     包围盒/质心/孔/凸台，验证体积、表面积与拓扑特征真不同（不是同一模型改孔径）。
  2. 透明打分表：直接复用 advisor.analyze() 的真实报告；逐项摊开权重/公式/依据；
     按 goal（balanced/lightweight/cnc_friendly/print_friendly）切权重；
     status == "unavailable" 的项（fea_stress/interference_check/cost_estimate 等）
     绝不按 0 分计入：从分母排除、归一化剩余有效权重，并单列
     excluded_unavailable_items[] 与 coverage_ratio。
  3. 参数版本栈：自然语言/结构化改参（成功出 v2；坏改参/解析失败/沙箱报错保留失败
     记录且不丢旧模型文件；rollback() 一键恢复到 v1 的测量与 STEP/STL）。
  4. HTTP API 全契约：/api/v2/variants/compare、/{id}/edit、/{id}/rollback、GET /{id}。
"""

from __future__ import annotations

import copy
import math
import re

import pytest
from fastapi.testclient import TestClient

from ais.engineering import analyze
from ais.engineering.variant_workspace import VariantError, VariantManager
from ais.engineering.variants import (
    GOAL_IDS,
    SCORING_RUBRIC,
    WEIGHT_PROFILES,
    ParamEditError,
    make_part_spec,
    parse_param_edit,
    score_advisor_report,
)
from ais.engines.base import BuildResult
from ais.server import create_app

SNAPSHOT_REQUIRED_KEYS = {
    "version_id",
    "timestamp",
    "parent_version_id",
    "params",
    "edit_summary",
    "status",
    "measurement",
    "step_path",
    "stl_path",
    "advisor_report",
    "build_error",
}

# ---------------------------------------------------------------------------
# 解析式体积（mm³）
# ---------------------------------------------------------------------------
PLATE_L, PLATE_W, PLATE_T = 100.0, 60.0, 8.0
PLATE_BASE_VOL = (
    PLATE_L * PLATE_W * PLATE_T
    - 4 * math.pi * (6 / 2) ** 2 * PLATE_T
    - (4 - math.pi) * 5**2 * PLATE_T
)
# 减重槽：pw=100-2*(10+3+6)=62, ph=60-2*(10+3+6)=22, 圆角 r=4
PLATE_POCKET_VOL = PLATE_BASE_VOL - (62 * 22 - (4 - math.pi) * 4**2) * PLATE_T
# 4 个 Ø14 凸台围绕 Ø6 孔，高 3 mm：环形面积 π/4*(14²−6²)
PLATE_BOSS_VOL = PLATE_BASE_VOL + 4 * (math.pi / 4) * (14**2 - 6**2) * 3.0

# L 支架：底板 80×50×8 ∪ 立板 80×8×60（重叠 80×8×8）− 4×Ø5×深 8 孔
L_BRACKET_PLAIN_VOL = (80 * 50 * 8 + 80 * 8 * 60 - 80 * 8 * 8) - 4 * math.pi * (5 / 2) ** 2 * 8
L_BRACKET_GUSSET_VOL = L_BRACKET_PLAIN_VOL + 0.5 * 25 * 25 * 6  # 直角三角形 × 厚 6


def _rel_err(actual: float, expected: float) -> float:
    return abs(float(actual) - float(expected)) / abs(float(expected))


# ---------------------------------------------------------------------------
# Fixtures：真实沙箱对比（模块级只建一次）
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def variant_manager(tmp_path_factory, sandbox_config):
    root = tmp_path_factory.mktemp("variants-root")
    return VariantManager(root, sandbox_config=sandbox_config)


@pytest.fixture(scope="module")
def plate_compare(variant_manager):
    return variant_manager.compare(family="mounting_plate", goal="balanced")


@pytest.fixture(scope="module")
def l_bracket_compare(variant_manager):
    return variant_manager.compare(family="l_bracket", goal="lightweight")


@pytest.fixture()
def edit_ws(tmp_path, sandbox_config):
    mgr = VariantManager(tmp_path / "variants", sandbox_config=sandbox_config)
    ws = mgr.start_workspace(family="mounting_plate", variant_id="baseline_solid", goal="balanced")
    return mgr, ws


class _FailingAdapter:
    """Deterministic stand-in for a crashing sandbox child (build failure path)."""

    def build(self, script, params, workdir):
        return BuildResult(
            ok=False,
            error_code="EXEC_CRASH",
            message="simulated sandbox crash for failure-path test",
            traceback_excerpt="simulated traceback",
            duration_s=0.01,
        )

    def measure(self, step_path):  # pragma: no cover - must not be reached
        raise AssertionError("measure must not be called after failed build")


# ---------------------------------------------------------------------------
# 1) mounting_plate 3 套结构不同方案（真实建模 + 实测）
# ---------------------------------------------------------------------------
def test_mounting_plate_compare_three_structurally_distinct_variants(plate_compare):
    res = plate_compare
    assert res["ok"] is True
    assert res["module"] == "multi_variant_compare"
    assert res["family"] == "mounting_plate"
    assert res["variant_count"] == 3
    ids = [v["variant_id"] for v in res["variants"]]
    assert ids == ["baseline_solid", "lightweight_pocket", "stiffened_boss"]

    by_id = {v["variant_id"]: v for v in res["variants"]}
    for v in res["variants"]:
        assert v["status"] == "passed", v.get("build_error")
        assert v["build_error"] is None
        step, stl = v["artifacts"]["step_path"], v["artifacts"]["stl_path"]
        assert step and step.endswith("part.step")
        assert stl and stl.endswith("part.stl")
        from pathlib import Path

        assert Path(step).is_file() and Path(step).stat().st_size > 1000
        assert Path(stl).is_file() and Path(stl).stat().st_size > 1000
        m = v["measurement"]
        assert m["shape_valid"] is True and m["shells_manifold"] is True and m["solid_count"] == 1
        rep = v["advisor_report"]
        assert rep["geometry"]["source"] == "step+stl"
        assert rep["geometry"]["watertight"] is True
        # STEP vs STL 体积一致性（真实几何实测，非手填）
        assert rep["geometry"]["consistency"]["step_vs_stl_volume_rel_diff"] < 0.01
        assert v["measurement_summary"]["watertight"] is True

    base, pocket, boss = by_id["baseline_solid"], by_id["lightweight_pocket"], by_id["stiffened_boss"]
    v_base = base["measurement_summary"]["volume_mm3"]
    v_pocket = pocket["measurement_summary"]["volume_mm3"]
    v_boss = boss["measurement_summary"]["volume_mm3"]

    # 严格排序：lightweight < baseline < stiffened
    assert v_pocket < v_base < v_boss
    assert _rel_err(v_base, PLATE_BASE_VOL) < 0.002
    assert _rel_err(v_pocket, PLATE_POCKET_VOL) < 0.002
    assert _rel_err(v_boss, PLATE_BOSS_VOL) < 0.002
    # 体积真的明显不同（>1%）
    assert (v_base - v_pocket) / v_base > 0.20
    assert (v_boss - v_base) / v_base > 0.03

    # 表面积也不同
    areas = [v["measurement_summary"]["surface_area_mm2"] for v in res["variants"]]
    assert len({round(a, 2) for a in areas}) == 3
    assert pocket["measurement_summary"]["surface_area_mm2"] != base["measurement_summary"]["surface_area_mm2"]

    # 拓扑特征真不同：boss 有 4 个真实凸台、bbox Z=11；基准/减重槽无凸台、Z=8
    assert base["measurement_summary"]["boss_count"] == 0
    assert pocket["measurement_summary"]["boss_count"] == 0
    assert boss["measurement_summary"]["boss_count"] == 4
    assert len(boss["measurement"]["bosses"]) == 4
    assert all(abs(float(b["diameter"]) - 14.0) < 1e-3 for b in boss["measurement"]["bosses"])
    assert all(h["diameter"] and abs(float(h["diameter"]) - 6.0) < 1e-3 for v in res["variants"] for h in v["measurement"]["holes"])
    assert all(v["measurement_summary"]["hole_count"] == 4 for v in res["variants"])
    assert abs(base["measurement_summary"]["bbox_size_mm"][2] - 8.0) < 1e-3
    assert abs(pocket["measurement_summary"]["bbox_size_mm"][2] - 8.0) < 1e-3
    assert abs(boss["measurement_summary"]["bbox_size_mm"][2] - 11.0) < 1e-3
    # 质心均为真实测量（对称件质心在 XY 中心，Z 有真实值）
    for v in res["variants"]:
        com = v["measurement_summary"]["center_of_mass_mm"]
        assert com is not None and len(com) == 3 and all(math.isfinite(x) for x in com)
        assert abs(com[0]) < 1e-3 and abs(com[1]) < 1e-3
    assert abs(base["measurement_summary"]["center_of_mass_mm"][2] - 4.0) < 0.2
    # 减重槽：质心 Z 仍 ~4；加强凸台：多出的质量在顶部 → 质心 Z 略升
    assert boss["measurement_summary"]["center_of_mass_mm"][2] > base["measurement_summary"]["center_of_mass_mm"][2]

    # 质量由真实体积 × 铝密度 2.70 g/cm³ 得出，随体积排序
    masses = [base["measurement_summary"]["mass_g_typical"], pocket["measurement_summary"]["mass_g_typical"], boss["measurement_summary"]["mass_g_typical"]]
    assert masses[1] < masses[0] < masses[2]
    assert abs(masses[0] - v_base / 1000.0 * 2.70) < 0.01

    # 对比表与 distinctness
    assert len(res["comparison_table"]) == 3
    assert [r["variant_id"] for r in res["comparison_table"]] == ids
    for row in res["comparison_table"]:
        assert row["status"] == "passed"
        assert row["excluded_unavailable_item_ids"] == ["fea_stress", "interference_check", "cost_estimate"]
        assert row["total_score"] is not None
    assert res["distinctness"]["all_volumes_distinct_gt_1pct"] is True
    assert res["distinctness"]["volume_order_low_to_high"] == ["lightweight_pocket", "baseline_solid", "stiffened_boss"]
    for d in res["distinctness"]["volume_pairwise_rel_diff"].values():
        assert d is not None and d > 0.01
    assert len(set(round(a, 1) for a in areas)) == 3


# ---------------------------------------------------------------------------
# 2) l_bracket 2 套结构不同方案（无筋 vs 真实三角形加强筋）
# ---------------------------------------------------------------------------
def test_l_bracket_compare_plain_vs_real_gusset(l_bracket_compare):
    res = l_bracket_compare
    assert res["ok"] is True
    assert res["family"] == "l_bracket"
    assert res["variant_count"] == 2
    by_id = {v["variant_id"]: v for v in res["variants"]}
    assert list(by_id) == ["l_bracket_plain", "l_bracket_gusset"]
    for v in res["variants"]:
        assert v["status"] == "passed", v.get("build_error")
        assert v["advisor_report"]["geometry"]["watertight"] is True
        assert v["measurement_summary"]["hole_count"] == 4  # 底板 2 + 立板 2
        assert v["measurement_summary"]["bbox_size_mm"] == [80.0, 50.0, 60.0]

    plain = by_id["l_bracket_plain"]["measurement_summary"]
    gusset = by_id["l_bracket_gusset"]["measurement_summary"]
    assert _rel_err(plain["volume_mm3"], L_BRACKET_PLAIN_VOL) < 0.002
    assert _rel_err(gusset["volume_mm3"], L_BRACKET_GUSSET_VOL) < 0.002
    # 带筋 > 无筋，差值≈1875 mm³（真实三角形筋 0.5×25×25×6）
    assert gusset["volume_mm3"] > plain["volume_mm3"]
    assert abs((gusset["volume_mm3"] - plain["volume_mm3"]) - 1875.0) / 1875.0 < 0.01
    assert gusset["surface_area_mm2"] > plain["surface_area_mm2"]
    assert res["distinctness"]["all_volumes_distinct_gt_1pct"] is True
    assert res["distinctness"]["volume_order_low_to_high"] == ["l_bracket_plain", "l_bracket_gusset"]
    # 两套方案参数/拓扑描述不同（gusset 方案多出加强筋参数）
    assert "gusset_leg" in by_id["l_bracket_gusset"]["params"]
    assert "gusset_leg" not in by_id["l_bracket_plain"]["params"]
    # 打分排序真实反映体积节省（同 goal=lightweight）
    assert res["ranking"][0]["variant_id"] == "l_bracket_plain"
    assert res["ranking"][0]["total_score"] > res["ranking"][1]["total_score"]


# ---------------------------------------------------------------------------
# 3) 透明打分：权重摊开、公式可复算、unavailable 不进分母
# ---------------------------------------------------------------------------
def test_scoring_table_transparent_and_unavailable_excluded(plate_compare):
    variant = next(v for v in plate_compare["variants"] if v["variant_id"] == "baseline_solid")
    sc = variant["scoring"]
    report = variant["advisor_report"]
    assert sc["goal"] == "balanced"
    assert sc["total_score"] == variant["total_score"]

    # 每个 advisor item 都在打分表里，且权重/公式/假设全部摊开
    assert {r["id"] for r in sc["items"]} == set(report["items"].keys())
    for row in sc["items"]:
        assert row["formula"], row["id"]
        assert row["assumption"], row["id"]
        assert row["weight_configured"] >= 0
        assert row["id"] in SCORING_RUBRIC
    assert sc["weights_profile"] == {k: round(v, 6) for k, v in WEIGHT_PROFILES["balanced"].items()}

    # unavailable 项：绝不按 0 分计入 → score=None, 不在分母、权重 0；单列 excluded 列表
    unavailable_ids = sorted(k for k, it in report["items"].items() if it["status"] == "unavailable")
    assert unavailable_ids == ["cost_estimate", "fea_stress", "interference_check"]
    assert sorted(x["id"] for x in sc["excluded_unavailable_items"]) == unavailable_ids
    for row in sc["items"]:
        if row["id"] in unavailable_ids:
            assert row["advisor_status"] == "unavailable"
            assert row["score"] is None
            assert row["included_in_denominator"] is False
            assert row["weight_effective"] == 0.0
            assert row["weighted_points"] == 0.0
            assert "排除" in row["reason"] and "0 分" in row["reason"]
    assert sum(1 for x in sc["excluded_unavailable_items"] if x["advisor_status"] == "unavailable") == 3

    # 信息项（质心/包络）权重 0：展示但不计分
    info_ids = sorted(r["id"] for r in sc["items"] if r["advisor_status"] != "unavailable" and r["weight_configured"] == 0.0)
    assert info_ids == ["bounding_box", "center_of_mass"]
    for r in sc["items"]:
        if r["id"] in info_ids:
            assert r["score"] is None and r["included_in_denominator"] is False and r["weight_effective"] == 0.0

    # 剩余有效权重归一化：sum(effective over included) == 1；unavailable 的配置权重被排除
    included = [r for r in sc["items"] if r["included_in_denominator"]]
    assert len(included) == 6  # 4 个工艺/几何项 + mass_g + (cnc_internal_corner_fillet 是 info 计分项)
    assert abs(sum(r["weight_effective"] for r in included) - 1.0) < 1e-6
    wn = sc["weight_normalization"]
    assert wn["raw_weight_sum_scored_available"] == 0.75
    assert wn["raw_weight_sum_unavailable_excluded"] == 0.25
    assert wn["normalized_effective_weight_sum"] == 1.0

    # 总分可复算：total_score == Σ(score × weight_effective)
    recomputed = sum(float(r["score"]) * float(r["weight_effective"]) for r in included)
    assert abs(recomputed - sc["total_score"]) < 0.05
    assert abs(sum(r["weighted_points"] for r in included) - sc["total_score"]) < 0.05

    # 如果错误地把 unavailable 当 0 分计入分母，总分会被拉低到 ~55；真实总分显然更高
    naive_zero_fill = sum(float(r["score"]) * float(r["weight_configured"]) for r in included)
    assert sc["total_score"] > naive_zero_fill + 10.0

    # coverage_ratio
    cov = sc["coverage_ratio"]
    assert cov["available_items"] == 8
    assert cov["total_items"] == 11
    assert cov["unavailable_excluded"] == 3
    assert cov["scoreable_items"] == 6
    assert cov["info_only_items"] == 2
    assert cov["ratio"] == round(8 / 11, 4)
    assert "有效评分覆盖率 8/11 项" in cov["label"]
    assert "unavailable 已从分母排除" in cov["label"]

    # 权重不变性：把 unavailable 项的配置权重改大改小，总分与有效权重完全不变（因为不进分母）
    mod = dict(WEIGHT_PROFILES["balanced"])
    mod["fea_stress"] = 0.9
    mod["interference_check"] = 0.4
    rescored = score_advisor_report(
        report, goal="balanced", family="mounting_plate", params=variant["params"], profile_override=mod
    )
    assert rescored["total_score"] == sc["total_score"]
    for a, b in zip(
        [r for r in rescored["items"] if r["included_in_denominator"]],
        included,
    ):
        assert a["weight_effective"] == b["weight_effective"]
        assert a["score"] == b["score"]

    # 各分项公式与实测依据对得上（透明可追溯）
    by_id = {r["id"]: r for r in sc["items"]}
    assert by_id["geometry_validity"]["score"] == 100.0
    assert by_id["cnc_envelope"]["score"] == 100.0
    assert abs(by_id["mass_g"]["score"] - 100.0 * (1.0 - PLATE_BASE_VOL / 48000.0) / 0.30) < 0.1
    assert abs(by_id["cnc_deep_hole_ratio"]["score"] - 100.0 * (4.0 - 8.0 / 6.0) / 3.0) < 0.1
    assert by_id["cnc_internal_corner_fillet"]["score"] == 100.0  # R5 ≥ R3 锚点
    assert by_id["cnc_multi_setup"]["score"] == 100.0


def test_scoring_goal_profiles_change_weights_and_totals(plate_compare):
    variant = next(v for v in plate_compare["variants"] if v["variant_id"] == "baseline_solid")
    report = variant["advisor_report"]
    params = variant["params"]

    # 各 goal 权重档案不同，且覆盖所有已定义项
    assert set(GOAL_IDS) == {"balanced", "lightweight", "cnc_friendly", "print_friendly"}
    for goal, prof in WEIGHT_PROFILES.items():
        assert set(prof.keys()) == set(SCORING_RUBRIC.keys()), goal
    assert WEIGHT_PROFILES["lightweight"]["mass_g"] > WEIGHT_PROFILES["balanced"]["mass_g"] > WEIGHT_PROFILES["cnc_friendly"]["mass_g"]
    assert WEIGHT_PROFILES["cnc_friendly"]["cnc_internal_corner_fillet"] > WEIGHT_PROFILES["lightweight"]["cnc_internal_corner_fillet"]
    assert WEIGHT_PROFILES["cnc_friendly"]["cnc_deep_hole_ratio"] > WEIGHT_PROFILES["lightweight"]["cnc_deep_hole_ratio"]
    assert WEIGHT_PROFILES["print_friendly"]["fdm_overhang_support"] > WEIGHT_PROFILES["print_friendly"]["cnc_deep_hole_ratio"]

    scores = {}
    for goal in ("balanced", "lightweight", "cnc_friendly"):
        sc = score_advisor_report(report, goal=goal, family="mounting_plate", params=params)
        scores[goal] = sc
        assert sc["goal"] == goal
        assert sc["coverage_ratio"]["available_items"] == 8
        assert sorted(x["id"] for x in sc["excluded_unavailable_items"]) == ["cost_estimate", "fea_stress", "interference_check"]
        inc = [r for r in sc["items"] if r["included_in_denominator"]]
        assert abs(sum(r["weight_effective"] for r in inc) - 1.0) < 1e-6
    # 权重变了 → 该项有效权重变了 → 总分不同（baseline 质量效率很低，lightweight 分数最低）
    eff_mass = {
        g: next(r["weight_effective"] for r in scores[g]["items"] if r["id"] == "mass_g") for g in scores
    }
    assert eff_mass["lightweight"] > eff_mass["balanced"] > eff_mass["cnc_friendly"]
    assert len({scores[g]["total_score"] for g in scores}) == 3

    # print_friendly：对同一真实 STEP+STL 用 PLA/FDM 重新跑 advisor → FDM 项计分
    spec = make_part_spec("mounting_plate", params)
    fdm_report = analyze(
        step_path=variant["artifacts"]["step_path"],
        stl_path=variant["artifacts"]["stl_path"],
        material_id="pla",
        process="fdm_3d_print",
        part_spec=spec,
    )
    assert fdm_report["process"]["resolved"] == "fdm_3d_print"
    fdm_sc = score_advisor_report(fdm_report, goal="print_friendly", family="mounting_plate", params=params)
    fdm_ids = {r["id"] for r in fdm_sc["items"]}
    assert {"fdm_build_volume", "fdm_wall_thickness", "fdm_overhang_support", "fdm_small_holes"} <= fdm_ids
    assert "cnc_envelope" not in fdm_ids  # 未执行的工艺项不出现（不是 unavailable）
    assert sorted(x["id"] for x in fdm_sc["excluded_unavailable_items"]) == ["cost_estimate", "fea_stress", "interference_check"]
    by_id = {r["id"]: r for r in fdm_sc["items"]}
    for iid in ("geometry_validity", "fdm_build_volume", "fdm_wall_thickness", "fdm_small_holes"):
        assert by_id[iid]["included_in_denominator"] is True
        assert by_id[iid]["score"] == 100.0
    assert by_id["fdm_overhang_support"]["included_in_denominator"] is True
    assert by_id["fdm_overhang_support"]["score"] == 100.0  # 无悬垂面积
    assert by_id["mass_g"]["included_in_denominator"] is True
    # mass 效率与材料密度无关（体积节省），只由真实体积决定
    assert abs(by_id["mass_g"]["score"] - scores["balanced"]["items"][0]["score"]) < 0.01

    # 安装板 3 套方案在 goal=balanced 下的真实排名（lightweight_pocket 明显第一）
    ranking_ids = [r["variant_id"] for r in plate_compare["ranking"]]
    assert ranking_ids == ["lightweight_pocket", "baseline_solid", "stiffened_boss"]
    totals = [r["total_score"] for r in plate_compare["ranking"]]
    assert totals == sorted(totals, reverse=True)
    assert totals[0] - totals[1] > 10.0  # 减重槽材料效率 82 分 vs 基准 7.5 分


# ---------------------------------------------------------------------------
# 4) 确定性改参解析器（中英文）
# ---------------------------------------------------------------------------
def test_param_edit_parser_chinese_and_english():
    plate = ("mounting_plate", "baseline_solid")
    valid = [
        ("把孔径改成 8", plate, {"hole_d": 8.0}),
        ("厚度改 10", plate, {"thickness": 10.0}),
        ("长度 120", plate, {"length": 120.0}),
        ("hole_d=8", plate, {"hole_d": 8.0}),
        ("hole_d = 8", plate, {"hole_d": 8.0}),
        ("hole_d: 8", plate, {"hole_d": 8.0}),
        ("set hole_d to 8", plate, {"hole_d": 8.0}),
        ("change thickness to 10", plate, {"thickness": 10.0}),
        ("把长度改成120，厚度改成10", plate, {"length": 120.0, "thickness": 10.0}),
        ("孔径改为8毫米", plate, {"hole_d": 8.0}),
        ("宽度改成80mm", plate, {"width": 80.0}),
        ("孔径改成８", plate, {"hole_d": 8.0}),  # 全角数字
        ("把corner_r改为3", plate, {"corner_r": 3.0}),
        ("槽边框宽度改成 5", ("mounting_plate", "lightweight_pocket"), {"pocket_rib": 5.0}),
        ("槽圆角改成3", ("mounting_plate", "lightweight_pocket"), {"pocket_corner_r": 3.0}),
        ("凸台直径改成 16", ("mounting_plate", "stiffened_boss"), {"boss_d": 16.0}),
        ("凸台高度改成 4", ("mounting_plate", "stiffened_boss"), {"boss_height": 4.0}),
        ("底板厚度改成 10", ("l_bracket", "l_bracket_gusset"), {"base_thickness": 10.0}),
        ("立板厚度改成 6", ("l_bracket", "l_bracket_gusset"), {"plate_thickness": 6.0}),
        ("总高改成70", ("l_bracket", "l_bracket_gusset"), {"total_height": 70.0}),
        ("加强筋厚度改成8", ("l_bracket", "l_bracket_gusset"), {"gusset_thickness": 8.0}),
        ("筋长改成20", ("l_bracket", "l_bracket_gusset"), {"gusset_leg": 20.0}),
        ("hole_d=6", ("l_bracket", "l_bracket_gusset"), {"hole_d": 6.0}),
    ]
    for text, (fam, vid), expected in valid:
        assert parse_param_edit(text, family=fam, variant_id=vid) == expected, text

    # 诚实报错：不认识的词 / 非数字 / 含糊别名 / 不适用参数 → 不猜、部分也不应用
    bad = [
        ("让这个板子好看一点", plate, "UNRECOGNIZED_EDIT"),
        ("孔径改成很大", plate, "UNRECOGNIZED_EDIT"),
        ("孔径改成 8.5.2", plate, "UNRECOGNIZED_EDIT"),
        ("把孔径改成 8，再说点别的", plate, "UNRECOGNIZED_EDIT"),
        ("随机改改", plate, "UNRECOGNIZED_EDIT"),
        ("厚度改成10", ("l_bracket", "l_bracket_gusset"), "UNRECOGNIZED_EDIT"),  # l_bracket 未定义含糊的「厚度」
        ("凸台直径改成16", plate, "PARAM_NOT_APPLICABLE"),
        ("槽边框宽度改成5", plate, "PARAM_NOT_APPLICABLE"),
        ("gusset_leg=20", ("l_bracket", "l_bracket_plain"), "PARAM_NOT_APPLICABLE"),
    ]
    for text, (fam, vid), code in bad:
        with pytest.raises(ParamEditError) as ei:
            parse_param_edit(text, family=fam, variant_id=vid)
        err = ei.value
        assert err.code == code, (text, err.code)
        assert err.supported_params, text
        if code == "UNRECOGNIZED_EDIT":
            assert any(e["code"] in ("UNRECOGNIZED_TERM", "UNRECOGNIZED_VALUE") for e in err.errors)

    with pytest.raises(ParamEditError) as ei:
        parse_param_edit("   ", family="mounting_plate", variant_id="baseline_solid")
    assert ei.value.code == "EMPTY_EDIT_TEXT"


# ---------------------------------------------------------------------------
# 5) 版本栈：改参成功 v2 → 坏改参/解析失败/沙箱报错保留失败记录 → rollback 回 v1
# ---------------------------------------------------------------------------
def test_workspace_edit_failures_rollback_and_history(edit_ws):
    mgr, ws = edit_ws
    from pathlib import Path

    v1 = ws.current_version()
    assert v1["version_id"] == "v1" and v1["status"] == "passed"
    assert SNAPSHOT_REQUIRED_KEYS <= set(v1.keys())
    assert v1["parent_version_id"] is None
    h0 = ws.history()
    assert h0["version_count"] == 1 and h0["versions"][0]["active"] is True
    assert h0["versions"][0]["version_id"] == "v1"
    step1, stl1 = v1["step_path"], v1["stl_path"]
    assert Path(step1).is_file() and Path(stl1).is_file()
    bytes1_step, bytes1_stl = Path(step1).read_bytes(), Path(stl1).read_bytes()
    meas1 = copy.deepcopy(v1["measurement"])
    vol1 = meas1["volume"]
    assert _rel_err(vol1, PLATE_BASE_VOL) < 0.002
    assert v1["advisor_report"] is not None and v1["scoring"]["total_score"] is not None

    # --- 自然语言改参成功 → v2
    r2 = ws.edit(text="把孔径改成 8")
    assert r2["ok"] is True
    assert r2["applied_edits"] == {"hole_d": 8.0}
    nv2 = r2["new_version"]
    assert nv2["version_id"] == "v2" and nv2["status"] == "passed"
    assert nv2["parent_version_id"] == "v1"
    assert nv2["params"]["hole_d"] == 8.0 and nv2["params"]["thickness"] == 8.0
    assert nv2["measurement"]["volume"] < vol1 - 500  # 孔变大 → 真实体积变小
    assert r2["active_version_id"] == "v2"
    assert Path(nv2["step_path"]).is_file() and Path(nv2["stl_path"]).is_file()
    assert nv2["step_path"] != step1
    # v1 模型文件完好无损
    assert Path(step1).read_bytes() == bytes1_step and Path(stl1).read_bytes() == bytes1_stl

    # --- 孔太大越界（校验失败）→ 保留失败记录 v3，生效版本仍 v2
    r3 = ws.edit(text="把孔径改成 80")
    assert r3["ok"] is False
    assert r3["error"]["code"] == "PARAM_VALIDATION_FAILED"
    fv3 = r3["new_version"]
    assert fv3["version_id"] == "v3" and fv3["status"] == "failed"
    assert fv3["step_path"] is None and fv3["stl_path"] is None
    assert fv3["measurement"] is None and fv3["advisor_report"] is None and fv3["scoring"] is None
    assert fv3["build_error"]["code"] == "PARAM_VALIDATION_FAILED"
    assert "hole_d" in fv3["build_error"]["message"] and "超出允许范围" in fv3["build_error"]["message"]
    assert fv3["requested_edits"] == {"hole_d": 80.0}
    assert r3["active_version_id"] == "v2"

    # --- 壁厚为负（结构化 edits）→ 失败记录 v4
    r4 = ws.edit(edits={"thickness": -3})
    assert r4["ok"] is False
    assert r4["error"]["code"] == "PARAM_VALIDATION_FAILED"
    assert r4["new_version"]["version_id"] == "v4" and r4["new_version"]["status"] == "failed"
    assert r4["active_version_id"] == "v2"

    # --- 无法识别的自然语言 → 失败记录 v5（不乱猜）
    r5 = ws.edit(text="来个炫酷的造型")
    assert r5["ok"] is False
    assert r5["error"]["code"] == "UNRECOGNIZED_EDIT"
    assert r5["new_version"]["version_id"] == "v5" and r5["new_version"]["status"] == "failed"
    assert r5["active_version_id"] == "v2"

    # --- 未知参数名（结构化）→ 失败记录 v6
    r6 = ws.edit(edits={"unicorn_horn": 3})
    assert r6["ok"] is False and r6["error"]["code"] == "UNKNOWN_PARAMETER"
    assert r6["new_version"]["version_id"] == "v6" and r6["new_version"]["status"] == "failed"

    # --- 沙箱构建报错（合法参数但沙箱崩溃）→ 失败记录 v7，旧文件不动
    real_adapter = ws._adapter()
    ws.adapter = _FailingAdapter()
    try:
        r7 = ws.edit(edits={"thickness": 10})
    finally:
        ws.adapter = real_adapter
    assert r7["ok"] is False
    assert r7["error"]["code"] == "EXEC_CRASH"
    fv7 = r7["new_version"]
    assert fv7["version_id"] == "v7" and fv7["status"] == "failed"
    assert fv7["build_error"]["code"] == "EXEC_CRASH" and "simulated" in fv7["build_error"]["message"]
    assert fv7["step_path"] is None and fv7["measurement"] is None
    assert r7["active_version_id"] == "v2"
    assert Path(v1["step_path"]).read_bytes() == bytes1_step
    assert Path(nv2["step_path"]).is_file()

    # --- 一键 rollback 回到上一通过版本 v1：测量与 STEP/STL 完整恢复
    rb = ws.rollback()
    assert rb["ok"] is True and rb["no_op"] is False
    assert rb["from_version_id"] == "v2" and rb["to_version_id"] == "v1"
    assert rb["active_version_id"] == "v1"
    restored = rb["restored_version"]
    assert restored["version_id"] == "v1" and restored["active"] is True
    assert restored["measurement"] == meas1
    assert restored["step_path"] == step1 and restored["stl_path"] == stl1
    assert Path(restored["step_path"]).read_bytes() == bytes1_step
    assert Path(restored["stl_path"]).read_bytes() == bytes1_stl
    assert ws.current_version_id == "v1"
    assert ws.current_version()["measurement"] == meas1

    # --- 指定通过版本回退（可回 v2，也可回到更早的 v1）；失败版本不能作目标
    rb2 = ws.rollback(version_id="v2")
    assert rb2["ok"] is True and rb2["no_op"] is False and rb2["active_version_id"] == "v2"
    rb3 = ws.rollback()  # 从 v2 回退 → 上一通过版本 v1
    assert rb3["to_version_id"] == "v1" and ws.current_version_id == "v1"
    rb_noop = ws.rollback()  # 已在首个通过版本 v1 → 诚实 no_op，仍返回 v1 完整数据
    assert rb_noop["ok"] is True and rb_noop["no_op"] is True
    assert rb_noop["restored_version"]["measurement"] == meas1
    with pytest.raises(VariantError) as ei:
        ws.rollback(version_id="v3")  # 失败版本
    assert ei.value.code == "TARGET_NOT_PASSING" and ei.value.status_code == 422
    with pytest.raises(VariantError) as ei:
        ws.rollback(version_id="v999")
    assert ei.value.code == "VERSION_NOT_FOUND" and ei.value.status_code == 404

    # --- 回退到 v1 后再正常改参：基于 v1 参数新建通过版本 v8，parent=v1
    r8 = ws.edit(edits={"thickness": 10})
    assert r8["ok"] is True
    nv8 = r8["new_version"]
    assert nv8["version_id"] == "v8" and nv8["status"] == "passed"
    assert nv8["parent_version_id"] == "v1"
    assert nv8["params"]["thickness"] == 10.0 and nv8["params"]["hole_d"] == 6.0
    assert nv8["measurement"]["volume"] > vol1 + 5000  # 8→10 mm 板厚
    assert r8["active_version_id"] == "v8"

    # --- 完整历史：所有版本（含失败）都在，旧文件全在，回滚日志已记
    h = ws.history()
    assert h["ok"] is True and h["active_version_id"] == "v8"
    assert h["version_count"] == 8 and h["passed_count"] == 3 and h["failed_count"] == 5
    assert [v["version_id"] for v in h["versions"]] == [f"v{i}" for i in range(1, 9)]
    assert [v["version_id"] for v in h["versions"] if v["status"] == "passed"] == ["v1", "v2", "v8"]
    assert [v["version_id"] for v in h["versions"] if v["status"] == "failed"] == ["v3", "v4", "v5", "v6", "v7"]
    for v in h["versions"]:
        assert SNAPSHOT_REQUIRED_KEYS <= set(v.keys())
        assert v["active"] == (v["version_id"] == "v8")
    assert all(v["parent_version_id"] == "v1" for v in h["versions"] if v["version_id"] in ("v2", "v8"))
    assert len(h["rollback_log"]) == 4
    assert any(e["no_op"] is False and e["to_version_id"] == "v1" for e in h["rollback_log"])
    assert Path(step1).read_bytes() == bytes1_step and Path(stl1).read_bytes() == bytes1_stl

    # --- 持久化：新 manager 从磁盘加载后状态一致
    mgr2 = VariantManager(mgr.root_dir, sandbox_config=mgr.sandbox_config)
    ws2 = mgr2.get_workspace(ws.workspace_id)
    assert ws2 is not None
    assert ws2.current_version_id == "v8"
    assert ws2.history()["version_count"] == 8
    assert ws2.current_version()["measurement"] == nv8["measurement"]
    assert mgr2.get_workspace("vw_000000000000") is None


# ---------------------------------------------------------------------------
# 6) HTTP API 全契约
# ---------------------------------------------------------------------------
def test_api_variants_contract(tmp_path, sandbox_config):
    app = create_app(data_dir=tmp_path / "data", sandbox_config=sandbox_config)
    c = TestClient(app)

    # families
    r = c.get("/api/v2/variants/families")
    assert r.status_code == 200
    fams = r.json()
    assert fams["ok"] is True and fams["count"] == 2
    by_fam = {f["family"]: f for f in fams["families"]}
    assert [v["variant_id"] for v in by_fam["mounting_plate"]["variants"]] == [
        "baseline_solid",
        "lightweight_pocket",
        "stiffened_boss",
    ]
    assert [v["variant_id"] for v in by_fam["l_bracket"]["variants"]] == ["l_bracket_plain", "l_bracket_gusset"]

    # compare：3 套 mounting_plate
    r = c.post(
        "/api/v2/variants/compare",
        json={"family": "mounting_plate", "goal": "balanced", "include_advisor_report": False},
    )
    assert r.status_code == 200
    res = r.json()
    assert res["ok"] is True and res["variant_count"] == 3
    assert [v["variant_id"] for v in res["variants"]] == ["baseline_solid", "lightweight_pocket", "stiffened_boss"]
    assert len(res["comparison_table"]) == 3
    assert res["distinctness"]["all_volumes_distinct_gt_1pct"] is True
    assert res["distinctness"]["volume_order_low_to_high"] == ["lightweight_pocket", "baseline_solid", "stiffened_boss"]
    for v in res["variants"]:
        assert re.match(r"^vw_[a-f0-9]{12}$", v["workspace_id"])
        assert v["status"] == "passed"
        assert "advisor_report" not in v  # include_advisor_report=False
        assert v["scoring"]["excluded_unavailable_items"]
        assert v["coverage"]["label"].startswith("有效评分覆盖率")
        assert v["total_score"] is not None
    rows = {row["variant_id"]: row for row in res["comparison_table"]}
    assert rows["lightweight_pocket"]["volume_mm3"] < rows["baseline_solid"]["volume_mm3"] < rows["stiffened_boss"]["volume_mm3"]
    assert rows["stiffened_boss"]["boss_count"] == 4 and rows["stiffened_boss"]["bbox_size_mm"][2] == 11.0
    assert rows["baseline_solid"]["excluded_unavailable_item_ids"] == ["fea_stress", "interference_check", "cost_estimate"]
    assert res["goal_profile"]["goal"] == "balanced"
    ws_id = res["variants"][0]["workspace_id"]

    # GET 完整版本历史（含 advisor_report）
    r = c.get(f"/api/v2/variants/{ws_id}")
    assert r.status_code == 200
    h = r.json()
    assert h["ok"] is True and h["workspace_id"] == ws_id
    assert h["active_version_id"] == "v1" and h["version_count"] == 1
    v1 = h["active_version"]
    assert SNAPSHOT_REQUIRED_KEYS <= set(v1.keys())
    assert v1["advisor_report"] is not None
    assert v1["status"] == "passed" and v1["active"] is True
    meas_v1 = v1["measurement"]
    step_v1, stl_v1 = v1["step_path"], v1["stl_path"]

    # edit：改参成功 → v2
    r = c.post(f"/api/v2/variants/{ws_id}/edit", json={"text": "厚度改成 10"})
    assert r.status_code == 200
    ej = r.json()
    assert ej["ok"] is True
    assert ej["new_version"]["version_id"] == "v2" and ej["new_version"]["status"] == "passed"
    assert ej["new_version"]["params"]["thickness"] == 10.0
    assert ej["new_version"]["measurement"]["volume"] > meas_v1["volume"]
    assert ej["active_version_id"] == "v2"

    # edit：无法识别 → 422，失败记录 v3，生效仍 v2
    r = c.post(f"/api/v2/variants/{ws_id}/edit", json={"text": "胡说八道"})
    assert r.status_code == 422
    j = r.json()
    assert j["ok"] is False and j["error"]["code"] == "UNRECOGNIZED_EDIT"
    assert j["new_version"]["version_id"] == "v3" and j["new_version"]["status"] == "failed"
    assert j["active_version_id"] == "v2"

    # edit：参数校验失败（孔太大越界）→ 422，失败记录 v4
    r = c.post(f"/api/v2/variants/{ws_id}/edit", json={"edits": {"hole_d": 500}})
    assert r.status_code == 422
    j = r.json()
    assert j["error"]["code"] == "PARAM_VALIDATION_FAILED"
    assert j["new_version"]["version_id"] == "v4" and j["new_version"]["status"] == "failed"
    assert j["active_version_id"] == "v2"

    # edit：既没 text 也没 edits → 422 INVALID_REQUEST（不产生版本记录）
    r = c.post(f"/api/v2/variants/{ws_id}/edit", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"

    # rollback：默认回上一通过版本 v1
    r = c.post(f"/api/v2/variants/{ws_id}/rollback", json={})
    assert r.status_code == 200
    rb = r.json()
    assert rb["ok"] is True and rb["from_version_id"] == "v2" and rb["to_version_id"] == "v1"
    assert rb["active_version_id"] == "v1"
    assert rb["restored_version"]["measurement"] == meas_v1
    assert rb["restored_version"]["step_path"] == step_v1 and rb["restored_version"]["stl_path"] == stl_v1

    # rollback：失败版本不能当目标；不存在版本 404；指定通过版本 v2 可以
    r = c.post(f"/api/v2/variants/{ws_id}/rollback", json={"version_id": "v4"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "TARGET_NOT_PASSING"
    r = c.post(f"/api/v2/variants/{ws_id}/rollback", json={"version_id": "v999"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r = c.post(f"/api/v2/variants/{ws_id}/rollback", json={"version_id": "v2"})
    assert r.status_code == 200 and r.json()["active_version_id"] == "v2"

    # GET 历史：4 个版本（v1,v2 通过；v3,v4 失败），回滚日志已记
    r = c.get(f"/api/v2/variants/{ws_id}")
    h = r.json()
    assert h["version_count"] == 4 and h["passed_count"] == 2 and h["failed_count"] == 2
    assert h["active_version_id"] == "v2"
    assert len(h["rollback_log"]) == 2
    assert all(v["status"] in ("passed", "failed") for v in h["versions"])

    # 不存在的 workspace → 404
    r = c.get("/api/v2/variants/vw_000000000000")
    assert r.status_code == 404 and r.json()["error"]["code"] == "WORKSPACE_NOT_FOUND"
    r = c.post("/api/v2/variants/vw_000000000000/edit", json={"text": "厚度改成 10"})
    assert r.status_code == 404
    r = c.post("/api/v2/variants/vw_000000000000/rollback", json={})
    assert r.status_code == 404

    # 参数错误 → 422 诚实报错
    for body, code in [
        ({"family": "nope"}, "UNKNOWN_FAMILY"),
        ({"goal": "nope"}, "UNKNOWN_GOAL"),
        ({"material_id": "nope"}, "UNKNOWN_MATERIAL"),
        ({"process": "nope"}, "INVALID_PROCESS"),
        ({"variants": ["nope"]}, "UNKNOWN_VARIANT"),
        ({"variants": ["baseline_solid", "baseline_solid"]}, "INVALID_VARIANTS"),
        ({"params": {"nonsense": 1}}, "UNKNOWN_PARAMETER"),
        ({"params": {"thickness": "ten"}}, "INVALID_PARAMETER_VALUE"),
    ]:
        r = c.post("/api/v2/variants/compare", json=body)
        assert r.status_code == 422, body
        assert r.json()["ok"] is False and r.json()["error"]["code"] == code, (body, r.json())

    # compare：l_bracket 2 套
    r = c.post(
        "/api/v2/variants/compare",
        json={"family": "l_bracket", "goal": "lightweight", "include_advisor_report": False},
    )
    assert r.status_code == 200
    lb = r.json()
    assert lb["ok"] is True and lb["variant_count"] == 2
    lb_rows = {row["variant_id"]: row for row in lb["comparison_table"]}
    assert lb_rows["l_bracket_gusset"]["volume_mm3"] > lb_rows["l_bracket_plain"]["volume_mm3"]
    assert lb["distinctness"]["all_volumes_distinct_gt_1pct"] is True

    # compare：params 覆盖 + 单方案 print_friendly（默认 PLA/FDM）
    r = c.post(
        "/api/v2/variants/compare",
        json={"family": "mounting_plate", "goal": "print_friendly", "variants": ["baseline_solid"], "params": {"thickness": 12}, "include_advisor_report": False},
    )
    assert r.status_code == 200
    pj = r.json()
    assert pj["variant_count"] == 1
    pv = pj["variants"][0]
    assert pv["params"]["thickness"] == 12.0
    assert pv["advisor_summary"]["material_id"] == "pla"
    assert pv["advisor_summary"]["process"]["resolved"] == "fdm_3d_print"
    fdm_scored = {row["id"] for row in pv["scoring"]["items"] if row["included_in_denominator"]}
    assert {"fdm_build_volume", "fdm_wall_thickness", "fdm_overhang_support", "fdm_small_holes", "mass_g"} <= fdm_scored
    assert pv["scoring"]["coverage_ratio"]["available_items"] == 8
    assert sorted(x["id"] for x in pv["scoring"]["excluded_unavailable_items"]) == ["cost_estimate", "fea_stress", "interference_check"]
    assert abs(pv["measurement_summary"]["bbox_size_mm"][2] - 12.0) < 1e-3
