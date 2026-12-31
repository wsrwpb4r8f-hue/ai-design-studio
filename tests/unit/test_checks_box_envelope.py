"""#131-1: box / box_array envelope tightening in ``ais.checks.assertions``.

Known Issues #28 (docs/PROGRESS.md) left two lenient heuristics in the box
branch of ``expected_bbox``:

  * multiple ``box`` features were assumed to share the min corner, so
    ``H = max(h_i)``. A stacked pair (base plate + block on top) was sized to
    ``max(h_i)``: a *squished* model (the old false positive) passed while the
    faithfully stacked model was wrongly rejected.
  * ``box_array`` was counted as one layer on top of the base and its planar
    footprint was **not** expanded by ``(count - 1) * pitch + width`` along
    ``positions.axis``. A model with a too-small pitch (fins squeezed inside
    the base plate) passed.

This module pins the tightened behaviour:

  1. ``box_array`` footprint/height is computed exactly from
     ``positions.axis`` / ``count`` / ``pitch_param`` / ``centered``.
  2. A stacked multi-``box`` spec without any offset field and without a
     ``total_*`` height parameter is read as axial stacking (``sum(height)``,
     same convention as coaxial cylinder/tube stacking in m3-v2). It is
     flagged as a conservative envelope assumption instead of silently taking
     ``max``.
  3. Multi-``box`` specs whose height references a ``total_*`` parameter keep
     the declared envelope (P02 L-bracket stays [80, 50, 60]).
  4. X/Y envelopes of multiple boxes are marked as a shared-min-corner
     assumption (PartSpec v1.0 has no box offset field), never as exact.
  5. All of the above is exercised end-to-end through the real build123d
     sandbox -> STEP/STL -> measurement -> C1-C5 pipeline.
"""

from __future__ import annotations

import copy

import pytest
from conftest import load_spec

from ais.checks.assertions import expected_bbox
from ais.pipeline import run_part


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _envelope(spec: dict) -> dict:
    """Import lazily so the pre-fix test run reports per-test failures."""
    from ais.checks.assertions import expected_bbox_envelope

    return expected_bbox_envelope(spec)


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


def _codes(env: dict) -> set[str]:
    return {a["code"] for a in env.get("assumptions", [])}


# ---------------------------------------------------------------------------
# 1. multi-box stacked along Z (not sharing the min corner)
# ---------------------------------------------------------------------------

STACKED_SPEC = _spec(
    "bracket",
    "底板 + 顶部凸台（沿 Z 堆叠的两块 box）",
    [
        _p("base_length", 60, 10, 500, "底板长 X"),
        _p("base_width", 40, 10, 500, "底板宽 Y"),
        _p("base_height", 10, 1, 200, "底板厚 Z"),
        _p("boss_length", 20, 5, 500, "凸台长 X"),
        _p("boss_width", 20, 5, 500, "凸台宽 Y"),
        _p("boss_height", 30, 1, 400, "凸台高 Z"),
    ],
    [
        {"id": "F1", "type": "box", "params": {"length": {"param": "base_length"}, "width": {"param": "base_width"}, "height": {"param": "base_height"}}},
        {"id": "F2", "type": "box", "params": {"length": {"param": "boss_length"}, "width": {"param": "boss_width"}, "height": {"param": "boss_height"}}},
    ],
)

# Faithful stack: base z 0..10, boss z 10..40 -> bbox [60, 40, 40].
STACKED_CORRECT = '''from build123d import *

PARAMS = {
    "base_length": 60.0,
    "base_width": 40.0,
    "base_height": 10.0,
    "boss_length": 20.0,
    "boss_width": 20.0,
    "boss_height": 30.0,
}


def build(params):
    L = params["base_length"]
    W = params["base_width"]
    T = params["base_height"]
    bl = params["boss_length"]
    bw = params["boss_width"]
    bh = params["boss_height"]
    am = (Align.MIN, Align.MIN, Align.MIN)
    with BuildPart() as bp:
        Box(L, W, T, align=am)
        with Locations((0, 0, T)):
            Box(bl, bw, bh, align=am)
    return bp.part
'''

