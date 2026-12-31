"""semantic.py Z envelope aligned with assertions.py (MULTI_BOX_Z_STACKED).

Regression for the 52 -> 60 mismatch between the two validation layers:

  * ``ais.checks.assertions._box_envelope`` reads a multi-``box`` spec without
    a declared ``total_*`` height as axial stacking (``sum(height)``,
    ``MULTI_BOX_Z_STACKED``);
  * ``ais.spec.semantic`` used to take ``max(height)`` for its explicit_xy
    axis=y/x plane extent, so a P02-class L-bracket (8 mm base + 52 mm plate,
    total 60, no total_* parameter) was checked against z_extent=52 instead of
    the 60 mm Z envelope used by the checks layer.

Pins:
  1. P02-class multi-box WITHOUT a total_* height -> z_extent 60 (sum), not 52;
     a vertical-plate hole at z=55 (55 + 5/2 = 57.5 <= 60) is in bounds, and
     z=58 (60.5 > 60) is rejected.
  2. Reference P02.json (declared total_height=60) still yields 60.
  3. Single-box S3 is unchanged (z_extent=12).
  4. Every box-based fixture (P01-P10, S1-S3) has the same Z envelope in
     ``semantic.box_z_envelope`` as ``assertions.expected_bbox_envelope``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from conftest import load_spec

from ais.checks.assertions import expected_bbox_envelope
from ais.spec import validate_spec
from ais.spec.semantic import box_z_envelope

ROOT = Path(__file__).resolve().parents[2]
SYNTHETIC_DIR = ROOT / "tests" / "synthetic"


def _sem_errors(spec: dict) -> tuple[list[str], list[str]]:
    structural, sem = validate_spec(spec)
    assert structural == [], structural[:2]
    return sem.error_codes(), [str(e) for e in sem.errors]


def _set_param(doc: dict, name: str, value: float) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            p["value"] = value
            return
    raise KeyError(name)


def _p02_without_total_height() -> dict:
    """P02 L-bracket geometry (8 mm base + 52 mm plate = 60 mm) without total_*."""
    doc = copy.deepcopy(load_spec("P02"))
    for p in doc["parameters"]:
        if p["name"] == "total_height":
            p["name"] = "plate_height"
            p["value"] = 52
            p["description"] = "竖板高度 Z（8 + 52 = 60 总高）"
    for f in doc["features"]:
        if f["id"] == "F2":
            f["params"]["height"] = {"param": "plate_height"}
    return doc


def test_p02_class_multibox_without_total_height_uses_sum_60_not_max_52():
    spec = _p02_without_total_height()

    # semantic layer now agrees with assertions: 8 + 52 = 60, not max(8, 52) = 52
    assert box_z_envelope(spec) == 60.0
    assert box_z_envelope(spec) != 52.0
    env = expected_bbox_envelope(spec)
    assert env["bbox"][2] == 60.0
    assert "MULTI_BOX_Z_STACKED" in {a["code"] for a in env["assumptions"]}

    # z=55 + d/2(2.5) = 57.5 <= 60 -> in bounds (old max=52 wrongly rejected it)
    ok = copy.deepcopy(spec)
    _set_param(ok, "upper_hole_z", 55)
    errs, messages = _sem_errors(ok)
    assert "HOLE_OUT_OF_BOUNDS" not in errs, messages

    # z=58 + 2.5 = 60.5 > 60 -> still rejected (proves the bound is 60, not unbounded)
    bad = copy.deepcopy(spec)
    _set_param(bad, "upper_hole_z", 58)
    errs2, _ = _sem_errors(bad)
    assert "HOLE_OUT_OF_BOUNDS" in errs2


def test_reference_p02_with_declared_total_height_still_60():
    doc = load_spec("P02")
    assert box_z_envelope(doc) == 60.0
    assert expected_bbox_envelope(doc)["bbox"][2] == 60.0

    errs, messages = _sem_errors(doc)
    assert errs == [], messages

    bad = copy.deepcopy(doc)
    _set_param(bad, "upper_hole_z", 58)
    errs2, _ = _sem_errors(bad)
    assert "HOLE_OUT_OF_BOUNDS" in errs2


def test_s3_single_box_z_extent_unchanged_12():
    s3 = json.loads((SYNTHETIC_DIR / "S3.json").read_text(encoding="utf-8"))
    assert box_z_envelope(s3) == 12.0
    assert expected_bbox_envelope(s3)["bbox"][2] == 12.0

    # side hole axis=y at z=10: 10 + d/2(2) = 12 == height -> allowed
    ok = copy.deepcopy(s3)
    _set_param(ok, "side_hole_z", 10)
    errs, messages = _sem_errors(ok)
    assert "HOLE_OUT_OF_BOUNDS" not in errs, messages

    # z=10.5 + 2 = 12.5 > 12 -> rejected
    bad = copy.deepcopy(s3)
    _set_param(bad, "side_hole_z", 10.5)
    errs2, _ = _sem_errors(bad)
    assert "HOLE_OUT_OF_BOUNDS" in errs2


def test_box_fixture_z_envelopes_match_assertions_layer():
    checked = 0
    fixtures = sorted((ROOT / "tests" / "parts").glob("P*.json")) + sorted(SYNTHETIC_DIR.glob("S*.json"))
    for path in fixtures:
        doc = json.loads(path.read_text(encoding="utf-8"))
        env = expected_bbox_envelope(doc)
        if env["base"] != "box":
            continue
        checked += 1
        assert box_z_envelope(doc) == env["bbox"][2], (path.name, box_z_envelope(doc), env["bbox"][2])
    assert checked >= 7
