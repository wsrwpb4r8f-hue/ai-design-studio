"""Unit tests for the generic CAD L3 mapper ``ais/pipeline/drawing_to_spec.py``.

⚠️ Declaration: the prediction records embedded below are **hand-written mock
data** mirroring the public drawing fixtures (same parameter names / dimension
kinds / counts); no LLM/VLM is called, no network is touched, nothing reads
``/workspace/.private/`` or ``ground_truth_dims.json``.

Covered:
  * falsification: renaming every ``image_id`` + shuffling ``dimensions`` and
    ``parameters`` order produces identical geometry_family, ready, features,
    derived_items and open_questions;
  * no magic-number matching: same semantics at a different scale stays
    ready=true with scaled derived coordinates;
  * positive families (plate / flange / disk / shaft / bushing /
    counterbore_plate): ready=true, strict v1 downgrade passes the untouched
    ``validate_spec``, every derived coordinate/offset/remainder is flagged
    ``derived: true`` with a non-empty ``derivation`` formula;
  * negative/honesty: L-bracket, enclosure, bridge block and the ambiguous
    heat-sink prediction stay ready=false with actionable open_questions and
    never produce a v1 spec;
  * a fully specified heat sink (explicit fin_count + fin_length + fin_pitch +
    centered declaration) does become ready=true;
  * m3-v4 prompt lock verifies ``ok: true`` and the frozen m3-v2 lock snapshot
    is preserved byte-for-byte;
  * generated L3 build scripts pass the L0 static check for every ready family.
"""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import random
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.prompt_lock import (  # noqa: E402
    DEFAULT_LOCK_PATH,
    HISTORICAL_M3_V2_LOCK_PATH,
    verify_prompt_lock,
)
from ais.pipeline.drawing_to_spec import (  # noqa: E402
    SUPPORTED_FAMILIES,
    downgrade_enriched_v2_to_v1,
    map_dimensions_and_parameters,
    map_prediction_record,
)
from ais.sandbox import static_check_script  # noqa: E402
from ais.spec import validate_spec  # noqa: E402

HISTORICAL_M3_V2_LOCK_SHA256 = "8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b"
REAL_PREDICTIONS = Path(
    "/workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json"
)


# ---------------------------------------------------------------------------
# Synthetic fixture records (mirroring the 10 public drawing predictions)
# ---------------------------------------------------------------------------
def _rec(image_id: str, params: dict[str, float], dims: list[tuple[str, float, str, int]]) -> dict:
    spec_params = [
        {
            "name": name,
            "value": value,
            "value_mm": value,
            "unit": "mm",
            "source": "image_estimate",
            "confirmed": False,
            "confidence": 0.99,
            "evidence_ref": "ev_01",
        }
        for name, value in params.items()
    ]
    claimed = [
        {"label": label, "value_mm": value, "unit": "mm", "kind": kind, "count": count}
        for label, value, kind, count in dims
    ]
    evidence = [
        {"id": "ev_01", "image_id": image_id, "kind": "dimension_text", "text": dims[0][0] if dims else "dim"},
    ]
    return {
        "image_id": image_id,
        "parse_ok": True,
        "spec": {
            "schema_version": "2.0",
            "input_mode": "image",
            "evidence": evidence,
            "parameters": spec_params,
            "features": [],
            "open_questions": [],
            "notes": [],
        },
        "claimed_dims": claimed,
    }


