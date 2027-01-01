"""Drawing intake pipeline tests: replay/mock adapter + safe_gate + API + clarify.

Coverage (brief: 「真实 VLM 接入：零 LLM 适配器 + API/UI + 回放单测」):

  1. ``pub-dwg`` all 10 public drawings replayed from the persisted fixtures
     (``predictions-repacked.json``): 6 ready (01/03/05/06/07/10) go through
     ``drawing_to_spec`` -> untouched ``validate_spec`` -> real build123d 0.15
     sandbox (C1-C4 PASS, solid_count=1, volume matches the analytic value);
     4 ready=false (02/04/08/09) stay strictly at clarification (no spec_v1,
     no build, no 3D).
  2. ``safe-gate-01/02`` are strictly blocked at safe_gate (needs_clarification
     + blocks_codegen + original open_questions/notes preserved; no spec_v1,
     no build, no 3D; drawing_to_spec/validate_spec/build never run).
  3. Default mode is replay and makes zero external calls; ``mode="live"``
     fails closed (LIVE_VLM_NOT_AUTHORIZED) unless explicitly opted in, and
     fails closed (LIVE_VLM_NOT_CONFIGURED) when no local key exists; an
     injected fake client proves the live switch wiring without any network.
  4. API endpoints via FastAPI TestClient: upload -> extract -> safe_gate ->
     ready=false -> clarify (partial refused, complete -> real 3D) and
     backward compatibility of existing endpoints.
  5. Clarification completion for all 4 ready=false parts through
     ``clarification_session.apply_answers`` (real build123d 3D) with explicit
     provenance labels (``user_clarification`` never disguised as ``drawing``).
  6. Minimal UI/JS wiring checks (no external requests, endpoints wired).

Zero real LLM/VLM call, zero network, zero ground-truth reading in this file.
"""

from __future__ import annotations

import base64
import copy
import json
import math
import shutil
import struct
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.config import load_settings  # noqa: E402
from ais.pipeline import clarification_session as cs  # noqa: E402
from ais.pipeline import drawing_intake as di  # noqa: E402
from ais.pipeline.drawing_intake import (  # noqa: E402
    DRAWING_MODES,
    DrawingIntakeAdapter,
    InvalidDrawingModeError,
    LiveVlmNotAuthorizedError,
    LiveVlmNotConfiguredError,
    MockPredictionRequiredError,
    ReplayFixtureNotFoundError,
    evaluate_safe_gate,
    normalize_prediction,
    prepare_record,
    run_clarification,
    run_drawing_pipeline,
)
from ais.server import create_app  # noqa: E402

FIXTURE_DIR = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31")
PREDICTIONS_PATH = FIXTURE_DIR / "predictions-repacked.json"
SAFE_GATE_PREDICTIONS_PATH = FIXTURE_DIR / "safe-gate-predictions.json"

requires_fixtures = pytest.mark.skipif(
    not (FIXTURE_DIR / "manifest_public_images.json").is_file()
    or not PREDICTIONS_PATH.is_file()
    or not SAFE_GATE_PREDICTIONS_PATH.is_file(),
    reason="public drawing fixtures not available",
)

READY_IDS = ["pub-dwg-01", "pub-dwg-03", "pub-dwg-05", "pub-dwg-06", "pub-dwg-07", "pub-dwg-10"]
NOT_READY_IDS = ["pub-dwg-02", "pub-dwg-04", "pub-dwg-08", "pub-dwg-09"]
ALL_10 = READY_IDS + NOT_READY_IDS

SAFE_GATE_IDS = ["safe-gate-01-blurry", "safe-gate-02-missing-dims"]

FAMILY_BY_NOT_READY = {
    "pub-dwg-02": "bracket",
    "pub-dwg-04": "enclosure",
    "pub-dwg-08": "bridge_block",
    "pub-dwg-09": "heat_sink",
}

# Independent analytic volumes (mm^3) computed from the drawing dimensions.
ANALYTIC_VOLUME = {
    "pub-dwg-01": (100 * 60 - (4 - math.pi) * 5**2) * 8 - 4 * math.pi * 3**2 * 8,
    "pub-dwg-03": math.pi / 4 * (120**2 - 40**2) * 12 - 6 * math.pi / 4 * 10**2 * 12,
    "pub-dwg-05": math.pi / 4 * (12**2 * 20 + 20**2 * 60 + 12**2 * 20),
    "pub-dwg-06": math.pi / 4 * (80**2 - 20**2) * 10 - 4 * math.pi / 4 * 8**2 * 10,
    "pub-dwg-07": math.pi / 4 * 45**2 * 6 + math.pi / 4 * 30**2 * 34 - math.pi / 4 * 18**2 * 40,
    "pub-dwg-10": 100 * 50 * 10 - 2 * (math.pi / 4 * 6.6**2 * 10 + math.pi / 4 * (11**2 - 6.6**2) * 4),
}
ANALYTIC_BBOX = {
    "pub-dwg-01": [100.0, 60.0, 8.0],
    "pub-dwg-03": [120.0, 120.0, 12.0],
    "pub-dwg-05": [100.0, 20.0, 20.0],
    "pub-dwg-06": [80.0, 80.0, 10.0],
    "pub-dwg-07": [45.0, 45.0, 40.0],
    "pub-dwg-10": [100.0, 50.0, 10.0],
}

