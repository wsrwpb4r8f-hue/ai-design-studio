"""Public 10-part deterministic regression suite (P01–P10).

IMPORTANT: P01–P10 are HAND-WRITTEN PartSpec + build123d scripts used as a
DETERMINISTIC PIPELINE REGRESSION (sandbox -> build123d 0.15.0 -> STEP/STL ->
B-rep re-read -> hardcoded C1–C5 gates, tolerance 0.01 mm). They are NOT an LLM
benchmark score and say nothing about first-pass / post-repair rates.
"""

from __future__ import annotations

import copy
import json

import pytest
from conftest import PARTS_DIR, SCRIPTS_DIR, load_part, load_spec

from ais.checks.assertions import all_gates_pass
from ais.engines.base import CheckResult
from ais.pipeline import run_part
from ais.spec import apply_parameter_edits, validate_spec

PART_IDS = [f"P{i:02d}" for i in range(1, 11)]

NOMINAL = {
    "P01": {"bbox": [100.0, 60.0, 8.0], "holes": 4, "diameters": [6.0] * 4},
    "P02": {"bbox": [80.0, 50.0, 60.0], "holes": 4, "diameters": [5.0] * 4},
    "P03": {"bbox": [120.0, 120.0, 12.0], "holes": 7, "diameters": [10.0] * 6 + [40.0]},
    "P04": {"bbox": [120.0, 80.0, 40.0], "holes": 4, "diameters": [4.0] * 4},
    "P05": {"bbox": [100.0, 20.0, 20.0], "holes": 0, "diameters": []},
    "P06": {"bbox": [80.0, 80.0, 10.0], "holes": 5, "diameters": [8.0] * 4 + [20.0]},
    "P07": {"bbox": [45.0, 45.0, 40.0], "holes": 1, "diameters": [18.0]},
    "P08": {"bbox": [80.0, 40.0, 20.0], "holes": 4, "diameters": [6.0] * 4},
    "P09": {"bbox": [60.0, 60.0, 25.0], "holes": 0, "diameters": []},
    "P10": {"bbox": [100.0, 50.0, 10.0], "holes": 2, "diameters": [6.6, 6.6]},
}


@pytest.fixture(scope="session")
def ten_part_runs(part_runs, tmp_path_factory, sandbox_config):
    """Run P01–P10 once per session (P01–P03 come from the shared fixture)."""
    out = dict(part_runs)
    for name in PART_IDS[3:]:
        spec, script = load_part(name)
        adir = tmp_path_factory.mktemp(f"run-{name}")
        out[name] = run_part(spec, script, artifact_dir=adir, sandbox_config=sandbox_config)
    return out


def _checks(run) -> dict[str, CheckResult]:
    return {c["id"]: CheckResult.from_dict(c) for c in run.checks}


def test_public_10_parts_raw_count_all_pass(ten_part_runs):
    results = {pid: ten_part_runs[pid] for pid in PART_IDS}
    passed = sum(1 for r in results.values() if r.passed)
    failures = {pid: (r.gate_fail_ids(), r.build.get("error_code"), r.build.get("message")) for pid, r in results.items() if not r.passed}
    print(f"PUBLIC_10_PARTS_DETERMINISTIC: {passed}/{len(PART_IDS)} passed (0 LLM calls; NOT an LLM benchmark score)")
    assert passed == 10 and not failures, f"public 10-part raw count {passed}/10; failures={failures}"
    for pid, r in results.items():
        assert r.llm_calls == 0
        assert r.build["ok"] is True
        assert r.step_validation["ok"] is True
        assert r.stl_validation["ok"] is True


