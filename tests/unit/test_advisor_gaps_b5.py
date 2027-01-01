"""选项 B 第五棒：补齐工程顾问 3 项原 unavailable（诚实真算/估算）单测。

覆盖：
  * interference_check 真实联动 ais.assembly.interference：真碰撞（1500 mm³）、
    接触（+40.03 → min_clearance 0.03 不钳 0）、分离 clear、无配对件诚实 unavailable
    （reason=single_part_no_mating_geometry）、STL-only（missing_step_for_exact_brep）、
    坏 STEP（invalid_mating_geometry）、API project 引用 + 路径白名单/穿越/不存在。
  * cost_estimate：FDM / CNC 公开经验参考参数化估算（is_estimate / basis /
    currency CNY / 强制 disclaimer）、min<=mid<=max、breakdown 求和一致、批量摊薄、
    非法参数结构化报错、P01/P02/P03 真实几何估算、analyze include_estimates 与
    POST /api/v2/engineering/cost-estimate。
  * fea_stress：本机 FEA 求解器诚实探测（available=false）+ mock 已安装态 +
    三大经典解析公式（悬臂梁端部集中力 / 简支梁跨中集中力 / 单轴拉压）精度核对
    （rel 1e-9）、缺载荷/非法截面结构化报错、强制 analytical_beam_theory 诚实声明、
    analyze load_case 与 POST /api/v2/engineering/analytical-stress、GET /fea-status。
  * 默认单件调用向后兼容：三项仍 unavailable + 旧文案 + 机器可读 reason。
"""

from __future__ import annotations

import copy
import json
import math
import shutil
from pathlib import Path

import build123d as bd
import pytest
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.engineering import (
    ANALYTICAL_DISCLAIMER,
    ANALYTICAL_SOLVER,
    ANALYTICAL_STATUS,
    COST_BASIS,
    COST_CURRENCY,
    COST_DISCLAIMER,
    NOT_IMPLEMENTED_ITEMS,
    EngineeringInputError,
    analyze,
    compute_analytical_stress,
    estimate_cnc_cost,
    estimate_cost,
    estimate_fdm_cost,
    probe_fea_solvers,
)
from ais.engineering import stress as stress_mod
from ais.server import create_app
from ais.storage import ProjectStore
from conftest import load_spec

ANALYTIC_VOLUME_MM3 = {
    "P01": 100 * 60 * 8 - 4 * math.pi * (6 / 2) ** 2 * 8 - (4 - math.pi) * 5**2 * 8,
    "P02": (80 * 50 * 8 + 80 * 8 * 60 - 80 * 8 * 8) - 4 * math.pi * (5 / 2) ** 2 * 8,
    "P03": math.pi / 4 * (120**2 - 40**2) * 12 - 6 * math.pi / 4 * 10**2 * 12,
}


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def box_files(tmp_path_factory):
    """Real 40×30×10 box (volume 12000 mm³) STEP + STL + corrupt STEP."""
    d = tmp_path_factory.mktemp("b5-box")
    step = d / "box_40x30x10.step"
    stl = d / "box_40x30x10.stl"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    assert bd.export_stl(bd.Box(40, 30, 10), str(stl))
    corrupt = d / "corrupt.step"
    corrupt.write_text("this is not a STEP file\n", encoding="utf-8")
    return {"step": str(step), "stl": str(stl), "corrupt": str(corrupt), "dir": d}


def _mate(step: str | None = None, tx: float = 0.0, ty: float = 0.0, tz: float = 0.0, **extra):
    entry = {
        "part_id": "B",
        "name": "mate",
        "transform": {"translation": [tx, ty, tz], "rotation_deg": [0.0, 0.0, 0.0]},
    }
    if step is not None:
        entry["step_path"] = step
    entry.update(extra)
    return entry


def _make_app(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings)
    return app, TestClient(app)


# --------------------------------------------------------------------------- #
# 1) interference_check 真实联动
# --------------------------------------------------------------------------- #
def test_interference_overlap_contact_clear_real_brep(box_files):
    step = box_files["step"]
    spec = load_spec("P01")

    # 真碰撞：B 沿 X 平移 +35 → 重叠 5×30×10 = 1500 mm³，穿透深度 5 mm
    rep = analyze(
        step_path=step,
        material_id="aluminum_6061_t6",
        part_spec=spec,
        mating_parts=[_mate(step, 35.0)],
    )
    it = rep["items"]["interference_check"]
    assert it["status"] == "warn" and it["value"] == 1 and it["unit"] == "count"
    d = it["details"]
    assert d["status"] == "ok" and d["check_status"] == "ok"
    assert d["implemented"] is True
    assert d["interference_count"] == 1 and d["contact_count"] == 0 and d["unavailable_count"] == 0
    assert d["overlap_volume_mm3"] == pytest.approx(1500.0, rel=0.01)
    assert d["max_penetration_mm"] == pytest.approx(5.0, rel=0.01)
    assert d["min_clearance_mm"] is None
    assert d["contact_tolerance_mm"] == 0.05
    assert len(d["pairs"]) == 1
    p0 = d["pairs"][0]
    assert p0["part_a"] == "main" and p0["part_b"] == "B"
    assert p0["status"] == "interference" and p0["narrow_phase_executed"] is True
    assert p0["overlap_volume_mm3"] == pytest.approx(1500.0, rel=0.01)
    assert "B-rep" in it["basis"] and "OCCT" in it["basis"]
    assert "1500" in it["message"] and "干涉" in it["message"]

    # 接触：B 平移 +40.03 → 间隙 0.03 ≤ 0.05 → contact，原始真值 0.03（绝不钳 0）
    rep_c = analyze(
        step_path=step,
        material_id="aluminum_6061_t6",
        mating_parts=[_mate(step, 40.03)],
    )
    itc = rep_c["items"]["interference_check"]
    assert itc["status"] == "pass" and itc["value"] == 0
    dc = itc["details"]
    assert dc["status"] == "ok" and dc["contact_count"] == 1 and dc["interference_count"] == 0
    assert dc["min_clearance_mm"] == pytest.approx(0.03, abs=1e-6)
    assert dc["min_clearance_mm"] != 0.0
    assert dc["pairs"][0]["status"] == "contact"
    assert dc["pairs"][0]["min_clearance_mm"] == pytest.approx(0.03, abs=1e-6)

    # 分离：B 平移 +50 → 间隙 10 mm → broad phase clear
    rep_s = analyze(
        step_path=step,
        material_id="aluminum_6061_t6",
        mating_parts=[_mate(step, 50.0)],
    )
    its = rep_s["items"]["interference_check"]
    assert its["status"] == "pass" and its["value"] == 0
    ds = its["details"]
    assert ds["status"] == "ok" and ds["clear_count"] == 1
    assert ds["contact_count"] == 0 and ds["interference_count"] == 0
    assert ds["min_clearance_mm"] is None  # AABB 预筛 clear，未执行 narrow phase
    assert ds["pairs"][0]["broad_phase"] == "clear"
    assert ds["pairs"][0]["aabb_min_gap_mm"] == pytest.approx(10.0, abs=1e-4)


