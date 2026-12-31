"""m3-v2/m3-v3 prompt-rule alignment + P05 coaxial-cylinder expected_bbox regression.

Covers:
  1. Prompt version is ``m3-v3`` and PART_SPEC_RULES carries the three
     schema/semantic-aligned hard rules (constraints[].id regex, axis branch
     whitelist, cylinder-base center hole / polar array) with positive and
     negative examples; BUILD123D_CHEATSHEET documents the verified
     Mode.SUBTRACT / Cylinder alignment semantics and hole templates.
  2. Positive examples pass structural + semantic validation; negative examples
     are rejected (schema pattern / oneOf / semantic UNRESOLVED_VALUE).
  3. expected_bbox: coaxial stacked cylinders sum their heights (stepped shaft
     20 + 60 + 20 = 100 mm) instead of taking max(H);
     declared-envelope specs (P05/P07 reference fixtures with total_length)
     keep their envelope.
  4. End-to-end P05 regression through the sandbox: the real 100 mm stepped
     shaft PASSES C1-C5; the old 60 mm false-positive shape FAILS (C2/C3).
"""

from __future__ import annotations

import copy

import pytest
from conftest import load_spec

from ais.checks.assertions import expected_bbox
from ais.llm.prompts import CLARIFY_AND_SPEC_PROMPT, PART_SPEC_RULES, PROMPT_VERSION
from ais.pipeline import run_part
from ais.spec import validate_spec

# ---------------------------------------------------------------------------
# 1. m3-v2 prompt rules
# ---------------------------------------------------------------------------


def test_prompt_version_is_m3_v2_and_embedded_in_rules():
    assert PROMPT_VERSION == "m3-v3"
    assert "m3-v3" in PART_SPEC_RULES
    assert "m3-v3" in CLARIFY_AND_SPEC_PROMPT


def test_build123d_cheatsheet_documents_subtract_semantics_and_safe_templates():
    from ais.llm.prompts import BUILD123D_CHEATSHEET

    for token in (
        "Nothing to subtract from",
        "静默忽略",
        "extrude(amount=T + 2, mode=Mode.SUBTRACT)",
        "Cylinder(d / 2, T + 2, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)",
        "默认三轴居中",
        "只切一半",
        "BuildPart(clean=False)",
        "TypeError",
        "仅当 Rectangle 是完整板面且圆完全落在其内部时才可用",
    ):
        assert token in BUILD123D_CHEATSHEET, token


