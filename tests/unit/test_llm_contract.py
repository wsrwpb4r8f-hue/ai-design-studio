"""M1: LLM contract layer — strict JSON repair counting + log/header redaction."""

from __future__ import annotations

import json
import logging

import pytest

from ais.llm import (
    JSONParseError,
    LLMClient,
    LLMConfig,
    LLMConfigError,
    LLMError,
    LLMJsonContractError,
    parse_json_strict,
    redact_headers,
    redact_text,
    sha256_prefix,
)

SECRET = "sk-test-secret-abcdef1234567890"


def _envelope(content: str, model: str = "test-model") -> str:
    return json.dumps(
        {
            "id": "chatcmpl-test",
            "model": model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }
    )


class StubTransport:
    def __init__(self, content: str, status: int = 200):
        self.content = content
        self.status = status
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "payload": dict(payload), "timeout": timeout})
        if self.status != 200:
            return self.status, f"upstream error for key {headers.get('Authorization', '')}"
        return 200, _envelope(self.content)


# ---- strict JSON + counted repairs ----
def test_parse_strict_json_zero_repairs():
    value, attempts, repairs = parse_json_strict('{"a": 1, "b": [true, null]}')
    assert value == {"a": 1, "b": [True, None]}
    assert attempts == 0 and repairs == []


def test_parse_json_strips_code_fence_counted_once():
    value, attempts, repairs = parse_json_strict('```json\n{"need_clarification": false}\n```')
    assert value == {"need_clarification": False}
    assert attempts == 1
    assert repairs == ["strip_code_fence"]


def test_parse_json_fence_plus_trailing_comma_counts_two():
    value, attempts, repairs = parse_json_strict('```json\n{"a": 1, "b": [1, 2,],}\n```')
    assert value == {"a": 1, "b": [1, 2]}
    assert attempts == 2
    assert repairs == ["strip_code_fence", "remove_trailing_commas"]


def test_parse_json_extracts_balanced_object_from_prose():
    value, attempts, repairs = parse_json_strict('Here is the spec you asked for:\n{"script": "x = 1"}\nThanks!')
    assert value == {"script": "x = 1"}
    assert attempts == 1
    assert repairs == ["extract_balanced_json"]


def test_parse_json_python_literals_and_single_quotes_counted():
    value, attempts, repairs = parse_json_strict("{'ok': True, 'n': None}")
    assert value == {"ok": True, "n": None}
    assert attempts >= 1
    assert "python_literals" in repairs or "single_to_double_quotes" in repairs


def test_parse_json_unrepairable_raises_with_attempt_count():
    with pytest.raises(JSONParseError) as ei:
        parse_json_strict("{not valid json at all")
    assert ei.value.json_repair_attempts >= 0
    assert isinstance(ei.value.repairs, list)