def test_interference_no_mating_stl_only_and_corrupt(box_files):
    step, stl, corrupt = box_files["step"], box_files["stl"], box_files["corrupt"]

    # 默认单件分析：诚实 unavailable + single_part_no_mating_geometry（旧文案保持不变）
    rep = analyze(step_path=step, material_id="aluminum_6061_t6", part_spec=load_spec("P01"))
    it = rep["items"]["interference_check"]
    assert it["status"] == "unavailable" and it["value"] is None
    assert it["reason"] == "single_part_no_mating_geometry"
    assert it["details"]["reason"] == "single_part_no_mating_geometry"
    assert it["message"] == NOT_IMPLEMENTED_ITEMS["interference_check"]["message"]
    assert it["details"]["implemented"] is False

    # 显式 extended 模式但 mating_parts=None → 新文案 + 精确 reason
    rep_ext = analyze(step_path=step, material_id="aluminum_6061_t6", include_estimates=True)
    ite = rep_ext["items"]["interference_check"]
    assert ite["status"] == "unavailable" and ite["value"] is None
    assert ite["reason"] == "single_part_no_mating_geometry"
    assert ite["details"]["implemented"] is True
    assert "single_part_no_mating_geometry" in ite["message"]

    # 空列表 mating_parts=[] 同样 honest unavailable
    rep_empty = analyze(step_path=step, material_id="aluminum_6061_t6", mating_parts=[])
    assert rep_empty["items"]["interference_check"]["status"] == "unavailable"
    assert rep_empty["items"]["interference_check"]["reason"] == "single_part_no_mating_geometry"

    # STL-only 配对件（无 STEP B-rep）→ 诚实 unavailable + missing_step_for_exact_brep
    rep_stl = analyze(
        step_path=step,
        material_id="aluminum_6061_t6",
        mating_parts=[_mate(stl_path=stl, tx=35.0)],
    )
    its = rep_stl["items"]["interference_check"]
    assert its["status"] == "unavailable" and its["value"] is None
    assert its["reason"] == "missing_step_for_exact_brep"
    assert "missing_step_for_exact_brep" in its["details"]["reasons"]
    assert its["details"]["pairs"][0]["status"] == "unavailable"

    # 坏 STEP 文件 → 诚实 unavailable + invalid_mating_geometry
    rep_bad = analyze(
        step_path=step,
        material_id="aluminum_6061_t6",
        mating_parts=[_mate(corrupt, tx=35.0)],
    )
    itb = rep_bad["items"]["interference_check"]
    assert itb["status"] == "unavailable" and itb["value"] is None
    assert itb["reason"] == "invalid_mating_geometry"

    # 主件仅 measurement（无 STEP）→ missing_step_for_exact_brep
    rep_meas = analyze(
        measurement={"volume_mm3": 12000.0, "bbox_size": [40.0, 30.0, 10.0]},
        material_id="aluminum_6061_t6",
        mating_parts=[_mate(step, tx=35.0)],
    )
    itm = rep_meas["items"]["interference_check"]
    assert itm["status"] == "unavailable" and itm["reason"] == "missing_step_for_exact_brep"

    # 配对件 part_id 与保留名 main 冲突 → 结构化报错
    with pytest.raises(EngineeringInputError) as ei:
        analyze(step_path=step, material_id="aluminum_6061_t6", mating_parts=[_mate(step, part_id="main")])
    assert ei.value.code == "INVALID_MATING_PART"
    # 非列表 mating_parts → 结构化报错
    with pytest.raises(EngineeringInputError) as ei2:
        analyze(step_path=step, material_id="aluminum_6061_t6", mating_parts="not-a-list")
    assert ei2.value.code == "INVALID_MATING_PART"


