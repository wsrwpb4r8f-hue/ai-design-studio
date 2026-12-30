"""M1: Build123dAdapter — build, STEP/STL validation, B-rep measure, half-face merge."""

from __future__ import annotations

import ast
import copy
import json
from pathlib import Path

import pytest
from conftest import load_part, load_spec

from ais.engines import cylinders as cyl
from ais.engines.base import (
    GEOMETRY_EMPTY,
    SYNTAX_ERROR,
)
from ais.engines.build123d_adapter import ENGINE_VERSION, Build123dAdapter


@pytest.fixture(scope="module")
def adapter(sandbox_config):
    return Build123dAdapter(sandbox_config)


def _params(spec):
    return {p["name"]: p["value"] for p in spec["parameters"]}


def test_adapter_metadata(adapter):
    assert adapter.name == "build123d"
    assert adapter.version == ENGINE_VERSION == "0.15.0"
    assert adapter.capabilities["step"] and adapter.capabilities["stl"]
    assert adapter.render_preview("x.stl", "x.png") is False


def test_build_and_measure_p01(adapter, tmp_path):
    spec, script = load_part("P01")
    br = adapter.build(script, _params(spec), str(tmp_path / "art"))
    assert br.ok, br.message
    assert br.error_code is None
    assert br.model_volume == pytest.approx(46923.54, rel=0.005)
    assert br.model_bbox_size == pytest.approx([100.0, 60.0, 8.0], abs=1e-6)

    sv = adapter.validate(br.step_path, "step")
    assert sv.ok, sv.errors
    assert sv.details["header_ok"] and sv.details["solids"] == 1 and sv.details["valid"]

    tv = adapter.validate(br.stl_path, "stl")
    assert tv.ok, tv.errors
    assert tv.details["watertight"] and tv.details["winding_consistent"] and tv.details["faces"] > 0

    m = adapter.measure(br.step_path)
    assert m.solid_count == 1
    assert m.shape_valid is True
    assert m.shells_manifold is True
    assert m.shell_count >= 1
    assert m.volume == pytest.approx(46923.54, rel=0.005)
    assert m.bbox_size == pytest.approx([100.0, 60.0, 8.0], abs=0.01)
    assert len(m.holes) == 4
    for h in m.holes:
        assert h["diameter"] == pytest.approx(6.0, abs=1e-6)
        assert h["axis_name"] == "z"
        assert h["angular_coverage"] == pytest.approx(1.0, abs=1e-3)
    centers = {(round(h["center"][0] + 50, 3), round(h["center"][1] + 30, 3)) for h in m.holes}
    assert centers == {(10.0, 10.0), (90.0, 10.0), (10.0, 50.0), (90.0, 50.0)}
    # 4 corner fillet faces of radius 5
    assert m.fillet_face_count == 4
    assert all(r == pytest.approx(5.0, abs=1e-6) for r in m.fillet_radii)
    assert len(m.fillet_radii) == 4
    # exact wall candidates exist in the report (not a gate for P01 — no declared wall)
    assert "planar_walls" in m.wall and "radial_walls" in m.wall


