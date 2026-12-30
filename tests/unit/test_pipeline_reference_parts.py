"""M1 acceptance: 3 real reference parts through the full deterministic loop + 0-LLM param edits.

IMPORTANT: P01/P02/P03 are HAND-WRITTEN reference scripts used as a
DETERMINISTIC PIPELINE REGRESSION TEST (sandbox -> build123d -> STEP/STL ->
B-rep measure -> C1-C5 -> edit -> recompute). They are NOT an LLM benchmark
score and say nothing about first-pass / post-repair rates.
"""

from __future__ import annotations

import copy
import math

import pytest
from conftest import load_part, load_spec

from ais.checks.assertions import all_gates_pass, run_checks
from ais.engines.base import CheckResult, MeasurementReport
from ais.engines.build123d_adapter import Build123dAdapter
from ais.pipeline import recompute_with_edits, run_part
from ais.spec import SpecEditError, SpecGateError


def _checks(run) -> dict[str, CheckResult]:
    return {c["id"]: CheckResult.from_dict(c) for c in run.checks}


@pytest.mark.parametrize(
    "part,nominal_bbox,n_holes,hole_diameters",
    [
        ("P01", [100.0, 60.0, 8.0], 4, [6.0, 6.0, 6.0, 6.0]),
        ("P02", [80.0, 50.0, 60.0], 4, [5.0, 5.0, 5.0, 5.0]),
        ("P03", [120.0, 120.0, 12.0], 7, [10.0, 10.0, 10.0, 10.0, 10.0, 10.0, 40.0]),
    ],
)
def test_reference_part_full_deterministic_loop(part, nominal_bbox, n_holes, hole_diameters, part_runs):
    run = part_runs[part]
    assert run.passed is True, f"{part} failed: {run.gate_fail_ids()} {run.build.get('message')}"
    assert run.llm_calls == 0
    assert run.build["ok"] is True
    assert run.step_validation["ok"] and run.stl_validation["ok"]

    m = run.measurement
    # C1 hard flags from the STEP re-read
    assert m["solid_count"] == 1
    assert m["shape_valid"] is True
    assert m["shells_manifold"] is True
    assert m["volume"] > 0
    assert run.stl_validation["details"]["watertight"] is True
    assert run.stl_validation["details"]["winding_consistent"] is True

    checks = _checks(run)
    assert all_gates_pass(list(checks.values()))
    assert checks["C1"].status == "pass"
    assert checks["C2"].status == "pass"
    assert checks["C3"].status == "pass"
    assert checks["C4"].status == "pass"
    assert checks["C3"].approximate is False

    # C2/C3: bbox deviation ≤ 0.01 mm on every axis
    for i in range(3):
        assert abs(m["bbox_size"][i] - nominal_bbox[i]) <= 0.01
    assert checks["C3"].details["max_delta"] <= 0.01

    # C4: hole count + diameters from merged cylinder faces, within 0.01 mm
    assert len(m["holes"]) == n_holes
    assert sorted(round(h["diameter"], 4) for h in m["holes"]) == pytest.approx(sorted(hole_diameters), abs=0.01)
    assert checks["C4"].details["mismatches"] == []
    assert checks["C5"].status == "not_applicable"
    assert checks["C5-approx"].status == "warning" and checks["C5-approx"].approximate is True


def test_p01_fillet_and_hole_positions_measured(part_runs):
    m = part_runs["P01"].measurement
    # 4 corner fillet faces radius 5
    assert m["fillet_face_count"] == 4
    assert all(abs(r - 5.0) <= 0.01 for r in m["fillet_radii"])
    # hole centres relative to bbox min corner are inset 10 mm
    corners = sorted((round(h["center"][0] + 50, 3), round(h["center"][1] + 30, 3)) for h in m["holes"])
    assert corners == [(10.0, 10.0), (10.0, 50.0), (90.0, 10.0), (90.0, 50.0)]


def test_p02_holes_on_both_axes(part_runs):
    m = part_runs["P02"].measurement
    axes = sorted(h["axis_name"] for h in m["holes"])
    assert axes == ["y", "y", "z", "z"]
    z_holes = sorted((round(h["center"][0], 3), round(h["center"][1], 3)) for h in m["holes"] if h["axis_name"] == "z")
    y_holes = sorted((round(h["center"][0], 3), round(h["center"][2], 3)) for h in m["holes"] if h["axis_name"] == "y")
    assert z_holes == [(20.0, 25.0), (60.0, 25.0)]
    assert y_holes == [(20.0, 35.0), (60.0, 35.0)]


def test_p03_bolt_circle_and_bore(part_runs):
    m = part_runs["P03"].measurement
    bolts = [h for h in m["holes"] if abs(h["diameter"] - 10.0) <= 0.01]
    bore = [h for h in m["holes"] if abs(h["diameter"] - 40.0) <= 0.01]
    assert len(bolts) == 6 and len(bore) == 1
    for h in bolts:
        r = math.hypot(h["center"][0], h["center"][1])
        assert abs(r - 45.0) <= 0.01  # PCD 90 -> radius 45
    assert math.hypot(bore[0]["center"][0], bore[0]["center"][1]) <= 0.01


def _forbid_llm(monkeypatch):
    from ais.llm import LLMClient

    def _boom(*args, **kwargs):
        raise AssertionError("LLM must not be called in deterministic parameter recompute")

    monkeypatch.setattr(LLMClient, "chat", _boom)
    monkeypatch.setattr(LLMClient, "generate_json", _boom)


