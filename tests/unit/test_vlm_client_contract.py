"""VLM 厂商无关契约 + Gemini/OpenAI-compatible 适配器 —— 纯 mock 契约单测。

⚠️ 声明：本文件是 **纯 mock 契约测试**（全部注入 stub transport，零真实网络调用、
零真实 VLM 调用、零真实付费接口），**不是真图在线调用冒烟**。
真图在线调用冒烟待 Gemini Key 到位后再做。

覆盖（对应任务书 ①–⑥）：
  ① 无 Key → ``real_vlm_connected=False`` 诚实报错，绝不假装连通、零请求；
  ② Gemini 请求体原生 ``inlineData`` + 正确请求头（``x-goog-api-key``）+ 日志脱敏；
  ③ OpenAI-compatible 请求体 ``image_url`` data URI；
  ④ 合规 ``evidence``/``confidence`` 输出直通 ``v2_compat``/``v2_clarify``：
     低置信 0.45 自动 ``needs_clarification`` + ``blocks_codegen=True``，不硬猜尺寸；
  ⑤ 非法图片 MIME（SVG/HTML/伪装魔数）或超 10 MiB 前置拒绝（零请求）；
  ⑥ 异常/日志/结果/配置摘要中 API Key 与图片 base64 脱敏 0 泄漏。
外加：错误分类与重试上限、安全拦截、模型 ``confirmed=true`` 被强制改回 ``false``、
缺失 confidence/evidence_ref 判 ``invalid_output``、不读取 MEGASEEK_API_KEY。
"""

from __future__ import annotations

import base64
import copy
import json
import logging
from pathlib import Path
from typing import Any

import pytest

from ais.llm.redact import sha256_prefix
from ais.llm.vlm_client import (
    ALLOWED_IMAGE_MIME_TYPES,
    DEFAULT_GEMINI_BASE_URL,
    DEFAULT_GEMINI_MODEL,
    DEFAULT_OPENAI_BASE_URL,
    DEFAULT_OPENAI_MODEL,
    MAX_IMAGE_BYTES,
    MAX_RETRIES_HARD_CAP,
    GeminiVLMClient,
    OpenAICompatVLMClient,
    UnavailableVLMClient,
    VLMConfig,
    VLMContentBlockedError,
    VLMError,
    VLMHTTPError,
    VLMImage,
    VLMInvalidImageError,
    VLMNotConfiguredError,
    VLMProvider,
    VLMResponseError,
    VLMTransportError,
    build_vlm_client,
    check_vlm_output,
    classify_http_status,
)
from ais.spec import validate_spec
from ais.spec.v2_clarify import apply_clarification_reply, run_mock_clarification_session

SECRET = "sk-vlm-test-secret-1234567890abcdef"
OPENAI_SECRET = "sk-openai-test-secret-abcdef123456"

REPO_ROOT = Path(__file__).resolve().parents[2]
V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"
CONTRACT_DOC_PATH = REPO_ROOT / "docs" / "VLM_PROVIDER_CONTRACT.md"

# 最小 1x1 PNG（合法魔数 + 合法 PNG 数据）
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)
TINY_JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
TINY_WEBP = b"RIFF" + (64).to_bytes(4, "little") + b"WEBP" + b"\x00" * 56


# ---------------------------------------------------------------------------
# Mock fixtures (hand-written mock data; no real VLM output)
# ---------------------------------------------------------------------------
def _example_v2() -> dict[str, Any]:
    return json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8"))


def _images() -> list[VLMImage]:
    """两张 mock 图片，image_id 与 v2 正例里的 E1/E2 对应。"""
    return [
        VLMImage(
            TINY_PNG,
            "image/png",
            image_id="img_001",
            view_type="dimensioned_photo",
            filename="front_view.png",
        ),
        VLMImage(
            TINY_JPEG,
            "image/jpeg",
            image_id="img_002",
            view_type="iso",
            filename="iso_view.jpg",
        ),
    ]


def _gemini_envelope(content: str, *, finish: str = "STOP") -> str:
    return json.dumps(
        {
            "candidates": [
                {
                    "content": {"role": "model", "parts": [{"text": content}]},
                    "finishReason": finish,
                }
            ],
            "usageMetadata": {
                "promptTokenCount": 120,
                "candidatesTokenCount": 240,
                "totalTokenCount": 360,
            },
            "modelVersion": DEFAULT_GEMINI_MODEL,
        }
    )


def _openai_envelope(content: str, *, model: str = DEFAULT_OPENAI_MODEL) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-vlm-mock",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30},
        }
    )


class StubTransport:
    """可编程 mock transport：记录请求并依次/重复返回响应。"""

    def __init__(self, responses: Any):
        if isinstance(responses, list):
            self.responses = responses
        else:
            self.responses = [responses]
        self.calls: list[dict[str, Any]] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": payload, "timeout": timeout}
        )
        idx = min(len(self.calls) - 1, len(self.responses) - 1)
        resp = self.responses[idx]
        if callable(resp):
            return resp(url, headers, payload, timeout)
        if isinstance(resp, Exception):
            raise resp
        return resp