def test_no_is_closed_used_in_solid_validity(repo_root):
    """C1 must use is_valid + is_manifold + volume>0 — never is_closed (1D property)."""
    files = [
        repo_root / "ais" / "engines" / "build123d_adapter.py",
        repo_root / "ais" / "checks" / "assertions.py",
        repo_root / "ais" / "sandbox" / "runner.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr != "is_closed", f"{path} uses .is_closed"
            if isinstance(node, ast.Name):
                assert node.id != "is_closed", f"{path} references is_closed"


def test_cylinders_merge_two_half_faces_synthetic():
    d, L = 6.0, 8.0
    half_area = 0.5 * 3.141592653589793 * d * L
    faces = [
        cyl.CylinderFace("hole", d, (0, 0, 1), (10, 20, 0), 0.0, L, half_area),
        cyl.CylinderFace("hole", d, (0, 0, -1), (10, 20, 5), 0.0, L, half_area),  # opposite axis sign, same line
    ]
    merged = cyl.merge_cylinder_faces(faces)
    assert len(merged) == 1
    m = merged[0]
    assert m.face_count == 2 and m.merged_faces is True
    assert m.angular_coverage == pytest.approx(1.0, abs=1e-6)
    assert m.diameter == pytest.approx(d)
    assert m.center == pytest.approx((10.0, 20.0, 0.0), abs=1e-6)
    holes, bosses, _fillets = cyl.assemble_holes(merged)
    assert len(holes) == 1 and holes[0]["face_count"] == 2 and holes[0]["merged_faces"] is True


def test_cylinders_hole_vs_boss_by_normal_radial_sign():
    full_area = 3.141592653589793 * 10.0 * 8.0
    faces = [
        cyl.CylinderFace("hole", 10.0, (0, 0, 1), (0, 0, 0), 0.0, 8.0, full_area),
        cyl.CylinderFace("boss", 10.0, (0, 0, 1), (30, 0, 0), 0.0, 8.0, full_area),
    ]
    merged = cyl.merge_cylinder_faces(faces)
    holes, bosses, _ = cyl.assemble_holes(merged)
    assert len(holes) == 1 and len(bosses) == 1


def test_half_cylinder_hole_merged_from_real_geometry(adapter, tmp_path):
    """Real OCCT split: union of two notched halves yields TWO half-cylinder faces for one hole."""
    from build123d import Align, Box, Cylinder, Mode, Plane, export_step, mirror

    left = Box(20, 20, 8, align=(Align.MIN, Align.CENTER, Align.MIN)) - Cylinder(
        3, 8, align=(Align.CENTER, Align.CENTER, Align.MIN)
    )
    right = mirror(left, Plane.YZ)
    solid = left.fuse(right)
    step = tmp_path / "split_hole.step"
    export_step(solid, str(step))

    m = adapter.measure(str(step))
    assert len(m.holes) == 1, m.holes
    h = m.holes[0]
    assert h["diameter"] == pytest.approx(6.0, abs=1e-6)
    assert h["face_count"] == 2
    assert h["merged_faces"] is True
    assert h["angular_coverage"] == pytest.approx(1.0, abs=1e-3)
    assert h["center"] == pytest.approx([0.0, 0.0, 0.0], abs=1e-3)
    assert any("merged 2" in note for note in m.notes)
    assert m.fillet_radii == []  # concave hole faces are not fillets


def test_counterbore_detected_from_real_geometry(adapter, tmp_path):
    from build123d import Align, Box, BuildPart, Cylinder, Locations, Mode, export_step

    with BuildPart() as bp:
        Box(100, 50, 10, align=(Align.MIN, Align.MIN, Align.MIN))
        for x, y in ((25, 25), (75, 25)):
            with Locations((x, y, 0)):
                Cylinder(3.3, 10, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
            with Locations((x, y, 6)):
                Cylinder(5.5, 4, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    step = tmp_path / "cbore.step"
    export_step(bp.part, str(step))
    m = adapter.measure(str(step))
    assert len(m.holes) == 2, m.holes
    for h in m.holes:
        assert h["diameter"] == pytest.approx(6.6, abs=1e-6)
        assert h["counterbore"] is not None
        assert h["counterbore"]["diameter"] == pytest.approx(11.0, abs=1e-6)
        assert h["counterbore"]["depth"] == pytest.approx(4.0, abs=1e-6)
        assert h["span"] == pytest.approx([0.0, 10.0], abs=1e-6)


def test_validate_rejects_bad_artifacts(adapter, tmp_path):
    assert adapter.validate(str(tmp_path / "nope.step"), "step").ok is False
    empty = tmp_path / "empty.step"
    empty.write_text("")
    assert adapter.validate(str(empty), "step").ok is False
    bad = tmp_path / "bad.step"
    bad.write_text("hello world")
    r = adapter.validate(str(bad), "step")
    assert r.ok is False and any("ISO-10303-21" in e for e in r.errors)
    # open (non-watertight) STL
    import trimesh

    open_mesh = trimesh.Trimesh(vertices=[[0, 0, 0], [1, 0, 0], [0, 1, 0]], faces=[[0, 1, 2]], process=False)
    open_stl = tmp_path / "open.stl"
    open_mesh.export(str(open_stl))
    r2 = adapter.validate(str(open_stl), "stl")
    assert r2.ok is False and any("watertight" in e for e in r2.errors)


def test_param_schema_static_parsing(adapter):
    _, script = load_part("P01")
    ps = adapter.param_schema(script)
    assert {p.name for p in ps} == {"length", "width", "thickness", "hole_d", "hole_inset", "corner_r"}


def test_build_reports_syntax_and_empty_geometry_errors(adapter, tmp_path):
    br = adapter.build("def build(:\n", {}, str(tmp_path / "a1"))
    assert not br.ok and br.error_code == SYNTAX_ERROR
    br2 = adapter.build("PARAMS = {}\ndef build(p):\n    return None\n", {}, str(tmp_path / "a2"))
    assert not br2.ok and br2.error_code == GEOMETRY_EMPTY