# Old false positive: boss compressed into z 10..30 -> bbox [60, 40, 30],
# which the pre-fix max(H) heuristic accepted as "nominal".
STACKED_SQUISHED = '''from build123d import *

PARAMS = {
    "base_length": 60.0,
    "base_width": 40.0,
    "base_height": 10.0,
    "boss_length": 20.0,
    "boss_width": 20.0,
    "boss_height": 30.0,
}


def build(params):
    L = params["base_length"]
    W = params["base_width"]
    T = params["base_height"]
    bl = params["boss_length"]
    bw = params["boss_width"]
    am = (Align.MIN, Align.MIN, Align.MIN)
    with BuildPart() as bp:
        Box(L, W, T, align=am)
        with Locations((0, 0, T)):
            Box(bl, bw, 20.0, align=am)  # squished boss (spec says 30)
    return bp.part
'''


def test_expected_bbox_stacked_multi_box_sums_heights_with_conservative_marker():
    env = _envelope(STACKED_SPEC)
    # pre-fix: [60, 40, 30] (max height) -> squished model passed (false positive)
    assert env["bbox"] == [60.0, 40.0, 40.0]
    assert env["base"] == "box"
    assert env["exact"] is False
    codes = _codes(env)
    assert "MULTI_BOX_Z_STACKED" in codes
    stacked = [a for a in env["assumptions"] if a["code"] == "MULTI_BOX_Z_STACKED"][0]
    assert stacked["conservative"] is True
    assert stacked["axis"] == "Z"
    # X/Y differ between the two boxes -> shared-min-corner assumption marked
    assert "MULTI_BOX_SHARED_MIN_CORNER_X" in codes
    assert "MULTI_BOX_SHARED_MIN_CORNER_Y" in codes
    # public 2-tuple API stays compatible
    assert expected_bbox(STACKED_SPEC) == ([60.0, 40.0, 40.0], "box")


# ---------------------------------------------------------------------------
# 2. box_array count/pitch expansion beyond the base plate
# ---------------------------------------------------------------------------

ARRAY_SPEC = _spec(
    "heat_sink",
    "底板 60×60×5 + 6 片 60×2×20 鳍片（中心距 12，centered）",
    [
        _p("base_length", 60, 10, 500, "底板长 X"),
        _p("base_width", 60, 10, 500, "底板宽 Y"),
        _p("base_height", 5, 1, 100, "底板厚 Z"),
        _p("fin_length", 60, 5, 500, "单片鳍片长 X"),
        _p("fin_width", 2, 0.5, 50, "单片鳍片厚 Y"),
        _p("fin_height", 20, 1, 200, "鳍片高 Z"),
        _p("fin_pitch", 12, 4, 60, "相邻鳍片中心距"),
    ],
    [
        {"id": "F1", "type": "box", "params": {"length": {"param": "base_length"}, "width": {"param": "base_width"}, "height": {"param": "base_height"}}},
        {
            "id": "F2",
            "type": "box_array",
            "params": {"length": {"param": "fin_length"}, "width": {"param": "fin_width"}, "height": {"param": "fin_height"}},
            "positions": {"kind": "linear_array", "axis": "y", "count": 6, "pitch_param": "fin_pitch", "centered": True},
        },
    ],
)

# Faithful array: 6 fins at pitch 12 centered -> y span (6-1)*12+2 = 62 > 60.
ARRAY_CORRECT = '''from build123d import *

PARAMS = {
    "base_length": 60.0,
    "base_width": 60.0,
    "base_height": 5.0,
    "fin_length": 60.0,
    "fin_width": 2.0,
    "fin_height": 20.0,
    "fin_pitch": 12.0,
}


def build(params):
    BL = params["base_length"]
    BW = params["base_width"]
    BH = params["base_height"]
    FL = params["fin_length"]
    FW = params["fin_width"]
    FH = params["fin_height"]
    pitch = params["fin_pitch"]
    n = 6
    with BuildPart() as bp:
        Box(BL, BW, BH, align=(Align.CENTER, Align.CENTER, Align.MIN))
        for i in range(n):
            y = (i - (n - 1) / 2.0) * pitch
            with Locations((0, y, BH)):
                Box(FL, FW, FH, align=(Align.CENTER, Align.CENTER, Align.MIN))
    return bp.part
'''

# Old false positive: pitch squeezed to 11 -> span (6-1)*11+2 = 57, fits inside
# the 60 mm base -> bbox [60, 60, 25], which the pre-fix non-expanding
# heuristic accepted as "nominal".
ARRAY_SQUISHED = ARRAY_CORRECT.replace(
    "pitch = params[\"fin_pitch\"]", "pitch = params[\"fin_pitch\"] - 1.0  # 11 (squeezed)"
)