def _gemini_client(
    transport: StubTransport,
    *,
    api_key: str = SECRET,
    max_retries: int = 0,
    retry_backoff_seconds: float = 0.0,
    sleep_fn=None,
    model: str = DEFAULT_GEMINI_MODEL,
    max_image_bytes: int = MAX_IMAGE_BYTES,
) -> GeminiVLMClient:
    cfg = VLMConfig(
        provider="gemini",
        model=model,
        base_url=DEFAULT_GEMINI_BASE_URL,
        api_key=api_key,
        max_retries=max_retries,
        retry_backoff_seconds=retry_backoff_seconds,
        max_image_bytes=max_image_bytes,
    )
    return GeminiVLMClient(cfg, transport=transport, sleep_fn=sleep_fn)


def _openai_client(
    transport: StubTransport,
    *,
    api_key: str = OPENAI_SECRET,
    max_retries: int = 0,
    retry_backoff_seconds: float = 0.0,
    model: str = DEFAULT_OPENAI_MODEL,
) -> OpenAICompatVLMClient:
    cfg = VLMConfig(
        provider="openai_compatible",
        model=model,
        base_url="https://api.example.test/v1",
        api_key=api_key,
        max_retries=max_retries,
        retry_backoff_seconds=retry_backoff_seconds,
    )
    return OpenAICompatVLMClient(cfg, transport=transport)


# ===========================================================================
# 0. 声明与文档
# ===========================================================================
def test_module_and_test_declare_mock_contract_not_real_vlm_smoke():
    import ais.llm.vlm_client as mod

    doc = mod.__doc__ or ""
    assert "纯 mock 契约测试" in doc
    assert "尚未做真图在线调用冒烟" in doc
    assert "纯 mock 契约测试" in (__doc__ or "")
    assert "不是真图在线调用冒烟" in (__doc__ or "")


def test_contract_doc_covers_required_boundaries():
    assert CONTRACT_DOC_PATH.exists(), "docs/VLM_PROVIDER_CONTRACT.md missing"
    text = CONTRACT_DOC_PATH.read_text(encoding="utf-8")
    for needle in (
        "real_vlm_connected",
        "MegaSeek",
        "10 MiB",
        "inlineData",
        "image_url",
        "x-goog-api-key",
        "needs_clarification",
        "blocks_codegen",
        "0.80",
        "重试上限",
        "MAX_RETRIES_HARD_CAP",
        "尚未做真图在线调用冒烟",
    ):
        assert needle in text, f"contract doc missing {needle!r}"


# ===========================================================================
# ① 无 Key → real_vlm_connected=False 诚实报错，绝不假装连通
# ===========================================================================
def test_no_key_factory_reports_real_vlm_connected_false_and_never_sends_request():
    client = build_vlm_client(env={})
    assert isinstance(client, UnavailableVLMClient)
    assert isinstance(client, VLMProvider)
    assert client.real_vlm_connected is False
    assert client.call_count == 0
    d = client.describe()
    assert d["real_vlm_connected"] is False
    assert d["key_configured"] is False
    assert d["provider"] == "none"
    assert d["status"] == "not_configured"
    assert "no VLM API key" in d["reason"]

    with pytest.raises(VLMNotConfiguredError) as ei:
        client.recognize(_images())
    err = ei.value
    assert err.code == "vlm_not_configured"
    assert err.real_vlm_connected is False
    assert "real_vlm_connected=false" in str(err)
    assert SECRET not in str(err)
    assert client.call_count == 0


def test_gemini_provider_without_key_is_unavailable_not_pretend():
    client = build_vlm_client(env={"AIS_VLM_PROVIDER": "gemini"})
    assert isinstance(client, UnavailableVLMClient)
    assert client.real_vlm_connected is False
    d = client.describe()
    assert d["real_vlm_connected"] is False
    assert d["requested_provider"] == "gemini"
    with pytest.raises(VLMNotConfiguredError) as ei:
        client.recognize(_images())
    assert "real_vlm_connected=false" in str(ei.value)

    # Direct construction with empty key also stays honest and makes zero calls.
    transport = StubTransport((200, _gemini_envelope(json.dumps(_example_v2()))))
    direct = _gemini_client(transport, api_key="")
    assert direct.real_vlm_connected is False
    assert direct.describe()["real_vlm_connected"] is False
    with pytest.raises(VLMNotConfiguredError):
        direct.recognize(_images())
    assert direct.call_count == 0
    assert transport.calls == []


def test_factory_never_uses_megaseek_key_as_vision_backend():
    fake_mega = "sk-megaseek-fake-1234567890"
    cfg = VLMConfig.from_env({"MEGASEEK_API_KEY": fake_mega})
    assert cfg.provider == "none"
    assert cfg.api_key == ""
    assert cfg.key_configured is False
    client = build_vlm_client(env={"MEGASEEK_API_KEY": fake_mega})
    assert isinstance(client, UnavailableVLMClient)
    assert client.real_vlm_connected is False
    assert fake_mega not in json.dumps(client.describe(), ensure_ascii=False)
    with pytest.raises(VLMNotConfiguredError):
        client.recognize(_images())
    assert client.call_count == 0


