"""Phase 3 第一棒：装配体干涉检查 + 二维工程图 SVG + BOM 单元测试。

覆盖：
  * 3 种真实装配场景：穿透干涉（解析重叠体积误差 < 1%）、贴合接触（0 mm、零穿透）、
    有间隙（AABB 预筛 clear，轴向间隙精确等于设定值）；
  * AABB 预筛跳过逻辑（narrow_phase_executed=False）与旋转刚体变换语义；
  * 缺 STEP / 只有 STL / STEP 文件缺失 / STEP 损坏 → 诚实 unavailable，不报 0 干涉冒充通过；
  * P01 / P02 / P03 真实 STEP 生成二维 SVG：XML 合法、包含 Front/Top/Right 视图、
    真实投影边线（path 数 == 边数 > 0）、标注数值 == 实际 bbox 尺寸、标题栏齐全；
  * 第一角 / 第三角布局差异、显式比例、错误输入（缺文件 / 坏 STEP / 非法参数）诚实报错；
  * BOM JSON / CSV（UTF-8 BOM）：同件合并累加数量、总重误差 < 0.2%、
    缺几何 / 未知材料 / 缺材料诚实标 incomplete 且不编 0 g；
  * API 全契约与错误码（干涉 / BOM / SVG），既有端点不受影响。
"""

from __future__ import annotations

import csv
import io
import json
import math
import xml.etree.ElementTree as ET

import build123d as bd
import pytest
from conftest import load_script, load_spec
from fastapi.testclient import TestClient

from ais.assembly import (
    AABB_TOLERANCE_MM,
    BOM_CSV_COLUMNS,
    CONTACT_TOLERANCE_MM,
    OVERLAP_VOLUME_THRESHOLD_MM3,
    AssemblyPart,
    DrawingSvgError,
    bom_to_csv,
    bom_to_json,
    build_bom,
    check_interference,
    generate_drawing_svg,
    write_svg_file,
)
from ais.config import load_settings
from ais.server import create_app
from ais.storage import ProjectStore

SVG_NS = "{http://www.w3.org/2000/svg}"

ANALYTIC_VOLUME_MM3 = {
    "P01": 100 * 60 * 8 - 4 * math.pi * (6 / 2) ** 2 * 8 - (4 - math.pi) * 5**2 * 8,
    "P02": (80 * 50 * 8 + 80 * 8 * 60 - 80 * 8 * 8) - 4 * math.pi * (5 / 2) ** 2 * 8,
    "P03": math.pi / 4 * (120**2 - 40**2) * 12 - 6 * math.pi / 4 * 10**2 * 12,
}
ANALYTIC_BBOX_MM = {"P01": [100.0, 60.0, 8.0], "P02": [80.0, 50.0, 60.0], "P03": [120.0, 120.0, 12.0]}
ANALYTIC_MASS_P01_AL = ANALYTIC_VOLUME_MM3["P01"] / 1000.0 * 2.70
ANALYTIC_MASS_P02_STEEL = ANALYTIC_VOLUME_MM3["P02"] / 1000.0 * 8.00
ANALYTIC_MASS_P03_AL = ANALYTIC_VOLUME_MM3["P03"] / 1000.0 * 2.70


# --------------------------------------------------------------------------- #
# Fixtures: real STEP / STL geometry (40×30×10 box, volume 12000 mm³)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def plate_files(tmp_path_factory):
    d = tmp_path_factory.mktemp("phase3-plate")
    step = d / "plate_40x30x10.step"
    stl = d / "plate_40x30x10.stl"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    assert bd.export_stl(bd.Box(40, 30, 10), str(stl))
    corrupt = d / "corrupt.step"
    corrupt.write_text("this is not a STEP file\n", encoding="utf-8")
    return {"step": str(step), "stl": str(stl), "corrupt": str(corrupt), "dir": d}


def _plate_pair(step: str, tx: float, ty: float = 0.0, tz: float = 0.0, rot=None):
    return [
        {"part_id": "A", "name": "base", "step_path": step},
        {
            "part_id": "B",
            "name": "moved",
            "step_path": step,
            "transform": {"translation": [tx, ty, tz], "rotation_deg": list(rot or [0, 0, 0])},
        },
    ]


# --------------------------------------------------------------------------- #
# 1) Interference: 3 real scenarios
# --------------------------------------------------------------------------- #
def test_interference_overlap_exact_analytic_volume(plate_files):
    # B shifted +35 mm in X: 40 mm box spans [-20,20], B spans [15,55] → overlap 5×30×10 = 1500 mm³
    rep = check_interference(_plate_pair(plate_files["step"], 35.0))
    assert rep["module"] == "assembly_interference"
    pair = rep["pairs"][0]
    assert pair["broad_phase"] == "overlap"
    assert pair["narrow_phase_executed"] is True
    assert pair["status"] == "interference"
    analytic = 5.0 * 30.0 * 10.0
    assert pair["overlap_volume_mm3"] == pytest.approx(analytic, rel=0.01)
    assert pair["penetration_depth_mm"] == pytest.approx(5.0, rel=0.01)
    assert pair["overlap_bbox"]["min"] == pytest.approx([15.0, -15.0, -5.0], abs=1e-3)
    assert pair["overlap_bbox"]["max"] == pytest.approx([20.0, 15.0, 5.0], abs=1e-3)
    assert pair["overlap_bbox"]["size"] == pytest.approx([5.0, 30.0, 10.0], abs=1e-3)
    assert "OCCT B-rep boolean intersection" in pair["method"]
    s = rep["summary"]
    assert s["interference_count"] == 1 and s["result"] == "interference"
    assert s["passed"] is False and s["interference_free"] is False
    assert s["interference_pairs"] == [["A", "B"]]
    # part metadata carries real world AABB
    b_meta = next(p for p in rep["parts"] if p["part_id"] == "B")
    assert b_meta["world_aabb"]["min"] == pytest.approx([15.0, -15.0, -5.0], abs=1e-3)
    assert b_meta["volume_mm3"] == pytest.approx(12000.0, rel=1e-4)