# Canonical complete-answer volumes (same formula family as test_clarification_loop).
CLARIFIED_VOLUME = {
    "bracket": 80 * 50 * 8 + 8 * 50 * 52 - 4 * math.pi * 2.5**2 * 8,
    "enclosure": 120 * 80 * 40 - 114 * 74 * 37 - 4 * math.pi * 2.0**2 * 3,
    "bridge_block": 80 * 40 * 20 - 20 * 20 * 20 - 4 * math.pi * 3.0**2 * 20,
    "heat_sink": 60 * 60 * 5 + 5 * 60 * 2 * 15,
}
CLARIFIED_BBOX = {
    "bracket": [80.0, 50.0, 60.0],
    "enclosure": [120.0, 80.0, 40.0],
    "bridge_block": [80.0, 40.0, 20.0],
    "heat_sink": [60.0, 60.0, 20.0],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _load_predictions() -> dict[str, dict]:
    doc = json.loads(PREDICTIONS_PATH.read_text(encoding="utf-8"))
    return {str(r["image_id"]): r for r in doc["predictions"]}


def _load_safe_gate() -> dict[str, dict]:
    doc = json.loads(SAFE_GATE_PREDICTIONS_PATH.read_text(encoding="utf-8"))
    return {str(r["image_id"]): r for r in doc["predictions"]}


def _png(image_id: str) -> Path:
    if image_id.startswith("safe-gate"):
        return FIXTURE_DIR / "safe_gate" / f"{image_id}.png"
    return FIXTURE_DIR / f"{image_id}.png"


def _assert_binary_stl(b64: str, expected_triangles: int | None = None) -> int:
    raw = base64.b64decode(b64)
    assert len(raw) >= 84
    n = struct.unpack_from("<I", raw, 80)[0]
    assert len(raw) == 84 + 50 * n
    assert n > 0
    if expected_triangles is not None:
        assert n == expected_triangles
    return n


def _no_network(monkeypatch) -> list:
    calls: list = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("network call attempted in zero-LLM/zero-external path")

    monkeypatch.setattr("urllib.request.urlopen", boom)
    return calls


def _forbid_vlm_client(monkeypatch) -> list:
    calls: list = []

    def boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("build_vlm_client called in a zero-external path")

    monkeypatch.setattr(di, "build_vlm_client", boom)
    return calls


# ---------------------------------------------------------------------------
# Fixtures (build each ready part once per module -> ~25 s)
# ---------------------------------------------------------------------------
@pytest.fixture(scope="module")
def fixture_records():
    if not PREDICTIONS_PATH.is_file():
        pytest.skip("public drawing fixtures not available")
    return _load_predictions()


@pytest.fixture(scope="module")
def safe_gate_records():
    if not SAFE_GATE_PREDICTIONS_PATH.is_file():
        pytest.skip("public drawing fixtures not available")
    return _load_safe_gate()


@pytest.fixture(scope="module")
def replay_10(sandbox_config):
    if not PREDICTIONS_PATH.is_file():
        pytest.skip("public drawing fixtures not available")
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    out: dict[str, tuple] = {}
    for iid in ALL_10:
        png = _png(iid)
        intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png")
        result = run_drawing_pipeline(intake, build=True, sandbox_config=sandbox_config)
        out[iid] = (intake, result)
    return out


@pytest.fixture(scope="module")
def clarified_4(sandbox_config):
    if not PREDICTIONS_PATH.is_file():
        pytest.skip("public drawing fixtures not available")
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    out: dict[str, dict] = {}
    for iid in NOT_READY_IDS:
        png = _png(iid)
        intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png")
        record, _ = prepare_record(intake.prediction)
        family = FAMILY_BY_NOT_READY[iid]
        answers = cs.CANONICAL_ANSWER_SETS[family][0]["answers"]
        out[iid] = run_clarification(record, answers, build=True, sandbox_config=sandbox_config)
    return out


@pytest.fixture(scope="module")
def api_client(tmp_path_factory, sandbox_config):
    if not FIXTURE_DIR.is_dir():
        pytest.skip("public drawing fixtures not available")
    tmp = tmp_path_factory.mktemp("ais-drawing-api")
    settings = load_settings(root=tmp, env={})
    settings.data_dir = tmp / "data"
    settings.sandbox = sandbox_config
    app = create_app(settings=settings)
    with TestClient(app) as tc:
        yield tc


# ---------------------------------------------------------------------------
# 1. pub-dwg all 10 replay
# ---------------------------------------------------------------------------
@requires_fixtures
def test_pub_dwg_10_replay_counts_and_ready_false_strict_block(replay_10):
    ready_done = [iid for iid in ALL_10 if replay_10[iid][1]["ready"]]
    not_ready = [iid for iid in ALL_10 if not replay_10[iid][1]["ready"]]
    assert ready_done == READY_IDS
    assert not_ready == NOT_READY_IDS
    assert len(ready_done) == 6 and len(not_ready) == 4

    for iid in READY_IDS:
        intake, res = replay_10[iid]
        assert intake.mode == "replay" and intake.source == "replay_fixture"
        assert intake.live_vlm_call is False and intake.real_vlm_connected is False
        assert res["status"] == "ready"
        assert res["ready"] is True
        assert res["safe_gate"]["triggered"] is False
        assert res["part_spec_v2_validation"]["contract_ok"] is True
        assert res["stages"] == {
            "adapter": "replay",
            "safe_gate": "pass",
            "part_spec_v2_validation": "contract_ok",
            "drawing_to_spec": "ready",
            "validate_spec": "pass",
            "build123d_sandbox": "pass",
        }
        build = res["build"]
        assert build["validate_spec_ok"] is True
        assert build["build_pass"] is True
        assert build["build_ok"] is True and build["step_ok"] is True
        for gate in ("C1", "C2", "C3", "C4"):
            assert build["gates"][gate] == "pass", (iid, build["gates"])
        assert build["solid_count"] == 1
        assert res["spec_v1"]["schema_version"] == "1.0"
        assert res["mesh"] is not None and res["mesh"]["triangles"] > 0
        assert res["stl_base64"]
        _assert_binary_stl(res["stl_base64"], expected_triangles=res["mesh"]["triangles"])
        prov = res["provenance"]
        assert prov["drawing"], iid
        assert prov["user_clarification"] == []
        assert set(prov["drawing"]).isdisjoint(prov["user_clarification"])

    for iid in NOT_READY_IDS:
        intake, res = replay_10[iid]
        assert intake.mode == "replay"
        assert res["status"] == "needs_clarification"
        assert res["ready"] is False
        assert res["stages"]["drawing_to_spec"] == "not_ready"
        assert res["stages"]["validate_spec"] == "not_run"
        assert res["stages"]["build123d_sandbox"] == "not_run"
        assert res["spec_v1"] is None
        assert res["build"] is None
        assert res["mesh"] is None
        assert res["stl_base64"] is None
        assert len(res["open_questions"]) >= 4
        clar = res["clarification"]
        assert clar is not None
        controls = clar["controls"]
        assert [c["verbatim_question"] for c in controls] == res["open_questions"]
        assert len(controls) == len(res["open_questions"])
        expected_controls = {"pub-dwg-02": 4, "pub-dwg-04": 4, "pub-dwg-08": 4, "pub-dwg-09": 6}
        assert len(controls) == expected_controls[iid]
        assert res["geometry_family"] == FAMILY_BY_NOT_READY[iid]


@requires_fixtures
@pytest.mark.parametrize("iid", READY_IDS)
def test_pub_dwg_ready_volume_solid_count_and_bbox_match_analytic(replay_10, iid):
    _, res = replay_10[iid]
    build = res["build"]
    assert build["solid_count"] == 1
    assert build["bbox_mm"] == pytest.approx(ANALYTIC_BBOX[iid], abs=1e-4)
    assert build["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME[iid], rel=1e-6, abs=1e-2)
    # the re-readable STL mesh agrees with the B-rep volume (tessellation delta < 1%)
    assert res["mesh"]["mesh_volume_mm3"] == pytest.approx(build["volume_mm3"], rel=1e-2)
    # tessellated STL vertices on circular edges may sit slightly inside the true bbox
    assert res["mesh"]["mesh_bbox_mm"] == pytest.approx(ANALYTIC_BBOX[iid], rel=1e-2)
    assert build["gates"]["C5"] == "not_applicable"


# ---------------------------------------------------------------------------
# 2. safe-gate-01/02 strict blocking evidence
# ---------------------------------------------------------------------------
@requires_fixtures
@pytest.mark.parametrize("iid", SAFE_GATE_IDS)
def test_safe_gate_strict_block_no_spec_no_build_no_3d(safe_gate_records, iid, sandbox_config):
    raw = safe_gate_records[iid]
    pred = raw["prediction"]
    original_oq = list(pred["open_questions"])
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    png = _png(iid)
    intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png")
    assert intake.image_id == iid
    res = run_drawing_pipeline(intake, build=True, sandbox_config=sandbox_config)

    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    sg = res["safe_gate"]
    assert sg["triggered"] is True
    assert sg["needs_clarification"] is True
    assert sg["blocks_codegen"] is True
    assert sg["open_questions"] == original_oq
    assert res["open_questions"] == original_oq
    assert sg["notes"] == pred["notes"]
    assert "prediction.needs_clarification=true" in sg["reasons"]
    assert "prediction.blocks_codegen=true" in sg["reasons"]
    assert any("open_questions non-empty" in r for r in sg["reasons"])

    # strictly blocked: never validated / mapped / built
    assert res["part_spec_v2_validation"] is None
    assert res["spec_v2"] is None
    assert res["spec_v1"] is None
    assert res["build"] is None
    assert res["mesh"] is None
    assert res["stl_base64"] is None
    assert res["clarification"] is None
    assert res["stages"] == {
        "adapter": "replay",
        "safe_gate": "blocked",
        "part_spec_v2_validation": "not_run",
        "drawing_to_spec": "not_run",
        "validate_spec": "not_run",
        "build123d_sandbox": "not_run",
    }


def test_safe_gate_triggers_on_low_confidence_and_contract_failure_is_fail_closed(fixture_records):
    if not fixture_records:
        pytest.skip("fixtures unavailable")
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    png = _png("pub-dwg-01")
    raw = copy.deepcopy(fixture_records["pub-dwg-01"])

    # low-confidence parameter -> safe_gate refusal (no build, no 3D)
    low = copy.deepcopy(raw)
    low["prediction"]["spec"]["parameters"][0]["confidence"] = 0.3
    intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="mock", mock_prediction=low)
    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "safe_gate_blocked"
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["low_confidence_parameters"]
    assert any("low_confidence_parameters" in r for r in res["safe_gate"]["reasons"])
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None

    # contract-layer violation (vision output claims source=user) -> fail-closed
    bad = copy.deepcopy(raw)
    bad["prediction"]["spec"]["parameters"][0]["source"] = "user"
    intake2 = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="mock", mock_prediction=bad)
    res2 = run_drawing_pipeline(intake2, build=False)
    assert res2["status"] == "v2_contract_failed"
    assert res2["part_spec_v2_validation"]["contract_ok"] is False
    assert any("source" in v for v in res2["part_spec_v2_validation"]["contract_violations"])
    assert res2["stages"]["part_spec_v2_validation"] == "contract_violations"
    assert res2["stages"]["drawing_to_spec"] == "not_run"
    assert res2["spec_v1"] is None and res2["build"] is None and res2["stl_base64"] is None