# ===========================================================================
# Factory selection: Gemini free tier first, OpenAI-compatible fallback
# ===========================================================================
def test_factory_prefers_gemini_free_tier_then_openai_compat_fallback():
    transport = StubTransport((200, _gemini_envelope(json.dumps(_example_v2()))))

    c_gemini = build_vlm_client(env={"GEMINI_API_KEY": SECRET}, transport=transport)
    assert isinstance(c_gemini, GeminiVLMClient)
    assert c_gemini.real_vlm_connected is True
    assert c_gemini.describe()["model"] == DEFAULT_GEMINI_MODEL == "gemini-2.5-flash"
    assert c_gemini.describe()["key_configured"] is True

    # Both keys present → Gemini free tier preferred.
    c_both = build_vlm_client(
        env={"GEMINI_API_KEY": SECRET, "OPENAI_API_KEY": OPENAI_SECRET}, transport=transport
    )
    assert isinstance(c_both, GeminiVLMClient)

    # OpenAI-compatible only → fallback adapter.
    c_openai = build_vlm_client(env={"OPENAI_API_KEY": OPENAI_SECRET}, transport=transport)
    assert isinstance(c_openai, OpenAICompatVLMClient)
    assert c_openai.real_vlm_connected is True
    assert c_openai.describe()["model"] == DEFAULT_OPENAI_MODEL

    # Explicit provider wins over auto preference.
    c_explicit = build_vlm_client(
        env={
            "AIS_VLM_PROVIDER": "openai_compatible",
            "AIS_VLM_API_KEY": OPENAI_SECRET,
            "GEMINI_API_KEY": SECRET,
        },
        transport=transport,
    )
    assert isinstance(c_explicit, OpenAICompatVLMClient)

    # AIS_VLM_PROVIDER=none → unavailable even if keys exist.
    c_none = build_vlm_client(
        env={"AIS_VLM_PROVIDER": "none", "GEMINI_API_KEY": SECRET}, transport=transport
    )
    assert isinstance(c_none, UnavailableVLMClient)
    assert c_none.real_vlm_connected is False


def test_custom_model_and_base_url_from_env_and_clamps():
    env = {
        "GEMINI_API_KEY": SECRET,
        "AIS_VLM_MODEL": "models/gemini-2.5-pro",
        "AIS_VLM_BASE_URL": "https://proxy.example.test/v1beta/",
        "AIS_VLM_MAX_RETRIES": "99",
        "AIS_VLM_MAX_IMAGE_BYTES": str(50 * 1024 * 1024),
        "AIS_VLM_TIMEOUT_SECONDS": "12.5",
        "AIS_VLM_MAX_OUTPUT_TOKENS": "8192",
    }
    client = build_vlm_client(env=env)
    assert isinstance(client, GeminiVLMClient)
    cfg = client.config
    assert cfg.model == "models/gemini-2.5-pro"
    assert cfg.base_url == "https://proxy.example.test/v1beta"
    assert cfg.max_retries == MAX_RETRIES_HARD_CAP == 3  # clamped hard cap
    assert cfg.max_image_bytes == MAX_IMAGE_BYTES  # clamped to 10 MiB
    assert cfg.timeout == 12.5
    assert cfg.max_output_tokens == 8192

    transport = StubTransport((200, _gemini_envelope(json.dumps(_example_v2()))))
    client._transport = transport
    client.recognize(_images())
    assert (
        transport.calls[0]["url"]
        == "https://proxy.example.test/v1beta/models/gemini-2.5-pro:generateContent"
    )
    assert transport.calls[0]["timeout"] == 12.5


# ===========================================================================
# ② Gemini request body: native inlineData + headers + redaction
# ===========================================================================
def test_gemini_request_body_uses_native_inline_data_headers_and_redacts_logs(caplog):
    transport = StubTransport((200, _gemini_envelope(json.dumps(_example_v2()))))
    client = _gemini_client(transport)
    assert isinstance(client, VLMProvider)
    assert client.real_vlm_connected is True

    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        res = client.recognize(_images(), text="板厚 8 mm，孔径按标注")

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    )
    headers = call["headers"]
    assert headers["x-goog-api-key"] == SECRET
    assert "Authorization" not in headers
    assert headers["Content-Type"] == "application/json"
    assert "application/json" in headers["Accept"]

    payload = call["payload"]
    assert "systemInstruction" in payload
    assert "PartSpec v2.0" in payload["systemInstruction"]["parts"][0]["text"]
    parts = payload["contents"][0]["parts"]
    inline_blocks = [p["inlineData"] for p in parts if "inlineData" in p]
    assert len(inline_blocks) == 2
    assert inline_blocks[0] == {
        "mimeType": "image/png",
        "data": base64.b64encode(TINY_PNG).decode("ascii"),
    }
    assert inline_blocks[1] == {
        "mimeType": "image/jpeg",
        "data": base64.b64encode(TINY_JPEG).decode("ascii"),
    }
    # 每张图前有 image_id/view_type 文本说明（便于 evidence 溯源）
    texts = [p["text"] for p in parts if "text" in p]
    assert any("image_id=img_001" in t and "view_type=dimensioned_photo" in t for t in texts)
    assert any("image_id=img_002" in t and "view_type=iso" in t for t in texts)
    assert any("板厚 8 mm" in t for t in texts)
    gen = payload["generationConfig"]
    assert gen["responseMimeType"] == "application/json"
    assert gen["temperature"] == 0.0
    assert gen["maxOutputTokens"] == 4096

    # Result metadata
    assert res.provider == "gemini"
    assert res.model == DEFAULT_GEMINI_MODEL
    assert res.real_vlm_connected is True
    assert res.attempts == 1
    assert res.finish_reason == "STOP"
    assert res.usage["totalTokenCount"] == 360
    assert res.json_repair_attempts == 0

    # Header redaction: only sha256 prefix is ever logged/stored.
    assert res.redacted_headers["x-goog-api-key"] == sha256_prefix(SECRET)
    assert all(v.startswith("sha256:") and len(v) == len("sha256:") + 8 for v in res.redacted_headers.values())

    log_text = caplog.text
    assert "vlm_request" in log_text and "vlm_response" in log_text
    assert "x-goog-api-key" in log_text  # header name logged, value hashed
    assert SECRET not in log_text
    assert f"Bearer {SECRET}" not in log_text
    png_b64 = base64.b64encode(TINY_PNG).decode("ascii")
    jpeg_b64 = base64.b64encode(TINY_JPEG).decode("ascii")
    assert png_b64 not in log_text
    assert jpeg_b64 not in log_text
    assert SECRET not in json.dumps(res.to_dict(), ensure_ascii=False)
    assert png_b64 not in json.dumps(res.to_dict(), ensure_ascii=False)

    # config repr / safe_dict / describe never contain the key
    assert SECRET not in repr(client.config)
    assert SECRET not in json.dumps(client.config.safe_dict(), ensure_ascii=False)
    assert SECRET not in json.dumps(client.describe(), ensure_ascii=False)
    assert client.describe()["real_vlm_connected"] is True