def _build_fixture_records() -> dict[str, dict]:
    return {
        "pub-dwg-01": _rec(
            "pub-dwg-01",
            {"length": 100, "width": 60, "hole_offset": 10, "hole_diameter": 6, "corner_radius": 5, "thickness": 8},
            [
                ("100", 100, "length", 1),
                ("60", 60, "length", 1),
                ("10", 10, "length", 1),
                ("4xØ6", 6, "diameter", 4),
                ("R5", 5, "radius", 1),
                ("8", 8, "thickness", 1),
            ],
        ),
        "pub-dwg-02": _rec(
            "pub-dwg-02",
            {"overall_length": 80, "overall_width": 50, "hole_diameter": 5, "thickness": 8},
            [
                ("80", 80, "length", 1),
                ("50", 50, "length", 1),
                ("4xØ5", 5, "diameter", 4),
                ("25", 25, "length", 1),
                ("20", 20, "length", 1),
                ("60", 60, "length", 1),
                ("8", 8, "thickness", 1),
                ("8", 8, "thickness", 1),
                ("35", 35, "length", 1),
                ("60", 60, "length", 1),
            ],
        ),
        "pub-dwg-03": _rec(
            "pub-dwg-03",
            {
                "outer_diameter": 120,
                "inner_diameter": 40,
                "bolt_hole_diameter": 10,
                "bolt_hole_count": 6,
                "pitch_circle_diameter": 90,
                "thickness": 12,
            },
            [
                ("Ø120", 120, "diameter", 1),
                ("6×Ø10", 10, "diameter", 6),
                ("Ø40", 40, "diameter", 1),
                ("PCD Ø90", 90, "diameter", 1),
                ("12", 12, "thickness", 1),
            ],
        ),
        "pub-dwg-04": _rec(
            "pub-dwg-04",
            {"length": 120, "width": 80, "hole_diameter": 4, "hole_offset": 10, "wall_thickness": 3, "height": 40},
            [
                ("120", 120, "length", 1),
                ("80", 80, "length", 1),
                ("4xØ4", 4, "diameter", 4),
                ("10", 10, "length", 1),
                ("3", 3, "thickness", 1),
                ("40", 40, "length", 1),
            ],
        ),
        "pub-dwg-05": _rec(
            "pub-dwg-05",
            {
                "left_step_length": 20,
                "center_step_length": 60,
                "total_length": 100,
                "center_diameter": 20,
                "end_diameters": 12,
            },
            [
                ("20", 20, "length", 1),
                ("60", 60, "length", 1),
                ("100", 100, "length", 1),
                ("Ø20", 20, "diameter", 1),
                ("2×Ø12", 12, "diameter", 2),
            ],
        ),
        "pub-dwg-06": _rec(
            "pub-dwg-06",
            {
                "outer_diameter": 80,
                "pitch_circle_diameter": 60,
                "hole_diameter": 8,
                "center_hole_diameter": 20,
                "thickness": 10,
            },
            [
                ("Ø80", 80, "diameter", 1),
                ("PCD Ø60", 60, "diameter", 1),
                ("4×Ø8", 8, "diameter", 4),
                ("Ø20", 20, "diameter", 1),
                ("10", 10, "thickness", 1),
            ],
        ),
        "pub-dwg-07": _rec(
            "pub-dwg-07",
            {
                "outer_diameter_top": 30,
                "inner_diameter": 18,
                "total_height": 40,
                "flange_thickness": 6,
                "flange_diameter": 45,
            },
            [
                ("Ø30", 30, "diameter", 1),
                ("Ø18", 18, "diameter", 1),
                ("40", 40, "length", 1),
                ("6", 6, "length", 1),
                ("Ø45", 45, "diameter", 1),
            ],
        ),
        "pub-dwg-08": _rec(
            "pub-dwg-08",
            {"length": 80, "width": 40, "height": 20, "hole_diameter": 6, "cutout_size": 20},
            [
                ("80", 80, "length", 1),
                ("4xØ6", 6, "diameter", 4),
                ("40", 40, "length", 1),
                ("20", 20, "length", 1),
                ("20", 20, "length", 1),
                ("30", 30, "length", 1),
                ("10", 10, "length", 1),
                ("10", 10, "length", 1),
                ("70", 70, "length", 1),
                ("20", 20, "length", 1),
            ],
        ),
        "pub-dwg-09": _rec(
            "pub-dwg-09",
            {
                "width": 60,
                "length": 60,
                "total_height": 20,
                "base_height": 5,
                "fin_spacing": 12,
                "fin_thickness": 2,
            },
            [
                ("60", 60, "length", 1),
                ("60", 60, "length", 1),
                ("5x2", 2, "other", 5),
                ("12", 12, "length", 1),
                ("20", 20, "length", 1),
                ("5", 5, "length", 1),
            ],
        ),
        "pub-dwg-10": _rec(
            "pub-dwg-10",
            {
                "length": 100,
                "width": 50,
                "thickness": 10,
                "hole_dia": 6.6,
                "counterbore_dia": 11,
                "counterbore_depth": 4,
            },
            [
                ("100", 100, "length", 1),
                ("50", 50, "length", 1),
                ("2×Ø6.6", 6.6, "diameter", 2),
                ("Ø11", 11, "diameter", 1),
                ("25", 25, "length", 1),
                ("25", 25, "length", 1),
                ("75", 75, "length", 1),
                ("4", 4, "depth", 1),
                ("10", 10, "thickness", 1),
            ],
        ),
    }