@pytest.mark.parametrize("part", PART_IDS)
def test_each_part_hard_gates_c1_to_c5_within_0p01mm(part, ten_part_runs):
    run = ten_part_runs[part]
    nom = NOMINAL[part]
    assert run.passed is True, f"{part} failed: {run.gate_fail_ids()} {run.build.get('message')}"

    m = run.measurement
    # C1 hard flags from the STEP re-read (never is_closed)
    assert m["solid_count"] == 1
    assert m["shape_valid"] is True
    assert m["shells_manifold"] is True
    assert m["volume"] > 0
    stl = run.stl_validation["details"]
    assert stl["watertight"] is True and stl["winding_consistent"] is True

    checks = _checks(run)
    assert all_gates_pass(list(checks.values()))
    assert checks["C1"].status == "pass"
    assert checks["C2"].status == "pass"
    assert checks["C3"].status == "pass"
    assert checks["C4"].status == "pass"
    assert checks["C5"].status in ("pass", "not_applicable")
    assert checks["C5-approx"].status == "warning" and checks["C5-approx"].approximate is True

    # C2/C3: bbox deviation <= 0.01 mm on every axis
    for i in range(3):
        assert abs(m["bbox_size"][i] - nom["bbox"][i]) <= 0.01
    assert checks["C3"].details["max_delta"] <= 0.01
    assert checks["C3"].approximate is False
    assert checks["C4"].details["mismatches"] == []

    # C4: hole count + diameters from the B-rep re-read (<= 0.01 mm)
    assert len(m["holes"]) == nom["holes"]
    assert sorted(round(h["diameter"], 4) for h in m["holes"]) == pytest.approx(sorted(nom["diameters"]), abs=0.01)


def test_p04_enclosure_declared_wall_c5_gate_exact(ten_part_runs):
    run = ten_part_runs["P04"]
    checks = _checks(run)
    assert checks["C5"].status == "pass"
    assert checks["C5"].expected == 3.0
    assert abs(checks["C5"].actual - 3.0) <= 0.01
    assert checks["C5"].details["measured"] == pytest.approx(3.0, abs=0.01)
    # bottom holes insets 10 mm from edges
    corners = sorted((round(h["center"][0] + 60, 3), round(h["center"][1] + 40, 3)) for h in run.measurement["holes"])
    assert corners == [(10.0, 10.0), (10.0, 70.0), (110.0, 10.0), (110.0, 70.0)]


def test_p05_stepped_shaft_bbox_and_bosses(ten_part_runs):
    run = ten_part_runs["P05"]
    m = run.measurement
    assert [round(x, 3) for x in m["bbox_size"]] == [100.0, 20.0, 20.0]
    assert len(m["holes"]) == 0
    bosses = sorted(round(b["diameter"], 2) for b in m["bosses"])
    assert bosses == [12.0, 12.0, 20.0]
    # analytic N/A for multi-body shaft -> C2 falls back to STEP-vs-model sanity
    c2 = _checks(run)["C2"]
    assert c2.actual["volume_check"]["mode"] == "sanity"
    assert c2.actual["volume_check"]["rel_error"] <= 1e-6


def test_p06_disk_bolt_circle(ten_part_runs):
    m = ten_part_runs["P06"].measurement
    bolts = [h for h in m["holes"] if abs(h["diameter"] - 8.0) <= 0.01]
    bore = [h for h in m["holes"] if abs(h["diameter"] - 20.0) <= 0.01]
    assert len(bolts) == 4 and len(bore) == 1
    for h in bolts:
        assert abs((h["center"][0] ** 2 + h["center"][1] ** 2) ** 0.5 - 30.0) <= 0.01  # PCD 60 -> R30
    assert (bore[0]["center"][0] ** 2 + bore[0]["center"][1] ** 2) ** 0.5 <= 0.01


def test_p07_flanged_bushing_bore_and_flange(ten_part_runs):
    run = ten_part_runs["P07"]
    m = run.measurement
    assert [round(x, 3) for x in m["bbox_size"]] == [45.0, 45.0, 40.0]
    assert len(m["holes"]) == 1 and abs(m["holes"][0]["diameter"] - 18.0) <= 0.01
    assert sorted(round(b["diameter"], 2) for b in m["bosses"]) == [30.0, 45.0]
    # analytic N/A (2 bodies) -> sanity volume
    assert _checks(run)["C2"].actual["volume_check"]["mode"] == "sanity"


def test_p08_bridge_block_slot_volume(ten_part_runs):
    run = ten_part_runs["P08"]
    c2 = _checks(run)["C2"]
    assert c2.actual["volume_check"]["mode"] == "analytic"
    assert c2.actual["volume_check"]["rel_error"] <= 1e-6  # 80*40*20 - 20*20*20 - 4*pi*9*20
    expected = 80 * 40 * 20 - 20 * 20 * 20 - 4 * 3.141592653589793 * 9 * 20
    assert abs(run.measurement["volume"] - expected) / expected <= 0.005
    holes = sorted((round(h["center"][0], 2), round(h["center"][1], 2)) for h in run.measurement["holes"])
    assert holes == [(10.0, 10.0), (10.0, 30.0), (70.0, 10.0), (70.0, 30.0)]