# ---------------------------------------------------------------------------
# 3. Default zero external calls + live fail-closed
# ---------------------------------------------------------------------------
@requires_fixtures
def test_default_mode_is_replay_and_makes_zero_external_calls(monkeypatch):
    net = _no_network(monkeypatch)
    vlm = _forbid_vlm_client(monkeypatch)
    monkeypatch.delenv(di.ENV_ENABLE_LIVE_VLM, raising=False)
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    assert adapter.default_mode == "replay"
    assert adapter.live_opt_in() is False
    png = _png("pub-dwg-01")
    intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png")
    assert intake.mode == "replay" and intake.source == "replay_fixture"
    assert intake.live_vlm_call is False and intake.real_vlm_connected is False
    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "ready_dryrun"
    assert res["live_vlm_call"] is False
    assert net == [] and vlm == []


@requires_fixtures
def test_live_mode_fails_closed_without_explicit_opt_in(monkeypatch):
    net = _no_network(monkeypatch)
    vlm = _forbid_vlm_client(monkeypatch)
    monkeypatch.delenv(di.ENV_ENABLE_LIVE_VLM, raising=False)
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR, env={})
    png = _png("pub-dwg-01")
    with pytest.raises(LiveVlmNotAuthorizedError) as ei:
        adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="live")
    assert ei.value.code == "LIVE_VLM_NOT_AUTHORIZED"
    assert ei.value.status_code == 403
    assert net == [] and vlm == []


