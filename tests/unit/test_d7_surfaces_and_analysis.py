"""D7 复杂曲面与高级工程分析 契约单测（放样 / 扫掠 / 惯量 / 悬垂 / 诚实 FEA）。

覆盖（对应 handoff brief）：
  1. **复杂曲面真实建模**（build123d/OCCT 真实 B-rep 实体）：
     - Loft 多截面放样（圆→方、椭圆→圆、三截面、圆角矩形截面）：is_valid、单实体、
       闭合水密网格、体积、包围盒、STEP/STL 真导出 + 独立回读；
     - Sweep 沿 3D 路径扫掠（螺旋、3D 样条、圆弧；圆/矩形截面）：闭合与体积（螺旋体积
       对照路径长×截面积、圆弧体积闭式解析）；
     - Revolve 旋转体（空心圆筒闭式解析、圆环体）、Finned Heatsink 翅片散热体（闭式
       解析体积精确吻合）、Spline Extrude 周期样条拉伸、Fillet/Chamfer 变截面过渡体；
     - 曲面质量指标：离散高斯/平均曲率统计（球/圆环体与解析曲率对账）、最小壁厚采样
       （长方体=最小边、翅片散热体=底板厚）、闭合性与法向一致性；
     - 异常/自交参数结构化报错（SELF_INTERSECTION / INVALID_SECTION / INVALID_PROFILE /
       INVALID_FILLET / INVALID_PATH 等，绝不静默 clamp）。
  2. **高级工程分析**：
     - 质心与转动惯量张量：OCCT 与闭合网格两来源，长方体/圆柱/球/圆环体对账解析公式
       误差 ≤ 1e-4，平移不变性，主转动惯量与主轴正交，单位换算 g·mm² ↔ kg·m²；
     - 稳定性 / 静平衡：质心投影 vs 支撑凸包，倾覆裕度、倾覆角、稳定/临界/倾覆判定，
       任意重力方向与 2D 支撑点；
     - 一维稳态导热热阻（平壁串联 + 对流、圆筒壁径向）闭式公式误差 ≤ 1e-9，
       `analytical_estimate=true` + 假设 + 局限性；
     - 欧拉细长柱临界屈曲载荷 `Pcr = π²EI/(KL)²` 误差 ≤ 1e-9、长度系数预设、
       矩形/圆截面、长细比与屈服越界告警；
     - 3D 打印悬垂统计：长方体 0 悬垂 / L 形悬臂精确 300 mm²（>45° 与 >60°）、
       球冠解析面积、圆顶 0 悬垂、支撑区域连通分量、6 轴摆放建议；
     - FEA / CFD / 模态 / 疲劳诚实边界：探测无求解器时 `available=false`、
       `fea_solver_not_installed`、`status="unavailable"`、四类 performed 恒 false；
       注入求解器二进制仍诚实 unavailable；API 四端点恒 503 `SOLVER_UNAVAILABLE`。
  3. **独立 API**（`ais/api_advanced_d7.py`，`MOUNTED_IN_SERVER=True`（统一挂载 D 系列棒），12 条
     `/api/v2/advanced/*` 路由）：TestClient 全闭环、字节流导出头、`?meta=1`、
     错误信封；主 `ais/server.py` 已 include（openapi 含 advanced 路径）。
  4. **守卫**：11 个受保护文件相对 `4586ddb5`（rebase 后新基线；原基线
     `e3432149`）严格 0 字节；`ais/server.py` 单列只增不删 ≤ +12 行（统一挂载 D 系列）；
     `pyproject.toml` 0 字节、AST 零新依赖、socket 拦截零外呼、新增文件零本机路径/密钥、
     PROGRESS 顶部 D7 行。
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import socket
import subprocess
from pathlib import Path

import build123d as bd
import numpy as np
import pytest
import trimesh
from fastapi.testclient import TestClient

from ais.api_advanced_d7 import (
    API_PREFIX,
    MOUNTED_IN_SERVER,
    build_advanced_d7_router,
    create_advanced_d7_app,
)
from ais.engineering import advanced_analysis as AA
from ais.engineering import advanced_surfaces as AS
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "4586ddb592f1ed6c5fe9b7b44e2f65c5a17be31f"  # 原基线 e34321492428c616e852659339282e9f4c5c28e3（rebase 前）
CJK = __import__("re").compile(r"[\u4e00-\u9fff]")

PROTECTED = [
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

NEW_FILES = [
    REPO_ROOT / "ais" / "engineering" / "advanced_surfaces.py",
    REPO_ROOT / "ais" / "engineering" / "advanced_analysis.py",
    REPO_ROOT / "ais" / "api_advanced_d7.py",
    Path(__file__).resolve(),
]


# =========================================================================== #
# 共享夹具（每个曲面真建一次）
# =========================================================================== #
@pytest.fixture(scope="module")
def app_client():
    return TestClient(create_advanced_d7_app())


@pytest.fixture(scope="module")
def loft_cs():
    return AS.loft_circle_to_square()


@pytest.fixture(scope="module")
def loft_ec():
    return AS.loft_ellipse_to_circle()


@pytest.fixture(scope="module")
def sweep_helix():
    return AS.build_sweep(
        {"shape": "circle", "radius": 1.5},
        {"type": "helix", "pitch": 10.0, "height": 40.0, "radius": 12.0},
        name="helix_tube",
    )


@pytest.fixture(scope="module")
def sweep_spline():
    return AS.build_sweep(
        {"shape": "circle", "radius": 2.0},
        {"type": "spline", "points": [[0, 0, 0], [20, 0, 5], [40, 15, 10], [60, 10, 20]]},
        name="spline_tube",
    )


@pytest.fixture(scope="module")
def sweep_arc():
    return AS.build_sweep(
        {"shape": "rectangle", "width": 4.0, "height": 2.0},
        {"type": "arc", "radius": 20.0, "angle_deg": 90.0},
        name="arc_bar",
    )


@pytest.fixture(scope="module")
def heatsink():
    return AS.build_finned_heatsink()


@pytest.fixture(scope="module")
def spline_extrude():
    return AS.build_spline_extrude(
        [[18, 0], [5.5, 9.5], [-9, 15.6], [-18, 0], [-9, -15.6], [5.5, -9.5]], 15.0, name="lobed_extrude"
    )


@pytest.fixture(scope="module")
def fillet_trans():
    return AS.build_fillet_transition()


@pytest.fixture(scope="module")
def chamfer_trans():
    return AS.build_chamfer_transition()


@pytest.fixture(scope="module")
def torus_geom():
    return AS.build_torus(12.0, 3.0, name="ring")


@pytest.fixture(scope="module")
def box_geom():
    return AS.build_box(40.0, 30.0, 10.0, name="plate")


@pytest.fixture(scope="module")
def cyl_geom():
    return AS.build_cylinder(10.0, 30.0, name="shaft")


@pytest.fixture(scope="module")
def sphere_geom():
    return AS.build_sphere(10.0, name="ball")


@pytest.fixture(scope="module")
def l_bracket():
    col = bd.Box(10, 10, 20, align=(bd.Align.MIN, bd.Align.MIN, bd.Align.MIN))
    arm = bd.Box(30, 10, 5, align=(bd.Align.MIN, bd.Align.MIN, bd.Align.MIN)).moved(bd.Location((10, 0, 15)))
    return AS.SurfaceGeometry("l_bracket", col + arm, {"column_mm": [10, 10, 20], "arm_mm": [30, 10, 5]}, name="l_bracket")


@pytest.fixture(scope="module")
def dome_geom():
    pts = [[0.0, 0.0], [10.0, 0.0]]
    for i in range(1, 33):
        t = math.radians(90.0 * i / 32.0)
        pts.append([10.0 * math.cos(t), 10.0 * math.sin(t)])
    pts.append([0.0, 10.0])
    pts.append([0.0, 0.0])
    return AS.build_revolve(pts, name="dome")


# =========================================================================== #
# 1) Loft
# =========================================================================== #
def test_loft_circle_to_square_real_solid_and_exports(loft_cs, tmp_path):
    g = loft_cs
    assert g.surface_type == "loft"
    assert g.is_valid is True
    assert g.counts()["solids"] == 1
    # OCCT volume: smooth circle->square loft (~42,971 mm³)
    assert 40_000.0 < g.volume_mm3 < 45_000.0
    bb = g.bbox()
    assert bb["size_mm"][0] == pytest.approx(40.0, abs=0.01)
    assert bb["size_mm"][1] == pytest.approx(40.0, abs=0.01)
    assert bb["size_mm"][2] == pytest.approx(30.0, abs=0.01)
    assert g.centroid()[0] == pytest.approx(0.0, abs=1e-5)
    assert g.centroid()[1] == pytest.approx(0.0, abs=1e-5)

    rep = g.validate()
    assert rep["ok"] is True and rep["failures"] == []
    assert rep["checks"]["occt_is_valid"] is True
    assert rep["checks"]["mesh_watertight"] is True
    assert rep["checks"]["winding_consistent"] is True
    assert rep["checks"]["no_boundary_edges"] is True
    assert rep["checks"]["no_non_manifold_edges"] is True
    assert rep["checks"]["no_self_intersection"] is True
    assert rep["mesh"]["self_intersections"] == 0
    assert rep["mesh"]["volume_rel_error_vs_occt"] <= 0.10

    # Real STEP + STL export with independent read-back verification
    out1 = g.export_bundle(tmp_path / "a", stem="loft_cs")
    step = out1["files"]["step"]
    stl = out1["files"]["stl"]
    assert step["magic"] == "ISO-10303-21;"
    assert step["readback_valid"] is True
    assert step["closed_valid"] is True
    assert step["readback_volume_rel_error"] <= 1e-6
    assert step["readback_bbox_max_abs_error_mm"] <= 1e-4
    assert stl["closed_valid"] is True and stl["watertight"] is True
    assert stl["triangle_count"] > 50
    assert stl["volume_rel_error_vs_occt"] <= 0.05
    assert Path(step["path"]).read_bytes()[:13] == b"ISO-10303-21;"
    stl_bytes = Path(stl["path"]).read_bytes()
    assert len(stl_bytes) == 84 + 50 * stl["triangle_count"]
    assert hashlib.sha256(stl_bytes).hexdigest() == stl["sha256"]

    # Fixed export timestamp => byte-deterministic outputs
    out2 = g.export_bundle(tmp_path / "b", stem="loft_cs")
    assert out2["files"]["step"]["sha256"] == step["sha256"]
    assert out2["files"]["stl"]["sha256"] == stl["sha256"]


def test_loft_ellipse_to_circle_and_multisection(loft_ec):
    g = loft_ec
    assert g.is_valid and g.counts()["solids"] == 1
    bb = g.bbox()["size_mm"]
    assert bb[0] == pytest.approx(60.0, abs=0.01)
    assert bb[1] == pytest.approx(30.0, abs=0.01)
    assert bb[2] == pytest.approx(25.0, abs=0.01)
    assert 20_000.0 < g.volume_mm3 < 24_000.0
    rep = g.validate()
    assert rep["ok"] is True and rep["checks"]["mesh_watertight"] is True

    # 3-section smooth loft: circle -> rectangle -> circle
    multi = AS.build_loft(
        [
            {"shape": "circle", "radius": 15.0, "z": 0.0},
            {"shape": "rectangle", "width": 40.0, "height": 25.0, "z": 20.0},
            {"shape": "circle", "radius": 10.0, "z": 50.0},
        ],
        name="vase_multi",
    )
    assert multi.is_valid and multi.counts()["solids"] == 1
    assert multi.bbox()["size_mm"][2] == pytest.approx(50.0, abs=0.01)
    # smooth loft through the 40×25 middle rectangle may bulge slightly past it (B-spline overshoot)
    assert multi.bbox()["size_mm"][0] == pytest.approx(40.0, abs=0.5)
    assert multi.validate()["ok"] is True

    # rounded_rectangle section + offset center
    rr = AS.build_loft(
        [
            {"shape": "rounded_rectangle", "width": 40.0, "height": 30.0, "radius": 5.0, "z": 0.0},
            {"shape": "circle", "radius": 12.0, "z": 25.0, "cx": 4.0},
        ],
        name="rounded_loft",
    )
    assert rr.is_valid and rr.validate()["ok"] is True
    assert rr.bbox()["size_mm"][2] == pytest.approx(25.0, abs=0.05)


def test_loft_invalid_parameters_raise_structured_errors():
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft([{"shape": "circle", "radius": 10.0, "z": 0.0}])
    assert ei.value.code == "INVALID_SECTION"
    assert ei.value.to_dict()["details"]["section_count"] == 1

    # unordered z (no silent sorting / clamping)
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "circle", "radius": 10.0, "z": 10.0},
                {"shape": "rectangle", "width": 10.0, "height": 10.0, "z": 5.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"

    # duplicate z
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "circle", "radius": 10.0, "z": 5.0},
                {"shape": "rectangle", "width": 10.0, "height": 10.0, "z": 5.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"

    # negative radius must NOT be clamped to 0
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "circle", "radius": -5.0, "z": 0.0},
                {"shape": "rectangle", "width": 10.0, "height": 10.0, "z": 10.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"
    assert ei.value.details["value"] == -5.0

    # unknown section shape
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "triangle", "radius": 5.0, "z": 0.0},
                {"shape": "circle", "radius": 5.0, "z": 10.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"

    # rounded rectangle radius >= min(w,h)/2
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "rounded_rectangle", "width": 10.0, "height": 8.0, "radius": 4.0, "z": 0.0},
                {"shape": "circle", "radius": 5.0, "z": 10.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"

    # NaN rejected
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_loft(
            [
                {"shape": "circle", "radius": float("nan"), "z": 0.0},
                {"shape": "circle", "radius": 5.0, "z": 10.0},
            ]
        )
    assert ei.value.code == "INVALID_SECTION"


# =========================================================================== #
# 2) Sweep
# =========================================================================== #
def test_sweep_helix_real_solid_closed_and_volume(sweep_helix, tmp_path):
    g = sweep_helix
    assert g.surface_type == "sweep" and g.is_valid and g.counts()["solids"] == 1
    # volume ≈ centerline length × section area (tube radius 1.5)
    path_len = 4.0 * math.hypot(2.0 * math.pi * 12.0, 10.0)
    expected = path_len * math.pi * 1.5**2
    assert g.volume_mm3 == pytest.approx(expected, rel=0.01)
    rep = g.validate()
    assert rep["ok"] is True and rep["checks"]["mesh_watertight"] is True
    assert rep["checks"]["no_self_intersection"] is True
    bb = g.bbox()["size_mm"]
    assert 26.5 <= bb[0] <= 27.5 and 26.5 <= bb[1] <= 27.5
    assert 42.0 <= bb[2] <= 44.0
    exp = g.export_bundle(tmp_path, stem="helix_tube", formats=("stl",))
    assert exp["files"]["stl"]["closed_valid"] is True
    assert exp["files"]["stl"]["volume_rel_error_vs_occt"] <= 0.05


def test_sweep_spline_and_arc_closed_with_analytic_volume(sweep_spline, sweep_arc):
    g = sweep_spline
    assert g.is_valid and g.surface_type == "sweep"
    rep = g.validate()
    assert rep["ok"] is True and rep["checks"]["mesh_watertight"] is True
    bb = g.bbox()["size_mm"]
    assert bb[0] == pytest.approx(64.0, abs=2.5)  # capsule extends ±2 mm around endpoints
    assert 800.0 < g.volume_mm3 < 1000.0

    # rectangle 4×2 swept along a 90° arc (R=20): volume = arc_length × area exactly
    a = sweep_arc
    arc_len = 0.5 * math.pi * 20.0
    expected = arc_len * 4.0 * 2.0
    assert a.volume_mm3 == pytest.approx(expected, rel=1e-3)
    assert a.validate()["ok"] is True
    abb = a.bbox()["size_mm"]
    assert abb[0] == pytest.approx(21.0, abs=0.05)  # R + section height/2
    assert abb[1] == pytest.approx(21.0, abs=0.05)
    assert abb[2] == pytest.approx(4.0, abs=0.01)  # section width 4 maps to Z (plane normal to tangent)


def test_sweep_invalid_and_self_intersection_raise():
    # section extent (5 mm) >= helix curvature radius rho = (R² + (p/2π)²)/R ≈ 3.84 mm
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep({"shape": "circle", "radius": 5.0}, {"type": "helix", "pitch": 10.0, "height": 30.0, "radius": 3.0})
    assert ei.value.code == "SELF_INTERSECTION"
    assert ei.value.details["section_extent_mm"] == pytest.approx(5.0)
    assert ei.value.details["path_min_curvature_radius_mm"] < 5.0

    # rectangle diagonal extent >= arc radius
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep({"shape": "rectangle", "width": 30.0, "height": 2.0}, {"type": "arc", "radius": 10.0, "angle_deg": 90.0})
    assert ei.value.code == "SELF_INTERSECTION"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep({"shape": "circle", "radius": 1.0}, {"type": "helix", "pitch": -5.0, "height": 30.0, "radius": 10.0})
    assert ei.value.code == "INVALID_PATH"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep({"shape": "circle", "radius": 1.0}, {"type": "spiral", "radius": 10.0})
    assert ei.value.code == "INVALID_PATH"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep(
            {"shape": "circle", "radius": 1.0},
            {"type": "spline", "points": [[0, 0, 0], [0, 0, 0], [10, 0, 0]]},
        )
    assert ei.value.code == "INVALID_PATH"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep(
            {"shape": "triangle", "radius": 1.0}, {"type": "arc", "radius": 20.0, "angle_deg": 90.0}
        )
    assert ei.value.code == "INVALID_SECTION"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep(
            {"shape": "circle", "radius": 1.0},
            {"type": "arc", "radius": 20.0, "angle_deg": 90.0},
            transition="twist",
        )
    assert ei.value.code == "INVALID_PARAMETER"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_sweep({"shape": "circle", "radius": 1.0}, {"type": "arc", "radius": 20.0, "angle_deg": 400.0})
    assert ei.value.code == "INVALID_PATH"


def test_self_intersection_detector_catches_occt_bad_sweep_and_clean_torus(torus_geom):
    # Clean torus: 0 intersecting non-adjacent triangle pairs
    clean = torus_geom.validate()
    assert clean["mesh"]["self_intersections"] == 0
    assert clean["checks"]["no_self_intersection"] is True

    # Bypass the parameter pre-check to build a genuinely self-intersecting OCCT sweep
    helix = bd.Helix(pitch=10, height=30, radius=3)
    sec = bd.Plane(origin=(3, 0, 0), z_dir=(0, 1, 0)) * bd.Circle(5)
    bad_shape = bd.sweep(sec, path=helix)
    bad = AS.SurfaceGeometry("sweep", bad_shape, {"bypassed_precheck": True})
    assert bad.is_valid  # OCCT alone does not flag this self-intersection
    rep = AS.validate_surface(bad)
    assert rep["mesh"]["self_intersections"] > 0
    assert rep["checks"]["no_self_intersection"] is False
    assert rep["ok"] is False
    assert "no_self_intersection" in rep["failures"]
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS._finalize(bad, verify=True)
    assert ei.value.code == "SELF_INTERSECTION"


# =========================================================================== #
# 3) Revolve / Finned heatsink / Spline extrude / Fillet transition
# =========================================================================== #
def test_revolve_tube_and_torus_real(torus_geom):
    # hollow tube: annulus profile [[9,0],[15,0],[15,6],[9,6]] revolved 360° about Z
    tube = AS.build_revolve([[9.0, 0.0], [15.0, 0.0], [15.0, 6.0], [9.0, 6.0]], name="tube")
    expected = math.pi * (15.0**2 - 9.0**2) * 6.0
    assert tube.volume_mm3 == pytest.approx(expected, rel=1e-6)
    assert tube.is_valid
    rep = tube.validate()
    assert rep["ok"] is True and rep["checks"]["mesh_watertight"] is True
    # genus-1 hollow tube: Euler characteristic V - E + F = 0
    assert rep["mesh"]["euler_number"] == 0
    bb = tube.bbox()["size_mm"]
    assert bb[0] == pytest.approx(30.0, abs=0.01) and bb[2] == pytest.approx(6.0, abs=0.01)

    t = torus_geom
    assert t.surface_type == "torus" and t.is_valid
    assert t.volume_mm3 == pytest.approx(2.0 * math.pi**2 * 12.0 * 3.0**2, rel=1e-6)
    trep = t.validate()
    assert trep["ok"] is True and trep["mesh"]["euler_number"] == 0
    assert trep["checks"]["no_self_intersection"] is True
    tbb = t.bbox()["size_mm"]
    assert tbb[0] == pytest.approx(30.0, abs=0.01) and tbb[2] == pytest.approx(6.0, abs=0.01)


def test_finned_heatsink_analytic_volume_and_closure(heatsink, tmp_path):
    g = heatsink
    assert g.surface_type == "finned_heatsink" and g.is_valid
    analytic = g.parameters["analytic_volume_mm3"]
    assert g.volume_mm3 == pytest.approx(analytic, rel=1e-6)
    assert 7000.0 < g.volume_mm3 < 9000.0
    rep = g.validate()
    assert rep["ok"] is True
    assert rep["checks"]["mesh_watertight"] is True
    assert rep["checks"]["no_self_intersection"] is True
    assert rep["mesh"]["euler_number"] == 0  # central bore => torus topology
    bb = g.bbox()["size_mm"]
    assert bb[0] == pytest.approx(28.0, abs=0.01) and bb[1] == pytest.approx(28.0, abs=0.01)
    assert bb[2] == pytest.approx(20.0, abs=0.01)

    exp = g.export_bundle(tmp_path, stem="heatsink")
    assert exp["files"]["step"]["closed_valid"] is True
    assert exp["files"]["stl"]["closed_valid"] is True
    assert exp["files"]["stl"]["watertight"] is True

    # custom geometry: 2 fins, taller fins
    g2 = AS.build_finned_heatsink(
        inner_radius=5.0, core_radius=7.0, outer_radius=20.0, height=30.0,
        fin_count=2, fin_thickness=3.0, base_thickness=2.0, top_thickness=3.0,
    )
    assert g2.is_valid and g2.volume_mm3 == pytest.approx(g2.parameters["analytic_volume_mm3"], rel=1e-6)
    assert g2.validate()["ok"] is True


def test_revolve_invalid_and_self_intersection():
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[0.0, 0.0], [5.0, 0.0]])
    assert ei.value.code == "INVALID_PROFILE"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[-1.0, 0.0], [5.0, 0.0], [5.0, 5.0]])
    assert ei.value.code == "INVALID_PROFILE"
    assert ei.value.details["value"] == -1.0

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[0.0, 0.0], [5.0, 0.0], [10.0, 0.0]])
    assert ei.value.code == "DEGENERATE_PROFILE"

    # self-crossing profile polygon (bow-tie) explicitly rejected
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[1.0, 0.0], [10.0, 0.0], [10.0, 10.0], [1.0, 10.0], [10.0, 5.0], [1.0, 5.0]])
    assert ei.value.code in ("SELF_INTERSECTION", "DEGENERATE_PROFILE")

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[1.0, 0.0], [5.0, 0.0], [5.0, 5.0]], angle_deg=400.0)
    assert ei.value.code == "INVALID_PARAMETER"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_revolve([[1.0, 0.0], [5.0, 0.0], [5.0, 5.0]], angle_deg=0.0)
    assert ei.value.code == "INVALID_PARAMETER"

    # fins don't fit in height -> structured error, no silent shrink
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_finned_heatsink(height=10.0, fin_count=6, fin_thickness=2.0, base_thickness=2.0, top_thickness=2.0)
    assert ei.value.code == "INVALID_PROFILE"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_finned_heatsink(inner_radius=8.0, core_radius=6.0)
    assert ei.value.code == "INVALID_PROFILE"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_finned_heatsink(fin_count=0)
    assert ei.value.code == "INVALID_PROFILE"


def test_spline_extrude_real_solid(spline_extrude, tmp_path):
    g = spline_extrude
    assert g.surface_type == "spline_extrude" and g.is_valid and g.counts()["solids"] == 1
    # volume ≈ closed spline profile area × height
    assert g.volume_mm3 == pytest.approx(g.parameters["area_times_height_mm3"], rel=0.005)
    rep = g.validate()
    assert rep["ok"] is True
    assert rep["checks"]["mesh_watertight"] is True
    assert rep["checks"]["no_self_intersection"] is True
    assert g.bbox()["size_mm"][2] == pytest.approx(15.0, abs=0.01)
    exp = g.export_bundle(tmp_path, stem="lobed")
    assert exp["files"]["step"]["closed_valid"] is True
    assert exp["files"]["stl"]["closed_valid"] is True

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_spline_extrude([[0, 0], [10, 0]], 5.0)
    assert ei.value.code == "INVALID_SECTION"
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_spline_extrude([[0, 0], [10, 0], [0, 0]], 5.0)
    assert ei.value.code == "INVALID_SECTION"
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_spline_extrude([[0, 0], [10, 0], [5, 8]], -3.0)
    assert ei.value.code == "INVALID_PARAMETER"


def test_fillet_and_chamfer_transition(fillet_trans, chamfer_trans):
    f = fillet_trans
    c = chamfer_trans
    union_volume = math.pi * 10.0**2 * 20.0 + math.pi * 5.0**2 * 40.0
    for g in (f, c):
        assert g.is_valid and g.counts()["solids"] == 1
        rep = g.validate()
        assert rep["ok"] is True and rep["checks"]["mesh_watertight"] is True
        bb = g.bbox()["size_mm"]
        assert bb[0] == pytest.approx(20.0, abs=0.01)
        assert bb[2] == pytest.approx(60.0, abs=0.01)
    # concave fillet / chamfer ADD material above the sharp stepped union
    assert f.volume_mm3 == pytest.approx(9454.155, abs=0.05)
    assert c.volume_mm3 == pytest.approx(9495.987, abs=0.05)
    assert f.volume_mm3 > union_volume
    assert c.volume_mm3 > f.volume_mm3 > union_volume
    assert f.validate()["checks"]["no_self_intersection"] is True


def test_transition_invalid_fillet_and_chamfer():
    # radius >= shoulder width (R1-R2 = 5) -> structured error (no silent clamp)
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_fillet_transition(fillet_radius=5.0)
    assert ei.value.code == "INVALID_FILLET"
    assert ei.value.details["shoulder_width_mm"] == pytest.approx(5.0)

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_fillet_transition(fillet_radius=6.0)
    assert ei.value.code == "INVALID_FILLET"

    # radius >= top_height consumption
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_fillet_transition(fillet_radius=2.0, top_height=1.5)
    assert ei.value.code == "INVALID_FILLET"

    # base must be larger than top
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_fillet_transition(base_diameter=10.0, top_diameter=10.0)
    assert ei.value.code == "INVALID_SECTION"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_chamfer_transition(chamfer_size=5.0)
    assert ei.value.code == "INVALID_CHAMFER"

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_fillet_transition(fillet_radius=-1.0)
    assert ei.value.code == "INVALID_PARAMETER"


def test_primitives_analytic_volumes_and_invalid(box_geom, cyl_geom, sphere_geom, torus_geom):
    assert box_geom.volume_mm3 == pytest.approx(40 * 30 * 10, rel=1e-9)
    assert cyl_geom.volume_mm3 == pytest.approx(math.pi * 10.0**2 * 30.0, rel=1e-7)
    assert sphere_geom.volume_mm3 == pytest.approx(4.0 / 3.0 * math.pi * 10.0**3, rel=1e-6)
    assert torus_geom.volume_mm3 == pytest.approx(2.0 * math.pi**2 * 12.0 * 3.0**2, rel=1e-6)
    for g in (box_geom, cyl_geom, sphere_geom, torus_geom):
        assert g.is_valid and g.validate()["ok"] is True

    # OCCT sphere tessellation emits 2 zero-area pole triangles: cleaned & reported
    rep = sphere_geom.validate()
    assert rep["mesh"]["degenerate_faces_removed"] == 2
    assert rep["checks"]["mesh_watertight"] is True

    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_torus(5.0, 5.0)
    assert ei.value.code == "SELF_INTERSECTION"
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_box(-1.0, 10.0, 10.0)
    assert ei.value.code == "INVALID_PARAMETER"


def test_build_surface_dispatch_and_unknown_type():
    g = AS.build_surface({"type": "revolve", "params": {"profile": [[9, 0], [15, 0], [15, 6], [9, 6]]}})
    assert g.surface_type == "revolve" and g.is_valid
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_surface({"type": "hyperboloid_unicorn", "params": {}})
    assert ei.value.code == "UNKNOWN_SURFACE_TYPE"
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.build_surface({"type": "loft", "params": {}})
    assert ei.value.code == "MISSING_PARAMETER"
    cat = AS.surface_catalog()
    types = {x["type"] for x in cat["complex_surface_classes"]}
    assert {"loft", "sweep", "revolve", "finned_heatsink", "spline_extrude", "fillet_transition"} <= types


# =========================================================================== #
# 4) 质量指标
# =========================================================================== #
def test_quality_metrics_structure_and_closure(box_geom):
    q = box_geom.quality()
    assert q["quality_ok"] is True
    for key in ("gaussian", "mean_abs"):
        st = q["curvature"][key]
        for field in ("min", "max", "mean", "p95", "median", "count"):
            assert field in st and isinstance(st[field], (int, float))
        assert st["min"] <= st["median"] <= st["max"]
        assert st["min"] <= st["p95"] <= st["max"]
        assert st["units"]
        assert st["basis"]
    c = q["closure"]
    assert c["watertight"] is True and c["winding_consistent"] is True
    assert c["is_volume"] is True and c["normals_outward"] is True
    assert c["boundary_edges"] == 0 and c["non_manifold_edges"] == 0
    assert c["euler_number"] == 2
    assert q["assumptions"] and q["basis"]
    # thickness: box 40x30x10 -> min = 10 (through 40x30 faces), max = 40 (through 30x10 faces)
    th = q["thickness"]
    assert th["min_mm"] == pytest.approx(10.0, abs=0.01)
    assert th["max_mm"] == pytest.approx(40.0, abs=0.05)
    assert th["p05_mm"] >= th["min_mm"] - 1e-9
    assert th["hits"] == th["samples"] and th["missed_samples"] == 0


def test_quality_curvature_matches_analytic_on_sphere_and_torus(sphere_geom, torus_geom):
    # Sphere R=10: analytic H = 1/R = 0.1 1/mm (|H|), K = 1/R^2 = 0.01 1/mm^2
    qs = sphere_geom.quality(tolerance_mm=0.02, angular_tolerance_rad=0.05, thickness_samples=60)
    assert qs["quality_ok"] is True
    hs = qs["curvature"]["mean_abs"]
    gs = qs["curvature"]["gaussian"]
    assert hs["median"] == pytest.approx(0.1, rel=0.01)
    assert hs["p95"] == pytest.approx(0.1, rel=0.02)
    assert gs["median"] == pytest.approx(0.01, rel=0.01)
    assert gs["p95"] == pytest.approx(0.01, rel=0.02)

    # Torus R=12, r=3: principal curvatures k1=1/r, k2=cosφ/(R+r·cosφ); H = (k1+k2)/2
    # |H|: outer equator (1/r+1/(R+r))/2 = 0.2, inner equator (1/r−1/(R−r))/2 = 0.1111, median 1/(2r)=0.1667
    qt = torus_geom.quality(tolerance_mm=0.1, angular_tolerance_rad=0.3, thickness_samples=60)
    assert qt["quality_ok"] is True
    ht = qt["curvature"]["mean_abs"]
    gt = qt["curvature"]["gaussian"]
    assert ht["min"] == pytest.approx((1.0 / 3.0 - 1.0 / 9.0) / 2.0, abs=0.025)
    assert ht["median"] == pytest.approx(1.0 / (2.0 * 3.0), rel=0.02)
    assert ht["p95"] == pytest.approx((1.0 / 3.0 + 1.0 / 15.0) / 2.0, rel=0.05)
    assert abs(gt["mean"]) < 0.005  # Gauss–Bonnet: χ = 0 for a torus
    assert gt["p95"] == pytest.approx(1.0 / (3.0 * 15.0), rel=0.05)  # outer equator K = 1/(r(R+r))
    assert gt["min"] == pytest.approx(-1.0 / (3.0 * 9.0), abs=0.01)  # inner equator K = −1/(r(R−r))


def test_quality_thickness_box_cylinder_heatsink(box_geom, cyl_geom, heatsink, torus_geom):
    # cylinder R=10 H=30: inward normal from side wall hits opposite wall at 20 mm (diameter)
    qc = cyl_geom.quality(thickness_samples=80)
    assert qc["thickness"]["min_mm"] == pytest.approx(20.0, abs=0.2)
    assert qc["thickness"]["max_mm"] == pytest.approx(30.0, abs=0.1)
    # finned heat sink: base plate is 2 mm thick -> sampled min wall = 2 mm
    qh = heatsink.quality(thickness_samples=160)
    assert qh["thickness"]["min_mm"] == pytest.approx(2.0, abs=0.02)
    assert qh["quality_ok"] is True
    # torus tube diameter = 2*r = 6 mm
    qt = torus_geom.quality(tolerance_mm=0.05, angular_tolerance_rad=0.2, thickness_samples=80)
    assert qt["thickness"]["min_mm"] == pytest.approx(6.0, abs=0.05)


def test_quality_open_mesh_reports_not_closed(box_geom):
    mesh = box_geom.mesh(0.1, 0.3)
    assert mesh.is_watertight is True
    broken = mesh.copy()
    broken.update_faces(np.arange(len(broken.faces) - 1))  # drop one triangle -> open surface
    broken.remove_unreferenced_vertices()
    q = AS.mesh_quality_metrics(broken, thickness_samples=20)
    assert q["closure"]["watertight"] is False
    assert q["closure"]["boundary_edges"] > 0
    assert q["quality_ok"] is False
    # an isolated single triangle has no inward-facing opposite surface -> sampling fails honestly
    flat = trimesh.Trimesh(vertices=np.array([[0.0, 0.0, 0.0], [2.0, 0.0, 0.0], [0.0, 2.0, 0.0]]), faces=np.array([[0, 1, 2]]), process=False)
    with pytest.raises(AS.SurfaceGeometryError) as ei:
        AS.sample_wall_thickness(flat, samples=1)
    assert ei.value.code == "THICKNESS_SAMPLING_FAILED"


# =========================================================================== #
# 5) 质心与转动惯量张量
# =========================================================================== #
def test_inertia_box_cylinder_analytic_within_1e4(box_geom, cyl_geom):
    # --- Box 40×30×10, aluminum 6061-T6 (2.70 g/cm³ from material library) ---
    r = AA.compute_inertia(box_geom, material_id="aluminum_6061_t6")
    assert r["analysis"] == "inertia_tensor" and r["executed"] is True
    assert r["density"]["density_source"] == "material_library"
    assert r["density_g_cm3"] == 2.70
    an = AA.analytic_box_inertia(40.0, 30.0, 10.0, 2.70)
    assert r["mass_g"] == pytest.approx(an["mass_g"], rel=1e-4)
    assert r["mass_g"] == pytest.approx(32.4, rel=1e-6)
    assert r["volume_mm3"] == pytest.approx(12000.0, rel=1e-9)
    assert r["centroid_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-6)
    for i in range(3):
        for j in range(3):
            assert r["inertia_tensor_g_mm2"][i][j] == pytest.approx(an["inertia_tensor_g_mm2"][i][j], rel=1e-4, abs=1e-6)
    # kg·m² conversion: g·mm² × 1e-9
    for i in range(3):
        assert r["inertia_tensor_kg_m2"][i][i] == pytest.approx(r["inertia_tensor_g_mm2"][i][i] * 1e-9, rel=1e-9)
    assert r["principal_moments_g_mm2"]["sorted_ascending"] == pytest.approx([2700.0, 4590.0, 6750.0], rel=1e-4)
    assert r["checks"]["positive_definite"] is True
    assert r["checks"]["principal_triangle_inequality"] is True
    # orthonormal principal axes
    axes = np.array(r["principal_axes"], dtype=float)
    assert np.allclose(axes @ axes.T, np.eye(3), atol=1e-6)
    assert abs(np.linalg.det(axes)) == pytest.approx(1.0, abs=1e-6)

    # --- Cylinder R=10 H=30, steel_304 (8.00 g/cm³) ---
    rc = AA.compute_inertia(cyl_geom, material_id="steel_304")
    anc = AA.analytic_cylinder_inertia(10.0, 30.0, 8.0)
    assert rc["mass_g"] == pytest.approx(anc["mass_g"], rel=1e-4)
    assert rc["mass_g"] == pytest.approx(75.39822368615503, rel=1e-6)
    for i in range(3):
        for j in range(3):
            assert rc["inertia_tensor_g_mm2"][i][j] == pytest.approx(anc["inertia_tensor_g_mm2"][i][j], rel=1e-4, abs=1e-6)
    # Izz = m r²/2; Ixx = Iyy = m(3r² + h²)/12
    assert rc["diagonal_moments_g_mm2"]["Izz"] == pytest.approx(rc["mass_g"] * 100.0 / 2.0, rel=1e-4)
    assert rc["diagonal_moments_g_mm2"]["Ixx"] == pytest.approx(rc["mass_g"] * (300.0 + 900.0) / 12.0, rel=1e-4)


def test_inertia_torus_sphere_and_translation_invariance(torus_geom, sphere_geom):
    rt = AA.compute_inertia(torus_geom, density_g_cm3=1.0)
    ant = AA.analytic_torus_inertia(12.0, 3.0, 1.0)
    assert rt["mass_g"] == pytest.approx(ant["mass_g"], rel=1e-6)
    for i in range(3):
        for j in range(3):
            assert rt["inertia_tensor_g_mm2"][i][j] == pytest.approx(ant["inertia_tensor_g_mm2"][i][j], rel=1e-4, abs=1e-5)
    assert rt["principal_moments_g_mm2"]["sorted_ascending"][0] == pytest.approx(ant["inertia_tensor_g_mm2"][0][0], rel=1e-4)

    rs = AA.compute_inertia(sphere_geom, density_g_cm3=2.0)
    ans = AA.analytic_sphere_inertia(10.0, 2.0)
    assert rs["mass_g"] == pytest.approx(ans["mass_g"], rel=1e-5)
    for i in range(3):
        assert rs["inertia_tensor_g_mm2"][i][i] == pytest.approx(ans["inertia_tensor_g_mm2"][i][i], rel=1e-4)
        assert rs["inertia_tensor_g_mm2"][i][i] == pytest.approx(0.4 * rs["mass_g"] * 100.0, rel=1e-4)

    # Translation invariance: moved box keeps the same centroidal inertia, centroid moves
    moved_shape = bd.Box(40, 30, 10).moved(bd.Location((100.0, -50.0, 25.0)))
    moved = AS.SurfaceGeometry("box", moved_shape, {})
    rm = AA.compute_inertia(moved, density_g_cm3=2.70)
    assert rm["centroid_mm"] == pytest.approx([100.0, -50.0, 25.0], abs=1e-6)
    base = AA.compute_inertia(AS.build_box(40, 30, 10, verify=False), density_g_cm3=2.70)
    for i in range(3):
        assert rm["inertia_tensor_g_mm2"][i][i] == pytest.approx(base["inertia_tensor_g_mm2"][i][i], rel=1e-6)


def test_inertia_mesh_source_within_1e4_and_invalid_inputs(box_geom, cyl_geom):
    # OCCT-derived closed mesh, box: exact (planar facets)
    rb = AA.compute_inertia(box_geom, density_g_cm3=2.70, source="mesh")
    assert rb["method"] == "trimesh_mesh_integration"
    anb = AA.analytic_box_inertia(40.0, 30.0, 10.0, 2.70)
    assert rb["mass_g"] == pytest.approx(anb["mass_g"], rel=1e-4)
    for i in range(3):
        assert rb["inertia_tensor_g_mm2"][i][i] == pytest.approx(anb["inertia_tensor_g_mm2"][i][i], rel=1e-4)

    # Cylinder via fine tessellation: mesh inertia vs analytic ≤ 1e-4
    rc = AA.compute_inertia(
        cyl_geom, density_g_cm3=8.0, source="mesh", mesh_tolerance_mm=0.001, mesh_angular_tolerance_rad=0.02
    )
    anc = AA.analytic_cylinder_inertia(10.0, 30.0, 8.0)
    assert rc["mass_g"] == pytest.approx(anc["mass_g"], rel=1e-4)
    assert rc["diagonal_moments_g_mm2"]["Izz"] == pytest.approx(anc["inertia_tensor_g_mm2"][2][2], rel=1e-4)
    assert rc["diagonal_moments_g_mm2"]["Ixx"] == pytest.approx(anc["inertia_tensor_g_mm2"][0][0], rel=1e-4)

    # auto source on a bounded mesh -> mesh path
    mesh = box_geom.mesh(0.1, 0.3)
    ra = AA.compute_inertia(mesh, density_g_cm3=2.70)
    assert ra["source"] == "mesh" and ra["mass_g"] == pytest.approx(32.4, rel=1e-4)

    # ---- structured errors ----
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(box_geom)
    assert ei.value.code == "DENSITY_REQUIRED"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(box_geom, density_g_cm3=2.7, material_id="pla")
    assert ei.value.code == "CONFLICTING_DENSITY"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(box_geom, material_id="unobtainium")
    assert ei.value.code == "UNKNOWN_MATERIAL"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(box_geom, density_g_cm3=-1.0)
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(mesh, density_g_cm3=2.7, source="occt")
    assert ei.value.code == "INVALID_INPUT"
    # open mesh must be rejected for mesh inertia
    broken = mesh.copy()
    broken.update_faces(np.arange(len(broken.faces) - 1))
    broken.remove_unreferenced_vertices()
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.compute_inertia(broken, density_g_cm3=2.7)
    assert ei.value.code == "MESH_NOT_CLOSED"


# =========================================================================== #
# 6) 稳定性 / 静平衡
# =========================================================================== #
def test_stability_inside_outside_marginal_and_tipping_angle():
    base = [[-20, -15, 0], [20, -15, 0], [20, 15, 0], [-20, 15, 0]]
    st = AA.stability_analysis([0, 0, 5], base)
    assert st["criterion"] == "rigid_body_static_geometric_criterion"
    assert st["analytical_estimate"] is True
    assert st["status"] == "stable" and st["stable"] is True and st["inside_support_polygon"] is True
    assert st["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)
    assert st["height_above_support_plane_mm"] == pytest.approx(5.0, abs=1e-6)
    assert st["tipping_angle_deg"] == pytest.approx(math.degrees(math.atan2(15.0, 5.0)), abs=1e-4)
    assert st["support_hull_area_mm2"] == pytest.approx(1200.0, abs=1e-6)
    assert st["support_plane_coplanarity_residual_mm"] == pytest.approx(0.0, abs=1e-9)
    assert st["limitations"]

    # near edge: margin 1 mm
    st2 = AA.stability_analysis([19.0, 0, 5], base)
    assert st2["status"] == "stable"
    assert st2["tipping_margin_mm"] == pytest.approx(1.0, abs=1e-6)
    assert st2["tipping_angle_deg"] == pytest.approx(math.degrees(math.atan2(1.0, 5.0)), abs=1e-4)

    # exactly on hull edge -> marginal
    st3 = AA.stability_analysis([20.0, 0, 5], base)
    assert st3["status"] == "marginal" and st3["inside_support_polygon"] is True
    assert st3["tipping_margin_mm"] == pytest.approx(0.0, abs=1e-9)

    # outside hull -> unstable, no positive tipping angle
    st4 = AA.stability_analysis([21.0, 0, 5], base)
    assert st4["status"] == "unstable" and st4["stable"] is False and st4["inside_support_polygon"] is False
    assert st4["tipping_margin_mm"] == pytest.approx(-1.0, abs=1e-6)
    assert st4["tipping_angle_deg"] is None

    # unordered support points -> same convex hull result
    shuffled = [base[2], base[0], base[3], base[1]]
    st5 = AA.stability_analysis([0, 0, 5], shuffled)
    assert st5["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)

    # 2D support points treated as z=0
    st6 = AA.stability_analysis([0, 0, 5], [[-20, -15], [20, -15], [20, 15], [-20, 15]])
    assert st6["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)


def test_stability_general_gravity_and_invalid(box_geom):
    # gravity along +Y: support points on plane y=+10, up=-Y -> COM is 10 mm above the support plane
    supp = [[-20, 10, -15], [20, 10, -15], [20, 10, 15], [-20, 10, 15]]
    st = AA.stability_analysis([0, 0, 0], supp, gravity=(0, 1, 0))
    assert st["status"] == "stable"
    assert st["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)
    assert st["height_above_support_plane_mm"] == pytest.approx(10.0, abs=1e-6)

    # shape-based centroid (box 40×30×10 centered at origin, base at z=-5)
    st2 = AA.stability_analysis(box_geom.centroid(), [[-20, -15, -5], [20, -15, -5], [20, 15, -5], [-20, 15, -5]])
    assert st2["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)
    assert st2["height_above_support_plane_mm"] == pytest.approx(5.0, abs=1e-6)
    assert st2["centroid_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-6)

    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.stability_analysis([0, 0, 5], [[0, 0, 0], [1, 0, 0], [2, 0, 0]])
    assert ei.value.code == "DEGENERATE_SUPPORT_POLYGON"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.stability_analysis([0, 0, 5], [[0, 0, 0], [1, 0, 0]])
    assert ei.value.code == "DEGENERATE_SUPPORT_POLYGON"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.stability_analysis([0, 0, 5], [[-1, -1, 0], [1, -1, 0], [0, 1, 0]], gravity=(0, 0, 0))
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.stability_analysis([0, 0, 5], [[-1, -1, 0], [1, -1, 0], [0, 1, 0]], tolerance_mm=-0.1)
    assert ei.value.code == "INVALID_PARAMETER"


# =========================================================================== #
# 7) 一维稳态导热热阻
# =========================================================================== #
def test_thermal_planar_formula_within_1e9():
    layers = [
        {"name": "aluminium", "thickness_mm": 2.0, "conductivity_w_mk": 15.0},
        {"name": "insulation", "thickness_mm": 5.0, "conductivity_w_mk": 0.2},
    ]
    res = AA.thermal_resistance_planar(layers, area_mm2=1000.0, delta_t_k=20.0, convection_h_w_m2k=10.0)
    assert res["analytical_estimate"] is True and res["mode"] == "planar_series"
    assert res["simulation_performed"] is False
    r1 = (2.0 / 1000.0) / (15.0 * 1000e-6)
    r2 = (5.0 / 1000.0) / (0.2 * 1000e-6)
    rconv = 1.0 / (10.0 * 1000e-6)
    total = r1 + r2 + rconv
    assert res["layer_resistances_k_per_w"][0] == pytest.approx(r1, rel=1e-9)
    assert res["layer_resistances_k_per_w"][1] == pytest.approx(r2, rel=1e-9)
    assert res["convection_resistance_k_per_w"] == pytest.approx(rconv, rel=1e-9)
    assert res["total_resistance_k_per_w"] == pytest.approx(total, rel=1e-9)
    assert res["heat_flow_w"] == pytest.approx(20.0 / total, rel=1e-9)
    assert res["heat_flux_w_per_m2"] == pytest.approx((20.0 / total) / 1000e-6, rel=1e-9)
    assert res["formula"] and res["assumptions"] and res["limitations"]

    # single layer without convection or delta_t: R = t/(kA); 1 mm, k=1, A=100 mm² -> 10 K/W
    r0 = AA.thermal_resistance_planar([{"thickness_mm": 1.0, "conductivity_w_mk": 1.0}], area_mm2=100.0)
    assert r0["total_resistance_k_per_w"] == pytest.approx(10.0, rel=1e-9)
    assert "heat_flow_w" not in r0


def test_thermal_cylindrical_formula_and_invalid():
    res = AA.thermal_resistance_cylindrical(
        r_inner_mm=10.0, r_outer_mm=20.0, length_mm=1000.0, conductivity_w_mk=0.5, delta_t_k=100.0
    )
    expected_r = math.log(2.0) / (2.0 * math.pi * 0.5 * 1.0)
    assert res["analytical_estimate"] is True and res["mode"] == "cylindrical_radial"
    assert res["total_resistance_k_per_w"] == pytest.approx(expected_r, rel=1e-9)
    assert res["heat_flow_w"] == pytest.approx(100.0 / expected_r, rel=1e-9)
    assert res["assumptions"] and res["limitations"]

    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.thermal_resistance_planar([], area_mm2=100.0)
    assert ei.value.code == "INVALID_LAYER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.thermal_resistance_planar([{"thickness_mm": 0.0, "conductivity_w_mk": 1.0}], area_mm2=100.0)
    assert ei.value.code == "INVALID_LAYER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.thermal_resistance_planar([{"thickness_mm": 1.0, "conductivity_w_mk": -1.0}], area_mm2=100.0)
    assert ei.value.code == "INVALID_LAYER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.thermal_resistance_planar([{"thickness_mm": 1.0, "conductivity_w_mk": 1.0}], area_mm2=0.0)
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.thermal_resistance_cylindrical(r_inner_mm=20.0, r_outer_mm=10.0, length_mm=1000.0, conductivity_w_mk=0.5)
    assert ei.value.code == "INVALID_PARAMETER"


# =========================================================================== #
# 8) 欧拉屈曲
# =========================================================================== #
def test_euler_buckling_formula_within_1e9_and_end_conditions():
    e, i, l = 200000.0, 1.0e6, 2000.0
    pcr = math.pi**2 * e * i / (1.0 * l) ** 2
    res = AA.euler_buckling(youngs_modulus_mpa=e, second_moment_mm4=i, length_mm=l, effective_length_factor=1.0)
    assert res["analytical_estimate"] is True and res["simulation_performed"] is False
    assert res["pcr_n"] == pytest.approx(pcr, rel=1e-9)
    assert res["pcr_kn"] == pytest.approx(pcr / 1000.0, rel=1e-9)
    assert res["effective_length_mm"] == pytest.approx(2000.0, rel=1e-9)
    assert res["formula"] == "Pcr = π² · E · I / (K · L)²"
    assert res["assumptions"] and res["limitations"]

    # end condition presets: fixed_fixed K=0.5 -> 4x; fixed_pinned K=0.7 -> 1/0.49x; fixed_free K=2 -> 1/4x
    r_ff = AA.euler_buckling(youngs_modulus_mpa=e, second_moment_mm4=i, length_mm=l, end_condition="fixed_fixed")
    assert r_ff["effective_length_factor"] == pytest.approx(0.5)
    assert r_ff["pcr_n"] == pytest.approx(4.0 * pcr, rel=1e-9)
    r_fp = AA.euler_buckling(youngs_modulus_mpa=e, second_moment_mm4=i, length_mm=l, end_condition="fixed_pinned")
    assert r_fp["effective_length_factor"] == pytest.approx(0.7)
    assert r_fp["pcr_n"] == pytest.approx(math.pi**2 * e * i / (0.7 * l) ** 2, rel=1e-9)
    r_free = AA.euler_buckling(youngs_modulus_mpa=e, second_moment_mm4=i, length_mm=l, end_condition="fixed_free")
    assert r_free["pcr_n"] == pytest.approx(pcr / 4.0, rel=1e-9)
    # default K=1.0
    r_def = AA.euler_buckling(youngs_modulus_mpa=e, second_moment_mm4=i, length_mm=l)
    assert r_def["pcr_n"] == pytest.approx(pcr, rel=1e-9)


def test_euler_buckling_sections_warnings_and_invalid():
    # rectangle 20×40: weak axis I = 40*20³/12 = 26666.67 mm⁴, A = 800 mm²
    res = AA.euler_buckling(
        youngs_modulus_mpa=206000.0, length_mm=1500.0,
        section={"shape": "rectangle", "width_mm": 20.0, "height_mm": 40.0},
        yield_strength_mpa=235.0,
    )
    i_weak = 40.0 * 20.0**3 / 12.0
    assert res["second_moment_mm4"] == pytest.approx(i_weak, rel=1e-9)
    assert res["area_mm2"] == pytest.approx(800.0, rel=1e-9)
    pcr = math.pi**2 * 206000.0 * i_weak / 1500.0**2
    assert res["pcr_n"] == pytest.approx(pcr, rel=1e-9)
    r_g = math.sqrt(i_weak / 800.0)
    assert res["slenderness_ratio"] == pytest.approx(1500.0 / r_g, rel=1e-9)
    assert res["critical_stress_mpa"] == pytest.approx(pcr / 800.0, rel=1e-9)
    assert res["section"]["axis_used"] == "weak"

    # strong axis
    res_strong = AA.euler_buckling(
        youngs_modulus_mpa=206000.0, length_mm=1500.0,
        section={"shape": "rectangle", "width_mm": 20.0, "height_mm": 40.0}, axis="strong",
    )
    assert res_strong["second_moment_mm4"] == pytest.approx(20.0 * 40.0**3 / 12.0, rel=1e-9)

    # circle d=30: I = πd⁴/64, A = πd²/4; slenderness 200 at L=1500, K=1 -> no low-slenderness warning
    res_c = AA.euler_buckling(
        youngs_modulus_mpa=206000.0, length_mm=1500.0, section={"shape": "circle", "diameter_mm": 30.0}
    )
    i_c = math.pi * 30.0**4 / 64.0
    a_c = math.pi * 30.0**2 / 4.0
    assert res_c["second_moment_mm4"] == pytest.approx(i_c, rel=1e-9)
    assert res_c["area_mm2"] == pytest.approx(a_c, rel=1e-9)
    assert res_c["pcr_n"] == pytest.approx(math.pi**2 * 206000.0 * i_c / 1500.0**2, rel=1e-9)
    assert res_c["slenderness_ratio"] == pytest.approx(200.0, rel=1e-6)
    assert res_c["warnings"] == []

    # short stubby column -> low slenderness warning
    res_short = AA.euler_buckling(
        youngs_modulus_mpa=206000.0, length_mm=200.0, section={"shape": "circle", "diameter_mm": 30.0}, yield_strength_mpa=235.0
    )
    assert res_short["slenderness_ratio"] < 100.0
    assert any("slenderness_ratio" in w for w in res_short["warnings"])
    # Euler stress above yield -> explicit warning + flag
    res_high = AA.euler_buckling(youngs_modulus_mpa=206000.0, second_moment_mm4=1e5, length_mm=500.0, area_mm2=100.0, yield_strength_mpa=10.0)
    assert res_high["euler_stress_over_yield"] is True
    assert any("yield_strength_mpa" in w for w in res_high["warnings"])

    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.euler_buckling(youngs_modulus_mpa=206000.0, length_mm=1000.0)
    assert ei.value.code == "MISSING_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.euler_buckling(youngs_modulus_mpa=206000.0, length_mm=1000.0, second_moment_mm4=1e5, effective_length_factor=1.0, end_condition="pinned_pinned")
    assert ei.value.code == "CONFLICTING_PARAMETERS"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.euler_buckling(youngs_modulus_mpa=206000.0, length_mm=1000.0, second_moment_mm4=1e5, end_condition="floating")
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.euler_buckling(youngs_modulus_mpa=-1.0, length_mm=1000.0, second_moment_mm4=1e5)
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.euler_buckling(youngs_modulus_mpa=206000.0, length_mm=1000.0, section={"shape": "hexagon"})
    assert ei.value.code == "INVALID_SECTION"


# =========================================================================== #
# 9) 3D 打印悬垂 / 支撑风险
# =========================================================================== #
def test_overhang_box_no_overhang_and_bed_area(box_geom):
    ov = AA.overhang_analysis(box_geom)
    assert ov["analysis"] == "overhang_and_support_risk"
    assert ov["heuristic"] is True and ov["simulation_performed"] is False
    assert ov["thresholds_deg"] == [45.0, 60.0]
    total = 2 * (40 * 30 + 40 * 10 + 30 * 10)
    assert ov["total_surface_area_mm2"] == pytest.approx(total, rel=1e-6)
    assert ov["on_bed_area_mm2"] == pytest.approx(1200.0, rel=1e-6)
    assert ov["by_threshold"]["45"]["area_mm2"] == pytest.approx(0.0, abs=1e-9)
    assert ov["by_threshold"]["60"]["area_mm2"] == pytest.approx(0.0, abs=1e-9)
    assert ov["by_threshold"]["45"]["fraction_of_total_area"] == 0.0
    assert ov["support_risk"] == "none"
    assert ov["support_regions"] == []
    adv = ov["orientation_advice"]
    assert adv["performed"] is True and adv["not_global_optimum"] is True
    assert len(adv["evaluated"]) == 6
    # all orientations are overhang-free; tie-break keeps the requested +Z
    assert adv["recommended_build_direction"] == [0.0, 0.0, 1.0]
    assert adv["improvement_vs_requested"] == pytest.approx(0.0, abs=1e-9)


def test_overhang_l_bracket_exact_area_regions_and_orientation_advice(l_bracket):
    ov = AA.overhang_analysis(l_bracket)
    # cantilever arm underside = 30 × 10 = 300 mm², horizontal downward => counted at both thresholds
    assert ov["by_threshold"]["45"]["area_mm2"] == pytest.approx(300.0, abs=0.01)
    assert ov["by_threshold"]["60"]["area_mm2"] == pytest.approx(300.0, abs=0.01)
    total = 1900.0  # 100 (bed) + 100 (column top) + 300 (arm top) + 300 (arm underside) + 4*250 + ... verified below
    assert ov["total_surface_area_mm2"] == pytest.approx(total, abs=0.5)
    assert ov["on_bed_area_mm2"] == pytest.approx(100.0, abs=0.01)
    assert ov["by_threshold"]["45"]["fraction_of_total_area"] == pytest.approx(300.0 / total, abs=1e-6)
    assert ov["support_risk"] == "moderate"

    # one connected support region: the arm underside bbox x∈[10,40], y∈[0,10], z=15
    assert ov["support_region_count"] == 1
    reg = ov["support_regions"][0]
    assert reg["area_mm2"] == pytest.approx(300.0, abs=0.01)
    assert reg["bbox_min_mm"][0] == pytest.approx(10.0, abs=0.01)
    assert reg["bbox_max_mm"][0] == pytest.approx(40.0, abs=0.01)
    assert reg["bbox_min_mm"][2] == pytest.approx(15.0, abs=0.01)
    assert reg["bbox_max_mm"][2] == pytest.approx(15.0, abs=0.01)
    assert reg["face_count"] == 2

    adv = ov["orientation_advice"]
    assert len(adv["evaluated"]) == 6
    # flat on the back/side or upside down removes the overhang completely
    assert adv["recommended_overhang_fraction_45"] == pytest.approx(0.0, abs=1e-9)
    assert adv["recommended_overhang_area_45_mm2"] == pytest.approx(0.0, abs=1e-9)
    assert adv["improvement_vs_requested"] == pytest.approx(300.0 / total, abs=1e-6)
    assert adv["recommended_build_direction"] in ([0.0, 0.0, -1.0], [0.0, 1.0, 0.0], [0.0, -1.0, 0.0], [1.0, 0.0, 0.0])
    as_is = next(e for e in adv["evaluated"] if e["build_direction"] == [0.0, 0.0, 1.0])
    assert as_is["overhang_area_45_mm2"] == pytest.approx(300.0, abs=0.01)
    assert as_is["same_as_requested"] is True


def test_overhang_sphere_and_dome_analytic(sphere_geom, dome_geom):
    # Sphere R=10 (fine tessellation): analytic cap area above threshold
    ov = AA.overhang_analysis(
        sphere_geom, mesh_tolerance_mm=0.02, mesh_angular_tolerance_rad=0.05, orientation_search=False
    )
    r = 10.0
    cap45 = 2.0 * math.pi * r * r * (1.0 - math.cos(math.radians(45.0)))
    cap60 = 2.0 * math.pi * r * r * (1.0 - math.cos(math.radians(30.0)))
    assert ov["by_threshold"]["45"]["area_mm2"] == pytest.approx(cap45, rel=0.015)
    assert ov["by_threshold"]["60"]["area_mm2"] == pytest.approx(cap60, rel=0.015)
    assert ov["by_threshold"]["45"]["fraction_of_total_area"] == pytest.approx(cap45 / (4 * math.pi * r * r), abs=0.002)
    assert ov["by_threshold"]["60"]["area_mm2"] < ov["by_threshold"]["45"]["area_mm2"]
    assert ov["support_risk"] == "moderate"
    assert ov["orientation_advice"]["performed"] is False  # search disabled

    # Dome resting on its flat base: zero overhang, in-bed disc counted
    ovd = AA.overhang_analysis(dome_geom)
    assert ovd["by_threshold"]["45"]["area_mm2"] == pytest.approx(0.0, abs=1e-6)
    assert ovd["by_threshold"]["60"]["area_mm2"] == pytest.approx(0.0, abs=1e-6)
    assert ovd["on_bed_area_mm2"] == pytest.approx(math.pi * 100.0, rel=0.01)
    assert ovd["support_risk"] == "none"


def test_overhang_invalid_and_open_mesh(box_geom):
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.overhang_analysis(box_geom, thresholds_deg=[0.0])
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.overhang_analysis(box_geom, thresholds_deg=[95.0])
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.overhang_analysis(box_geom, thresholds_deg=[])
    assert ei.value.code == "INVALID_PARAMETER"
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.overhang_analysis(box_geom, build_direction=[0.0, 0.0, 0.0])
    assert ei.value.code == "INVALID_PARAMETER"

    mesh = box_geom.mesh(0.1, 0.3)
    broken = mesh.copy()
    broken.update_faces(np.arange(len(broken.faces) - 1))
    broken.remove_unreferenced_vertices()
    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.overhang_analysis(broken)
    assert ei.value.code == "MESH_NOT_CLOSED"


# =========================================================================== #
# 10) FEA / CFD / 模态 / 疲劳 诚实边界
# =========================================================================== #
def test_solver_probe_is_honest_default_and_injected():
    # Default probe reflects the real host; flags are ALWAYS false
    p = AA.probe_3d_solvers()
    for kind in ("fea", "cfd", "modal", "fatigue"):
        entry = p[kind]
        assert entry["available"] is False
        assert entry["status"] == "unavailable"
        assert entry["performed"] is False
        assert entry["execution_pipeline_connected"] is False
        assert entry["reasons"]
        if entry["solver_binary_detected"]:
            assert entry["reasons"] == [AA.SOLVER_PROBES[kind]["not_connected_reason"]]
        else:
            assert entry["reasons"] == [AA.SOLVER_PROBES[kind]["missing_reason"]]
        assert entry[AA.SOLVER_PROBES[kind]["flag"]] is False
    assert p["fea_3d_performed"] is False
    assert p["cfd_performed"] is False
    assert p["modal_performed"] is False
    assert p["fatigue_performed"] is False
    assert p["honesty_note"]

    # No solver binaries anywhere -> solver-not-installed reasons
    none = AA.probe_3d_solvers(which=lambda name: None)
    assert none["fea"]["available"] is False and none["fea"]["reasons"] == ["fea_solver_not_installed"]
    assert none["cfd"]["reasons"] == ["cfd_solver_not_installed"]
    assert none["modal"]["reasons"] == ["modal_solver_not_installed"]
    assert none["fatigue"]["reasons"] == ["fatigue_solver_not_installed"]
    for kind in ("fea", "cfd", "modal", "fatigue"):
        assert none[kind]["available"] is False and none[kind]["performed"] is False

    # Solver binary injected (mock) -> still honestly unavailable, pipeline not connected
    fake = lambda name: "/opt/fake/bin/" + name if name in ("ccx", "simpleFoam") else None  # noqa: E731
    mock = AA.probe_3d_solvers(which=fake)
    assert mock["fea"]["solver_binary_detected"] is True
    assert mock["fea"]["detected"][0]["name"] == "ccx"
    assert mock["fea"]["available"] is False and mock["fea"]["status"] == "unavailable"
    assert mock["fea"]["reasons"] == ["fea_execution_pipeline_not_connected"]
    assert mock["fea"]["fea_3d_performed"] is False
    assert mock["cfd"]["reasons"] == ["cfd_execution_pipeline_not_connected"]
    assert mock["modal"]["available"] is False and mock["fatigue"]["available"] is False
    assert mock["fea_3d_performed"] is False and mock["cfd_performed"] is False


def test_request_3d_analysis_all_kinds_never_performed():
    for kind in ("fea", "cfd", "modal", "fatigue"):
        res = AA.request_3d_analysis(kind, which=lambda name: None)
        assert res["analysis"] == kind
        assert res["available"] is False
        assert res["status"] == "unavailable"
        assert res["performed"] is False
        assert res["fea_3d_performed"] is False
        assert res["cfd_performed"] is False
        assert res["modal_performed"] is False
        assert res["fatigue_performed"] is False
        assert res["external_solver_executed"] is False
        assert res["execution_pipeline_connected"] is False
        assert res["reasons"] == [AA.SOLVER_PROBES[kind]["missing_reason"]]
        assert res["honesty_note"]
    # Even if a solver binary exists, the request stays honestly unavailable with no fake numbers
    res = AA.request_3d_analysis("fea", which=lambda name: "/usr/bin/ccx" if name == "ccx" else None)
    assert res["available"] is False and res["status"] == "unavailable"
    assert res["reasons"] == ["fea_execution_pipeline_not_connected"]
    assert res["fea_3d_performed"] is False
    # No fabricated result keys (stress/displacement/temperature/mode/life) anywhere
    flat = json.dumps(res)
    for bad_key in ("max_stress", "displacement_mm", "temperature_field", "mode_frequency_hz", "life_cycles"):
        assert bad_key not in flat

    with pytest.raises(AA.AnalysisInputError) as ei:
        AA.request_3d_analysis("quantum_teleport")
    assert ei.value.code == "UNKNOWN_ANALYSIS_KIND"


# =========================================================================== #
# 11) API 独立 TestClient 全闭环（未挂载）
# =========================================================================== #
def test_api_capabilities(app_client):
    r = app_client.get(f"{API_PREFIX}/capabilities")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "advanced_d7"
    assert j["mounted_in_server"] is True
    assert len(j["routes"]) == 12
    assert f"GET {API_PREFIX}/capabilities" in j["routes"]
    types = {x["type"] for x in j["surfaces"]["complex_surface_classes"]}
    assert {"loft", "sweep", "revolve", "finned_heatsink", "spline_extrude", "fillet_transition"} <= types
    assert "loft" in types and "sweep" in types and "revolve" in types
    assert j["honest_flags"] == {
        "fea_3d_performed": False,
        "cfd_performed": False,
        "modal_performed": False,
        "fatigue_performed": False,
        "simulation_performed": False,
    }
    ids = {a["id"] for a in j["analyses"]["deterministic_analyses"]}
    assert {"inertia_tensor", "thermal_resistance_1d", "euler_buckling", "overhang_and_support_risk"} <= ids
    solver = j["analyses"]["three_d_solvers"]
    assert solver["fea"]["available"] is False and solver["fea_3d_performed"] is False


def test_api_surfaces_build_quality_and_errors(app_client):
    body = {
        "type": "loft",
        "params": {
            "sections": [
                {"shape": "circle", "radius": 20.0, "z": 0.0},
                {"shape": "rectangle", "width": 40.0, "height": 40.0, "z": 30.0},
            ]
        },
        "name": "api_loft",
        "include_quality": True,
    }
    r = app_client.post(f"{API_PREFIX}/surfaces/build", json=body)
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "advanced_d7"
    assert j["surface"]["surface_type"] == "loft" and j["surface"]["is_valid"] is True
    assert j["validation"]["ok"] is True
    assert j["validation"]["checks"]["mesh_watertight"] is True
    assert j["validation"]["checks"]["no_self_intersection"] is True
    assert j["quality"]["quality_ok"] is True
    assert j["quality"]["curvature"]["gaussian"]["p95"] >= 0.0
    assert j["quality"]["thickness"]["min_mm"] > 0.0

    # without include_quality: no quality block
    r2 = app_client.post(
        f"{API_PREFIX}/surfaces/build",
        json={"type": "torus", "params": {"major_radius": 12.0, "minor_radius": 3.0}},
    )
    j2 = r2.json()
    assert r2.status_code == 200 and j2["ok"] is True and "quality" not in j2
    assert j2["surface"]["surface_type"] == "torus"

    # structured error envelope: self-intersecting sweep -> 422 SELF_INTERSECTION
    r3 = app_client.post(
        f"{API_PREFIX}/surfaces/build",
        json={
            "type": "sweep",
            "params": {"section": {"shape": "circle", "radius": 5.0}, "path": {"type": "helix", "pitch": 10, "height": 30, "radius": 3}},
        },
    )
    assert r3.status_code == 422
    e = r3.json()
    assert e["ok"] is False and e["module"] == "advanced_d7"
    assert e["error"]["code"] == "SELF_INTERSECTION"
    assert e["error"]["section_extent_mm"] == pytest.approx(5.0)

    # unknown type -> 422 UNKNOWN_SURFACE_TYPE
    r4 = app_client.post(f"{API_PREFIX}/surfaces/build", json={"type": "nope", "params": {}})
    assert r4.status_code == 422 and r4.json()["error"]["code"] == "UNKNOWN_SURFACE_TYPE"

    # missing required params -> 422 MISSING_PARAMETER
    r5 = app_client.post(f"{API_PREFIX}/surfaces/build", json={"type": "loft", "params": {}})
    assert r5.status_code == 422 and r5.json()["error"]["code"] == "MISSING_PARAMETER"

    # invalid loft section -> 422 INVALID_SECTION
    r6 = app_client.post(
        f"{API_PREFIX}/surfaces/build",
        json={"type": "loft", "params": {"sections": [{"shape": "circle", "radius": -2.0, "z": 0.0}, {"shape": "circle", "radius": 5.0, "z": 10.0}]}},
    )
    assert r6.status_code == 422 and r6.json()["error"]["code"] == "INVALID_SECTION"


def test_api_surface_export_step_stl_and_meta(app_client):
    spec = {"type": "finned_heatsink", "params": {}, "name": "sink"}

    r = app_client.post(f"{API_PREFIX}/surfaces/export?format=step", json=spec)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("model/step")
    assert 'filename="sink.step"' in r.headers["content-disposition"]
    data = r.content
    assert data[:13] == b"ISO-10303-21;"
    assert int(r.headers["x-ais-advanced-bytes"]) == len(data)
    assert r.headers["x-ais-advanced-sha256"] == hashlib.sha256(data).hexdigest()
    assert r.headers["x-ais-advanced-surface-type"] == "finned_heatsink"
    assert float(r.headers["x-ais-advanced-volume-mm3"]) == pytest.approx(7985.509646, rel=1e-5)

    # meta=1 returns JSON metadata (no raw bytes) with independent read-back verification
    rmeta = app_client.post(f"{API_PREFIX}/surfaces/export?format=step&meta=1", json=spec)
    assert rmeta.status_code == 200
    jm = rmeta.json()
    assert jm["ok"] is True and jm["format"] == "step" and jm["filename"] == "sink.step"
    assert jm["bytes"] == len(data)
    assert jm["sha256"] == hashlib.sha256(data).hexdigest()
    assert jm["verification"]["readback_valid"] is True
    assert jm["verification"]["closed_valid"] is True
    assert "path" not in jm["verification"]

    # STL binary stream
    rs = app_client.post(f"{API_PREFIX}/surfaces/export?format=stl", json=spec)
    assert rs.status_code == 200
    assert rs.headers["content-type"].startswith("model/stl")
    assert 'filename="sink.stl"' in rs.headers["content-disposition"]
    assert len(rs.content) == int(rs.headers["x-ais-advanced-bytes"])
    assert rs.headers["x-ais-advanced-sha256"] == hashlib.sha256(rs.content).hexdigest()
    tri_count = int.from_bytes(rs.content[80:84], "little")
    assert len(rs.content) == 84 + 50 * tri_count and tri_count > 100
    mesh = trimesh.load(trimesh.util.wrap_as_stream(rs.content), file_type="stl", force="mesh")
    assert mesh.is_watertight is True
    assert mesh.volume == pytest.approx(7985.51, rel=0.05)

    # bad format / bad stem rejected (no path echo)
    rbad = app_client.post(f"{API_PREFIX}/surfaces/export?format=glb", json=spec)
    assert rbad.status_code == 422 and rbad.json()["error"]["code"] == "UNSUPPORTED_FORMAT"
    rstem = app_client.post(f"{API_PREFIX}/surfaces/export?format=step", json={"type": "box", "params": {"length": 1, "width": 1, "height": 1}, "name": "../evil"})
    assert rstem.status_code == 422 and rstem.json()["error"]["code"] == "INVALID_STEM"


def test_api_analysis_endpoints_full_loop(app_client):
    # inertia via material library
    r = app_client.post(
        f"{API_PREFIX}/analysis/inertia",
        json={"shape": {"type": "box", "params": {"length": 40, "width": 30, "height": 10}}, "material_id": "aluminum_6061_t6"},
    )
    assert r.status_code == 200
    res = r.json()["result"]
    assert res["mass_g"] == pytest.approx(32.4, rel=1e-4)
    assert res["volume_mm3"] == pytest.approx(12000.0, rel=1e-9)
    assert res["principal_moments_g_mm2"]["I1"] == pytest.approx(2700.0, rel=1e-4)
    assert res["centroid_mm"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-6)

    # stability from shape centroid + support polygon at bottom face z=-5
    r = app_client.post(
        f"{API_PREFIX}/analysis/stability",
        json={
            "shape": {"type": "box", "params": {"length": 40, "width": 30, "height": 10}},
            "support_points": [[-20, -15, -5], [20, -15, -5], [20, 15, -5], [-20, 15, -5]],
        },
    )
    assert r.status_code == 200
    st = r.json()["result"]
    assert st["status"] == "stable" and st["tipping_margin_mm"] == pytest.approx(15.0, abs=1e-6)
    assert st["criterion"] == "rigid_body_static_geometric_criterion"

    # stability from explicit centroid
    r = app_client.post(
        f"{API_PREFIX}/analysis/stability",
        json={"centroid_mm": [21, 0, 5], "support_points": [[-20, -15, 0], [20, -15, 0], [20, 15, 0], [-20, 15, 0]]},
    )
    assert r.status_code == 200 and r.json()["result"]["status"] == "unstable"
    assert r.json()["result"]["tipping_margin_mm"] == pytest.approx(-1.0, abs=1e-6)

    # thermal planar
    r = app_client.post(
        f"{API_PREFIX}/analysis/thermal",
        json={"mode": "planar", "layers": [{"thickness_mm": 1.0, "conductivity_w_mk": 1.0}], "area_mm2": 100.0, "delta_t_k": 10.0},
    )
    assert r.status_code == 200
    th = r.json()["result"]
    assert th["analytical_estimate"] is True
    assert th["total_resistance_k_per_w"] == pytest.approx(10.0, rel=1e-9)
    assert th["heat_flow_w"] == pytest.approx(1.0, rel=1e-9)

    # thermal cylindrical
    r = app_client.post(
        f"{API_PREFIX}/analysis/thermal",
        json={"mode": "cylindrical", "r_inner_mm": 10, "r_outer_mm": 20, "length_mm": 1000, "conductivity_w_mk": 0.5},
    )
    assert r.status_code == 200
    assert r.json()["result"]["total_resistance_k_per_w"] == pytest.approx(math.log(2) / (2 * math.pi * 0.5), rel=1e-9)

    # buckling
    r = app_client.post(
        f"{API_PREFIX}/analysis/buckling",
        json={"youngs_modulus_mpa": 200000, "second_moment_mm4": 1e6, "length_mm": 2000, "end_condition": "pinned_pinned"},
    )
    assert r.status_code == 200
    bk = r.json()["result"]
    assert bk["analytical_estimate"] is True
    assert bk["pcr_n"] == pytest.approx(math.pi**2 * 200000 * 1e6 / 2000.0**2, rel=1e-9)

    # overhang on L bracket spec (via box + explicit build direction)
    r = app_client.post(
        f"{API_PREFIX}/analysis/overhang",
        json={
            "shape": {"type": "box", "params": {"length": 40, "width": 30, "height": 10}},
            "build_direction": [0, 0, 1],
            "thresholds_deg": [45, 60],
            "orientation_search": True,
        },
    )
    assert r.status_code == 200
    ov = r.json()["result"]
    assert ov["support_risk"] == "none"
    assert ov["on_bed_area_mm2"] == pytest.approx(1200.0, rel=1e-6)
    assert len(ov["orientation_advice"]["evaluated"]) == 6


def test_api_analysis_error_envelopes(app_client):
    # inertia missing density
    r = app_client.post(f"{API_PREFIX}/analysis/inertia", json={"shape": {"type": "box", "params": {"length": 1, "width": 1, "height": 1}}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "DENSITY_REQUIRED"

    # inertia unknown material
    r = app_client.post(
        f"{API_PREFIX}/analysis/inertia",
        json={"shape": {"type": "box", "params": {"length": 1, "width": 1, "height": 1}}, "material_id": "unobtainium"},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_MATERIAL"

    # stability degenerate polygon
    r = app_client.post(f"{API_PREFIX}/analysis/stability", json={"centroid_mm": [0, 0, 1], "support_points": [[0, 0, 0], [1, 0, 0], [2, 0, 0]]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "DEGENERATE_SUPPORT_POLYGON"

    # stability both shape & centroid -> conflict
    r = app_client.post(
        f"{API_PREFIX}/analysis/stability",
        json={"shape": {"type": "box", "params": {"length": 1, "width": 1, "height": 1}}, "centroid_mm": [0, 0, 0], "support_points": [[-1, -1, 0], [1, -1, 0], [0, 1, 0]]},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "CONFLICTING_PARAMETERS"

    # thermal missing layers / bad mode / bad cylindrical
    r = app_client.post(f"{API_PREFIX}/analysis/thermal", json={"mode": "planar", "area_mm2": 100})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_PARAMETER"
    r = app_client.post(f"{API_PREFIX}/analysis/thermal", json={"mode": "radiative"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = app_client.post(f"{API_PREFIX}/analysis/thermal", json={"mode": "cylindrical", "r_inner_mm": 10})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_PARAMETER"

    # buckling invalid section / conflict
    r = app_client.post(f"{API_PREFIX}/analysis/buckling", json={"youngs_modulus_mpa": 1, "length_mm": 1, "section": {"shape": "hexagon"}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_SECTION"
    r = app_client.post(
        f"{API_PREFIX}/analysis/buckling",
        json={"youngs_modulus_mpa": 1, "length_mm": 1, "second_moment_mm4": 1, "effective_length_factor": 1.0, "end_condition": "fixed_fixed"},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "CONFLICTING_PARAMETERS"

    # overhang invalid threshold / open shape error
    r = app_client.post(f"{API_PREFIX}/analysis/overhang", json={"shape": {"type": "box", "params": {"length": 1, "width": 1, "height": 1}}, "thresholds_deg": [95]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = app_client.post(f"{API_PREFIX}/analysis/overhang", json={"shape": {"type": "torus", "params": {"major_radius": 2, "minor_radius": 5}}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SELF_INTERSECTION"


def test_api_honest_503_solver_unavailable(app_client, monkeypatch):
    for kind in ("fea", "cfd", "modal", "fatigue"):
        r = app_client.post(f"{API_PREFIX}/{kind}", json={"shape": {"type": "box", "params": {"length": 10, "width": 10, "height": 10}}})
        assert r.status_code == 503
        e = r.json()
        assert e["ok"] is False and e["module"] == "advanced_d7"
        err = e["error"]
        assert err["code"] == "SOLVER_UNAVAILABLE"
        assert err["analysis"] == kind
        assert err["available"] is False and err["status"] == "unavailable"
        assert err["performed"] is False
        assert err["fea_3d_performed"] is False
        assert err["cfd_performed"] is False
        assert err["modal_performed"] is False
        assert err["fatigue_performed"] is False
        assert err["execution_pipeline_connected"] is False
        assert err["reasons"]
        assert err["honesty_note"]

    # Even if a solver binary is (mock-)detected, endpoints stay 503 with pipeline-not-connected reasons
    def _fake_probe(which=None):
        out = {
            "schema_version": "1.0",
            "module": "advanced_analysis",
            "document": "analysis_solver_capabilities",
            "fea_3d_performed": False,
            "cfd_performed": False,
            "modal_performed": False,
            "fatigue_performed": False,
            "honesty_note": "fake probe for test",
        }
        for k, spec in AA.SOLVER_PROBES.items():
            out[k] = {
                "kind": k,
                "label": spec["label"],
                "available": False,
                "status": "unavailable",
                "performed": False,
                spec["flag"]: False,
                "solver_binary_detected": True,
                "detected": [{"name": spec["candidates"][0], "executable": "/opt/fake/" + spec["candidates"][0]}],
                "reasons": [spec["not_connected_reason"]],
                "execution_pipeline_connected": False,
                "note": "fake",
            }
        return out

    monkeypatch.setattr(AA, "probe_3d_solvers", _fake_probe)
    r = app_client.post(f"{API_PREFIX}/fea", json={"shape": {"type": "box", "params": {"length": 1, "width": 1, "height": 1}}})
    assert r.status_code == 503
    err = r.json()["error"]
    assert err["code"] == "SOLVER_UNAVAILABLE"
    assert err["reasons"] == ["fea_execution_pipeline_not_connected"]
    assert err["solver_binary_detected"] is True
    assert err["fea_3d_performed"] is False

    # POST with no body is also accepted and honestly 503
    r_empty = app_client.post(f"{API_PREFIX}/modal")
    assert r_empty.status_code == 503 and r_empty.json()["error"]["code"] == "SOLVER_UNAVAILABLE"


def test_api_mounted_in_server():
    assert MOUNTED_IN_SERVER is True
    router = build_advanced_d7_router()
    paths = {r.path for r in router.routes}
    assert len(paths) == 12
    assert all(p.startswith("/api/v2/advanced/") for p in paths)

    main = create_app()
    main_paths = set(main.openapi()["paths"].keys())
    assert all(p in main_paths for p in paths), "D7 router must be mounted in ais/server.py"
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "from ais.api_advanced_d7 import build_advanced_d7_router" in server_src
    assert server_src.count("app.include_router(build_advanced_d7_router())") == 1
    # main app existing routes are untouched
    assert "/api/v2/engineering/analyze" in main_paths
    # standalone app exposes all 12 routes (including HEAD/OPTIONS for GET)
    app = create_advanced_d7_app()
    app_paths = {p for p in app.openapi()["paths"].keys()}
    assert {"/api/v2/advanced/capabilities", "/api/v2/advanced/surfaces/build", "/api/v2/advanced/fea"} <= app_paths


# =========================================================================== #
# 12) 守卫：零新依赖 / 零外呼 / 零本机路径 / 受保护文件 0 字节 / PROGRESS
# =========================================================================== #
def test_no_new_dependencies_ast_and_no_network(monkeypatch):
    allowed_top = {
        "__future__", "ast", "dataclasses", "hashlib", "json", "math", "re", "shutil", "socket",
        "subprocess", "tempfile", "time", "pathlib", "typing", "numpy", "trimesh", "build123d",
        "fastapi", "pydantic", "pytest", "conftest", "ais",
    }
    for path in NEW_FILES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        extra = mods - allowed_top
        assert not extra, f"{path.name} added unexpected imports: {sorted(extra)}"
    for path in NEW_FILES[:3]:
        text = path.read_text(encoding="utf-8")
        for forbidden in ("import requests", "import urllib", "import httpx", "http.client", "import socket"):
            assert forbidden not in text, f"{path.name} contains {forbidden}"

    # socket interception: no external network call across builds / analyses / probes
    real_connect = socket.socket.connect

    def _blocked(self, *args, **kwargs):  # noqa: ANN001
        raise AssertionError("network call attempted during D7 surfaces/analysis")

    monkeypatch.setattr(socket.socket, "connect", _blocked)
    try:
        box = AS.build_box(20.0, 10.0, 5.0)
        loft = AS.build_loft(
            [{"shape": "circle", "radius": 5.0, "z": 0.0}, {"shape": "rectangle", "width": 10.0, "height": 10.0, "z": 8.0}]
        )
        loft.validate()
        box.quality(thickness_samples=8)
        AA.compute_inertia(box, density_g_cm3=2.7)
        AA.stability_analysis(box.centroid(), [[-10, -5, -2.5], [10, -5, -2.5], [10, 5, -2.5], [-10, 5, -2.5]])
        AA.thermal_resistance_planar([{"thickness_mm": 1.0, "conductivity_w_mk": 1.0}], area_mm2=100.0)
        AA.euler_buckling(youngs_modulus_mpa=1.0, second_moment_mm4=1.0, length_mm=1.0)
        AA.overhang_analysis(box)
        AA.probe_3d_solvers()
        AA.request_3d_analysis("fea")
    finally:
        monkeypatch.setattr(socket.socket, "connect", real_connect)
    assert socket.socket.connect is real_connect


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run([ "git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    protected = [*PROTECTED]
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed vs base: {diff.stdout}"
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30
    )
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files touched: {changed.stdout}"
    # 统一挂载 D 系列棒：ais/server.py 单列为「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2~D7): {server_diff.stdout}"
    assert (REPO_ROOT / "pyproject.toml").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "assembly" / "drawing_svg.py").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "server.py").stat().st_size > 0


def test_new_files_no_local_paths_or_secrets_and_progress_line():
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
        "/ho" + "me/",
        "/ro" + "ot/",
    ]
    for f in NEW_FILES:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad!r}"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    d7_line = next((ln for ln in progress if "D7" in ln and "feat/d7-surfaces-and-analysis" in ln), "")
    assert d7_line, "docs/PROGRESS.md 顶部缺少 D7 记录行"
    for token in (
        "ais/engineering/advanced_surfaces.py",
        "ais/engineering/advanced_analysis.py",
        "ais/api_advanced_d7.py",
        "tests/unit/test_d7_surfaces_and_analysis.py",
        "MOUNTED_IN_SERVER = False",
        "feat/d7-surfaces-and-analysis",
        "503",
        "SOLVER_UNAVAILABLE",
        "4586ddb",
        "e3432149",
        "2,184",
        "2,179",
    ):
        assert token in d7_line, f"PROGRESS D7 line missing token: {token}"
    assert d7_line.rstrip().endswith("| 后台任务（执行小唐12 的 brief） |")
    for bad in forbidden:
        assert bad not in d7_line, f"PROGRESS D7 line contains forbidden marker: {bad!r}"

    # D7 → D6 → D5 → D4 → D3 → D2 → D1 → 统一挂载 C6+C7 相对顺序保留；
    # 按 #635 同口径最小放宽：允许更新的条目（如统一挂载 D 系列棒）排在 D7 之上。
    idx_status = next(i for i, ln in enumerate(progress) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in progress[idx_status + 1 :] if ln.startswith("- **")]
    d7_index = next((i for i, ln in enumerate(bullets) if "D7" in ln and "feat/d7-surfaces-and-analysis" in ln), -1)
    assert d7_index >= 0, "D7 line missing from 当前状态 bullets"
    d6_index = next((i for i, ln in enumerate(bullets) if "D6：开源结构补齐" in ln), -1)
    d5_index = next((i for i, ln in enumerate(bullets) if "D5：界面补齐" in ln), -1)
    d4_index = next((i for i, ln in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3_index = next((i for i, ln in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_index = next((i for i, ln in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    d1_index = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    mount_index = next((i for i, ln in enumerate(bullets) if "统一挂载 C6+C7" in ln), -1)
    assert 0 <= d7_index < d6_index < d5_index < d4_index < d3_index < d2_index < d1_index < mount_index
    assert d6_index == d7_index + 1, "D6 line must immediately follow the D7 line"
    assert d5_index == d6_index + 1, "D5 line must immediately follow the D6 line"
    assert d4_index == d5_index + 1, "D4 line must immediately follow the D5 line"
    assert d3_index == d4_index + 1, "D3 line must immediately follow the D4 line"
    assert d2_index == d3_index + 1, "D2 line must immediately follow the D3 line"
    assert d1_index == d2_index + 1, "D1 line must immediately follow the D2 line"