# ===========================================================================
# ③ OpenAI-compatible request body: image_url data URI
# ===========================================================================
def test_openai_compat_request_body_uses_image_url_data_uri(caplog):
    transport = StubTransport((200, _openai_envelope(json.dumps(_example_v2()))))
    client = _openai_client(transport)
    assert isinstance(client, VLMProvider)
    assert client.real_vlm_connected is True

    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        res = client.recognize(_images(), text="仅按俯视图估算")

    assert len(transport.calls) == 1
    call = transport.calls[0]
    assert call["url"] == "https://api.example.test/v1/chat/completions"
    assert call["headers"]["Authorization"] == f"Bearer {OPENAI_SECRET}"
    payload = call["payload"]
    assert payload["model"] == DEFAULT_OPENAI_MODEL
    assert payload["temperature"] == 0.0
    assert payload["max_tokens"] == 4096
    messages = payload["messages"]
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "PartSpec v2.0" in messages[0]["content"]
    content = messages[1]["content"]
    assert isinstance(content, list)

    image_parts = [p for p in content if p.get("type") == "image_url"]
    assert len(image_parts) == 2
    assert image_parts[0]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(TINY_PNG).decode("ascii")
    )
    assert image_parts[1]["image_url"]["url"] == (
        "data:image/jpeg;base64," + base64.b64encode(TINY_JPEG).decode("ascii")
    )
    assert any(p.get("type") == "text" and "img_001" in p.get("text", "") for p in content)
    assert any(p.get("type") == "text" and "仅按俯视图估算" in p.get("text", "") for p in content)

    assert res.provider == "openai_compatible"
    assert res.model == DEFAULT_OPENAI_MODEL
    assert res.redacted_headers["Authorization"] == sha256_prefix(f"Bearer {OPENAI_SECRET}")
    assert OPENAI_SECRET not in caplog.text
    assert base64.b64encode(TINY_PNG).decode("ascii") not in caplog.text
    assert OPENAI_SECRET not in json.dumps(res.to_dict(), ensure_ascii=False)


