"""Live VLM enabled-by-default wiring (server + default Gemini provider).

Covers the approved minimal change that turns live VLM on by default while
keeping every safety invariant intact:

  1. ``create_app()`` defaults to ``enable_live_vlm=True`` but with no local
     vision key (and no injected provider/client) ``POST /api/v2/drawing/extract``
     with ``mode="live"`` fails closed with HTTP 503 ``LIVE_VLM_NOT_CONFIGURED``
     — never falls back to replay/mock, zero HTTP calls.
  2. Explicit ``enable_live_vlm=False`` OR ``AIS_ENABLE_LIVE_VLM=0/false/off``
     switches live off: HTTP 403 ``LIVE_VLM_NOT_AUTHORIZED``.
  3. ``enable_live_vlm=True`` + injected ``vlm_provider`` goes through
     ``LiveVLMAdapter(enabled=True)``: ``vlm-part-spec-v2-v4`` prompt +
     ``check_vlm_output`` + ``check_vlm_semantics`` + single merged repair
     budget (``repair_rounds <= 1``) + ``VLMAuditRecord`` (raw_output / SHA-256 /
     prompt_sha256 / image_sha256 / model_name / temperature / UTC timestamp /
     error) + full redaction + ``evaluate_safe_gate``.
  4. Default Gemini provider factory (``build_gemini_vlm_provider``) is only
     available when a local Gemini key exists, sends the v2-v4 system prompt
     and never leaks the key into logs / audit / returned dicts.

All fixtures are inline; ZERO network, ZERO external files (tmp_path only),
ZERO paid API calls, ZERO ground-truth reading.
"""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.config import load_settings  # noqa: E402
from ais.llm.vlm_client import (  # noqa: E402
    VLM_PROMPT_VERSION_V2_V4,
    VLM_SYSTEM_INSTRUCTION_V2_V4,
    GeminiVLMClient,
    GeminiVLMProvider,
    LiveVLMAdapter,
    VLMConfig,
    VLMProviderRequest,
    VLMProviderResponse,
    VLMResponseError,
    build_gemini_vlm_provider,
)
from ais.pipeline import drawing_intake as di  # noqa: E402
from ais.pipeline.drawing_intake import DrawingIntakeAdapter  # noqa: E402
from ais.server import create_app  # noqa: E402

_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_EXPECTED_PROMPT_SHA = hashlib.sha256(
    VLM_SYSTEM_INSTRUCTION_V2_V4.encode("utf-8")
).hexdigest()
_IMAGE_SHA = hashlib.sha256(_DUMMY_PNG).hexdigest()
_SECRET_ENV_KEY = "FAKE_GEMINI_SECRET_KEY_1122334455"