def test_interference_api_project_references_and_path_whitelist(tmp_path, box_files):
    app, tc = _make_app(tmp_path)
    store: ProjectStore = app.state.store
    src_dir = tmp_path / "src-box"
    src_dir.mkdir()
    shutil.copy(box_files["step"], src_dir / "part.step")
    shutil.copy(box_files["stl"], src_dir / "part.stl")
    store.create_project("b5-main", project_id="b5-main")
    store.save_version("b5-main", 1, spec={}, script="", artifacts={"step": str(src_dir / "part.step"), "stl": str(src_dir / "part.stl")})
    store.create_project("b5-mate", project_id="b5-mate")
    store.save_version("b5-mate", 1, spec={}, script="", artifacts={"step": str(src_dir / "part.step"), "stl": str(src_dir / "part.stl")})

    # project 引用配对件 → 200 真碰撞 1500 mm³
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "project_id": "b5-main",
            "version": 1,
            "material_id": "aluminum_6061_t6",
            "mating_parts": [
                {
                    "part_id": "B",
                    "project_id": "b5-mate",
                    "version": 1,
                    "transform": {"translation": [35.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]},
                }
            ],
        },
    )
    assert r.status_code == 200, r.text
    rep = r.json()
    it = rep["items"]["interference_check"]
    assert it["status"] == "warn" and it["value"] == 1
    assert it["details"]["overlap_volume_mm3"] == pytest.approx(1500.0, rel=0.01)
    assert rep["inputs"]["has_mating_parts"] is True and rep["inputs"]["mating_part_count"] == 1

    # 直接 step_path：默认（data_dir 白名单外）→ 403 PATH_NOT_ALLOWED
    payload = {
        "project_id": "b5-main",
        "version": 1,
        "material_id": "aluminum_6061_t6",
        "mating_parts": [_mate(box_files["step"], 35.0)],
    }
    r = tc.post("/api/v2/engineering/analyze", json=payload)
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "PATH_NOT_ALLOWED"

    # 显式白名单该目录后 → 200
    app.state.export_allowed_roots = [str(Path(box_files["step"]).parent)]
    r = tc.post("/api/v2/engineering/analyze", json=payload)
    assert r.status_code == 200, r.text
    assert r.json()["items"]["interference_check"]["value"] == 1

    # 路径穿越 '..' → 400 PATH_TRAVERSAL_DETECTED
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "project_id": "b5-main",
            "version": 1,
            "material_id": "aluminum_6061_t6",
            "mating_parts": [_mate("/etc/../etc/passwd.step", 35.0)],
        },
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"

    # 白名单内不存在的文件 → 404 FILE_NOT_FOUND
    missing = str(Path(box_files["step"]).parent / "missing.step")
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "project_id": "b5-main",
            "version": 1,
            "material_id": "aluminum_6061_t6",
            "mating_parts": [_mate(missing, 35.0)],
        },
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "FILE_NOT_FOUND"

    # 配对件 project 不存在 / 版本不存在 → 404
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "project_id": "b5-main",
            "version": 1,
            "material_id": "aluminum_6061_t6",
            "mating_parts": [{"part_id": "B", "project_id": "nope", "version": 1}],
        },
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "project_id": "b5-main",
            "version": 1,
            "material_id": "aluminum_6061_t6",
            "mating_parts": [{"part_id": "B", "project_id": "b5-mate", "version": 9}],
        },
    )
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"

    # 配对件 part_id=main 冲突 → 422 INVALID_MATING_PART
    r = tc.post("/api/v2/engineering/analyze", json={**payload, "mating_parts": [_mate(box_files["step"], 35.0, part_id="main")]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_MATING_PART"


# --------------------------------------------------------------------------- #
# 2) cost_estimate 透明参数化估算
# --------------------------------------------------------------------------- #
def test_cost_estimator_fdm_formula_contract():
    res = estimate_fdm_cost(
        material_id="pla",
        volume_mm3=25000.0,
        surface_area_mm2=7000.0,
        infill_fraction=0.2,
        shell_thickness_mm=1.2,
        quantity=1,
    )
    # 强制口径
    assert res["is_estimate"] is True
    assert res["basis"] == COST_BASIS == "parametric_reference_model"
    assert res["currency"] == COST_CURRENCY == "CNY"
    assert res["disclaimer"] == COST_DISCLAIMER == "公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准"
    assert res["is_price_quote"] is False
    assert res["module"] == "cost_estimator" and res["process"] == "fdm_3d_print"

    # 独立手算（公开参考参数）：壳层 7000×1.2=8400；芯部 16600×0.2=3320；有效体积 11720 mm³
    eff = 8400.0 + 0.2 * 16600.0
    assert res["inputs"]["effective_volume_mm3"] == pytest.approx(eff, rel=1e-9)
    mass_mid = eff / 1000.0 * 1.24
    mat_mid = mass_mid * 0.11
    mach_mid = (eff / 14400.0) * 10.0
    setup_mid = 10.0
    assert res["unit_cost"]["mid"] == pytest.approx(mat_mid + mach_mid + setup_mid, abs=2e-3)
    assert res["unit_cost"]["min"] <= res["unit_cost"]["mid"] <= res["unit_cost"]["max"]
    assert res["unit_cost"]["min"] < res["unit_cost"]["max"]
    assert res["total_cost"]["mid"] == pytest.approx(res["unit_cost"]["mid"], abs=1e-3)

    # breakdown 分项求和一致 + 中间量公开
    per = res["breakdown"]["per_unit"]
    for tier in ("min", "mid", "max"):
        s = per["material"][tier] + per["machine_time"][tier] + per["setup_amortized"][tier]
        assert per["unit_total"][tier] == pytest.approx(s, abs=2e-3)
    assert res["breakdown"]["intermediate"]["print_mass_g"]["mid"] == pytest.approx(mass_mid, abs=1e-3)
    assert res["breakdown"]["intermediate"]["print_time_h"]["mid"] == pytest.approx(eff / 14400.0, abs=1e-3)
    assert "extrusion_rate_mm3_per_h" in res["breakdown"]["rates_reference"]
    assert any("非实时" in a or "非供应商实时报价" in a for a in res["assumptions"])
    assert "核价" in res["disclaimer"]

    # 缺表面积 → 100% 实心退化并写明
    res_solid = estimate_fdm_cost(material_id="pla", volume_mm3=10000.0, quantity=1)
    assert res_solid["inputs"]["effective_volume_basis"] == "solid_100pct_fallback_no_surface_area"
    assert res_solid["inputs"]["effective_volume_mm3"] == pytest.approx(10000.0, rel=1e-9)


def test_cost_estimator_cnc_formula_contract():
    res = estimate_cnc_cost(
        material_id="aluminum_6061_t6",
        volume_mm3=25000.0,
        bbox_size_mm=[50.0, 50.0, 10.0],
        setup_count=1,
        quantity=1,
    )
    assert res["is_estimate"] is True and res["basis"] == "parametric_reference_model"
    assert res["currency"] == "CNY" and res["disclaimer"] == COST_DISCLAIMER
    # 毛坯 60×60×20 = 72000；去料 47000；质量 0.1944 kg；MRR 2000 mm³/min
    assert res["inputs"]["stock_volume_mm3"] == pytest.approx(72000.0, rel=1e-9)
    assert res["inputs"]["removed_volume_mm3"] == pytest.approx(47000.0, rel=1e-9)
    mass_mid = 72000.0 * 2.70e-6
    mat_mid = mass_mid * 35.0
    mach_mid = (47000.0 / 2000.0 / 60.0) * 100.0
    one_time_mid = 200.0 + 1 * 50.0
    assert res["unit_cost"]["mid"] == pytest.approx(mat_mid + mach_mid + one_time_mid, abs=2e-3)
    assert res["unit_cost"]["min"] <= res["unit_cost"]["mid"] <= res["unit_cost"]["max"]
    per = res["breakdown"]["per_unit"]
    for tier in ("min", "mid", "max"):
        s = per["material"][tier] + per["machine_time"][tier] + per["programming_amortized"][tier] + per["setup_amortized"][tier]
        assert per["unit_total"][tier] == pytest.approx(s, abs=2e-3)
    assert res["breakdown"]["intermediate"]["stock_mass_kg"]["mid"] == pytest.approx(mass_mid, abs=1e-6)
    assert res["breakdown"]["intermediate"]["machining_time_h"]["mid"] == pytest.approx(47000.0 / 2000.0 / 60.0, abs=1e-4)
    assert "mrr_mm3_per_min" in res["breakdown"]["rates_reference"]

    # setup_count=2：装夹费摊薄加倍
    res2 = estimate_cnc_cost(material_id="aluminum_6061_t6", volume_mm3=25000.0, bbox_size_mm=[50, 50, 10], setup_count=2)
    assert res2["unit_cost"]["mid"] == pytest.approx(res["unit_cost"]["mid"] + 50.0, abs=2e-3)


def test_cost_estimator_quantity_amortization():
    for process, kwargs in (
        ("fdm_3d_print", dict(material_id="pla", volume_mm3=25000.0, surface_area_mm2=7000.0)),
        ("cnc_milling", dict(material_id="aluminum_6061_t6", volume_mm3=25000.0, bbox_size_mm=[50.0, 50.0, 10.0])),
    ):
        q1 = estimate_cost(process=process, quantity=1, **kwargs)
        q10 = estimate_cost(process=process, quantity=10, **kwargs)
        assert q10["unit_cost"]["mid"] < q1["unit_cost"]["mid"]  # 起步/编程费摊薄后单价严格更低
        assert q10["unit_cost"]["min"] < q1["unit_cost"]["min"]
        assert q10["unit_cost"]["max"] < q1["unit_cost"]["max"]
        assert q10["total_cost"]["mid"] == pytest.approx(q10["unit_cost"]["mid"] * 10, abs=0.05)
        assert q10["total_cost"]["mid"] < q1["total_cost"]["mid"] * 10
        # 摊薄差额 = 一次性费用 × (1 − 1/10)
        eff_q1 = q1["total_cost"]["mid"] - (q1["unit_cost"]["mid"] - q1["breakdown"]["per_unit"]["unit_total"]["mid"])
        if process == "cnc_milling":
            one_time = 200.0 + 50.0
        else:
            one_time = 10.0
        assert q1["unit_cost"]["mid"] - q10["unit_cost"]["mid"] == pytest.approx(one_time * 0.9, abs=0.02)


@pytest.mark.parametrize(
    "fn_kwargs, code",
    [
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=0.0), "INVALID_VOLUME"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=-10.0), "INVALID_VOLUME"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=float("nan")), "INVALID_VOLUME"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, quantity=0), "INVALID_QUANTITY"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, quantity=-2), "INVALID_QUANTITY"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, quantity=1.5), "INVALID_QUANTITY"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, quantity=True), "INVALID_QUANTITY"),
        (dict(process="fdm_3d_print", material_id="unobtainium", volume_mm3=1000.0), "UNKNOWN_MATERIAL"),
        (dict(process="laser_sintering", material_id="pla", volume_mm3=1000.0), "INVALID_PROCESS"),
        (dict(process="fdm_3d_print", material_id="aluminum_6061_t6", volume_mm3=1000.0), "MATERIAL_NOT_SUPPORTED_FOR_PROCESS"),
        (dict(process="cnc_milling", material_id="pla", volume_mm3=1000.0, bbox_size_mm=[10, 10, 10]), "MATERIAL_NOT_SUPPORTED_FOR_PROCESS"),
        (dict(process="cnc_milling", material_id="aluminum_6061_t6", volume_mm3=1000.0), "INVALID_BBOX"),
        (dict(process="cnc_milling", material_id="aluminum_6061_t6", volume_mm3=1000.0, bbox_size_mm=[10, 0, 10]), "INVALID_BBOX"),
        (dict(process="cnc_milling", material_id="aluminum_6061_t6", volume_mm3=1e9, bbox_size_mm=[10, 10, 10]), "INVALID_BBOX"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, infill_fraction=1.5), "INVALID_INFILL_FRACTION"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, shell_thickness_mm=0.0), "INVALID_SHELL_THICKNESS"),
        (dict(process="cnc_milling", material_id="aluminum_6061_t6", volume_mm3=1000.0, bbox_size_mm=[10, 10, 10], setup_count=0), "INVALID_SETUP_COUNT"),
        (dict(process="fdm_3d_print", material_id="pla", volume_mm3=1000.0, currency="USD"), "UNSUPPORTED_CURRENCY"),
    ],
)
def test_cost_estimator_invalid_params_structured_errors(fn_kwargs, code):
    with pytest.raises(EngineeringInputError) as ei:
        estimate_cost(**fn_kwargs)
    assert ei.value.code == code
    assert isinstance(ei.value, ValueError)
    assert str(ei.value)
    assert ei.value.to_dict()["code"] == code


