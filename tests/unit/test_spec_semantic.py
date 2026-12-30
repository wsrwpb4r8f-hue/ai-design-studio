"""M0/M1: PartSpec semantic validation layer S1-S12 + confirmation flow + edits."""

from __future__ import annotations

import copy

import pytest
from conftest import load_spec

from ais.spec import (
    SpecEditError,
    SpecGateError,
    SpecValidationError,
    apply_parameter_edits,
    confirm_parameter,
    ensure_codegen_ready,
    schema_errors,
    semantic_validate,
    validate_spec,
)


def _mut(base: dict, fn) -> dict:
    d = copy.deepcopy(base)
    fn(d)
    return d


def _set_param(doc: dict, name: str, **kw) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            p.update(kw)
            return
    raise KeyError(name)


def _feature(doc: dict, fid: str) -> dict:
    for f in doc["features"]:
        if f["id"] == fid:
            return f
    raise KeyError(fid)


def _add_question(doc: dict, **kw) -> None:
    q = {
        "id": "Q1",
        "target_kind": "parameter",
        "target_id": "corner_r",
        "question": "圆角半径是否取 R5？",
        "blocking": True,
        "status": "open",
    }
    q.update(kw)
    doc["open_questions"].append(q)


def _codes(doc: dict) -> tuple[list[str], list[str], bool]:
    st, sem = validate_spec(doc)
    assert not st, f"fixture is structurally invalid: {st[:2]}"
    return sem.error_codes(), sem.warning_codes(), sem.blocks_codegen


def test_positive_reference_parts_semantic_pass():
    for part in ("P01", "P02", "P03"):
        errs, warns, blocked = _codes(load_spec(part))
        assert errs == []
        assert blocked is False
        # secondary ai_default constraint is traced via assumption -> AI_DEFAULT_USED warning only
        assert "AI_DEFAULT_USED" in warns


# ---- S1 ----
def test_s1_duplicate_parameter_name():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: d["parameters"].append(copy.deepcopy(d["parameters"][0]))))
    assert "DUPLICATE_ID" in errs


def test_s1_duplicate_feature_id():
    def m(d):
        f = copy.deepcopy(_feature(d, "F3"))
        f["id"] = "F2"
        d["features"].append(f)

    errs, _, _ = _codes(_mut(load_spec("P01"), m))
    assert "DUPLICATE_ID" in errs


# ---- S2 ----
def test_s2_dangling_parameter_reference():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _feature(d, "F2")["params"].update({"diameter": {"param": "hole_x"}})))
    assert "DANGLING_REF" in errs


def test_s2_dangling_assumption_affects():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: d["assumptions"][0]["affects"].append("nonexistent")))
    assert "DANGLING_REF" in errs


def test_s2_dangling_open_question_target():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _add_question(d, target_id="ghost_param")))
    assert "DANGLING_REF" in errs


# ---- S3 ----
def test_s3_unit_mismatch_diameter_referenced_as_deg():
    doc = _mut(load_spec("P01"), lambda d: _set_param(d, "hole_d", unit="deg"))
    assert schema_errors(doc) == []  # structurally legal (unit enum allows deg)
    errs, _, _ = _codes(doc)
    assert "UNIT_MISMATCH" in errs


def test_s3_polar_start_angle_must_be_deg():
    doc = _mut(load_spec("P03"), lambda d: _set_param(d, "start_angle", unit="mm"))
    assert schema_errors(doc) == []
    errs, _, _ = _codes(doc)
    assert "UNIT_MISMATCH" in errs


# ---- S4 ----
def test_s4_value_out_of_range():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "hole_d", value=30)))
    assert "VALUE_OUT_OF_RANGE" in errs


def test_s4_bad_range_min_ge_max():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", min=10, max=5)))
    assert "BAD_RANGE" in errs


# ---- S5 ----
def test_s5_hole_too_large():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "hole_d", value=60, max=100)))
    assert "HOLE_TOO_LARGE" in errs