_VLM_ENV_KEYS = (
    "GEMINI_API_KEY",
    "AIS_VLM_API_KEY",
    "AIS_VLM_PROVIDER",
    "AIS_VLM_MODEL",
    "AIS_VLM_BASE_URL",
    "AIS_VLM_MAX_RETRIES",
    "AIS_VLM_RETRY_BACKOFF_SECONDS",
    "AIS_VLM_FALLBACK_MODELS",
    "AIS_VLM_OPENAI_API_KEY",
    "OPENAI_API_KEY",
    "AIS_ENABLE_LIVE_VLM",
    di.ENV_ENABLE_LIVE_VLM,
)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    calls: list = []

    def _boom(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("network call attempted in live VLM enabled unit test")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    return calls


@pytest.fixture(autouse=True)
def _clear_vlm_env(monkeypatch):
    for key in _VLM_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# Inline PartSpec v2 fixtures (valid mounting plate)
# ---------------------------------------------------------------------------
def _p(
    name: str,
    value: float,
    *,
    mn: float | None = None,
    mx: float | None = None,
    criticality: str = "secondary",
    evidence_ref: str = "E1",
    description: str | None = None,
    confidence: float = 0.99,
) -> dict:
    v = float(value)
    lo = (v - 1.0) if mn is None else mn
    hi = (v + 1.0) if mx is None else mx
    return {
        "name": name,
        "value": v,
        "unit": "mm",
        "min": lo,
        "max": hi,
        "description": description or f"{name} 尺寸",
        "source": "image_estimate",
        "confirmed": False,
        "criticality": criticality,
        "confidence": confidence,
        "evidence_ref": evidence_ref,
        "estimate_note": f"标注 {name}={value}",
    }


def _q(qid: str, target: str, text: str) -> dict:
    return {
        "id": qid,
        "target_kind": "parameter",
        "target_id": target,
        "question": text,
        "blocking": True,
        "status": "open",
    }


def _valid_plate(image_id: str, *, summary_suffix: str = "") -> dict:
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "带四安装孔的矩形安装板",
        "summary": "带圆角的矩形安装板 100x60x8 mm，4 个 Ø6 通孔。" + summary_suffix,
        "evidence": [
            {
                "id": "E1",
                "image_id": image_id,
                "view_type": "top",
                "bbox_norm": {"x1": 0.05, "y1": 0.05, "x2": 0.65, "y2": 0.85},
                "note": "顶视图：100、60、4xØ6、10、R5",
            },
            {
                "id": "E2",
                "image_id": image_id,
                "view_type": "front",
                "bbox_norm": {"x1": 0.08, "y1": 0.78, "x2": 0.65, "y2": 0.88},
                "note": "前视图：厚度 8",
            },
        ],
        "parameters": [
            _p("length", 100, mn=99, mx=101, criticality="critical", description="总长"),
            _p("width", 60, mn=59, mx=61, criticality="critical", description="总宽"),
            _p("height", 8, mn=7.8, mx=8.2, criticality="critical", evidence_ref="E2", description="厚度"),
            _p("hole_diameter", 6, mn=5.8, mx=6.2, criticality="critical", description="孔径"),
            _p("corner_radius", 5, mn=4.8, mx=5.2, description="圆角半径"),
            _p("hole_inset", 10, mn=9.8, mx=10.2, criticality="critical", description="孔边距"),
        ],
        "constraints": [],
        "features": [
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": "length"},
                    "width": {"param": "width"},
                    "height": {"param": "height"},
                },
            },
            {
                "id": "F2",
                "type": "corner_fillet",
                "params": {"radius": {"param": "corner_radius"}},
            },
            {
                "id": "F3",
                "type": "through_hole",
                "params": {"diameter": {"param": "hole_diameter"}},
                "positions": {"kind": "corners", "inset_param": "hole_inset"},
                "axis": "z",
            },
        ],
        "assumptions": [
            {
                "id": "A1",
                "text": "四个通孔关于板的中心对称分布。",
                "source": "ai_default",
                "affects": ["F3"],
            }
        ],
        "open_questions": [
            _q("Q1", "length", "请确认视觉读数 100 mm 是否准确"),
            _q("Q2", "width", "请确认视觉读数 60 mm 是否准确"),
            _q("Q3", "height", "请确认视觉读数 8 mm 是否准确"),
            _q("Q4", "hole_diameter", "请确认视觉读数 6 mm 是否准确"),
            _q("Q5", "hole_inset", "请确认视觉读数 10 mm 是否准确"),
        ],
    }


def _broken_structural_plate(image_id: str) -> dict:
    spec = _valid_plate(image_id)
    spec["evidence"][1]["view_type"] = "side"  # out-of-enum → round-1 error
    return spec


def _dumps(spec: dict) -> str:
    return json.dumps(spec, ensure_ascii=False)


class _RecordingProvider:
    def __init__(self, responder):
        self.calls: list[VLMProviderRequest] = []
        self._responder = responder

    def __call__(self, request: VLMProviderRequest):
        self.calls.append(request)
        return self._responder(request)