def test_analyze_include_estimates_p01_p02_p03(part_runs):
    cases = [("P01", "aluminum_6061_t6", "cnc_milling"), ("P02", "steel_304", "cnc_milling"), ("P03", "pla", "fdm_3d_print")]
    for part, mat, expected_proc in cases:
        run = part_runs[part]
        rep = analyze(
            step_path=run.build["step_path"],
            stl_path=run.build["stl_path"],
            material_id=mat,
            part_spec=load_spec(part),
            include_estimates=True,
        )
        assert rep["process"]["resolved"] == expected_proc
        it = rep["items"]["cost_estimate"]
        assert it["status"] == "info" and it["unit"] == "CNY"
        assert it["details"]["is_estimate"] is True
        assert it["details"]["basis"] == COST_BASIS
        assert it["details"]["currency"] == "CNY"
        assert it["details"]["disclaimer"] == COST_DISCLAIMER
        assert "parametric_reference_model" in it["basis"]
        est = it["details"]["estimate"]
        assert est["disclaimer"] == COST_DISCLAIMER
        assert est["process"] == expected_proc and est["material_id"] == mat
        u = est["unit_cost"]
        assert 0 < u["min"] <= u["mid"] <= u["max"]
        assert it["value"] == pytest.approx(u["mid"], abs=1e-9)
        assert est["inputs"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3[part], rel=1e-3)
        # breakdown 明细齐全且分项求和一致
        per = est["breakdown"]["per_unit"]
        for tier in ("min", "mid", "max"):
            comps = [v[tier] for k, v in per.items() if k != "unit_total"]
            assert sum(comps) == pytest.approx(per["unit_total"][tier], abs=2e-3)
        if expected_proc == "fdm_3d_print":
            assert est["inputs"]["effective_volume_basis"].startswith("simplified_shell_model")
            assert it["details"]["estimate"]["breakdown"]["intermediate"]["print_mass_g"]["mid"] < ANALYTIC_VOLUME_MM3[part] / 1000.0 * 1.24
        else:
            assert est["inputs"]["stock_volume_mm3"] > ANALYTIC_VOLUME_MM3[part]
            assert est["inputs"]["removed_volume_mm3"] > 0