def test_expected_bbox_box_array_centered_expands_footprint_beyond_base():
    env = _envelope(ARRAY_SPEC)
    # pre-fix: [60, 60, 25] (footprint not expanded by count/pitch)
    assert env["bbox"] == [60.0, 62.0, 25.0]
    assert env["base"] == "box"
    assert env["exact"] is True  # count/pitch/centered are all in the PartSpec
    assert env["assumptions"] == []
    assert expected_bbox(ARRAY_SPEC) == ([60.0, 62.0, 25.0], "box")


def test_expected_bbox_box_array_centered_within_base_keeps_base_footprint():
    # P09 reference (5 fins @ 12: span 50 <= base 60) must stay [60, 60, 25]
    env = _envelope(load_spec("P09"))
    assert env["bbox"] == [60.0, 60.0, 25.0]
    assert env["exact"] is True
    assert expected_bbox(load_spec("P09")) == ([60.0, 60.0, 25.0], "box")


def test_expected_bbox_box_array_non_centered_and_z_axis_are_conservative():
    # non-centered array along X: first instance at origin, +X sequential
    spec = copy.deepcopy(ARRAY_SPEC)
    spec["features"][1]["params"] = {"length": {"literal": 10}, "width": {"literal": 30}, "height": {"literal": 20}}
    spec["features"][1]["positions"] = {"kind": "linear_array", "axis": "x", "count": 5, "pitch_param": "fin_pitch", "centered": False}
    spec["parameters"] = [p for p in spec["parameters"] if p["name"] in ("base_length", "base_width", "base_height", "fin_pitch")]
    for p in spec["parameters"]:
        if p["name"] == "base_length":
            p["value"] = 40
    env = _envelope(spec)
    # span_x = (5-1)*12 + 10 = 58 > base 40 -> X=58; Z = 5 + 20 = 25
    assert env["bbox"] == [58.0, 60.0, 25.0]
    assert env["exact"] is False
    assert "BOX_ARRAY_ORIGIN_ANCHORED" in _codes(env)

    # array along Z: boxes stacked upward from the base top
    spec_z = copy.deepcopy(spec)
    spec_z["features"][1]["params"] = {"length": {"literal": 10}, "width": {"literal": 10}, "height": {"literal": 5}}
    spec_z["features"][1]["positions"] = {"kind": "linear_array", "axis": "z", "count": 3, "pitch_param": "fin_pitch", "centered": False}
    env_z = _envelope(spec_z)
    # z span = (3-1)*12 + 5 = 29, stacked above base 5 -> Z = 34
    assert env_z["bbox"] == [40.0, 60.0, 34.0]
    assert "BOX_ARRAY_Z_STACKED" in _codes(env_z)
    assert env_z["exact"] is False


# ---------------------------------------------------------------------------
# 3. multi-box offset along X (no offset field in PartSpec v1.0)
# ---------------------------------------------------------------------------

X_OFFSET_SPEC = _spec(
    "bracket",
    "两块沿 X 错位的 box（不共用 min 角）",
    [
        _p("base_length", 40, 10, 500, "第一块长 X"),
        _p("base_width", 20, 5, 500, "第一块宽 Y"),
        _p("base_height", 10, 1, 200, "第一块高 Z"),
        _p("side_length", 20, 5, 500, "第二块长 X"),
        _p("side_width", 20, 5, 500, "第二块宽 Y"),
        _p("side_height", 10, 1, 200, "第二块高 Z"),
    ],
    [
        {"id": "F1", "type": "box", "params": {"length": {"param": "base_length"}, "width": {"param": "base_width"}, "height": {"param": "base_height"}}},
        {"id": "F2", "type": "box", "params": {"length": {"param": "side_length"}, "width": {"param": "side_width"}, "height": {"param": "side_height"}}},
    ],
)

X_OFFSET_REAL = '''from build123d import *

PARAMS = {
    "base_length": 40.0,
    "base_width": 20.0,
    "base_height": 10.0,
    "side_length": 20.0,
    "side_width": 20.0,
    "side_height": 10.0,
}


def build(params):
    L = params["base_length"]
    W = params["base_width"]
    T = params["base_height"]
    sl = params["side_length"]
    sw = params["side_width"]
    sh = params["side_height"]
    am = (Align.MIN, Align.MIN, Align.MIN)
    with BuildPart() as bp:
        Box(L, W, T, align=am)
        # side block continues from x = L to x = L + sl (does not share min corner)
        with Locations((L, 0, 0)):
            Box(sl, sw, sh, align=am)
    return bp.part
'''


