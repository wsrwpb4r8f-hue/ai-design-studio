"""Deterministic 0-LLM parameter-edit test suite — public 10 parts, >=2 groups each (20 total).

Scoring is SEPARATE from LLM first-pass/post-repair rates (docs/ROADMAP.md §3.6).
The raw-count report is printed and asserted: ``20/20 passed`` (never percentage-only).
LLMClient.chat / generate_json are monkeypatched to raise — any LLM call fails the test.
"""

from __future__ import annotations

import json
import math

import pytest
from conftest import PARTS_DIR

from eval.param_edits import run_param_edit_suite


def _forbid_llm(monkeypatch):
    from ais.llm import LLMClient

    def _boom(*args, **kwargs):
        raise AssertionError("LLM must not be called in deterministic parameter-edit recompute (0 LLM calls required)")

    monkeypatch.setattr(LLMClient, "chat", _boom)
    monkeypatch.setattr(LLMClient, "generate_json", _boom)


@pytest.fixture(scope="module")
def param_edit_report(tmp_path_factory, sandbox_config):
    from ais.llm import LLMClient

    def _boom(*args, **kwargs):
        raise AssertionError("LLM must not be called in deterministic parameter-edit recompute")

    orig_chat, orig_gen = LLMClient.chat, LLMClient.generate_json
    LLMClient.chat, LLMClient.generate_json = _boom, _boom
    try:
        art = tmp_path_factory.mktemp("param-edit-artifacts")
        report = run_param_edit_suite(PARTS_DIR, sandbox_config=sandbox_config, artifact_root=art)
    finally:
        LLMClient.chat, LLMClient.generate_json = orig_chat, orig_gen
    return report


def test_param_edit_raw_count_20_of_20_zero_llm(param_edit_report):
    r = param_edit_report
    print(f"PARAM_EDIT_TEST: {r['raw_count']} ({r['failed']} failed, {r['parts_covered']} parts, {r['total']} groups, llm_calls={r['llm_calls']})")
    assert r["uses_llm"] is False and r["deterministic"] is True
    assert r["llm_calls"] == 0
    assert r["parts_covered"] == 10
    assert r["total"] == 20
    assert r["passed"] == 20
    assert r["failed"] == 0
    assert r["raw_count"] == "20/20 passed"
    assert r["tolerance_mm"] == 0.01
    # coverage: every part has >= 2 groups
    assert sorted(r["groups_per_part"].keys()) == [f"P{i:02d}" for i in range(1, 11)]
    for pid, n in r["groups_per_part"].items():
        assert n >= 2, f"{pid} has {n} edit groups"
    # per-group: 0 LLM calls and all hard gates pass <= 0.01 mm
    for g in r["groups"]:
        assert g["passed"] is True, f"{g['id']} failed: {g.get('error') or g.get('gate_fail_ids')} {g.get('failure_details')}"
        assert g["llm_calls"] == 0
        assert g["gate_fail_ids"] == []
        assert g["max_delta_mm"] is not None and g["max_delta_mm"] <= 0.01, g["id"]
        for cid in ("C1", "C2", "C3", "C4"):
            assert g["checks"][cid] == "pass", f"{g['id']} {cid}={g['checks'][cid]}"
        assert g["checks"]["C5"] in ("pass", "not_applicable")
        assert g["checks"]["C5-approx"] == "warning"


