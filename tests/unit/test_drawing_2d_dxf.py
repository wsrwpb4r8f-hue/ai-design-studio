"""Strict acceptance tests for the Phase 2b prototype ``ais.drawing.export_2d``.

The exported DXF is read back with ``ezdxf.readfile()`` and checked for REAL
``DIMENSION`` / ``TEXT`` / ``MTEXT`` / ``HATCH`` entities (not exploded
primitives), the AC1027 header + ``$INSUNITS == 4`` (mm), complete layers, and
geometric measurements against the P01 mounting plate (100 x 60 x 8 mm,
4 x Ø6 holes, hole inset 10 mm, R5 corner fillets).
"""

from __future__ import annotations

import json
import math
import sys
from pathlib import Path

import pytest

ezdxf = pytest.importorskip("ezdxf")

from ais.drawing import (  # noqa: E402
    DXF_VERSION,
    LAYER_ANNOTATION,
    LAYER_DIMENSIONS,
    LAYER_TITLE_BLOCK,
    DrawingOptions,
    build_solid_from_spec,
    export_drawing,
    summarize_dxf,
)
from ais.drawing.export_2d import (  # noqa: E402
    HATCH_COLOR,
    HATCH_PATTERN,
    HATCH_PATTERN_ANGLE,
    HATCH_PATTERN_SCALE,
    LAYER_HATCH,
    LAYER_HIDDEN,
    LAYER_SECTION,
    LAYER_SHEET,
    LAYER_VISIBLE,
    REQUIRED_LAYERS,
    DrawingError,
)

ROOT = Path(__file__).resolve().parents[2]
P01_SPEC = json.loads((ROOT / "tests" / "parts" / "P01.json").read_text(encoding="utf-8"))

# Nominal P01 dimensions (tests/parts/P01.json) the DXF must measure back.
NOMINAL = {
    "length": 100.0,
    "width": 60.0,
    "thickness": 8.0,
    "hole_d": 6.0,
    "hole_inset": 10.0,
}
TOL = 0.01  # mm, acceptance tolerance from the brief


@pytest.fixture(scope="module")
def exported(tmp_path_factory):
    """One full P01 export (DXF + SVG + PDF + PNG) shared by the read-back tests."""
    out = tmp_path_factory.mktemp("p01-drawing")
    opts = DrawingOptions(
        part_number="AIS-P01",
        projection="first",
        scale=1.0,
        page="A3",
        formats=("dxf", "svg", "pdf", "png"),
        basename="drawing",
    )
    return export_drawing(spec=P01_SPEC, out_dir=out, options=opts)


@pytest.fixture(scope="module")
def exported_doc(exported):
    return ezdxf.readfile(str(exported.files["dxf"]))


# --------------------------------------------------------------------------- #
# 1. Files and optional renders
# --------------------------------------------------------------------------- #


def test_output_files_nonempty(exported):
    import importlib.util

    res = exported
    has_mpl = importlib.util.find_spec("matplotlib") is not None
    expected_fmts = ("dxf", "svg", "pdf", "png") if has_mpl else ("dxf", "svg")
    if has_mpl:
        assert res.skipped == {}
    else:
        assert set(res.skipped) == {"pdf", "png"}, res.skipped
        for fmt in ("pdf", "png"):
            assert "matplotlib is not installed" in res.skipped[fmt], res.skipped[fmt]

    for fmt in expected_fmts:
        assert fmt in res.files, f"missing {fmt} in {res.files}"
        p = Path(res.files[fmt])
        assert p.is_file() and p.stat().st_size > 0, f"{fmt} output missing/empty"
    sizes = {fmt: Path(res.files[fmt]).stat().st_size for fmt in expected_fmts}
    assert sizes["dxf"] > 100_000, sizes
    assert sizes["svg"] > 50_000, sizes
    assert Path(res.files["svg"]).read_text(encoding="utf-8").lstrip().startswith("<?xml")
    if has_mpl:
        assert sizes["pdf"] > 20_000, sizes
        assert sizes["png"] > 20_000, sizes
        assert Path(res.files["pdf"]).read_bytes()[:5] == b"%PDF-"


