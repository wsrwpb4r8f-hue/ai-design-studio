"""Unit tests for the interactive clarification loop (4 ready=false drawings).

Covers the hard acceptance criteria of Pachat #343:

  * every control corresponds 1:1 to an EXACT verbatim ``open_question``
    produced by ``ais.pipeline.drawing_to_spec`` (18 questions across 4 parts);
  * strictly unanswered by default: partial answers keep ``ready=false`` with
    the remaining verbatim questions listed and NO spec_v1 / build / mesh;
  * complete answers re-run ``drawing_to_spec`` + real ``build123d 0.15.0``
    sandbox (validate_spec + C1-C4), returning real bbox / volume /
    solid_count / gates / STL mesh;
  * provenance is explicit: parameters supplied by answers are labelled
    ``人工确认 (user_clarification)`` and never disguised as ``图纸提取 (drawing)``;
  * heat_sink pitch vs gap produce two provably distinct geometries/meshes;
  * enclosure open-top vs closed produce distinct volumes; custom
    bottom_thickness is honoured.

The prediction records are the public fixture records (hand-written mock
records mirroring the public drawings — no ground truth is read).
"""

from __future__ import annotations

import copy
import json
import importlib.util
import math
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.pipeline import clarification_session as cs  # noqa: E402
from ais.pipeline.drawing_to_spec import map_prediction_record  # noqa: E402
from ais.sandbox import static_check_script  # noqa: E402
from ais.spec import validate_spec  # noqa: E402

REAL_PREDICTIONS = Path(
    "/workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json"
)

PART_IDS = ["pub-dwg-02", "pub-dwg-04", "pub-dwg-08", "pub-dwg-09"]
FAMILY_BY_ID = {
    "pub-dwg-02": "bracket",
    "pub-dwg-04": "enclosure",
    "pub-dwg-08": "bridge_block",
    "pub-dwg-09": "heat_sink",
}
EXPECTED_CONTROL_COUNTS = {
    "bracket": 4,
    "enclosure": 4,
    "bridge_block": 4,
    "heat_sink": 6,
}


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
    evidence = [{"id": "ev_01", "image_id": image_id, "kind": "dimension_text", "text": dims[0][0] if dims else "dim"}]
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