def test_param_edit_measurements_reflect_each_edit(param_edit_report):
    by_id = {g["id"]: g for g in param_edit_report["groups"]}

    # hole diameter edits
    assert all(abs(h["diameter"] - 8.0) <= 0.01 for h in by_id["P01-E1"]["measurement"]["holes"])
    assert all(abs(h["diameter"] - 6.0) <= 0.01 for h in by_id["P02-E1"]["measurement"]["holes"])
    assert sorted(round(h["diameter"], 2) for h in by_id["P06-E2"]["measurement"]["holes"]) == [10.0, 10.0, 10.0, 10.0, 20.0]
    assert abs(by_id["P07-E2"]["measurement"]["holes"][0]["diameter"] - 16.0) <= 0.01
    assert all(abs(h["diameter"] - 8.0) <= 0.01 for h in by_id["P08-E2"]["measurement"]["holes"])

    # length / thickness / height / diameter edits reflected in bbox
    assert abs(by_id["P01-E2"]["measurement"]["bbox_size"][0] - 120.0) <= 0.01
    assert abs(by_id["P02-E2"]["measurement"]["bbox_size"][0] - 90.0) <= 0.01
    assert abs(by_id["P03-E2"]["measurement"]["bbox_size"][2] - 16.0) <= 0.01
    assert by_id["P05-E1"]["measurement"]["bbox_size"] == pytest.approx([100.0, 24.0, 24.0], abs=0.01)
    assert by_id["P05-E2"]["measurement"]["bbox_size"] == pytest.approx([120.0, 20.0, 20.0], abs=0.01)
    assert by_id["P06-E1"]["measurement"]["bbox_size"] == pytest.approx([90.0, 90.0, 10.0], abs=0.01)
    assert by_id["P07-E1"]["measurement"]["bbox_size"] == pytest.approx([50.0, 50.0, 40.0], abs=0.01)
    assert by_id["P09-E1"]["measurement"]["bbox_size"] == pytest.approx([60.0, 60.0, 31.0], abs=0.01)
    assert by_id["P09-E2"]["measurement"]["bbox_size"] == pytest.approx([70.0, 60.0, 25.0], abs=0.01)
    assert abs(by_id["P10-E2"]["measurement"]["bbox_size"][2] - 14.0) <= 0.01

    # wall thickness edit (P04-E1): declared wall 4 mm must pass the C5 exact gate
    assert by_id["P04-E1"]["checks"]["C5"] == "pass"
    assert by_id["P04-E1"]["max_delta_mm"] <= 0.01

    # bolt circle edit (P03-E1): bolts stay on PCD 96 -> R48
    bolts = [h for h in by_id["P03-E1"]["measurement"]["holes"] if abs(h["diameter"] - 10.0) <= 0.01]
    assert len(bolts) == 6
    for h in bolts:
        assert abs(math.hypot(h["center"][0], h["center"][1]) - 48.0) <= 0.01

    # slot edit (P08-E1): 80*40*20 - 24*20*20 - 4*pi*9*20
    expected_p08 = 80 * 40 * 20 - 24 * 20 * 20 - 4 * math.pi * 9 * 20
    assert by_id["P08-E1"]["measurement"]["volume"] == pytest.approx(expected_p08, rel=0.005)

    # counterbore edit (P10-E1): Ø12 x 4
    for h in by_id["P10-E1"]["measurement"]["holes"]:
        assert abs(h["counterbore"]["diameter"] - 12.0) <= 0.01
        assert abs(h["counterbore"]["depth"] - 4.0) <= 0.01

    # P09 fin height edit volume: 60*60*5 + 5*60*2*26 = 33,600
    assert by_id["P09-E1"]["measurement"]["volume"] == pytest.approx(33600.0, rel=0.005)


def test_invalid_param_edits_are_rejected_before_any_sandbox_run(tmp_path):
    from ais.pipeline import recompute_with_edits
    from ais.spec import SpecEditError
    from conftest import load_part

    class SpyAdapter:
        def build(self, *a, **kw):
            raise AssertionError("sandbox must not run for an invalid edit")

    spec, script = load_part("P01")
    with pytest.raises(SpecEditError) as ei:
        recompute_with_edits(spec, script, {"hole_inset": 30}, adapter=SpyAdapter(), artifact_dir=tmp_path / "x")
    assert "HOLE_OUT_OF_BOUNDS" in ei.value.error_codes
    with pytest.raises(SpecEditError) as ei2:
        recompute_with_edits(spec, script, {"hole_d": 999}, adapter=SpyAdapter(), artifact_dir=tmp_path / "y")
    assert "VALUE_OUT_OF_RANGE" in ei2.value.error_codes

    # P04 wall thickness out of range is rejected before geometry as well
    spec4, script4 = load_part("P04")
    with pytest.raises(SpecEditError) as ei3:
        recompute_with_edits(spec4, script4, {"wall_thickness": 0.1}, adapter=SpyAdapter(), artifact_dir=tmp_path / "z")
    assert "VALUE_OUT_OF_RANGE" in ei3.value.error_codes


def test_param_edit_json_structure_and_categories_cover_required_kinds():
    doc = json.loads((PARTS_DIR / "param_edits.json").read_text(encoding="utf-8"))
    cats = {g["category"] for groups in doc["parts"].values() for g in groups}
    # ROADMAP §3.6: at least hole-diameter class and length/height/thickness class (plus wall)
    assert any("hole" in c or "bore" in c or "diameter" in c for c in cats)
    assert any(c in cats for c in ("length", "thickness", "thickness", "fin_height"))
    assert "wall_thickness" in cats