def test_s5_counterbore_must_exceed_through_diameter():
    def m(d):
        f = _feature(d, "F2")
        f["type"] = "counterbored_hole"
        f["params"].update({"counterbore_diameter": {"param": "hole_d"}, "counterbore_depth": {"literal": 2}})

    errs, _, _ = _codes(_mut(load_spec("P01"), m))
    assert "HOLE_TOO_LARGE" in errs


# ---- S6 ----
def test_s6_corners_hole_out_of_bounds():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "hole_inset", value=30)))
    assert "HOLE_OUT_OF_BOUNDS" in errs


def test_s6_polar_hole_out_of_bounds():
    errs, _, _ = _codes(_mut(load_spec("P03"), lambda d: _set_param(d, "bolt_pcd", value=115)))
    assert "HOLE_OUT_OF_BOUNDS" in errs


def test_s6_polar_hole_intrudes_center_bore():
    errs, _, _ = _codes(_mut(load_spec("P03"), lambda d: _set_param(d, "bolt_pcd", value=40)))
    assert "HOLE_OUT_OF_BOUNDS" in errs


# ---- S7 ----
def test_s7_fillet_too_large():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", value=35, max=50)))
    assert "FILLET_TOO_LARGE" in errs


def test_s7_fillet_at_half_min_dim_is_ok():
    # corner_r = 0.5 * min(100,60) = 30 is exactly the limit -> allowed
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", value=30)))
    assert "FILLET_TOO_LARGE" not in errs


# ---- S8 ----
def test_s8_explicit_xy_overlapping_holes():
    def m(d):
        _feature(d, "F2")["positions"] = {
            "kind": "explicit_xy",
            "points": [
                {"x": {"literal": 20}, "y": {"literal": 20}},
                {"x": {"literal": 24}, "y": {"literal": 20}},
            ],
        }

    errs, _, _ = _codes(_mut(load_spec("P01"), m))
    assert "HOLE_OVERLAP" in errs


def test_s8_polar_adjacent_chord_too_small():
    # PCD 20 with 6 holes Ø10: chord = 10 exactly (ok); reduce PCD to 12 -> chord 6 < 10 overlap
    doc = _mut(load_spec("P03"), lambda d: _set_param(d, "bolt_pcd", value=12, min=1))
    errs, _, _ = _codes(doc)
    assert "HOLE_OVERLAP" in errs
    assert "HOLE_OUT_OF_BOUNDS" in errs  # also intrudes bore


# ---- S9 ----
def test_s9_corners_need_box_base():
    doc = _mut(load_spec("P03"), lambda d: _feature(d, "F2").update({"positions": {"kind": "corners", "inset_param": "bore_d"}}))
    errs, _, _ = _codes(doc)
    assert "UNRESOLVED_VALUE" in errs


# ---- S10 / S11 / S12 ----
def test_s10_critical_ai_default_unconfirmed_missing_question():
    errs, _, _ = _codes(
        _mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="critical"))
    )
    assert "MISSING_OPEN_QUESTION" in errs


def test_s10_critical_ai_default_with_question_blocks_codegen_without_error():
    doc = _mut(
        load_spec("P01"),
        lambda d: (
            _set_param(d, "hole_inset", source="ai_default", confirmed=False, criticality="critical"),
            _add_question(d, target_id="hole_inset", question="孔中心距两边是否取 10 mm？"),
        ),
    )
    errs, warns, blocked = _codes(doc)
    assert errs == []
    assert blocked is True
    assert "BLOCKED_UNCONFIRMED_CRITICAL" in warns
    with pytest.raises(SpecGateError):
        ensure_codegen_ready(doc)


def test_s11_source_confirmed_inconsistent():
    errs, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", confirmed=False)))
    assert "CONFIRMATION_INCONSISTENT" in errs
    errs2, _, _ = _codes(_mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", source="ai_default", confirmed=True)))
    assert "CONFIRMATION_INCONSISTENT" in errs2


def test_s11_resolved_question_but_parameter_unconfirmed():
    doc = _mut(
        load_spec("P01"),
        lambda d: (
            _set_param(d, "hole_inset", source="ai_default", confirmed=False, criticality="critical"),
            _add_question(d, target_id="hole_inset", status="resolved"),
        ),
    )
    errs, _, _ = _codes(doc)
    assert "CONFIRMATION_INCONSISTENT" in errs


def test_s12_secondary_ai_default_warns_and_requires_trace():
    doc = _mut(load_spec("P01"), lambda d: _set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="secondary"))
    # remove corner_r from assumption affects? it is not referenced -> MISSING_ASSUMPTION_TRACE warning
    errs, warns, blocked = _codes(doc)
    assert errs == []
    assert blocked is False
    assert "AI_DEFAULT_USED" in warns
    assert "MISSING_ASSUMPTION_TRACE" in warns


