"""ROI #3: ``ais.checks.assertions`` multi-cylinder diameter C3 check + stack marker.

Before this change ``check_c3`` only compared the FIRST ``cylinder``/``tube``
feature's outer diameter against measured bosses, so a stepped shaft's
secondary diameters (e.g. the Ø12 ends around a Ø20 middle) were a blind spot.

Pinned behaviour:

  1. Every ``cylinder`` / ``tube`` feature gets a ``{feature_id}.diameter``
     item, one-to-one nearest-matched to ``measurement.bosses``.
  2. A secondary diameter with delta > 0.01 mm fails C3.
  3. When the measurement exposes too few bosses for a secondary diameter
     (e.g. the outer face is merged/invisible) the item is recorded as
     ``not_measured`` for audit instead of false-killing the part; the primary
     feature keeps the existing "could not measure" fail semantics.
  4. Stacked multi-segment coaxial cylinder/tube envelopes append the
     ``CYL_COAXIAL_Z_STACKED`` (``conservative=True``) assumption marker
     without changing any bbox value.
  5. Single cylinder / tube regressions stay green (P03/P07, no false alarms).
"""

from __future__ import annotations

import copy

import pytest
from conftest import load_spec

from ais.checks.assertions import check_c3, expected_bbox, expected_bbox_envelope
from ais.engines.base import MeasurementReport
from ais.pipeline import run_part


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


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


def _meas(bbox: list[float], bosses: list[float], **kw) -> MeasurementReport:
    return MeasurementReport(
        step_path="memory.step",
        solid_count=1,
        shape_valid=True,
        shell_count=1,
        shells_manifold=True,
        volume=1000.0,
        area=500.0,
        bbox_min=[0.0, 0.0, 0.0],
        bbox_max=list(bbox),
        bbox_size=list(bbox),
        bosses=[{"diameter": d, "center": [0.0, 0.0, 0.0], "axis_dir": [0.0, 0.0, 1.0], "length": 10.0} for d in bosses],
        **kw,
    )


def _codes(env: dict) -> set[str]:
    return {a["code"] for a in env.get("assumptions", [])}


# ---------------------------------------------------------------------------
# 1. two-diameter coaxial stepped shaft (F1 Ø20×40 + F2 Ø12×20, stacked Z)
# ---------------------------------------------------------------------------

STEPPED_SPEC = _spec(
    "shaft",
    "双径同轴阶梯轴（Ø20×40 + Ø12×20，沿 Z 堆叠）",
    [
        _p("big_d", 20, 2, 200, "大径"),
        _p("big_h", 40, 1, 400, "大径段长"),
        _p("small_d", 12, 1, 150, "小径"),
        _p("small_h", 20, 1, 400, "小径段长"),
    ],
    [
        {"id": "F1", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "big_d"}, "height": {"param": "big_h"}}},
        {"id": "F2", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "small_d"}, "height": {"param": "small_h"}}},
    ],
)


def test_stepped_shaft_both_diameters_correct_passes():
    m = _meas([20.0, 20.0, 60.0], [20.0, 12.0])
    r = check_c3(copy.deepcopy(STEPPED_SPEC), m)
    assert r.status == "pass", r.message
    labels = {it["label"]: it for it in r.details["items"]}
    assert "F1.diameter" in labels and "F2.diameter" in labels
    assert labels["F1.diameter"]["measured"] == pytest.approx(20.0)
    assert labels["F2.diameter"]["measured"] == pytest.approx(12.0)
    assert r.details["not_measured"] == []
    assert r.details["max_delta"] == pytest.approx(0.0, abs=1e-9)


def test_stepped_shaft_secondary_diameter_off_by_002_fails():
    m = _meas([20.0, 20.0, 60.0], [20.0, 12.02])
    r = check_c3(copy.deepcopy(STEPPED_SPEC), m)
    assert r.status == "fail"
    assert "F2.diameter" in r.message
    assert "0.02" in r.message or "Δ=0.020000" in r.message
    labels = {it["label"]: it for it in r.details["items"]}
    assert labels["F2.diameter"]["delta"] == pytest.approx(0.02)
    assert labels["F1.diameter"]["delta"] == pytest.approx(0.0)


def test_stepped_shaft_secondary_diameter_wrong_fails_not_hidden_by_primary():
    # Wrong secondary diameter must not silently match the primary's boss.
    m = _meas([20.0, 20.0, 60.0], [20.0, 13.0])
    r = check_c3(copy.deepcopy(STEPPED_SPEC), m)
    assert r.status == "fail"
    assert "F2.diameter" in r.message