def test_p09_heat_sink_volume_and_bbox(ten_part_runs):
    run = ten_part_runs["P09"]
    c2 = _checks(run)["C2"]
    assert c2.actual["volume_check"]["mode"] == "analytic"
    assert c2.actual["volume_check"]["rel_error"] <= 0.005
    # 60*60*5 + 5*(60*2*20) = 30,000 mm3 exactly
    assert run.measurement["volume"] == pytest.approx(30000.0, rel=0.005)
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [60.0, 60.0, 25.0]


def test_p10_counterbored_plate(ten_part_runs):
    m = ten_part_runs["P10"].measurement
    assert len(m["holes"]) == 2
    for h in m["holes"]:
        assert abs(h["diameter"] - 6.6) <= 0.01
        assert h["counterbore"] is not None
        assert abs(h["counterbore"]["diameter"] - 11.0) <= 0.01
        assert abs(h["counterbore"]["depth"] - 4.0) <= 0.01
    centers = sorted((round(h["center"][0], 2), round(h["center"][1], 2)) for h in m["holes"])
    assert centers == [(25.0, 25.0), (75.0, 25.0)]


def test_all_10_specs_validate_structure_semantic_and_prompts_present():
    prompts = json.loads((PARTS_DIR / "prompts.json").read_text(encoding="utf-8"))
    assert prompts["prompt_version"] == "m5-v1"
    assert sorted(prompts["prompts"].keys()) == PART_IDS
    for pid in PART_IDS:
        spec = load_spec(pid)
        structural, sem = validate_spec(spec)
        assert structural == [], f"{pid}: {structural[:2]}"
        assert sem.ok, f"{pid}: {sem.error_codes()}"
        assert sem.blocks_codegen is False
        assert prompts["prompts"][pid].strip()
        assert (SCRIPTS_DIR / f"{pid}.py").is_file()


def test_all_10_scripts_define_params_build_and_never_use_is_closed():
    for pid in PART_IDS:
        script = (SCRIPTS_DIR / f"{pid}.py").read_text(encoding="utf-8")
        assert "PARAMS" in script and "def build(params)" in script
        assert "is_closed" not in script
        assert "export_step" not in script and "export_stl" not in script
        # every parameter in the PartSpec is used by the script (slider-editable)
        spec = load_spec(pid)
        for p in spec["parameters"]:
            assert p["name"] in script, f"{pid}: parameter {p['name']} unused by script"


def test_param_edits_file_covers_10_parts_with_at_least_2_valid_groups_each():
    doc = json.loads((PARTS_DIR / "param_edits.json").read_text(encoding="utf-8"))
    assert sorted(doc["parts"].keys()) == PART_IDS
    total = 0
    for pid, groups in doc["parts"].items():
        assert len(groups) >= 2, f"{pid} has <2 param edit groups"
        spec = load_spec(pid)
        names = {p["name"] for p in spec["parameters"]}
        for g in groups:
            total += 1
            assert g["edits"], f"{pid} empty edits"
            assert set(g["edits"]).issubset(names), f"{pid}: unknown edit param {set(g['edits']) - names}"
            # validates range + geometric constraints (S1–S12) WITHOUT running geometry
            edited = apply_parameter_edits(copy.deepcopy(spec), g["edits"])
            st, sem = validate_spec(edited)
            assert st == [] and sem.ok and not sem.blocks_codegen, f"{g['id']} invalid: {st[:1]} {sem.error_codes()}"
    assert total == 20


def test_c1_gate_does_not_reference_is_closed_in_code():
    # AST-level assertion: the C1 assertion function never calls is_closed
    import ast

    for rel in ("ais/checks/assertions.py", "ais/engines/build123d_adapter.py"):
        tree = ast.parse((PARTS_DIR.parents[1] / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr != "is_closed", f"{rel} references .is_closed"
            if isinstance(node, ast.Name):
                assert node.id != "is_closed", f"{rel} references is_closed"