# ===========================================================================
# ④ Valid evidence/confidence flows into v2_compat + v2_clarify;
#    low confidence 0.45 → needs_clarification + blocks_codegen, never hard-guess
# ===========================================================================
def test_low_confidence_0_45_triggers_needs_clarification_blocks_codegen_and_flows_to_clarify():
    raw = _example_v2()
    # 模拟模型撒谎：把所有参数标成 confirmed=true，并把 length 置信度压到 0.45
    for p in raw["parameters"]:
        p["confirmed"] = True
    for p in raw["parameters"]:
        if p["name"] == "length":
            p["confidence"] = 0.45

    transport = StubTransport((200, _gemini_envelope(json.dumps(raw))))
    client = _gemini_client(transport)
    res = client.recognize(_images())

    # Hard gate: low confidence must go clarification, never hard-guess dimensions.
    assert res.real_vlm_connected is True
    assert res.status == "needs_clarification"
    assert res.needs_clarification is True
    assert res.blocks_codegen is True
    assert res.output_check.ok is True  # contract/schema valid; gate blocks
    assert res.output_check.contract_violations == []
    assert res.output_check.errors == []

    # confirmed=true from the model is forced back to false (only the user can confirm).
    assert all(p["confirmed"] is False for p in res.spec["parameters"])
    assert any("confirmed" in n and "false" in n for n in res.output_check.normalizations)

    # length is the low-confidence critical item with its evidence preserved.
    qs = {q.target_id: q for q in res.clarification_questions}
    assert "length" in qs
    q = qs["length"]
    assert q.reason == "low_confidence"
    assert q.confidence == 0.45
    assert q.evidence_ref == "E1"
    assert q.blocking is True
    assert "100" in q.suggested_question  # asks the user to confirm; does not assert it as fact

    # Value preserved verbatim (not rounded/guessed into a "confirmed" number).
    length_p = next(p for p in res.spec["parameters"] if p["name"] == "length")
    assert length_p["value"] == 100
    assert length_p["confidence"] == 0.45
    assert length_p["source"] == "image_estimate"
    assert length_p["estimated"] is True

    # Low-confidence secondary item is a warning only (non-blocking, honestly labelled).
    assert any("[LOW_CONFIDENCE_SECONDARY]" in w and "corner_r" in w for w in res.output_check.warnings)
    low = {it["target_id"]: it for it in res.output_check.validation.low_confidence_items}
    assert low["length"]["blocking"] is True
    assert low["corner_r"]["blocking"] is False

    # Blocked: no v1 spec is produced.
    assert res.downgrade is not None
    assert res.downgrade.status == "needs_clarification"
    assert res.downgrade.v1_spec is None
    assert res.v1_spec is None

    # Direct hand-off to existing v2_compat / v2_clarify: ambiguous reply stays blocked.
    amb = apply_clarification_reply(res.spec, "length", "差不多 100 吧", round_num=1)
    assert amb.downgrade_result.status == "needs_clarification"
    assert amb.downgrade_result.blocks_codegen is True
    assert amb.downgrade_result.v1_spec is None
    assert amb.audit_log[0].outcome == "ambiguous_blocked"
    after_amb = next(p for p in amb.v2_spec["parameters"] if p["name"] == "length")
    assert after_amb["confirmed"] is False
    assert after_amb["value"] == 100

    # Explicit confirmations for all critical estimates → downgraded to a valid v1 spec.
    loop = run_mock_clarification_session(
        res.spec,
        [
            ("length", "100 mm"),
            ("width", "60 mm"),
            ("thickness", "8 mm"),
            ("hole_d", "6 mm"),
            ("hole_inset", "10 mm"),
        ],
    )
    assert loop.downgrade_result.status == "downgraded"
    assert loop.downgrade_result.ok is True
    assert loop.downgrade_result.blocks_codegen is False
    v1 = loop.downgrade_result.v1_spec
    assert v1 is not None
    errors, sem = validate_spec(v1)
    assert errors == []
    assert sem.ok is True
    # evidence provenance is not silently dropped
    assert any("E1" in a["text"] for a in v1["assumptions"] if a.get("text"))
    assert loop.audit_log[-1].outcome == "confirmed"


def test_missing_confidence_evidence_ref_or_bad_source_is_invalid_output():
    # (a) missing confidence + missing evidence_ref
    raw = _example_v2()
    for p in raw["parameters"]:
        if p["name"] == "length":
            p.pop("confidence")
        if p["name"] == "width":
            p.pop("evidence_ref")
    transport = StubTransport((200, _gemini_envelope(json.dumps(raw))))
    res = _gemini_client(transport).recognize(_images())
    assert res.status == "invalid_output"
    assert res.blocks_codegen is True
    assert res.downgrade.status == "invalid_v2"
    assert res.downgrade.v1_spec is None
    violations = " | ".join(res.output_check.contract_violations)
    assert "length" in violations and "confidence" in violations
    assert "width" in violations and "evidence_ref" in violations
    assert any("confidence" in e and "length" in e for e in res.output_check.errors)

    # (b) empty evidence[]
    raw_b = _example_v2()
    raw_b["evidence"] = []
    res_b = _gemini_client(StubTransport((200, _gemini_envelope(json.dumps(raw_b))))).recognize(_images())
    assert res_b.status == "invalid_output"
    assert res_b.blocks_codegen is True
    assert any("evidence" in v for v in res_b.output_check.contract_violations)
    assert any("[S13]" in e for e in res_b.output_check.errors)

    # (c) model claims source=user to dodge confidence/clarification
    raw_c = _example_v2()
    for p in raw_c["parameters"]:
        if p["name"] == "length":
            p["source"] = "user"
    res_c = _gemini_client(StubTransport((200, _gemini_envelope(json.dumps(raw_c))))).recognize(_images())
    assert res_c.status == "invalid_output"
    assert res_c.blocks_codegen is True
    assert any("source" in v and "image_estimate" in v for v in res_c.output_check.contract_violations)
    len_c = next(p for p in res_c.spec["parameters"] if p["name"] == "length")
    assert len_c["source"] == "image_estimate"

    # (d) evidence pointing at an image_id that was never supplied
    raw_d = _example_v2()
    raw_d["evidence"][1]["image_id"] = "img_999"
    res_d = _gemini_client(StubTransport((200, _gemini_envelope(json.dumps(raw_d))))).recognize(_images())
    assert res_d.status == "invalid_output"
    assert res_d.blocks_codegen is True
    assert any("img_999" in v and "image_id" in v for v in res_d.output_check.contract_violations)


def test_model_confirmed_true_cannot_bypass_gate_even_at_high_confidence():
    raw = _example_v2()
    for p in raw["parameters"]:
        p["confirmed"] = True
        p["confidence"] = 0.99
    res = _gemini_client(StubTransport((200, _gemini_envelope(json.dumps(raw))))).recognize(_images())
    assert res.status == "needs_clarification"
    assert res.blocks_codegen is True
    assert res.v1_spec is None
    assert all(p["confirmed"] is False for p in res.spec["parameters"])
    qs = {q.target_id: q for q in res.clarification_questions}
    # critical estimates still require user confirmation even at 0.99
    assert qs["length"].reason == "unconfirmed_critical"
    assert qs["thickness"].reason == "unconfirmed_critical"


