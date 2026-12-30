"""M1: hardcoded C1-C5 self-check — pass/fail samples and C5 approximate warning-only."""

from __future__ import annotations

import copy

import pytest
from conftest import enclosure_spec

from ais.checks import (
    METHOD_NAME,
    TOL_LINEAR_MM,
    all_gates_pass,
    approximate_min_wall,
    check_c1,
    check_c2,
    check_c3,
    check_c4,
    check_c5_approx,
    check_c5_declared,
    checks_summary,
    gate_failures,
    run_checks,
)
from ais.engines.base import CheckResult, MeasurementReport, ValidationReport


def _by_id(run) -> dict:
    return {c.id: c for c in (CheckResult.from_dict(d) for d in run.checks)}


def _check_objs(run) -> list[CheckResult]:
    return [CheckResult.from_dict(d) for d in run.checks]


def _meas(run) -> MeasurementReport:
    return MeasurementReport.from_dict(copy.deepcopy(run.measurement))


# ---- reference parts: all hard gates pass, C5 gate not applicable, approx is warning only ----
@pytest.mark.parametrize("part", ["P01", "P02", "P03"])
def test_reference_part_hard_gates_pass(part, part_runs):
    run = part_runs[part]
    assert run.passed is True
    checks = _by_id(run)
    assert set(checks) == {"C1", "C2", "C3", "C4", "C5", "C5-approx"}
    for cid in ("C1", "C2", "C3", "C4"):
        assert checks[cid].status == "pass", checks[cid].message
        assert checks[cid].severity == "gate"
        assert checks[cid].approximate is False
    # no declared wall thickness in P01-P03 -> C5 gate not_applicable (not a fail)
    assert checks["C5"].status == "not_applicable"
    assert checks["C5"].severity == "gate"
    # approximate wall is reported as WARNING with approximate: true
    approx = checks["C5-approx"]
    assert approx.status == "warning"
    assert approx.severity == "warning"
    assert approx.approximate is True
    assert approx.method == METHOD_NAME
    assert approx.details["is_gate"] is False
    assert gate_failures(_check_objs(run)) == []
    summary = checks_summary(_check_objs(run))
    assert summary["passed"] is True
    assert summary["failures"] == []
    assert summary["warning_ids"] == ["C5-approx"]
    assert summary["approximate_warning_ids"] == ["C5-approx"]


# ---- C1 fail samples ----
def test_c1_fails_on_invalid_or_multiple_solids_or_non_manifold(part_runs):
    spec = part_runs["P01"].spec
    base = _meas(part_runs["P01"])
    stl = ValidationReport(kind="stl", path="x", ok=True)

    m = copy.deepcopy(base)
    m.solid_count = 2
    assert check_c1(spec, m, stl).status == "fail"

    m = copy.deepcopy(base)
    m.shape_valid = False
    r = check_c1(spec, m, stl)
    assert r.status == "fail" and "is_valid" in r.message

    m = copy.deepcopy(base)
    m.shells_manifold = False
    r = check_c1(spec, m, stl)
    assert r.status == "fail" and "is_manifold" in r.message

    m = copy.deepcopy(base)
    m.volume = 0.0
    assert check_c1(spec, m, stl).status == "fail"

    # STL not watertight => C1 fail
    bad_stl = ValidationReport(kind="stl", path="x", ok=False, errors=["STL is not watertight"])
    assert check_c1(spec, base, bad_stl).status == "fail"


# ---- C2 fail samples ----
def test_c2_fails_on_bbox_or_volume_mismatch(part_runs):
    spec = part_runs["P01"].spec
    base = _meas(part_runs["P01"])

    m = copy.deepcopy(base)
    m.bbox_size[2] += 0.05
    r = check_c2(spec, m)
    assert r.status == "fail" and "bbox mismatch" in r.message

    m = copy.deepcopy(base)
    m.volume *= 1.02  # 2% off analytic -> > 0.5% tolerance
    r = check_c2(spec, m)
    assert r.status == "fail" and "volume mismatch" in r.message

    # sanity mode (model volume): relative tolerance 1e-6; P02 has 2 base boxes so no analytic formula
    m2 = _meas(part_runs["P02"])
    r2 = check_c2(part_runs["P02"].spec, m2, model_volume=m2.volume * 1.0001)
    assert r2.status == "fail"
    r3 = check_c2(part_runs["P02"].spec, m2, model_volume=m2.volume)
    assert r3.status == "pass"
    assert r3.actual["volume_check"]["mode"] == "sanity"


