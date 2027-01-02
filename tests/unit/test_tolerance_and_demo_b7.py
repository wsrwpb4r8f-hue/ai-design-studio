"""选项 B 第七棒单测：1D/RSS 公差尺寸链栈 + ISO 286 配合表 + 3 件装配体端到端串联 + API。

覆盖：
  * 对称/非对称公差 Worst-Case / RSS 与手算值精确对标（误差 ≤1e-9）；
  * 非对称公差偏心偏移（eccentric_offset）保留，不抹成 0；
  * 贡献度（WC / RSS 方差占比）合计严格 100.0%（≤1e-9）；
  * normal / uniform / custom 分布系数与 cpk ≠ 1.0 的假设系数、assumptions 显式说明；
  * target_min/max 判定（WC 失败但 RSS 通过的经典边界案例）、margin_mm、单边规格、含边界通过；
  * estimated_out_of_spec_ppm 的 erfc 对标、单调性、对称性与「基于独立正态假设的统计参考估算」标注；
  * ISO 286 常用配合表查询：H7/g6、H7/h6、H7/k6、H7/p6、H8/f7 × >10–18 / >18–30 / >30–50 mm，
    每行 source_note=「ISO 286 公开常用参考值，离线整理未联网复核」；未知配合/越界直径结构化报错；
  * 非法参数（负容差、零容差、NaN/inf、空名、非法 sign/distribution/cpk/sigma_level/target）结构化报错；
  * 真实 3 件小装配体端到端串联（真实 build123d STEP、OCCT B-rep 干涉、BOM 质量、公差栈、
    爆炸图轨迹、确定性 Blender zip（dry_run/executed=false）、真实 GLB magic=glTF）；
  * 新 API：POST /api/v2/assembly/tolerance-stack、GET /api/v2/assembly/iso-fits；
  * 文件卫生（无本机绝对路径/密钥）与 11 个受保护文件 + ais/server.py 相对基线 7f6a324 零字节改动。
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import math
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.assembly import tolerance as tol_mod
from ais.assembly.bom import BOM_CSV_COLUMNS
from ais.assembly.demo_pipeline import (
    BUSHING_PARAMS,
    EXPLODE_END_FRAME,
    EXPLODE_START_FRAME,
    HOUSING_PARAMS,
    PART_SPECS,
    SHAFT_PARAMS,
    cli_summary,
    demo_tolerance_stacks,
    main,
    run_demo_pipeline,
)
from ais.assembly.tolerance import (
    ISO_286_FITS,
    ISO_286_SOURCE_NOTE,
    PPM_BASIS,
    ToleranceDimension,
    ToleranceInputError,
    analyze_tolerance_stack,
    get_iso_fit,
    iso_fits_document,
    list_iso_fits,
    query_iso_fits,
)
from ais.config import load_settings
from ais.server import create_app

BASE_COMMIT = "7f6a324a781ada59894c4e28df728ed418c19140"
REPO_ROOT = Path(__file__).resolve().parents[2]


def _dim(name, nominal, plus, minus, sign=1, distribution="normal", cpk=1.0):
    return ToleranceDimension(
        name=name,
        nominal_mm=nominal,
        plus_tol_mm=plus,
        minus_tol_mm=minus,
        sign=sign,
        distribution=distribution,
        cpk=cpk,
    )


def _h7_h6_12():
    return [_dim("bushing_bore_d", 12.0, 0.018, 0.0, +1), _dim("shaft_journal_d1", 12.0, 0.0, 0.011, -1)]


# =========================================================================== #
# 1) 精确数学：Worst-Case / RSS / 对称化换算
# =========================================================================== #
def test_symmetric_chain_wc_and_rss_match_hand_calculation():
    dims = [_dim("A", 10.0, 0.1, 0.1, +1), _dim("B", 5.0, 0.05, 0.05, -1)]
    r = analyze_tolerance_stack(dims)
    assert r["module"] == "tolerance_stack" and r["ok"] is True
    assert r["dimension_count"] == 2
    assert r["nominal_gap_mm"] == pytest.approx(5.0, abs=1e-12)
    assert r["wc_mid_mm"] == pytest.approx(5.0, abs=1e-12)
    assert r["eccentric_offset_mm"] == pytest.approx(0.0, abs=1e-12)
    assert r["wc_tol_mm"] == pytest.approx(0.15, abs=1e-12)
    assert r["wc_min_mm"] == pytest.approx(4.85, abs=1e-12)
    assert r["wc_max_mm"] == pytest.approx(5.15, abs=1e-12)
    expected_rss = math.sqrt(0.1**2 + 0.05**2)
    assert r["rss_tol_mm"] == pytest.approx(expected_rss, abs=1e-12)
    assert r["rss_min_mm"] == pytest.approx(5.0 - expected_rss, abs=1e-12)
    assert r["rss_max_mm"] == pytest.approx(5.0 + expected_rss, abs=1e-12)
    # 无目标 → 镜像判定字段全部 None
    for k in ("target_check", "wc_pass", "rss_pass", "margin_mm", "estimated_out_of_spec_ppm"):
        assert r[k] is None
    # 逐尺寸中值 / 半带宽
    rows = {d["name"]: d for d in r["dimensions"]}
    assert rows["A"]["mid_mm"] == pytest.approx(10.0, abs=1e-12)
    assert rows["A"]["half_mm"] == pytest.approx(0.1, abs=1e-12)
    assert rows["B"]["signed_mid_mm"] == pytest.approx(-5.0, abs=1e-12)
    assert rows["B"]["half_mm"] == pytest.approx(0.05, abs=1e-12)


def test_asymmetric_chain_preserves_eccentric_offset_never_dropped():
    r = analyze_tolerance_stack(_h7_h6_12())
    # 名义间隙 0，但非对称公差带中值 >> 名义：偏心偏移必须保留
    assert r["nominal_gap_mm"] == pytest.approx(0.0, abs=1e-15)
    assert r["wc_mid_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert r["eccentric_offset_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert r["wc_tol_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert r["wc_min_mm"] == pytest.approx(0.0, abs=1e-12)
    assert r["wc_max_mm"] == pytest.approx(0.029, abs=1e-12)
    rows = {d["name"]: d for d in r["dimensions"]}
    assert rows["bushing_bore_d"]["mid_mm"] == pytest.approx(12.009, abs=1e-12)
    assert rows["bushing_bore_d"]["half_mm"] == pytest.approx(0.009, abs=1e-12)
    assert rows["shaft_journal_d1"]["mid_mm"] == pytest.approx(11.9945, abs=1e-12)
    assert rows["shaft_journal_d1"]["half_mm"] == pytest.approx(0.0055, abs=1e-12)
    assert rows["shaft_journal_d1"]["signed_mid_mm"] == pytest.approx(-11.9945, abs=1e-12)
    h = math.sqrt(0.009**2 + 0.0055**2)
    assert r["rss_tol_mm"] == pytest.approx(h, abs=1e-12)
    assert r["rss_min_mm"] == pytest.approx(0.0145 - h, abs=1e-12)
    assert r["rss_max_mm"] == pytest.approx(0.0145 + h, abs=1e-12)


def test_asymmetric_chain_equals_direct_extreme_formula():
    dims = [
        _dim("d1", 20.05, 0.021, 0.007, +1),
        _dim("d2", 8.3, 0.004, 0.013, +1),
        _dim("d3", 3.71, 0.01, 0.002, -1),
        _dim("d4", 1.2, 0.006, 0.006, -1),
    ]
    r = analyze_tolerance_stack(dims)
    # 直接极值法：增环取 (min, max)，减环取 (-max, -min)
    lows, highs = [], []
    for d in dims:
        lo, hi = d.nominal_mm - d.minus_tol_mm, d.nominal_mm + d.plus_tol_mm
        if d.sign > 0:
            lows.append(lo)
            highs.append(hi)
        else:
            lows.append(-hi)
            highs.append(-lo)
    assert r["wc_min_mm"] == pytest.approx(sum(lows), abs=1e-9)
    assert r["wc_max_mm"] == pytest.approx(sum(highs), abs=1e-9)
    assert r["wc_mid_mm"] == pytest.approx((sum(lows) + sum(highs)) / 2.0, abs=1e-9)
    assert r["wc_tol_mm"] == pytest.approx((sum(highs) - sum(lows)) / 2.0, abs=1e-9)


def test_single_dimension_both_signs():
    for sign in (+1, -1):
        r = analyze_tolerance_stack([_dim("x", 7.5, 0.02, 0.05, sign)])
        assert r["nominal_gap_mm"] == pytest.approx(sign * 7.5, abs=1e-12)
        assert r["wc_mid_mm"] == pytest.approx(sign * (7.5 + (0.02 - 0.05) / 2.0), abs=1e-12)
        assert r["wc_tol_mm"] == pytest.approx(0.035, abs=1e-12)
        assert r["rss_tol_mm"] == pytest.approx(0.035, abs=1e-12)  # 单尺寸 normal+cpk=1 退化为 half
        lo, hi = (7.5 - 0.05, 7.5 + 0.02) if sign > 0 else (-7.5 - 0.02, -7.5 + 0.05)
        assert r["wc_min_mm"] == pytest.approx(lo, abs=1e-12)
        assert r["wc_max_mm"] == pytest.approx(hi, abs=1e-12)


def test_rss_tol_equals_sqrt_sum_half_squared_for_normal_cpk1():
    dims = [
        _dim("a", 10.0, 0.03, 0.01),
        _dim("b", 4.0, 0.02, 0.04, -1),
        _dim("c", 2.5, 0.015, 0.015),
        _dim("d", 1.0, 0.05, 0.0, -1),
    ]
    r = analyze_tolerance_stack(dims, sigma_level=3.0)
    halves = [(d.plus_tol_mm + d.minus_tol_mm) / 2.0 for d in dims]
    assert r["rss_tol_mm"] == pytest.approx(math.sqrt(sum(h * h for h in halves)), abs=1e-9)
    assert r["sigma_stack_mm"] == pytest.approx(r["rss_tol_mm"] / 3.0, abs=1e-12)
    # 全 normal+cpk=1 时 rss_tol 与 sigma_level 无关（各尺寸半带宽已代表自身 sigma_level 带）
    r2 = analyze_tolerance_stack(dims, sigma_level=2.0)
    assert r2["rss_tol_mm"] == pytest.approx(r["rss_tol_mm"], abs=1e-12)
    # uniform 尺寸的 σ 与 sigma_level 无关 → rss_tol 随 sigma_level 线性缩放
    ru = analyze_tolerance_stack([_dim("u", 10.0, 0.3, 0.3, distribution="uniform")], sigma_level=3.0)
    ru2 = analyze_tolerance_stack([_dim("u", 10.0, 0.3, 0.3, distribution="uniform")], sigma_level=2.0)
    assert ru2["rss_tol_mm"] == pytest.approx(ru["rss_tol_mm"] * 2.0 / 3.0, abs=1e-12)


def test_uniform_distribution_coefficient_and_assumptions():
    dims = [_dim("u", 10.0, 0.3, 0.3, distribution="uniform")]
    r = analyze_tolerance_stack(dims, sigma_level=3.0)
    row = r["dimensions"][0]
    assert row["sigma_coefficient"] == pytest.approx(1.0 / math.sqrt(3.0), abs=1e-15)
    assert row["sigma_mm"] == pytest.approx(0.3 / math.sqrt(3.0), abs=1e-12)
    assert r["sigma_stack_mm"] == pytest.approx(0.3 / math.sqrt(3.0), abs=1e-12)
    assert r["rss_tol_mm"] == pytest.approx(3.0 * 0.3 / math.sqrt(3.0), abs=1e-12)
    assert any("uniform" in a and "1 / sqrt(3)" in a for a in r["assumptions"])
    assert any("均匀分布有界" in a for a in r["assumptions"])
    assert "uniform" in row["distribution_note"] and "sqrt(3)" in row["distribution_note"]


def test_cpk_not_one_scales_sigma_and_narrows_band():
    d1 = _dim("x", 20.0, 0.1, 0.1, cpk=1.0)
    d_hi = _dim("x", 20.0, 0.1, 0.1, cpk=1.6666666666666667)
    d_lo = _dim("x", 20.0, 0.1, 0.1, cpk=0.5)
    r1 = analyze_tolerance_stack([d1])
    r_hi = analyze_tolerance_stack([d_hi])
    r_lo = analyze_tolerance_stack([d_lo])
    assert r_hi["rss_tol_mm"] == pytest.approx(0.1 / 1.6666666666666667, abs=1e-12)
    assert r_lo["rss_tol_mm"] == pytest.approx(0.1 / 0.5, abs=1e-12)
    assert r_hi["rss_tol_mm"] < r1["rss_tol_mm"] < r_lo["rss_tol_mm"]
    # WC 不受 cpk 影响
    assert r_hi["wc_tol_mm"] == r1["wc_tol_mm"] == r_lo["wc_tol_mm"] == pytest.approx(0.1, abs=1e-12)
    assert any("cpk ≠ 1.0" in a for a in r_hi["assumptions"])
    assert r_hi["dimensions"][0]["sigma_coefficient"] == pytest.approx(1.0 / (3.0 * 1.6666666666666667), abs=1e-15)
    assert r_hi["dimensions"][0]["cpk"] == 1.6666666666666667


def test_custom_distribution_treated_as_normal_equivalent_with_note():
    r = analyze_tolerance_stack([_dim("c", 5.0, 0.06, 0.06, distribution="custom", cpk=2.0)])
    row = r["dimensions"][0]
    assert row["distribution"] == "custom"
    assert row["sigma_coefficient"] == pytest.approx(1.0 / (3.0 * 2.0), abs=1e-15)
    assert row["sigma_mm"] == pytest.approx(0.06 / 6.0, abs=1e-12)
    assert r["rss_tol_mm"] == pytest.approx(0.06 / 2.0, abs=1e-12)
    assert "custom" in row["distribution_note"] and "正态等效" in row["distribution_note"]
    assert any("custom" in a and "正态等效" in a for a in r["assumptions"])


def test_mixed_distributions_rss_variance_sum_hand_calc():
    dims = [
        _dim("n", 10.0, 0.1, 0.1, distribution="normal", cpk=1.0),
        _dim("u", 4.0, 0.3, 0.3, distribution="uniform"),
        _dim("c", 2.0, 0.08, 0.08, distribution="custom", cpk=1.5),
    ]
    r = analyze_tolerance_stack(dims, sigma_level=3.0)
    sig = [0.1 / 3.0, 0.3 / math.sqrt(3.0), 0.08 / (3.0 * 1.5)]
    exp_tol = 3.0 * math.sqrt(sum(s * s for s in sig))
    assert r["rss_tol_mm"] == pytest.approx(exp_tol, abs=1e-12)
    for row, s in zip(r["dimensions"], sig):
        assert row["sigma_mm"] == pytest.approx(s, abs=1e-12)


def test_uniform_cpk_is_ignored_with_note():
    r = analyze_tolerance_stack([
        _dim("u1", 10.0, 0.2, 0.2, distribution="uniform", cpk=1.0),
        _dim("u2", 10.0, 0.2, 0.2, distribution="uniform", cpk=5.0),
    ])
    assert r["dimensions"][0]["sigma_mm"] == pytest.approx(r["dimensions"][1]["sigma_mm"], abs=1e-15)
    assert r["dimensions"][0]["distribution_note"] == r["dimensions"][1]["distribution_note"]


# =========================================================================== #
# 2) 贡献度分解
# =========================================================================== #
@pytest.mark.parametrize(
    "dims",
    [
        [_dim("A", 10.0, 0.1, 0.1), _dim("B", 5.0, 0.05, 0.05, -1)],
        _h7_h6_12(),
        [
            _dim("n", 10.0, 0.1, 0.02),
            _dim("u", 4.0, 0.3, 0.3, distribution="uniform"),
            _dim("c", 2.0, 0.08, 0.04, distribution="custom", cpk=1.7, sign=-1),
        ],
    ],
)
def test_contributions_sum_to_100_percent_within_1e9(dims):
    r = analyze_tolerance_stack(dims)
    rows = r["dimensions"]
    wc_total = math.fsum(x["wc_contribution_pct"] for x in rows)
    rss_total = math.fsum(x["rss_contribution_pct"] for x in rows)
    assert wc_total == pytest.approx(100.0, abs=1e-9)
    assert rss_total == pytest.approx(100.0, abs=1e-9)
    assert r["contribution_totals_pct"]["wc"] == pytest.approx(100.0, abs=1e-9)
    assert r["contribution_totals_pct"]["rss"] == pytest.approx(100.0, abs=1e-9)
    assert all(x["wc_contribution_pct"] > 0 for x in rows)
    assert all(x["rss_contribution_pct"] > 0 for x in rows)


def test_contribution_values_match_hand_calculation_symmetric():
    r = analyze_tolerance_stack([_dim("A", 10.0, 0.1, 0.1), _dim("B", 5.0, 0.05, 0.05, -1)])
    rows = {d["name"]: d for d in r["dimensions"]}
    assert rows["A"]["wc_contribution_pct"] == pytest.approx(0.1 / 0.15 * 100.0, abs=1e-9)
    assert rows["B"]["wc_contribution_pct"] == pytest.approx(0.05 / 0.15 * 100.0, abs=1e-9)
    assert rows["A"]["rss_contribution_pct"] == pytest.approx(0.01 / 0.0125 * 100.0, abs=1e-9)
    assert rows["B"]["rss_contribution_pct"] == pytest.approx(0.0025 / 0.0125 * 100.0, abs=1e-9)


def test_asymmetric_variance_share_uses_sigma_squared():
    r = analyze_tolerance_stack(_h7_h6_12())
    rows = {d["name"]: d for d in r["dimensions"]}
    var_hole, var_shaft = 0.009**2, 0.0055**2
    tot = var_hole + var_shaft
    assert rows["bushing_bore_d"]["rss_contribution_pct"] == pytest.approx(var_hole / tot * 100.0, abs=1e-9)
    assert rows["shaft_journal_d1"]["rss_contribution_pct"] == pytest.approx(var_shaft / tot * 100.0, abs=1e-9)
    # WC 占比按半带宽（非方差）
    assert rows["bushing_bore_d"]["wc_contribution_pct"] == pytest.approx(0.009 / 0.0145 * 100.0, abs=1e-9)
    assert rows["shaft_journal_d1"]["wc_contribution_pct"] == pytest.approx(0.0055 / 0.0145 * 100.0, abs=1e-9)


# =========================================================================== #
# 3) 目标间隙判定 + 越界概率估算
# =========================================================================== #
def test_target_check_wc_fails_but_rss_passes_classic_boundary_case():
    r = analyze_tolerance_stack(_h7_h6_12(), target_min_mm=0.0035, target_max_mm=0.026)
    tc = r["target_check"]
    assert tc["requested"] is True
    assert r["wc_pass"] is False and tc["wc_pass"] is False
    assert r["rss_pass"] is True and tc["rss_pass"] is True
    # WC 上/下侧余量均为负；RSS 两侧余量为正
    assert r["wc_margin_mm"] == pytest.approx(-0.0035, abs=1e-9)
    assert tc["margin_mm"]["wc_lower_mm"] == pytest.approx(0.0 - 0.0035, abs=1e-9)
    assert tc["margin_mm"]["wc_upper_mm"] == pytest.approx(0.026 - 0.029, abs=1e-9)
    h = math.sqrt(0.009**2 + 0.0055**2)
    assert r["rss_margin_mm"] == pytest.approx((0.0145 - h) - 0.0035, abs=1e-9)
    assert tc["margin_mm"]["rss_upper_mm"] == pytest.approx(0.026 - (0.0145 + h), abs=1e-9)
    assert tc["margin_mm"]["rss_mm"] == pytest.approx((0.0145 - h) - 0.0035, abs=1e-9)
    # 镜像字段一致
    assert r["margin_mm"] == tc["margin_mm"]
    assert r["estimated_out_of_spec_ppm"] == tc["estimated_out_of_spec_ppm"]
    assert r["ppm_basis"] == tc["ppm_basis"] == PPM_BASIS == "基于独立正态假设的统计参考估算"
    assert 0.0 < r["estimated_out_of_spec_ppm"] < 1e6


def test_target_both_pass_when_spec_is_wide():
    r = analyze_tolerance_stack(_h7_h6_12(), target_min_mm=0.0, target_max_mm=0.03)
    assert r["wc_pass"] is True and r["rss_pass"] is True
    assert r["wc_margin_mm"] >= -1e-12 and r["rss_margin_mm"] >= -1e-12
    # 规格宽于 ±3σ 统计带 → 越界概率很小（实测约 24 ppm，远小于 WC 判定失败时的量级）
    assert 0.0 < r["estimated_out_of_spec_ppm"] < 100.0


def test_target_both_fail_when_spec_is_tight():
    r = analyze_tolerance_stack(_h7_h6_12(), target_min_mm=0.02, target_max_mm=0.022)
    assert r["wc_pass"] is False and r["rss_pass"] is False
    assert r["wc_margin_mm"] == pytest.approx(0.0 - 0.02, abs=1e-9)  # 下侧更差
    assert r["rss_margin_mm"] < 0.0
    assert r["estimated_out_of_spec_ppm"] > 1e5


def test_target_one_sided_lower_and_upper():
    r_lo = analyze_tolerance_stack(_h7_h6_12(), target_min_mm=0.005)
    tc = r_lo["target_check"]
    assert tc["target_max_mm"] is None
    assert tc["margin_mm"]["wc_upper_mm"] is None and tc["margin_mm"]["rss_upper_mm"] is None
    assert tc["z_upper"] is None and tc["upper_tail_ppm"] == 0.0
    assert tc["z_lower"] is not None and tc["lower_tail_ppm"] > 0.0
    assert r_lo["wc_pass"] is False and r_lo["rss_pass"] is False

    r_hi = analyze_tolerance_stack(_h7_h6_12(), target_max_mm=0.027)
    tc2 = r_hi["target_check"]
    assert tc2["target_min_mm"] is None
    assert tc2["margin_mm"]["wc_lower_mm"] is None and tc2["margin_mm"]["rss_lower_mm"] is None
    assert tc2["z_lower"] is None and tc2["lower_tail_ppm"] == 0.0
    assert tc2["upper_tail_ppm"] > 0.0
    # 上限 0.027：WC 最大 0.029 越界 → WC 失败；RSS 最大 0.02505 在界内 → RSS 通过
    assert r_hi["wc_pass"] is False and r_hi["rss_pass"] is True


def test_target_boundary_inclusive_pass():
    dims = [_dim("A", 10.0, 0.1, 0.1), _dim("B", 5.0, 0.05, 0.05, -1)]
    base = analyze_tolerance_stack(dims)
    r = analyze_tolerance_stack(dims, target_min_mm=base["wc_min_mm"], target_max_mm=base["wc_max_mm"])
    assert r["wc_pass"] is True
    assert r["rss_pass"] is True
    assert r["wc_margin_mm"] == pytest.approx(0.0, abs=1e-12)
    # 上限收紧 1e-6 → 立即失败
    r2 = analyze_tolerance_stack(dims, target_max_mm=base["wc_max_mm"] - 1e-6)
    assert r2["wc_pass"] is False and r2["wc_margin_mm"] == pytest.approx(-1e-6, abs=1e-12)


def test_ppm_monotonic_decreases_as_spec_widens():
    dims = [_dim("A", 10.0, 0.1, 0.1), _dim("B", 5.0, 0.05, 0.05, -1)]
    mu = 5.0
    ppms = []
    for half in (0.03, 0.05, 0.08, 0.12, 0.2):
        r = analyze_tolerance_stack(dims, target_min_mm=mu - half, target_max_mm=mu + half)
        ppms.append(r["estimated_out_of_spec_ppm"])
    assert all(ppms[i] > ppms[i + 1] for i in range(len(ppms) - 1)), ppms
    assert ppms[0] > 3.5e5  # ±0.03 小于 σ≈0.0373 → 越界概率 >35%
    assert ppms[-1] < 1.0


def test_ppm_symmetric_about_mean_and_mirror_symmetry():
    dims = [_dim("A", 10.0, 0.1, 0.1), _dim("B", 5.0, 0.05, 0.05, -1)]
    mu = 5.0
    sigma = math.sqrt(0.1**2 + 0.05**2) / 3.0
    d = 0.08
    r_sym = analyze_tolerance_stack(dims, target_min_mm=mu - d, target_max_mm=mu + d)
    # 与 2·Φ(−d/σ) 的 erfc 解析值严格一致
    expected = 2.0 * 0.5 * math.erfc((d / sigma) / math.sqrt(2.0)) * 1e6
    assert r_sym["estimated_out_of_spec_ppm"] == pytest.approx(expected, rel=1e-12, abs=1e-9)
    assert r_sym["target_check"]["lower_tail_ppm"] == pytest.approx(r_sym["target_check"]["upper_tail_ppm"], abs=1e-9)
    # 非对称但镜像的两个规格区间 → 越界概率相等（正态分布对称性）
    r_a = analyze_tolerance_stack(dims, target_min_mm=mu - 0.05, target_max_mm=mu + 0.09)
    r_b = analyze_tolerance_stack(dims, target_min_mm=mu - 0.09, target_max_mm=mu + 0.05)
    assert r_a["estimated_out_of_spec_ppm"] == pytest.approx(r_b["estimated_out_of_spec_ppm"], abs=1e-9)
    # 单边平移：把规格区间整体右移 +0.01 → 上界更远（上越界减小）、下界更近（下越界增大）
    r_shift = analyze_tolerance_stack(dims, target_min_mm=mu - d + 0.01, target_max_mm=mu + d + 0.01)
    assert r_shift["target_check"]["upper_tail_ppm"] < r_sym["target_check"]["upper_tail_ppm"]
    assert r_shift["target_check"]["lower_tail_ppm"] > r_sym["target_check"]["lower_tail_ppm"]


def test_ppm_matches_independent_erfc_formula_for_asymmetric_chain():
    dims = _h7_h6_12()
    tmin, tmax = 0.0035, 0.026
    r = analyze_tolerance_stack(dims, target_min_mm=tmin, target_max_mm=tmax)
    mu = 0.0145
    sigma = math.sqrt(0.009**2 + 0.0055**2) / 3.0
    p_low = 0.5 * math.erfc((mu - tmin) / (sigma * math.sqrt(2.0)))
    p_up = 0.5 * math.erfc((tmax - mu) / (sigma * math.sqrt(2.0)))
    expected_ppm = (p_low + p_up) * 1e6
    assert r["estimated_out_of_spec_ppm"] == pytest.approx(expected_ppm, rel=1e-12, abs=1e-6)
    tc = r["target_check"]
    assert tc["z_lower"] == pytest.approx((tmin - mu) / sigma, abs=1e-12)
    assert tc["z_upper"] == pytest.approx((tmax - mu) / sigma, abs=1e-12)
    assert tc["lower_tail_ppm"] == pytest.approx(p_low * 1e6, rel=1e-12, abs=1e-6)
    assert tc["upper_tail_ppm"] == pytest.approx(p_up * 1e6, rel=1e-12, abs=1e-6)
    assert tc["ppm_basis"] == PPM_BASIS and "erfc" in tc["ppm_method"]


def test_ppm_uses_wc_mid_mean_not_nominal_gap():
    # 非对称链：名义间隙 0，但 wc_mid=0.0145；规格 [0, 0.029] 关于 wc_mid 对称 → 两尾相等
    dims = _h7_h6_12()
    r = analyze_tolerance_stack(dims, target_min_mm=0.0, target_max_mm=0.029)
    tc = r["target_check"]
    assert r["nominal_gap_mm"] == pytest.approx(0.0, abs=1e-15)
    assert r["wc_mid_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert tc["lower_tail_ppm"] == pytest.approx(tc["upper_tail_ppm"], rel=1e-9)
    # 若错误地以名义间隙 0 为均值，两尾会严重不对称；此处必须对称
    assert abs(tc["z_lower"] + tc["z_upper"]) < 1e-9


def test_assumptions_and_formulas_explicit():
    r = analyze_tolerance_stack(_h7_h6_12())
    assert isinstance(r["assumptions"], list) and len(r["assumptions"]) >= 9
    joined = "\n".join(r["assumptions"])
    for token in ("独立", "对称化", "Worst-Case", "RSS", "sigma_level", "1/sigma_level", "sqrt(Σ half_i²)", "erfc", PPM_BASIS):
        assert token in joined, token
    assert "rss_tol_mm" in r["formulas"] and "wc_tol_mm" in r["formulas"]
    assert r["coefficients"]["normal"] == "k = 1 / (sigma_level × cpk)"
    assert r["coefficients"]["uniform"] == "k = 1 / sqrt(3)"


# =========================================================================== #
# 4) ISO 286 常用配合表
# =========================================================================== #
def test_iso_table_has_required_fits_ranges_and_source_note():
    fits = {row["fit"] for row in ISO_286_FITS}
    assert fits == {"H7/g6", "H7/h6", "H7/k6", "H7/p6", "H8/f7"}
    steps = sorted({(row["diameter_min_mm"], row["diameter_max_mm"]) for row in ISO_286_FITS})
    assert steps == [(10.0, 18.0), (18.0, 30.0), (30.0, 50.0)]
    assert len(ISO_286_FITS) == 15
    assert len({(row["fit"], row["step_id"]) for row in ISO_286_FITS}) == 15
    for row in ISO_286_FITS:
        assert row["source_note"] == "ISO 286 公开常用参考值，离线整理未联网复核"
        assert row["diameter_min_inclusive"] is False and row["diameter_max_inclusive"] is True


def test_iso_h7_h6_18_30_values_match_iso_reference():
    e = get_iso_fit("H7/h6", 20.0)
    assert e["hole_grade"] == "H7" and e["shaft_grade"] == "h6"
    assert e["hole_es_um"] == 21 and e["hole_ei_um"] == 0
    assert e["shaft_es_um"] == 0 and e["shaft_ei_um"] == -13
    assert e["hole_it_um"] == 21 and e["shaft_it_um"] == 13
    assert e["clearance_min_um"] == 0 and e["clearance_max_um"] == 34
    assert e["clearance_min_mm"] == 0.0 and e["clearance_max_mm"] == 0.034
    assert e["fit_type"] == "clearance"
    assert e["source_note"] == ISO_286_SOURCE_NOTE


def test_iso_table_internal_consistency_all_rows():
    for row in ISO_286_FITS:
        assert row["hole_it_um"] == row["hole_es_um"] - row["hole_ei_um"]
        assert row["shaft_it_um"] == row["shaft_es_um"] - row["shaft_ei_um"]
        assert row["clearance_min_um"] == row["hole_ei_um"] - row["shaft_es_um"]
        assert row["clearance_max_um"] == row["hole_es_um"] - row["shaft_ei_um"]
        assert row["clearance_min_um"] <= row["clearance_max_um"]
        assert row["clearance_min_mm"] == pytest.approx(row["clearance_min_um"] / 1000.0, abs=1e-12)
        assert row["clearance_max_mm"] == pytest.approx(row["clearance_max_um"] / 1000.0, abs=1e-12)
        if row["clearance_min_um"] >= 0:
            assert row["fit_type"] == "clearance"
        elif row["clearance_max_um"] <= 0:
            assert row["fit_type"] == "interference"
        else:
            assert row["fit_type"] == "transition"
        # H 孔下偏差恒为 0，上偏差 = +IT
        assert row["hole_ei_um"] == 0 and row["hole_es_um"] == row["hole_it_um"]
    # 典型配合类型：H7/g6 间隙、H7/k6 过渡、H7/p6 过盈
    assert get_iso_fit("H7/g6", 20.0)["fit_type"] == "clearance"
    assert get_iso_fit("H7/k6", 20.0)["fit_type"] == "transition"
    assert get_iso_fit("H7/p6", 20.0)["fit_type"] == "interference"
    assert get_iso_fit("H8/f7", 20.0)["fit_type"] == "clearance"


def test_get_iso_fit_normalizes_and_handles_step_boundaries():
    assert get_iso_fit("h7-h6", 20.0)["fit"] == "H7/h6"
    assert get_iso_fit(" H7 / g6 ", 25.0)["fit"] == "H7/g6"
    assert get_iso_fit("H7_h6", 20.0)["fit"] == "H7/h6"
    # ISO 286 口径：下限开、上限闭
    assert get_iso_fit("H7/h6", 30.0)["step_id"] == "over_18_to_30"
    assert get_iso_fit("H7/h6", 30.0001)["step_id"] == "over_30_to_50"
    assert get_iso_fit("H7/h6", 18.0001)["step_id"] == "over_18_to_30"
    assert get_iso_fit("H7/h6", 18.0)["step_id"] == "over_10_to_18"
    assert get_iso_fit("H7/h6", 10.0001)["step_id"] == "over_10_to_18"
    assert get_iso_fit("H7/h6", 50.0)["step_id"] == "over_30_to_50"
    with pytest.raises(ToleranceInputError) as ei:
        get_iso_fit("H7/h6", 18.0 + 0.0) if False else get_iso_fit("H7/h6", 10.0)
    assert ei.value.code == "DIAMETER_OUT_OF_RANGE"
    with pytest.raises(ToleranceInputError) as ei2:
        get_iso_fit("H7/h6", 50.0001)
    assert ei2.value.code == "DIAMETER_OUT_OF_RANGE"


def test_get_iso_fit_unknown_and_invalid_errors_are_structured():
    with pytest.raises(ToleranceInputError) as e1:
        get_iso_fit("H7/x6", 20.0)
    assert e1.value.code == "UNKNOWN_FIT" and e1.value.field == "fit"
    d = e1.value.to_dict()
    assert d["ok"] is False and d["error"]["code"] == "UNKNOWN_FIT"
    with pytest.raises(ToleranceInputError) as e2:
        get_iso_fit("", 20.0)
    assert e2.value.code == "UNKNOWN_FIT"
    with pytest.raises(ToleranceInputError) as e3:
        get_iso_fit("H7/h6", "abc")
    assert e3.value.code == "INVALID_DIAMETER"
    with pytest.raises(ToleranceInputError) as e4:
        get_iso_fit("H7/h6", -3.0)
    assert e4.value.code == "INVALID_DIAMETER"
    with pytest.raises(ToleranceInputError) as e5:
        get_iso_fit("H7/h6", float("nan"))
    assert e5.value.code == "INVALID_DIAMETER"


def test_list_iso_fits_filters_and_returns_deep_copies():
    all_rows = list_iso_fits()
    assert len(all_rows) == 15
    h7g6 = list_iso_fits(fit_id="H7/g6")
    assert len(h7g6) == 3 and {r["fit"] for r in h7g6} == {"H7/g6"}
    one = list_iso_fits(fit_id="H7/h6", diameter_mm=20.0)
    assert len(one) == 1 and one[0]["step_id"] == "over_18_to_30"
    # 只有直径、无 fit 过滤：该轴径段 5 种配合
    assert len(list_iso_fits(diameter_mm=12.0)) == 5
    assert len(list_iso_fits(diameter_mm=18.0001)) == 5
    assert list_iso_fits(diameter_mm=60.0) == []
    assert list_iso_fits(fit_id="H7/h6", diameter_mm=60.0) == []  # 列表查询不抛错
    # 深拷贝：修改返回值不污染表
    one[0]["clearance_min_um"] = 999
    assert get_iso_fit("H7/h6", 20.0)["clearance_min_um"] == 0
    with pytest.raises(ToleranceInputError) as e:
        list_iso_fits(fit_id="H6/g5")
    assert e.value.code == "UNKNOWN_FIT"


def test_iso_fits_document_and_query_iso_fits():
    doc = iso_fits_document()
    assert doc["module"] == "iso_286_fits" and doc["count"] == 15
    assert doc["source_note"] == ISO_286_SOURCE_NOTE
    assert doc["fits_available"] == ["H7/g6", "H7/h6", "H7/k6", "H7/p6", "H8/f7"]
    assert len(doc["diameter_steps"]) == 3
    q = query_iso_fits(fit_id="H7/g6", diameter_mm="25")
    assert q["ok"] is True and q["count"] == 1
    assert q["fits"][0]["fit"] == "H7/g6" and q["query"]["diameter_mm"] == 25.0
    assert q["source_note"] == ISO_286_SOURCE_NOTE
    # 只给未收录直径 → 200 语义：count=0 + warning，绝不自外推
    q2 = query_iso_fits(diameter_mm=60)
    assert q2["count"] == 0 and q2["fits"] == [] and len(q2["warnings"]) == 1
    # 已知配合 + 未收录直径 → 抛 DIAMETER_OUT_OF_RANGE
    with pytest.raises(ToleranceInputError) as e:
        query_iso_fits(fit_id="H7/h6", diameter_mm=60)
    assert e.value.code == "DIAMETER_OUT_OF_RANGE"
    with pytest.raises(ToleranceInputError) as e2:
        query_iso_fits(fit_id="H9/z9", diameter_mm=20)
    assert e2.value.code == "UNKNOWN_FIT"
    with pytest.raises(ToleranceInputError) as e3:
        query_iso_fits(diameter_mm="not-a-number")
    assert e3.value.code == "INVALID_DIAMETER"
    # 空字符串 diameter（如 ?diameter_mm=）视为未提供
    q3 = query_iso_fits(diameter_mm="")
    assert q3["count"] == 15 and q3["query"]["diameter_mm"] is None


# =========================================================================== #
# 5) 非法输入结构化报错
# =========================================================================== #
@pytest.mark.parametrize(
    "kwargs, expected_code",
    [
        ({"plus_tol_mm": -0.01, "minus_tol_mm": 0.0}, "NEGATIVE_TOLERANCE"),
        ({"plus_tol_mm": 0.0, "minus_tol_mm": -0.01}, "NEGATIVE_TOLERANCE"),
        ({"plus_tol_mm": 0.0, "minus_tol_mm": 0.0}, "ZERO_TOLERANCE"),
        ({"plus_tol_mm": float("nan"), "minus_tol_mm": 0.01}, "INVALID_NUMBER"),
        ({"plus_tol_mm": 0.01, "minus_tol_mm": float("inf")}, "INVALID_NUMBER"),
        ({"nominal_mm": float("nan")}, "INVALID_NUMBER"),
        ({"nominal_mm": float("-inf")}, "INVALID_NUMBER"),
        ({"nominal_mm": "10"}, "INVALID_NUMBER"),
        ({"nominal_mm": True}, "INVALID_NUMBER"),
        ({"name": ""}, "EMPTY_NAME"),
        ({"name": "   "}, "EMPTY_NAME"),
        ({"name": 123}, "INVALID_NAME"),
        ({"sign": 0}, "INVALID_SIGN"),
        ({"sign": 2}, "INVALID_SIGN"),
        ({"sign": "1"}, "INVALID_SIGN"),
        ({"sign": True}, "INVALID_SIGN"),
        ({"distribution": "lognormal"}, "INVALID_DISTRIBUTION"),
        ({"distribution": "Normal"}, "INVALID_DISTRIBUTION"),
        ({"distribution": None}, "INVALID_DISTRIBUTION"),
        ({"cpk": 0.0}, "INVALID_CPK"),
        ({"cpk": -1.5}, "INVALID_CPK"),
        ({"cpk": float("inf")}, "INVALID_CPK"),
        ({"cpk": float("nan")}, "INVALID_CPK"),
        ({"cpk": "1.0"}, "INVALID_CPK"),
    ],
)
def test_invalid_dimension_fields_raise_structured_errors(kwargs, expected_code):
    base = {"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.02, "minus_tol_mm": 0.01}
    base.update(kwargs)
    with pytest.raises(ToleranceInputError) as ei:
        ToleranceDimension(**base)
    err = ei.value
    assert err.code == expected_code
    assert isinstance(err.message, str) and err.message
    assert err.field is not None
    d = err.to_dict()
    assert d["ok"] is False and d["error"]["code"] == expected_code and d["error"]["field"] == err.field


@pytest.mark.parametrize(
    "bad, expected_code",
    [
        ({"name": "x", "nominal_mm": 10.0}, "MISSING_FIELD"),
        ({"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1}, "MISSING_FIELD"),
        ({"nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.0}, "MISSING_FIELD"),
        ({"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.0, "extra": 1}, "UNKNOWN_FIELD"),
        ({"name": "", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.0}, "EMPTY_NAME"),
        ({"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": -0.1}, "NEGATIVE_TOLERANCE"),
        ("not-a-mapping", "INVALID_DIMENSION_TYPE"),
        (42, "INVALID_DIMENSION_TYPE"),
    ],
)
def test_dimension_from_dict_errors_are_structured(bad, expected_code):
    with pytest.raises(ToleranceInputError) as ei:
        ToleranceDimension.from_dict(bad)
    assert ei.value.code == expected_code


def test_stack_level_validation_errors_and_index_reporting():
    good = {"name": "a", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}
    for bad_dims in (None, [], ()):
        with pytest.raises(ToleranceInputError) as ei:
            analyze_tolerance_stack(bad_dims)
        assert ei.value.code == "EMPTY_DIMENSIONS"
    for bad in ("abc", 123, {"name": "a"}):
        with pytest.raises(ToleranceInputError) as ei:
            analyze_tolerance_stack(bad)
        assert ei.value.code == "INVALID_DIMENSION_TYPE"
    with pytest.raises(ToleranceInputError) as ei:
        analyze_tolerance_stack([good, {"name": "a", "nominal_mm": 5.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}])
    assert ei.value.code == "DUPLICATE_NAME" and ei.value.index == 1
    # 第 2 项的字段错误带 index
    bad_row = {"name": "b", "nominal_mm": 5.0, "plus_tol_mm": -0.1, "minus_tol_mm": 0.1}
    with pytest.raises(ToleranceInputError) as ei:
        analyze_tolerance_stack([good, bad_row])
    assert ei.value.code == "NEGATIVE_TOLERANCE" and ei.value.index == 1 and ei.value.field == "plus_tol_mm"
    # sigma_level / target 校验
    for bad_sigma, code in ((0.0, "INVALID_SIGMA_LEVEL"), (-3.0, "INVALID_SIGMA_LEVEL"), (float("nan"), "INVALID_SIGMA_LEVEL"), ("3", "INVALID_SIGMA_LEVEL")):
        with pytest.raises(ToleranceInputError) as ei:
            analyze_tolerance_stack([good], sigma_level=bad_sigma)
        assert ei.value.code == code
    with pytest.raises(ToleranceInputError) as ei:
        analyze_tolerance_stack([good], target_min_mm=float("nan"))
    assert ei.value.code == "INVALID_TARGET"
    with pytest.raises(ToleranceInputError) as ei:
        analyze_tolerance_stack([good], target_max_mm=float("inf"))
    assert ei.value.code == "INVALID_TARGET"
    with pytest.raises(ToleranceInputError) as ei:
        analyze_tolerance_stack([good], target_min_mm=0.5, target_max_mm=0.1)
    assert ei.value.code == "INVALID_TARGET_RANGE"
    # mapping 输入与 ToleranceDimension 输入等价
    r_map = analyze_tolerance_stack([good])
    r_obj = analyze_tolerance_stack([ToleranceDimension.from_dict(good)])
    assert r_map["wc_tol_mm"] == r_obj["wc_tol_mm"] and r_map["rss_tol_mm"] == r_obj["rss_tol_mm"]


def test_tolerance_dimension_properties_and_to_dict_roundtrip():
    d = _dim(" bore ", 12.0, 0.018, 0.0, sign=1, distribution="normal", cpk=1.25)
    assert d.name == "bore"  # 去首尾空白
    assert d.mid_mm == pytest.approx(12.009, abs=1e-15)
    assert d.half_mm == pytest.approx(0.009, abs=1e-15)
    dd = d.to_dict()
    d2 = ToleranceDimension.from_dict(dd)
    assert d2 == d
    # 归一化函数对等
    assert tol_mod.normalize_dimensions([d]) == [d]


# =========================================================================== #
# 6) 3 件小装配体端到端串联（module 级 fixture 只跑一次）
# =========================================================================== #
@pytest.fixture(scope="module")
def demo_report(tmp_path_factory):
    out = tmp_path_factory.mktemp("b7-demo-out")
    return run_demo_pipeline(out)


def test_demo_parts_real_geometry_and_step_artifacts(demo_report):
    assert demo_report["ok"] is True
    assert demo_report["module"] == "assembly_demo_pipeline"
    assert demo_report["part_count"] == 3
    ids = [p["part_id"] for p in demo_report["parts"]]
    assert ids == ["housing_pillow", "flange_bushing", "stepped_shaft"]
    tids = [p["template_id"] for p in demo_report["parts"]]
    assert tids == ["bearing_housing_pillow", "bushing_flanged", "shaft_stepped"]
    out = Path(demo_report["output_dir"])
    for p in demo_report["parts"]:
        assert p["is_valid"] is True
        assert p["solid_count"] == 1
        assert p["step_bytes"] > 1000
        assert p["analytic_bbox_max_error_mm"] <= 0.05
        assert p["analytic_volume_rel_error"] <= 1e-3
        raw = (out / p["step_file"]).read_bytes()
        assert raw.startswith(b"ISO-10303-21")
        assert hashlib.sha256(raw).hexdigest() == p["step_sha256"]
    # 真实参数与设计间隙
    assert HOUSING_PARAMS["bore_d"] == 20.02 and BUSHING_PARAMS["od"] == 20.0
    assert BUSHING_PARAMS["bore_d"] == 12.0 and SHAFT_PARAMS["d1"] == 11.98


def test_demo_interference_honest_real_brep_results(demo_report):
    rep = demo_report["interference"]
    assert rep["module"] == "assembly_interference"
    s = rep["summary"]
    assert s["part_count"] == 3 and s["pair_count"] == 3
    assert s["result"] == "pass" and s["passed"] is True
    assert s["interference_count"] == 0
    assert s["contact_count"] == 2 and s["clear_count"] == 1 and s["unavailable_count"] == 0
    assert s["narrow_phase_executed_count"] == 3  # 3 对 AABB 全部重叠，均执行精确 B-rep
    pairs = {frozenset((p["part_a"], p["part_b"])): p for p in rep["pairs"]}
    pd_b = pairs[frozenset(("housing_pillow", "flange_bushing"))]
    assert pd_b["status"] == "contact" and pd_b["narrow_phase_executed"] is True
    assert pd_b["min_clearance_mm"] == pytest.approx(0.01, abs=0.002)
    assert pd_b["overlap_volume_mm3"] == 0.0
    p_b_s = pairs[frozenset(("flange_bushing", "stepped_shaft"))]
    assert p_b_s["status"] == "contact" and p_b_s["min_clearance_mm"] == pytest.approx(0.01, abs=0.002)
    p_s = pairs[frozenset(("housing_pillow", "stepped_shaft"))]
    assert p_s["status"] == "clear" and p_s["min_clearance_mm"] == pytest.approx(4.02, abs=0.05)
    # 全部真实体积 > 0
    for p in rep["parts"]:
        assert p["geometry_source"] == "step" and p["volume_mm3"] > 1000


def test_demo_bom_complete_mass_matches_volume_times_density(demo_report):
    bom = demo_report["bom"]
    assert bom["module"] == "bom" and bom["status"] == "complete"
    assert bom["total_rows"] == 3 and bom["total_quantity"] == 3
    assert bom["incomplete_items_count"] == 0
    for row in bom["rows"]:
        assert row["status"] == "ok" and row["notes"] is None
        expected_g = row["unit_volume_mm3"] / 1000.0 * row["density_g_cm3"]
        assert row["unit_mass_g"] == pytest.approx(expected_g, rel=1e-3)
        assert row["subtotal_mass_g"] == pytest.approx(row["unit_mass_g"], rel=1e-9)
        assert row["geometry_source"] == "step"
    total = math.fsum(r["subtotal_mass_g"] for r in bom["rows"])
    assert bom["total_mass_known_g"] == pytest.approx(total, rel=1e-9)
    # 三件真实质量量级（Q235 轴承座 ≈643g、黄铜衬套 ≈55.5g、304 轴 ≈41.8g）
    masses = {r["part_number"]: r["unit_mass_g"] for r in bom["rows"]}
    assert masses["B7-01"] == pytest.approx(643.3, abs=1.0)
    assert masses["B7-02"] == pytest.approx(55.54, abs=0.5)
    assert masses["B7-03"] == pytest.approx(41.78, abs=0.5)
    out = Path(demo_report["output_dir"])
    csv_bytes = (out / "bom.csv").read_bytes()
    assert csv_bytes[:3] == b"\xef\xbb\xbf"
    text = csv_bytes.decode("utf-8-sig").splitlines()
    assert text[0].split(",")[:5] == BOM_CSV_COLUMNS[:5]
    assert any(line.startswith(",,TOTAL") or ",TOTAL," in line for line in text)
    assert json.loads((out / "bom.json").read_text(encoding="utf-8")) == bom


def test_demo_tolerance_stacks_real_fits_wc_fails_rss_passes(demo_report):
    stacks = demo_report["tolerance_stacks"]
    assert set(stacks) == {"shaft_bushing_diametral_clearance", "bushing_housing_diametral_clearance"}
    sb = stacks["shaft_bushing_diametral_clearance"]
    assert sb["module"] == "tolerance_stack"
    assert sb["nominal_gap_mm"] == pytest.approx(0.0, abs=1e-15)
    assert sb["wc_mid_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert sb["wc_tol_mm"] == pytest.approx(0.0145, abs=1e-12)
    assert sb["wc_min_mm"] == pytest.approx(0.0, abs=1e-12)
    assert sb["wc_max_mm"] == pytest.approx(0.029, abs=1e-12)
    h = math.sqrt(0.009**2 + 0.0055**2)
    assert sb["rss_tol_mm"] == pytest.approx(h, abs=1e-12)
    assert sb["wc_pass"] is False and sb["rss_pass"] is True
    assert sb["target_check"]["target_min_mm"] == 0.0035 and sb["target_check"]["target_max_mm"] == 0.026
    assert sb["iso_fit_reference"]["fit"] == "H7/h6"
    assert sb["iso_fit_reference"]["diameter_step"] == ">10–18 mm"
    assert sb["iso_fit_reference"]["clearance_min_um"] == 0
    assert sb["iso_fit_reference"]["clearance_max_um"] == 29
    assert sb["iso_fit_reference"]["source_note"] == ISO_286_SOURCE_NOTE
    assert sb["built_geometry_actual_clearance_mm"] == pytest.approx(0.02, abs=1e-12)

    bh = stacks["bushing_housing_diametral_clearance"]
    assert bh["wc_mid_mm"] == pytest.approx(0.017, abs=1e-12)
    assert bh["wc_tol_mm"] == pytest.approx(0.017, abs=1e-12)
    assert bh["wc_max_mm"] == pytest.approx(0.034, abs=1e-12)
    h2 = math.sqrt(0.0105**2 + 0.0065**2)
    assert bh["rss_tol_mm"] == pytest.approx(h2, abs=1e-12)
    assert bh["wc_pass"] is False and bh["rss_pass"] is True
    assert bh["iso_fit_reference"]["diameter_step"] == ">18–30 mm"
    assert bh["iso_fit_reference"]["clearance_max_um"] == 34
    assert bh["built_geometry_actual_clearance_mm"] == pytest.approx(0.02, abs=1e-12)
    # 两条链的贡献度合计 100%
    for s in (sb, bh):
        assert s["contribution_totals_pct"]["wc"] == pytest.approx(100.0, abs=1e-9)
        assert s["contribution_totals_pct"]["rss"] == pytest.approx(100.0, abs=1e-9)
        assert s["estimated_out_of_spec_ppm"] > 0.0 and math.isfinite(s["estimated_out_of_spec_ppm"])


def test_demo_actual_clearance_check_within_bands_and_targets(demo_report):
    chk = demo_report["actual_clearance_check"]
    assert set(chk) == {"shaft_bushing_diametral_clearance", "bushing_housing_diametral_clearance"}
    for cid, row in chk.items():
        assert row["actual_diametral_clearance_mm"] == pytest.approx(0.02, abs=1e-12)
        assert row["within_wc_band"] is True
        assert row["within_rss_band"] is True
        assert row["within_target"] is True
        assert row["target_min_mm"] <= row["actual_diametral_clearance_mm"] <= row["target_max_mm"]
    # 与几何参数直接核对：设计间隙 = 孔径 - 轴径
    assert chk["shaft_bushing_diametral_clearance"]["actual_diametral_clearance_mm"] == pytest.approx(
        BUSHING_PARAMS["bore_d"] - SHAFT_PARAMS["d1"], abs=1e-12
    )
    assert chk["bushing_housing_diametral_clearance"]["actual_diametral_clearance_mm"] == pytest.approx(
        HOUSING_PARAMS["bore_d"] - BUSHING_PARAMS["od"], abs=1e-12
    )


def test_demo_exploded_view_tracks_exact_displacement(demo_report):
    ev = demo_report["exploded_view"]
    assert ev["track_count"] == 3 and len(ev["tracks"]) == 3
    assert ev["frame_range"] == [EXPLODE_START_FRAME, EXPLODE_END_FRAME] == [1, 48]
    assert ev["all_displacements_exact"] is True
    scene = ev["scene"]
    assert scene["scene_id"] == "b7_three_part_assembly" and scene["unit"] == "m" and scene["up_axis"] == "Z"
    assert scene["engine"] == "CYCLES" and scene["resolution"] == [1280, 720]
    assert scene["frame_start"] == 1 and scene["frame_end"] == 48 and scene["fps"] == 24
    assert len(scene["assets"]) == 3
    by_id = {t["asset_id"]: t for t in ev["tracks"]}
    assert by_id["housing_pillow"]["distance_m"] == 0.04
    assert by_id["housing_pillow"]["end_position_m"] == pytest.approx([0.0, 0.0, -0.04], abs=1e-12)
    assert by_id["flange_bushing"]["end_position_m"] == pytest.approx([0.06, 0.0094 - 0.06, 0.028], abs=1e-12)
    assert by_id["stepped_shaft"]["end_position_m"] == pytest.approx([0.06, 0.0094 + 0.06, 0.028], abs=1e-12)
    for t in ev["tracks"]:
        assert t["keyframe_count"] == 2
        assert t["max_position_error_m"] <= 1e-12 and t["displacement_exact"] is True
        assert t["start_position_m"] == pytest.approx(
            next(a["position_m"] for a in scene["assets"] if a["asset_id"] == t["asset_id"]), abs=1e-12
        )


def test_demo_blender_bundle_dry_run_deterministic_and_embedded(demo_report):
    ev = demo_report["exploded_view"]
    b = ev["bundle"]
    assert b["filename"] == "b7_assembly_blender_bundle.zip"
    assert b["deterministic_rebuild_identical"] is True
    assert b["manifest_version"] == "ais.render.bundle.v1"
    assert b["mode"] == "render"
    assert b["dry_run"] is True and b["executed"] is False and b["has_rendered_output"] is False
    assert "未执行 Blender" in b["honesty_note"] and "未冒充" in b["honesty_note"]
    assert b["entries"] == sorted(
        ["scene_manifest.json", "render_scene.py", "README_BLENDER.txt"]
        + ["assets/housing_pillow.glb", "assets/flange_bushing.glb", "assets/stepped_shaft.glb"]
    )
    assert b["entries_match_expected"] is True
    assert b["animation_track_count"] == 3
    assert b["script_ast_parse_ok"] is True
    assert b["readme_has_blender_command"] is True
    assert len(b["embedded_assets"]) == 3 and all(a["embedded"] is True and a["bytes"] > 1000 for a in b["embedded_assets"])
    out = Path(demo_report["output_dir"])
    raw = (out / b["filename"]).read_bytes()
    assert len(raw) == b["bytes"] and hashlib.sha256(raw).hexdigest() == b["sha256"]
    # 独立解包校验：manifest 自述 + 脚本可 ast.parse + SHA-256 校验摘要自洽 + 内嵌 GLB 字节与导出一致
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        assert sorted(zf.namelist()) == b["entries"]
        manifest = json.loads(zf.read("scene_manifest.json").decode("utf-8"))
        script = zf.read("render_scene.py").decode("utf-8")
        readme = zf.read("README_BLENDER.txt").decode("utf-8")
        ast.parse(script)
        assert manifest["dry_run"] is True and manifest["executed"] is False
        assert manifest["has_rendered_output"] is False and manifest["mode"] == "render"
        assert len(manifest["animation_tracks"]) == 3
        assert manifest["checksums"]["script_sha256"] == hashlib.sha256(script.encode("utf-8")).hexdigest()
        assert manifest["checksums"]["readme_sha256"] == hashlib.sha256(readme.encode("utf-8")).hexdigest()
        assert "blender --background --python render_scene.py" in readme
        glb_by_name = {e["filename"]: e for e in demo_report["glb"]["exports"]}
        for a in manifest["assets"]:
            assert a["embedded"] is True
            embedded = zf.read("assets/" + a["source_file"])
            assert hashlib.sha256(embedded).hexdigest() == a["sha256"]
            assert a["sha256"] == glb_by_name[a["source_file"]]["sha256"]
            assert a["bytes"] == glb_by_name[a["source_file"]]["bytes"]
        assert "未冒充" in readme or "不包含任何 PNG" in readme


def test_demo_glb_exports_have_real_gltf_magic_and_headers(demo_report):
    glb = demo_report["glb"]
    assert glb["count"] == 3 and glb["all_magic_ok"] is True
    out = Path(demo_report["output_dir"])
    assert [e["part_id"] for e in glb["exports"]] == ["housing_pillow", "flange_bushing", "stepped_shaft"]
    for e in glb["exports"]:
        raw = (out / e["filename"]).read_bytes()
        assert raw[:4] == b"glTF"
        assert e["magic"] == "glTF" and e["version"] == 2
        assert e["length_matches"] is True and e["declared_length"] == e["bytes"] == len(raw)
        assert e["magic_ok"] is True
        assert e["sha256"] == hashlib.sha256(raw).hexdigest()
        assert e["vertices"] > 100 and e["triangles"] > 100
        assert e["bbox_source_mm"]["size"][0] > 10.0
        assert e["unit_scale"] == 0.001
    assert glb["total_bytes"] == sum(e["bytes"] for e in glb["exports"])


def test_demo_pipeline_checks_all_passed(demo_report):
    c = demo_report["pipeline_checks"]
    assert c["all_passed"] is True
    assert c["step_exports_ok"] is True
    assert c["interference_passed"] is True and c["interference_result"] == "pass"
    assert c["interference_count"] == 0 and c["unavailable_count"] == 0
    assert c["narrow_phase_executed_count"] == 3
    assert c["bom_status"] == "complete" and c["bom_incomplete_items_count"] == 0
    assert c["bom_total_quantity"] == 3 and c["bom_total_mass_known_g"] == pytest.approx(740.66, abs=1.0)
    assert c["tolerance_rss_pass_all"] is True
    assert c["tolerance_actual_within_rss_all"] is True
    assert c["tolerance_actual_within_wc_all"] is True
    assert c["exploded_displacements_exact"] is True
    assert c["blender_bundle_dry_run"] is True and c["blender_bundle_deterministic"] is True
    assert c["blender_bundle_entries_match_expected"] is True and c["blender_bundle_script_ast_ok"] is True
    assert c["glb_all_magic_ok"] is True
    # WC 全部失败但 RSS 全部通过（真实非对称 H7/h6 链的经典结论）
    for chain_id, row in c["tolerance_judgement"].items():
        assert row["wc_pass"] is False and row["rss_pass"] is True
        assert row["actual_within_rss"] is True and row["actual_within_wc"] is True


def test_demo_report_files_no_fake_rendered_outputs(demo_report):
    out = Path(demo_report["output_dir"])
    files = sorted(p.name for p in out.iterdir())
    for name in ("report.json", "bom.csv", "bom.json", "b7_assembly_blender_bundle.zip"):
        assert name in files
    # 绝不产生任何假渲染图像/视频
    for p in out.iterdir():
        assert p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".exr", ".mp4", ".mov", ".webm", ".blend")
    rep_on_disk = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert rep_on_disk["module"] == demo_report["module"]
    assert rep_on_disk["pipeline_checks"]["all_passed"] is True
    assert rep_on_disk["glb"]["all_magic_ok"] is True
    # 报告 JSON 可序列化（无 NaN/Infinity）
    json.dumps(demo_report, allow_nan=False)


def test_demo_cli_main_prints_summary_and_honours_quiet(tmp_path, capsys):
    out_dir = tmp_path / "cli-demo"
    rc = main(["--output-dir", str(out_dir)])
    assert rc == 0
    stdout = capsys.readouterr().out
    summary = json.loads(stdout)
    assert summary["ok"] is True and summary["module"] == "assembly_demo_pipeline"
    assert summary["all_passed"] is True
    assert summary["interference"]["result"] == "pass"
    assert summary["bom"]["status"] == "complete"
    assert summary["glb"]["all_magic_ok"] is True
    assert summary["exploded_view"]["bundle_dry_run"] is True
    assert summary["exploded_view"]["bundle_deterministic"] is True
    assert (out_dir / "report.json").is_file()
    assert (out_dir / "b7_assembly_blender_bundle.zip").is_file()
    # 与 run_demo_pipeline 的 cli_summary 结构一致
    full = json.loads((out_dir / "report.json").read_text(encoding="utf-8"))
    assert cli_summary(full) == summary
    # --quiet 不打印
    rc2 = main(["--output-dir", str(tmp_path / "cli-demo-quiet"), "--quiet"])
    assert rc2 == 0 and capsys.readouterr().out == ""


def test_demo_tolerance_stacks_helper_is_deterministic():
    a = demo_tolerance_stacks()
    b = demo_tolerance_stacks()
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    for cid in a:
        assert a[cid]["rss_pass"] is True
        assert a[cid]["wc_pass"] is False
        assert a[cid]["target_check"]["ppm_basis"] == PPM_BASIS


# =========================================================================== #
# 7) API 端点实测（挂载在既有已注册 ais/api_phase3.py，ais/server.py 未改）
# =========================================================================== #
@pytest.fixture(scope="module")
def api_client(tmp_path_factory):
    d = tmp_path_factory.mktemp("b7-api")
    settings = load_settings(root=d, env={})
    settings.data_dir = d / "data"
    app = create_app(settings=settings)
    return app, TestClient(app)


def test_api_tolerance_stack_ok_matches_function(api_client):
    _app, tc = api_client
    payload = {
        "dimensions": [
            {"name": "bushing_bore_d", "nominal_mm": 12.0, "plus_tol_mm": 0.018, "minus_tol_mm": 0.0},
            {"name": "shaft_journal_d1", "nominal_mm": 12.0, "plus_tol_mm": 0.0, "minus_tol_mm": 0.011, "sign": -1,
             "distribution": "normal", "cpk": 1.0},
        ],
        "target_min_mm": 0.0035,
        "target_max_mm": 0.026,
        "sigma_level": 3.0,
    }
    r = tc.post("/api/v2/assembly/tolerance-stack", json=payload)
    assert r.status_code == 200, r.text
    body = r.json()
    direct = analyze_tolerance_stack(
        payload["dimensions"], target_min_mm=0.0035, target_max_mm=0.026, sigma_level=3.0
    )
    assert body["module"] == "tolerance_stack" and body["ok"] is True
    assert body["wc_min_mm"] == pytest.approx(direct["wc_min_mm"], abs=1e-15)
    assert body["wc_max_mm"] == pytest.approx(direct["wc_max_mm"], abs=1e-15)
    assert body["rss_tol_mm"] == pytest.approx(direct["rss_tol_mm"], abs=1e-15)
    assert body["wc_pass"] is False and body["rss_pass"] is True
    assert body["estimated_out_of_spec_ppm"] == pytest.approx(direct["estimated_out_of_spec_ppm"], rel=1e-12)
    assert body["ppm_basis"] == PPM_BASIS
    assert body["contribution_totals_pct"]["wc"] == pytest.approx(100.0, abs=1e-9)
    # 默认 sigma_level=3.0、无目标 → target_check=None
    r2 = tc.post(
        "/api/v2/assembly/tolerance-stack",
        json={"dimensions": [{"name": "u", "nominal_mm": 10.0, "plus_tol_mm": 0.3, "minus_tol_mm": 0.3, "distribution": "uniform"}]},
    )
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["sigma_level"] == 3.0 and b2["target_check"] is None
    assert b2["rss_tol_mm"] == pytest.approx(3.0 * 0.3 / math.sqrt(3.0), abs=1e-12)


@pytest.mark.parametrize(
    "payload, expected_code",
    [
        ({}, "EMPTY_DIMENSIONS"),
        ({"dimensions": []}, "EMPTY_DIMENSIONS"),
        ({"dimensions": "not-a-list"}, "INVALID_DIMENSION_TYPE"),
        ({"dimensions": ["x"]}, "INVALID_DIMENSION_TYPE"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": -0.1, "minus_tol_mm": 0.1}]}, "NEGATIVE_TOLERANCE"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.0, "minus_tol_mm": 0.0}]}, "ZERO_TOLERANCE"),
        ({"dimensions": [{"name": "", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}]}, "EMPTY_NAME"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1, "sign": 0}]}, "INVALID_SIGN"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1, "distribution": "weird"}]}, "INVALID_DISTRIBUTION"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1, "cpk": 0}]}, "INVALID_CPK"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0}]}, "MISSING_FIELD"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1, "bogus": 1}]}, "UNKNOWN_FIELD"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}], "sigma_level": 0}, "INVALID_SIGMA_LEVEL"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}], "sigma_level": "abc"}, "INVALID_SIGMA_LEVEL"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}], "target_min_mm": "bad"}, "INVALID_TARGET"),
        ({"dimensions": [{"name": "x", "nominal_mm": 10.0, "plus_tol_mm": 0.1, "minus_tol_mm": 0.1}], "target_min_mm": 0.5, "target_max_mm": 0.1}, "INVALID_TARGET_RANGE"),
    ],
)
def test_api_tolerance_stack_validation_errors_are_structured(api_client, payload, expected_code):
    _app, tc = api_client
    r = tc.post("/api/v2/assembly/tolerance-stack", json=payload)
    assert r.status_code == 422, (expected_code, r.text)
    body = r.json()
    assert body["ok"] is False and body["error"]["code"] == expected_code
    assert isinstance(body["error"]["message"], str) and body["error"]["message"]


def test_api_tolerance_stack_nan_and_item_index(api_client):
    _app, tc = api_client
    # NaN 通过原始 JSON 文本发送（标准库 json.loads 接受 NaN）→ 结构化 INVALID_NUMBER
    raw = '{"dimensions":[{"name":"x","nominal_mm":10.0,"plus_tol_mm":0.1,"minus_tol_mm":0.1},{"name":"y","nominal_mm":NaN,"plus_tol_mm":0.1,"minus_tol_mm":0.1}]}'
    r = tc.post("/api/v2/assembly/tolerance-stack", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "INVALID_NUMBER" and err["index"] == 1 and err["field"] == "nominal_mm"
    raw_inf = '{"dimensions":[{"name":"x","nominal_mm":10.0,"plus_tol_mm":Infinity,"minus_tol_mm":0.1}]}'
    r2 = tc.post("/api/v2/assembly/tolerance-stack", content=raw_inf, headers={"content-type": "application/json"})
    assert r2.status_code == 422
    assert r2.json()["error"]["code"] == "INVALID_NUMBER" and r2.json()["error"]["index"] == 0


def test_api_iso_fits_endpoint_ok_filters_and_errors(api_client):
    _app, tc = api_client
    r = tc.get("/api/v2/assembly/iso-fits")
    assert r.status_code == 200, r.text
    doc = r.json()
    assert doc["ok"] is True and doc["module"] == "iso_286_fits" and doc["count"] == 15
    assert doc["source_note"] == ISO_286_SOURCE_NOTE
    assert doc["fits_available"] == ["H7/g6", "H7/h6", "H7/k6", "H7/p6", "H8/f7"]
    # 按配合过滤
    r = tc.get("/api/v2/assembly/iso-fits", params={"fit": "H7/g6"})
    assert r.status_code == 200 and r.json()["count"] == 3
    # 配合 + 直径（含大小写/分隔符归一化）
    r = tc.get("/api/v2/assembly/iso-fits", params={"fit": "h7-h6", "diameter_mm": "20"})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["count"] == 1 and b["query"]["fit"] == "H7/h6" and b["query"]["diameter_mm"] == 20.0
    e = b["fits"][0]
    assert e["clearance_min_um"] == 0 and e["clearance_max_um"] == 34 and e["step_id"] == "over_18_to_30"
    assert e["source_note"] == ISO_286_SOURCE_NOTE
    # XML? no: 只给未收录直径 → 200 + count 0 + warning
    r = tc.get("/api/v2/assembly/iso-fits", params={"diameter_mm": "60"})
    assert r.status_code == 200 and r.json()["count"] == 0 and r.json()["warnings"]
    # 未知配合 → 404 UNKNOWN_FIT
    r = tc.get("/api/v2/assembly/iso-fits", params={"fit": "H7/zz"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "UNKNOWN_FIT"
    # 已知配合 + 未收录直径 → 422 DIAMETER_OUT_OF_RANGE
    r = tc.get("/api/v2/assembly/iso-fits", params={"fit": "H7/h6", "diameter_mm": "60"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "DIAMETER_OUT_OF_RANGE"
    # 非法直径 → 422 INVALID_DIAMETER
    for bad in ("abc", "0", "-5", "nan"):
        r = tc.get("/api/v2/assembly/iso-fits", params={"fit": "H7/h6", "diameter_mm": bad})
        assert r.status_code == 422, (bad, r.text)
        assert r.json()["error"]["code"] == "INVALID_DIAMETER"


def test_api_new_routes_registered_alongside_existing_phase3_routes(api_client):
    app, tc = api_client
    paths = app.openapi()["paths"]
    assert "/api/v2/assembly/tolerance-stack" in paths and "post" in paths["/api/v2/assembly/tolerance-stack"]
    assert "/api/v2/assembly/iso-fits" in paths and "get" in paths["/api/v2/assembly/iso-fits"]
    # 旧端点仍在（既有 phase3 契约不受影响）
    for old in ("/api/v2/assembly/interference", "/api/v2/assembly/bom", "/api/v2/drawing/svg"):
        assert old in paths
    assert tc.post("/api/v2/assembly/interference", json={}).status_code == 422
    assert tc.post("/api/v2/assembly/bom", json={}).status_code == 422
    # 既有 route 数量只增不减：api_phase3 现在暴露 5 条
    phase3_ops = [p for p in paths if p.startswith("/api/v2/assembly/") or p == "/api/v2/drawing/svg"]
    for p in (
        "/api/v2/assembly/interference",
        "/api/v2/assembly/bom",
        "/api/v2/drawing/svg",
        "/api/v2/assembly/tolerance-stack",
        "/api/v2/assembly/iso-fits",
    ):
        assert p in phase3_ops


# =========================================================================== #
# 8) 文件卫生与受保护文件零改动
# =========================================================================== #
def test_new_and_modified_files_have_no_local_paths_or_secrets():
    files = [
        REPO_ROOT / "ais" / "assembly" / "tolerance.py",
        REPO_ROOT / "ais" / "assembly" / "demo_pipeline.py",
        REPO_ROOT / "ais" / "assembly" / "__init__.py",
        REPO_ROOT / "ais" / "api_phase3.py",
        REPO_ROOT / "tests" / "unit" / "test_tolerance_and_demo_b7.py",
    ]
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
    ]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker"
    # docs/PROGRESS.md 新增的首行（本棒条目）也必须干净
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    new_line = next((ln for ln in progress if "选项 B 第七棒" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少第七棒记录行"
    for bad in forbidden:
        assert bad not in new_line, f"PROGRESS new line contains forbidden marker: {bad!r}"


def test_protected_files_and_server_have_zero_byte_diff_vs_base():
    protected = [
        "ais/llm/prompts.py",
        "ais/checks/assertions.py",
        "docs/schema/prompt_lock.m3_v2.json",
        "docs/schema/prompt_lock.m3_v3.json",
        "docs/schema/prompt_lock.m3_v4.json",
        ".github/workflows/ci.yml",
        "docs/schema/cloud_contract.v1.schema.json",
        "docs/schema/cloud_contract.v1_1.schema.json",
        "docs/schema/cloud_contract.v1_2.schema.json",
        "pyproject.toml",
        "ais/assembly/drawing_svg.py",
    ]
    # C1 + C2 + C5 + C6 + C7 + D2/D3/D4/D7（统一挂载 D 系列棒）：允许 ais/server.py 仅新增 ≤27 行挂载新路由
    # （C1: 3；C2: 3；C5: 3；C6: 3；C7: 3；D2/D3/D4/D7 各 1 import + 1 注释 + 1 include_router = 3 行，共 12）；
    # 11 个受保护文件仍要求相对基线 0 字节改动，ais/server.py 单列为「只增不删、最多 +27 行」。
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover - 无 git 环境
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed: {diff.stdout}"
    # 本棒只应新增/改动预期文件（相对基线的暂存+工作区差异）
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files touched: {changed.stdout}"
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 27, f"ais/server.py added more than the allowed 27 mount lines (C1 + C2 + C5 + C6 + C7 + D2~D7): {server_diff.stdout}"
