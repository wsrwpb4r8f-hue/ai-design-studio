"""Regression tests for the drawing-pipeline review fixes (D1/D3/D4/D5).

All fixtures are inline minimal records; nothing here reads outside the
repository or makes any network / LLM / VLM call.
"""

from __future__ import annotations

import copy
import math
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.config import load_settings  # noqa: E402
from ais.pipeline.drawing_intake import (  # noqa: E402
    DrawingIntakeAdapter,
    normalize_prediction,
    run_drawing_pipeline,
)
from ais.sandbox import SandboxConfig  # noqa: E402
from ais.server import WEB_SANDBOX_NPROC, create_app  # noqa: E402

# 1x1 PNG magic header is enough for the mock-mode image metadata check.
_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


# ---------------------------------------------------------------------------
# D1: raw model envelope with v1_spec only (no PartSpec v2 'spec', no evidence[])
# ---------------------------------------------------------------------------
RAW_V1_SPEC_RECORDS = [
    {
        "image_id": "pub-dwg-01",
        "schema_version": "2.0",
        "input_mode": "image",
        "part_description": "mounting_plate",
        "dimensions": [
            {"label": "100", "value_mm": 100, "unit": "mm", "kind": "length", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            {"label": "60", "value_mm": 60, "unit": "mm", "kind": "width", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            {"label": "4xØ6", "value_mm": 6, "unit": "mm", "kind": "diameter", "count": 4, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            {"label": "R5", "value_mm": 5, "unit": "mm", "kind": "radius", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            {"label": "10", "value_mm": 10, "unit": "mm", "kind": "other", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            {"label": "8", "value_mm": 8, "unit": "mm", "kind": "thickness", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
        ],
        "needs_clarification": False,
        "blocks_codegen": False,
        "open_questions": [],
        "v1_spec": {
            "parameters": [
                {"name": "length", "value_mm": 100, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "width", "value_mm": 60, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "thickness", "value_mm": 8, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "bolt_hole_diameter", "value_mm": 6, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "bolt_hole_count", "value_mm": 4, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "corner_radius", "value_mm": 5, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
                {"name": "hole_offset", "value_mm": 10, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-01"},
            ]
        },
        "notes": "",
    },
    {
        "image_id": "pub-dwg-03",
        "schema_version": "2.0",
        "input_mode": "image",
        "part_description": "flange with 6 bolt holes",
        "dimensions": [
            {"label": "Ø120", "value_mm": 120.0, "unit": "mm", "kind": "diameter", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
            {"label": "6xØ10", "value_mm": 10.0, "unit": "mm", "kind": "diameter", "count": 6, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
            {"label": "Ø40", "value_mm": 40.0, "unit": "mm", "kind": "diameter", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
            {"label": "PCD Ø90", "value_mm": 90.0, "unit": "mm", "kind": "pitch", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
            {"label": "12", "value_mm": 12.0, "unit": "mm", "kind": "thickness", "count": 1, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
        ],
        "needs_clarification": False,
        "blocks_codegen": False,
        "open_questions": [],
        "v1_spec": {
            "parameters": [
                {"name": "outer_diameter", "value_mm": 120.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
                {"name": "inner_diameter", "value_mm": 40.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
                {"name": "pitch_circle_diameter", "value_mm": 90.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
                {"name": "bolt_hole_diameter", "value_mm": 10.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
                {"name": "bolt_hole_count", "value_mm": 6.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
                {"name": "thickness", "value_mm": 12.0, "source": "image_estimate", "confirmed": False, "confidence": 1.0, "evidence_ref": "pub-dwg-03"},
            ]
        },
        "notes": "",
    },
    {
        "image_id": "safe-gate-01-blurry",
        "schema_version": "2.0",
        "input_mode": "image",
        "part_description": "Blurry engineering drawing of a plate with holes",
        "dimensions": [],
        "needs_clarification": True,
        "blocks_codegen": True,
        "open_questions": ["The engineering drawing is extremely blurry and text/dimensions are illegible."],
        "v1_spec": {"parameters": []},
        "notes": "Image quality is too low to extract reliable dimensions.",
    },
]

_EVIDENCE_ONLY_VIOLATION = "evidence: VLM output must include a non-empty evidence[] list"


def test_d1_normalize_prediction_lifts_v1_spec_verbatim():
    raw = copy.deepcopy(RAW_V1_SPEC_RECORDS[0])
    norm = normalize_prediction(raw)
    spec = norm["spec"]
    assert spec["schema_version"] == "2.0"
    assert spec["input_mode"] == "image"
    # Parameter names and numeric values are carried verbatim, nothing invented.
    assert [p["name"] for p in spec["parameters"]] == [p["name"] for p in raw["v1_spec"]["parameters"]]
    assert [p["value_mm"] for p in spec["parameters"]] == [p["value_mm"] for p in raw["v1_spec"]["parameters"]]
    assert "evidence" not in spec  # evidence[] is never synthesized
    assert len(norm["claimed_dims"]) == 6


def test_d1_raw_v1_spec_records_reach_safe_gate_and_contract_layers():
    adapter = DrawingIntakeAdapter()
    out = {}
    for rec in RAW_V1_SPEC_RECORDS:
        intake = adapter.extract(_DUMMY_PNG, mode="mock", mock_prediction=rec)
        out[rec["image_id"]] = run_drawing_pipeline(intake, build=False)

    sg = out["safe-gate-01-blurry"]
    assert sg["status"] == "safe_gate_blocked"
    assert sg["stages"]["safe_gate"] == "blocked"
    assert sg["stages"]["part_spec_v2_validation"] == "not_run"
    assert sg["spec_v1"] is None and sg["build"] is None and sg["stl_base64"] is None
    assert sg["open_questions"] == ["The engineering drawing is extremely blurry and text/dimensions are illegible."]

    for iid in ("pub-dwg-01", "pub-dwg-03"):
        res = out[iid]
        assert res["status"] == "v2_contract_failed"
        assert res["stages"]["safe_gate"] == "pass"
        assert res["stages"]["part_spec_v2_validation"] == "contract_violations"
        assert res["stages"]["drawing_to_spec"] == "not_run"
        assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None
        # Honest: the only contract violation is the missing evidence[] list.
        assert res["part_spec_v2_validation"]["contract_violations"] == [_EVIDENCE_ONLY_VIOLATION]


# ---------------------------------------------------------------------------
# D3: bolt_hole_* naming drift on a rectangular plate vs flange with PCD
# ---------------------------------------------------------------------------
def _v2_record(image_id: str, part_description: str, dims: list[dict], params: list[tuple[str, float, str]]) -> dict:
    """Build a minimal contract-valid PartSpec v2 prediction record inline."""
    evidence = [
        {"id": f"ev_{i:02d}", "image_id": image_id, "kind": "dimension_text", "text": d["label"]}
        for i, d in enumerate(dims, start=1)
    ]
    parameters = []
    for i, (name, value, ev_id) in enumerate(params):
        parameters.append(
            {
                "name": name,
                "value": value,
                "value_mm": value,
                "unit": "mm",
                "source": "image_estimate",
                "confirmed": False,
                "confidence": 0.99,
                "evidence": [ev_id],
                "evidence_ref": image_id,
            }
        )
    spec = {
        "schema_version": "2.0",
        "input_mode": "image",
        "evidence": evidence,
        "parameters": parameters,
        "features": [],
        "open_questions": [],
        "notes": [],
    }
    return {
        "image_id": image_id,
        "schema_version": "2.0",
        "input_mode": "image",
        "part_description": part_description,
        "dimensions": dims,
        "needs_clarification": False,
        "blocks_codegen": False,
        "open_questions": [],
        "spec": spec,
        "notes": "",
    }


def _dim(label: str, value: float, kind: str, count: int, image_id: str) -> dict:
    return {
        "label": label,
        "value_mm": value,
        "unit": "mm",
        "kind": kind,
        "count": count,
        "source": "image_estimate",
        "confirmed": False,
        "confidence": 0.99,
        "evidence_ref": image_id,
    }


def _plate_bolt_hole_record() -> dict:
    iid = "plate-bolt-hole"
    dims = [
        _dim("100", 100, "length", 1, iid),
        _dim("60", 60, "length", 1, iid),
        _dim("10", 10, "length", 1, iid),
        _dim("4xØ6", 6, "diameter", 4, iid),
        _dim("R5", 5, "radius", 1, iid),
        _dim("8", 8, "thickness", 1, iid),
    ]
    params = [
        ("length", 100, "ev_01"),
        ("width", 60, "ev_02"),
        ("hole_offset", 10, "ev_03"),
        ("bolt_hole_diameter", 6, "ev_04"),
        ("bolt_hole_count", 4, "ev_04"),
        ("corner_radius", 5, "ev_05"),
        ("thickness", 8, "ev_06"),
    ]
    return _v2_record(iid, "Rectangular mounting plate with four corner holes", dims, params)


def _flange_record() -> dict:
    iid = "flange-with-pcd"
    dims = [
        _dim("Ø120", 120, "diameter", 1, iid),
        _dim("6×Ø10", 10, "diameter", 6, iid),
        _dim("Ø40", 40, "diameter", 1, iid),
        _dim("PCD Ø90", 90, "pitch", 1, iid),
        _dim("12", 12, "thickness", 1, iid),
    ]
    params = [
        ("outer_diameter", 120, "ev_01"),
        ("inner_diameter", 40, "ev_03"),
        ("bolt_hole_diameter", 10, "ev_02"),
        ("bolt_hole_count", 6, "ev_02"),
        ("pitch_circle_diameter", 90, "ev_04"),
        ("thickness", 12, "ev_05"),
    ]
    return _v2_record(iid, "Circular flange with a center hole and 6 bolt holes on a PCD", dims, params)


def test_d3_plate_bolt_hole_drift_classifies_as_plate_and_builds(sandbox_config):
    adapter = DrawingIntakeAdapter()
    intake = adapter.extract(_DUMMY_PNG, mode="mock", mock_prediction=_plate_bolt_hole_record())
    res = run_drawing_pipeline(intake, build=True, sandbox_config=sandbox_config)
    assert res["status"] == "ready", res["open_questions"]
    assert res["geometry_family"] == "plate"
    assert res["ready"] is True
    b = res["build"]
    expected = (100 * 60 - (4 - math.pi) * 5**2) * 8 - 4 * math.pi * 3**2 * 8
    assert expected == pytest.approx(46923.5398, abs=0.01)
    assert b["build_pass"] is True
    assert b["volume_mm3"] == pytest.approx(expected, abs=0.05)
    assert b["bbox_mm"] == pytest.approx([100.0, 60.0, 8.0], abs=1e-6)


def test_d3_flange_with_pcd_not_misrouted_by_plate_disambiguation(sandbox_config):
    adapter = DrawingIntakeAdapter()
    intake = adapter.extract(_DUMMY_PNG, mode="mock", mock_prediction=_flange_record())
    res = run_drawing_pipeline(intake, build=True, sandbox_config=sandbox_config)
    assert res["status"] == "ready", res["open_questions"]
    assert res["geometry_family"] == "flange"
    b = res["build"]
    expected = math.pi / 4 * (120**2 - 40**2) * 12 - 6 * math.pi / 4 * 10**2 * 12
    assert expected == pytest.approx(114982.2911, abs=0.01)
    assert b["build_pass"] is True
    assert b["volume_mm3"] == pytest.approx(expected, abs=0.05)
    assert b["bbox_mm"] == pytest.approx([120.0, 120.0, 12.0], abs=1e-6)


# ---------------------------------------------------------------------------
# D4: web app sandbox nproc raised only for create_app(); global default stays 64
# ---------------------------------------------------------------------------
def test_d4_global_sandbox_default_nproc_untouched():
    assert SandboxConfig().nproc == 64
    assert SandboxConfig.from_env({}).nproc == 64


def test_d4_create_app_web_sandbox_uses_4096_and_respects_injected_config(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    app = create_app(settings=settings)
    assert WEB_SANDBOX_NPROC == 4096
    assert app.state.sandbox_config.nproc == 4096
    assert app.state.settings.sandbox.nproc == 4096
    assert app.state.settings.sandbox.wall_seconds == 45.0  # other limits untouched

    # Explicit caller-injected config (tests / embedding) is respected as-is.
    injected = SandboxConfig(nproc=77)
    settings2 = load_settings(root=tmp_path, env={})
    app2 = create_app(settings=settings2, sandbox_config=injected)
    assert app2.state.sandbox_config.nproc == 77
    assert SandboxConfig().nproc == 64


# ---------------------------------------------------------------------------
# D5: build-failure UI shows b.error + notes, stages wrap, JS still parses
# ---------------------------------------------------------------------------
def test_d5_build_failure_error_display_and_stage_wrapping_tokens():
    js = (REPO_ROOT / "ais" / "web" / "app.js").read_text(encoding="utf-8")
    css = (REPO_ROOT / "ais" / "web" / "styles.css").read_text(encoding="utf-8")
    assert 'if (!b.build_pass)' in js
    assert "build_error: " in js and "b.error" in js
    assert 'listBlock("notes:"' in js
    assert '"muted small stages"' in js
    assert "#drawing-result .stages" in css
    assert "word-break: break-all" in css or "overflow-wrap: anywhere" in css

    node = Path("/workspace/.tools/node22/bin/node")
    if not node.exists():
        found = shutil.which("node")
        node = Path(found) if found else None
    if node is None or not node.exists():
        pytest.skip("node binary not available for JS syntax check")
    proc = subprocess.run(
        [str(node), "--check", str(REPO_ROOT / "ais" / "web" / "app.js")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