# ---- C3 fail samples ----
def test_c3_fails_on_dimension_beyond_001mm(part_runs):
    spec = part_runs["P01"].spec
    base = _meas(part_runs["P01"])

    m = copy.deepcopy(base)
    m.bbox_size[0] += 0.011  # just over 0.01 mm
    r = check_c3(spec, m)
    assert r.status == "fail" and "bbox.X" in r.message
    assert TOL_LINEAR_MM == 0.01

    m = copy.deepcopy(base)
    m.bbox_size[0] += 0.009  # within tolerance
    assert check_c3(spec, m).status == "pass"

    # wrong fillet radius measured
    m = copy.deepcopy(base)
    m.fillet_radii = [4.0, 4.0, 4.0, 4.0]
    r = check_c3(spec, m)
    assert r.status == "fail" and "fillet_radius" in r.message

    # missing fillet faces entirely
    m = copy.deepcopy(base)
    m.fillet_radii = []
    m.fillet_face_count = 0
    assert check_c3(spec, m).status == "fail"


# ---- C4 fail samples ----
def test_c4_fails_on_hole_diameter_position_count(part_runs):
    spec = part_runs["P01"].spec
    base = _meas(part_runs["P01"])

    m = copy.deepcopy(base)
    m.holes[0]["diameter"] += 0.05
    r = check_c4(spec, m)
    assert r.status == "fail" and "mismatched hole" in r.message

    m = copy.deepcopy(base)
    m.holes[0]["center"][0] += 0.05
    r = check_c4(spec, m)
    assert r.status == "fail"

    m = copy.deepcopy(base)
    m.holes.pop()
    r = check_c4(spec, m)
    assert r.status == "fail" and "missing/mismatched" in r.message

    m = copy.deepcopy(base)
    extra = copy.deepcopy(m.holes[0])
    extra["center"] = [-30.0, 0.0, 0.0]  # not one of the 4 nominal corners
    m.holes.append(extra)
    r = check_c4(spec, m)
    assert r.status == "fail" and "unexpected extra hole" in r.message


# ---- C5 declared wall thickness (hard gate) ----
def test_c5_declared_wall_pass_on_enclosure(enclosure_run):
    checks = _by_id(enclosure_run)
    assert enclosure_run.passed is True
    assert checks["C5"].status == "pass"
    assert checks["C5"].severity == "gate"
    assert checks["C5"].approximate is False
    assert checks["C5"].actual == pytest.approx(3.0, abs=0.01)
    assert checks["C5"].expected == 3.0


def test_c5_declared_wall_fails_when_model_differs_from_spec(enclosure_run):
    spec = enclosure_spec()
    spec["parameters"] = copy.deepcopy(spec["parameters"])
    for p in spec["parameters"]:
        if p["name"] == "wall_thickness":
            p["value"] = 4.0  # spec says 4 mm, script built 3 mm
    m = _meas(enclosure_run)
    r = check_c5_declared(spec, m)
    assert r.status == "fail"
    assert r.severity == "gate"
    assert r.approximate is False
    assert "Δ=1.0000" in r.message or "Δ=1.0" in r.message


def test_c5_declared_wall_not_applicable_without_declaration(part_runs):
    m = _meas(part_runs["P01"])
    r = check_c5_declared(part_runs["P01"].spec, m)
    assert r.status == "not_applicable" and r.severity == "gate"


# ---- C5 approximate: WARNING ONLY, never a gate, never triggers failure ----
def test_c5_approx_below_constraint_is_only_warning(enclosure_run):
    spec = enclosure_spec(min_wall=20.0)  # constraint above the actual 3 mm wall
    r = check_c5_approx(spec, enclosure_run.build["stl_path"])
    assert r.status == "warning"
    assert r.severity == "warning"
    assert r.approximate is True
    assert r.method == METHOD_NAME
    assert r.details["below_constraint"] is True
    assert r.details["is_gate"] is False
    assert "WARNING ONLY" in r.message

    # Even with the warning below constraint, the part still passes all hard gates.
    m = _meas(enclosure_run)
    stl_val = ValidationReport(**enclosure_run.stl_validation)
    checks = run_checks(spec, m, stl_path=enclosure_run.build["stl_path"], stl_validation=stl_val, model_volume=enclosure_run.build["model_volume"])
    assert all_gates_pass(checks) is True
    assert gate_failures(checks) == []
    assert [c.id for c in checks if c.severity == "warning"] == ["C5-approx"]
    assert checks_summary(checks)["passed"] is True


def test_approximate_min_wall_on_enclosure_mesh(enclosure_run):
    res = approximate_min_wall(enclosure_run.build["stl_path"])
    assert res["approximate"] is True
    assert res["method"] == METHOD_NAME
    assert res["value"] is not None
    assert 2.5 <= res["value"] <= 3.6, res
    assert "warning only" in res["note"]
    assert res["samples"] > 0


def test_approx_sampling_does_not_crash_without_stl():
    r = check_c5_approx(part_runs_spec(), None)
    assert r.severity == "warning" and r.approximate is True and r.status == "not_applicable"


def part_runs_spec():
    from conftest import load_spec

    return load_spec("P01")