@requires_fixtures
def test_live_mode_opt_in_but_no_local_key_fails_closed_without_http(monkeypatch):
    net = _no_network(monkeypatch)
    for key in (
        "AIS_VLM_API_KEY",
        "GEMINI_API_KEY",
        "AIS_VLM_PROVIDER",
        "AIS_VLM_OPENAI_API_KEY",
        "OPENAI_API_KEY",
        "AIS_VLM_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR, enable_live_vlm=True, env={})
    assert adapter.live_opt_in() is True
    png = _png("pub-dwg-01")
    with pytest.raises(LiveVlmNotConfiguredError) as ei:
        adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="live")
    assert ei.value.code == "LIVE_VLM_NOT_CONFIGURED"
    assert ei.value.status_code == 503
    assert net == []


class _FakeVLMConfig:
    key_configured = True


class _FakeVLMResult:
    def __init__(self, spec: dict):
        self.spec = spec
        self.status = "ready_to_downgrade"
        self.blocks_codegen = False
        self.needs_clarification = False
        self.clarification_questions = []
        self.model_used = "fake-vlm-model"
        self.model = "fake-vlm-model"


class _FakeVLMClient:
    """Injected fake VLM client for switch wiring tests — never touches the network."""

    real_vlm_connected = True

    def __init__(self, spec: dict):
        self.config = _FakeVLMConfig()
        self.spec = spec
        self.calls: list = []

    def describe(self):
        return {"real_vlm_connected": True, "key_configured": True, "provider": "fake"}

    def recognize(self, images, **kwargs):
        self.calls.append(images)
        return _FakeVLMResult(copy.deepcopy(self.spec))