# --------------------------------------------------------------------------- #
# 2. DXF header: version + units
# --------------------------------------------------------------------------- #


def test_dxf_version_and_units(exported_doc):
    doc = exported_doc
    assert doc.dxfversion == DXF_VERSION == "AC1027"
    assert doc.header["$INSUNITS"] == 4  # millimetres


# --------------------------------------------------------------------------- #
# 3. Layers complete and populated
# --------------------------------------------------------------------------- #


def test_layers_complete_and_populated(exported_doc):
    doc = exported_doc
    layer_names = {layer.dxf.name for layer in doc.layers}
    for name in REQUIRED_LAYERS:
        assert name in layer_names, f"layer {name} missing"
    counts = {}
    for e in doc.modelspace():
        counts[e.dxf.layer] = counts.get(e.dxf.layer, 0) + 1
    for name in REQUIRED_LAYERS:
        assert counts.get(name, 0) > 0, f"layer {name} has no entities"
    # geometry layers really carry projected geometry
    assert counts[LAYER_SHEET] > 100  # frame + title block outlines
    assert counts[LAYER_VISIBLE] > 20  # front/top/right/iso visible edges
    assert counts[LAYER_HIDDEN] > 5  # hidden lines of holes etc.
    assert counts[LAYER_SECTION] >= 4  # section outline edges
    assert counts[LAYER_DIMENSIONS] >= 3
    assert counts[LAYER_TITLE_BLOCK] >= 3
    assert counts[LAYER_ANNOTATION] >= 2


# --------------------------------------------------------------------------- #
# 4. REAL DIMENSION entities, measured from the projected geometry
# --------------------------------------------------------------------------- #


def test_dimension_entities_real_and_measured(exported):
    doc = ezdxf.readfile(str(exported.files["dxf"]))
    msp = doc.modelspace()
    dims = list(msp.query("DIMENSION"))
    assert len(dims) >= 3, "need at least 3 real DIMENSION entities"
    assert len(dims) == 5, [d.get_measurement() for d in dims]

    measurements = []
    for d in dims:
        assert d.dxf.layer == LAYER_DIMENSIONS
        assert d.dxf.dimstyle == "AIS_MM"
        # every DIMENSION points to a rendered anonymous geometry block
        blk_name = d.dxf.get("geometry")
        assert blk_name and doc.blocks.get(blk_name) is not None
        blk_texts = [e.plain_text() if e.dxftype() == "MTEXT" else e.dxf.text for e in doc.blocks.get(blk_name) if e.dxftype() in ("TEXT", "MTEXT")]
        assert blk_texts, "dimension geometry block has no rendered text"
        m = float(d.get_measurement())
        assert m > 0
        measurements.append(m)

    # linear dims: length, width, thickness, hole inset; diameter: hole
    linear = [d for d in dims if (int(d.dxf.dimtype) & 7) == 0]
    diameter = [d for d in dims if (int(d.dxf.dimtype) & 7) == 3]
    assert len(linear) >= 3
    assert len(diameter) >= 1

    # every measured value matches a P01 nominal dimension within 0.01 mm
    for m in measurements:
        assert min(abs(m - v) for v in NOMINAL.values()) <= TOL, f"stray measurement {m}"
    # every P01 nominal dimension is measured back within 0.01 mm
    for name, v in NOMINAL.items():
        assert any(abs(m - v) <= TOL for m in measurements), f"{name}={v} not measured (got {measurements})"

    # the API result names each dimension and its true value
    by_name = {d["name"]: d for d in exported.dimensions}
    assert set(by_name) == {"length", "width", "thickness", "hole_diameter", "hole_inset"}
    assert by_name["length"]["measurement"] == pytest.approx(100.0, abs=TOL)
    assert by_name["width"]["measurement"] == pytest.approx(60.0, abs=TOL)
    assert by_name["thickness"]["measurement"] == pytest.approx(8.0, abs=TOL)
    assert by_name["hole_diameter"]["measurement"] == pytest.approx(6.0, abs=TOL)
    assert by_name["hole_inset"]["measurement"] == pytest.approx(10.0, abs=TOL)
    assert all(d["layer"] == LAYER_DIMENSIONS for d in exported.dimensions)
    assert "100" in by_name["length"]["text"]
    assert "Ø6" in by_name["hole_diameter"]["text"] or "6" in by_name["hole_diameter"]["text"]


