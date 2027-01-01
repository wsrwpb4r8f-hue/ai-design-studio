"""Phase 2 模块 E：AI 工程设计顾问 MVP —— 真实几何/物理计算单测。

规范：所有分析都应显示依据、假设和不确定性；需要精确计算的项目必须调用实际
计算工具。本文件覆盖：

  * 材料参考库（≥8 种、密度区间、典型工艺、参考来源、免责声明）
  * P01 带孔板 / P02 支架 / P03 法兰 的真实 build123d STEP 实测体积/质量，
    与手工解析式核对误差 ≤ 0.1%；质心精度核对（P01 对称居中、P02 解析质心、P03 原点）
  * 材料切换（6061 铝 vs 304 不锈钢）质量比 == 密度比
  * FDM / CNC 规则触发（超 220 mm 打印床 warn、薄壁 warn、深孔 warn、无圆角 warn、
    多面装夹 warn、悬垂 warn/pass/not_checked_yet）
  * 缺几何/未实现项诚实 unavailable（绝不伪造数字，不编造 [0,0,0]）
  * GET /api/v2/engineering/materials 与 POST /api/v2/engineering/analyze API 契约
    （含引用已有项目版本的 part.step / part.stl）

P01/P02/P03 是 conftest 里的确定性管线回归夹具（真实 build123d 建模），不是 LLM 基准分。
"""

from __future__ import annotations

import copy
import math

import pytest
import trimesh
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.engineering import (
    FDM_DESKTOP_BUILD_VOLUME_MM,
    MATERIALS,
    MATERIAL_DISCLAIMER,
    NOT_IMPLEMENTED_ITEMS,
    PROCESS_IDS,
    analyze,
    get_material,
    list_materials,
    materials_document,
)
from ais.server import create_app
from ais.storage import ProjectStore

# ---------------------------------------------------------------------------
# 手工解析式（mm³）
# ---------------------------------------------------------------------------
ANALYTIC_VOLUME_MM3 = {
    # 100×60×8 板 − 4×Ø6 通孔 − 4 个 R5 圆角切角
    "P01": 100 * 60 * 8 - 4 * math.pi * (6 / 2) ** 2 * 8 - (4 - math.pi) * 5**2 * 8,
    # 底板 80×50×8 ∪ 竖板 80×8×60（重叠 80×8×8）− 4×Ø5 通孔（各深 8）
    "P02": (80 * 50 * 8 + 80 * 8 * 60 - 80 * 8 * 8) - 4 * math.pi * (5 / 2) ** 2 * 8,
    # 法兰 Ø120×12 − Ø40 中心孔 − 6×Ø10 螺栓孔
    "P03": math.pi / 4 * (120**2 - 40**2) * 12 - 6 * math.pi / 4 * 10**2 * 12,
}


def _p02_analytic_com() -> list[float]:
    """P02 解析质心：底板 ∪ 竖板（减去重叠块）再减 4 个通孔的一次矩。"""
    boxes = [
        (80 * 50 * 8, (40.0, 25.0, 4.0), +1),
        (80 * 8 * 60, (40.0, 4.0, 30.0), +1),
        (80 * 8 * 8, (40.0, 4.0, 4.0), -1),  # 两盒重叠，扣除一次
    ]
    v_union = sum(sign * v for v, _c, sign in boxes)
    moment = [sum(sign * v * c[i] for v, c, sign in boxes) for i in range(3)]
    hole_v = math.pi * (5 / 2) ** 2 * 8
    hole_centers = [(20.0, 25.0, 4.0), (60.0, 25.0, 4.0), (20.0, 4.0, 35.0), (60.0, 4.0, 35.0)]
    v_total = v_union - 4 * hole_v
    moment = [moment[i] - sum(hole_v * hc[i] for hc in hole_centers) for i in range(3)]
    return [moment[i] / v_total for i in range(3)]


def _step_of(run) -> str:
    return run.build["step_path"]


def _stl_of(run) -> str:
    return run.build["stl_path"]