def test_stepped_shaft_secondary_missing_boss_recorded_not_measured_not_killed():
    # Measurement only exposes one boss (Ø20): no data to verify the Ø12 step.
    m = _meas([20.0, 20.0, 60.0], [20.0])
    r = check_c3(copy.deepcopy(STEPPED_SPEC), m)
    assert r.status == "pass", r.message
    assert r.details["not_measured"] == ["F2.diameter"]
    assert "NOT MEASURED" in r.message and "F2.diameter" in r.message
    labels = {it["label"]: it for it in r.details["items"]}
    assert labels["F2.diameter"]["measured"] is None and labels["F2.diameter"]["delta"] is None
    assert labels["F2.diameter"].get("not_measured") is True


def test_stacked_same_diameter_segments_share_one_boss_passes():
    # Two stacked equal-diameter cylinders coalesce into one full cylindrical
    # face (one boss) — the second feature shares that boss, no false kill.
    spec = copy.deepcopy(STEPPED_SPEC)
    spec["features"][1]["params"]["diameter"] = {"param": "big_d"}
    m = _meas([20.0, 20.0, 60.0], [20.0])
    r = check_c3(spec, m)
    assert r.status == "pass", r.message
    labels = {it["label"]: it for it in r.details["items"]}
    assert labels["F2.diameter"]["measured"] == pytest.approx(20.0)
    assert labels["F2.diameter"].get("shared_boss") is True
    assert r.details["not_measured"] == []


# ---------------------------------------------------------------------------
# 2. single cylinder / tube regressions
# ---------------------------------------------------------------------------


def test_single_cylinder_regression_passes_and_missing_boss_still_fails():
    spec = _spec(
        "shaft",
        "单圆柱 Ø20×60",
        [_p("d", 20, 2, 200, "直径"), _p("h", 60, 1, 400, "高")],
        [{"id": "F1", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "d"}, "height": {"param": "h"}}}],
    )
    r = check_c3(copy.deepcopy(spec), _meas([20.0, 20.0, 60.0], [20.0]))
    assert r.status == "pass", r.message
    assert [it["label"] for it in r.details["items"] if it["label"].endswith(".diameter")] == ["F1.diameter"]

    # primary feature with no boss data keeps the existing "could not measure" fail
    r_missing = check_c3(copy.deepcopy(spec), _meas([20.0, 20.0, 60.0], []))
    assert r_missing.status == "fail"
    assert "F1.diameter" in r_missing.message and "could not measure" in r_missing.message


def test_tube_features_no_false_alarm_reference_and_stepped():
    # P03 single tube Ø120 -> fine
    r_p03 = check_c3(load_spec("P03"), _meas([120.0, 120.0, 12.0], [120.0]))
    assert r_p03.status == "pass", r_p03.message
    assert "F1.diameter" in r_p03.actual and r_p03.actual["F1.diameter"] == pytest.approx(120.0)

    # P07 reference: F1 tube Ø30 + F2 flange cylinder Ø45 -> both checked, both pass
    r_p07 = check_c3(load_spec("P07"), _meas([45.0, 45.0, 40.0], [30.0, 45.0]))
    assert r_p07.status == "pass", r_p07.message
    labels = {it["label"]: it for it in r_p07.details["items"]}
    assert labels["F1.diameter"]["measured"] == pytest.approx(30.0)
    assert labels["F2.diameter"]["measured"] == pytest.approx(45.0)

    # P07 flange diameter off by 0.02 -> fail on F2
    r_p07_bad = check_c3(load_spec("P07"), _meas([45.0, 45.0, 40.0], [30.0, 45.02]))
    assert r_p07_bad.status == "fail"
    assert "F2.diameter" in r_p07_bad.message


# ---------------------------------------------------------------------------
# 3. CYL_COAXIAL_Z_STACKED marker on stacked multi-segment cylinder/tube
# ---------------------------------------------------------------------------