def test_analyze_include_estimates_unavailable_reasons(box_files):
    # 只有 bbox 无体积 → 工艺可判但 cost 诚实 unavailable
    rep = analyze(measurement={"bbox_size": [10.0, 10.0, 10.0]}, material_id="pla", include_estimates=True)
    it = rep["items"]["cost_estimate"]
    assert it["status"] == "unavailable" and it["value"] is None
    assert it["reason"] == "insufficient_geometry_for_cost"
    assert it["details"]["implemented"] is True
    # 无材料 → auto 无法判工艺 → process_not_resolved
    rep2 = analyze(step_path=box_files["step"], include_estimates=True)
    it2 = rep2["items"]["cost_estimate"]
    assert it2["status"] == "unavailable" and it2["reason"] == "process_not_resolved"
    # 显式 FDM + 金属 → MATERIAL_NOT_SUPPORTED_FOR_PROCESS 诚实降级为 unavailable item
    rep3 = analyze(step_path=box_files["step"], material_id="aluminum_6061_t6", process="fdm_3d_print", include_estimates=True)
    it3 = rep3["items"]["cost_estimate"]
    assert it3["status"] == "unavailable" and it3["reason"] == "MATERIAL_NOT_SUPPORTED_FOR_PROCESS"
    # 未请求成本（仅 mating_parts 触发 extended）→ cost_estimate_not_requested
    rep4 = analyze(step_path=box_files["step"], material_id="aluminum_6061_t6", mating_parts=[])
    it4 = rep4["items"]["cost_estimate"]
    assert it4["status"] == "unavailable" and it4["reason"] == "cost_estimate_not_requested"
    # 非法 cost_quantity → ValueError（API 映射 422）
    with pytest.raises(ValueError):
        analyze(step_path=box_files["step"], material_id="pla", include_estimates=True, cost_quantity=0)