def test_s12_secondary_ai_default_traced_no_missing_trace_warning():
    doc = _mut(
        load_spec("P01"),
        lambda d: (
            _set_param(d, "corner_r", source="ai_default", confirmed=False, criticality="secondary"),
            d["assumptions"].append({"id": "A3", "text": "圆角采用默认 R5", "source": "ai_default", "affects": ["corner_r"]}),
        ),
    )
    errs, warns, blocked = _codes(doc)
    assert errs == []
    assert blocked is False
    assert "AI_DEFAULT_USED" in warns
    assert "MISSING_ASSUMPTION_TRACE" not in warns


# ---- confirmation flow + parameter edits ----
def test_confirm_parameter_unblocks_codegen():
    doc = _mut(
        load_spec("P01"),
        lambda d: (
            _set_param(d, "hole_inset", source="ai_default", confirmed=False, criticality="critical"),
            _add_question(d, target_id="hole_inset", question="孔中心距两边是否取 10 mm？"),
        ),
    )
    with pytest.raises(SpecGateError):
        ensure_codegen_ready(doc)
    confirmed = confirm_parameter(doc, "hole_inset", answer="是，10mm")
    p = next(x for x in confirmed["parameters"] if x["name"] == "hole_inset")
    assert p["source"] == "user" and p["confirmed"] is True
    q = next(x for x in confirmed["open_questions"] if x["target_id"] == "hole_inset")
    assert q["status"] == "resolved" and q["answer"] == "是，10mm"
    sem = ensure_codegen_ready(confirmed)
    assert sem.ok and not sem.blocks_codegen
    # original spec untouched (no mutation of the caller's object)
    assert next(x for x in doc["parameters"] if x["name"] == "hole_inset")["source"] == "ai_default"


def test_apply_parameter_edits_writes_back_and_validates():
    spec = load_spec("P01")
    new = apply_parameter_edits(spec, {"hole_d": 8})
    assert next(p for p in new["parameters"] if p["name"] == "hole_d")["value"] == 8
    assert next(p for p in new["parameters"] if p["name"] == "hole_d")["source"] == "user"
    # original untouched
    assert next(p for p in spec["parameters"] if p["name"] == "hole_d")["value"] == 6
    assert validate_spec(new)[1].ok


def test_apply_parameter_edits_rejects_out_of_range():
    with pytest.raises(SpecEditError) as ei:
        apply_parameter_edits(load_spec("P01"), {"hole_d": 50})
    assert "VALUE_OUT_OF_RANGE" in ei.value.error_codes


def test_apply_parameter_edits_rejects_geometric_interference():
    with pytest.raises(SpecEditError) as ei:
        apply_parameter_edits(load_spec("P01"), {"hole_inset": 30})
    assert "HOLE_OUT_OF_BOUNDS" in ei.value.error_codes
    with pytest.raises(SpecEditError) as ei2:
        apply_parameter_edits(load_spec("P03"), {"bolt_pcd": 40})
    assert "HOLE_OUT_OF_BOUNDS" in ei2.value.error_codes


def test_apply_parameter_edits_unknown_parameter():
    with pytest.raises(SpecEditError):
        apply_parameter_edits(load_spec("P01"), {"no_such_param": 1})


def test_ensure_codegen_ready_raises_on_semantic_error():
    doc = _mut(load_spec("P01"), lambda d: _set_param(d, "hole_inset", value=30))
    with pytest.raises(SpecValidationError) as ei:
        ensure_codegen_ready(doc)
    assert "HOLE_OUT_OF_BOUNDS" in ei.value.error_codes