def test_stacked_multi_cylinder_adds_coaxial_stack_marker_without_changing_bbox():
    spec = load_spec("P05")
    spec = copy.deepcopy(spec)
    spec["features"] = [
        {"id": "F1", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "middle_d"}, "height": {"literal": 20}}},
        {"id": "F2", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "end_d"}, "height": {"literal": 60}}},
        {"id": "F3", "type": "cylinder", "axis": "z", "params": {"diameter": {"param": "middle_d"}, "height": {"literal": 20}}},
    ]
    spec["parameters"] = [p for p in spec["parameters"] if p["name"] in ("middle_d", "end_d")]
    env = expected_bbox_envelope(spec)
    # bbox value unchanged: 20 + 60 + 20 along Z, max diameter 20 in X/Y
    assert env["bbox"] == [20.0, 20.0, 100.0]
    assert expected_bbox(spec) == ([20.0, 20.0, 100.0], "cylinder")
    assert env["exact"] is False
    assert env["conservative"] is True
    assert "CYL_COAXIAL_Z_STACKED" in _codes(env)
    marker = [a for a in env["assumptions"] if a["code"] == "CYL_COAXIAL_Z_STACKED"][0]
    assert marker["conservative"] is True
    assert marker["axis"] == "Z"
    assert "100" in marker["message"]
    # C3 carries the marker and the unchanged bbox expectation
    m = _meas([20.0, 20.0, 100.0], [20.0, 20.0, 20.0])
    r = check_c3(spec, m)
    assert r.expected["bbox.Z"] == pytest.approx(100.0)
    assert r.details["envelope_conservative"] is True
    assert "CYL_COAXIAL_Z_STACKED" in _codes({"assumptions": r.details["envelope_assumptions"]})


def test_stacked_multi_tube_adds_marker_and_declared_envelope_keeps_none():
    stacked_tubes = _spec(
        "bushing",
        "两段同轴 tube 堆叠",
        [
            _p("outer_d", 30, 2, 300, "外径"),
            _p("bore_d", 18, 1, 100, "内径"),
            _p("h1", 20, 1, 100, "第一段高"),
            _p("h2", 10, 1, 100, "第二段高"),
        ],
        [
            {"id": "F1", "type": "tube", "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "h1"}}},
            {"id": "F2", "type": "tube", "params": {"outer_diameter": {"param": "outer_d"}, "inner_diameter": {"param": "bore_d"}, "height": {"param": "h2"}}},
        ],
    )
    env = expected_bbox_envelope(stacked_tubes)
    assert env["bbox"] == [30.0, 30.0, 30.0]  # 20 + 10 stacked, unchanged
    assert "CYL_COAXIAL_Z_STACKED" in _codes(env)
    marker = [a for a in env["assumptions"] if a["code"] == "CYL_COAXIAL_Z_STACKED"][0]
    assert marker["conservative"] is True and marker["axis"] == "Z"

    # Declared total_* envelope (P05 / P07 reference notation) is NOT a default stack
    for pid in ("P05", "P07"):
        ref_env = expected_bbox_envelope(load_spec(pid))
        assert "CYL_COAXIAL_Z_STACKED" not in _codes(ref_env), pid
        assert ref_env["assumptions"] == [], pid
        assert ref_env["exact"] is True, pid


# ---------------------------------------------------------------------------
# 4. real sandbox end-to-end: two-diameter stepped shaft passes C1-C5
# ---------------------------------------------------------------------------

STEPPED_SCRIPT = '''from build123d import *

PARAMS = {
    "big_d": 20.0,
    "big_h": 40.0,
    "small_d": 12.0,
    "small_h": 20.0,
}


def build(params):
    bd = params["big_d"]
    bh = params["big_h"]
    sd = params["small_d"]
    sh = params["small_h"]
    align_min = (Align.CENTER, Align.CENTER, Align.MIN)
    with BuildPart() as bp:
        Cylinder(bd / 2, bh, align=align_min)
        with Locations((0, 0, bh)):
            Cylinder(sd / 2, sh, align=align_min)
    return bp.part
'''


@pytest.fixture(scope="module")
def stepped_run(tmp_path_factory, sandbox_config):
    adir = tmp_path_factory.mktemp("stepped-shaft-roi3")
    return run_part(copy.deepcopy(STEPPED_SPEC), STEPPED_SCRIPT, artifact_dir=adir, sandbox_config=sandbox_config)


def test_stepped_shaft_real_sandbox_passes_c3_with_both_diameters(stepped_run):
    run = stepped_run
    assert run.build["ok"] is True, (run.build.get("error_code"), run.build.get("message"))
    assert [round(x, 3) for x in run.measurement["bbox_size"]] == [20.0, 20.0, 60.0]
    assert sorted(round(b["diameter"], 3) for b in run.measurement["bosses"]) == [12.0, 20.0]
    checks = {c["id"]: c for c in run.checks}
    assert run.passed is True, (run.gate_fail_ids(), checks["C3"]["message"])
    assert checks["C3"]["status"] == "pass", checks["C3"]["message"]
    assert checks["C3"]["actual"]["F1.diameter"] == pytest.approx(20.0, abs=0.01)
    assert checks["C3"]["actual"]["F2.diameter"] == pytest.approx(12.0, abs=0.01)
    codes = {a["code"] for a in checks["C3"]["details"]["envelope_assumptions"]}
    assert "CYL_COAXIAL_Z_STACKED" in codes
    assert "ENVELOPE ASSUMPTION" in checks["C3"]["message"]