def test_interference_contact_zero_gap_zero_penetration(plate_files):
    # B shifted exactly +40 mm → face-to-face touching, distance 0, zero-volume intersection
    rep = check_interference(_plate_pair(plate_files["step"], 40.0))
    pair = rep["pairs"][0]
    assert pair["broad_phase"] == "overlap"
    assert pair["narrow_phase_executed"] is True
    assert pair["status"] == "contact"
    assert pair["min_clearance_mm"] == pytest.approx(0.0, abs=1e-6)
    assert pair["overlap_volume_mm3"] <= OVERLAP_VOLUME_THRESHOLD_MM3
    assert pair["penetration_depth_mm"] is None
    s = rep["summary"]
    assert s["contact_count"] == 1 and s["interference_count"] == 0
    assert s["result"] == "pass" and s["passed"] is True and s["interference_free"] is True
    assert s["complete"] is True

    # 0.03 mm gap is within contact tolerance 0.05 → still contact, measured distance ≈ 0.03
    rep2 = check_interference(_plate_pair(plate_files["step"], 40.03))
    pair2 = rep2["pairs"][0]
    assert pair2["status"] == "contact"
    assert pair2["min_clearance_mm"] == pytest.approx(0.03, rel=0.05)
    assert CONTACT_TOLERANCE_MM == 0.05


def test_interference_clear_gap_exact_and_aabb_prefilter_skips_narrow_phase(plate_files):
    # B shifted +50 mm → exact 10.0 mm gap → broad phase prune
    rep = check_interference(_plate_pair(plate_files["step"], 50.0))
    pair = rep["pairs"][0]
    assert pair["broad_phase"] == "clear"
    assert pair["status"] == "clear"
    assert pair["narrow_phase_executed"] is False
    assert pair["aabb_min_gap_mm"] == pytest.approx(10.0, rel=0.01)
    assert pair["aabb_axis_gaps_mm"] == pytest.approx([10.0, 0.0, 0.0], abs=1e-4)
    assert pair["overlap_volume_mm3"] is None
    assert pair["min_clearance_mm"] is None
    assert "precise narrow phase skipped" in pair["method"]
    s = rep["summary"]
    assert s["aabb_pruned_count"] == 1
    assert s["narrow_phase_executed_count"] == 0
    assert s["clear_count"] == 1 and s["result"] == "pass"
    assert AABB_TOLERANCE_MM == CONTACT_TOLERANCE_MM


def test_interference_rotation_transform_semantics(plate_files):
    # Box rotated 90° about Z → spans x[-15,15], y[-20,20]; translated +35 in Y → y[15,55]
    # Touches A (y[-15,15]) exactly at y=15 → contact 0 mm.
    rep = check_interference(_plate_pair(plate_files["step"], 0.0, 35.0, 0.0, rot=[0, 0, 90]))
    pair = rep["pairs"][0]
    assert pair["status"] == "contact"
    assert pair["min_clearance_mm"] == pytest.approx(0.0, abs=1e-6)
    assert rep["summary"]["result"] == "pass"
    # With Y translation 34 → 1 mm penetration along Y
    rep2 = check_interference(_plate_pair(plate_files["step"], 0.0, 34.0, 0.0, rot=[0, 0, 90]))
    pair2 = rep2["pairs"][0]
    assert pair2["status"] == "interference"
    assert pair2["penetration_depth_mm"] == pytest.approx(1.0, rel=0.02)
    assert pair2["overlap_volume_mm3"] == pytest.approx(1.0 * 30.0 * 10.0, rel=0.01)


