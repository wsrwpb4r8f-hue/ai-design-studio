"""Synthetic composite fixtures S1–S3: deterministic pipeline regression.

These are HAND-WRITTEN PartSpec + build123d scripts (0 LLM calls) living in
``tests/synthetic/`` — NOT part of the public 10-part ``tests/parts/``
denominator and NOT an LLM benchmark score.

Covered:
  * PartSpec structural + S1–S12 semantic validation of S1–S3.
  * 3/3 raw count through sandbox -> build123d -> STEP/STL -> B-rep -> C1–C5.
  * Bbox / hole / counterbore facts and exact analytical volume error < 0.5 %
    (``S3`` C2 runs in ``analytic`` mode and exercises the axis-aware Y-hole
    cut length; ``S1``/``S2`` are multi-body and use the C2 sanity mode).
  * 6 deterministic parameter-edit groups (2 per part, 0 LLM calls).
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from ais.checks.assertions import all_gates_pass
from ais.engines.base import CheckResult
from ais.pipeline import recompute_with_edits, run_part
from ais.spec import apply_parameter_edits, validate_spec

SYN_DIR = Path(__file__).resolve().parent
SYN_SCRIPTS_DIR = SYN_DIR / "scripts"
PART_IDS = ("S1", "S2", "S3")


def _load(pid: str) -> tuple[dict, str]:
    spec = json.loads((SYN_DIR / f"{pid}.json").read_text(encoding="utf-8"))
    script = (SYN_SCRIPTS_DIR / f"{pid}.py").read_text(encoding="utf-8")
    return spec, script


def _pmap(spec: dict) -> dict[str, float]:
    return {p["name"]: float(p["value"]) for p in spec["parameters"]}


def exact_volume(pid: str, spec: dict) -> float:
    """Independent closed-form nominal volume for each synthetic fixture."""
    p = _pmap(spec)
    if pid == "S1":
        total_h = p["base_thickness"] + p["boss_height"]
        return (
            p["length"] * p["width"] * p["base_thickness"]
            + p["boss_length"] * p["boss_width"] * p["boss_height"]
            - math.pi * (p["bore_d"] / 2.0) ** 2 * total_h
            - 4.0 * math.pi * (p["hole_d"] / 2.0) ** 2 * p["base_thickness"]
        )
    if pid == "S2":
        return (
            math.pi * ((p["outer_d"] / 2.0) ** 2 - (p["bore_d"] / 2.0) ** 2) * p["base_thickness"]
            + math.pi * ((p["boss_d"] / 2.0) ** 2 - (p["bore_d"] / 2.0) ** 2) * p["boss_height"]
            - 6.0 * math.pi * (p["bolt_d"] / 2.0) ** 2 * p["base_thickness"]
        )
    if pid == "S3":
        return (
            p["length"] * p["width"] * p["height"]
            - 2.0
            * (
                math.pi * (p["hole_d"] / 2.0) ** 2 * (p["height"] - p["cb_depth"])
                + math.pi * (p["cb_d"] / 2.0) ** 2 * p["cb_depth"]
            )
            - math.pi * (p["side_hole_d"] / 2.0) ** 2 * p["width"]
        )
    raise KeyError(pid)


@pytest.fixture(scope="session")
def synthetic_runs(tmp_path_factory, sandbox_config):
    from ais.pipeline import run_part as _run_part

    out = {}
    for pid in PART_IDS:
        spec, script = _load(pid)
        adir = tmp_path_factory.mktemp(f"syn-run-{pid}")
        out[pid] = _run_part(spec, script, artifact_dir=adir, sandbox_config=sandbox_config)
    return out


def _checks(run) -> dict[str, CheckResult]:
    return {c["id"]: CheckResult.from_dict(c) for c in run.checks}


def test_synthetic_specs_validate_structure_and_semantics():
    for pid in PART_IDS:
        spec, _ = _load(pid)
        structural, sem = validate_spec(spec)
        assert structural == [], f"{pid}: {structural[:2]}"
        assert sem.ok, f"{pid}: {sem.error_codes()}"
        assert sem.blocks_codegen is False
        assert "OPEN_QUESTION_ON_CONFIRMED_PARAM" not in sem.warning_codes()


def test_synthetic_scripts_define_params_build_and_use_every_parameter():
    for pid in PART_IDS:
        spec, script = _load(pid)
        assert "PARAMS" in script and "def build(params)" in script
        assert "is_closed" not in script
        assert "export_step" not in script and "export_stl" not in script
        for p in spec["parameters"]:
            assert p["name"] in script, f"{pid}: parameter {p['name']} unused by script"


def test_synthetic_raw_count_3_of_3_all_pass(synthetic_runs):
    passed = sum(1 for pid in PART_IDS if synthetic_runs[pid].passed)
    failures = {
        pid: (synthetic_runs[pid].gate_fail_ids(), synthetic_runs[pid].build.get("error_code"))
        for pid in PART_IDS
        if not synthetic_runs[pid].passed
    }
    print(f"SYNTHETIC_3_PARTS_DETERMINISTIC: {passed}/{len(PART_IDS)} passed (0 LLM calls; NOT an LLM benchmark score)")
    assert passed == 3 and not failures, f"synthetic raw count {passed}/3; failures={failures}"
    for pid in PART_IDS:
        r = synthetic_runs[pid]
        assert r.llm_calls == 0
        assert r.build["ok"] is True
        assert r.step_validation["ok"] is True
        assert r.stl_validation["ok"] is True


@pytest.mark.parametrize("pid", PART_IDS)
def test_each_synthetic_part_c1_to_c5_within_tolerance(pid, synthetic_runs):
    run = synthetic_runs[pid]
    assert run.passed is True, f"{pid} failed: {run.gate_fail_ids()} {run.build.get('message')}"
    checks = _checks(run)
    assert all_gates_pass(list(checks.values()))
    assert checks["C1"].status == "pass"
    assert checks["C2"].status == "pass"
    assert checks["C3"].status == "pass"
    assert checks["C4"].status == "pass"
    assert checks["C5"].status == "not_applicable"
    assert checks["C5-approx"].status == "warning" and checks["C5-approx"].approximate is True

    m = run.measurement
    assert m["solid_count"] == 1
    assert m["shape_valid"] is True
    assert m["shells_manifold"] is True
    assert m["volume"] > 0
    stl = run.stl_validation["details"]
    assert stl["watertight"] is True and stl["winding_consistent"] is True
    assert checks["C3"].details["max_delta"] <= 0.01
    assert checks["C3"].approximate is False
    assert checks["C4"].details["mismatches"] == []


@pytest.mark.parametrize("pid", PART_IDS)
def test_each_synthetic_volume_matches_exact_geometry(pid, synthetic_runs):
    run = synthetic_runs[pid]
    spec, _ = _load(pid)
    expected = exact_volume(pid, spec)
    rel = abs(run.measurement["volume"] - expected) / expected
    print(f"{pid} volume: measured={run.measurement['volume']:.4f} exact={expected:.4f} rel_error={rel:.3e}")
    assert rel <= 0.005, f"{pid} exact-volume relative error {rel:.6f} > 0.005"
    c2 = _checks(run)["C2"]
    mode = c2.actual["volume_check"]["mode"]
    if pid == "S3":
        # Single box base + axis-aware analytic formula: exact analytic mode.
        assert mode == "analytic"
        assert c2.actual["volume_check"]["rel_error"] <= 1e-6
    else:
        # Multi-body junction (two boxes / two stacked tubes): C2 sanity mode.
        assert mode == "sanity"
        assert c2.actual["volume_check"]["rel_error"] <= 1e-6


def test_s1_boss_mounting_plate_bbox_and_holes(synthetic_runs):
    run = synthetic_runs["S1"]
    m = run.measurement
    assert [round(x, 3) for x in m["bbox_size"]] == [80.0, 60.0, 23.0]
    assert len(m["holes"]) == 5
    assert all(h["axis_name"] == "z" for h in m["holes"])
    assert sorted(round(h["diameter"], 4) for h in m["holes"]) == [6.0, 6.0, 6.0, 6.0, 12.0]
    corners = sorted(
        (round(h["center"][0], 3), round(h["center"][1], 3)) for h in m["holes"] if abs(h["diameter"] - 6.0) <= 0.01
    )
    assert corners == [(10.0, 10.0), (10.0, 50.0), (70.0, 10.0), (70.0, 50.0)]
    bore = [h for h in m["holes"] if abs(h["diameter"] - 12.0) <= 0.01]
    assert len(bore) == 1
    assert (round(bore[0]["center"][0], 3), round(bore[0]["center"][1], 3)) == (40.0, 30.0)
    # multi-box envelope records the conservative stacked-Z assumption explicitly
    env_codes = [a["code"] for a in _checks(run)["C2"].details["envelope_assumptions"]]
    assert "MULTI_BOX_Z_STACKED" in env_codes


def test_s2_stepped_flange_bbox_bosses_and_bolt_circle(synthetic_runs):
    run = synthetic_runs["S2"]
    m = run.measurement
    assert [round(x, 3) for x in m["bbox_size"]] == [90.0, 90.0, 22.0]
    assert len(m["holes"]) == 7
    assert all(h["axis_name"] == "z" for h in m["holes"])
    bolts = [h for h in m["holes"] if abs(h["diameter"] - 7.0) <= 0.01]
    bore = [h for h in m["holes"] if abs(h["diameter"] - 24.0) <= 0.01]
    assert len(bolts) == 6 and len(bore) == 1
    assert math.hypot(bore[0]["center"][0], bore[0]["center"][1]) <= 0.01
    for h in bolts:
        assert abs(math.hypot(h["center"][0], h["center"][1]) - 36.0) <= 0.01
    # 0° start: exactly one bolt at (+36, 0) and one at (-36, 0)
    centres = sorted((round(h["center"][0], 2), round(h["center"][1], 2)) for h in bolts)
    assert centres[0] == (-36.0, 0.0) and centres[-1] == (36.0, 0.0)
    assert sorted(round(b["diameter"], 2) for b in m["bosses"]) == [60.0, 90.0]
    assert _checks(run)["C3"].status == "pass"


def test_s3_counterbore_and_side_hole_axis_aware_volume(synthetic_runs):
    run = synthetic_runs["S3"]
    m = run.measurement
    assert [round(x, 3) for x in m["bbox_size"]] == [60.0, 40.0, 12.0]
    assert len(m["holes"]) == 3
    cb_holes = [h for h in m["holes"] if abs(h["diameter"] - 5.0) <= 0.01]
    side_holes = [h for h in m["holes"] if h["axis_name"] == "y"]
    assert len(cb_holes) == 2 and len(side_holes) == 1
    for h in cb_holes:
        assert h["axis_name"] == "z"
        assert h["counterbore"] is not None
        assert abs(h["counterbore"]["diameter"] - 9.0) <= 0.01
        assert abs(h["counterbore"]["depth"] - 3.0) <= 0.01
    assert sorted((round(h["center"][0], 2), round(h["center"][1], 2)) for h in cb_holes) == [(12.0, 20.0), (48.0, 20.0)]
    side = side_holes[0]
    assert abs(side["diameter"] - 4.0) <= 0.01
    assert abs(side["center"][0] - 30.0) <= 0.01 and abs(side["center"][2] - 8.0) <= 0.01
    # The Y-axis hole removes pi*r^2 * width (40), not * height (12); the
    # analytic volume must use the width and land inside the C2 0.5% gate.
    c2 = _checks(run)["C2"]
    assert c2.actual["volume_check"]["mode"] == "analytic"
    assert c2.actual["volume_check"]["rel_error"] <= 1e-6
    spec, _ = _load("S3")
    p = _pmap(spec)
    naive_wrong = p["length"] * p["width"] * p["height"] - 2.0 * (
        math.pi * (p["hole_d"] / 2.0) ** 2 * (p["height"] - p["cb_depth"]) + math.pi * (p["cb_d"] / 2.0) ** 2 * p["cb_depth"]
    ) - math.pi * (p["side_hole_d"] / 2.0) ** 2 * p["height"]
    assert abs(m["volume"] - naive_wrong) / naive_wrong > 0.005  # old H-based formula would miss the 0.5% gate


def test_synthetic_param_edits_file_has_2_groups_per_part_and_valid_edits():
    doc = json.loads((SYN_DIR / "param_edits.json").read_text(encoding="utf-8"))
    assert sorted(doc["parts"].keys()) == list(PART_IDS)
    total = 0
    for pid, groups in doc["parts"].items():
        assert len(groups) == 2
        spec, _ = _load(pid)
        names = {p["name"] for p in spec["parameters"]}
        for g in groups:
            total += 1
            assert g["edits"]
            assert set(g["edits"]).issubset(names), f"{pid}: unknown edit param {set(g['edits']) - names}"
            edited = apply_parameter_edits(spec, g["edits"])
            st, sem = validate_spec(edited)
            assert st == [] and sem.ok and not sem.blocks_codegen, f"{g['id']} invalid: {st[:1]} {sem.error_codes()}"
    assert total == 6


@pytest.fixture(scope="session")
def synthetic_edit_runs(tmp_path_factory, sandbox_config):
    """Run the 6 parameter-edit groups once per session with LLM calls forbidden."""
    from ais.llm import LLMClient

    def _boom(*args, **kwargs):
        raise AssertionError("LLM must not be called in deterministic synthetic parameter-edit recompute")

    orig_chat, orig_gen = LLMClient.chat, LLMClient.generate_json
    LLMClient.chat, LLMClient.generate_json = _boom, _boom
    try:
        doc = json.loads((SYN_DIR / "param_edits.json").read_text(encoding="utf-8"))
        out = {}
        for pid in PART_IDS:
            spec, script = _load(pid)
            for g in doc["parts"][pid]:
                adir = tmp_path_factory.mktemp(f"syn-edit-{g['id']}")
                res = recompute_with_edits(spec, script, g["edits"], artifact_dir=adir, sandbox_config=sandbox_config)
                out[g["id"]] = (res, g, pid, spec)
        return out
    finally:
        LLMClient.chat, LLMClient.generate_json = orig_chat, orig_gen


def test_synthetic_param_edits_recompute_6_of_6_zero_llm(synthetic_edit_runs):
    passed = 0
    total = 0
    for gid, (res, g, pid, spec) in synthetic_edit_runs.items():
        total += 1
        assert res.passed is True, f"{gid} failed: {res.gate_fail_ids()} {res.build.get('message')}"
        assert res.llm_calls == 0
        assert res.gate_fail_ids() == []
        checks = _checks(res)
        for cid in ("C1", "C3", "C4"):
            assert checks[cid].status == "pass", f"{gid} {cid}={checks[cid].status}"
        assert checks["C2"].status == "pass"
        assert checks["C5"].status == "not_applicable"
        assert checks["C3"].details["max_delta"] <= 0.01
        # exact volume error < 0.5% against the edited parameters
        edited = apply_parameter_edits(spec, g["edits"])
        expected = exact_volume(pid, edited)
        rel = abs(res.measurement["volume"] - expected) / expected
        assert rel <= 0.005, f"{gid} exact-volume relative error {rel:.6f} > 0.005"
        passed += 1
    print(f"SYNTHETIC_PARAM_EDITS: {passed}/{total} passed (0 LLM calls)")
    assert total == 6 and passed == 6


def test_synthetic_param_edits_reflect_in_measurements(synthetic_edit_runs):
    results = {gid: res for gid, (res, _g, _pid, _spec) in synthetic_edit_runs.items()}

    # S1-E1: corner holes Ø8 inset 12
    m = results["S1-E1"].measurement
    corners = [h for h in m["holes"] if abs(h["diameter"] - 8.0) <= 0.01]
    assert len(corners) == 4
    assert sorted((round(h["center"][0], 2), round(h["center"][1], 2)) for h in corners) == [
        (12.0, 12.0),
        (12.0, 48.0),
        (68.0, 12.0),
        (68.0, 48.0),
    ]
    # S1-E2: total height 10 + 20 = 30
    assert [round(x, 3) for x in results["S1-E2"].measurement["bbox_size"]] == [80.0, 60.0, 30.0]

    # S2-E1: bolts Ø8 on PCD 78 -> R39
    bolts = [h for h in results["S2-E1"].measurement["holes"] if abs(h["diameter"] - 8.0) <= 0.01]
    assert len(bolts) == 6
    for h in bolts:
        assert abs(math.hypot(h["center"][0], h["center"][1]) - 39.0) <= 0.01
    # S2-E2: outer Ø100, height 12 + 12 = 24
    m2 = results["S2-E2"].measurement
    assert [round(x, 3) for x in m2["bbox_size"]] == [100.0, 100.0, 24.0]
    assert sorted(round(b["diameter"], 2) for b in m2["bosses"]) == [60.0, 100.0]

    # S3-E1: Ø6 through with Ø10 x 4 counterbore
    m3 = results["S3-E1"].measurement
    cb_holes = [h for h in m3["holes"] if h["axis_name"] == "z"]
    assert len(cb_holes) == 2
    for h in cb_holes:
        assert abs(h["diameter"] - 6.0) <= 0.01
        assert abs(h["counterbore"]["diameter"] - 10.0) <= 0.01
        assert abs(h["counterbore"]["depth"] - 4.0) <= 0.01
    assert _checks(results["S3-E1"])["C2"].actual["volume_check"]["mode"] == "analytic"
    # S3-E2: height 15, side hole Ø5 at z=10
    m4 = results["S3-E2"].measurement
    assert [round(x, 3) for x in m4["bbox_size"]] == [60.0, 40.0, 15.0]
    side = [h for h in m4["holes"] if h["axis_name"] == "y"]
    assert len(side) == 1
    assert abs(side[0]["diameter"] - 5.0) <= 0.01 and abs(side[0]["center"][2] - 10.0) <= 0.01
    assert _checks(results["S3-E2"])["C2"].actual["volume_check"]["mode"] == "analytic"