# --------------------------------------------------------------------------- #
# 5. REAL TEXT / MTEXT annotation layer (title block info)
# --------------------------------------------------------------------------- #


def test_text_entities_title_block(exported):
    doc = ezdxf.readfile(str(exported.files["dxf"]))
    msp = doc.modelspace()
    texts = list(msp.query("TEXT MTEXT"))
    assert len(texts) >= 3, "need at least 3 TEXT/MTEXT entities"
    title_texts = [t for t in texts if t.dxf.layer == LAYER_TITLE_BLOCK]
    annot_texts = [t for t in texts if t.dxf.layer == LAYER_ANNOTATION]
    assert len(title_texts) >= 5
    assert len(annot_texts) >= 2
    assert all(t.dxf.layer in (LAYER_TITLE_BLOCK, LAYER_ANNOTATION) for t in texts)

    def as_text(e):
        return str(e.dxf.text) if e.dxftype() == "TEXT" else str(e.plain_text())

    joined = "\n".join(as_text(t) for t in title_texts)
    assert "AIS-P01" in joined  # part number
    assert "UNIT: mm" in joined  # unit mm
    assert "SCALE: 1:1" in joined  # scale
    assert "PROJECTION: FIRST ANGLE" in joined  # projection standard marker
    assert "TITLE: MOUNTING PLATE" in joined

    mtexts = [t for t in title_texts if t.dxftype() == "MTEXT"]
    assert len(mtexts) >= 1
    assert "NOTES" in mtexts[0].plain_text()

    annot_joined = "\n".join(as_text(t) for t in annot_texts)
    assert "ISOMETRIC VIEW" in annot_joined
    assert "SECTION A-A" in annot_joined

    # exported.texts mirrors what is in the file
    assert len(exported.texts) == len(texts)


def test_summarize_dxf_matches_export(exported):
    summary = summarize_dxf(exported.files["dxf"])
    assert summary["dxfversion"] == "AC1027"
    assert summary["insunits"] == 4
    assert len(summary["dimensions"]) == len(exported.dimensions) == 5
    assert len(summary["texts"]) == len(exported.texts)
    assert summary["hatches"] == exported.hatches
    for name in REQUIRED_LAYERS:
        assert name in summary["layers"]


# --------------------------------------------------------------------------- #
# 5b. REAL HATCH entity: section cut face hatched on its own layer
# --------------------------------------------------------------------------- #