def _plausible_measurement(**overrides) -> dict:
    """Synthetic-but-explicit measurement dict for edge-rule tests (clearly NOT real geometry)."""
    base = {
        "volume_mm3": 100.0 * 60.0 * 8.0,
        "surface_area_mm2": 2 * (100 * 60 + 100 * 8 + 60 * 8),
        "bbox_size": [100.0, 60.0, 8.0],
        "holes": [{"diameter": 6.0, "length": 8.0, "axis_dir": [0.0, 0.0, 1.0], "axis_name": "z", "center": [0.0, 0.0, 0.0]}],
        "wall": {"min_planar_wall": 8.0},
        "fillet_radii": [5.0],
        "shape_valid": True,
        "shells_manifold": True,
        "solid_count": 1,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 1) 材料参考库
# ---------------------------------------------------------------------------
def test_materials_library_contract():
    doc = materials_document()
    assert doc["schema_version"] == "1.0"
    assert doc["module"] == "engineering_materials"
    assert doc["count"] == len(MATERIALS) >= 8
    assert "典型参考值" in doc["disclaimer"] and "批号" in doc["disclaimer"]

    ids = {m["id"] for m in doc["materials"]}
    required = {
        "aluminum_6061_t6",
        "steel_304",
        "steel_q235",
        "brass_c360",
        "titanium_gr5",
        "pla",
        "petg",
        "abs",
        "nylon_pa12",
    }
    assert required <= ids

    for m in doc["materials"]:
        for key in (
            "id",
            "name",
            "category",
            "density_g_cm3",
            "density_range_g_cm3",
            "density_uncertainty",
            "reference_source",
            "typical_processes",
            "advantages",
            "limitations",
            "typical_uses",
            "disclaimer",
        ):
            assert key in m and m[key], f"{m.get('id')} missing {key}"
        lo, hi = m["density_range_g_cm3"]
        assert lo < m["density_g_cm3"] < hi, m["id"]
        assert m["density_uncertainty"] and "g/cm" in m["density_uncertainty"]
        assert m["reference_source"] and "典型" in m["reference_source"]
        assert set(m["typical_processes"]) <= set(PROCESS_IDS) - {"auto"}
        assert m["typical_processes"], m["id"]
        assert "典型参考值" in m["disclaimer"] and "批号" in m["disclaimer"]
        assert m["disclaimer"] == MATERIAL_DISCLAIMER
        assert m["advantages"] and m["limitations"] and m["typical_uses"]

    # 金属 → CNC，塑料 → FDM（auto 判定依据）
    by_id = {m["id"]: m for m in doc["materials"]}
    for metal in ("aluminum_6061_t6", "steel_304", "steel_q235", "brass_c360", "titanium_gr5"):
        assert by_id[metal]["typical_processes"] == ["cnc_milling"]
    for plastic in ("pla", "petg", "abs", "nylon_pa12"):
        assert by_id[plastic]["typical_processes"] == ["fdm_3d_print"]

    # get_material：大小写/空白容错、未知返回 None、返回的是副本
    assert get_material(" PLA ")["id"] == "pla"
    assert get_material("unobtainium") is None
    assert get_material(None) is None
    copy_list = list_materials()
    copy_list[0]["density_g_cm3"] = 999.0
    assert list_materials()[0]["density_g_cm3"] != 999.0


# ---------------------------------------------------------------------------
# 2) 真实 STEP 实测质量 vs 手工解析式（误差 ≤ 0.1%）+ 质心精度
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("part", ["P01", "P02", "P03"])
def test_real_step_mass_matches_analytic_within_0_1pct(part_runs, part):
    run = part_runs[part]
    spec = load_spec(part)
    report = analyze(
        step_path=_step_of(run),
        stl_path=_stl_of(run),
        material_id="aluminum_6061_t6",
        part_spec=spec,
    )
    geom = report["geometry"]
    assert geom["status"] == "ok"
    assert geom["source"] == "step+stl"
    assert geom["solid_count"] == 1 and geom["shape_valid"] is True and geom["watertight"] is True

    analytic = ANALYTIC_VOLUME_MM3[part]
    assert geom["volume_mm3"] == pytest.approx(analytic, rel=1e-3)  # ≤0.1%
    assert geom["volume_cm3"] == pytest.approx(analytic / 1000.0, rel=1e-3)

    mass = report["items"]["mass_g"]
    assert mass["status"] == "info" and mass["unit"] == "g"
    expected_typical = analytic / 1000.0 * 2.70
    assert mass["value"] == pytest.approx(expected_typical, rel=1e-3)
    assert mass["value"] == pytest.approx(mass["details"]["typical_g"], rel=1e-12)
    # 区间 = 体积 × 密度区间 [2.68, 2.73]
    assert mass["details"]["range_g"] == pytest.approx(
        [analytic / 1000.0 * 2.68, analytic / 1000.0 * 2.73], rel=1e-3
    )
    assert mass["details"]["range_g"][0] < mass["value"] < mass["details"]["range_g"][1]
    # 依据/假设/不确定性齐全
    assert "volume_cm3" in mass["basis"] and "density" in mass["basis"]
    assert any("实际批号有波动" in a for a in mass["assumptions"])
    assert mass["uncertainty"] and "g/cm" in mass["uncertainty"]
    assert "典型参考值" in report["material"]["disclaimer"]

    # STEP vs STL 交叉一致性（STL 三角化会让圆柱体积略小；P03 约 0.17%）
    rel = geom["consistency"]["step_vs_stl_volume_rel_diff"]
    assert 0.0 <= rel <= 5e-3

    # 每个报告项都带齐 value/unit/basis/assumptions/uncertainty/status
    for item in report["items"].values():
        assert item["status"] in ("pass", "warn", "info", "unavailable")
        for key in ("id", "title", "status", "value", "unit", "basis", "assumptions", "uncertainty"):
            assert key in item, key