@requires_fixtures
def test_live_mode_is_called_only_with_explicit_opt_in_and_configured_key(monkeypatch, fixture_records):
    net = _no_network(monkeypatch)
    spec = copy.deepcopy(fixture_records["pub-dwg-01"]["prediction"]["spec"])
    fake = _FakeVLMClient(spec)
    png = _png("pub-dwg-01")

    # explicit enable_live_vlm=True + configured key -> recognize called exactly once
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR, enable_live_vlm=True, vlm_client=fake, env={})
    intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="live")
    assert len(fake.calls) == 1
    assert intake.mode == "live" and intake.source == "live_vlm"
    assert intake.live_vlm_call is True and intake.real_vlm_connected is True
    assert intake.image_id.startswith("upload-")
    assert net == []

    # explicit env switch + configured client -> also allowed (still zero real network)
    fake2 = _FakeVLMClient(spec)
    adapter_env = DrawingIntakeAdapter(
        fixture_dir=FIXTURE_DIR, env={di.ENV_ENABLE_LIVE_VLM: "1"}, vlm_client=fake2
    )
    assert adapter_env.live_opt_in() is True
    intake2 = adapter_env.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="live")
    assert len(fake2.calls) == 1
    assert intake2.live_vlm_call is True

    # unconfigured client (no key) -> fail closed BEFORE recognize is called
    class _NoKeyClient(_FakeVLMClient):
        real_vlm_connected = False

        def __init__(self, spec):
            super().__init__(spec)
            self.config = type("Cfg", (), {"key_configured": False})()

    nokey = _NoKeyClient(spec)
    adapter3 = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR, enable_live_vlm=True, vlm_client=nokey, env={})
    with pytest.raises(LiveVlmNotConfiguredError):
        adapter3.extract(png.read_bytes(), filename=png.name, content_type="image/png", mode="live")
    assert nokey.calls == []
    assert net == []


@requires_fixtures
def test_modes_mock_and_unknown_mode_and_replay_miss(monkeypatch, fixture_records):
    net = _no_network(monkeypatch)
    vlm = _forbid_vlm_client(monkeypatch)
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    png = _png("pub-dwg-01")
    data = png.read_bytes()

    with pytest.raises(InvalidDrawingModeError):
        adapter.extract(data, filename=png.name, content_type="image/png", mode="bogus")

    with pytest.raises(MockPredictionRequiredError):
        adapter.extract(data, filename=png.name, content_type="image/png", mode="mock")

    record = fixture_records["pub-dwg-01"]
    intake = adapter.extract(
        data, filename=png.name, content_type="image/png", mode="mock", mock_prediction=record
    )
    assert intake.mode == "mock" and intake.source == "mock"
    assert intake.live_vlm_call is False
    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "ready_dryrun" and res["ready"] is True

    # unknown image bytes never guess a fixture in replay mode
    bogus = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    with pytest.raises(ReplayFixtureNotFoundError) as ei:
        adapter.extract(bogus, filename="unknown.png", content_type="image/png", mode="replay")
    assert ei.value.code == "REPLAY_FIXTURE_NOT_FOUND"
    assert net == [] and vlm == []
    assert DRAWING_MODES == ("replay", "mock", "live")


# ---------------------------------------------------------------------------
# 4. API endpoint end-to-end (TestClient)
# ---------------------------------------------------------------------------
@requires_fixtures
def test_api_contract_metadata_and_existing_endpoints_backward_compatible(api_client):
    r = api_client.get("/api/v2/drawing/contract")
    assert r.status_code == 200
    doc = r.json()
    assert doc["default_mode"] == "replay"
    assert doc["modes"] == ["replay", "mock", "live"]
    assert doc["zero_external_calls_by_default"] is True
    assert doc["live_vlm_enabled"] is True
    assert doc["live_vlm_enabled_by_default"] is True
    assert "AIS_ENABLE_LIVE_VLM" in doc["live_vlm_opt_in"]
    paths = {(e["method"], e["path"]) for e in doc["endpoints"]}
    assert ("POST", "/api/v2/drawing/extract") in paths
    assert ("POST", "/api/v2/drawing/clarify") in paths
    assert "mock_prediction" in doc["extract_request"]["multipart_fields"]

    # existing endpoints remain available
    assert api_client.get("/api/health").status_code == 200
    assert api_client.get("/api/projects").status_code == 200
    created = api_client.post("/api/projects", json={"title": "backward-compat"})
    assert created.status_code == 201