# --------------------------------------------------------------------------- #
# 2) Honest unavailable degradation
# --------------------------------------------------------------------------- #
def test_interference_stl_only_and_missing_corrupt_step_are_unavailable(plate_files):
    # STEP + STL-only part occupying the same spot → AABB overlap, but narrow phase needs B-rep
    rep = check_interference(
        [
            {"part_id": "A", "step_path": plate_files["step"]},
            {"part_id": "B", "stl_path": plate_files["stl"]},
        ]
    )
    pair = rep["pairs"][0]
    assert pair["broad_phase"] == "overlap"
    assert pair["status"] == "unavailable"
    assert pair["narrow_phase_executed"] is False
    assert "STEP" in pair["reason"]
    s = rep["summary"]
    assert s["unavailable_count"] == 1 and s["interference_count"] == 0
    assert s["result"] == "incomplete" and s["passed"] is False
    assert s["complete"] is False
    assert any("无法精确判定" in w for w in s["warnings"])

    # STL-only part clearly far away: broad phase says clear, but still honest unavailable (no B-rep)
    rep_far = check_interference(
        [
            {"part_id": "A", "step_path": plate_files["step"]},
            {"part_id": "B", "stl_path": plate_files["stl"], "transform": {"translation": [500, 0, 0]}},
        ]
    )
    pf = rep_far["pairs"][0]
    assert pf["broad_phase"] == "clear"
    assert pf["status"] == "unavailable"
    assert rep_far["summary"]["result"] == "incomplete" and rep_far["summary"]["passed"] is False

    # Missing STEP file (no STL either) → geometry unavailable
    rep_missing = check_interference(
        [
            {"part_id": "A", "step_path": plate_files["step"]},
            {"part_id": "B", "step_path": str(plate_files["dir"] / "does_not_exist.step")},
        ]
    )
    pm = rep_missing["pairs"][0]
    assert pm["broad_phase"] == "unavailable"
    assert pm["status"] == "unavailable"
    assert "not found" in pm["reason"]
    b_meta = next(p for p in rep_missing["parts"] if p["part_id"] == "B")
    assert b_meta["geometry_available"] is False
    assert rep_missing["summary"]["passed"] is False

    # Corrupt STEP file → honest failure reason, never a fake "clear"
    rep_bad = check_interference(
        [
            {"part_id": "A", "step_path": plate_files["step"]},
            {"part_id": "B", "step_path": plate_files["corrupt"]},
        ]
    )
    pb = rep_bad["pairs"][0]
    assert pb["status"] == "unavailable"
    assert "STEP import failed" in pb["reason"]
    assert rep_bad["summary"]["passed"] is False


def test_interference_invalid_inputs_raise_value_error(plate_files):
    with pytest.raises(ValueError):
        check_interference([])
    with pytest.raises(ValueError):
        check_interference(
            [
                {"part_id": "A", "step_path": plate_files["step"]},
                {"part_id": "A", "step_path": plate_files["step"]},
            ]
        )
    with pytest.raises(ValueError):
        check_interference([{"part_id": "A", "step_path": plate_files["step"], "quantity": 0}])
    with pytest.raises(ValueError):
        check_interference(
            [{"part_id": "A", "step_path": plate_files["step"], "transform": {"translation": [1, 2]}}]
        )
    with pytest.raises(ValueError):
        check_interference([{"name": "no id", "step_path": plate_files["step"]}])


def test_assembly_part_roundtrip_and_defaults():
    p = AssemblyPart.from_dict({"part_id": " X1 ", "step_path": " a.step "})
    assert p.part_id == "X1" and p.name == "X1" and p.step_path == "a.step"
    assert p.quantity == 1 and p.part_number is None
    assert p.transform == {"translation": [0.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]}
    d = p.to_dict()
    assert AssemblyPart.from_dict(d) == p


# --------------------------------------------------------------------------- #
# 3) Real 2D drawing SVG for P01 / P02 / P03
# --------------------------------------------------------------------------- #
def _svg_root(svg: str) -> ET.Element:
    root = ET.fromstring(svg)
    assert root.tag == f"{SVG_NS}svg"
    return root