def test_expected_bbox_multi_box_x_offset_is_not_silently_max():
    env = _envelope(X_OFFSET_SPEC)
    # pre-fix silently returned the shared-min-corner max [40, 20, 10]
    assert env["bbox"] != [40.0, 20.0, 10.0]
    assert env["bbox"] == [40.0, 20.0, 20.0]
    assert env["exact"] is False
    codes = _codes(env)
    assert "MULTI_BOX_Z_STACKED" in codes
    assert "MULTI_BOX_SHARED_MIN_CORNER_X" in codes
    stacked = [a for a in env["assumptions"] if a["code"] == "MULTI_BOX_Z_STACKED"][0]
    assert stacked["conservative"] is True


# ---------------------------------------------------------------------------
# 4. reference fixtures keep their exact envelopes
# ---------------------------------------------------------------------------


def test_reference_fixtures_p01_to_p10_expected_bbox_unchanged():
    expected = {
        "P01": ([100.0, 60.0, 8.0], "box"),
        "P02": ([80.0, 50.0, 60.0], "box"),
        "P03": ([120.0, 120.0, 12.0], "tube"),
        "P04": ([120.0, 80.0, 40.0], "box"),
        "P05": ([100.0, 20.0, 20.0], "cylinder"),
        "P06": ([80.0, 80.0, 10.0], "tube"),
        "P07": ([45.0, 45.0, 40.0], "tube"),
        "P08": ([80.0, 40.0, 20.0], "box"),
        "P09": ([60.0, 60.0, 25.0], "box"),
        "P10": ([100.0, 50.0, 10.0], "box"),
    }
    for pid, want in expected.items():
        assert expected_bbox(load_spec(pid)) == want, pid


def test_p02_declared_total_height_envelope_is_derivable_and_marked():
    env = _envelope(load_spec("P02"))
    assert env["bbox"] == [80.0, 50.0, 60.0]
    codes = _codes(env)
    # Z envelope comes from the declared total_height parameter (P02 F2)
    assert "BOX_DECLARED_TOTAL_HEIGHT" in codes
    # Y differs between base (50) and plate (8) -> shared-min-corner marker
    assert "MULTI_BOX_SHARED_MIN_CORNER_Y" in codes
    # X is identical (both 80) -> no X marker
    assert "MULTI_BOX_SHARED_MIN_CORNER_X" not in codes
    # no conservative stacked reading for the declared-envelope form
    assert "MULTI_BOX_Z_STACKED" not in codes
    assert env["exact"] is False  # still not exact: Y relies on the convention


# ---------------------------------------------------------------------------
# 5. end-to-end sandbox runs (real build123d -> STEP -> measure -> C1-C5)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def box_envelope_runs(tmp_path_factory, sandbox_config):
    runs = {}
    cases = (
        ("stacked_correct", STACKED_SPEC, STACKED_CORRECT),
        ("stacked_squished", STACKED_SPEC, STACKED_SQUISHED),
        ("array_correct", ARRAY_SPEC, ARRAY_CORRECT),
        ("array_squished", ARRAY_SPEC, ARRAY_SQUISHED),
        ("x_offset_real", X_OFFSET_SPEC, X_OFFSET_REAL),
    )
    for label, spec, script in cases:
        adir = tmp_path_factory.mktemp(f"box-envelope-{label}")
        runs[label] = run_part(spec, script, artifact_dir=adir, sandbox_config=sandbox_config)
    return runs


def _checks(run) -> dict[str, dict]:
    return {c["id"]: c for c in run.checks}