def test_cost_estimate_api_endpoint(tmp_path, part_runs, box_files):
    app, tc = _make_app(tmp_path)

    # 1) FDM 200：公式与强制字段
    r = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={
            "process": "fdm_3d_print",
            "material_id": "pla",
            "volume_mm3": 25000.0,
            "surface_area_mm2": 7000.0,
            "quantity": 1,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["is_estimate"] is True and body["basis"] == "parametric_reference_model"
    assert body["currency"] == "CNY"
    assert body["disclaimer"] == "公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准"
    eff = 8400.0 + 0.2 * 16600.0
    expected_mid = eff / 1000.0 * 1.24 * 0.11 + (eff / 14400.0) * 10.0 + 10.0
    assert body["unit_cost"]["mid"] == pytest.approx(expected_mid, abs=2e-3)
    assert body["unit_cost"]["min"] <= body["unit_cost"]["mid"] <= body["unit_cost"]["max"]

    # 2) 批量 quantity=10 单价严格更低
    r10 = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={
            "process": "fdm_3d_print",
            "material_id": "pla",
            "volume_mm3": 25000.0,
            "surface_area_mm2": 7000.0,
            "quantity": 10,
        },
    )
    assert r10.status_code == 200, r10.text
    assert r10.json()["unit_cost"]["mid"] < body["unit_cost"]["mid"]

    # 3) measurement 别名输入 + auto 工艺解析
    r = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={
            "process": "auto",
            "material_id": "aluminum_6061_t6",
            "measurement": {"volume": 25000.0, "area": 7000.0, "bbox_size": [50.0, 50.0, 10.0]},
        },
    )
    assert r.status_code == 200, r.text
    cnc = r.json()
    assert cnc["process"] == "cnc_milling"
    expected_cnc_mid = 72000.0 * 2.70e-6 * 35.0 + (47000.0 / 2000.0 / 60.0) * 100.0 + 250.0
    assert cnc["unit_cost"]["mid"] == pytest.approx(expected_cnc_mid, abs=2e-3)

    # 4) project 引用已有版本几何（P01）
    store: ProjectStore = app.state.store
    run = part_runs["P01"]
    store.create_project("cost-demo", project_id="cost-demo")
    store.save_version(
        "cost-demo",
        1,
        spec=load_spec("P01"),
        script="",
        artifacts={"step": run.build["step_path"], "stl": run.build["stl_path"]},
    )
    r = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={"process": "cnc_milling", "material_id": "aluminum_6061_t6", "project_id": "cost-demo", "version": 1},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["inputs"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"], rel=1e-3)
    assert body["unit_cost"]["min"] <= body["unit_cost"]["mid"] <= body["unit_cost"]["max"]

    # 5) 结构化错误
    err_cases = [
        ({"process": "fdm_3d_print", "material_id": "pla", "volume_mm3": 1000.0, "quantity": 0}, "INVALID_QUANTITY"),
        ({"process": "fdm_3d_print", "material_id": "unobtainium", "volume_mm3": 1000.0}, "UNKNOWN_MATERIAL"),
        ({"process": "laser", "material_id": "pla", "volume_mm3": 1000.0}, "INVALID_PROCESS"),
        ({"process": "fdm_3d_print", "material_id": "pla", "volume_mm3": 1000.0, "infill_fraction": 2.0}, "INVALID_INFILL_FRACTION"),
        ({"process": "cnc_milling", "material_id": "aluminum_6061_t6", "volume_mm3": 1000.0}, "INVALID_BBOX"),
        ({"process": "fdm_3d_print", "material_id": "pla"}, "MISSING_GEOMETRY_INPUT"),
        ({"process": "fdm_3d_print", "material_id": "pla", "volume_mm3": 1000.0, "currency": "USD"}, "UNSUPPORTED_CURRENCY"),
        ({"process": "fdm_3d_print", "material_id": "pla", "volume_mm3": -5.0}, "INVALID_VOLUME"),
    ]
    for payload, code in err_cases:
        r = tc.post("/api/v2/engineering/cost-estimate", json=payload)
        assert r.status_code == 422, (code, r.text)
        err = r.json()["error"]
        assert r.json()["ok"] is False and err["code"] == code and err["message"]


# --------------------------------------------------------------------------- #
# 3) fea_stress：诚实探测 + 一阶解析公式
# --------------------------------------------------------------------------- #
def test_fea_probe_honest_current_env_and_mock_installed():
    res = probe_fea_solvers()
    assert res["module"] == "engineering_fea_status"
    assert res["available"] is False
    assert res["solvers"] == []
    assert res["reasons"] == ["fea_solver_not_installed"]
    assert res["fea_executed"] is False
    assert res["checked_candidates"]
    assert "ccx" in res["checked_candidates"] and "ElmerSolver" in res["checked_candidates"]
    assert "绝不冒充" in res["execution_note"]

    # 可注入 mock：探测到 ccx
    res_mock = probe_fea_solvers(which=lambda name: "/opt/ccx/bin/ccx" if name == "ccx" else None)
    assert res_mock["available"] is True
    assert res_mock["solvers"] == [{"name": "ccx", "executable": "/opt/ccx/bin/ccx"}]
    assert res_mock["reasons"] == []
    assert res_mock["fea_executed"] is False

    # 用真实 shutil.which 交叉核对（不依赖特定机器）
    assert res["available"] == any(shutil.which(n) for n in res["checked_candidates"])


def test_fea_status_api_and_mock_installed(tmp_path, monkeypatch):
    _app, tc = _make_app(tmp_path)
    r = tc.get("/api/v2/engineering/fea-status")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["available"] is False and body["reasons"] == ["fea_solver_not_installed"]

    def fake_which(name):
        return "/usr/local/bin/ElmerSolver" if name == "ElmerSolver" else None

    monkeypatch.setattr(stress_mod.shutil, "which", fake_which)
    r = tc.get("/api/v2/engineering/fea-status")
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["solvers"] == [{"name": "ElmerSolver", "executable": "/usr/local/bin/ElmerSolver"}]
    assert body["reasons"] == []


def test_analytical_stress_three_classical_formulas_precision():
    # 1) 悬臂梁端部集中力：F=1000 N, L=200 mm, b=20, h=10, Q235 (E=206000 MPa, σy=235 MPa)
    lc1 = {
        "type": "cantilever_end_load",
        "load_n": 1000.0,
        "length_mm": 200.0,
        "section": {"type": "rectangle", "b_mm": 20.0, "h_mm": 10.0},
        "material_id": "steel_q235",
    }
    r1 = compute_analytical_stress(lc1)
    I1 = 20.0 * 10.0**3 / 12.0
    Z1 = 20.0 * 10.0**2 / 6.0
    M1 = 1000.0 * 200.0
    sigma1 = M1 / Z1
    delta1 = 1000.0 * 200.0**3 / (3.0 * 206000.0 * I1)
    assert r1["results"]["max_bending_moment_nmm"] == pytest.approx(M1, rel=1e-9)
    assert r1["results"]["max_stress_mpa"] == pytest.approx(sigma1, rel=1e-9)
    assert r1["results"]["max_deflection_mm"] == pytest.approx(delta1, rel=1e-9)
    assert r1["results"]["safety_factor"] == pytest.approx(235.0 / sigma1, rel=1e-9)
    assert r1["results"]["deflection_label"] == "cantilever_tip_deflection_mm"
    assert r1["results"]["max_stress_mpa"] == pytest.approx(600.0, rel=1e-9)
    assert r1["results"]["safety_factor"] < 1.0  # 600 > 235
    assert r1["assessment"] == "nominal_stress_exceeds_reference"
    assert r1["warnings"]

    # 2) 简支梁跨中集中力：F=500 N, L=300 mm, b=10, h=20, 6061-T6 (E=68900, σy=276)
    lc2 = {
        "case": "simply_supported_center_load",
        "load_n": 500.0,
        "L_mm": 300.0,
        "section": {"type": "rectangle", "b_mm": 10.0, "h_mm": 20.0},
        "material_id": "aluminum_6061_t6",
    }
    r2 = compute_analytical_stress(lc2)
    I2 = 10.0 * 20.0**3 / 12.0
    Z2 = 10.0 * 20.0**2 / 6.0
    M2 = 500.0 * 300.0 / 4.0
    sigma2 = M2 / Z2
    delta2 = 500.0 * 300.0**3 / (48.0 * 68900.0 * I2)
    assert r2["results"]["max_bending_moment_nmm"] == pytest.approx(M2, rel=1e-9)
    assert r2["results"]["max_stress_mpa"] == pytest.approx(sigma2, rel=1e-9)
    assert r2["results"]["max_deflection_mm"] == pytest.approx(delta2, rel=1e-9)
    assert r2["results"]["safety_factor"] == pytest.approx(276.0 / sigma2, rel=1e-9)
    assert r2["results"]["max_stress_mpa"] == pytest.approx(56.25, rel=1e-9)
    assert r2["assessment"] == "nominal_stress_below_reference"

    # 3) 单轴拉压：F=5000 N, 10×20 截面 (A=200), L=100, Q235
    lc3 = {
        "type": "uniaxial_tension",
        "load_n": 5000.0,
        "length_mm": 100.0,
        "b_mm": 10.0,
        "h_mm": 20.0,
        "material_id": "steel_q235",
    }
    r3 = compute_analytical_stress(lc3)
    A3 = 10.0 * 20.0
    sigma3 = 5000.0 / A3
    delta3 = 5000.0 * 100.0 / (206000.0 * A3)
    assert r3["results"]["max_bending_moment_nmm"] is None
    assert r3["results"]["max_stress_mpa"] == pytest.approx(sigma3, rel=1e-9)
    assert r3["results"]["max_deflection_mm"] == pytest.approx(delta3, rel=1e-9)
    assert r3["results"]["safety_factor"] == pytest.approx(235.0 / sigma3, rel=1e-9)
    assert r3["results"]["max_stress_mpa"] == pytest.approx(25.0, rel=1e-9)
    assert r3["results"]["deflection_label"] == "axial_elongation_mm"

    # 自定义截面（I 与 c_mm）与矩形等价
    lc_custom = {
        "type": "cantilever_end_load",
        "load_n": 1000.0,
        "length_mm": 200.0,
        "section": {"type": "custom", "area_mm2": 200.0, "second_moment_mm4": I1, "c_mm": 5.0},
        "material_id": "steel_q235",
    }
    rc = compute_analytical_stress(lc_custom)
    assert rc["results"]["max_stress_mpa"] == pytest.approx(sigma1, rel=1e-9)
    assert rc["results"]["max_deflection_mm"] == pytest.approx(delta1, rel=1e-9)

    # 强制诚实声明（三份结果都必须带）
    for rep in (r1, r2, r3, rc):
        assert rep["status"] == ANALYTICAL_STATUS == "analytical_estimate"
        assert rep["is_estimate"] is True
        assert rep["solver"] == ANALYTICAL_SOLVER == "analytical_beam_theory"
        assert rep["basis"] == "analytical_beam_theory"
        assert rep["disclaimer"] == ANALYTICAL_DISCLAIMER
        assert rep["disclaimer"] == (
            "仅为材料力学一阶解析公式参考，未执行 3D 有限元网格求解，未计入应力集中/圆角/局部屈曲/各向异性"
        )
        assert rep["fea_executed"] is False
        assert "mesh" not in rep and "contour" not in rep  # 不输出假网格/假云图
        assert any("未计入应力集中" in a or "未计入" in a for a in rep["assumptions"])
        assert rep["material_reference"]["reference_note"]


@pytest.mark.parametrize(
    "lc, code",
    [
        (None, "MISSING_LOAD_CASE"),
        ({}, "MISSING_LOAD_CASE"),
        ({"load_n": 1}, "INVALID_LOAD_CASE_TYPE"),
        ({"type": "buckling", "load_n": 1, "length_mm": 1, "section": {"type": "rectangle", "b_mm": 1, "h_mm": 1}, "material_id": "steel_q235"}, "INVALID_LOAD_CASE_TYPE"),
        ({"type": "cantilever_end_load", "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "steel_q235"}, "MISSING_LOAD"),
        ({"type": "cantilever_end_load", "load_n": 0, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "steel_q235"}, "INVALID_LOAD"),
        ({"type": "cantilever_end_load", "load_n": -5, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "steel_q235"}, "INVALID_LOAD"),
        ({"type": "cantilever_end_load", "load_n": 10, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "steel_q235"}, "MISSING_LENGTH"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 0, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "steel_q235"}, "INVALID_LENGTH"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "material_id": "steel_q235"}, "MISSING_SECTION"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 0}, "material_id": "steel_q235"}, "INVALID_SECTION"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "triangle"}, "material_id": "steel_q235"}, "INVALID_SECTION"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "custom", "area_mm2": 100}, "material_id": "steel_q235"}, "INVALID_SECTION"),
        ({"type": "uniaxial_tension", "load_n": 10, "length_mm": 100, "section": {"type": "custom"}, "material_id": "steel_q235"}, "INVALID_SECTION"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "material_id": "unobtainium"}, "UNKNOWN_MATERIAL"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}}, "MISSING_MATERIAL_PROPERTIES"),
        ({"type": "cantilever_end_load", "load_n": 10, "length_mm": 100, "section": {"type": "rectangle", "b_mm": 10, "h_mm": 10}, "youngs_modulus_mpa": 0, "yield_strength_mpa": 100}, "INVALID_MATERIAL_PROPERTIES"),
        ({"type": "uniaxial_tension", "load_n": 10, "length_mm": 100, "b_mm": 10, "h_mm": 10, "direction": "shear", "material_id": "steel_q235"}, "INVALID_LOAD_DIRECTION"),
    ],
)
def test_analytical_stress_invalid_inputs_structured_errors(lc, code):
    with pytest.raises(EngineeringInputError) as ei:
        compute_analytical_stress(lc)
    assert ei.value.code == code
    assert str(ei.value)
    assert ei.value.to_dict()["code"] == code