@requires_fixtures
def test_api_extract_safe_gate_blocks_both_pressure_images(api_client, safe_gate_records):
    for iid in SAFE_GATE_IDS:
        raw = safe_gate_records[iid]
        png = _png(iid)
        with open(png, "rb") as fh:
            r = api_client.post(
                "/api/v2/drawing/extract",
                files={"file": (png.name, fh, "image/png")},
                data={"mode": "replay", "build": "1"},
            )
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["status"] == "safe_gate_blocked"
        assert j["ready"] is False
        assert j["safe_gate"]["triggered"] is True
        assert j["safe_gate"]["needs_clarification"] is True
        assert j["safe_gate"]["blocks_codegen"] is True
        assert j["open_questions"] == list(raw["prediction"]["open_questions"])
        assert j["safe_gate"]["open_questions"] == list(raw["prediction"]["open_questions"])
        assert j["spec_v2"] is None and j["spec_v1"] is None
        assert j["build"] is None and j["mesh"] is None and j["stl_base64"] is None
        assert j["stages"]["safe_gate"] == "blocked"
        assert j["stages"]["drawing_to_spec"] == "not_run"
        assert j["stages"]["validate_spec"] == "not_run"
        assert j["stages"]["build123d_sandbox"] == "not_run"
        assert j["live_vlm_call"] is False
        assert j["session_id"]

        # a safe_gate-blocked session can never be clarified into geometry
        c = api_client.post(
            "/api/v2/drawing/clarify",
            json={"session_id": j["session_id"], "answers": {"q0": "whatever"}},
        )
        assert c.status_code == 409
        assert c.json()["error"]["code"] == "SAFE_GATE_BLOCKED"


@requires_fixtures
def test_api_extract_not_ready_then_clarify_partial_refused_and_complete_3d(api_client):
    png = _png("pub-dwg-02")
    with open(png, "rb") as fh:
        r = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "replay"},
        )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "needs_clarification"
    assert j["ready"] is False
    assert j["spec_v1"] is None and j["build"] is None and j["mesh"] is None and j["stl_base64"] is None
    assert j["stages"]["drawing_to_spec"] == "not_ready"
    assert j["stages"]["build123d_sandbox"] == "not_run"
    clar = j["clarification"]
    assert clar is not None
    controls = clar["controls"]
    assert [c["verbatim_question"] for c in controls] == j["open_questions"]
    assert len(controls) == 4
    sid = j["session_id"]

    answers = cs.CANONICAL_ANSWER_SETS["bracket"][0]["answers"]
    # partial answer (1/4) -> still ready=false, remaining questions listed, no geometry
    partial = {"q0_thickness": answers["q0_thickness"]}
    r2 = api_client.post("/api/v2/drawing/clarify", json={"session_id": sid, "answers": partial})
    assert r2.status_code == 200, r2.text
    p = r2.json()
    assert p["status"] == "incomplete"
    assert p["ready"] is False
    assert p["remaining_count"] == 3
    assert len(p["open_questions"]) == 3
    assert p["spec_v1"] is None and p["build"] is None
    assert p["mesh_summary"] is None and p["stl_base64"] is None

    # complete answers -> real build123d 3D through the API
    r3 = api_client.post("/api/v2/drawing/clarify", json={"session_id": sid, "answers": answers})
    assert r3.status_code == 200, r3.text
    c = r3.json()
    assert c["status"] == "clarified_ready"
    assert c["ready"] is True
    assert c["family"] == "bracket"
    build = c["build"]
    assert build["validate_spec_ok"] is True
    assert build["build_pass"] is True
    for gate in ("C1", "C2", "C3", "C4"):
        assert build["gates"][gate] == "pass"
    assert build["solid_count"] == 1
    assert build["bbox_mm"] == pytest.approx(CLARIFIED_BBOX["bracket"], abs=1e-4)
    assert build["volume_mm3"] == pytest.approx(CLARIFIED_VOLUME["bracket"], rel=1e-6, abs=1e-2)
    assert c["mesh_summary"]["triangles"] > 0
    assert c["stl_base64"]
    _assert_binary_stl(c["stl_base64"], expected_triangles=c["mesh_summary"]["triangles"])

    # provenance: user_clarification never disguised as drawing
    prov = c["provenance"]
    assert prov["user_clarification"], "user clarification provenance must be present"
    assert prov["drawing"], "drawing provenance must be preserved"
    assert set(prov["user_clarification"]).isdisjoint(prov["drawing"])
    rows = {row["name"]: row for row in c["parameters"]}
    for name in prov["user_clarification"]:
        row = rows[name]
        assert row["provenance"] == "user_clarification"
        assert row["source"] == "user_clarification"
        assert row["confirmed"] is True
        assert "user_clarification" in row["provenance_label"]
        assert "图纸提取" not in row["provenance_label"]
    for name in prov["drawing"]:
        row = rows[name]
        assert row["provenance"] == "drawing"
        assert row["source"] == "image_estimate"
        assert row["confirmed"] is False
        assert "drawing" in row["provenance_label"]
    for name in prov["derived"]:
        row = rows[name]
        assert row["provenance"] == "derived"
        assert row["derived"] is True
        assert row["derivation"]
    assert c["spec_v2"]["provenance"]["user_clarification"] == prov["user_clarification"]

    # session read-back
    g = api_client.get(f"/api/v2/drawing/sessions/{sid}")
    assert g.status_code == 200
    assert g.json()["status"] == "clarified_ready"


