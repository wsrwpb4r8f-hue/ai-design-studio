"""#185: coaxial same-diameter expected-hole coalescing in ``expected_holes()``.

P07 (flanged bushing) failure root cause: when PartSpec models the body and
flange as two coaxial ``tube`` features sharing ``bore_d``, the MegaSeek m3-v2
run produced a geometrically correct part (one merged Ø18 through bore) but
``expected_holes()`` emitted one ``:bore`` per tube feature (``F1:bore`` and
``F2:bore``) with no axial-interval reasoning, so C4 always failed with
``missing/mismatched hole F2:bore``.

Fix boundary (#185): merge expected holes only when ALL three conditions hold:

  1. same axis line (same axis direction + radial distance <= tolerance);
  2. same diameter (difference <= tolerance);
  3. axial intervals overlap or are contiguous (touching within tolerance).

Never merged: distinct-position holes, stepped coaxial bores with different
diameters, and same-axis same-diameter bores separated by a clear axial gap.
"""

from __future__ import annotations

import copy

import pytest
from conftest import load_spec

from ais.checks.assertions import COAXIAL_HOLE_MERGE_TOL_MM, expected_holes
from ais.pipeline import run_part
from ais.spec import validate_spec


def _p(name: str, value: float, lo: float, hi: float, desc: str) -> dict:
    return {
        "name": name,
        "value": value,
        "unit": "mm",
        "min": lo,
        "max": hi,
        "description": desc,
        "source": "user",
        "confirmed": True,
        "criticality": "critical",
    }


def _spec(part_type: str, title: str, params: list[dict], features: list[dict]) -> dict:
    return {
        "schema_version": "1.0",
        "part_type": part_type,
        "title": title,
        "summary": title,
        "parameters": params,
        "constraints": [],
        "features": features,
        "assumptions": [],
        "open_questions": [],
    }


def _assert_valid(spec: dict) -> None:
    structural, sem = validate_spec(spec)
    assert structural == [], structural
    assert sem.ok, [str(e) for e in sem.errors]


# ---------------------------------------------------------------------------
# 1. P07: two coaxial tubes sharing bore_d coalesce into one expected hole
# ---------------------------------------------------------------------------

# Same notation the MegaSeek m3-v2 P07 spec produced: F1 tube (body Ø30,
# height total_length=40) + F2 tube (flange Ø45, height flange_thickness=6),
# both inner_diameter = bore_d = 18.
P07_TWO_TUBE_SPEC = _spec(
    "bushing",
    "带法兰轴套（双 tube 建模：管身 + 法兰，共享 bore_d）",
    [
        _p("body_d", 30, 5, 300, "管身外径"),
        _p("flange_d", 45, 5, 400, "法兰外径"),
        _p("flange_thickness", 6, 1, 100, "法兰厚度"),
        _p("total_length", 40, 2, 300, "从底面算总长（含法兰）"),
        _p("bore_d", 18, 1, 200, "中心通孔直径"),
    ],
    [
        {
            "id": "F1",
            "type": "tube",
            "params": {
                "outer_diameter": {"param": "body_d"},
                "inner_diameter": {"param": "bore_d"},
                "height": {"param": "total_length"},
            },
        },
        {
            "id": "F2",
            "type": "tube",
            "params": {
                "outer_diameter": {"param": "flange_d"},
                "inner_diameter": {"param": "bore_d"},
                "height": {"param": "flange_thickness"},
            },
        },
    ],
)


def test_p07_two_coaxial_tubes_shared_bore_merge_to_one_expected_hole():
    spec = copy.deepcopy(P07_TWO_TUBE_SPEC)
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 1, holes
    h = holes[0]
    assert h["label"] == "F1:bore"
    assert h["diameter"] == pytest.approx(18.0)
    assert h["axis"] == "z"
    assert h["u"] == pytest.approx(0.0) and h["v"] == pytest.approx(0.0)
    assert h["origin"] == "center"


def test_p07_reference_fixture_single_tube_plus_flange_cylinder_stays_one():
    # tests/parts/P07.json: F1 tube + F2 solid cylinder -> one bore either way
    holes = expected_holes(load_spec("P07"))
    assert len(holes) == 1
    assert holes[0]["label"] == "F1:bore" and holes[0]["diameter"] == pytest.approx(18.0)


# ---------------------------------------------------------------------------
# 2. Counterexample 1: same axis line + same diameter but clear axial gap
# ---------------------------------------------------------------------------