def test_drawing_svg_p01_p02_p03_real_projection_and_dimensions(part_runs):
    expected = {
        "P01": {"length": 100.0, "width": 60.0, "height": 8.0, "views": {"front": [100.0, 8.0], "top": [100.0, 60.0], "right": [60.0, 8.0]}, "scale": 1.0},
        "P02": {"length": 80.0, "width": 50.0, "height": 60.0, "views": {"front": [80.0, 60.0], "top": [80.0, 50.0], "right": [50.0, 60.0]}, "scale": 1.0},
        "P03": {"length": 120.0, "width": 120.0, "height": 12.0, "views": {"front": [120.0, 12.0], "top": [120.0, 120.0], "right": [120.0, 12.0]}, "scale": 0.5},
    }
    materials = {"P01": "aluminum_6061_t6", "P02": "steel_304", "P03": "aluminum_6061_t6"}
    for name in ("P01", "P02", "P03"):
        step = part_runs[name].build["step_path"]
        exp = expected[name]
        res = generate_drawing_svg(
            step,
            part_name=name,
            material_id=materials[name],
            drawing_number=f"AIS-{name}-001",
            date="2027-01-01",
        )
        assert res["ok"] is True and res["module"] == "drawing_svg"
        svg = res["svg"]
        assert isinstance(svg, str) and svg.startswith("<?xml")
        assert res["svg_bytes"] == len(svg.encode("utf-8")) and res["svg_bytes"] > 2000
        assert "NaN" not in svg and ">None<" not in svg

        # --- structured views ---
        view_names = [v["name"] for v in res["views"]]
        assert view_names[:3] == ["front", "top", "right"]
        assert "iso" in view_names
        vmeta = {v["name"]: v for v in res["views"]}
        for vn, size in exp["views"].items():
            v = vmeta[vn]
            assert v["visible_edge_count"] > 0, (name, vn)
            assert v["polyline_segment_count"] >= v["visible_edge_count"]
            assert v["projected_bbox_mm"] == pytest.approx(size, abs=1e-3), (name, vn)
            assert v["projected_bbox_sheet_mm"] == pytest.approx([x * res["scale"] for x in size], abs=1e-3)
        assert res["scale"] == pytest.approx(exp["scale"])
        assert res["scale_source"] == "auto"
        assert res["visible_edge_count_total"] == sum(v["visible_edge_count"] for v in res["views"])
        assert res["hidden_edge_count_total"] == sum(v["hidden_edge_count"] for v in res["views"])
        # hidden lines exist for P01/P02 (real holes) — projected, not fabricated
        assert res["hidden_edge_count_total"] > 0
        assert "drawing_view" in res["view_projection_method"] and "HLRBRep" in res["view_projection_method"]

        # --- dimensions match real bbox extents ---
        dims = {d["id"]: d for d in res["dimensions"]}
        assert set(dims) == {"length", "width", "height"}
        assert dims["length"]["value_mm"] == pytest.approx(exp["length"], abs=1e-3)
        assert dims["width"]["value_mm"] == pytest.approx(exp["width"], abs=1e-3)
        assert dims["height"]["value_mm"] == pytest.approx(exp["height"], abs=1e-3)
        assert dims["length"]["view"] == "front" and dims["length"]["orientation"] == "horizontal"
        assert dims["height"]["view"] == "front" and dims["height"]["orientation"] == "vertical"
        assert dims["width"]["view"] == "top" and dims["width"]["orientation"] == "vertical"
        for d in dims.values():
            assert d["unit"] == "mm"
            assert d["sheet_extent_mm"] == pytest.approx(d["value_mm"] * res["scale"], abs=1e-3)
            assert float(d["value_text"]) == pytest.approx(d["value_mm"], abs=0.01)
        # geometry volume matches analytic B-rep volume
        assert res["geometry"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3[name], rel=1e-3)
        assert res["geometry"]["bbox_size_mm"] == pytest.approx(ANALYTIC_BBOX_MM[name], abs=1e-3)

        # --- SVG XML validity & contents ---
        root = _svg_root(svg)
        assert root.get("width") == "420mm" and root.get("height") == "297mm"
        assert root.get("viewBox") == "0 0 420 297"
        texts = ["".join(t.itertext()).strip() for t in root.iter(f"{SVG_NS}text")]
        joined = " | ".join(texts)
        for label in ("Front View", "Top View", "Right View", "Isometric View"):
            assert label in joined, label
        # one path per real projected edge (visible + non-iso hidden)
        paths = list(root.iter(f"{SVG_NS}path"))
        visible_paths = [p for p in paths if p.get("class") == "visible"]
        hidden_paths = [p for p in paths if p.get("class") == "hidden"]
        assert len(visible_paths) == res["visible_edge_count_total"]
        non_iso_hidden = sum(v["hidden_edge_count"] for v in res["views"] if v["name"] != "iso")
        assert len(hidden_paths) == non_iso_hidden
        assert all(p.get("d", "").startswith("M ") for p in paths)
        # every projected edge from the metadata actually appears in SVG
        for vn in ("front", "top", "right"):
            grp = root.find(f".//{SVG_NS}g[@id='view-{vn}']")
            assert grp is not None
            assert len(list(grp.iter(f"{SVG_NS}path"))) == vmeta[vn]["visible_edge_count"] + vmeta[vn]["hidden_edge_count"]
        # dimension texts in SVG carry the measured values
        dim_texts = {t.get("data-dim-id"): "".join(t.itertext()).strip() for t in root.iter(f"{SVG_NS}text") if t.get("data-dim-id")}
        assert dim_texts == {k: v["value_text"] for k, v in dims.items()}
        # title block contents
        assert name in joined
        assert f"AIS-{name}-001" in joined
        assert res["material_name"] in joined
        assert "mm" in joined and "2027-01-01" in joined
        assert res["scale_label"] in joined
        assert res["projection_label"] in joined
        assert res["mass_g"] is not None and f"{res['mass_g']:.2f} g" in joined
        assert res["mass_g"] == pytest.approx(ANALYTIC_VOLUME_MM3[name] / 1000.0 * (2.70 if materials[name] == "aluminum_6061_t6" else 8.00), rel=2e-3)
        # no fabricated mass when no material: checked in a separate test below
        assert res["warnings"] == []