@requires_fixtures
def test_api_extract_ready_pub_dwg_01_returns_real_3d(api_client):
    png = _png("pub-dwg-01")
    with open(png, "rb") as fh:
        r = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "replay"},
        )
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "ready" and j["ready"] is True
    assert j["mode"] == "replay" and j["live_vlm_call"] is False
    assert j["stages"] == {
        "adapter": "replay",
        "safe_gate": "pass",
        "part_spec_v2_validation": "contract_ok",
        "drawing_to_spec": "ready",
        "validate_spec": "pass",
        "build123d_sandbox": "pass",
    }
    build = j["build"]
    assert build["build_pass"] is True and build["solid_count"] == 1
    for gate in ("C1", "C2", "C3", "C4"):
        assert build["gates"][gate] == "pass"
    assert build["bbox_mm"] == pytest.approx(ANALYTIC_BBOX["pub-dwg-01"], abs=1e-4)
    assert build["volume_mm3"] == pytest.approx(ANALYTIC_VOLUME["pub-dwg-01"], rel=1e-6, abs=1e-2)
    assert j["stl_base64"]
    _assert_binary_stl(j["stl_base64"], expected_triangles=j["mesh"]["triangles"])
    assert j["provenance"]["drawing"]


@requires_fixtures
def test_api_live_fail_closed_and_mock_contract(api_client, monkeypatch, fixture_records):
    net = _no_network(monkeypatch)
    for key in (
        "GEMINI_API_KEY",
        "AIS_VLM_API_KEY",
        "AIS_VLM_PROVIDER",
        "AIS_VLM_MODEL",
        "AIS_ENABLE_LIVE_VLM",
        di.ENV_ENABLE_LIVE_VLM,
    ):
        monkeypatch.delenv(key, raising=False)
    png = _png("pub-dwg-01")

    # live VLM is enabled by default on the server, but with no local key it still
    # fails closed with 503 LIVE_VLM_NOT_CONFIGURED (no fallback, no HTTP).
    with open(png, "rb") as fh:
        r = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "live"},
        )
    assert r.status_code == 503
    err = r.json()
    assert err["ok"] is False and err["error"]["code"] == "LIVE_VLM_NOT_CONFIGURED"
    assert err["error"]["live_vlm_call"] is False
    assert err["error"]["real_vlm_connected"] is False

    # Explicit enable_live_vlm=False switches live off: 403 LIVE_VLM_NOT_AUTHORIZED.
    settings_off = load_settings(root=api_client.app.state.settings.data_dir.parent, env={})
    settings_off.data_dir = api_client.app.state.settings.data_dir
    settings_off.sandbox = api_client.app.state.settings.sandbox
    app_off = create_app(settings=settings_off, enable_live_vlm=False)
    with TestClient(app_off) as client_off:
        with open(png, "rb") as fh:
            r_off = client_off.post(
                "/api/v2/drawing/extract",
                files={"file": (png.name, fh, "image/png")},
                data={"mode": "live"},
            )
    assert r_off.status_code == 403
    assert r_off.json()["error"]["code"] == "LIVE_VLM_NOT_AUTHORIZED"
    assert r_off.json()["error"]["live_vlm_call"] is False
    assert net == []

    # mock contract: caller-supplied mock_prediction, zero external calls, dry-run build
    record = fixture_records["pub-dwg-01"]
    with open(png, "rb") as fh:
        r2 = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "mock", "mock_prediction": json.dumps(record), "build": "0"},
        )
    assert r2.status_code == 200, r2.text
    m = r2.json()
    assert m["mode"] == "mock" and m["source"] == "mock"
    assert m["status"] == "ready_dryrun" and m["ready"] is True
    assert m["stages"]["build123d_sandbox"] == "not_run"
    assert m["stl_base64"] is None
    assert net == []

    # mock without mock_prediction -> 422; invalid JSON -> 422
    with open(png, "rb") as fh:
        r3 = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "mock"},
        )
    assert r3.status_code == 422
    assert r3.json()["error"]["code"] == "MOCK_PREDICTION_REQUIRED"
    with open(png, "rb") as fh:
        r4 = api_client.post(
            "/api/v2/drawing/extract",
            files={"file": (png.name, fh, "image/png")},
            data={"mode": "mock", "mock_prediction": "{not json"},
        )
    assert r4.status_code == 422
    assert r4.json()["error"]["code"] == "INVALID_MOCK_PREDICTION"

    # replay miss -> 404; unknown session -> 404
    bogus = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    r5 = api_client.post(
        "/api/v2/drawing/extract",
        files={"file": ("unknown.png", bogus, "image/png")},
        data={"mode": "replay"},
    )
    assert r5.status_code == 404
    assert r5.json()["error"]["code"] == "REPLAY_FIXTURE_NOT_FOUND"
    r6 = api_client.post(
        "/api/v2/drawing/clarify", json={"session_id": "does-not-exist", "answers": {}}
    )
    assert r6.status_code == 404
    assert r6.json()["error"]["code"] == "SESSION_NOT_FOUND"
    assert net == []