def _settings(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    return settings


def _post_live_multipart(client: TestClient, *, build: str = "0"):
    return client.post(
        "/api/v2/drawing/extract",
        files={"file": ("drawing.png", _DUMMY_PNG, "image/png")},
        data={"mode": "live", "build": build, "include_stl": "0"},
    )


def _assert_utc_z(ts: str) -> None:
    assert isinstance(ts, str) and ts.endswith("Z")
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert dt.tzinfo is not None
    assert dt.utcoffset() == timezone.utc.utcoffset(dt)


# ---------------------------------------------------------------------------
# 1. Default enabled, no key -> 503 LIVE_VLM_NOT_CONFIGURED (fail-closed)
# ---------------------------------------------------------------------------
def test_default_server_live_enabled_but_no_key_returns_503(tmp_path, _no_network):
    settings = _settings(tmp_path)
    app = create_app(settings=settings)
    adapter = app.state.drawing_adapter
    assert adapter.enable_live_vlm is True
    assert adapter.live_opt_in() is True
    assert app.state.drawing_enable_live_vlm is True
    assert app.state.drawing_enable_live_vlm_default is True

    with TestClient(app) as client:
        c = client.get("/api/v2/drawing/contract")
        assert c.status_code == 200
        doc = c.json()
        assert doc["default_mode"] == "replay"  # request default stays replay
        assert doc["modes"] == ["replay", "mock", "live"]
        assert doc["zero_external_calls_by_default"] is True
        assert doc["live_vlm_enabled"] is True
        assert doc["live_vlm_enabled_by_default"] is True
        assert "AIS_ENABLE_LIVE_VLM" in doc["live_vlm_opt_in"]

        # multipart upload, mode=live, no key -> 503 (never replay/mock, no HTTP)
        r = _post_live_multipart(client)
        assert r.status_code == 503, r.text
        err = r.json()
        assert err["ok"] is False
        assert err["error"]["code"] == "LIVE_VLM_NOT_CONFIGURED"
        assert err["error"]["live_vlm_call"] is False
        assert err["error"]["real_vlm_connected"] is False
        assert "mode" in err["error"] and err["error"]["mode"] == "live"

        # JSON+base64 upload path behaves identically
        rj = client.post(
            "/api/v2/drawing/extract",
            json={
                "filename": "drawing.png",
                "content_type": "image/png",
                "image_base64": base64.b64encode(_DUMMY_PNG).decode("ascii"),
                "mode": "live",
                "build": False,
            },
        )
        assert rj.status_code == 503
        assert rj.json()["error"]["code"] == "LIVE_VLM_NOT_CONFIGURED"
        assert "ok" in rj.json() and rj.json()["ok"] is False

    assert _no_network == []


# ---------------------------------------------------------------------------
# 2. Explicit disable / env kill switch -> 403 LIVE_VLM_NOT_AUTHORIZED
# ---------------------------------------------------------------------------
def test_explicit_disable_and_env_kill_switch_return_403(tmp_path, monkeypatch, _no_network):
    # explicit enable_live_vlm=False
    app_off = create_app(settings=_settings(tmp_path), enable_live_vlm=False)
    assert app_off.state.drawing_adapter.live_opt_in() is False
    assert app_off.state.drawing_enable_live_vlm_default is False
    with TestClient(app_off) as client:
        doc = client.get("/api/v2/drawing/contract").json()
        assert doc["live_vlm_enabled"] is False
        assert doc["live_vlm_enabled_by_default"] is False
        r = _post_live_multipart(client)
        assert r.status_code == 403, r.text
        err = r.json()
        assert err["ok"] is False
        assert err["error"]["code"] == "LIVE_VLM_NOT_AUTHORIZED"
        assert err["error"]["live_vlm_call"] is False
        # mode=replay/mock still zero-external-call paths (no 403 from live gate)
        r_bad = client.post(
            "/api/v2/drawing/extract",
            files={"file": ("drawing.png", _DUMMY_PNG, "image/png")},
            data={"mode": "mock"},
        )
        assert r_bad.status_code == 422  # mock without mock_prediction, not 403

    # env one-key kill switch: 0 / false / off (case-insensitive)
    for value in ("0", "false", "off", "FALSE", " Off "):
        monkeypatch.setenv("AIS_ENABLE_LIVE_VLM", value)
        app = create_app(settings=_settings(tmp_path))
        assert app.state.drawing_adapter.live_opt_in() is False, value
        assert app.state.drawing_enable_live_vlm_default is False
        with TestClient(app) as client:
            doc = client.get("/api/v2/drawing/contract").json()
            assert doc["live_vlm_enabled"] is False
            assert doc["live_vlm_enabled_by_default"] is False
            r = _post_live_multipart(client)
        assert r.status_code == 403, f"{value}: {r.text}"
        assert r.json()["error"]["code"] == "LIVE_VLM_NOT_AUTHORIZED"

    # hard kill switch wins even over an explicit enable_live_vlm=True
    monkeypatch.setenv("AIS_ENABLE_LIVE_VLM", "0")
    app_force_off = create_app(settings=_settings(tmp_path), enable_live_vlm=True)
    assert app_force_off.state.drawing_adapter.live_opt_in() is False
    with TestClient(app_force_off) as client:
        assert _post_live_multipart(client).status_code == 403

    # env on value never overrides an explicit enable_live_vlm=False
    monkeypatch.setenv("AIS_ENABLE_LIVE_VLM", "1")
    app_on = create_app(settings=_settings(tmp_path), enable_live_vlm=False)
    assert app_on.state.drawing_adapter.live_opt_in() is False
    # and an explicit on with no key is authorized but not configured -> 503
    app_on2 = create_app(settings=_settings(tmp_path), enable_live_vlm=True)
    assert app_on2.state.drawing_adapter.live_opt_in() is True
    with TestClient(app_on2) as client:
        r = _post_live_multipart(client)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "LIVE_VLM_NOT_CONFIGURED"
    assert _no_network == []


# ---------------------------------------------------------------------------
# 3. Injected provider -> full LiveVLMAdapter path, audit, redaction, safe_gate
# ---------------------------------------------------------------------------
def test_server_injected_provider_full_live_adapter_audit_redaction_safe_gate(
    tmp_path, monkeypatch, _no_network
):
    monkeypatch.setenv("GEMINI_API_KEY", _SECRET_ENV_KEY)
    provider = _RecordingProvider(
        lambda req: _dumps(_valid_plate(req.image_id, summary_suffix=f" key={_SECRET_ENV_KEY}"))
    )
    audit_dir = tmp_path / "live-audit"
    app = create_app(
        settings=_settings(tmp_path),
        vlm_provider=provider,
        live_vlm_model_name="test-injected-model",
        live_vlm_temperature=0.0,
        live_vlm_audit_dir=audit_dir,
    )
    with TestClient(app) as client:
        r = _post_live_multipart(client, build="0")
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["mode"] == "live" and j["source"] == "live_vlm"
        assert j["live_vlm_call"] is True and j["real_vlm_connected"] is True
        assert j["model_used"] == "test-injected-model"
        # valid output in v2-v4 still requires human confirmation (never auto-builds)
        assert j["status"] == "needs_confirmation"
        assert j["ready"] is False and j["confirmed"] is False
        assert j["build"] is None and j["stl_base64"] is None
        assert j["stages"] == {
            "adapter": "live",
            "safe_gate": "needs_confirmation",
            "part_spec_v2_validation": "contract_ok",
            "drawing_to_spec": "not_ready",
            "validate_spec": "not_run",
            "build123d_sandbox": "not_run",
        }
        assert j["spec_v1"] is None  # no v1 spec / no build until human confirmation

        rep = j["repair"]
        assert rep["prompt_version"] == VLM_PROMPT_VERSION_V2_V4 == "vlm-part-spec-v2-v4"
        assert rep["prompt_sha256"] == _EXPECTED_PROMPT_SHA
        assert rep["status"] == "valid_clean"
        assert rep["valid_clean"] is True
        assert rep["repair_rounds"] == 0 and rep["call_count"] == 1
        assert rep["model_name"] == "test-injected-model"
        assert rep["temperature"] == 0.0
        assert rep["image_sha256"] == _IMAGE_SHA
        assert len(rep["audit_records"]) == 1
        rec = rep["audit_records"][0]
        assert rec["prompt_version"] == "vlm-part-spec-v2-v4"
        assert rec["prompt_sha256"] == _EXPECTED_PROMPT_SHA
        assert rec["image_id"] == j["image_id"]
        assert rec["image_sha256"] == _IMAGE_SHA
        assert rec["model_name"] == "test-injected-model"
        assert rec["temperature"] == 0.0
        assert rec["error"] is None and rec["ok"] is True
        assert rec["raw_output_sha256"] == hashlib.sha256(
            rec["raw_output"].encode("utf-8")
        ).hexdigest()
        _assert_utc_z(rec["timestamp"])

        # audit persisted to disk and completely redacted
        assert len(rep["audit_files"]) == 1
        audit_file = Path(rep["audit_files"][0])
        assert audit_file.is_file() and audit_file.parent == audit_dir
        audit_text = audit_file.read_text(encoding="utf-8")
        assert _SECRET_ENV_KEY not in audit_text
        assert _SECRET_ENV_KEY not in json.dumps(j, ensure_ascii=False)
        assert "[REDACTED]" in rec["raw_output"]
        for required in (
            "raw_output",
            "raw_output_sha256",
            "prompt_sha256",
            "image_sha256",
            "model_name",
            "temperature",
            "timestamp",
            "error",
        ):
            assert required in rec

        # provider got exactly one request carrying the real v2-v4 system prompt
        assert len(provider.calls) == 1
        req = provider.calls[0]
        assert req.prompt_version == "vlm-part-spec-v2-v4"
        assert req.system_instruction == VLM_SYSTEM_INSTRUCTION_V2_V4
        assert req.prompt_sha256 == _EXPECTED_PROMPT_SHA
        assert req.image_id == j["image_id"]
        assert req.image_sha256 == _IMAGE_SHA
        assert req.model_name == "test-injected-model"

        # session read-back keeps the same result
        g = client.get(f"/api/v2/drawing/sessions/{j['session_id']}")
        assert g.status_code == 200
        assert g.json()["status"] == "needs_confirmation"
        assert g.json()["repair"]["prompt_version"] == "vlm-part-spec-v2-v4"
    assert _no_network == []


def test_server_injected_provider_single_repair_and_safe_gate_block(
    tmp_path, monkeypatch, _no_network
):
    monkeypatch.setenv("GEMINI_API_KEY", _SECRET_ENV_KEY)
    audit_dir = tmp_path / "repair-audit"
    provider = _RecordingProvider(
        lambda req: _dumps(
            _broken_structural_plate(req.image_id)
            if req.attempt_index == 1
            else _valid_plate(req.image_id)
        )
    )
    app = create_app(
        settings=_settings(tmp_path),
        vlm_provider=provider,
        live_vlm_model_name="test-repair-model",
        live_vlm_audit_dir=audit_dir,
    )
    with TestClient(app) as client:
        r = _post_live_multipart(client, build="0")
        assert r.status_code == 200, r.text
        j = r.json()
        rep = j["repair"]
        assert rep["repair_rounds"] == 1
        assert rep["repaired_ok"] is True and rep["valid_clean"] is True
        assert rep["call_count"] == 2 and rep["max_repairs"] == 1
        assert rep["status"] == "repaired_ok"
        assert len(rep["audit_records"]) == 2
        assert [rec["attempt_index"] for rec in rep["audit_records"]] == [1, 2]
        assert [rec["repair_rounds"] for rec in rep["audit_records"]] == [0, 1]
        for rec in rep["audit_records"]:
            _assert_utc_z(rec["timestamp"])
            assert rec["ok"] is True and rec["error"] is None
        assert len(list(audit_dir.glob("vlm-audit-attempt-*.json"))) == 2
        assert len(provider.calls) == 2
        # both rounds carry the SAME image and image_id
        assert provider.calls[0].image_id == provider.calls[1].image_id == j["image_id"]
        assert provider.calls[0].image_sha256 == provider.calls[1].image_sha256 == _IMAGE_SHA
        assert provider.calls[0].attempt_index == 1 and provider.calls[0].round_index == 1
        assert provider.calls[1].attempt_index == 2 and provider.calls[1].round_index == 2
        assert j["status"] == "needs_confirmation" and j["ready"] is False

    # Always-broken output: exactly 2 calls (no round 3), blocked by safe_gate,
    # never enters validate_spec / build123d, no spec_v1 / 3D.
    bad_provider = _RecordingProvider(lambda req: _dumps(_broken_structural_plate(req.image_id)))
    app_bad = create_app(
        settings=_settings(tmp_path),
        vlm_provider=bad_provider,
        live_vlm_model_name="test-bad-model",
        live_vlm_audit_dir=tmp_path / "bad-audit",
    )
    with TestClient(app_bad) as client:
        r_bad = _post_live_multipart(client, build="0")
        assert r_bad.status_code == 200, r_bad.text
        jb = r_bad.json()
        assert len(bad_provider.calls) == 2  # strictly one repair round, never 3
        assert jb["repair"]["repair_rounds"] == 1
        assert jb["repair"]["repaired_ok"] is False
        assert jb["repair"]["valid_clean"] is False
        assert jb["repair"]["status"] == "repair_failed"
        assert jb["status"] == "safe_gate_blocked"
        assert jb["ready"] is False
        assert jb["safe_gate"]["triggered"] is True
        assert jb["safe_gate"]["blocks_codegen"] is True
        assert jb["spec_v2"] is None and jb["spec_v1"] is None
        assert jb["build"] is None and jb["stl_base64"] is None
        assert jb["stages"]["drawing_to_spec"] == "not_run"
        assert jb["stages"]["validate_spec"] == "not_run"
        assert jb["stages"]["build123d_sandbox"] == "not_run"
        assert _SECRET_ENV_KEY not in json.dumps(jb, ensure_ascii=False)
    assert _no_network == []


# ---------------------------------------------------------------------------
# 4. Default Gemini provider factory (v2-v4 prompt, key present only, redaction)
# ---------------------------------------------------------------------------
def _gemini_envelope(text: str) -> str:
    return json.dumps(
        {
            "candidates": [
                {"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}
            ],
            "usageMetadata": {"totalTokenCount": 42},
        },
        ensure_ascii=False,
    )


def test_gemini_provider_factory_requires_key_and_uses_v2_v4():
    assert build_gemini_vlm_provider(env={}) is None
    assert build_gemini_vlm_provider(env={"AIS_VLM_PROVIDER": "none"}) is None

    key = _SECRET_ENV_KEY
    env = {
        "GEMINI_API_KEY": key,
        "AIS_VLM_MODEL": "gemini-flash-lite-latest",
        "AIS_VLM_FALLBACK_MODELS": "",
        "AIS_VLM_MAX_RETRIES": "0",
    }
    calls: list = []

    def transport(url, headers, payload, timeout):
        calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        return 200, _gemini_envelope(_dumps(_valid_plate("upload-gemini-01")))

    provider = build_gemini_vlm_provider(env=env, transport=transport)
    assert isinstance(provider, GeminiVLMProvider)
    assert provider.model_name == "gemini-flash-lite-latest"
    # key never in repr / safe_dict-like surfaces
    assert key not in repr(provider)
    assert key not in repr(provider.config)
    assert key not in json.dumps(provider.config.safe_dict())

    live = LiveVLMAdapter(
        enabled=True,
        provider=provider,
        model_name="gemini-flash-lite-latest",
        temperature=0.0,
        env=env,
    )
    res = live.run(_DUMMY_PNG, image_id="upload-gemini-01")
    assert res.ok is True and res.status == "valid_clean" and res.repair_rounds == 0
    assert res.model_name == "gemini-flash-lite-latest"
    assert len(calls) == 1
    call = calls[0]
    assert call["url"].endswith("/models/gemini-flash-lite-latest:generateContent")
    assert call["headers"]["x-goog-api-key"] == key
    payload = call["payload"]
    assert payload["systemInstruction"]["parts"][0]["text"] == VLM_SYSTEM_INSTRUCTION_V2_V4
    parts = payload["contents"][0]["parts"]
    assert any("inlineData" in p and p["inlineData"]["mimeType"] == "image/png" for p in parts)
    assert any("inlineData" in p and p["inlineData"]["data"] for p in parts)
    assert parts[-1]["text"].startswith("请识别随本消息提供的工程图/产品照片")
    assert payload["generationConfig"]["temperature"] == 0.0
    assert payload["generationConfig"]["responseMimeType"] == "application/json"
    # returned result + audit records never contain the key
    blob = json.dumps(res.to_dict(), ensure_ascii=False)
    assert key not in blob
    assert res.audit_records[0].prompt_version == "vlm-part-spec-v2-v4"
    assert res.audit_records[0].prompt_sha256 == _EXPECTED_PROMPT_SHA
    assert res.audit_records[0].raw_output == _dumps(_valid_plate("upload-gemini-01"))
    assert res.audit_records[0].raw_output_sha256 == hashlib.sha256(
        res.audit_records[0].raw_output.encode("utf-8")
    ).hexdigest()


def test_drawing_intake_default_gemini_client_routes_through_live_adapter():
    key = _SECRET_ENV_KEY
    env = {
        "GEMINI_API_KEY": key,
        "AIS_VLM_MODEL": "gemini-flash-lite-latest",
        "AIS_VLM_FALLBACK_MODELS": "",
        "AIS_VLM_MAX_RETRIES": "0",
    }
    calls: list = []

    expected_iid = "upload-" + _IMAGE_SHA[:12]

    def transport(url, headers, payload, timeout):
        calls.append(payload)
        return 200, _gemini_envelope(_dumps(_valid_plate(expected_iid)))

    cfg = VLMConfig.from_env(env)
    client = GeminiVLMClient(cfg, transport=transport)
    adapter = DrawingIntakeAdapter(enable_live_vlm=True, vlm_client=client, env=env)
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )
    assert intake.mode == "live" and intake.source == "live_vlm"
    assert intake.live_vlm_call is True and intake.real_vlm_connected is True
    assert len(calls) == 1
    rep = intake.repair
    assert rep is not None
    assert rep["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rep["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rep["valid_clean"] is True and rep["repair_rounds"] == 0
    assert rep["audit_records"] and rep["audit_records"][0]["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rep["audit_records"][0]["model_name"] == "gemini-flash-lite-latest"
    assert rep["audit_records"][0]["image_id"] == expected_iid
    blob = json.dumps(rep, ensure_ascii=False)
    assert key not in blob
    assert "[REDACTED]" not in blob  # clean output stays untouched


def test_gemini_provider_http_error_redacts_key():
    key = _SECRET_ENV_KEY
    env = {
        "GEMINI_API_KEY": key,
        "AIS_VLM_MODEL": "gemini-flash-lite-latest",
        "AIS_VLM_FALLBACK_MODELS": "",
        "AIS_VLM_MAX_RETRIES": "0",
    }

    def transport(url, headers, payload, timeout):
        return 503, json.dumps({"error": {"message": f"high demand key={key}"}})

    provider = build_gemini_vlm_provider(env=env, transport=transport)
    assert provider is not None
    req = VLMProviderRequest(
        prompt_version="vlm-part-spec-v2-v4",
        prompt_sha256=_EXPECTED_PROMPT_SHA,
        system_instruction=VLM_SYSTEM_INSTRUCTION_V2_V4,
        messages=({"role": "user", "content": "识别图纸"},),
        image_id="upload-error-01",
        image_sha256=_IMAGE_SHA,
        image_bytes=_DUMMY_PNG,
        image_payload={"mime_type": "image/png"},
        model_name="gemini-flash-lite-latest",
    )
    with pytest.raises(VLMResponseError) as ei:
        provider(req)
    assert key not in str(ei.value)
    assert "[REDACTED]" in str(ei.value)

    live = LiveVLMAdapter(enabled=True, provider=provider, env=env)
    res = live.run(_DUMMY_PNG, image_id="upload-error-01")
    assert res.status == "provider_error"
    assert res.ok is False and res.blocks_codegen is True
    assert res.call_count == 1 and res.repair_rounds == 0  # no repair after provider error
    assert key not in json.dumps(res.to_dict(), ensure_ascii=False)