def test_drawing_svg_projection_layout_scale_and_errors(part_runs, tmp_path):
    step = part_runs["P01"].build["step_path"]

    # --- third-angle vs first-angle layout relationships ---
    third = generate_drawing_svg(step, part_name="P01", projection="third", date="2027-01-01")
    first = generate_drawing_svg(step, part_name="P01", projection="first", date="2027-01-01")
    tv = {v["name"]: v["bbox_sheet_mm"] for v in third["views"]}
    fv = {v["name"]: v["bbox_sheet_mm"] for v in first["views"]}
    # third angle: top above front, right to the right of front
    assert tv["top"][1] > tv["front"][3] and tv["right"][0] > tv["front"][2]
    # first angle: top below front, right to the left of front
    assert fv["top"][3] < fv["front"][1] and fv["right"][2] < fv["front"][0]
    assert "First-angle" in first["projection_label"] and "Third-angle" in third["projection_label"]

    # --- explicit scale: dimensions remain true mm, sheet extents scale ---
    half = generate_drawing_svg(step, part_name="P01", scale=0.5, include_iso=False, date="2027-01-01")
    assert half["scale"] == 0.5 and half["scale_source"] == "explicit" and half["scale_label"] == "1:2"
    hd = {d["id"]: d for d in half["dimensions"]}
    assert hd["length"]["value_mm"] == pytest.approx(100.0, abs=1e-3)
    assert hd["length"]["sheet_extent_mm"] == pytest.approx(50.0, abs=1e-3)
    assert [v["name"] for v in half["views"]] == ["front", "top", "right"]
    _svg_root(half["svg"])

    # --- no material → mass N/A, not fabricated ---
    nomat = generate_drawing_svg(step, part_name="P01", date="2027-01-01")
    assert nomat["mass_g"] is None and nomat["material_id"] is None
    assert "N/A" in nomat["svg"]
    assert nomat["title_block"]["mass_g"] is None

    # --- input errors ---
    with pytest.raises(FileNotFoundError):
        generate_drawing_svg(str(tmp_path / "nope.step"))
    bad = tmp_path / "bad.step"
    bad.write_text("not a step\n", encoding="utf-8")
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(str(bad))
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(step, projection="isometric-ish")
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(step, scale=-1)
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(step, scale="1:2")
    with pytest.raises(DrawingSvgError) as ei:
        generate_drawing_svg(step, material_id="unobtainium")
    assert "unknown material_id" in str(ei.value)
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(step, date="not-a-date")
    with pytest.raises(DrawingSvgError):
        generate_drawing_svg(step, page="A0")

    # --- write helper ---
    out = write_svg_file(third, tmp_path / "sub" / "P01.svg")
    assert out.is_file() and out.read_text(encoding="utf-8").startswith("<?xml")