def test_code_fence_response_is_repaired_with_counted_attempts():
    raw = _example_v2()
    fenced = "```json\n" + json.dumps(raw) + "\n```"
    res = _gemini_client(StubTransport((200, _gemini_envelope(fenced)))).recognize(_images())
    assert res.json_repair_attempts == 1
    assert res.repairs_applied == ["strip_code_fence"]
    assert res.status == "needs_clarification"  # contract OK, gate blocks unconfirmed criticals
    assert res.output_check.ok is True


def test_unparseable_response_raises_response_invalid_and_is_not_retried():
    transport = StubTransport((200, _gemini_envelope("I cannot do that.")))
    client = _gemini_client(transport, max_retries=2)
    with pytest.raises(VLMResponseError) as ei:
        client.recognize(_images())
    assert ei.value.code == "response_invalid"
    assert ei.value.retryable is False
    assert len(transport.calls) == 1  # no wasted retries on non-JSON output


def test_non_object_json_is_invalid_output():
    res = _gemini_client(StubTransport((200, _gemini_envelope("[1, 2, 3]")))).recognize(_images())
    assert res.status == "invalid_output"
    assert res.blocks_codegen is True
    assert res.spec is None
    assert any("JSON object" in v for v in res.output_check.contract_violations)


# ===========================================================================
# ⑤ Illegal image MIME (SVG/HTML/disguised) or > 10 MiB rejected upfront
# ===========================================================================
def test_svg_html_and_mismatched_mime_are_rejected_before_any_request():
    transport = StubTransport((200, _gemini_envelope(json.dumps(_example_v2()))))
    client = _gemini_client(transport)

    # Declared SVG
    with pytest.raises(VLMInvalidImageError) as ei:
        VLMImage(b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", "image/svg+xml")
    assert ei.value.code == "invalid_image"
    assert ei.value.rejection == "unsupported_media_type"
    assert ei.value.retryable is False

    # Declared HTML
    with pytest.raises(VLMInvalidImageError) as ei_html:
        VLMImage(b"<!doctype html><html><body>hi</body></html>", "text/html")
    assert ei_html.value.rejection == "unsupported_media_type"

    # Disguised HTML/SVG bytes declared as PNG → XSS content rejected
    with pytest.raises(VLMInvalidImageError) as ei_xss:
        VLMImage(b"<html><body><script>alert(1)</script></body></html>", "image/png")
    assert ei_xss.value.rejection == "xss_content_rejected"

    # Garbage without any allowed magic
    with pytest.raises(VLMInvalidImageError) as ei_magic:
        VLMImage(b"not an image at all", "image/jpeg")
    assert ei_magic.value.rejection == "magic_mismatch"

    # PNG bytes declared as JPEG → declared mime vs magic mismatch
    with pytest.raises(VLMInvalidImageError) as ei_mismatch:
        VLMImage(TINY_PNG, "image/jpeg")
    assert ei_mismatch.value.rejection == "mime_magic_mismatch"

    # Empty image / disallowed mime
    with pytest.raises(VLMInvalidImageError) as ei_empty:
        VLMImage(b"", "image/png")
    assert ei_empty.value.rejection == "empty_image"
    with pytest.raises(VLMInvalidImageError) as ei_gif:
        VLMImage(TINY_PNG, "image/gif")
    assert ei_gif.value.rejection == "unsupported_media_type"

    # Allowed MIME set is exactly PNG/JPEG/WebP
    assert ALLOWED_IMAGE_MIME_TYPES == ("image/png", "image/jpeg", "image/webp")
    assert VLMImage(TINY_WEBP, "image/webp").mime_type == "image/webp"

    # No network request was made by any of the rejected constructions.
    assert client.call_count == 0
    assert transport.calls == []

    # Per-client max_image_bytes re-check also rejects before transport.
    tiny_cfg_client = _gemini_client(transport, max_image_bytes=16)
    with pytest.raises(VLMInvalidImageError) as ei_small:
        tiny_cfg_client.recognize(VLMImage(TINY_PNG, "image/png"))
    assert ei_small.value.rejection == "file_too_large"
    assert tiny_cfg_client.call_count == 0
    assert transport.calls == []


def test_image_over_10_mib_is_rejected_upfront_without_network():
    assert MAX_IMAGE_BYTES == 10 * 1024 * 1024
    big = TINY_PNG + b"\x00" * MAX_IMAGE_BYTES  # 10 MiB + 67 bytes
    assert len(big) > MAX_IMAGE_BYTES
    with pytest.raises(VLMInvalidImageError) as ei:
        VLMImage(big, "image/png")
    assert ei.value.rejection == "file_too_large"
    assert ei.value.details["size_bytes"] == len(big)
    assert "sk-" not in str(ei.value)

    # from_base64 rejects oversize payload before decoding (length pre-check)
    oversized_b64 = "A" * (((MAX_IMAGE_BYTES + 2) // 3) * 4 + 16)
    with pytest.raises(VLMInvalidImageError) as ei_b64:
        VLMImage.from_base64(oversized_b64, "image/png")
    assert ei_b64.value.rejection == "file_too_large"

    # data: prefix / whitespace / invalid base64
    with pytest.raises(VLMInvalidImageError) as ei_prefix:
        VLMImage.from_base64("data:image/png;base64,AAAA", "image/png")
    assert ei_prefix.value.rejection == "invalid_base64"
    with pytest.raises(VLMInvalidImageError) as ei_ws:
        VLMImage.from_base64("AAAA\nAAAA", "image/png")
    assert ei_ws.value.rejection == "invalid_base64"
    with pytest.raises(VLMInvalidImageError) as ei_bad:
        VLMImage.from_base64("!!!not-base64!!!", "image/png")
    assert ei_bad.value.rejection == "invalid_base64"

    # valid base64 round-trip still works
    img = VLMImage.from_base64(base64.b64encode(TINY_PNG).decode("ascii"), "image/png", image_id="img_001")
    assert img.sha256 and img.size_bytes == len(TINY_PNG)


# ===========================================================================
# ⑥ API key / image base64 redaction: 0 leakage in exceptions, logs, results
# ===========================================================================
def test_api_key_is_redacted_from_http_error_exceptions_and_logs(caplog):
    echo_body = f"upstream exploded; api_key={SECRET}; Authorization: Bearer {SECRET}"
    transport = StubTransport((500, echo_body))
    client = _gemini_client(transport, max_retries=0)
    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        with pytest.raises(VLMHTTPError) as ei:
            client.recognize(_images())
    err = ei.value
    assert err.code == "server_error"
    assert err.status == 500
    assert err.retryable is True
    assert SECRET not in str(err)
    assert "Bearer " + SECRET not in str(err)
    assert "[REDACTED]" in str(err)
    assert SECRET not in caplog.text
    assert all(SECRET not in r.getMessage() for r in caplog.records)

    # 401 auth_error is classified non-retryable
    t401 = StubTransport((401, f"bad key {SECRET}"))
    c401 = _gemini_client(t401, max_retries=2)
    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        with pytest.raises(VLMHTTPError) as ei401:
            c401.recognize(_images())
    assert ei401.value.code == "auth_error"
    assert ei401.value.retryable is False
    assert len(t401.calls) == 1
    assert SECRET not in str(ei401.value)
    assert SECRET not in caplog.text


def test_api_key_and_image_base64_redacted_from_transport_errors_and_error_body(caplog):
    # Transport raises with the secret in its message
    def boom(url, headers, payload, timeout):
        raise RuntimeError(f"socket broken while using {SECRET}")

    client = _gemini_client(StubTransport(boom), max_retries=0)
    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        with pytest.raises(VLMTransportError) as ei:
            client.recognize(_images())
    assert ei.value.code == "network_error"
    assert SECRET not in str(ei.value)
    assert SECRET not in caplog.text
    assert "[REDACTED]" in str(ei.value)

    # HTTP error body echoes the image base64 and the key
    png_b64 = base64.b64encode(TINY_PNG).decode("ascii")
    body = f"bad request: image={png_b64} key={SECRET}"
    transport = StubTransport((400, body))
    client2 = _gemini_client(transport, max_retries=0)
    with caplog.at_level(logging.DEBUG, logger="ais.llm.vlm"):
        with pytest.raises(VLMHTTPError) as ei2:
            client2.recognize(_images())
    assert ei2.value.code == "client_error"
    assert ei2.value.retryable is False
    assert SECRET not in str(ei2.value)
    assert png_b64 not in str(ei2.value)
    assert "[IMAGE_REDACTED]" in str(ei2.value)
    assert SECRET not in caplog.text
    assert png_b64 not in caplog.text


def test_config_repr_safe_dict_and_describe_never_contain_secret():
    for client in (
        _gemini_client(StubTransport((200, "{}"))),
        _openai_client(StubTransport((200, "{}"))),
    ):
        secret = client.config.api_key
        assert secret and secret not in repr(client.config)
        assert secret not in json.dumps(client.config.safe_dict(), ensure_ascii=False)
        assert secret not in json.dumps(client.describe(), ensure_ascii=False)
        assert client.describe()["key_configured"] is True
        assert client.describe()["real_vlm_connected"] is True
    cfg = VLMConfig.from_env({"GEMINI_API_KEY": SECRET})
    assert SECRET not in repr(cfg)
    assert SECRET not in json.dumps(cfg.safe_dict(), ensure_ascii=False)


# ===========================================================================
# Error classification & retry cap
# ===========================================================================
def test_classify_http_status_table():
    assert classify_http_status(401) == ("auth_error", False)
    assert classify_http_status(403) == ("auth_error", False)
    assert classify_http_status(429) == ("rate_limited", True)
    assert classify_http_status(408) == ("timeout", True)
    assert classify_http_status(400) == ("client_error", False)
    assert classify_http_status(404) == ("client_error", False)
    assert classify_http_status(500) == ("server_error", True)
    assert classify_http_status(503) == ("server_error", True)


def test_retry_only_retryable_errors_and_respects_hard_cap():
    spec_json = json.dumps(_example_v2())
    sleeps: list[float] = []

    # 429 then 503 then 200 → succeeds on 3rd attempt; exponential backoff recorded
    transport = StubTransport([(429, "rate limited"), (503, "unavailable"), (200, _gemini_envelope(spec_json))])
    client = _gemini_client(
        transport, max_retries=2, retry_backoff_seconds=0.1, sleep_fn=sleeps.append
    )
    res = client.recognize(_images())
    assert res.attempts == 3
    assert len(transport.calls) == 3
    assert client.call_count == 3
    assert sleeps == pytest.approx([0.1, 0.2])

    # Persistent 500 → stops at max_retries + 1 attempts; config clamps to hard cap 3
    transport3 = StubTransport((500, "still down"))
    client3 = _gemini_client(transport3, max_retries=99, retry_backoff_seconds=0.0)
    assert client3.config.max_retries == MAX_RETRIES_HARD_CAP == 3
    sleeps3: list[float] = []
    client3._sleep = sleeps3.append
    with pytest.raises(VLMHTTPError) as ei3:
        client3.recognize(_images())
    assert ei3.value.code == "server_error"
    assert len(transport3.calls) == 4  # 1 initial + 3 retries
    assert client3.call_count == 4

    # 400 is not retried even when retries are available
    transport400 = StubTransport((400, "bad request"))
    client400 = _gemini_client(transport400, max_retries=3, retry_backoff_seconds=0.0)
    with pytest.raises(VLMHTTPError) as ei400:
        client400.recognize(_images())
    assert ei400.value.code == "client_error"
    assert len(transport400.calls) == 1

    # 429 persists → bounded; raises rate_limited
    transport429 = StubTransport((429, "quota"))
    client429 = _gemini_client(transport429, max_retries=1, retry_backoff_seconds=0.0)
    with pytest.raises(VLMHTTPError) as ei429:
        client429.recognize(_images())
    assert ei429.value.code == "rate_limited"
    assert len(transport429.calls) == 2


def test_gemini_safety_block_raises_content_blocked_without_retry():
    blocked = json.dumps({"promptFeedback": {"blockReason": "SAFETY"}})
    transport = StubTransport((200, blocked))
    client = _gemini_client(transport, max_retries=2)
    with pytest.raises(VLMContentBlockedError) as ei:
        client.recognize(_images())
    assert ei.value.code == "content_blocked"
    assert ei.value.retryable is False
    assert len(transport.calls) == 1

    finish_blocked = json.dumps(
        {
            "candidates": [
                {"content": {"parts": []}, "finishReason": "SAFETY"}
            ]
        }
    )
    t2 = StubTransport((200, finish_blocked))
    with pytest.raises(VLMContentBlockedError):
        _gemini_client(t2, max_retries=2).recognize(_images())
    assert len(t2.calls) == 1

    # OpenAI-compatible content_filter
    oa_blocked = json.dumps(
        {
            "choices": [
                {"message": {"role": "assistant", "content": ""}, "finish_reason": "content_filter"}
            ]
        }
    )
    t3 = StubTransport((200, oa_blocked))
    with pytest.raises(VLMContentBlockedError):
        _openai_client(t3, max_retries=2).recognize(_images())
    assert len(t3.calls) == 1


def test_check_vlm_output_pure_function_contract_errors_and_ready_path():
    raw = _example_v2()
    # A VLM output can never self-confirm; a spec with only secondary estimates has no
    # blocking critical items, so the gate lets it through (with traceable warnings).
    for p in raw["parameters"]:
        p["criticality"] = "secondary"
        p["confirmed"] = True  # forced back to false by normalization
    check = check_vlm_output(raw, expected_image_ids=["img_001", "img_002"])
    assert check.ok is True
    assert check.status == "ready_to_downgrade"
    assert check.blocks_codegen is False
    assert check.downgrade is not None and check.downgrade.status == "downgraded"
    assert check.downgrade.v1_spec is not None
    assert check.contract_violations == []
    assert all(p["confirmed"] is False for p in check.spec["parameters"])
    errors, sem = validate_spec(check.downgrade.v1_spec)
    assert errors == [] and sem.ok is True

    # A spec with critical estimates always blocks until the user confirms them.
    raw_crit = _example_v2()
    for p in raw_crit["parameters"]:
        p["confirmed"] = True
    check_crit = check_vlm_output(raw_crit, expected_image_ids=["img_001", "img_002"])
    assert check_crit.ok is True
    assert check_crit.status == "needs_clarification"
    assert check_crit.blocks_codegen is True
    assert check_crit.downgrade.v1_spec is None

    # Non-dict input is rejected safely
    bad = check_vlm_output("not a dict")
    assert bad.ok is False
    assert bad.status == "invalid_output"
    assert bad.blocks_codegen is True
    assert bad.spec is None
    assert bad.contract_violations


def test_result_to_dict_is_safe_summary_without_raw_text_or_image_data():
    raw = _example_v2()
    transport = StubTransport((200, _gemini_envelope(json.dumps(raw))))
    res = _gemini_client(transport).recognize(_images())
    d = res.to_dict()
    assert d["status"] == res.status
    assert d["blocks_codegen"] is True
    assert d["output_check"]["downgrade_status"] == "needs_clarification"
    assert "raw_text" not in d
    assert d["raw_text_chars"] == len(res.raw_text)
    dumped = json.dumps(d, ensure_ascii=False)
    assert SECRET not in dumped
    assert base64.b64encode(TINY_PNG).decode("ascii") not in dumped
    assert base64.b64encode(TINY_JPEG).decode("ascii") not in dumped
    # clarification questions are serializable and sanitized
    assert isinstance(d["output_check"]["clarification_questions"], list)
    assert all("suggested_question" in q for q in d["output_check"]["clarification_questions"])