def test_build123d_cheatsheet_hole_templates_and_centered_cylinder_pitfall():
    """The m3-v3 cheatsheet templates really cut through a z∈[0,T] plate in build123d 0.15.0."""
    import math

    from build123d import Align, Box, BuildPart, BuildSketch, Circle, Cylinder, Locations, Mode, extrude

    L, W, T, d, x, y = 40.0, 20.0, 5.0, 4.0, 8.0, 0.0
    full = L * W * T
    hole = math.pi * (d / 2) ** 2 * T

    # template ①: hole outline as an independent ADD sketch face, then extrude SUBTRACT
    with BuildPart() as bp1:
        Box(L, W, T, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with BuildSketch():
            with Locations((x, y)):
                Circle(d / 2, mode=Mode.ADD)
        extrude(amount=T + 2, mode=Mode.SUBTRACT)
    assert abs(bp1.part.volume - (full - hole)) < 1e-6

    # template ②: direct 3D cylinder SUBTRACT with Align.MIN + height T + 2
    with BuildPart() as bp2:
        Box(L, W, T, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with Locations((x, y, 0)):
            Cylinder(d / 2, T + 2, align=(Align.CENTER, Align.CENTER, Align.MIN), mode=Mode.SUBTRACT)
    assert abs(bp2.part.volume - (full - hole)) < 1e-6

    # documented pitfall: default-centered Cylinder(d/2, T) at z=0 only cuts half the hole
    with BuildPart() as bp3:
        Box(L, W, T, align=(Align.CENTER, Align.CENTER, Align.MIN))
        with Locations((x, y, 0)):
            Cylinder(d / 2, T, mode=Mode.SUBTRACT)
    assert abs((full - bp3.part.volume) - hole / 2) < 1e-6


def test_part_spec_rules_contain_three_hard_rules_with_examples():
    for token in ("R1.", "R2.", "R3.", "正例 ✅", "反例 ❌"):
        assert token in PART_SPEC_RULES, token
    # R1: constraints[].id regex + positive / negative examples
    assert "^[a-z][a-z0-9_]{0,31}$" in PART_SPEC_RULES
    assert "min_wall_main" in PART_SPEC_RULES
    assert '"id": "C1"' in PART_SPEC_RULES and '"id": "C2"' in PART_SPEC_RULES
    # R2: axis whitelist (allowed 5 branches, forbidden 3 branches)
    for allowed in ("cylinder", "tube", "through_hole", "counterbored_hole", "through_slot"):
        assert allowed in PART_SPEC_RULES
    for forbidden in ("box", "corner_fillet", "box_array"):
        assert forbidden in PART_SPEC_RULES
    assert "oneOf matched 0" in PART_SPEC_RULES
    assert "positions.axis" in PART_SPEC_RULES
    # R3: cylinder-base center hole + polar array rule
    assert "explicit_xy positions require a box base feature" in PART_SPEC_RULES
    assert "inner_diameter" in PART_SPEC_RULES
    assert "polar_array" in PART_SPEC_RULES
    assert "UNRESOLVED_VALUE" in PART_SPEC_RULES


def _assert_valid(spec: dict) -> None:
    structural, sem = validate_spec(spec)
    assert structural == [], structural
    assert sem.ok, [str(e) for e in sem.errors]


def _assert_invalid(spec: dict) -> None:
    structural, sem = validate_spec(spec)
    assert structural or not sem.ok, "expected spec to be rejected but it validated"


def test_r1_constraint_id_positive_passes_negative_rejected():
    # positive: lowercase snake_case constraint id (R1 正例 min_wall_main)
    spec = load_spec("P01")
    spec["constraints"][0]["id"] = "min_wall_main"
    for a in spec["assumptions"]:
        a["affects"] = ["min_wall_main" if r == "min_wall" else r for r in a["affects"]]
    _assert_valid(spec)

    # negative: C1 / C2 (uppercase) -> schema pattern rejection
    for bad_id in ("C1", "C2"):
        bad = copy.deepcopy(spec)
        bad["constraints"][0]["id"] = bad_id
        for a in bad["assumptions"]:
            a["affects"] = [bad_id if r == "min_wall_main" else r for r in a["affects"]]
        structural, sem = validate_spec(bad)
        assert structural, f"constraint id {bad_id!r} should fail schema pattern"
        assert any("pattern" in m and "^[a-z][a-z0-9_]{0,31}$" in m for m in structural), structural
    _assert_invalid(bad)


def test_r2_axis_allowed_only_on_whitelisted_feature_branches():
    # positive: cylinder with axis=x (P05) and through_hole with axis=y (P02) are valid
    _assert_valid(load_spec("P05"))
    _assert_valid(load_spec("P02"))  # through_hole features carry axis="y"
    # positive: box_array with positions.axis (not feature-level axis) is valid
    _assert_valid(load_spec("P09"))

    # negative: box with extra top-level axis -> oneOf matched 0
    bad_box = load_spec("P01")
    bad_box["features"][0]["axis"] = "z"
    structural, _ = validate_spec(bad_box)
    assert any("oneOf" in m for m in structural), structural

    # negative: box_array with extra top-level axis -> oneOf matched 0
    bad_arr = load_spec("P09")
    bad_arr["features"][1]["axis"] = "z"
    structural, _ = validate_spec(bad_arr)
    assert any("oneOf" in m for m in structural), structural

    # negative: corner_fillet with axis -> oneOf matched 0
    bad_fillet = load_spec("P01")
    bad_fillet["features"][2]["axis"] = "z"
    structural, _ = validate_spec(bad_fillet)
    assert any("oneOf" in m for m in structural), structural


def test_r3_cylinder_base_center_hole_and_polar_array():
    # positive: tube base (inner_diameter = center bore) + polar_array bolt circle
    _assert_valid(load_spec("P03"))
    _assert_valid(load_spec("P06"))

    # negative: center hole written as through_hole + explicit_xy on a cylinder base
    bad = load_spec("P03")
    bad["features"][0] = {
        "id": "F1",
        "type": "cylinder",
        "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}},
    }
    bad["features"].insert(
        1,
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": "bore_d"}},
            "positions": {"kind": "explicit_xy", "points": [{"x": {"literal": 0}, "y": {"literal": 0}}]},
        },
    )
    structural, sem = validate_spec(bad)
    assert structural == [], structural
    assert any(
        e.code == "UNRESOLVED_VALUE" and "explicit_xy positions require a box base feature" in e.message
        for e in sem.errors
    ), [str(e) for e in sem.errors]

    # negative: corners positions on a cylinder base
    bad2 = load_spec("P03")
    bad2["features"][0] = {
        "id": "F1",
        "type": "cylinder",
        "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}},
    }
    bad2["features"][1]["positions"] = {"kind": "corners", "inset_param": "bolt_pcd"}
    structural2, sem2 = validate_spec(bad2)
    assert structural2 == [], structural2
    assert any(
        e.code == "UNRESOLVED_VALUE" and "corners positions require a box base feature" in e.message
        for e in sem2.errors
    ), [str(e) for e in sem2.errors]


# ---------------------------------------------------------------------------
# 2. expected_bbox: coaxial cylinders stack (sum) vs declared envelope
# ---------------------------------------------------------------------------


def test_expected_bbox_stacked_coaxial_cylinders_sum_heights():
    spec = load_spec("P05")
    # three coaxial cylinders stacked end-to-end along Z: 20 + 60 + 20 = 100
    spec["features"] = [
        {"id": "F1", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "end_d"}, "height": {"literal": 20}}},
        {"id": "F2", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "middle_d"}, "height": {"literal": 60}}},
        {"id": "F3", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "end_d"}, "height": {"literal": 20}}},
    ]
    spec["parameters"] = [p for p in spec["parameters"] if p["name"] in ("middle_d", "end_d")]
    structural, sem = validate_spec(spec)
    assert structural == [] and sem.ok, [str(e) for e in sem.errors]
    assert expected_bbox(spec) == ([20.0, 20.0, 100.0], "cylinder")

    # same stack along X -> [100, 20, 20]
    spec_x = copy.deepcopy(spec)
    for f in spec_x["features"]:
        f["axis"] = "x"
    assert expected_bbox(spec_x) == ([100.0, 20.0, 20.0], "cylinder")

    # two segments 30 + 30 -> 60 (not max 30)
    two = copy.deepcopy(spec)
    two["features"] = [
        {"id": "F1", "type": "cylinder", "params": {"diameter": {"param": "middle_d"}, "height": {"literal": 30}}},
        {"id": "F2", "type": "cylinder", "params": {"diameter": {"param": "end_d"}, "height": {"literal": 30}}},
    ]
    assert expected_bbox(two) == ([20.0, 20.0, 60.0], "cylinder")