def test_stacked_multi_box_faithful_model_passes_with_conservative_marker(box_envelope_runs):
    run = box_envelope_runs["stacked_correct"]
    assert run.build["ok"] is True, (run.build.get("error_code"), run.build.get("message"))
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 40.0, 40.0]
    checks = _checks(run)
    # pre-fix: expected [60,40,30] -> this faithful model failed C2/C3
    assert run.passed is True, (run.gate_fail_ids(), checks["C2"]["message"], checks["C3"]["message"])
    assert checks["C2"]["expected"]["bbox"] == [60.0, 40.0, 40.0]
    for cid in ("C1", "C2", "C3", "C4"):
        assert checks[cid]["status"] == "pass", (cid, checks[cid]["message"])
    # honest marker travels with the check result
    c2 = checks["C2"]
    assert c2["details"]["envelope_exact"] is False
    codes = {a["code"] for a in c2["details"]["envelope_assumptions"]}
    assert "MULTI_BOX_Z_STACKED" in codes
    assert "ENVELOPE ASSUMPTION" in c2["message"]
    c3 = checks["C3"]
    assert c3["details"]["envelope_exact"] is False
    assert "ENVELOPE ASSUMPTION" in c3["message"]


def test_stacked_multi_box_squished_model_fails_c2_c3_no_longer_false_positive(box_envelope_runs):
    run = box_envelope_runs["stacked_squished"]
    assert run.build["ok"] is True
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 40.0, 30.0]
    checks = _checks(run)
    # pre-fix: expected [60,40,30] == measured -> this squished model PASSED
    assert run.passed is False
    assert checks["C1"]["status"] == "pass"
    assert checks["C2"]["status"] == "fail"
    assert checks["C3"]["status"] == "fail"
    assert checks["C2"]["expected"]["bbox"] == [60.0, 40.0, 40.0]
    assert "bbox mismatch" in checks["C2"]["message"]
    assert "bbox.Z" in checks["C3"]["message"] and "nominal 40.0" in checks["C3"]["message"]
    assert set(run.gate_fail_ids()) >= {"C2", "C3"}


def test_box_array_faithful_model_passes_and_expands_bbox(box_envelope_runs):
    run = box_envelope_runs["array_correct"]
    assert run.build["ok"] is True, (run.build.get("error_code"), run.build.get("message"))
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 62.0, 25.0]
    checks = _checks(run)
    # pre-fix: expected [60,60,25] -> this faithful model failed C2/C3
    assert run.passed is True, (run.gate_fail_ids(), checks["C2"]["message"], checks["C3"]["message"])
    assert checks["C2"]["expected"]["bbox"] == [60.0, 62.0, 25.0]
    assert checks["C2"]["details"]["envelope_exact"] is True
    assert checks["C2"]["details"]["envelope_assumptions"] == []


def test_box_array_squished_pitch_model_fails_c2_c3_no_longer_false_positive(box_envelope_runs):
    run = box_envelope_runs["array_squished"]
    assert run.build["ok"] is True
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 60.0, 25.0]
    checks = _checks(run)
    # pre-fix: expected [60,60,25] == measured -> squeezed fins PASSED
    assert run.passed is False
    assert checks["C2"]["status"] == "fail"
    assert checks["C3"]["status"] == "fail"
    assert checks["C2"]["expected"]["bbox"] == [60.0, 62.0, 25.0]
    assert "bbox mismatch" in checks["C2"]["message"]
    assert "bbox.Y" in checks["C3"]["message"] and "nominal 62.0" in checks["C3"]["message"]


def test_multi_box_x_offset_real_model_reports_conservative_envelope_not_silent(box_envelope_runs):
    run = box_envelope_runs["x_offset_real"]
    assert run.build["ok"] is True
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 20.0, 10.0]
    checks = _checks(run)
    # pre-fix expected was the silent max envelope [40, 20, 10]; the X-offset
    # reading is not derivable from PartSpec v1.0, so the envelope is the
    # conservative stacked one and the check must fail with honest markers.
    assert run.passed is False
    c2 = checks["C2"]
    assert c2["status"] == "fail"
    assert c2["expected"]["bbox"] == [40.0, 20.0, 20.0]
    assert c2["details"]["envelope_exact"] is False
    codes = {a["code"] for a in c2["details"]["envelope_assumptions"]}
    assert {"MULTI_BOX_Z_STACKED", "MULTI_BOX_SHARED_MIN_CORNER_X"} <= codes
    assert "ENVELOPE ASSUMPTION" in c2["message"]
    assert "X=60.0000 vs 40.0000" in c2["message"] and "Z=10.0000 vs 20.0000" in c2["message"]
    c3 = checks["C3"]
    assert c3["status"] == "fail"
    assert "bbox.X" in c3["message"] and "bbox.Z" in c3["message"]
    assert c3["details"]["envelope_exact"] is False