def test_section_hatch_real_entity(exported):
    doc = ezdxf.readfile(str(exported.files["dxf"]))
    msp = doc.modelspace()
    hatches = list(msp.query("HATCH"))
    assert len(hatches) == 1, "P01 mid-plane cut is one closed 60 x 8 face -> one HATCH"
    h = hatches[0]

    # dedicated layer: only the HATCH entity lives there (no fake LINE hatching)
    hatch_layer_entities = [e for e in msp if e.dxf.layer == LAYER_HATCH]
    assert [e.dxftype() for e in hatch_layer_entities] == ["HATCH"]
    assert h.dxf.layer == LAYER_HATCH == "HATCH"
    assert LAYER_HATCH in {layer.dxf.name for layer in doc.layers}
    hatch_layer = doc.layers.get(LAYER_HATCH)
    assert int(hatch_layer.dxf.color) == HATCH_COLOR == 8
    assert int(hatch_layer.dxf.lineweight) == 13  # 0.13 mm

    # real pattern fill (not a solid fill), standard 45° ANSI31 family
    assert h.dxf.pattern_name == HATCH_PATTERN == "ANSI31"
    assert h.dxf.pattern_name  # non-empty
    assert int(h.dxf.solid_fill) == 0
    assert h.dxf.pattern_scale == pytest.approx(HATCH_PATTERN_SCALE) == pytest.approx(1.0)
    assert h.dxf.pattern_angle == pytest.approx(HATCH_PATTERN_ANGLE) == pytest.approx(0.0)
    assert int(h.dxf.color) == HATCH_COLOR == 8
    assert int(h.dxf.hatch_style) == 0  # NORMAL: nested loops are islands
    assert len(h.pattern.lines) >= 1
    assert h.pattern.lines[0].angle == pytest.approx(45.0)
    assert h.pattern.lines[0].offset.magnitude == pytest.approx(3.175, abs=0.01)  # ISO metric pitch

    # boundary: one closed EXTERNAL edge path from the 4 real cut edges
    assert len(h.paths) == 1
    bp = h.paths[0]
    assert int(bp.path_type_flags) & 1  # BOUNDARY_PATH_EXTERNAL
    edges = list(bp.edges)
    assert len(edges) == 4
    assert all(e.EDGE_TYPE == "LineEdge" for e in edges)

    # boundary bbox and area match the section view on the sheet (60 x 8 mm cut face)
    sx0, sy0, sx1, sy1 = exported.views["section"]["bbox"]
    assert len(exported.hatches) == 1
    info = exported.hatches[0]
    assert info["layer"] == LAYER_HATCH
    assert info["pattern_name"] == "ANSI31"
    assert info["pattern_scale"] == pytest.approx(1.0)
    assert info["pattern_angle"] == pytest.approx(0.0)
    assert info["color"] == HATCH_COLOR
    assert info["hatch_style"] == 0
    assert info["solid_fill"] is False
    assert info["path_count"] == 1
    assert info["path_flags"] == [1]
    assert info["bbox"] == pytest.approx([sx0, sy0, sx1, sy1], abs=0.01)
    assert info["bbox"][2] - info["bbox"][0] == pytest.approx(60.0, abs=0.01)
    assert info["bbox"][3] - info["bbox"][1] == pytest.approx(8.0, abs=0.01)
    assert info["area"] == pytest.approx(60.0 * 8.0, abs=0.01)  # 480 mm² solid cut face


def test_section_hatch_island_loop(tmp_path):
    """A cut through a Ø4 hole along X: outline + nested circular island loop."""
    import build123d as bd

    part = bd.Box(100, 60, 8) - bd.Rot(0, 90, 0) * bd.Cylinder(radius=2, height=120)
    res = export_drawing(
        part=part,
        out_dir=tmp_path / "island",
        options=DrawingOptions(part_number="AIS-ISL", formats=("dxf",)),
    )
    doc = ezdxf.readfile(str(res.files["dxf"]))
    hatches = list(doc.modelspace().query("HATCH"))
    assert len(hatches) == 1
    h = hatches[0]
    assert h.dxf.layer == LAYER_HATCH
    assert h.dxf.pattern_name == "ANSI31"
    assert len(h.paths) == 2
    assert sorted(int(p.path_type_flags) for p in h.paths) == [0, 1]  # EXTERNAL + DEFAULT island
    island = next(p for p in h.paths if int(p.path_type_flags) == 0)
    outer = next(p for p in h.paths if int(p.path_type_flags) == 1)
    # full circle island -> two half arcs (DXF arc edges cannot span 360°)
    assert [e.EDGE_TYPE for e in island.edges] == ["ArcEdge", "ArcEdge"]
    assert all(e.radius == pytest.approx(2.0, abs=0.01) for e in island.edges)
    assert len(outer.edges) == 4
    assert all(e.EDGE_TYPE == "LineEdge" for e in outer.edges)
    # net hatched area = 60 x 8 outline minus the Ø4 island
    info = res.hatches[0]
    assert info["path_count"] == 2 and info["path_flags"] == [0, 1]
    assert info["area"] == pytest.approx(480.0 - math.pi * 2.0**2, abs=0.15)