def test_counterexample_axial_gap_keeps_two_expected_holes():
    # stacked coaxial segments: tube 10 / solid cylinder 20 / tube 10
    # bore intervals [0, 10] and [30, 40] -> gap 20 mm -> two independent holes
    spec = _spec(
        "bushing",
        "两段同径同轴 tube 中间隔着实心段（钻孔不连续）",
        [
            _p("ring_h", 10, 1, 100, "两端管段高"),
            _p("mid_h", 20, 1, 100, "中间实心段高"),
            _p("outer_d", 20, 2, 200, "外径"),
            _p("bore_d", 10, 1, 100, "孔径"),
        ],
        [
            {
                "id": "F1",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "outer_d"},
                    "inner_diameter": {"param": "bore_d"},
                    "height": {"param": "ring_h"},
                },
            },
            {
                "id": "F2",
                "type": "cylinder",
                "params": {"diameter": {"param": "outer_d"}, "height": {"param": "mid_h"}},
            },
            {
                "id": "F3",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "outer_d"},
                    "inner_diameter": {"param": "bore_d"},
                    "height": {"param": "ring_h"},
                },
            },
        ],
    )
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 2, holes
    assert [h["label"] for h in holes] == ["F1:bore", "F3:bore"]
    assert all(h["diameter"] == pytest.approx(10.0) for h in holes)


def test_gap_within_tolerance_merges_but_larger_gap_does_not():
    # same geometry as above but with a tiny separator: gap 0.02 <= 0.05 merges
    small_gap = _spec(
        "bushing",
        "间隙在容差内的同轴 tube",
        [
            _p("ring_h", 10, 1, 100, "管段高"),
            _p("gap_h", COAXIAL_HOLE_MERGE_TOL_MM * 0.4, 0.001, 100, "中间薄隔段高"),
            _p("outer_d", 20, 2, 200, "外径"),
            _p("bore_d", 10, 1, 100, "孔径"),
        ],
        [
            {
                "id": "F1",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "ring_h"}},
            },
            {
                "id": "F2",
                "type": "cylinder",
                "params": {"diameter": {"param": "outer_d"}, "height": {"param": "gap_h"}},
            },
            {
                "id": "F3",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "ring_h"}},
            },
        ],
    )
    assert len(expected_holes(small_gap)) == 1

    large_gap = copy.deepcopy(small_gap)
    for p in large_gap["parameters"]:
        if p["name"] == "gap_h":
            p["value"] = COAXIAL_HOLE_MERGE_TOL_MM * 4.0
    assert len(expected_holes(large_gap)) == 2


# ---------------------------------------------------------------------------
# 3. Counterexample 2: coaxial + overlapping but different diameters
# ---------------------------------------------------------------------------


def test_counterexample_coaxial_overlap_different_diameters_keeps_two():
    # envelope + details notation: F1 tube [0, 40] bore 12, F2 flange tube
    # [0, 6] bore 18 -> intervals overlap, axis identical, diameters differ.
    spec = _spec(
        "bushing",
        "同轴阶梯孔（孔径不同）",
        [
            _p("body_d", 30, 5, 300, "管身外径"),
            _p("flange_d", 45, 5, 400, "法兰外径"),
            _p("flange_thickness", 6, 1, 100, "法兰厚度"),
            _p("total_length", 40, 2, 300, "总长"),
            _p("small_bore_d", 12, 1, 200, "管身段孔径"),
            _p("large_bore_d", 18, 1, 200, "法兰段孔径"),
        ],
        [
            {
                "id": "F1",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "body_d"},
                    "inner_diameter": {"param": "small_bore_d"},
                    "height": {"param": "total_length"},
                },
            },
            {
                "id": "F2",
                "type": "tube",
                "params": {
                    "outer_diameter": {"param": "flange_d"},
                    "inner_diameter": {"param": "large_bore_d"},
                    "height": {"param": "flange_thickness"},
                },
            },
        ],
    )
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 2, holes
    assert sorted(round(h["diameter"], 4) for h in holes) == [12.0, 18.0]


def test_stacked_different_bore_diameters_also_keep_both():
    # regression for the old bug that used the first cyl/tube inner for every
    # tube: two stacked tubes with different inner_diameter must not merge.
    spec = _spec(
        "bushing",
        "堆叠两段 tube 不同内径",
        [
            _p("outer_d", 30, 2, 300, "外径"),
            _p("h1", 15, 1, 100, "第一段高"),
            _p("h2", 10, 1, 100, "第二段高"),
            _p("bore_a", 12, 1, 100, "第一段孔径"),
            _p("bore_b", 18, 1, 100, "第二段孔径"),
        ],
        [
            {
                "id": "F1",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_a"}, "height": {"param": "h1"}},
            },
            {
                "id": "F2",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_b"}, "height": {"param": "h2"}},
            },
        ],
    )
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 2
    assert sorted(round(h["diameter"], 4) for h in holes) == [12.0, 18.0]