def _build_mock_records() -> dict[str, dict]:
    return {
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
        "pub-dwg-08": _rec(
            "pub-dwg-08",
            {"length_overall": 80, "width_overall": 40, "height_overall": 20, "hole_diameter": 6, "cutout_size": 20},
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
    }


RECORDS = _build_mock_records()

# exact analytic volumes (mm^3) of the canonical complete-answer geometries
ANALYTIC_VOLUME = {
    ("heat_sink", "pitch"): 60 * 60 * 5 + 5 * 60 * 2 * 15,
    ("heat_sink", "gap"): 60 * 60 * 5 + 5 * 60 * 2 * 15,
    ("enclosure", "open_top"): 120 * 80 * 40 - 114 * 74 * 37 - 4 * math.pi * 2.0**2 * 3,
    ("enclosure", "closed"): 120 * 80 * 40 - 114 * 74 * 34 - 4 * math.pi * 2.0**2 * 3,
    ("bridge_block", "canonical"): 80 * 40 * 20 - 20 * 20 * 20 - 4 * math.pi * 3.0**2 * 20,
    ("bracket", "canonical"): 80 * 50 * 8 + 8 * 50 * 52 - 4 * math.pi * 2.5**2 * 8,
}
ANALYTIC_BBOX = {
    ("heat_sink", "pitch"): [60.0, 60.0, 20.0],
    ("heat_sink", "gap"): [60.0, 60.0, 20.0],
    ("enclosure", "open_top"): [120.0, 80.0, 40.0],
    ("enclosure", "closed"): [120.0, 80.0, 40.0],
    ("bridge_block", "canonical"): [80.0, 40.0, 20.0],
    ("bracket", "canonical"): [80.0, 50.0, 60.0],
}


def _variants(family: str):
    return cs.CANONICAL_ANSWER_SETS[family]


def _load_l3_module():
    path = REPO_ROOT / "scripts" / "l3_drawing_e2e.py"
    spec = importlib.util.spec_from_file_location("l3_drawing_e2e_clarify_test", path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# 1. Verbatim 1:1 linkage between controls and open_questions
# ---------------------------------------------------------------------------
def test_four_ready_false_parts_have_18_verbatim_questions_total():
    total = 0
    for pid in PART_IDS:
        base = map_prediction_record(RECORDS[pid])
        assert base.ready is False
        assert base.spec_v1 is None
        total += len(base.open_questions)
    assert total == 18


@pytest.mark.parametrize("pid", PART_IDS)
def test_controls_link_1to1_to_exact_verbatim_open_questions(pid):
    rec = RECORDS[pid]
    base = map_prediction_record(rec)
    schema = cs.build_clarification_schema(rec)
    assert schema["family"] == FAMILY_BY_ID[pid]
    assert schema["family"] == base.geometry_family
    controls = schema["controls"]
    assert len(controls) == len(base.open_questions) == EXPECTED_CONTROL_COUNTS[schema["family"]]
    # every control's verbatim_question is the EXACT string from drawing_to_spec
    assert [c["verbatim_question"] for c in controls] == list(base.open_questions)
    assert [c["index"] for c in controls] == list(range(len(base.open_questions)))
    assert len({c["id"] for c in controls}) == len(controls)
    # controls carry real answer widgets (choice options / numeric fields / confirm)
    for c in controls:
        assert c["kind"] in ("choice", "numbers", "confirm")
        if c["kind"] == "choice":
            assert len(c["options"]) >= 1
            assert all(o.get("value") and o.get("label") for o in c["options"])
        elif c["kind"] == "numbers":
            assert len(c["fields"]) >= 1
            assert all(f.get("name") for f in c["fields"])
        else:
            assert c.get("confirm_label")


def test_schema_is_keyed_by_semantics_not_image_id():
    rec = copy.deepcopy(RECORDS["pub-dwg-09"])
    rec["image_id"] = "renamed-zzz"
    rec["spec"]["evidence"][0]["image_id"] = "renamed-zzz"
    a = cs.build_clarification_schema(RECORDS["pub-dwg-09"])
    b = cs.build_clarification_schema(rec)
    assert a["controls"] == b["controls"]
    ans = _variants("heat_sink")[0]["answers"]
    oa = cs.apply_answers(RECORDS["pub-dwg-09"], ans, build=False)
    ob = cs.apply_answers(rec, ans, build=False)
    assert oa["ready"] is True and ob["ready"] is True
    assert oa["spec_v1"] == ob["spec_v1"]
    assert oa["provenance"]["user_clarification"] == ob["provenance"]["user_clarification"]


# ---------------------------------------------------------------------------
# 2. Strictly unanswered by default + partial refusal on every part
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("pid", PART_IDS)
def test_unanswered_default_stays_ready_false_with_no_geometry(pid):
    rec = RECORDS[pid]
    base = map_prediction_record(rec)
    out = cs.apply_answers(rec, {}, build=True)
    assert out["ready"] is False
    assert out["status"] == "incomplete"
    assert out["spec_v1"] is None
    assert out["spec_v2"] is None
    assert out["build"] is None
    assert out["mesh"] is None
    assert out["answered_count"] == 0
    assert out["open_questions"] == list(base.open_questions)
    assert out["remaining_control_ids"] == [c["id"] for c in cs.build_clarification_schema(rec)["controls"]]
    # provenance / parameters never pre-filled
    assert out["parameters"] == []
    assert out["provenance"] is None


@pytest.mark.parametrize("pid", PART_IDS)
def test_answering_exactly_one_control_keeps_ready_false_and_lists_remaining(pid):
    rec = RECORDS[pid]
    base = map_prediction_record(rec)
    schema = cs.build_clarification_schema(rec)
    canon = _variants(schema["family"])[0]["answers"]
    for c in schema["controls"]:
        out = cs.apply_answers(rec, {c["id"]: canon[c["id"]]}, build=True)
        assert out["ready"] is False, f"{pid}: answering only {c['id']} must NOT become ready"
        assert out["status"] == "incomplete"
        assert out["spec_v1"] is None and out["build"] is None and out["mesh"] is None
        assert out["open_questions"] == [q for i, q in enumerate(base.open_questions) if i != c["index"]]
        assert out["answered_count"] == 1
        assert out["remaining_count"] == len(base.open_questions) - 1
        assert c["id"] in out["answered_control_ids"]
        assert c["id"] not in out["remaining_control_ids"]


@pytest.mark.parametrize("pid", PART_IDS)
def test_all_but_one_answer_still_refused_with_exactly_the_missing_verbatim_question(pid):
    rec = RECORDS[pid]
    base = map_prediction_record(rec)
    schema = cs.build_clarification_schema(rec)
    canon = _variants(schema["family"])[0]["answers"]
    ctrl = schema["controls"]
    for omitted in ctrl:
        answers = {c["id"]: canon[c["id"]] for c in ctrl if c["id"] != omitted["id"]}
        out = cs.apply_answers(rec, answers, build=True)
        assert out["ready"] is False, f"{pid}: missing {omitted['id']} must keep ready=false"
        assert out["status"] == "incomplete"
        assert out["spec_v1"] is None and out["build"] is None and out["mesh"] is None
        assert out["open_questions"] == [omitted["verbatim_question"]]
        assert out["remaining_control_ids"] == [omitted["id"]]
        assert out["remaining_count"] == 1


def test_partial_answers_with_incomplete_number_fields_count_as_unanswered():
    rec = RECORDS["pub-dwg-02"]
    schema = cs.build_clarification_schema(rec)
    canon = _variants("bracket")[0]["answers"]
    partial = dict(canon)
    partial["q2_hole_positions"] = {"hole_x1": 20, "hole_x2": 60}  # missing 5 fields
    out = cs.apply_answers(rec, partial, build=False)
    assert out["ready"] is False
    assert out["status"] == "incomplete"
    assert out["remaining_control_ids"] == ["q2_hole_positions"]
    assert out["open_questions"] == [next(c["verbatim_question"] for c in schema["controls"] if c["id"] == "q2_hole_positions")]


# ---------------------------------------------------------------------------
# 3. Complete answers: ready=true + real build123d sandbox + provenance
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("pid", PART_IDS)
def test_complete_canonical_answers_build_real_part_with_exact_volume_and_provenance(pid):
    rec = RECORDS[pid]
    family = FAMILY_BY_ID[pid]
    for variant in _variants(family):
        out = cs.apply_answers(rec, variant["answers"], build=True)
        key = (family, variant["id"])
        assert out["ready"] is True, f"{pid}/{variant['id']}: {out.get('notes')} {out.get('open_questions')}"
        assert out["status"] == "clarified_ready"
        assert out["open_questions"] == []
        assert out["spec_v1"] is not None and out["spec_v2"] is not None
        assert out["mesh"] is not None and out["mesh"]["triangles"] > 0

        b = out["build"]
        assert b["validate_spec_ok"] is True
        assert b["build_pass"] is True
        assert b["build_ok"] is True and b["step_ok"] is True
        for gid in ("C1", "C2", "C3", "C4"):
            assert b["gates"].get(gid) == "pass", f"{pid}/{variant['id']}: gate {gid}={b['gates'].get(gid)}"
        assert b["solid_count"] == 1
        assert b["shape_valid"] is True and b["shells_manifold"] is True

        # exact analytic bbox + volume (build123d B-rep volume)
        want_bbox = ANALYTIC_BBOX[key]
        for got, want in zip(b["bbox_mm"], want_bbox):
            assert abs(got - want) <= 1e-6, f"{pid}/{variant['id']}: bbox {b['bbox_mm']} != {want_bbox}"
        want_vol = ANALYTIC_VOLUME[key]
        rel = abs(b["volume_mm3"] - want_vol) / want_vol
        assert rel <= 1e-6, f"{pid}/{variant['id']}: volume {b['volume_mm3']} vs analytic {want_vol} (rel {rel})"
        # STL mesh volume sanity (faceted slightly under-estimates B-rep)
        mesh_vol = out["mesh"]["mesh_volume_mm3"]
        assert abs(mesh_vol - want_vol) / want_vol <= 0.02

        # v1 PartSpec passes the untouched validate_spec
        structural, sem = validate_spec(out["spec_v1"])
        assert structural == [] and sem.ok and not sem.blocks_codegen

        # ---- provenance tags -------------------------------------------------
        prov = out["provenance"]
        assert prov["labels"]["user_clarification"] == "人工确认 (user_clarification)"
        assert prov["labels"]["drawing"] == "图纸提取 (drawing)"
        assert len(prov["user_clarification"]) >= 1
        assert len(prov["drawing"]) >= 1
        rows = {p["name"]: p for p in out["parameters"]}
        for nm in prov["user_clarification"]:
            assert rows[nm]["provenance"] == "user_clarification"
            assert rows[nm]["provenance_label"] == "人工确认 (user_clarification)"
            assert rows[nm]["source"] == "user_clarification"
            assert rows[nm]["confirmed"] is True
        for nm in prov["drawing"]:
            assert rows[nm]["provenance"] == "drawing"
            assert rows[nm]["provenance_label"] == "图纸提取 (drawing)"
            assert rows[nm]["source"] == "image_estimate"
            assert rows[nm]["confirmed"] is False
        for nm in prov["derived"]:
            assert rows[nm]["provenance"] == "derived"
            assert rows[nm]["derived"] is True
            assert rows[nm]["derivation"]
        # no parameter supplied by the user is ever disguised as a drawing read
        for p in out["parameters"]:
            if p["provenance"] == "user_clarification":
                assert p["source"] != "image_estimate"
                assert p["confirmed"] is True
        # v2 spec parameters carry the same provenance labels
        v2_rows = {p["name"]: p for p in out["spec_v2"]["parameters"]}
        for nm in prov["user_clarification"]:
            assert v2_rows[nm].get("provenance_label") == "人工确认 (user_clarification)"

        # generated build123d script passes the L0 static check
        l3mod = _load_l3_module()
        script = l3mod.generate_build123d_script(out["spec_v1"])
        static_check_script(script)
        assert "def build(params):" in script


def test_provenance_names_for_each_family():
    rec = RECORDS["pub-dwg-09"]
    out = cs.apply_answers(rec, _variants("heat_sink")[0]["answers"], build=False)
    user = set(out["provenance"]["user_clarification"])
    assert {"fin_count", "fin_pitch", "fin_length"} <= user
    assert {"length", "width", "total_height", "base_height", "fin_thickness"} <= set(out["provenance"]["drawing"])

    out = cs.apply_answers(RECORDS["pub-dwg-04"], _variants("enclosure")[0]["answers"], build=False)
    user = set(out["provenance"]["user_clarification"])
    assert {"bottom_thickness", "top_thickness"} <= user
    assert {"length", "width", "height", "wall_thickness", "hole_diameter", "hole_offset"} <= set(out["provenance"]["drawing"])

    out = cs.apply_answers(RECORDS["pub-dwg-08"], _variants("bridge_block")[0]["answers"], build=False)
    user = set(out["provenance"]["user_clarification"])
    assert {"cutout_x", "cutout_y", "cutout_length", "cutout_width", "hole_x1", "hole_x2", "hole_y1", "hole_y2"} <= user
    assert {"length_overall", "width_overall", "height_overall", "cutout_size", "hole_diameter"} <= set(out["provenance"]["drawing"])

    out = cs.apply_answers(RECORDS["pub-dwg-02"], _variants("bracket")[0]["answers"], build=False)
    user = set(out["provenance"]["user_clarification"])
    assert {
        "base_thickness",
        "plate_thickness",
        "hole_x1",
        "hole_x2",
        "hole_y",
        "upper_hole_z",
        "upper_hole_y1",
        "upper_hole_y2",
        "total_height",
    } <= user
    assert {"overall_length", "overall_width", "hole_diameter"} <= set(out["provenance"]["drawing"])
    # the ambiguous single 'thickness' drawing param was replaced, not kept as drawing provenance
    assert "thickness" not in out["provenance"]["drawing"]


# ---------------------------------------------------------------------------
# 4. heat_sink: pitch vs gap are provably distinct real geometries
# ---------------------------------------------------------------------------
def test_heat_sink_pitch_vs_gap_are_distinct_geometries_and_meshes():
    rec = RECORDS["pub-dwg-09"]
    pitch_ans = cs.CANONICAL_ANSWER_SETS["heat_sink"][0]["answers"]
    gap_ans = cs.CANONICAL_ANSWER_SETS["heat_sink"][1]["answers"]
    p = cs.apply_answers(rec, pitch_ans, build=True)
    g = cs.apply_answers(rec, gap_ans, build=True)
    assert p["ready"] and g["ready"]

    pp = {x["name"]: x for x in p["parameters"]}
    gp = {x["name"]: x for x in g["parameters"]}
    # pitch interpretation: fin_pitch = 12 (user clarification)
    assert pp["fin_pitch"]["value"] == 12 and pp["fin_pitch"]["provenance"] == "user_clarification"
    # gap interpretation: fin_gap = 12 (user clarification) + derived fin_pitch = gap + thickness = 14
    assert gp["fin_gap"]["value"] == 12 and gp["fin_gap"]["provenance"] == "user_clarification"
    assert gp["fin_pitch"]["value"] == 14 and gp["fin_pitch"]["provenance"] == "derived"
    assert "14" in gp["fin_pitch"]["derivation"]

    # derived fin centres: pitch → [-24,-12,0,12,24]; gap → [-28,-14,0,14,28]
    pd = {d["field"]: d for d in p["derived_items"]}
    gd = {d["field"]: d for d in g["derived_items"]}
    assert pd["fin_centres_y_mm"]["value"]["centred_frame"] == [-24, -12, 0, 12, 24]
    assert gd["fin_centres_y_mm"]["value"]["centred_frame"] == [-28, -14, 0, 14, 28]
    assert pd["fin_centres_y_mm"]["value"] != gd["fin_centres_y_mm"]["value"]

    # the v1 features really differ (box_array pitch param resolves to 12 vs 14)
    def array_pitch(spec_v1):
        f2 = next(f for f in spec_v1["features"] if f["type"] == "box_array")
        pmap = {x["name"]: x["value"] for x in spec_v1["parameters"]}
        return pmap[f2["positions"]["pitch_param"]]

    assert array_pitch(p["spec_v1"]) == 12
    assert array_pitch(g["spec_v1"]) == 14

    # both are valid real build123d solids with identical volume (same 5 fins × 2 × 60 × 15)
    assert p["build"]["volume_mm3"] == pytest.approx(27000.0, abs=1e-6)
    assert g["build"]["volume_mm3"] == pytest.approx(27000.0, abs=1e-6)
    # ...but the STL meshes are provably distinct (different triangle sets / sha256)
    assert p["mesh_summary"]["stl_sha256"] != g["mesh_summary"]["stl_sha256"]
    assert p["mesh"]["positions"] != g["mesh"]["positions"]
    assert p["mesh_summary"]["mesh_bbox_mm"] == g["mesh_summary"]["mesh_bbox_mm"] == [60.0, 60.0, 20.0]


# ---------------------------------------------------------------------------
# 5. enclosure: open-top vs closed, bottom_thickness honoured
# ---------------------------------------------------------------------------
def test_enclosure_open_vs_closed_and_custom_bottom_thickness():
    rec = RECORDS["pub-dwg-04"]
    open_ans = cs.CANONICAL_ANSWER_SETS["enclosure"][0]["answers"]
    closed_ans = cs.CANONICAL_ANSWER_SETS["enclosure"][1]["answers"]
    o = cs.apply_answers(rec, open_ans, build=True)
    c = cs.apply_answers(rec, closed_ans, build=True)
    assert o["ready"] and c["ready"]
    assert o["build"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME[("enclosure", "open_top")], rel=1e-6)
    assert c["build"]["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME[("enclosure", "closed")], rel=1e-6)
    assert c["build"]["volume_mm3"] > o["build"]["volume_mm3"]
    # top_thickness: open=0, closed=wall_thickness=3, both labelled user_clarification
    op = {x["name"]: x for x in o["parameters"]}
    cp = {x["name"]: x for x in c["parameters"]}
    assert op["top_thickness"]["value"] == 0 and op["top_thickness"]["provenance"] == "user_clarification"
    assert cp["top_thickness"]["value"] == 3 and cp["top_thickness"]["provenance"] == "user_clarification"
    assert o["mesh_summary"]["stl_sha256"] != c["mesh_summary"]["stl_sha256"]

    # custom bottom_thickness = 5 (open-top): cavity height = 40 - 5 - 0 = 35
    custom = copy.deepcopy(open_ans)
    custom["q1_bottom_thickness"] = {"bottom_thickness": 5}
    x = cs.apply_answers(rec, custom, build=True)
    assert x["ready"] is True
    want = 120 * 80 * 40 - 114 * 74 * 35 - 4 * math.pi * 2.0**2 * 5
    assert x["build"]["volume_mm3"] == pytest.approx(want, rel=1e-6)
    xp = {p["name"]: p for p in x["parameters"]}
    assert xp["bottom_thickness"]["value"] == 5 and xp["bottom_thickness"]["provenance"] == "user_clarification"


# ---------------------------------------------------------------------------
# 6. Answers that still do not determine geometry stay ready=false
# ---------------------------------------------------------------------------
def test_answers_that_do_not_determine_geometry_stay_not_ready():
    rec = RECORDS["pub-dwg-09"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["heat_sink"][0]["answers"])
    ans["q3_centered"] = "from_edge"
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False
    assert out["status"] == "rejected_by_mapper"
    assert out["build"] is None and out["mesh"] is None and out["spec_v1"] is None
    assert any("边缘起排" in q for q in out["open_questions"])

    rec = RECORDS["pub-dwg-04"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["enclosure"][0]["answers"])
    ans["q2_holes_face"] = "other"
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False and out["status"] == "rejected_by_mapper"
    assert out["mesh"] is None
    assert any("通孔所在面" in q for q in out["open_questions"])

    rec = RECORDS["pub-dwg-08"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["bridge_block"][0]["answers"])
    ans["q1_cutout_shape"] = "other"
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False and out["mesh"] is None
    assert any("通槽形状" in q for q in out["open_questions"])

    rec = RECORDS["pub-dwg-02"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["bracket"][0]["answers"])
    ans["q1_hole_faces"] = "other"
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False and out["mesh"] is None
    assert any("孔面归属" in q for q in out["open_questions"])


def test_inconsistent_complete_answers_are_rejected_by_the_mapper():
    rec = RECORDS["pub-dwg-09"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["heat_sink"][0]["answers"])
    ans["q1_fin_count"] = {"fin_count": 8}  # span = 7*12+2 = 86 > width 60
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False
    assert out["status"] == "rejected_by_mapper"
    assert out["mesh"] is None and out["build"] is None
    assert any("超出底板" in q for q in out["open_questions"])

    rec = RECORDS["pub-dwg-02"]
    ans = copy.deepcopy(cs.CANONICAL_ANSWER_SETS["bracket"][0]["answers"])
    ans["q2_hole_positions"] = dict(ans["q2_hole_positions"])
    ans["q2_hole_positions"]["upper_hole_y1"] = 35  # coincides with upper_hole_y2=35
    out = cs.apply_answers(rec, ans, build=True)
    assert out["ready"] is False and out["status"] == "rejected_by_mapper"
    assert any("重叠" in q for q in out["open_questions"])


def test_invalid_answer_values_raise_value_error():
    rec = RECORDS["pub-dwg-09"]
    with pytest.raises(ValueError):
        cs.apply_answers(rec, {"q2_spacing_semantics": "not-an-option"}, build=False)
    with pytest.raises(ValueError):
        cs.normalize_answers(cs.build_clarification_schema(rec), "not-a-dict")


# ---------------------------------------------------------------------------
# 7. Regression: the original 4 drawings stay ready=false (gate untouched)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("pid", PART_IDS)
def test_original_records_still_map_to_ready_false_unchanged(pid):
    res = map_prediction_record(RECORDS[pid])
    assert res.ready is False
    assert res.spec_v1 is None
    assert res.spec_v2["ready"] is False
    assert res.spec_v2["provenance"]["user_clarification"] == []
    assert len(res.open_questions) == EXPECTED_CONTROL_COUNTS[FAMILY_BY_ID[pid]]
    assert res.spec_v2["clarified"] is False


def test_answers_fingerprint_is_deterministic_and_answer_dependent():
    schema = cs.build_clarification_schema(RECORDS["pub-dwg-09"])
    a = cs.normalize_answers(schema, cs.CANONICAL_ANSWER_SETS["heat_sink"][0]["answers"])
    b = cs.normalize_answers(schema, cs.CANONICAL_ANSWER_SETS["heat_sink"][1]["answers"])
    assert cs.answers_fingerprint(a) == cs.answers_fingerprint(copy.deepcopy(a))
    assert cs.answers_fingerprint(a) != cs.answers_fingerprint(b)


# ---------------------------------------------------------------------------
# 8. Real fixture predictions file (if present): schema still 1:1 verbatim
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not REAL_PREDICTIONS.exists(), reason="persisted fixture predictions JSON not present")
def test_real_fixture_ready_false_parts_build_clarification_schemas_verbatim():
    doc = json.loads(REAL_PREDICTIONS.read_text(encoding="utf-8"))
    recs = {r["image_id"]: r for r in doc["predictions"]}
    total = 0
    for pid in PART_IDS:
        base = map_prediction_record(recs[pid])
        assert base.ready is False
        sch = cs.build_clarification_schema(recs[pid])
        assert [c["verbatim_question"] for c in sch["controls"]] == list(base.open_questions)
        total += len(sch["controls"])
    assert total == 18
    # complete canonical answers for heat_sink on the REAL fixture record still build
    out = cs.apply_answers(recs["pub-dwg-09"], cs.CANONICAL_ANSWER_SETS["heat_sink"][0]["answers"], build=True)
    assert out["ready"] is True and out["build"]["build_pass"] is True
    assert out["build"]["volume_mm3"] == pytest.approx(27000.0, abs=1e-6)