def test_analyze_load_case_and_missing_load_honest(box_files):
    lc = {
        "type": "cantilever_end_load",
        "load_n": 1000.0,
        "length_mm": 200.0,
        "section": {"type": "rectangle", "b_mm": 20.0, "h_mm": 10.0},
    }
    rep = analyze(
        step_path=box_files["step"],
        material_id="steel_q235",
        process="cnc_milling",
        load_case=lc,
    )
    it = rep["items"]["fea_stress"]
    assert it["status"] == "analytical_estimate"
    assert it["value"] == pytest.approx(600.0, rel=1e-9) and it["unit"] == "MPa"
    assert it["is_estimate"] is True
    assert it["solver"] == "analytical_beam_theory"
    assert it["disclaimer"] == ANALYTICAL_DISCLAIMER
    assert it["fea_executed"] is False
    assert it["details"]["status"] == "analytical_estimate"
    assert it["details"]["results"]["safety_factor"] == pytest.approx(235.0 / 600.0, rel=1e-9)
    assert it["details"]["material_reference"]["material_id"] == "steel_q235"
    assert rep["summary"]["counts"]["analytical_estimate"] == 1
    assert "fea_stress" not in rep["summary"]["warnings"]
    assert "fea_stress" not in rep["summary"]["unavailable"]

    # load_case 显式 material_id 优先于 analyze 的 material_id
    rep_override = analyze(
        step_path=box_files["step"],
        material_id="aluminum_6061_t6",
        load_case={**lc, "material_id": "steel_304"},
    )
    assert rep_override["items"]["fea_stress"]["details"]["material_reference"]["material_id"] == "steel_304"

    # 无 load_case（extended 模式）→ 诚实 unavailable + 精确 reasons
    rep_none = analyze(step_path=box_files["step"], material_id="steel_q235", include_estimates=True)
    itn = rep_none["items"]["fea_stress"]
    assert itn["status"] == "unavailable" and itn["value"] is None
    assert itn["reason"] in ("fea_solver_not_installed", "no_load_case_provided")
    assert "no_load_case_provided" in itn["details"]["reasons"]
    assert itn["details"]["implemented"] is True
    if not probe_fea_solvers()["available"]:
        assert "fea_solver_not_installed" in itn["details"]["reasons"]
        assert itn["reason"] == "fea_solver_not_installed"

    # 非法 load_case → 结构化报错
    with pytest.raises(EngineeringInputError) as ei:
        analyze(step_path=box_files["step"], material_id="steel_q235", load_case={"type": "cantilever_end_load", "load_n": 10})
    assert ei.value.code in ("MISSING_LENGTH", "MISSING_SECTION")