def test_center_of_mass_precision(part_runs):
    # P01：矩形对称，XY 质心居中（0, 0），Z 在板厚中点 4.0
    rep01 = analyze(step_path=_step_of(part_runs["P01"]), material_id="aluminum_6061_t6")
    com01 = rep01["geometry"]["center_of_mass_mm"]
    assert com01 == pytest.approx([0.0, 0.0, 4.0], abs=1e-4)
    item01 = rep01["items"]["center_of_mass"]
    assert item01["status"] == "info" and item01["unit"] == "mm"
    assert item01["value"] == pytest.approx([0.0, 0.0, 4.0], abs=1e-4)
    assert "B-rep" in item01["basis"]

    # P02：X 对称 40，Y/Z 与解析一次矩计算一致（abs 1e-3 mm）
    rep02 = analyze(step_path=_step_of(part_runs["P02"]), material_id="steel_304")
    com02 = rep02["geometry"]["center_of_mass_mm"]
    expected02 = _p02_analytic_com()
    assert com02[0] == pytest.approx(40.0, abs=1e-6)
    assert com02 == pytest.approx(expected02, abs=1e-3)
    assert rep02["items"]["center_of_mass"]["value"] == pytest.approx(expected02, abs=1e-3)

    # P03：圆柱对称，质心在原点（建模以 z=0 为中面）
    rep03 = analyze(step_path=_step_of(part_runs["P03"]), material_id="pla", process="fdm_3d_print")
    assert rep03["geometry"]["center_of_mass_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-4)

    # 仅 measurement 且无质心字段 → 诚实 unavailable，绝不编造 [0,0,0]
    rep_none = analyze(measurement=_plausible_measurement(), material_id="aluminum_6061_t6")
    com_item = rep_none["items"]["center_of_mass"]
    assert com_item["status"] == "unavailable"
    assert com_item["value"] is None
    assert rep_none["geometry"]["center_of_mass_mm"] is None


def test_material_switch_weight_ratio_equals_density_ratio(part_runs):
    step = _step_of(part_runs["P01"])
    al = analyze(step_path=step, material_id="aluminum_6061_t6", process="cnc_milling")
    ss = analyze(step_path=step, material_id="steel_304", process="cnc_milling")
    assert al["geometry"]["volume_mm3"] == pytest.approx(ss["geometry"]["volume_mm3"], rel=1e-12)
    assert al["material"]["density_g_cm3"] == 2.70
    assert ss["material"]["density_g_cm3"] == 8.00
    # 报告值保留 4 位小数，比值容差 rel=1e-5；同时用未舍入的体积直接验算
    ratio = ss["items"]["mass_g"]["value"] / al["items"]["mass_g"]["value"]
    assert ratio == pytest.approx(8.00 / 2.70, rel=1e-5)
    vol_cm3 = al["geometry"]["volume_mm3"] / 1000.0
    assert al["items"]["mass_g"]["value"] == pytest.approx(vol_cm3 * 2.70, abs=1e-4)
    assert ss["items"]["mass_g"]["value"] == pytest.approx(vol_cm3 * 8.00, abs=1e-4)
    # 质量区间 = 体积 × 各自材料密度区间（6061: [2.68, 2.73]；304: [7.90, 8.05]）
    assert al["items"]["mass_g"]["details"]["range_g"] == pytest.approx(
        [vol_cm3 * 2.68, vol_cm3 * 2.73], abs=1e-4
    )
    assert ss["items"]["mass_g"]["details"]["range_g"] == pytest.approx(
        [vol_cm3 * 7.90, vol_cm3 * 8.05], abs=1e-4
    )
    assert al["items"]["mass_g"]["details"]["range_g"][0] < al["items"]["mass_g"]["value"] < al["items"]["mass_g"]["details"]["range_g"][1]
    assert ss["items"]["mass_g"]["details"]["range_g"][0] < ss["items"]["mass_g"]["value"] < ss["items"]["mass_g"]["details"]["range_g"][1]


# ---------------------------------------------------------------------------
# 3) 工艺判定 + FDM / CNC 规则触发
# ---------------------------------------------------------------------------
def test_process_auto_resolution_and_item_sets(part_runs):
    step = _step_of(part_runs["P01"])
    spec = load_spec("P01")

    al = analyze(step_path=step, material_id="aluminum_6061_t6", part_spec=spec)
    assert al["process"]["requested"] == "auto"
    assert al["process"]["resolved"] == "cnc_milling"
    assert any(k.startswith("cnc_") for k in al["items"])
    assert not any(k.startswith("fdm_") for k in al["items"])

    pla = analyze(step_path=step, material_id="pla", part_spec=spec)
    assert pla["process"]["resolved"] == "fdm_3d_print"
    assert any(k.startswith("fdm_") for k in pla["items"])
    assert not any(k.startswith("cnc_") for k in pla["items"])

    # 显式工艺覆盖材料默认
    override = analyze(step_path=step, material_id="pla", process="cnc_milling")
    assert override["process"]["resolved"] == "cnc_milling"
    assert "cnc_envelope" in override["items"] and "fdm_build_volume" not in override["items"]

    # 无材料 + auto → 无法判定工艺，仍给通用项（mass unavailable），不给工艺项
    no_mat = analyze(step_path=step)
    assert no_mat["process"]["resolved"] is None
    assert no_mat["items"]["mass_g"]["status"] == "unavailable"
    assert not any(k.startswith(("fdm_", "cnc_")) for k in no_mat["items"])

    with pytest.raises(ValueError):
        analyze(step_path=step, process="laser_sintering")
    with pytest.raises(ValueError):
        analyze(step_path=step, material_id="unobtainium")


def test_fdm_build_volume_and_thin_feature_rules():
    spec = load_spec("P01")
    assert FDM_DESKTOP_BUILD_VOLUME_MM == (220.0, 220.0, 250.0)

    # 放得下 → pass
    fits = analyze(measurement=_plausible_measurement(), material_id="pla", part_spec=spec)
    it = fits["items"]["fdm_build_volume"]
    assert it["status"] == "pass" and it["value"] is True
    assert it["details"]["fits_as_modeled"] is True

    # 超 220 mm 打印床（250×230×8 无法靠旋转放入 220×220×250）→ warn
    big = analyze(
        measurement=_plausible_measurement(
            volume_mm3=250.0 * 230.0 * 8.0,
            bbox_size=[250.0, 230.0, 8.0],
        ),
        material_id="pla",
        part_spec=spec,
    )
    it_big = big["items"]["fdm_build_volume"]
    assert it_big["status"] == "warn" and it_big["value"] is False
    assert it_big["details"]["fits_as_modeled"] is False
    assert it_big["details"]["fits_when_reoriented"] is False
    assert "220×220×250" in it_big["basis"]
    assert any("参考" in a for a in it_big["assumptions"])

    # 仅某一轴 250 mm，但旋转后（250→Z）可放入 → 仍 warn（按建模方向超出）
    rot_fit = analyze(
        measurement=_plausible_measurement(volume_mm3=250.0 * 60.0 * 8.0, bbox_size=[250.0, 60.0, 8.0]),
        material_id="pla",
        part_spec=spec,
    )
    it_rot = rot_fit["items"]["fdm_build_volume"]
    assert it_rot["status"] == "warn" and it_rot["details"]["fits_when_reoriented"] is True

    # 薄壁 warn：厚度 0.5 mm < 0.8 mm（spec 参数 + B-rep 壁厚候选都指向 0.5）
    thin_spec = copy.deepcopy(spec)
    for p in thin_spec["parameters"]:
        if p["name"] == "thickness":
            p["value"] = 0.5
    thin = analyze(
        measurement=_plausible_measurement(
            volume_mm3=100.0 * 60.0 * 0.5,
            bbox_size=[100.0, 60.0, 0.5],
            wall={"min_planar_wall": 0.5},
        ),
        material_id="pla",
        part_spec=thin_spec,
    )
    it_thin = thin["items"]["fdm_wall_thickness"]
    assert it_thin["status"] == "warn" and it_thin["value"] == pytest.approx(0.5)
    assert "0.8" in it_thin["basis"] and it_thin["unit"] == "mm"

    # 壁厚 1.0 mm（介于 0.8–1.2）→ info 偏薄提示；8 mm → pass
    mid = analyze(
        measurement=_plausible_measurement(wall={"min_planar_wall": 1.0}),
        material_id="pla",
    )
    assert mid["items"]["fdm_wall_thickness"]["status"] == "info"
    ok = analyze(measurement=_plausible_measurement(wall={"min_planar_wall": 8.0}), material_id="pla")
    assert ok["items"]["fdm_wall_thickness"]["status"] == "pass"

    # 无壁厚候选 → unavailable
    no_wall = analyze(
        measurement={"volume_mm3": 1000.0, "bbox_size": [10.0, 10.0, 10.0]},
        material_id="pla",
    )
    assert no_wall["items"]["fdm_wall_thickness"]["status"] == "unavailable"
    assert no_wall["items"]["fdm_wall_thickness"]["value"] is None

    # 小孔缩孔 warn：Ø2 mm < 3 mm；Ø6 mm → pass
    small = analyze(
        measurement=_plausible_measurement(
            holes=[{"diameter": 2.0, "length": 5.0, "axis_dir": [0.0, 0.0, 1.0], "axis_name": "z"}]
        ),
        material_id="pla",
    )
    it_small = small["items"]["fdm_small_holes"]
    assert it_small["status"] == "warn" and it_small["value"] == pytest.approx(2.0)
    big_hole = analyze(measurement=_plausible_measurement(), material_id="pla")
    assert big_hole["items"]["fdm_small_holes"]["status"] == "pass"
    assert big_hole["items"]["fdm_small_holes"]["value"] == pytest.approx(6.0)


def test_fdm_overhang_pass_warn_and_not_checked_yet(part_runs, tmp_path):
    # 真实 P01 STEP+STL：平面件，无悬垂 → pass（面法向实测）
    rep = analyze(
        step_path=_step_of(part_runs["P01"]),
        stl_path=_stl_of(part_runs["P01"]),
        material_id="pla",
        part_spec=load_spec("P01"),
    )
    ov = rep["items"]["fdm_overhang_support"]
    assert ov["status"] == "pass"
    assert ov["value"] == pytest.approx(0.0, abs=1e-6)
    assert rep["geometry"]["overhang"]["evaluated"] is True
    assert rep["geometry"]["overhang"]["threshold_overhang_angle_deg"] == 45.0

    # 只有 measurement（无 STL 网格）→ 诚实 unavailable + not_checked_yet
    rep_none = analyze(measurement=_plausible_measurement(), material_id="pla")
    ov_none = rep_none["items"]["fdm_overhang_support"]
    assert ov_none["status"] == "unavailable"
    assert ov_none["value"] is None
    assert ov_none["details"]["check_state"] == "not_checked_yet"

    # 只有 STEP（无 STL）→ 同样 not_checked_yet
    rep_step_only = analyze(step_path=_step_of(part_runs["P01"]), material_id="pla")
    assert rep_step_only["items"]["fdm_overhang_support"]["status"] == "unavailable"
    assert rep_step_only["items"]["fdm_overhang_support"]["details"]["check_state"] == "not_checked_yet"

    # 把真实 P01 STL 绕 X 轴转 60°（侧面变成 60° 悬垂面）→ 实测 warn
    mesh = trimesh.load(_stl_of(part_runs["P01"]), force="mesh")
    rotated = mesh.copy()
    rotated.apply_transform(trimesh.transformations.rotation_matrix(math.radians(60.0), [1.0, 0.0, 0.0]))
    rot_stl = tmp_path / "P01_rot60.stl"
    rotated.export(str(rot_stl))
    rep_rot = analyze(stl_path=str(rot_stl), material_id="pla", process="fdm_3d_print")
    ov_rot = rep_rot["items"]["fdm_overhang_support"]
    assert ov_rot["status"] == "warn"
    assert ov_rot["value"] > 100.0  # mm²，明显悬垂面积
    assert "支撑" in ov_rot["message"] and "45" in ov_rot["assumptions"][1]


def test_cnc_rules_envelope_deep_hole_fillet_and_multi_setup(part_runs):
    # P01：单一 z 向孔、R5 圆角、深径比 8/6=1.33 → 深孔 pass、圆角 info、单装夹 pass、包络 pass
    rep01 = analyze(
        step_path=_step_of(part_runs["P01"]),
        stl_path=_stl_of(part_runs["P01"]),
        material_id="aluminum_6061_t6",
        part_spec=load_spec("P01"),
    )
    assert rep01["process"]["resolved"] == "cnc_milling"
    assert rep01["items"]["cnc_envelope"]["status"] == "pass"
    deep01 = rep01["items"]["cnc_deep_hole_ratio"]
    assert deep01["status"] == "pass"
    assert deep01["value"] == pytest.approx(8.0 / 6.0, abs=1e-3)
    fil01 = rep01["items"]["cnc_internal_corner_fillet"]
    assert fil01["status"] == "info" and fil01["value"] == pytest.approx(5.0, abs=1e-6)
    assert "R5" in fil01["message"]
    setup01 = rep01["items"]["cnc_multi_setup"]
    assert setup01["status"] == "pass" and setup01["value"] == ["z"]

    # P02：孔沿 z 与 y 两个方向 → 多面装夹 warn；无圆角 → 内角圆角提醒 warn；深径比 8/5=0.625 pass
    rep02 = analyze(
        step_path=_step_of(part_runs["P02"]),
        stl_path=_stl_of(part_runs["P02"]),
        material_id="steel_304",
        part_spec=load_spec("P02"),
    )
    setup02 = rep02["items"]["cnc_multi_setup"]
    assert setup02["status"] == "warn" and setup02["value"] == ["y", "z"]
    assert "2 次装夹" in setup02["message"]
    fil02 = rep02["items"]["cnc_internal_corner_fillet"]
    assert fil02["status"] == "warn" and fil02["value"] is None
    assert "立铣刀" in fil02["message"] and "半径" in fil02["message"]
    assert rep02["items"]["cnc_deep_hole_ratio"]["status"] == "pass"
    assert rep02["items"]["cnc_deep_hole_ratio"]["value"] == pytest.approx(8.0 / 5.0, abs=1e-3)

    # 深孔 warn：Ø5 × 深 25 → 深径比 5 > 4
    deep = analyze(
        measurement=_plausible_measurement(
            holes=[
                {"diameter": 5.0, "length": 25.0, "axis_dir": [0.0, 0.0, 1.0], "axis_name": "z", "center": [0.0, 0.0, 0.0]},
                {"diameter": 6.0, "length": 8.0, "axis_dir": [0.0, 0.0, 1.0], "axis_name": "z", "center": [10.0, 0.0, 0.0]},
            ]
        ),
        material_id="aluminum_6061_t6",
        part_spec=load_spec("P01"),
    )
    it_deep = deep["items"]["cnc_deep_hole_ratio"]
    assert it_deep["status"] == "warn" and it_deep["value"] == pytest.approx(5.0)
    assert len(it_deep["details"]["deep_holes"]) == 1
    assert "排屑" in it_deep["message"] and "偏斜" in it_deep["message"]

    # 超参考 CNC 行程 500×400×200 → warn
    big = analyze(
        measurement=_plausible_measurement(bbox_size=[600.0, 100.0, 50.0]),
        material_id="steel_304",
        part_spec=load_spec("P01"),
    )
    it_env = big["items"]["cnc_envelope"]
    assert it_env["status"] == "warn" and it_env["value"] is False
    assert it_env["details"]["fits_reference_envelope"] is False


# ---------------------------------------------------------------------------
# 4) 缺几何 / 未实现项：诚实 unavailable，绝不伪造数字
# ---------------------------------------------------------------------------
def test_missing_geometry_is_honestly_unavailable():
    empty = analyze()
    assert empty["geometry"]["status"] == "unavailable"
    assert empty["geometry"]["source"] == "none"
    assert empty["geometry"]["volume_mm3"] is None
    assert empty["geometry"]["center_of_mass_mm"] is None
    for key in ("mass_g", "center_of_mass", "bounding_box", "geometry_validity"):
        assert empty["items"][key]["status"] == "unavailable"
        assert empty["items"][key]["value"] is None
        assert empty["items"][key]["message"]
    assert empty["process"]["resolved"] is None

    # 空 measurement / 无效 bbox 同样视为缺几何
    for bad in ({}, {"bbox_size": [10.0, 0.0, 0.0]}, {"foo": "bar"}):
        rep = analyze(measurement=bad, material_id="pla")
        assert rep["geometry"]["status"] == "unavailable"
        assert rep["items"]["mass_g"]["status"] == "unavailable"

    # 只给 bbox（无体积）：包络可用，质量诚实 unavailable
    bbox_only = analyze(measurement={"bbox_size": [100.0, 60.0, 8.0]}, material_id="pla", part_spec=load_spec("P01"))
    assert bbox_only["geometry"]["status"] == "ok"
    assert bbox_only["items"]["bounding_box"]["value"] == pytest.approx([100.0, 60.0, 8.0])
    assert bbox_only["items"]["mass_g"]["status"] == "unavailable"
    assert bbox_only["items"]["mass_g"]["value"] is None
    assert bbox_only["items"]["center_of_mass"]["status"] == "unavailable"

    # 几何文件路径不存在 → 明确报错，不静默造假
    with pytest.raises(ValueError):
        analyze(step_path="/nonexistent/part.step")
    with pytest.raises(ValueError):
        analyze(stl_path="/nonexistent/part.stl")


def test_not_implemented_items_are_honest_unavailable(part_runs):
    rep = analyze(
        step_path=_step_of(part_runs["P01"]),
        material_id="aluminum_6061_t6",
        part_spec=load_spec("P01"),
    )
    for key, meta in NOT_IMPLEMENTED_ITEMS.items():
        it = rep["items"][key]
        assert it["status"] == "unavailable", key
        assert it["value"] is None and it["unit"] is None
        assert "待后续阶段接入真实" in it["message"]
        assert "数据源" in it["message"]
        assert it["details"]["implemented"] is False
        assert it["message"] == meta["message"]
    assert "FEA" in rep["items"]["fea_stress"]["message"]
    assert "装配" in rep["items"]["interference_check"]["message"]
    assert "报价" in rep["items"]["cost_estimate"]["message"]
    # 汇总里明确标 unavailable，不计入 pass
    assert set(NOT_IMPLEMENTED_ITEMS) <= set(rep["summary"]["unavailable"])
    assert rep["summary"]["counts"]["unavailable"] >= len(NOT_IMPLEMENTED_ITEMS)


# ---------------------------------------------------------------------------
# 5) API 契约
# ---------------------------------------------------------------------------
def _make_app(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings)
    return app, TestClient(app)


def test_api_get_engineering_materials(tmp_path):
    _app, tc = _make_app(tmp_path)
    r = tc.get("/api/v2/engineering/materials")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["module"] == "engineering_materials"
    assert body["count"] == len(MATERIALS) >= 8
    assert "典型参考值" in body["disclaimer"]
    ids = {m["id"] for m in body["materials"]}
    assert {"aluminum_6061_t6", "steel_304", "pla", "abs"} <= ids


def test_api_post_engineering_analyze_with_measurement_and_errors(tmp_path, part_runs):
    _app, tc = _make_app(tmp_path)
    run = part_runs["P01"]
    spec = load_spec("P01")

    # 1) measurement + part_spec → 200 完整结构化报告
    payload = {
        "material_id": "aluminum_6061_t6",
        "process": "auto",
        "measurement": run.measurement,
        "part_spec": spec,
    }
    r = tc.post("/api/v2/engineering/analyze", json=payload)
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["module"] == "engineering_advisor"
    assert rep["process"]["resolved"] == "cnc_milling"
    mass = rep["items"]["mass_g"]
    assert mass["status"] == "info" and mass["unit"] == "g"
    assert mass["value"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"] / 1000.0 * 2.70, rel=1e-3)
    assert rep["items"]["center_of_mass"]["status"] == "unavailable"  # measurement 不含质心
    assert rep["items"]["center_of_mass"]["value"] is None
    assert rep["items"]["cnc_multi_setup"]["status"] == "pass"
    assert rep["items"]["fea_stress"]["status"] == "unavailable"
    for key in ("basis", "assumptions", "uncertainty", "status"):
        assert key in mass

    # 2) 无几何输入 → 422 MISSING_GEOMETRY_INPUT
    r = tc.post("/api/v2/engineering/analyze", json={"material_id": "pla", "part_spec": spec})
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "MISSING_GEOMETRY_INPUT"
    assert "几何" in err["message"]

    # 空 measurement 也算缺几何
    r = tc.post("/api/v2/engineering/analyze", json={"material_id": "pla", "measurement": {}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"

    # 3) 未知材料 / 非法工艺 → 422 诚实报错
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={"material_id": "unobtainium", "measurement": run.measurement},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_MATERIAL"
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={"material_id": "pla", "process": "laser_sintering", "measurement": run.measurement},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PROCESS"
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={"material_id": "pla", "infill_fraction": 1.5, "measurement": run.measurement},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"

    # 4) 只有 bbox 的 measurement → 200，但质量诚实 unavailable
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={"material_id": "pla", "process": "fdm_3d_print", "measurement": {"bbox_size": [100.0, 60.0, 8.0]}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["items"]["mass_g"]["status"] == "unavailable"
    assert body["items"]["bounding_box"]["value"] == pytest.approx([100.0, 60.0, 8.0])
    assert body["items"]["fdm_overhang_support"]["details"]["check_state"] == "not_checked_yet"


def test_api_post_engineering_analyze_by_project_version_reference(tmp_path, part_runs):
    app, tc = _make_app(tmp_path)
    store: ProjectStore = app.state.store
    run = part_runs["P01"]
    spec = load_spec("P01")
    script = load_script("P01")

    store.create_project("工程顾问 API 测试", project_id="eng-demo")
    store.save_version(
        "eng-demo",
        1,
        spec=spec,
        script=script,
        artifacts={"step": run.build["step_path"], "stl": run.build["stl_path"]},
        measure=run.measurement,
        checks=run.checks,
    )

    # 引用已有版本的 part.step / part.stl（无需在请求里塞几何）：真实 B-rep 重测 + 质心 + 悬垂
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={"project_id": "eng-demo", "version": 1, "material_id": "pla"},
    )
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["geometry"]["source"] == "step+stl"
    assert rep["inputs"]["has_step"] is True and rep["inputs"]["has_stl"] is True
    assert rep["geometry"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"], rel=1e-3)
    assert rep["process"]["resolved"] == "fdm_3d_print"
    assert rep["items"]["center_of_mass"]["value"] == pytest.approx([0.0, 0.0, 4.0], abs=1e-4)
    assert rep["items"]["fdm_overhang_support"]["status"] == "pass"
    mass = rep["items"]["mass_g"]
    assert mass["value"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"] / 1000.0 * 1.24, rel=1e-3)
    fdm_est = mass["details"]["fdm_estimates"]
    assert fdm_est["solid_100pct"]["typical_g"] == pytest.approx(mass["value"], rel=1e-12)
    inf = fdm_est["infill_estimate"]
    assert inf["infill_fraction"] == 0.2
    assert inf["range_g"][0] < inf["typical_g"] < inf["range_g"][1]
    assert inf["typical_g"] < mass["value"]  # 20% 填充估算必然轻于 100% 实心
    assert rep["items"]["fea_stress"]["status"] == "unavailable"

    # 不存在的项目 / 版本 → 404
    r = tc.post("/api/v2/engineering/analyze", json={"project_id": "nope", "version": 1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = tc.post("/api/v2/engineering/analyze", json={"project_id": "eng-demo", "version": 9})
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"
    # 只给 project_id 不给 version → 422
    r = tc.post("/api/v2/engineering/analyze", json={"project_id": "eng-demo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"

    # 原有既有端点不受影响（健康检查 + 工程路由共存）
    assert tc.get("/api/health").status_code == 200
    assert tc.get("/api/v2/engineering/materials").status_code == 200