def test_expected_bbox_reference_fixtures_keep_declared_envelope():
    # P05 reference: F1 height references total_length=100 (envelope) + F2 detail 20
    assert expected_bbox(load_spec("P05")) == ([100.0, 20.0, 20.0], "cylinder")
    # P07 reference: tube height references total_length=40 (incl. flange) + flange 6
    assert expected_bbox(load_spec("P07")) == ([45.0, 45.0, 40.0], "tube")
    # single cylinder / tube unchanged
    assert expected_bbox(load_spec("P03")) == ([120.0, 120.0, 12.0], "tube")
    assert expected_bbox(load_spec("P06")) == ([80.0, 80.0, 10.0], "tube")


# ---------------------------------------------------------------------------
# 3. End-to-end P05 regression (real sandbox build)
# ---------------------------------------------------------------------------

# MegaSeek self-generated P05-style PartSpec: 3 coaxial cylinders 20 / 60 / 20
# along Z (total_length=100 is NOT referenced as a height, so the spec is read
# as stacked segments -> axial envelope 100).
STACKED_SPEC = {
    "schema_version": "1.0",
    "part_type": "shaft",
    "title": "阶梯轴（三段同轴）",
    "summary": "总长 100 mm：中段 Ø20×60，两端各 Ø12×20，同轴沿 Z 首尾堆叠",
    "parameters": [
        {"name": "total_length", "value": 100, "unit": "mm", "min": 10, "max": 500, "description": "阶梯轴总长", "source": "user", "confirmed": True, "criticality": "critical"},
        {"name": "middle_diameter", "value": 20, "unit": "mm", "min": 2, "max": 200, "description": "中段直径", "source": "user", "confirmed": True, "criticality": "critical"},
        {"name": "middle_length", "value": 60, "unit": "mm", "min": 2, "max": 400, "description": "中段长度", "source": "user", "confirmed": True, "criticality": "critical"},
        {"name": "end_diameter", "value": 12, "unit": "mm", "min": 1, "max": 150, "description": "两端直径", "source": "user", "confirmed": True, "criticality": "critical"},
        {"name": "end_length", "value": 20, "unit": "mm", "min": 1, "max": 150, "description": "每端长度", "source": "user", "confirmed": True, "criticality": "critical"},
    ],
    "constraints": [],
    "features": [
        {"id": "F1", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "end_diameter"}, "height": {"param": "end_length"}}},
        {"id": "F2", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "middle_diameter"}, "height": {"param": "middle_length"}}},
        {"id": "F3", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "end_diameter"}, "height": {"param": "end_length"}}},
    ],
    "assumptions": [
        {"id": "A1", "text": "三段同轴首尾堆叠，总长 = 20 + 60 + 20 = 100 mm", "source": "ai_default", "affects": ["F1", "F2", "F3"]},
    ],
    "open_questions": [],
}