def test_analytical_stress_api_endpoint(tmp_path):
    _app, tc = _make_app(tmp_path)
    lc = {
        "type": "simply_supported_center_load",
        "load_n": 500.0,
        "length_mm": 300.0,
        "section": {"type": "rectangle", "b_mm": 10.0, "h_mm": 20.0},
        "material_id": "aluminum_6061_t6",
    }
    # 1) 嵌套 load_case
    r = tc.post("/api/v2/engineering/analytical-stress", json={"load_case": lc})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "analytical_estimate" and body["is_estimate"] is True
    assert body["solver"] == "analytical_beam_theory"
    assert body["disclaimer"] == ANALYTICAL_DISCLAIMER
    assert body["results"]["max_stress_mpa"] == pytest.approx(56.25, rel=1e-9)
    I = 10.0 * 20.0**3 / 12.0
    assert body["results"]["max_deflection_mm"] == pytest.approx(
        500.0 * 300.0**3 / (48.0 * 68900.0 * I), rel=1e-9
    )

    # 2) 扁平字段
    flat = {
        "type": "uniaxial_tension",
        "load_n": 5000.0,
        "length_mm": 100.0,
        "section": {"type": "rectangle", "b_mm": 10.0, "h_mm": 20.0},
        "material_id": "steel_q235",
    }
    r2 = tc.post("/api/v2/engineering/analytical-stress", json=flat)
    assert r2.status_code == 200, r2.text
    assert r2.json()["results"]["max_stress_mpa"] == pytest.approx(25.0, rel=1e-9)

    # 3) 结构化 422 错误
    cases = [
        ({}, "MISSING_LOAD_CASE"),
        ({"load_case": {}}, "MISSING_LOAD_CASE"),
        ({"load_case": {**lc, "type": "unknown_case"}}, "INVALID_LOAD_CASE_TYPE"),
        ({"load_case": {**lc, "section": {"type": "rectangle", "b_mm": 10.0, "h_mm": 0.0}}}, "INVALID_SECTION"),
        ({"load_case": {**lc, "load_n": None}}, "MISSING_LOAD"),
        ({"load_case": {**lc, "material_id": "unobtainium"}}, "UNKNOWN_MATERIAL"),
    ]
    for payload, code in cases:
        r = tc.post("/api/v2/engineering/analytical-stress", json=payload)
        assert r.status_code == 422, (code, r.text)
        assert r.json()["ok"] is False and r.json()["error"]["code"] == code

    # 4) analyze API 也可带 load_case / include_estimates，非法 load_case → 422
    rep = _app.state
    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "measurement": {"volume_mm3": 12000.0, "bbox_size": [40.0, 30.0, 10.0]},
            "material_id": "steel_q235",
            "process": "cnc_milling",
            "include_estimates": True,
            "load_case": lc,
        },
    )
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["items"]["fea_stress"]["status"] == "analytical_estimate"
    assert b["items"]["cost_estimate"]["status"] == "info"
    assert b["items"]["interference_check"]["status"] == "unavailable"
    assert b["items"]["interference_check"]["reason"] == "single_part_no_mating_geometry"

    r = tc.post(
        "/api/v2/engineering/analyze",
        json={
            "measurement": {"volume_mm3": 12000.0, "bbox_size": [40.0, 30.0, 10.0]},
            "material_id": "steel_q235",
            "load_case": {"type": "cantilever_end_load", "load_n": 10.0},
        },
    )
    assert r.status_code == 422, r.text
    assert r.json()["error"]["code"] in ("MISSING_LENGTH", "MISSING_SECTION")


# --------------------------------------------------------------------------- #
# 4) 向后兼容 & 文件卫生
# --------------------------------------------------------------------------- #
def test_default_single_part_backward_compat_with_reasons(box_files):
    rep = analyze(step_path=box_files["step"], material_id="aluminum_6061_t6", part_spec=load_spec("P01"))
    # 默认路径新增的 inputs 标志（旧键仍在）
    for k in ("material_id", "process_requested", "has_measurement", "has_part_spec", "has_step", "has_stl", "infill_fraction"):
        assert k in rep["inputs"]
    assert rep["inputs"]["include_estimates"] is False
    assert rep["inputs"]["has_mating_parts"] is False
    assert rep["inputs"]["has_load_case"] is False

    # 三项仍 unavailable + 旧文案 + 机器可读 reason
    for key, meta in NOT_IMPLEMENTED_ITEMS.items():
        it = rep["items"][key]
        assert it["status"] == "unavailable" and it["value"] is None and it["unit"] is None
        assert it["message"] == meta["message"]
        assert "待后续阶段接入真实" in it["message"] and "数据源" in it["message"]
        assert it["details"]["implemented"] is False
        assert isinstance(it.get("reason"), str) and it["reason"]
    assert rep["items"]["interference_check"]["reason"] == "single_part_no_mating_geometry"
    assert rep["items"]["cost_estimate"]["reason"] == "cost_estimate_not_requested"
    assert rep["items"]["fea_stress"]["reason"] in ("fea_solver_not_installed", "no_load_case_provided")
    assert rep["summary"]["counts"]["unavailable"] >= 3
    assert "analytical_estimate" not in rep["summary"]["counts"]


def test_new_files_have_no_local_absolute_paths_or_secrets():
    root = Path(__file__).resolve().parents[2]
    files = [
        root / "ais" / "engineering" / "errors.py",
        root / "ais" / "engineering" / "cost_estimator.py",
        root / "ais" / "engineering" / "stress.py",
        root / "ais" / "engineering" / "advisor.py",
        root / "ais" / "api_engineering.py",
    ]
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
    ]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker"
