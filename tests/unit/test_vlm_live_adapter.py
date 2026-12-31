"""Unit tests for the approved Live VLM Adapter (Pachat #406).

All fixtures are inline; ZERO network, ZERO external files (tmp_path is only
used as an explicitly requested audit output directory), ZERO paid API calls.

Covered mandatory requirements:
  1. ``disabled`` (default ``enabled=False``) → fail-closed immediately
     (``LIVE_VLM_NOT_AUTHORIZED``), provider call count == 0, no network.
  2. ``first_pass`` clean → ``repair_rounds=0``, ``valid_clean=True``,
     ``drawing_intake`` status ``needs_confirmation``, audit metadata complete
     (prompt version, exact v2-v4 SHA-256, image_id, model_name, temperature).
  3. ``repaired_ok`` (Round 1 error → single repair carrying the SAME image &
     image_id → Round 2 clean) → ``repair_rounds=1``, ``repaired_ok=True``,
     ``drawing_intake`` status ``needs_confirmation``; both attempts' raw text +
     SHA-256 persisted to ``tmp_path`` audit dir.
  4. ``repair_still_blocking`` (Round 1 error → Round 2 still semantic blocking
     or structural error or turns into ambiguity_refusal) → ``repair_rounds=1``,
     ``repaired_ok=False``, ``blocks_codegen=True``, provider call count == 2
     (NO Round 3), never enters build.
  5. ``provider_error`` & ``provider_timeout`` (& empty/non-string garbage) →
     fail-closed immediately (``LIVE_VLM_PROVIDER_ERROR``, ``blocks_codegen=True``,
     ``ok=False``), NO fallback to v2-v3/mock/replay, secret-like text redacted.
  6. ``audit_metadata_and_redaction`` → prompt_version == "vlm-part-spec-v2-v4",
     prompt_sha256 == sha256(VLM_SYSTEM_INSTRUCTION_V2_V4), model_name,
     temperature, image_id, raw output persisted to audit_dir, zero API key
     leakage in audit JSON/logs/returned dict.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.llm.vlm_client import (  # noqa: E402
    LIVE_VLM_NOT_AUTHORIZED_CODE,
    LIVE_VLM_PROVIDER_ERROR_CODE,
    VLM_PROMPT_VERSION_V2_V3,
    VLM_PROMPT_VERSION_V2_V4,
    VLM_SYSTEM_INSTRUCTION_V2_V3,
    VLM_SYSTEM_INSTRUCTION_V2_V4,
    LiveVLMAdapter,
    VLMAuditRecord,
    VLMLiveNotAuthorizedError,
    VLMProviderRequest,
    VLMProviderResponse,
)
from ais.pipeline import drawing_intake as di  # noqa: E402
from ais.pipeline.drawing_intake import (  # noqa: E402
    DrawingIntakeAdapter,
    LiveVlmNotAuthorizedError,
    run_drawing_pipeline,
)

_DUMMY_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
_FAKE_ENV_KEY = "FAKE_ENV_KEY_987654321"
_EXPECTED_PROMPT_SHA = hashlib.sha256(
    VLM_SYSTEM_INSTRUCTION_V2_V4.encode("utf-8")
).hexdigest()
_IMAGE_SHA = hashlib.sha256(_DUMMY_PNG).hexdigest()


# ---------------------------------------------------------------------------
# Network / fallback guard (autouse): any real network call fails the test.
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _no_network_or_fallback(monkeypatch):
    net_calls: list = []

    def _boom(*args, **kwargs):
        net_calls.append((args, kwargs))
        raise AssertionError("network call attempted in live VLM adapter unit test")

    monkeypatch.setattr("urllib.request.urlopen", _boom)
    monkeypatch.setattr("socket.create_connection", _boom)
    monkeypatch.setattr(di, "build_vlm_client", _boom)
    return net_calls


# ---------------------------------------------------------------------------
# Inline PartSpec v2 fixtures (zero external files)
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
    """Routine S15 high-confidence confirmation question (blocking/open, no reason)."""
    return {
        "id": qid,
        "target_kind": "parameter",
        "target_id": target,
        "question": text,
        "blocking": True,
        "status": "open",
    }


def _valid_plate(image_id: str) -> dict:
    """Fully valid mounting plate: structural + semantic gates both clean."""
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "带四安装孔的矩形安装板",
        "summary": "带圆角的矩形安装板 100x60x8 mm，4 个 Ø6 通孔。",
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
    """Round-1 structural error: out-of-enum view_type ``side``."""
    spec = _valid_plate(image_id)
    spec["evidence"][1]["view_type"] = "side"
    return spec


def _semantic_blocking_plate(image_id: str) -> dict:
    """Structural gate clean, but R-V5 semantic blocking: wall_thickness only has a routine Q."""
    spec = _valid_plate(image_id)
    spec["parameters"].append(
        _p(
            "wall_thickness",
            3.0,
            mn=2.5,
            mx=3.5,
            evidence_ref="E2",
            description="外壳壁厚",
        )
    )
    spec["open_questions"].append(_q("Q6", "wall_thickness", "请确认视觉读数 3 mm 是否准确"))
    return spec


def _blurry_refusal(image_id: str) -> dict:
    """Honest ambiguity refusal: empty parameters/features + blocking unreadable Q."""
    return {
        "schema_version": "2.0",
        "input_mode": "image",
        "part_type": "mounting_plate",
        "title": "模糊矩形安装板",
        "summary": "输入图片严重模糊，所有尺寸标注均无法清晰辨认，未提取参数与特征。",
        "evidence": [
            {
                "id": "E1",
                "image_id": image_id,
                "view_type": "front",
                "bbox_norm": {"x1": 0.0, "y1": 0.0, "x2": 1.0, "y2": 1.0},
                "note": "图像模糊，无法准确识图",
            }
        ],
        "parameters": [],
        "constraints": [],
        "features": [],
        "assumptions": [
            {
                "id": "A1",
                "text": "由于图像模糊且无法读取任何精确尺寸，暂无法建立有效几何特征。",
                "source": "ai_default",
                "affects": [],
            }
        ],
        "open_questions": [
            {
                "id": "Q1",
                "target_kind": "assumption",
                "target_id": "A1",
                "question": "图纸过于模糊，无法辨认任何尺寸与几何结构，请提供清晰的图纸或产品照片。",
                "blocking": True,
                "status": "open",
                "reason": "unreadable",
            }
        ],
    }


def _dumps(spec: dict) -> str:
    return json.dumps(spec, ensure_ascii=False)


class _RecordingProvider:
    """Injected fake provider: records every VLMProviderRequest, zero network."""

    def __init__(self, responder):
        self.calls: list[VLMProviderRequest] = []
        self._responder = responder

    def __call__(self, request: VLMProviderRequest):
        self.calls.append(request)
        return self._responder(request)


def _parse_ts(ts: str) -> datetime:
    assert isinstance(ts, str) and ts.endswith("Z")
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    assert dt.tzinfo is not None
    assert dt.utcoffset() == timezone.utc.utcoffset(dt)
    return dt


# ---------------------------------------------------------------------------
# 1. Disabled / not authorized
# ---------------------------------------------------------------------------
def test_disabled_by_default_fails_closed_zero_provider_calls_no_network(monkeypatch):
    provider = _RecordingProvider(lambda req: _dumps(_valid_plate(req.image_id)))
    # default enabled=False
    live = LiveVLMAdapter(provider=provider)
    assert live.enabled is False
    assert live.max_repairs == 1
    assert live.audit_dir is None
    with pytest.raises(VLMLiveNotAuthorizedError) as ei:
        live.run(_DUMMY_PNG, image_id="live-disabled-01")
    assert ei.value.code == LIVE_VLM_NOT_AUTHORIZED_CODE == "LIVE_VLM_NOT_AUTHORIZED"
    assert ei.value.details["provider_call_count"] == 0
    assert ei.value.details["live_vlm_call"] is False
    assert provider.calls == []
    assert live.call_count == 0

    # Through drawing_intake: a disabled live_adapter is still fail-closed 403.
    disabled_live = LiveVLMAdapter(enabled=False, provider=provider)
    adapter = DrawingIntakeAdapter(live_adapter=disabled_live, env={})
    assert adapter.live_opt_in() is False
    with pytest.raises(LiveVlmNotAuthorizedError) as ei2:
        adapter.extract(_DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live")
    assert ei2.value.code == "LIVE_VLM_NOT_AUTHORIZED"
    assert ei2.value.status_code == 403
    assert provider.calls == []

    # Even with drawing_intake's own opt-in flag: disabled adapter never invokes provider.
    adapter2 = DrawingIntakeAdapter(enable_live_vlm=True, live_adapter=disabled_live, env={})
    assert adapter2.live_opt_in() is True
    with pytest.raises(LiveVlmNotAuthorizedError):
        adapter2.extract(_DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live")
    assert provider.calls == []


def test_enabled_without_callable_provider_fails_closed_zero_calls():
    live = LiveVLMAdapter(enabled=True, provider=None)
    with pytest.raises(VLMLiveNotAuthorizedError) as ei:
        live.run(_DUMMY_PNG, image_id="live-no-provider")
    assert ei.value.code == "LIVE_VLM_NOT_AUTHORIZED"
    assert live.call_count == 0

    live2 = LiveVLMAdapter(enabled=True, provider="not-callable")  # type: ignore[arg-type]
    with pytest.raises(VLMLiveNotAuthorizedError):
        live2.run(_DUMMY_PNG, image_id="live-not-callable")
    assert live2.call_count == 0


@pytest.mark.parametrize("bad", [2, -1, True, False, "1", 1.5, None])
def test_max_repairs_strictly_zero_or_one(bad):
    # bool is rejected by _validate_max_repairs; note bool is not in (0, 1) because
    # of the explicit bool check, even though True == 1 / False == 0 in Python.
    with pytest.raises(ValueError):
        LiveVLMAdapter(enabled=True, provider=lambda req: "", max_repairs=bad)


def test_max_repairs_zero_never_repairs_and_fails_closed():
    provider = _RecordingProvider(lambda req: _dumps(_broken_structural_plate(req.image_id)))
    live = LiveVLMAdapter(enabled=True, provider=provider, max_repairs=0)
    res = live.run(_DUMMY_PNG, image_id="live-max0-01")
    assert len(provider.calls) == 1
    assert res.repair_rounds == 0
    assert res.call_count == 1
    assert res.valid_clean is False
    assert res.blocks_codegen is True
    assert res.ok is False
    assert res.status == "repair_failed"
    assert res.repaired_ok is False


# ---------------------------------------------------------------------------
# 2. First pass clean
# ---------------------------------------------------------------------------
def test_first_pass_clean_needs_confirmation_and_complete_audit_metadata():
    provider = _RecordingProvider(lambda req: _dumps(_valid_plate(req.image_id)))
    live = LiveVLMAdapter(
        enabled=True,
        provider=provider,
        model_name="fake-live-vlm",
        temperature=0.0,
    )
    adapter = DrawingIntakeAdapter(enable_live_vlm=True, live_adapter=live, env={})
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )

    assert len(provider.calls) == 1
    req = provider.calls[0]
    assert isinstance(req, VLMProviderRequest)
    assert req.prompt_version == VLM_PROMPT_VERSION_V2_V4 == "vlm-part-spec-v2-v4"
    assert req.prompt_sha256 == _EXPECTED_PROMPT_SHA
    assert req.system_instruction == VLM_SYSTEM_INSTRUCTION_V2_V4
    assert req.system_instruction != VLM_SYSTEM_INSTRUCTION_V2_V3
    assert req.messages[0] == {
        "role": "system",
        "content": VLM_SYSTEM_INSTRUCTION_V2_V4,
    }
    assert req.image_id == intake.image_id
    assert req.image_id.startswith("upload-")
    assert req.image_sha256 == _IMAGE_SHA
    assert req.image_bytes == _DUMMY_PNG
    assert req.model_name == "fake-live-vlm"
    assert req.temperature == 0.0
    assert req.attempt_index == 1 and req.round_index == 1
    assert req.repair_rounds == 0 and req.is_repair_round is False

    rep = intake.repair
    assert rep is not None
    assert rep["status"] == "valid_clean"
    assert rep["ok"] is True
    assert rep["blocks_codegen"] is False
    assert rep["valid_clean"] is True
    assert rep["repaired_ok"] is False  # no repair was needed
    assert rep["repair_rounds"] == 0
    assert rep["repair_call_count"] == 0
    assert rep["call_count"] == 1
    assert rep["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rep["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rep["image_id"] == intake.image_id
    assert rep["image_sha256"] == _IMAGE_SHA
    assert rep["model_name"] == "fake-live-vlm"
    assert rep["temperature"] == 0.0
    assert rep["error"] is None and rep["error_code"] is None
    assert len(rep["audit_records"]) == 1
    rec = rep["audit_records"][0]
    assert rec["attempt_index"] == 1
    assert rec["repair_rounds"] == 0
    assert rec["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rec["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rec["image_id"] == intake.image_id
    assert rec["image_sha256"] == _IMAGE_SHA
    assert rec["model_name"] == "fake-live-vlm"
    assert rec["temperature"] == 0.0
    assert rec["ok"] is True and rec["error"] is None
    assert rec["raw_output_sha256"] == hashlib.sha256(
        rec["raw_output"].encode("utf-8")
    ).hexdigest()
    _parse_ts(rec["timestamp"])

    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "needs_confirmation"
    assert res["ready"] is False
    assert res["confirmed"] is False
    assert res["stages"]["safe_gate"] == "needs_confirmation"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["build"] is None and res["stl_base64"] is None
    assert res["repair_rounds"] == 0
    assert res["repaired_ok"] is False
    assert res["repair"]["status"] == "valid_clean"
    assert res["repair"]["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert res["live_vlm_call"] is True


# ---------------------------------------------------------------------------
# 3. Single repair succeeds (repaired_ok) + both attempts persisted to audit_dir
# ---------------------------------------------------------------------------
def test_repaired_ok_single_repair_same_image_persists_both_attempts_to_audit_dir(
    tmp_path, caplog
):
    audit_dir = tmp_path / "audit"
    raw_by_attempt: dict[int, str] = {}

    def responder(request: VLMProviderRequest) -> str:
        if request.attempt_index == 1:
            raw = _dumps(_broken_structural_plate(request.image_id))
        elif request.attempt_index == 2:
            raw = _dumps(_valid_plate(request.image_id))
        else:  # pragma: no cover - guard: NO Round 3
            raise AssertionError("live adapter must never run beyond Round 2")
        raw_by_attempt[request.attempt_index] = raw
        return raw

    provider = _RecordingProvider(responder)
    live = LiveVLMAdapter(enabled=True, provider=provider, model_name="fake-live-vlm")
    adapter = DrawingIntakeAdapter(
        enable_live_vlm=True,
        live_adapter=live,
        live_audit_dir=audit_dir,
        env={},
    )
    caplog.set_level(logging.INFO, logger="ais.llm.vlm")
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )

    # Exactly two provider calls: Round 1 + the single merged repair round.
    assert len(provider.calls) == 2
    r1, r2 = provider.calls
    assert r1.attempt_index == 1 and r1.round_index == 1
    assert r2.attempt_index == 2 and r2.round_index == 2
    assert r2.is_repair_round is True and r2.repair_rounds == 1
    # Repair round carries the SAME image bytes / payload / image_id / prompt.
    assert r2.image_id == r1.image_id == intake.image_id
    assert r2.image_bytes == r1.image_bytes == _DUMMY_PNG
    assert r2.image_payload == r1.image_payload
    assert r2.image_sha256 == r1.image_sha256 == _IMAGE_SHA
    assert r2.prompt_sha256 == r1.prompt_sha256 == _EXPECTED_PROMPT_SHA
    assert r2.system_instruction == VLM_SYSTEM_INSTRUCTION_V2_V4
    # Round-2 message carries the previous raw output + structural error feedback.
    repair_user_turn = r2.messages[1]["content"]
    assert "side" in repair_user_turn
    assert "view_type" in repair_user_turn or "enum" in repair_user_turn
    assert f"image_id={intake.image_id}" in repair_user_turn

    rep = intake.repair
    assert rep is not None
    assert rep["status"] == "repaired_ok"
    assert rep["ok"] is True
    assert rep["valid_clean"] is True
    assert rep["repaired_ok"] is True
    assert rep["blocks_codegen"] is False
    assert rep["repair_rounds"] == 1
    assert rep["repair_call_count"] == 1
    assert rep["call_count"] == 2
    assert len(rep["audit_records"]) == 2
    assert len(rep["attempts"]) == 2
    assert rep["attempts"][0]["check"]["ok"] is False
    assert rep["attempts"][1]["check"]["ok"] is True

    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "needs_confirmation"
    assert res["ready"] is False
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["build"] is None and res["stl_base64"] is None
    assert res["repair_rounds"] == 1
    assert res["repaired_ok"] is True

    # Both attempts' raw text + SHA-256 persisted to the explicit tmp_path audit dir.
    files = sorted(audit_dir.glob("vlm-audit-attempt-*.json"))
    assert len(files) == 2
    by_attempt: dict[int, dict] = {}
    for f in files:
        doc = json.loads(f.read_text(encoding="utf-8"))
        by_attempt[int(doc["attempt_index"])] = doc
    assert sorted(by_attempt) == [1, 2]
    for idx in (1, 2):
        doc = by_attempt[idx]
        assert doc["attempt_index"] == idx
        assert doc["repair_rounds"] == idx - 1
        assert doc["prompt_version"] == "vlm-part-spec-v2-v4"
        assert doc["prompt_sha256"] == _EXPECTED_PROMPT_SHA
        assert doc["image_id"] == intake.image_id
        assert doc["image_sha256"] == _IMAGE_SHA
        assert doc["model_name"] == "fake-live-vlm"
        assert doc["temperature"] == 0.0
        assert doc["ok"] is True and doc["error"] is None
        assert doc["raw_output"] == raw_by_attempt[idx]
        assert doc["raw_output_sha256"] == hashlib.sha256(
            doc["raw_output"].encode("utf-8")
        ).hexdigest()
        assert doc["raw_output_sha256"] == rep["audit_records"][idx - 1]["raw_output_sha256"]
        _parse_ts(doc["timestamp"])
    assert "side" in by_attempt[1]["raw_output"]
    assert "side" not in by_attempt[2]["raw_output"]


# ---------------------------------------------------------------------------
# 4. Still blocking after the single repair → no Round 3, never enters build
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "round2_kind", ["semantic_blocking", "structural_error", "ambiguity_refusal"]
)
def test_repair_still_blocking_no_round3_never_enters_build(round2_kind):
    def responder(request: VLMProviderRequest) -> str:
        if request.attempt_index == 1:
            return _dumps(_broken_structural_plate(request.image_id))
        if request.attempt_index == 2:
            if round2_kind == "semantic_blocking":
                return _dumps(_semantic_blocking_plate(request.image_id))
            if round2_kind == "structural_error":
                return _dumps(_broken_structural_plate(request.image_id))
            return _dumps(_blurry_refusal(request.image_id))
        raise AssertionError("live adapter must never run Round 3")

    provider = _RecordingProvider(responder)
    live = LiveVLMAdapter(enabled=True, provider=provider, model_name="fake-live-vlm")
    adapter = DrawingIntakeAdapter(enable_live_vlm=True, live_adapter=live, env={})
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )

    assert len(provider.calls) == 2  # strictly Round 1 + one repair, NO Round 3
    assert [c.attempt_index for c in provider.calls] == [1, 2]
    rep = intake.repair
    assert rep is not None
    assert rep["repair_rounds"] == 1
    assert rep["repaired_ok"] is False
    assert rep["valid_clean"] is False
    assert rep["ok"] is False
    assert rep["blocks_codegen"] is True
    assert rep["call_count"] == 2
    assert rep["repair_call_count"] == 1
    assert len(rep["audit_records"]) == 2
    if round2_kind == "semantic_blocking":
        assert rep["status"] == "repair_failed"
        assert rep["ambiguity_refusal"] is False
        assert rep["final_semantic_report"]["ok"] is False
        assert rep["final_semantic_report"]["blocking_count"] == 1
        assert rep["final_check"]["ok"] is True
    elif round2_kind == "structural_error":
        assert rep["status"] == "repair_failed"
        assert rep["final_check"]["ok"] is False
        assert rep["final_check"]["errors"]
    else:
        assert rep["status"] == "ambiguity_refusal"
        assert rep["ambiguity_refusal"] is True
        assert rep["final_check"]["ambiguity_refusal"] is True

    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["safe_gate"]["blocks_codegen"] is True
    assert res["stages"]["safe_gate"] == "blocked"
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None
    assert res["repair_rounds"] == 1
    assert res["repaired_ok"] is False
    assert res["repair"]["blocks_codegen"] is True


# ---------------------------------------------------------------------------
# 5. Provider error / timeout / garbage → fail-closed, redacted, no fallback
# ---------------------------------------------------------------------------
def _raise_runtime_with_secrets(req):
    raise RuntimeError(
        "upstream exploded api_key=sk-test-SECRET-123456 "
        "Authorization: Bearer tok-SECRET-abcdef "
        f"env_key={_FAKE_ENV_KEY}"
    )


def _raise_timeout(req):
    raise TimeoutError("provider timed out Authorization: Bearer tok-TIMEOUT-SECRET")


@pytest.mark.parametrize(
    "case,responder",
    [
        ("provider_error_exception_with_secrets", _raise_runtime_with_secrets),
        ("provider_timeout", _raise_timeout),
        ("empty_string", lambda req: ""),
        ("whitespace_only", lambda req: "  \n\t "),
        ("none_garbage", lambda req: None),
        ("int_garbage", lambda req: 123),
        ("dict_garbage", lambda req: {"raw_output": "{}"}),
        (
            "response_error",
            lambda req: VLMProviderResponse(
                error=(
                    "provider error api_key=sk-test-SECRET-123456 "
                    f"env_key={_FAKE_ENV_KEY}"
                ),
                model_name="resp-model",
            ),
        ),
        ("response_empty", lambda req: VLMProviderResponse(raw_output="")),
    ],
)
def test_provider_error_and_timeout_fail_closed_redacted_no_fallback(
    case, responder, tmp_path
):
    audit_dir = tmp_path / f"audit-{case}"
    provider = _RecordingProvider(responder)
    live = LiveVLMAdapter(
        enabled=True,
        provider=provider,
        model_name="fake-live-vlm",
        env={"AIS_VLM_API_KEY": _FAKE_ENV_KEY},
        audit_dir=audit_dir,
    )
    adapter = DrawingIntakeAdapter(enable_live_vlm=True, live_adapter=live, env={})
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )

    # Fail-closed immediately: exactly one provider invocation, NO repair round,
    # NO fallback to real network / v2-v3 / replay / mock.
    assert len(provider.calls) == 1
    req = provider.calls[0]
    assert req.prompt_version == VLM_PROMPT_VERSION_V2_V4
    assert req.prompt_version != VLM_PROMPT_VERSION_V2_V3
    assert req.system_instruction == VLM_SYSTEM_INSTRUCTION_V2_V4
    assert req.prompt_sha256 == _EXPECTED_PROMPT_SHA
    assert req.attempt_index == 1

    rep = intake.repair
    assert rep is not None
    assert rep["status"] == "provider_error"
    assert rep["error_code"] == LIVE_VLM_PROVIDER_ERROR_CODE == "LIVE_VLM_PROVIDER_ERROR"
    assert rep["ok"] is False
    assert rep["blocks_codegen"] is True
    assert rep["valid_clean"] is False
    assert rep["repaired_ok"] is False
    assert rep["call_count"] == 1
    assert rep["repair_rounds"] == 0
    redaction_expected_cases = {
        "provider_error_exception_with_secrets",
        "provider_timeout",
        "response_error",
    }
    assert rep["error"]
    if case in redaction_expected_cases:
        assert "[REDACTED]" in rep["error"]
    if case == "provider_timeout":
        assert "TimeoutError" in rep["error"]

    blob = json.dumps(rep, ensure_ascii=False)
    for secret in (
        "sk-test-SECRET-123456",
        "tok-SECRET-abcdef",
        "tok-TIMEOUT-SECRET",
        _FAKE_ENV_KEY,
    ):
        assert secret not in blob
        assert secret not in (rep["error"] or "")

    # Audit file exists, is redacted, and has the failed attempt metadata.
    files = sorted(audit_dir.glob("vlm-audit-attempt-*.json"))
    assert len(files) == 1
    file_text = files[0].read_text(encoding="utf-8")
    doc = json.loads(file_text)
    for secret in (
        "sk-test-SECRET-123456",
        "tok-SECRET-abcdef",
        "tok-TIMEOUT-SECRET",
        _FAKE_ENV_KEY,
    ):
        assert secret not in file_text
    assert doc["attempt_index"] == 1
    assert doc["repair_rounds"] == 0
    assert doc["ok"] is False
    assert doc["error"] and rep["error"].endswith(doc["error"])
    assert doc["prompt_version"] == "vlm-part-spec-v2-v4"
    assert doc["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert doc["image_id"] == intake.image_id
    assert doc["image_sha256"] == _IMAGE_SHA
    assert doc["raw_output"] == ""
    assert doc["raw_output_sha256"] == hashlib.sha256(b"").hexdigest()
    _parse_ts(doc["timestamp"])

    res = run_drawing_pipeline(intake, build=False)
    assert res["mode"] == "live" and res["source"] == "live_vlm"
    assert res["status"] == "safe_gate_blocked"
    assert res["ready"] is False
    assert res["safe_gate"]["triggered"] is True
    assert res["stages"]["build123d_sandbox"] == "not_run"
    assert res["spec_v1"] is None and res["build"] is None and res["stl_base64"] is None
    assert res["repair_rounds"] == 0
    assert res["repair"]["status"] == "provider_error"
    assert res["repair"]["error_code"] == "LIVE_VLM_PROVIDER_ERROR"


# ---------------------------------------------------------------------------
# 6. Audit metadata + redaction (zero API key leakage in JSON / logs / returns)
# ---------------------------------------------------------------------------
def test_audit_metadata_and_redaction_zero_api_key_leakage(tmp_path, caplog):
    audit_dir = tmp_path / "audit-meta"
    raw_original: list[str] = []

    def responder(request: VLMProviderRequest) -> str:
        spec = _valid_plate(request.image_id)
        # A secret-like string inside model output must be redacted in audit
        # storage (while still remaining valid JSON for the pipeline parser).
        spec["assumptions"][0]["text"] += f" token={_FAKE_ENV_KEY}"
        raw = _dumps(spec)
        raw_original.append(raw)
        return raw

    provider = _RecordingProvider(responder)
    live = LiveVLMAdapter(
        enabled=True,
        provider=provider,
        model_name="audit-model",
        temperature=0.0,
        env={"AIS_VLM_API_KEY": _FAKE_ENV_KEY},
        audit_dir=audit_dir,
    )
    adapter = DrawingIntakeAdapter(enable_live_vlm=True, live_adapter=live, env={})
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger="ais.llm.vlm")
    intake = adapter.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )

    assert _FAKE_ENV_KEY in raw_original[0]  # the fake provider did return it
    rep = intake.repair
    assert rep is not None
    assert rep["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rep["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rep["prompt_sha256"] == hashlib.sha256(
        VLM_SYSTEM_INSTRUCTION_V2_V4.encode("utf-8")
    ).hexdigest()
    assert rep["model_name"] == "audit-model"
    assert rep["temperature"] == 0.0
    assert rep["image_id"] == intake.image_id
    assert rep["image_sha256"] == _IMAGE_SHA
    assert rep["status"] == "valid_clean"

    rec = rep["audit_records"][0]
    assert rec["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rec["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rec["model_name"] == "audit-model"
    assert rec["temperature"] == 0.0
    assert rec["image_id"] == intake.image_id
    assert rec["image_sha256"] == _IMAGE_SHA
    assert _FAKE_ENV_KEY not in rec["raw_output"]
    assert "[REDACTED]" in rec["raw_output"]
    assert rec["raw_output_sha256"] == hashlib.sha256(
        rec["raw_output"].encode("utf-8")
    ).hexdigest()
    ts = _parse_ts(rec["timestamp"])
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 60

    # Persisted audit JSON contains complete metadata + redacted raw output.
    files = sorted(audit_dir.glob("vlm-audit-attempt-*.json"))
    assert len(files) == 1
    text = files[0].read_text(encoding="utf-8")
    doc = json.loads(text)
    assert doc["prompt_version"] == "vlm-part-spec-v2-v4"
    assert doc["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert doc["model_name"] == "audit-model"
    assert doc["temperature"] == 0.0
    assert doc["image_id"] == intake.image_id
    assert doc["raw_output_sha256"] == rec["raw_output_sha256"]
    assert doc["raw_output"] == rec["raw_output"]
    assert _parse_ts(doc["timestamp"])
    assert rep["audit_files"] == [str(files[0])]

    # Zero API key / secret-like leakage in audit JSON, returned dict, and logs.
    returned_blob = json.dumps(rep, ensure_ascii=False)
    assert _FAKE_ENV_KEY not in text
    assert _FAKE_ENV_KEY not in returned_blob
    assert "sk-" not in text and "Bearer " not in text
    assert _FAKE_ENV_KEY not in caplog.text
    assert "api_key" not in rec and "Authorization" not in rec
    for dataclass_type in (VLMProviderRequest, VLMProviderResponse, VLMAuditRecord):
        for name in dataclass_type.__dataclass_fields__:
            low = name.lower()
            assert not any(
                tok in low for tok in ("api_key", "apikey", "authorization", "secret", "password")
            )
    # Request object exposes no credential field either.
    req_fields = set(VLMProviderRequest.__dataclass_fields__)
    assert not ({"api_key", "key", "authorization", "headers", "token"} & req_fields)

    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "needs_confirmation"
    assert _FAKE_ENV_KEY not in json.dumps(res["repair"], ensure_ascii=False)


# ---------------------------------------------------------------------------
# 7. drawing_intake ``vlm_provider`` wiring: opt-in gate + structured response
# ---------------------------------------------------------------------------
def test_drawing_intake_vlm_provider_wiring_requires_opt_in_and_uses_v2_v4(tmp_path):
    def responder(request: VLMProviderRequest) -> VLMProviderResponse:
        return VLMProviderResponse(
            raw_output=_dumps(_valid_plate(request.image_id)),
            model_name="response-model-name",
        )

    provider = _RecordingProvider(responder)

    # No explicit opt-in → 403 before any provider call.
    adapter_off = DrawingIntakeAdapter(vlm_provider=provider, env={})
    assert adapter_off.live_opt_in() is False
    with pytest.raises(LiveVlmNotAuthorizedError) as ei:
        adapter_off.extract(
            _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
        )
    assert ei.value.code == "LIVE_VLM_NOT_AUTHORIZED"
    assert provider.calls == []

    audit_dir = tmp_path / "wired-audit"
    adapter_on = DrawingIntakeAdapter(
        enable_live_vlm=True,
        vlm_provider=provider,
        live_model_name="wired-model",
        live_temperature=0.1,
        live_audit_dir=audit_dir,
        env={},
    )
    intake = adapter_on.extract(
        _DUMMY_PNG, filename="drawing.png", content_type="image/png", mode="live"
    )
    assert len(provider.calls) == 1
    req = provider.calls[0]
    assert req.prompt_version == "vlm-part-spec-v2-v4"
    assert req.prompt_sha256 == _EXPECTED_PROMPT_SHA
    assert req.system_instruction == VLM_SYSTEM_INSTRUCTION_V2_V4
    assert req.model_name == "wired-model"
    assert req.temperature == 0.1
    rep = intake.repair
    assert rep["prompt_version"] == "vlm-part-spec-v2-v4"
    assert rep["prompt_sha256"] == _EXPECTED_PROMPT_SHA
    assert rep["model_name"] == "response-model-name"
    assert rep["temperature"] == 0.1
    assert rep["status"] == "valid_clean"
    assert len(list(audit_dir.glob("vlm-audit-attempt-*.json"))) == 1
    res = run_drawing_pipeline(intake, build=False)
    assert res["status"] == "needs_confirmation"