# ---------------------------------------------------------------------------
# 4. Counterexample 3: parallel but distinct axis lines, same diameter/interval
# ---------------------------------------------------------------------------


def test_counterexample_parallel_distinct_axes_same_diameter_kept_separate():
    spec = _spec(
        "mounting_plate",
        "同径同轴方向但位置不同的双孔",
        [
            _p("plate_l", 60, 10, 500, "长"),
            _p("plate_w", 40, 10, 500, "宽"),
            _p("plate_h", 10, 1, 100, "厚"),
            _p("hole_d", 6, 1, 30, "孔径"),
        ],
        [
            {
                "id": "F1",
                "type": "box",
                "params": {"length": {"param": "plate_l"}, "width": {"param": "plate_w"}, "height": {"param": "plate_h"}},
            },
            {
                "id": "F2",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_d"}},
                "positions": {
                    "kind": "explicit_xy",
                    "points": [
                        {"x": {"literal": 10}, "y": {"literal": 10}},
                        {"x": {"literal": 40}, "y": {"literal": 10}},
                    ],
                },
            },
        ],
    )
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 2, holes
    assert {(round(h["u"], 3), round(h["v"], 3)) for h in holes} == {(10.0, 10.0), (40.0, 10.0)}


# ---------------------------------------------------------------------------
# 5. Positive edge: contiguous stacked same-diameter tubes merge
# ---------------------------------------------------------------------------


def test_stacked_contiguous_same_diameter_tubes_merge():
    spec = _spec(
        "bushing",
        "首尾相接同径同轴 tube",
        [
            _p("outer_d", 30, 2, 300, "外径"),
            _p("bore_d", 18, 1, 100, "内径"),
            _p("h1", 20, 1, 100, "第一段高"),
            _p("h2", 20, 1, 100, "第二段高"),
        ],
        [
            {
                "id": "F1",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "h1"}},
            },
            {
                "id": "F2",
                "type": "tube",
                "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "h2"}},
            },
        ],
    )
    _assert_valid(spec)
    holes = expected_holes(spec)
    assert len(holes) == 1
    assert holes[0]["diameter"] == pytest.approx(18.0)


# ---------------------------------------------------------------------------
# 6. End-to-end sandbox: P07 two-tube spec now passes C4
# ---------------------------------------------------------------------------

P07_SCRIPT = '''from build123d import *

PARAMS = {
    "body_d": 30.0,
    "flange_d": 45.0,
    "flange_thickness": 6.0,
    "total_length": 40.0,
    "bore_d": 18.0,
}


def build(params):
    D = params["body_d"]
    FD = params["flange_d"]
    FT = params["flange_thickness"]
    L = params["total_length"]
    B = params["bore_d"]

    with BuildPart() as bp:
        # flange at the bottom (z = 0 .. FT)
        Cylinder(FD / 2, FT, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # body from the flange top to total_length (z = FT .. L)
        with Locations((0, 0, FT)):
            Cylinder(D / 2, L - FT, align=(Align.CENTER, Align.CENTER, Align.MIN))
        # through bore across the whole part
        Cylinder(B / 2, L, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    return bp.part
'''


@pytest.fixture(scope="module")
def p07_two_tube_run(tmp_path_factory, sandbox_config):
    adir = tmp_path_factory.mktemp("p07-two-tube")
    return run_part(copy.deepcopy(P07_TWO_TUBE_SPEC), P07_SCRIPT, artifact_dir=adir, sandbox_config=sandbox_config)


def test_p07_two_tube_spec_real_sandbox_c4_passes(p07_two_tube_run):
    run = p07_two_tube_run
    assert run.build["ok"] is True, (run.build.get("error_code"), run.build.get("message"))
    assert run.passed is True, (run.gate_fail_ids(), [c for c in run.checks if c["status"] == "fail"])
    checks = {c["id"]: c for c in run.checks}
    assert checks["C4"]["status"] == "pass", checks["C4"]["message"]
    assert checks["C4"]["expected"]["count"] == 1
    assert checks["C4"]["actual"]["count"] == 1
    assert checks["C4"]["details"]["mismatches"] == []
    assert len(run.measurement["holes"]) == 1
    assert run.measurement["holes"][0]["diameter"] == pytest.approx(18.0, abs=0.01)