RECORDS = _build_fixture_records()
READY_IDS = ["pub-dwg-01", "pub-dwg-03", "pub-dwg-05", "pub-dwg-06", "pub-dwg-07", "pub-dwg-10"]
NOT_READY_CASES = [
    ("pub-dwg-02", "bracket", ["未绑定裸尺寸", "孔面归属", "厚度"]),
    ("pub-dwg-04", "enclosure", ["开口", "底板厚度", "孔"]),
    ("pub-dwg-08", "bridge_block", ["通槽", "未绑定裸尺寸", "坐标"]),
    ("pub-dwg-09", "heat_sink", ["fin_spacing", "pitch", "gap", "fin_count", "fin_length"]),
]
FAMILY_BY_ID = {
    "pub-dwg-01": "plate",
    "pub-dwg-02": "bracket",
    "pub-dwg-03": "flange",
    "pub-dwg-04": "enclosure",
    "pub-dwg-05": "shaft",
    "pub-dwg-06": "disk",
    "pub-dwg-07": "bushing",
    "pub-dwg-08": "bridge_block",
    "pub-dwg-09": "heat_sink",
    "pub-dwg-10": "counterbore_plate",
}


def _load_script_module():
    path = REPO_ROOT / "scripts" / "l3_drawing_e2e.py"
    assert path.is_file()
    spec = importlib.util.spec_from_file_location("l3_drawing_e2e_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Falsification: image_id rename + shuffled parameters/dimensions
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("image_id", sorted(RECORDS))
def test_falsification_rename_image_id_and_shuffle_order_is_invariant(image_id):
    base_rec = RECORDS[image_id]
    base = map_prediction_record(base_rec)
    rng = random.Random(20261231)
    for trial in range(6):
        mut = copy.deepcopy(base_rec)
        new_id = f"renamed-zzz-{99 - trial}"
        mut["image_id"] = new_id
        for ev in mut["spec"].get("evidence", []):
            ev["image_id"] = new_id
        rng.shuffle(mut["spec"]["parameters"])
        rng.shuffle(mut["claimed_dims"])
        res = map_prediction_record(mut)
        assert res.geometry_family == base.geometry_family
        assert res.ready == base.ready
        assert len(res.spec_v2["features"]) == len(base.spec_v2["features"])
        assert res.spec_v2["features"] == base.spec_v2["features"]
        assert res.derived_items == base.derived_items
        assert res.open_questions == base.open_questions
        # no image_id ever leaks into L3 decisions / features / questions
        blob = json.dumps([res.spec_v2["features"], res.open_questions, res.derived_items, res.geometry_family])
        assert "renamed-zzz" not in blob
        assert image_id not in blob


def test_falsification_pure_core_has_no_image_id_parameter():
    # Structural guarantee: the pure core only takes parameters/dimensions semantics.
    import inspect

    sig = inspect.signature(map_dimensions_and_parameters)
    assert "image_id" not in sig.parameters
    assert not any("image" in name or "file" in name for name in sig.parameters)
    # Same semantics -> same result even with different evidence image_ids
    rec_a = RECORDS["pub-dwg-01"]
    rec_b = copy.deepcopy(rec_a)
    rec_b["image_id"] = "whatever-other-name"
    for ev in rec_b["spec"]["evidence"]:
        ev["image_id"] = "whatever-other-name"
    ra, rb = map_prediction_record(rec_a), map_prediction_record(rec_b)
    assert ra.geometry_family == rb.geometry_family and ra.ready == rb.ready
    assert ra.spec_v2["features"] == rb.spec_v2["features"]
    assert ra.open_questions == rb.open_questions


# ---------------------------------------------------------------------------
# 2. No magic-number matching: scale invariance
# ---------------------------------------------------------------------------
def test_scale_invariance_plate_same_semantics_new_values():
    k = 1.5
    rec = _rec(
        "totally-different-id",
        {
            "length": 100 * k,
            "width": 60 * k,
            "hole_offset": 10 * k,
            "hole_diameter": 6 * k,
            "corner_radius": 5 * k,
            "thickness": 8 * k,
        },
        [
            ("150", 150, "length", 1),
            ("90", 90, "length", 1),
            ("15", 15, "length", 1),
            ("4xØ9", 9, "diameter", 4),
            ("R7.5", 7.5, "radius", 1),
            ("12", 12, "thickness", 1),
        ],
    )
    res = map_prediction_record(rec)
    assert res.geometry_family == "plate"
    assert res.ready is True
    d1 = res.derived_items[0]
    assert d1["value"] == [[15, 15], [135, 15], [15, 75], [135, 75]]


def test_scale_invariance_counterbore_plate_new_values():
    k = 2.0
    rec = _rec(
        "another-renamed-id",
        {
            "length": 100 * k,
            "width": 50 * k,
            "thickness": 10 * k,
            "hole_dia": 6.6 * k,
            "counterbore_dia": 11 * k,
            "counterbore_depth": 4 * k,
        },
        [
            ("200", 200, "length", 1),
            ("100", 100, "length", 1),
            ("2×Ø13.2", 13.2, "diameter", 2),
            ("Ø22", 22, "diameter", 1),
            ("50", 50, "length", 1),
            ("50", 50, "length", 1),
            ("150", 150, "length", 1),
            ("8", 8, "depth", 1),
            ("20", 20, "thickness", 1),
        ],
    )
    res = map_prediction_record(rec)
    assert res.geometry_family == "counterbore_plate"
    assert res.ready is True
    vals = {d["field"]: d["value"] for d in res.derived_items}
    assert vals["hole_x1_mm"] == 50
    assert vals["hole_x2_mm"] == 150
    assert vals["hole_y_mm"] == 50


# ---------------------------------------------------------------------------
# 3. Positive families: ready, strict v1 downgrade, derived provenance
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("image_id", READY_IDS)
def test_positive_ready_family_has_derived_provenance_and_valid_v1(image_id):
    res = map_prediction_record(RECORDS[image_id])
    family = FAMILY_BY_ID[image_id]
    assert family in SUPPORTED_FAMILIES
    assert res.geometry_family == family
    assert res.ready is True
    assert res.open_questions == []
    assert res.spec_v2["ready"] is True
    assert res.spec_v2["geometry_family"] == family
    assert res.spec_v2["open_questions"] == []

    # derived items: derived=True + non-empty derivation for every item
    assert len(res.derived_items) >= 1
    for d in res.derived_items:
        assert d["derived"] is True
        assert isinstance(d["derivation"], str) and d["derivation"].strip()
        assert d["value"] is not None

    # features: at least one feature flagged derived with non-empty derivation
    derived_feats = [f for f in res.spec_v2["features"] if f.get("derived") is True]
    assert derived_feats, f"{image_id}: expected a derived-flagged feature"
    for f in derived_feats:
        assert isinstance(f.get("derivation"), str) and f["derivation"].strip()

    # derived parameters carry derivation
    derived_params = [p for p in res.spec_v2["parameters"] if p.get("derived") is True]
    for p in derived_params:
        assert isinstance(p.get("derivation"), str) and p["derivation"].strip()

    # v1 downgrade exists, is strict v1.0, and passes the UNTOUCHED validate_spec
    v1 = res.spec_v1
    assert v1 is not None and v1["schema_version"] == "1.0"
    structural, sem = validate_spec(v1)
    assert structural == []
    assert sem.ok is True and sem.blocks_codegen is False
    # enrichment stripped from v1 features/params
    for f in v1["features"]:
        assert "derived" not in f and "derivation" not in f and "derived_coordinates" not in f
    for p in v1["parameters"]:
        assert "derived" not in p and "derivation" not in p and "confidence" not in p
    # downgrade is repeatable from enriched v2
    again = downgrade_enriched_v2_to_v1(res.spec_v2)
    assert again == v1


def test_plate_derived_corner_hole_coordinates_formula():
    res = map_prediction_record(RECORDS["pub-dwg-01"])
    d1 = res.derived_items[0]
    assert d1["derived"] is True
    assert d1["value"] == [[10, 10], [90, 10], [10, 50], [90, 50]]
    assert "length/2 - hole_offset" in d1["derivation"]
    assert "width/2 - hole_offset" in d1["derivation"]
    assert "100/2 - 10" in d1["derivation"] and "60/2 - 10" in d1["derivation"]


def test_flange_derived_angles_start_angle_and_radius():
    res = map_prediction_record(RECORDS["pub-dwg-03"])
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["bolt_hole_angles_deg"]["value"] == [0, 60, 120, 180, 240, 300]
    assert "360°/count" in fields["bolt_hole_angles_deg"]["derivation"]
    assert fields["bolt_circle_radius_mm"]["value"] == 45
    assert "pitch_circle_diameter / 2" in fields["bolt_circle_radius_mm"]["derivation"]
    start_param = next(p for p in res.spec_v2["parameters"] if p["name"] == "start_angle")
    assert start_param["derived"] is True and start_param["unit"] == "deg"
    assert start_param["derivation"].strip()
    # v1 polar_array references the derived deg parameter
    f2 = next(f for f in res.spec_v1["features"] if f["id"] == "F2")
    assert f2["positions"]["kind"] == "polar_array"
    assert f2["positions"]["count"] == 6
    assert f2["positions"]["pcd_param"] == "pitch_circle_diameter"
    assert f2["positions"]["start_angle_param"] == "start_angle"


def test_disk_derived_angles_use_dimension_count_multiplicity():
    res = map_prediction_record(RECORDS["pub-dwg-06"])
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["bolt_hole_angles_deg"]["value"] == [0, 90, 180, 270]
    assert fields["bolt_circle_radius_mm"]["value"] == 30
    f2 = next(f for f in res.spec_v1["features"] if f["id"] == "F2")
    assert f2["positions"]["count"] == 4  # from '4×Ø8' multiplicity


def test_shaft_derived_third_segment_remainder():
    res = map_prediction_record(RECORDS["pub-dwg-05"])
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["right_step_length_mm"]["value"] == 20
    assert "total_length - left_step_length - center_step_length" in fields["right_step_length_mm"]["derivation"]
    assert "100 - 20 - 60" in fields["right_step_length_mm"]["derivation"]
    assert fields["segment_spans_x_mm"]["value"] == [[0, 20], [20, 80], [80, 100]]
    rparam = next(p for p in res.spec_v2["parameters"] if p["name"] == "right_step_length")
    assert rparam["derived"] is True and rparam["value"] == 20
    assert "total_length - left_step_length - center_step_length" in rparam["derivation"]
    # v1 has three coaxial axis-x cylinders (left / centre / right) summing to total_length
    cyls = [f for f in res.spec_v1["features"] if f["type"] == "cylinder" and f.get("axis") == "x"]
    assert len(cyls) == 3
    pmap = {p["name"]: p["value"] for p in res.spec_v1["parameters"]}
    heights = [pmap[f["params"]["height"]["param"]] for f in cyls]
    assert heights == [20, 60, 20] and sum(heights) == 100


def test_shaft_without_left_step_length_is_not_ready():
    # Only total_length + center_step_length -> symmetric ends would be an assumption.
    rec = _rec(
        "shaft-no-left-step",
        {"total_length": 100, "center_step_length": 60, "center_diameter": 20, "end_diameters": 12},
        [
            ("60", 60, "length", 1),
            ("100", 100, "length", 1),
            ("Ø20", 20, "diameter", 1),
            ("2×Ø12", 12, "diameter", 2),
        ],
    )
    res = map_prediction_record(rec)
    assert res.geometry_family == "shaft"
    assert res.ready is False
    assert res.spec_v1 is None
    blob = " ".join(res.open_questions)
    assert "对称" in blob and "两端台阶长度均未标注" in blob


def test_bushing_derived_body_length_and_bore():
    res = map_prediction_record(RECORDS["pub-dwg-07"])
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["body_length_mm"]["value"] == 34
    assert "total_height - flange_thickness" in fields["body_length_mm"]["derivation"]
    assert "40 - 6" in fields["body_length_mm"]["derivation"]
    assert fields["bore_through_length_mm"]["value"] == 40
    bparam = next(p for p in res.spec_v2["parameters"] if p["name"] == "body_length")
    assert bparam["derived"] is True and bparam["value"] == 34


def test_counterbore_plate_derived_hole_coordinates():
    res = map_prediction_record(RECORDS["pub-dwg-10"])
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["hole_x1_mm"]["value"] == 25
    assert fields["hole_x2_mm"]["value"] == 75
    assert fields["hole_y_mm"]["value"] == 25
    assert "length/4" in fields["hole_x1_mm"]["derivation"]
    assert "3·length/4" in fields["hole_x2_mm"]["derivation"]
    assert "width/2" in fields["hole_y_mm"]["derivation"]
    assert fields["hole_centres_xy_mm"]["value"] == [[25, 25], [75, 25]]
    f2 = next(f for f in res.spec_v1["features"] if f["type"] == "counterbored_hole")
    assert f2["positions"]["kind"] == "explicit_xy"
    assert [pt["x"]["param"] for pt in f2["positions"]["points"]] == ["hole_x1", "hole_x2"]
    assert all(pt["y"]["param"] == "hole_y" for pt in f2["positions"]["points"])


# ---------------------------------------------------------------------------
# 4. Negative / honesty gate
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("image_id,family,hints", NOT_READY_CASES)
def test_ambiguous_inputs_stay_not_ready_with_actionable_questions(image_id, family, hints):
    res = map_prediction_record(RECORDS[image_id])
    assert res.geometry_family == family
    assert res.ready is False
    assert res.spec_v1 is None
    assert downgrade_enriched_v2_to_v1(res.spec_v2) is None
    assert res.spec_v2["ready"] is False
    assert res.spec_v2["open_questions"] == res.open_questions
    assert len(res.open_questions) >= 2
    assert all(isinstance(q, str) and q.strip() for q in res.open_questions)
    blob = " ".join(res.open_questions)
    for hint in hints:
        assert hint in blob, f"{image_id}: missing hint {hint!r} in open_questions: {res.open_questions}"


def test_l_bracket_reports_unbound_duplicate_bare_numbers_and_hole_face_ownership():
    res = map_prediction_record(RECORDS["pub-dwg-02"])
    assert res.geometry_family == "bracket" and res.ready is False
    blob = " ".join(res.open_questions)
    assert "未绑定裸尺寸" in blob
    assert "60×2" in blob  # duplicate bare 60
    assert "8(thickness)" in blob  # the second thickness annotation is unbound
    assert "孔面归属不明" in blob
    assert "4×Ø5" in blob


def test_enclosure_reports_open_closed_and_bottom_thickness_and_hole_face():
    res = map_prediction_record(RECORDS["pub-dwg-04"])
    blob = " ".join(res.open_questions)
    assert "开口" in blob and "封闭" in blob
    assert "底板厚度" in blob and "wall_thickness=3" in blob
    assert "4×Ø4" in blob and "所在面" in blob


def test_bridge_block_reports_cutout_and_hole_coordinate_binding():
    res = map_prediction_record(RECORDS["pub-dwg-08"])
    blob = " ".join(res.open_questions)
    assert "cutout_size=20" in blob and "槽中心" in blob
    assert "未绑定裸尺寸" in blob and "10×2" in blob
    assert "4×Ø6" in blob and "坐标未绑定" in blob


def test_heat_sink_reports_pitch_vs_gap_ambiguity():
    res = map_prediction_record(RECORDS["pub-dwg-09"])
    assert res.geometry_family == "heat_sink" and res.ready is False
    blob = " ".join(res.open_questions)
    assert "fin_spacing=12" in blob
    assert "中心距（pitch）" in blob and "净间隙（gap）" in blob
    assert "50" in blob and "58" in blob  # the two different total spans
    # derived fin height is still reported honestly even though the part is not ready
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["fin_height_mm"]["value"] == 15


def test_heat_sink_fully_specified_becomes_ready():
    rec = _rec(
        "sink-specified",
        {
            "base_length": 60,
            "base_width": 60,
            "total_height": 20,
            "base_height": 5,
            "fin_count": 5,
            "fin_length": 60,
            "fin_thickness": 2,
            "fin_pitch": 12,
        },
        [
            ("60", 60, "length", 1),
            ("60", 60, "length", 1),
            ("5x2", 2, "other", 5),
            ("12", 12, "length", 1),
            ("20", 20, "length", 1),
            ("5", 5, "length", 1),
        ],
    )
    rec["part_description"] = "heat_sink with centered fins"
    res = map_prediction_record(rec)
    assert res.geometry_family == "heat_sink"
    assert res.ready is True, res.open_questions
    assert res.spec_v1 is not None
    structural, sem = validate_spec(res.spec_v1)
    assert structural == [] and sem.ok and not sem.blocks_codegen
    fields = {d["field"]: d for d in res.derived_items}
    assert fields["fin_height_mm"]["value"] == 15
    assert "fin_height = total_height - base_height" in fields["fin_height_mm"]["derivation"]
    assert fields["fin_centres_y_mm"]["value"]["centred_frame"] == [-24, -12, 0, 12, 24]


def test_plate_with_non_four_hole_count_is_not_ready():
    rec = _rec(
        "plate-6-holes",
        {"length": 100, "width": 60, "hole_offset": 10, "hole_diameter": 6, "corner_radius": 5, "thickness": 8},
        [
            ("100", 100, "length", 1),
            ("60", 60, "length", 1),
            ("10", 10, "length", 1),
            ("6xØ6", 6, "diameter", 6),
            ("R5", 5, "radius", 1),
            ("8", 8, "thickness", 1),
        ],
    )
    res = map_prediction_record(rec)
    assert res.geometry_family == "plate"
    assert res.ready is False
    assert any("≠ 4" in q for q in res.open_questions)


def test_unrecognised_parameter_semantics_stay_not_ready():
    res = map_dimensions_and_parameters(
        [
            {"name": "foo_metric", "value": 10, "unit": "mm", "confidence": 0.9},
            {"name": "bar_size", "value": 20, "unit": "mm", "confidence": 0.9},
        ],
        [{"label": "10", "value_mm": 10, "kind": "length", "count": 1}],
    )
    assert res.geometry_family == "unknown"
    assert res.ready is False
    assert res.spec_v1 is None
    assert res.open_questions


# ---------------------------------------------------------------------------
# 5. Determinism / pure core
# ---------------------------------------------------------------------------
def test_mapping_is_deterministic():
    for image_id, rec in RECORDS.items():
        a = map_prediction_record(rec).to_dict()
        b = map_prediction_record(copy.deepcopy(rec)).to_dict()
        assert a == b


# ---------------------------------------------------------------------------
# 6. Prompt locks: m3-v4 ok; m3-v2 frozen snapshot intact
# ---------------------------------------------------------------------------
def test_m3_v4_prompt_lock_is_ok():
    res = verify_prompt_lock(DEFAULT_LOCK_PATH)
    assert res["ok"] is True, res["mismatches"]
    assert res["mismatches"] == []
    assert res["prompt_version"] == "m3-v4"


def test_m3_v2_prompt_lock_snapshot_remains_intact():
    assert HISTORICAL_M3_V2_LOCK_PATH.is_file()
    sha = hashlib.sha256(HISTORICAL_M3_V2_LOCK_PATH.read_bytes()).hexdigest()
    assert sha == HISTORICAL_M3_V2_LOCK_SHA256
    lock = json.loads(HISTORICAL_M3_V2_LOCK_PATH.read_text(encoding="utf-8"))
    assert lock["lock_id"] == "m3-v2-prompt-lock"
    assert lock["prompt_version"] == "m3-v2"
    # the frozen historical lock is a snapshot: inspecting it returns a structured
    # result carrying the m3-v2 version (it is expected to differ from live m3-v4 prompts).
    res = verify_prompt_lock(HISTORICAL_M3_V2_LOCK_PATH)
    assert res["prompt_version"] == "m3-v2"
    assert res["lock_sha256"] == HISTORICAL_M3_V2_LOCK_SHA256
    assert isinstance(res["mismatches"], list)


# ---------------------------------------------------------------------------
# 7. L3 build scripts: L0 static check passes for every ready family
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("image_id", READY_IDS)
def test_l3_build_script_passes_l0_static_check(image_id):
    mod = _load_script_module()
    res = map_prediction_record(RECORDS[image_id])
    assert res.ready and res.spec_v1 is not None
    script = mod.generate_build123d_script(res.spec_v1)
    static_check_script(script)
    assert "def build(params):" in script
    # deterministic script for deterministic spec
    assert script == mod.generate_build123d_script(res.spec_v1)


# ---------------------------------------------------------------------------
# 8. Optional: real fixture predictions file (if present in this workspace)
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_PREDICTIONS.exists(), reason="persisted fixture predictions JSON not present")
def test_real_fixture_predictions_map_to_six_ready_of_ten():
    doc = json.loads(REAL_PREDICTIONS.read_text(encoding="utf-8"))
    results = [map_prediction_record(r) for r in doc["predictions"]]
    ready_map = {r.ready for r in results}
    assert ready_map == {True, False}
    ready_ids = sorted(
        rec["image_id"] for rec, res in zip(doc["predictions"], results) if res.ready
    )
    assert ready_ids == ["pub-dwg-01", "pub-dwg-03", "pub-dwg-05", "pub-dwg-06", "pub-dwg-07", "pub-dwg-10"]
    for rec, res in zip(doc["predictions"], results):
        assert res.geometry_family == FAMILY_BY_ID[rec["image_id"]]
        if res.ready:
            structural, sem = validate_spec(res.spec_v1)
            assert structural == [] and sem.ok and not sem.blocks_codegen
        else:
            assert res.spec_v1 is None and res.open_questions