def test_param_edit_p01_hole_d_then_length_zero_llm(tmp_path, sandbox_config, monkeypatch):
    _forbid_llm(monkeypatch)
    spec, script = load_part("P01")

    res1 = recompute_with_edits(spec, script, {"hole_d": 8}, artifact_dir=tmp_path / "e1", sandbox_config=sandbox_config)
    assert res1.passed is True, res1.gate_fail_ids()
    assert res1.llm_calls == 0
    assert res1.edits_applied == {"hole_d": 8}
    m1 = res1.measurement
    assert all(abs(h["diameter"] - 8.0) <= 0.01 for h in m1["holes"])
    assert len(m1["holes"]) == 4

    res2 = recompute_with_edits(spec, script, {"length": 120}, artifact_dir=tmp_path / "e2", sandbox_config=sandbox_config)
    assert res2.passed is True, res2.gate_fail_ids()
    assert res2.llm_calls == 0
    assert abs(res2.measurement["bbox_size"][0] - 120.0) <= 0.01
    # edited parameter written back into the new spec (original spec unchanged)
    assert next(p for p in res2.spec["parameters"] if p["name"] == "length")["value"] == 120
    assert next(p for p in spec["parameters"] if p["name"] == "length")["value"] == 100


def test_param_edit_p02_hole_d_zero_llm(tmp_path, sandbox_config, monkeypatch):
    _forbid_llm(monkeypatch)
    spec, script = load_part("P02")
    res = recompute_with_edits(spec, script, {"hole_d": 6}, artifact_dir=tmp_path / "e", sandbox_config=sandbox_config)
    assert res.passed is True, res.gate_fail_ids()
    assert res.llm_calls == 0
    assert len(res.measurement["holes"]) == 4
    assert all(abs(h["diameter"] - 6.0) <= 0.01 for h in res.measurement["holes"])


def test_param_edit_p03_bolt_pcd_and_thickness_zero_llm(tmp_path, sandbox_config, monkeypatch):
    _forbid_llm(monkeypatch)
    spec, script = load_part("P03")

    res1 = recompute_with_edits(spec, script, {"bolt_pcd": 96}, artifact_dir=tmp_path / "e1", sandbox_config=sandbox_config)
    assert res1.passed is True, res1.gate_fail_ids()
    bolts = [h for h in res1.measurement["holes"] if abs(h["diameter"] - 10.0) <= 0.01]
    assert len(bolts) == 6
    for h in bolts:
        assert abs(math.hypot(h["center"][0], h["center"][1]) - 48.0) <= 0.01

    res2 = recompute_with_edits(spec, script, {"thickness": 16}, artifact_dir=tmp_path / "e2", sandbox_config=sandbox_config)
    assert res2.passed is True, res2.gate_fail_ids()
    assert abs(res2.measurement["bbox_size"][2] - 16.0) <= 0.01


def test_invalid_edit_rejected_before_any_sandbox_run(tmp_path, sandbox_config):
    spec, script = load_part("P01")

    class SpyAdapter(Build123dAdapter):
        def build(self, *a, **kw):
            raise AssertionError("sandbox must not run when the edited PartSpec is invalid")

    spy = SpyAdapter(sandbox_config)
    with pytest.raises(SpecEditError) as ei:
        recompute_with_edits(spec, script, {"hole_inset": 30}, artifact_dir=tmp_path / "x", adapter=spy)
    assert "HOLE_OUT_OF_BOUNDS" in ei.value.error_codes

    with pytest.raises(SpecEditError) as ei2:
        recompute_with_edits(spec, script, {"hole_d": 999}, artifact_dir=tmp_path / "y", adapter=spy)
    assert "VALUE_OUT_OF_RANGE" in ei2.value.error_codes


def test_blocked_critical_ai_default_blocks_codegen_before_sandbox(tmp_path, sandbox_config):
    spec = copy.deepcopy(load_spec("P01"))
    for p in spec["parameters"]:
        if p["name"] == "hole_inset":
            p["source"] = "ai_default"
            p["confirmed"] = False
            p["criticality"] = "critical"
    spec["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "hole_inset",
            "question": "孔中心距两边是否取 10 mm？",
            "blocking": True,
            "status": "open",
        }
    ]

    class SpyAdapter(Build123dAdapter):
        def build(self, *a, **kw):
            raise AssertionError("codegen/sandbox must not run while codegen is blocked")

    _, script = load_part("P01")
    with pytest.raises(SpecGateError):
        run_part(spec, script, adapter=SpyAdapter(sandbox_config), artifact_dir=tmp_path / "b")


def test_checks_use_recomputed_measurement_for_c5_approx(part_runs):
    # sanity: running checks on the stored measurement reproduces the same hard-gate result
    run = part_runs["P01"]
    m = MeasurementReport.from_dict(copy.deepcopy(run.measurement))
    from ais.engines.base import ValidationReport

    stl_val = ValidationReport(**run.stl_validation)
    checks = run_checks(run.spec, m, stl_path=run.build["stl_path"], stl_validation=stl_val, model_volume=run.build["model_volume"])
    assert all_gates_pass(checks)
    assert any(c.id == "C5-approx" and c.approximate and c.severity == "warning" for c in checks)