# Real 100 mm stepped shaft: end 0..20, middle 20..80, end 80..100.
SCRIPT_100 = '''from build123d import *

PARAMS = {
    "total_length": 100.0,
    "middle_diameter": 20.0,
    "middle_length": 60.0,
    "end_diameter": 12.0,
    "end_length": 20.0,
}


def build(params):
    md = params["middle_diameter"]
    ml = params["middle_length"]
    ed = params["end_diameter"]
    el = params["end_length"]
    L = params["total_length"]
    align_min = (Align.CENTER, Align.CENTER, Align.MIN)
    with BuildPart() as bp:
        with Locations((0, 0, 0)):
            Cylinder(ed / 2, el, align=align_min)
        with Locations((0, 0, el)):
            Cylinder(md / 2, ml, align=align_min)
        with Locations((0, 0, L - el)):
            Cylinder(ed / 2, el, align=align_min)
    return bp.part
'''

# Old false-positive shape (MegaSeek v3): the two Ø12 ends are squeezed inside a
# 60 mm envelope -> measured bbox [20, 20, 60] instead of the nominal 100 mm.
SCRIPT_60 = '''from build123d import *

PARAMS = {
    "total_length": 100.0,
    "middle_diameter": 20.0,
    "middle_length": 60.0,
    "end_diameter": 12.0,
    "end_length": 20.0,
}


def build(params):
    md = params["middle_diameter"]
    ml = params["middle_length"]
    ed = params["end_diameter"]
    el = params["end_length"]
    middle_height = ml - 2.0 * el
    align_min = (Align.CENTER, Align.CENTER, Align.MIN)
    with BuildPart() as bp:
        with Locations((0, 0, 0)):
            Cylinder(ed / 2, el, align=align_min)
        with Locations((0, 0, el)):
            Cylinder(md / 2, middle_height, align=align_min)
        with Locations((0, 0, el + middle_height)):
            Cylinder(ed / 2, el, align=align_min)
    return bp.part
'''


@pytest.fixture(scope="module")
def p05_stacked_runs(tmp_path_factory, sandbox_config):
    out = {}
    for label, script in (("100", SCRIPT_100), ("60", SCRIPT_60)):
        adir = tmp_path_factory.mktemp(f"p05-stacked-{label}")
        out[label] = run_part(STACKED_SPEC, script, artifact_dir=adir, sandbox_config=sandbox_config)
    return out


def test_p05_stacked_100mm_passes_all_hard_gates(p05_stacked_runs):
    run = p05_stacked_runs["100"]
    assert run.passed is True, (run.gate_fail_ids(), run.build.get("error_code"), run.build.get("message"))
    assert run.build["ok"] is True
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [20.0, 20.0, 100.0]
    checks = {c["id"]: c for c in run.checks}
    for cid in ("C1", "C2", "C3", "C4"):
        assert checks[cid]["status"] == "pass", (cid, checks[cid]["message"])
    assert checks["C5"]["status"] == "not_applicable"
    assert checks["C2"]["expected"]["bbox"] == [20.0, 20.0, 100.0]


def test_p05_stacked_60mm_old_false_positive_fails_c2_c3(p05_stacked_runs):
    run = p05_stacked_runs["60"]
    assert run.passed is False
    assert run.build["ok"] is True  # geometry builds fine; the gate rejects the 60 mm bbox
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [20.0, 20.0, 60.0]
    checks = {c["id"]: c for c in run.checks}
    assert checks["C1"]["status"] == "pass"
    assert checks["C2"]["status"] == "fail"
    assert checks["C3"]["status"] == "fail"
    assert checks["C2"]["expected"]["bbox"] == [20.0, 20.0, 100.0]
    assert "bbox mismatch" in checks["C2"]["message"]
    assert "bbox.Z" in checks["C3"]["message"] and "nominal 100.0" in checks["C3"]["message"]
    assert set(run.gate_fail_ids()) >= {"C2", "C3"}