# ---------------------------------------------------------------------------
# 5. Clarification completion for the 4 ready=false parts (real build123d 3D)
# ---------------------------------------------------------------------------
@requires_fixtures
@pytest.mark.parametrize("iid", NOT_READY_IDS)
def test_clarification_completion_real_3d_and_provenance_labels(clarified_4, iid):
    family = FAMILY_BY_NOT_READY[iid]
    out = clarified_4[iid]
    assert out["status"] == "clarified_ready"
    assert out["ready"] is True
    assert out["family"] == family
    build = out["build"]
    assert build["validate_spec_ok"] is True
    assert build["build_pass"] is True
    for gate in ("C1", "C2", "C3", "C4"):
        assert build["gates"][gate] == "pass"
    assert build["solid_count"] == 1
    assert build["bbox_mm"] == pytest.approx(CLARIFIED_BBOX[family], abs=1e-4)
    assert build["volume_mm3"] == pytest.approx(CLARIFIED_VOLUME[family], rel=1e-6, abs=1e-2)
    assert out["mesh_summary"]["triangles"] > 0
    assert out["stl_base64"]
    _assert_binary_stl(out["stl_base64"], expected_triangles=out["mesh_summary"]["triangles"])

    prov = out["provenance"]
    assert prov["user_clarification"], f"{family}: expected user_clarification params"
    assert prov["drawing"], f"{family}: expected drawing params preserved"
    assert set(prov["user_clarification"]).isdisjoint(prov["drawing"])
    assert prov["labels"]["user_clarification"] == "人工确认 (user_clarification)"
    assert prov["labels"]["drawing"] == "图纸提取 (drawing)"

    rows = {row["name"]: row for row in out["parameters"]}
    for name in prov["user_clarification"]:
        row = rows[name]
        assert row["provenance"] == "user_clarification", (family, name)
        assert row["source"] == "user_clarification"
        assert row["confirmed"] is True
        assert row["provenance_label"] == "人工确认 (user_clarification)"
        assert row["name"] not in prov["drawing"]
        assert "clarification_note" in row and row["clarification_note"]
    for name in prov["drawing"]:
        row = rows[name]
        assert row["provenance"] == "drawing", (family, name)
        assert row["source"] == "image_estimate"
        assert row["confirmed"] is False
        assert row["provenance_label"] == "图纸提取 (drawing)"
    for name in prov["derived"]:
        row = rows[name]
        assert row["provenance"] == "derived"
        assert row["derived"] is True
        assert row["derivation"]
    for row in out["parameters"]:
        assert row["provenance"] in ("drawing", "user_clarification", "derived")

    spec_prov = out["spec_v2"]["provenance"]
    assert spec_prov["user_clarification"] == prov["user_clarification"]
    assert spec_prov["drawing"] == prov["drawing"]
    assert spec_prov["derived"] == prov["derived"]


@requires_fixtures
def test_clarification_with_no_answers_stays_ready_false_and_no_3d(fixture_records):
    adapter = DrawingIntakeAdapter(fixture_dir=FIXTURE_DIR)
    png = _png("pub-dwg-09")
    intake = adapter.extract(png.read_bytes(), filename=png.name, content_type="image/png")
    record, _ = prepare_record(intake.prediction)
    out = run_clarification(record, {}, build=True)
    assert out["status"] == "incomplete"
    assert out["ready"] is False
    assert out["remaining_count"] == 6
    assert len(out["open_questions"]) == 6
    assert out["spec_v1"] is None and out["build"] is None
    assert out["stl_base64"] is None and out["mesh_summary"] is None


# ---------------------------------------------------------------------------
# 6. Minimal UI/JS wiring static checks
# ---------------------------------------------------------------------------
def test_web_ui_drawing_wiring_and_js_syntax():
    html = (REPO_ROOT / "ais" / "web" / "index.html").read_text(encoding="utf-8")
    js = (REPO_ROOT / "ais" / "web" / "app.js").read_text(encoding="utf-8")
    for token in (
        'id="drawing-intake"',
        'id="drawing-form"',
        'id="drawing-file"',
        'id="drawing-mode"',
        'id="drawing-result"',
        "accept=\"image/png,image/jpeg,image/webp\"",
    ):
        assert token in html, f"missing HTML wiring token: {token}"
    for token in (
        "/api/v2/drawing/extract",
        "/api/v2/drawing/clarify",
        "FormData",
        "stl_base64",
        "safe_gate",
        "verbatim_question",
        "onDrawingExtract",
        "onDrawingClarify",
        "collectDrawingAnswers",
    ):
        assert token in js, f"missing JS wiring token: {token}"
    # zero external CDN/network references introduced by the wiring
    for blob in (html, js):
        assert "http://" not in blob and "https://" not in blob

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