def test_section_hatch_split_loops_with_arcs(tmp_path):
    """A Ø10 hole along X through the 8 mm plate splits the cut face in two."""
    import build123d as bd

    part = bd.Box(100, 60, 8) - bd.Rot(0, 90, 0) * bd.Cylinder(radius=5, height=120)
    res = export_drawing(
        part=part,
        out_dir=tmp_path / "split",
        options=DrawingOptions(part_number="AIS-SPL", formats=("dxf",)),
    )
    doc = ezdxf.readfile(str(res.files["dxf"]))
    hatches = list(doc.modelspace().query("HATCH"))
    assert len(hatches) == 1
    h = hatches[0]
    assert len(h.paths) == 2
    assert [int(p.path_type_flags) for p in h.paths] == [1, 1]  # two disjoint EXTERNAL faces
    edge_types = sorted(e.EDGE_TYPE for p in h.paths for e in p.edges)
    assert edge_types.count("ArcEdge") == 2  # one cylindrical arc per face
    assert edge_types.count("LineEdge") == 6
    # net area = 60 x 8 minus the part of the R5 disk that lies inside the plate
    # removed = ∫_-4^4 2√(25-z²) dz = 4 * (6 + 12.5 * asin(0.8)) ≈ 70.365
    removed = 4.0 * (6.0 + 12.5 * math.asin(0.8))
    info = res.hatches[0]
    assert info["path_count"] == 2 and info["path_flags"] == [1, 1]
    assert info["area"] == pytest.approx(480.0 - removed, abs=0.15)


# --------------------------------------------------------------------------- #
# 6. Views: 4 views + section, geometry sizes match P01
# --------------------------------------------------------------------------- #


def test_views_and_geometry_sizes(exported):
    views = exported.views
    assert set(views) == {"front", "top", "right", "iso", "section"}

    def size(name):
        x0, y0, x1, y1 = views[name]["bbox"]
        return x1 - x0, y1 - y0

    assert size("front") == pytest.approx((100.0, 8.0), abs=TOL)
    assert size("top") == pytest.approx((100.0, 60.0), abs=TOL)
    assert size("right") == pytest.approx((60.0, 8.0), abs=TOL)
    assert size("section") == pytest.approx((60.0, 8.0), abs=TOL)
    assert views["top"]["hole"]["radius"] == pytest.approx(3.0, abs=TOL)
    assert views["top"]["hole"]["count"] == 4

    # no two views overlap on the sheet
    names = list(views)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = views[names[i]]["bbox"], views[names[j]]["bbox"]
            ox = min(a[2], b[2]) - max(a[0], b[0])
            oy = min(a[3], b[3]) - max(a[1], b[1])
            assert not (ox > 1e-6 and oy > 1e-6), f"views {names[i]} and {names[j]} overlap"


# --------------------------------------------------------------------------- #
# 7. First-angle vs third-angle layout (views swap sides)
# --------------------------------------------------------------------------- #


def test_first_angle_layout(exported):
    v = exported.views
    fx, fy = v["front"]["center"]
    tx, ty = v["top"]["center"]
    rx, ry = v["right"]["center"]
    assert ty < fy, "first angle: top view must sit BELOW the front view"
    assert rx < fx, "first angle: view from the right must sit LEFT of the front view"
    assert v["iso"]["center"][0] > fx
    assert v["section"]["center"][1] < v["iso"]["center"][1]


def test_third_angle_layout(tmp_path):
    res = export_drawing(
        spec=P01_SPEC,
        out_dir=tmp_path / "third",
        options=DrawingOptions(part_number="AIS-P01", projection="third", formats=("dxf",)),
    )
    v = res.views
    fx, fy = v["front"]["center"]
    tx, ty = v["top"]["center"]
    rx, ry = v["right"]["center"]
    assert ty > fy, "third angle: top view must sit ABOVE the front view"
    assert rx > fx, "third angle: view from the right must sit RIGHT of the front view"

    doc = ezdxf.readfile(str(res.files["dxf"]))
    msp = doc.modelspace()
    assert doc.dxfversion == "AC1027"
    assert doc.header["$INSUNITS"] == 4
    assert len(list(msp.query("DIMENSION"))) == 5
    assert len(list(msp.query("TEXT MTEXT"))) >= 8
    joined = "\n".join(str(t.dxf.text) for t in msp.query("TEXT") if t.dxf.layer == LAYER_TITLE_BLOCK)
    assert "PROJECTION: THIRD ANGLE" in joined