# --------------------------------------------------------------------------- #
# 4) BOM: merge, mass accuracy, JSON/CSV, honest incomplete
# --------------------------------------------------------------------------- #
def test_bom_merge_mass_accuracy_json_csv(part_runs, tmp_path):
    p01 = part_runs["P01"].build["step_path"]
    p02 = part_runs["P02"].build["step_path"]
    p03 = part_runs["P03"].build["step_path"]
    parts = [
        {"part_id": "p01-a", "name": "安装板", "part_number": "P-100", "step_path": p01, "material_id": "aluminum_6061_t6", "quantity": 2, "spec_notes": "阳极氧化"},
        {"part_id": "p01-b", "name": "安装板", "part_number": "P-100", "step_path": p01, "material_id": "aluminum_6061_t6", "quantity": 1},
        {"part_id": "p02-a", "name": "L 形支架", "part_number": "P-200", "step_path": p02, "material_id": "steel_304", "quantity": 1},
        {"part_id": "p03-a", "name": "圆形法兰", "part_number": "P-300", "step_path": p03, "material_id": "aluminum_6061_t6", "quantity": 1},
    ]
    bom = build_bom(parts)
    assert bom["module"] == "bom" and bom["status"] == "complete"
    assert bom["total_rows"] == 3  # P-100 merged
    assert bom["total_quantity"] == 5
    assert bom["incomplete_items_count"] == 0 and bom["incomplete_rows"] == []
    rows = {r["part_number"]: r for r in bom["rows"]}
    assert set(rows) == {"P-100", "P-200", "P-300"}

    r100 = rows["P-100"]
    assert r100["quantity"] == 3
    assert r100["source_part_ids"] == ["p01-a", "p01-b"]
    assert r100["unit_volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"], rel=1e-3)
    assert r100["bbox_size_mm"] == pytest.approx(ANALYTIC_BBOX_MM["P01"], abs=1e-2)
    assert r100["material_name"] == "6061-T6 铝合金"
    assert r100["unit_mass_g"] == pytest.approx(ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert r100["subtotal_mass_g"] == pytest.approx(3 * ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert r100["status"] == "ok"
    assert "阳极氧化" in (r100["process_note"] or "")
    assert r100["unit_surface_area_mm2"] > 0 and r100["geometry_source"] == "step"

    expected_total = 3 * ANALYTIC_MASS_P01_AL + ANALYTIC_MASS_P02_STEEL + ANALYTIC_MASS_P03_AL
    assert bom["total_mass_known_g"] == pytest.approx(expected_total, rel=0.002)
    assert bom["total_mass_range_known_g"][0] < bom["total_mass_known_g"] < bom["total_mass_range_known_g"][1]
    assert bom["total_volume_known_mm3"] == pytest.approx(
        3 * ANALYTIC_VOLUME_MM3["P01"] + ANALYTIC_VOLUME_MM3["P02"] + ANALYTIC_VOLUME_MM3["P03"], rel=1e-3
    )

    # density ratio check: same geometry, steel_304 vs aluminum_6061_t6
    steel_p01 = build_bom([{"part_id": "s", "part_number": "S-1", "step_path": p01, "material_id": "steel_304"}])
    assert steel_p01["rows"][0]["unit_mass_g"] / r100["unit_mass_g"] == pytest.approx(8.00 / 2.70, rel=1e-3)

    # JSON round-trip
    js = bom_to_json(bom)
    parsed = json.loads(js)
    assert parsed["total_mass_known_g"] == bom["total_mass_known_g"]
    assert [r["part_number"] for r in parsed["rows"]] == ["P-100", "P-200", "P-300"]

    # CSV: UTF-8 BOM, Excel-friendly, parsed correctly, total row at end
    csv_text = bom_to_csv(bom)
    assert csv_text.startswith("\ufeff")
    path = tmp_path / "bom.csv"
    path.write_bytes(csv_text.encode("utf-8"))
    raw = path.read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf"
    table = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert table[0] == BOM_CSV_COLUMNS
    assert len(table) == 1 + 3 + 1
    data = {row[1]: row for row in table[1:4]}
    assert data["P-100"][5] == "3"
    assert float(data["P-100"][9]) == pytest.approx(ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert float(data["P-100"][10]) == pytest.approx(3 * ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert data["P-100"][13] == "ok"
    total_row = table[-1]
    assert total_row[1] == "TOTAL"
    assert float(total_row[10]) == pytest.approx(bom["total_mass_known_g"], abs=1e-4)
    assert total_row[13] == "complete"


def test_bom_incomplete_rows_never_fabricate_zero_mass(part_runs, plate_files, tmp_path):
    p01 = part_runs["P01"].build["step_path"]
    bom = build_bom(
        [
            {"part_id": "good", "part_number": "G-001", "name": "good", "step_path": p01, "material_id": "aluminum_6061_t6", "quantity": 2},
            {"part_id": "nogeo", "part_number": "M-001", "name": "missing geom", "step_path": str(tmp_path / "missing.step"), "material_id": "pla", "quantity": 1},
            {"part_id": "unknownmat", "part_number": "U-001", "name": "unknown mat", "step_path": p01, "material_id": "unobtainium", "quantity": 4},
            {"part_id": "nomat", "part_number": "N-001", "name": "no material", "step_path": p01, "quantity": 1},
        ]
    )
    assert bom["status"] == "incomplete"
    assert bom["total_rows"] == 4
    assert bom["incomplete_items_count"] == 3
    assert bom["incomplete_part_numbers"] == ["M-001", "U-001", "N-001"]
    rows = {r["part_number"]: r for r in bom["rows"]}
    # incomplete rows: mass None (not 0), status incomplete, explicit note
    for pn in ("M-001", "U-001", "N-001"):
        r = rows[pn]
        assert r["status"] == "incomplete"
        assert r["unit_mass_g"] is None and r["subtotal_mass_g"] is None
        assert r["notes"]
    assert "not found" in rows["M-001"]["notes"]
    assert "unknown material_id" in rows["U-001"]["notes"]
    assert "material_id" in rows["N-001"]["notes"]
    # unknown/no material rows still carry REAL measured geometry (not fabricated)
    assert rows["U-001"]["unit_volume_mm3"] == pytest.approx(ANALYTIC_VOLUME_MM3["P01"], rel=1e-3)
    assert rows["N-001"]["bbox_size_mm"] == pytest.approx(ANALYTIC_BBOX_MM["P01"], abs=1e-2)
    # total mass counts ONLY the known good row subtotal
    assert rows["G-001"]["subtotal_mass_g"] == pytest.approx(2 * ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert bom["total_mass_known_g"] == pytest.approx(2 * ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert bom["total_mass_known_g"] != pytest.approx(0.0)
    # CSV: incomplete rows have EMPTY mass cells, never "0"
    table = list(csv.reader(io.StringIO(bom_to_csv(bom).lstrip("\ufeff"))))
    crows = {row[1]: row for row in table[1 : 1 + 4]}
    for pn in ("M-001", "U-001", "N-001"):
        assert crows[pn][9] == "" and crows[pn][10] == ""
        assert crows[pn][13] == "incomplete"
        assert crows[pn][14]
    assert crows["G-001"][9] != "" and float(crows["G-001"][10]) == pytest.approx(2 * ANALYTIC_MASS_P01_AL, rel=2e-3)

    # STL-only (watertight mesh) → mass from mesh volume, source honestly "stl"
    stl_bom = build_bom(
        [{"part_id": "stl1", "part_number": "STL-1", "step_path": str(tmp_path / "no.step"), "stl_path": plate_files["stl"], "material_id": "pla"}]
    )
    r = stl_bom["rows"][0]
    assert r["status"] == "ok" and r["geometry_source"] == "stl"
    assert r["unit_mass_g"] == pytest.approx(12000.0 / 1000.0 * 1.24, rel=1e-2)

    # invalid parts list
    with pytest.raises(ValueError):
        build_bom([])
    with pytest.raises(ValueError):
        build_bom([{"part_id": "x", "step_path": p01}, {"part_id": "x", "step_path": p01}])


def test_bom_duplicate_part_number_with_different_material_kept_separate(part_runs):
    p01 = part_runs["P01"].build["step_path"]
    bom = build_bom(
        [
            {"part_id": "a", "part_number": "D-1", "step_path": p01, "material_id": "aluminum_6061_t6"},
            {"part_id": "b", "part_number": "D-1", "step_path": p01, "material_id": "steel_304"},
        ]
    )
    assert bom["total_rows"] == 2
    assert any("D-1" in w and "separate rows" in w for w in bom["warnings"])


# --------------------------------------------------------------------------- #
# 5) API contracts and error codes
# --------------------------------------------------------------------------- #
def _make_app(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings)
    return app, TestClient(app)


@pytest.fixture()
def p3_app(tmp_path, part_runs):
    app, tc = _make_app(tmp_path)
    store: ProjectStore = app.state.store
    store.create_project("Phase3 API 测试", project_id="p3-demo")
    run1 = part_runs["P01"]
    store.save_version(
        "p3-demo",
        1,
        spec=load_spec("P01"),
        script=load_script("P01"),
        artifacts={"step": run1.build["step_path"], "stl": run1.build["stl_path"]},
        measure=run1.measurement,
        checks=run1.checks,
    )
    # a version with NO step/stl artifacts
    store.save_version("p3-demo", 2, spec=load_spec("P01"), script=load_script("P01"), artifacts={})
    return app, tc, store


def test_api_interference_contract_and_errors(p3_app, part_runs, plate_files, tmp_path):
    _app, tc, _store = p3_app
    p01 = part_runs["P01"].build["step_path"]

    # 1) parts list with real overlap (P01 shifted +4mm in Z → overlap solid)
    r = tc.post(
        "/api/v2/assembly/interference",
        json={
            "parts": [
                {"part_id": "A", "name": "plate", "step_path": p01},
                {"part_id": "B", "name": "plate_up", "step_path": p01, "transform": {"translation": [0, 0, 4]}},
            ]
        },
    )
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["module"] == "assembly_interference"
    assert rep["pairs"][0]["status"] == "interference"
    assert rep["pairs"][0]["overlap_volume_mm3"] > 0
    assert rep["summary"]["result"] == "interference" and rep["summary"]["passed"] is False

    # 2) per-part project_id+version reference
    r = tc.post(
        "/api/v2/assembly/interference",
        json={
            "parts": [
                {"part_id": "A", "project_id": "p3-demo", "version": 1},
                {"part_id": "B", "project_id": "p3-demo", "version": 1, "transform": {"translation": [0, 0, 4]}},
            ]
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["pairs"][0]["status"] == "interference"

    # 3) top-level project reference → single-part assembly (0 pairs, not falsely "clear")
    r = tc.post("/api/v2/assembly/interference", json={"project_id": "p3-demo", "version": 1})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["summary"]["part_count"] == 1 and body["summary"]["pair_count"] == 0
    assert body["summary"]["result"] == "pass"
    assert any("少于 2 个零件" in w for w in body["summary"]["warnings"])

    # 4) honest unavailable via API (STL-only part overlapping STEP part)
    r = tc.post(
        "/api/v2/assembly/interference",
        json={"parts": [{"part_id": "A", "step_path": plate_files["step"]}, {"part_id": "B", "stl_path": plate_files["stl"]}]},
    )
    assert r.status_code == 200
    assert r.json()["pairs"][0]["status"] == "unavailable"
    assert r.json()["summary"]["passed"] is False

    # 5) errors
    r = tc.post("/api/v2/assembly/interference", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    r = tc.post("/api/v2/assembly/interference", json={"parts": [{"part_id": "A", "step_path": p01}], "project_id": "p3-demo", "version": 1})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"
    r = tc.post("/api/v2/assembly/interference", json={"project_id": "p3-demo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    r = tc.post("/api/v2/assembly/interference", json={"project_id": "nope", "version": 1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = tc.post("/api/v2/assembly/interference", json={"project_id": "p3-demo", "version": 99})
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r = tc.post("/api/v2/assembly/interference", json={"project_id": "p3-demo", "version": 2})
    assert r.status_code == 404 and r.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"
    r = tc.post(
        "/api/v2/assembly/interference",
        json={"parts": [{"part_id": "A", "step_path": p01, "quantity": 0}]},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PART"
    r = tc.post(
        "/api/v2/assembly/interference",
        json={"parts": [{"part_id": "A", "step_path": p01}, {"part_id": "A", "step_path": p01}]},
    )
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PART"


def test_api_bom_contract_json_csv_and_errors(p3_app, part_runs):
    _app, tc, _store = p3_app
    p01 = part_runs["P01"].build["step_path"]
    parts = [
        {"part_id": "a1", "part_number": "P-100", "name": "安装板", "step_path": p01, "material_id": "aluminum_6061_t6", "quantity": 2},
        {"part_id": "a2", "part_number": "P-100", "name": "安装板", "step_path": p01, "material_id": "aluminum_6061_t6", "quantity": 1},
        {"part_id": "x1", "part_number": "P-999", "name": "缺件", "step_path": str(part_runs["P01"].build["step_path"]) + ".missing", "material_id": "pla"},
    ]

    # JSON
    r = tc.post("/api/v2/assembly/bom", json={"parts": parts})
    assert r.status_code == 200, r.text
    bom = r.json()
    assert bom["module"] == "bom" and bom["total_rows"] == 2
    assert bom["rows"][0]["quantity"] == 3 and bom["rows"][0]["source_part_ids"] == ["a1", "a2"]
    assert bom["total_mass_known_g"] == pytest.approx(3 * ANALYTIC_MASS_P01_AL, rel=2e-3)
    assert bom["incomplete_items_count"] == 1 and bom["status"] == "incomplete"
    assert bom["rows"][1]["unit_mass_g"] is None and bom["rows"][1]["subtotal_mass_g"] is None

    # CSV
    r = tc.post("/api/v2/assembly/bom", json={"parts": parts, "format": "csv"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers.get("content-disposition", "")
    assert r.content[:3] == b"\xef\xbb\xbf"
    table = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
    assert table[0] == BOM_CSV_COLUMNS
    assert table[1][1] == "P-100" and table[1][5] == "3" and table[1][13] == "ok"
    assert table[2][1] == "P-999" and table[2][9] == "" and table[2][13] == "incomplete"
    assert table[-1][1] == "TOTAL"

    # project_id+version reference (single part, complete)
    r = tc.post("/api/v2/assembly/bom", json={"project_id": "p3-demo", "version": 1, "parts": None})
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["total_rows"] == 1
    # material unknown → mass unavailable, honest incomplete (single part from project has no material)
    assert b["rows"][0]["status"] == "incomplete" and b["rows"][0]["unit_mass_g"] is None

    # errors
    r = tc.post("/api/v2/assembly/bom", json={"parts": parts, "format": "xml"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = tc.post("/api/v2/assembly/bom", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    r = tc.post("/api/v2/assembly/bom", json={"project_id": "p3-demo", "version": 2})
    assert r.status_code == 404 and r.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"
    r = tc.post("/api/v2/assembly/bom", json={"project_id": "nope", "version": 1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = tc.post("/api/v2/assembly/bom", json={"project_id": "p3-demo", "version": 99})
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r = tc.post("/api/v2/assembly/bom", json={"parts": [{"name": "no id", "step_path": p01}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PART"
    r = tc.post("/api/v2/assembly/bom", json={"parts": "not-a-list"})
    assert r.status_code == 422  # pydantic validation


def test_api_drawing_svg_contract_and_errors(p3_app, part_runs, tmp_path):
    _app, tc, _store = p3_app
    p01 = part_runs["P01"].build["step_path"]

    # step_path
    r = tc.post(
        "/api/v2/drawing/svg",
        json={"step_path": p01, "part_name": "P01", "material_id": "aluminum_6061_t6", "drawing_number": "API-P01", "date": "2027-01-01"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == "drawing_svg"
    assert isinstance(body["svg"], str) and body["svg"].startswith("<?xml")
    assert body["svg_bytes"] == len(body["svg"].encode("utf-8"))
    assert [v["name"] for v in body["views"]][:3] == ["front", "top", "right"]
    dims = {d["id"]: d["value_mm"] for d in body["dimensions"]}
    assert dims == pytest.approx({"length": 100.0, "width": 60.0, "height": 8.0})
    _svg_root(body["svg"])
    assert "API-P01" in body["svg"]

    # project_id+version reference
    r = tc.post("/api/v2/drawing/svg", json={"project_id": "p3-demo", "version": 1, "part_name": "P01-ref"})
    assert r.status_code == 200, r.text
    body2 = r.json()
    assert body2["geometry"]["step_path"].endswith("part.step")
    assert "P01-ref" in body2["svg"]
    assert {d["id"]: d["value_mm"] for d in body2["dimensions"]} == pytest.approx({"length": 100.0, "width": 60.0, "height": 8.0})

    # projection / scale / no-iso options
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "projection": "first", "scale": 0.5, "include_iso": False})
    assert r.status_code == 200, r.text
    b3 = r.json()
    assert b3["projection"] == "first" and b3["scale"] == 0.5 and b3["scale_label"] == "1:2"
    assert [v["name"] for v in b3["views"]] == ["front", "top", "right"]
    assert b3["mass_g"] is None and "N/A" in b3["svg"]

    # errors
    r = tc.post("/api/v2/drawing/svg", json={})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": str(tmp_path / "missing.step")})
    assert r.status_code == 404 and r.json()["error"]["code"] == "STEP_FILE_NOT_FOUND"
    bad = tmp_path / "bad.step"
    bad.write_text("not a step file\n", encoding="utf-8")
    r = tc.post("/api/v2/drawing/svg", json={"step_path": str(bad)})
    assert r.status_code == 422 and r.json()["error"]["code"] == "GEOMETRY_LOAD_FAILED"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "material_id": "unobtainium"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "UNKNOWN_MATERIAL"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "projection": "sideways"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "scale": -2})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "page": "A0"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "date": "01/01/2027"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PARAMETER"
    r = tc.post("/api/v2/drawing/svg", json={"project_id": "p3-demo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_PROJECT_REFERENCE"
    r = tc.post("/api/v2/drawing/svg", json={"project_id": "nope", "version": 1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r = tc.post("/api/v2/drawing/svg", json={"project_id": "p3-demo", "version": 99})
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r = tc.post("/api/v2/drawing/svg", json={"project_id": "p3-demo", "version": 2})
    assert r.status_code == 404 and r.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"
    r = tc.post("/api/v2/drawing/svg", json={"step_path": p01, "project_id": "p3-demo", "version": 1})
    assert r.status_code == 422 and r.json()["error"]["code"] == "INVALID_REQUEST"

    # existing endpoints still healthy alongside phase3 router
    assert tc.get("/api/health").status_code == 200
    assert tc.get("/api/v2/engineering/materials").status_code == 200