# ---- LLMClient cloud brain ----
def test_generate_json_counts_repair_attempts_cloud(caplog):
    transport = StubTransport('```json\n{"need_clarification": false, "questions": []}\n```')
    cfg = LLMConfig(mode="cloud", provider="openai-compatible", base_url="https://api.example.test/v1", model="gpt-test", api_key=SECRET)
    client = LLMClient(cfg, transport=transport)
    with caplog.at_level(logging.DEBUG, logger="ais.llm"):
        res = client.generate_json([{"role": "user", "content": "hi"}])
    assert res.value == {"need_clarification": False, "questions": []}
    assert res.record.parse_ok is True
    assert res.record.json_repair_attempts == 1
    assert res.record.repairs_applied == ["strip_code_fence"]
    # the key did reach the API call header — that is the only place it may appear
    call = transport.calls[0]
    assert call["url"] == "https://api.example.test/v1/chat/completions"
    assert call["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert call["payload"]["model"] == "gpt-test"
    assert call["payload"]["temperature"] == 0.0
    # contract record stores only hashed header values
    assert res.record.redacted_headers["Authorization"] == sha256_prefix(f"Bearer {SECRET}")
    assert res.record.redacted_headers["Authorization"].startswith("sha256:")
    assert len(res.record.redacted_headers["Authorization"]) == len("sha256:") + 8
    assert SECRET not in json.dumps(res.record.to_dict())
    # logs must not contain the key or the Authorization header value
    log_text = caplog.text
    assert SECRET not in log_text
    assert "Bearer " + SECRET not in log_text
    assert "Authorization" in log_text  # header name is logged, value is hashed
    assert "json_repair_attempts=1" in log_text


def test_generate_json_trailing_comma_counts_repair(caplog):
    transport = StubTransport('{"a": 1,}')
    cfg = LLMConfig(mode="cloud", base_url="https://api.example.test/v1", model="gpt-test", api_key=SECRET)
    client = LLMClient(cfg, transport=transport)
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        res = client.generate_json([{"role": "user", "content": "hi"}])
    assert res.value == {"a": 1}
    assert res.record.json_repair_attempts == 1
    assert res.record.repairs_applied == ["remove_trailing_commas"]
    assert "json_repair_attempts=1" in caplog.text


def test_generate_json_unparseable_raises_and_counts(caplog):
    transport = StubTransport("I cannot do that.")
    cfg = LLMConfig(mode="cloud", base_url="https://api.example.test/v1", model="gpt-test", api_key=SECRET)
    client = LLMClient(cfg, transport=transport)
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        with pytest.raises(LLMJsonContractError) as ei:
            client.generate_json([{"role": "user", "content": "hi"}])
    assert ei.value.record.parse_ok is False
    assert ei.value.record.json_repair_attempts >= 0
    assert SECRET not in caplog.text
    assert SECRET not in str(ei.value)


def test_http_error_message_is_redacted(caplog):
    transport = StubTransport("", status=500)
    # max_retries=0: this test targets redaction of a terminal HTTP error (retry covered in test_llm_http_retry.py)
    cfg = LLMConfig(
        mode="cloud",
        base_url="https://api.example.test/v1",
        model="gpt-test",
        api_key=SECRET,
        max_retries=0,
    )
    client = LLMClient(cfg, transport=transport)
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        with pytest.raises(LLMError) as ei:
            client.chat([{"role": "user", "content": "hi"}])
    assert ei.value.status == 500
    # stub body echoes the Authorization header value; it must be redacted in the error AND logs
    assert SECRET not in str(ei.value)
    assert "Bearer " + SECRET not in str(ei.value)
    assert SECRET not in caplog.text


def test_cloud_mode_without_key_raises_config_error():
    cfg = LLMConfig(mode="cloud", base_url="https://api.example.test/v1", model="gpt-test", api_key="")
    client = LLMClient(cfg, transport=StubTransport("{}"))
    with pytest.raises(LLMConfigError) as ei:
        client.chat([{"role": "user", "content": "hi"}])
    assert "AIS_LLM_API_KEY" in str(ei.value) and "sk-" not in str(ei.value)


# ---- local brain ----
def test_local_mode_config_defaults_and_no_auth_header():
    env = {"AIS_LLM_MODE": "local", "AIS_LLM_MODEL": "qwen2.5-coder:7b"}
    cfg = LLMConfig.from_env(env)
    assert cfg.mode == "local"
    assert cfg.base_url == "http://127.0.0.1:11434/v1"
    assert cfg.key_configured is False
    assert "api_key" not in cfg.safe_dict()
    transport = StubTransport('{"ok": true}')
    client = LLMClient(cfg, transport=transport)
    res = client.generate_json([{"role": "user", "content": "hi"}])
    assert res.value == {"ok": True}
    assert res.record.json_repair_attempts == 0
    assert "Authorization" not in transport.calls[0]["headers"]
    assert transport.calls[0]["url"] == "http://127.0.0.1:11434/v1/chat/completions"


def test_cloud_config_from_env_parses_key_without_leaking_in_repr():
    cfg = LLMConfig.from_env(
        {
            "AIS_LLM_PROVIDER": "openai-compatible",
            "AIS_LLM_BASE_URL": "https://api.deepseek.com/v1",
            "AIS_LLM_MODEL": "deepseek-chat",
            "AIS_LLM_API_KEY": SECRET,
            "AIS_LLM_TEMPERATURE": "0",
        }
    )
    assert cfg.mode == "cloud" and cfg.key_configured
    assert SECRET not in repr(cfg)
    assert SECRET not in json.dumps(cfg.safe_dict())


# ---- redaction helpers ----
def test_redact_headers_never_contains_values():
    headers = {"Authorization": f"Bearer {SECRET}", "Cookie": "session=abc123", "Content-Type": "application/json"}
    red = redact_headers(headers)
    assert red["Authorization"] == sha256_prefix(headers["Authorization"])
    assert all(v.startswith("sha256:") and len(v) == 15 for v in red.values())
    assert SECRET not in json.dumps(red)
    assert "abc123" not in json.dumps(red)


def test_redact_text_various_secret_formats():
    text = f"Authorization: Bearer {SECRET} api_key=sk-other123456789 token: supersecretvalue"
    out = redact_text(text)
    assert SECRET not in out
    assert "sk-other123456789" not in out
    assert "supersecretvalue" not in out
    assert "[REDACTED]" in out