# --------------------------------------------------------------------------- #
# 8. Scaled sheet: DIMLFAC displays true size; measurement stays geometric
# --------------------------------------------------------------------------- #


def test_scaled_sheet_uses_dimlfac(tmp_path):
    res = export_drawing(
        spec=P01_SPEC,
        out_dir=tmp_path / "half",
        options=DrawingOptions(part_number="AIS-P01", scale=0.5, formats=("dxf",)),
    )
    doc = ezdxf.readfile(str(res.files["dxf"]))
    dims = list(doc.modelspace().query("DIMENSION"))
    measurements = sorted(float(d.get_measurement()) for d in dims)
    # geometry is drawn at 1:2 -> sheet measurements are half of nominal
    assert measurements == pytest.approx([3.0, 4.0, 5.0, 30.0, 50.0], abs=TOL)
    # ...while the reported true value (measurement / scale) equals nominal
    by_name = {d["name"]: d for d in res.dimensions}
    for name, key in (
        ("length", "length"),
        ("width", "width"),
        ("thickness", "thickness"),
        ("hole_diameter", "hole_d"),
        ("hole_inset", "hole_inset"),
    ):
        assert by_name[name]["value_true"] == pytest.approx(NOMINAL[key], abs=TOL)
    assert float(doc.dimstyles.get("AIS_MM").dxf.dimlfac) == pytest.approx(2.0)
    assert any("SCALE: 1:2" in t["text"] for t in res.texts)


# --------------------------------------------------------------------------- #
# 9. Accepts a build123d solid directly; optional matplotlib missing -> skip
# --------------------------------------------------------------------------- #


def test_accepts_build123d_part_object(tmp_path):
    part = build_solid_from_spec(P01_SPEC)
    res = export_drawing(
        part=part,
        out_dir=tmp_path / "part",
        options=DrawingOptions(part_number="AIS-P01", formats=("dxf",)),
    )
    assert Path(res.files["dxf"]).is_file()
    assert sorted(d["measurement"] for d in res.dimensions) == pytest.approx([6.0, 8.0, 10.0, 60.0, 100.0], abs=TOL)


def test_missing_matplotlib_skips_pdf_gracefully(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "matplotlib", None)  # simulate "not installed"
    res = export_drawing(
        spec=P01_SPEC,
        out_dir=tmp_path / "nomatplotlib",
        options=DrawingOptions(part_number="AIS-P01", formats=("dxf", "pdf")),
    )
    assert "pdf" in res.skipped and "matplotlib" in res.skipped["pdf"]
    assert "pdf" not in res.files
    assert Path(res.files["dxf"]).is_file()
    assert len(res.dimensions) == 5  # DXF is unaffected


# --------------------------------------------------------------------------- #
# 10. Input validation
# --------------------------------------------------------------------------- #


def test_invalid_options_raise(tmp_path):
    base = dict(spec=P01_SPEC, out_dir=tmp_path / "bad")
    with pytest.raises(DrawingError):
        export_drawing(out_dir=tmp_path / "bad")  # neither part nor spec
    with pytest.raises(DrawingError):
        export_drawing(**base, options=DrawingOptions(projection="second"))  # type: ignore[arg-type]
    with pytest.raises(DrawingError):
        export_drawing(**base, options=DrawingOptions(page="A0"))
    with pytest.raises(DrawingError):
        export_drawing(**base, options=DrawingOptions(scale=0))
    with pytest.raises(DrawingError):
        export_drawing(**base, options=DrawingOptions(formats=("png",)))  # dxf required
    with pytest.raises(DrawingError):
        export_drawing(**base, options=DrawingOptions(formats=("dxf", "bmp")))
