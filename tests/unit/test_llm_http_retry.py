"""ROI #1: unified transient HTTP/transport retry layer in ``ais/llm/client.py``.

Covers the bounded retry policy (HTTP 408/425/429/5xx-retryable/520-524 + timeout &
connection failures, exponential backoff + jitter, single wait capped at 8.0s),
immediate stop on non-retryable statuses (400/401/403/404/405/413/422, 2xx non-JSON
envelope), secret-free retry logs / attempt_log, the hard ``attempt_guard`` budget
accounting (``llm_calls == actual HTTP requests``, never above MAX_LLM_CALLS), and
``AgentLLMTransportError`` (never mislabeled as a JSON contract error).

All LLM responses come from scripted stub transports — these are deterministic
pipeline/contract tests, NOT a real LLM benchmark score.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest
from conftest import load_script, load_spec

from ais.llm import LLMClient, LLMConfig, LLMError
from ais.llm.client import (
    MAX_BACKOFF_SECONDS,
    MAX_RETRIES_HARD_CAP,
    RETRYABLE_HTTP_STATUS,
    classify_http_status,
)
from ais.pipeline import (
    MAX_LLM_CALLS,
    AgentLLMContractError,
    LLMBudgetExceeded,
    SingleAgentOrchestrator,
)
from ais.pipeline.agent import AgentLLMTransportError
from ais.storage import ProjectStore

SECRET = "sk-roi1-secret-abcdef1234567890"
P01_SPEC = load_spec("P01")
P01_SCRIPT = load_script("P01")


def _envelope(content: str, model: str = "test-model") -> str:
    return json.dumps(
        {
            "id": "chatcmpl-test",
            "model": model,
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )


def _clarify_content(spec: dict) -> str:
    return json.dumps({"need_clarification": False, "questions": [], "spec": spec}, ensure_ascii=False)


def _script_content(script: str) -> str:
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


class SequenceTransport:
    """Returns scripted (status, body) tuples or raises scripted exceptions in order."""

    def __init__(self, steps: list):
        self.steps = list(steps)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload), "timeout": timeout}
        )
        if not self.steps:
            return 200, _envelope("{}")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, type) and issubclass(step, BaseException):
            raise step()
        return step


def _cloud_cfg(**kw) -> LLMConfig:
    base = dict(
        mode="cloud",
        provider="openai-compatible",
        base_url="https://api.example.test/v1",
        model="test-model",
        api_key=SECRET,
        max_retries=2,
        retry_backoff_seconds=1.0,
    )
    base.update(kw)
    return LLMConfig(**base)


def _client(steps: list, **cfg_kw):
    transport = SequenceTransport(steps)
    sleeps: list[float] = []
    client = LLMClient(
        _cloud_cfg(**cfg_kw),
        transport=transport,
        sleep_fn=sleeps.append,
        jitter_fn=lambda: 1.0,  # deterministic upper-bound jitter factor -> wait == base
    )
    return client, transport, sleeps


MSG = [{"role": "user", "content": "hi"}]


# ---------------------------------------------------------------------------
# 1. transient statuses: retry then succeed
# ---------------------------------------------------------------------------
def test_524_then_200_recovers_in_one_retry(caplog):
    client, transport, sleeps = _client([(524, "origin timeout"), (200, _envelope('{"ok": true}'))])
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        res = client.chat(MSG)

    assert res.text == '{"ok": true}'
    assert res.attempts == 2 and len(res.attempt_log) == 1
    assert res.attempt_log[0]["attempt"] == 1
    assert res.attempt_log[0]["status"] == 524
    assert res.attempt_log[0]["code"] == "server_error"
    assert res.attempt_log[0]["retryable"] is True
    assert res.attempt_log[0]["wait_s"] == 1.0
    assert sleeps == [1.0]
    assert len(transport.calls) == 2
    assert client.call_count == 2
    assert client.transport_retry_attempts == 1
    assert "llm_retry attempt=1/3 status=524 code=server_error wait=1.000s" in caplog.text


def test_429_429_200_recovers_on_third_attempt_with_exponential_backoff(caplog):
    client, transport, sleeps = _client(
        [(429, "slow down"), (429, "slow down"), (200, _envelope('{"ok": true}'))]
    )
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        res = client.chat(MSG)

    assert res.attempts == 3
    assert [a["status"] for a in res.attempt_log] == [429, 429]
    assert all(a["code"] == "rate_limited" for a in res.attempt_log)
    assert sleeps == [1.0, 2.0]  # exponential: 1.0 then 2.0 (jitter at max factor 1.0)
    assert len(transport.calls) == 3 and client.call_count == 3
    assert "llm_retry attempt=1/3 status=429 code=rate_limited wait=1.000s" in caplog.text
    assert "llm_retry attempt=2/3 status=429 code=rate_limited wait=2.000s" in caplog.text


def test_503_then_200_recovers(caplog):
    client, transport, sleeps = _client([(503, "unavailable"), (200, _envelope('{"ok": true}'))])
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        res = client.chat(MSG)
    assert res.attempts == 2
    assert res.attempt_log[0]["status"] == 503 and res.attempt_log[0]["code"] == "server_error"
    assert sleeps == [1.0]
    assert "llm_retry attempt=1/3 status=503 code=server_error" in caplog.text


def test_timeout_then_200_recovers():
    client, transport, sleeps = _client([TimeoutError("timed out"), (200, _envelope('{"ok": true}'))])
    res = client.chat(MSG)
    assert res.attempts == 2
    assert res.attempt_log[0]["status"] is None
    assert res.attempt_log[0]["code"] == "timeout"
    assert res.attempt_log[0]["retryable"] is True
    assert sleeps == [1.0]
    assert len(transport.calls) == 2 and client.call_count == 2


def test_connection_reset_then_200_is_network_error_retry():
    client, transport, sleeps = _client([ConnectionResetError("connection reset by peer"), (200, _envelope('{"ok": true}'))])
    res = client.chat(MSG)
    assert res.attempts == 2
    assert res.attempt_log[0]["status"] is None
    assert res.attempt_log[0]["code"] == "network_error"
    assert sleeps == [1.0]


@pytest.mark.parametrize("status", [408, 425, 500, 502, 504, 520, 521, 522, 523, 524])
def test_all_retryable_statuses_are_retried(status):
    assert status in RETRYABLE_HTTP_STATUS
    client, transport, sleeps = _client([(status, "transient"), (200, _envelope('{"ok": true}'))])
    res = client.chat(MSG)
    assert res.attempts == 2 and len(transport.calls) == 2 and sleeps == [1.0]


# ---------------------------------------------------------------------------
# 2. non-retryable errors stop immediately after exactly 1 request
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "status,expected_code",
    [
        (400, "client_error"),
        (401, "auth_error"),
        (403, "auth_error"),
        (404, "client_error"),
        (405, "client_error"),
        (413, "client_error"),
        (422, "client_error"),
    ],
)
def test_non_retryable_http_status_stops_after_one_request(status, expected_code, caplog):
    client, transport, sleeps = _client([(status, "bad request"), (200, _envelope('{"ok": true}'))])
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        with pytest.raises(LLMError) as ei:
            client.chat(MSG)
    err = ei.value
    assert err.status == status
    assert err.code == expected_code
    assert err.retryable is False
    assert err.attempts == 1 and len(err.attempt_log) == 1
    assert len(transport.calls) == 1 and client.call_count == 1
    assert sleeps == []
    assert "llm_retry" not in caplog.text


def test_2xx_non_json_envelope_is_not_retried():
    client, transport, sleeps = _client([(200, "<html>not json</html>"), (200, _envelope('{"ok": true}'))])
    with pytest.raises(LLMError) as ei:
        client.chat(MSG)
    err = ei.value
    assert err.code == "client_error"
    assert err.retryable is False
    assert err.status == 200
    assert err.attempts == 1 and len(err.attempt_log) == 1
    assert len(transport.calls) == 1 and sleeps == []


def test_2xx_missing_choices_is_not_retried():
    client, transport, sleeps = _client([(200, json.dumps({"id": "x"})), (200, _envelope('{"ok": true}'))])
    with pytest.raises(LLMError) as ei:
        client.chat(MSG)
    assert ei.value.code == "client_error" and ei.value.retryable is False
    assert len(transport.calls) == 1 and sleeps == []


# ---------------------------------------------------------------------------
# 3. bounded retries: 3 consecutive 524 -> terminates with exactly 3 requests
# ---------------------------------------------------------------------------
def test_three_consecutive_524_terminates_after_three_requests(caplog):
    client, transport, sleeps = _client([(524, "a"), (524, "b"), (524, "c"), (200, _envelope('{"ok": true}'))])
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        with pytest.raises(LLMError) as ei:
            client.chat(MSG)
    err = ei.value
    assert err.status == 524
    assert err.code == "server_error"
    assert err.retryable is True
    assert err.attempts == 3 and len(err.attempt_log) == 3
    assert [a["attempt"] for a in err.attempt_log] == [1, 2, 3]
    assert [a["wait_s"] for a in err.attempt_log] == [1.0, 2.0, None]
    assert len(transport.calls) == 3 and client.call_count == 3
    assert sleeps == [1.0, 2.0]  # only 2 retries were actually issued
    assert "llm_retry attempt=2/3 status=524" in caplog.text
    assert "llm_retry attempt=3/3" not in caplog.text


def test_max_retries_config_caps_total_attempts():
    client, transport, sleeps = _client(
        [(503, "x")] * 6, max_retries=3, retry_backoff_seconds=0.5
    )
    with pytest.raises(LLMError) as ei:
        client.chat(MSG)
    assert ei.value.attempts == 4  # 1 initial + 3 retries
    assert len(transport.calls) == 4
    assert sleeps == [0.5, 1.0, 2.0]


def test_backoff_single_wait_is_capped_at_8_seconds():
    client, transport, sleeps = _client([(503, "x"), (503, "x"), (503, "x")], retry_backoff_seconds=10.0)
    with pytest.raises(LLMError):
        client.chat(MSG)
    assert sleeps == [MAX_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS] == [8.0, 8.0]


def test_backoff_jitter_stays_within_half_to_full_base():
    transport = SequenceTransport([(503, "x"), (200, _envelope('{"ok": true}'))])
    sleeps: list[float] = []
    client = LLMClient(_cloud_cfg(retry_backoff_seconds=2.0), transport=transport, sleep_fn=sleeps.append, jitter_fn=lambda: 0.0)
    client.chat(MSG)
    assert sleeps == [1.0]  # base 2.0 * factor 0.5 (min jitter)
    assert 0 < sleeps[0] <= MAX_BACKOFF_SECONDS


def test_timeout_exhausted_keeps_timeout_code():
    client, transport, sleeps = _client(
        [TimeoutError("timed out"), TimeoutError("timed out"), TimeoutError("timed out")]
    )
    with pytest.raises(LLMError) as ei:
        client.chat(MSG)
    err = ei.value
    assert err.code == "timeout" and err.status is None
    assert err.attempts == 3 and len(transport.calls) == 3


# ---------------------------------------------------------------------------
# 4. redaction: secret never appears in logs / errors / attempt_log
# ---------------------------------------------------------------------------
def test_retry_logs_error_and_attempt_log_are_redacted(caplog):
    leaky = f"gateway error Authorization: Bearer {SECRET} api_key={SECRET}"
    client, transport, sleeps = _client([(524, leaky), (524, leaky), (524, leaky)])
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        with pytest.raises(LLMError) as ei:
            client.chat(MSG)
    err = ei.value
    blob = str(err) + json.dumps(list(err.attempt_log), ensure_ascii=False) + caplog.text
    assert SECRET not in blob
    assert "Bearer " + SECRET not in blob
    assert "[REDACTED]" in str(err)
    # retry log lines are secret-free by construction (no body is logged)
    assert "llm_retry attempt=1/3 status=524 code=server_error" in caplog.text
    assert "llm_retry attempt=2/3 status=524 code=server_error" in caplog.text


# ---------------------------------------------------------------------------
# 5. config: max_retries env + hard cap 4, safe_dict without secrets
# ---------------------------------------------------------------------------
def test_config_env_retry_fields_and_hard_cap():
    assert MAX_RETRIES_HARD_CAP == 4
    base_env = {"AIS_LLM_MODE": "cloud", "AIS_LLM_MODEL": "m", "AIS_LLM_API_KEY": SECRET}
    default_cfg = LLMConfig.from_env(base_env)
    assert default_cfg.max_retries == 2
    assert default_cfg.retry_backoff_seconds == 1.0

    capped = LLMConfig.from_env({**base_env, "AIS_LLM_MAX_RETRIES": "99", "AIS_LLM_RETRY_BACKOFF_SECONDS": "0.25"})
    assert capped.max_retries == MAX_RETRIES_HARD_CAP == 4
    assert capped.retry_backoff_seconds == 0.25

    assert LLMConfig.from_env({**base_env, "AIS_LLM_MAX_RETRIES": "0"}).max_retries == 0
    assert LLMConfig.from_env({**base_env, "AIS_LLM_MAX_RETRIES": "-3"}).max_retries == 0
    assert LLMConfig.from_env({**base_env, "AIS_LLM_MAX_RETRIES": "abc"}).max_retries == 2
    assert LLMConfig(max_retries=10).max_retries == 4

    sd = capped.safe_dict()
    assert sd["max_retries"] == 4 and sd["retry_backoff_seconds"] == 0.25
    assert "api_key" not in sd and SECRET not in json.dumps(sd)


def test_classify_http_status_codes():
    assert classify_http_status(429) == "rate_limited"
    assert classify_http_status(408) == "timeout"
    assert classify_http_status(401) == "auth_error"
    assert classify_http_status(403) == "auth_error"
    assert classify_http_status(400) == "client_error"
    assert classify_http_status(422) == "client_error"
    assert classify_http_status(503) == "server_error"
    assert classify_http_status(524) == "server_error"
    assert classify_http_status(None) == "network_error"


# ---------------------------------------------------------------------------
# 6. attempt_guard: called before every HTTP request, refuses before sending
# ---------------------------------------------------------------------------
def test_attempt_guard_is_called_before_every_request_and_blocks_before_sending():
    class BudgetHit(RuntimeError):
        pass

    client, transport, sleeps = _client([(524, "x"), (524, "x"), (524, "x")])
    allowed: list[int] = []

    def guard():
        if len(allowed) >= 2:
            raise BudgetHit("no budget left")
        allowed.append(1)

    with pytest.raises(BudgetHit):
        client.chat(MSG, attempt_guard=guard)

    assert len(allowed) == 2
    assert len(transport.calls) == 2  # third request refused before sending
    assert client.call_count == 2
    assert sleeps == [1.0]


def test_generate_json_passes_attempt_guard_through_and_records_transport_attempts():
    client, transport, sleeps = _client([(524, "x"), (200, _envelope('{"a": 1}'))])
    guard_calls: list[int] = []
    res = client.generate_json(MSG, attempt_guard=lambda: guard_calls.append(1))
    assert res.value == {"a": 1}
    assert len(guard_calls) == 2
    assert res.response.attempts == 2
    assert res.record.transport_attempts == 2
    assert len(transport.calls) == 2
    assert sleeps == [1.0]


# ---------------------------------------------------------------------------
# 7. orchestrator accounting: llm_calls == real HTTP requests, retries free
# ---------------------------------------------------------------------------
def _agent(tmp_path, steps: list, **orch_kw):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("ROI1 测试")["project_id"]
    transport = SequenceTransport(steps)
    sleeps: list[float] = []
    cfg = LLMConfig(
        mode="local",
        provider="openai-compatible",
        base_url="http://127.0.0.1:11434/v1",
        model="mock-1",
        max_retries=2,
        retry_backoff_seconds=0.0,
    )
    client = LLMClient(cfg, transport=transport, sleep_fn=sleeps.append)
    orch = SingleAgentOrchestrator(client, store, **orch_kw)
    return orch, store, pid, transport, sleeps, client


def test_llm_calls_equals_actual_http_requests_with_transient_retries(tmp_path, sandbox_config):
    steps = [
        (524, "clarify transient"),  # clarify attempt 1 -> retry
        (200, _envelope(_clarify_content(P01_SPEC))),  # clarify attempt 2
        (503, "codegen transient"),  # codegen attempt 1 -> retry
        (200, _envelope(_script_content(P01_SCRIPT))),  # codegen attempt 2
    ]
    orch, store, pid, transport, sleeps, client = _agent(tmp_path, steps, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass" and r.passed is True
    assert r.repair_rounds == 0
    assert r.llm_calls == len(transport.calls) == 4 == client.call_count
    assert r.transport_retry_attempts == 2
    assert r.contract_repair_attempts == 0 and r.json_repair_attempts == 0
    assert sleeps == [0.0, 0.0]
    assert orch.llm_calls == 4 and client.transport_retry_attempts == 2
    assert r.llm_calls <= MAX_LLM_CALLS

    clarify_rec = next(rec for rec in r.contract_records if rec["step"] == "clarify_spec")
    codegen_rec = next(rec for rec in r.contract_records if rec["step"] == "codegen")
    assert clarify_rec["transport_attempts"] == 2 and codegen_rec["transport_attempts"] == 2
    assert r.to_dict()["transport_retry_attempts"] == 2 and r.to_dict()["spec_repair_attempts"] == 0

    # persisted metadata on disk carries the new counters
    vdir = store.version_dir(pid, 1)
    vmeta = json.loads((vdir / "version_meta.json").read_text(encoding="utf-8"))
    assert vmeta["transport_retry_attempts"] == 2 and vmeta["spec_repair_attempts"] == 0
    meta = store.load_project(pid)
    assert meta["agent"]["last_run"]["transport_retry_attempts"] == 2


def test_transient_retries_do_not_consume_json_call_max_attempts_or_contract_attempts(tmp_path, sandbox_config):
    # codegen: 524 (transient retry) -> 200 "{}" (contract violation, contract repair #1) -> 200 script
    steps = [
        (200, _envelope(_clarify_content(P01_SPEC))),
        (524, "gateway"),
        (200, _envelope("{}")),
        (200, _envelope(_script_content(P01_SCRIPT))),
    ]
    orch, store, pid, transport, sleeps, client = _agent(tmp_path, steps, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.llm_calls == len(transport.calls) == 4 == client.call_count
    assert r.transport_retry_attempts == 1
    assert r.contract_repair_attempts == 1  # only the JSON contract retry, not the transient retry
    assert r.repair_rounds == 0
    codegen_recs = [rec for rec in r.contract_records if rec["step"] == "codegen"]
    assert [rec["attempt"] for rec in codegen_recs] == [1, 2]
    assert [rec["transport_attempts"] for rec in codegen_recs] == [2, 1]


def test_budget_refuses_retry_before_sending_and_never_exceeds_max_llm_calls(tmp_path, sandbox_config):
    # max_llm_calls=2: clarify (call 1) + codegen attempt 1 gets 524 (call 2);
    # the retry would be call 3 -> LLMBudgetExceeded raised before any request is sent.
    steps = [
        (200, _envelope(_clarify_content(P01_SPEC))),
        (524, "gateway"),
        (200, _envelope(_script_content(P01_SCRIPT))),
    ]
    orch, store, pid, transport, sleeps, client = _agent(
        tmp_path, steps, sandbox_config=sandbox_config, max_llm_calls=2
    )

    with pytest.raises(LLMBudgetExceeded) as ei:
        orch.generate(pid, "做一块 100×60×8 安装板")

    assert ei.value.code == "LLM_BUDGET_EXCEEDED"
    assert orch.llm_calls == 2 == len(transport.calls) == client.call_count
    assert orch.llm_calls <= MAX_LLM_CALLS
    assert sleeps == []  # refused before sleeping / sending


# ---------------------------------------------------------------------------
# 8. AgentLLMTransportError: transport failure is NOT a contract error
# ---------------------------------------------------------------------------
def test_agent_transport_error_auth_failure_is_not_mislabeled_contract_error(tmp_path):
    steps = [(401, f"invalid api key {SECRET}")]
    orch, store, pid, transport, sleeps, client = _agent(tmp_path, steps)

    with pytest.raises(AgentLLMTransportError) as ei:
        orch.generate(pid, "做一块安装板")

    err = ei.value
    assert err.code == "LLM_TRANSPORT_ERROR"
    assert err.status == 401 and err.transport_code == "auth_error"
    assert err.attempts == 1 and err.retryable is False
    assert not isinstance(err, AgentLLMContractError)
    assert len(transport.calls) == 1 and sleeps == []  # 401 is never retried
    assert SECRET not in str(err) and SECRET not in json.dumps(list(err.attempt_log), ensure_ascii=False)

    recs = [rec for rec in orch.contract_records if rec["step"] == "clarify_spec"]
    assert len(recs) == 1
    assert recs[0]["error_code"] == "auth_error"  # not LLM_CONTRACT_ERROR
    meta = store.load_project(pid)
    assert meta["agent"]["last_error"]["code"] == "LLM_TRANSPORT_ERROR"
    assert SECRET not in json.dumps(meta, ensure_ascii=False)


def test_agent_transport_error_after_exhausted_524_retries_preserves_status_attempts(tmp_path):
    steps = [(524, f"down {SECRET}"), (524, "down"), (524, "down"), (200, _envelope(_clarify_content(P01_SPEC)))]
    orch, store, pid, transport, sleeps, client = _agent(tmp_path, steps)

    with pytest.raises(AgentLLMTransportError) as ei:
        orch.generate(pid, "做一块安装板")

    err = ei.value
    assert err.code == "LLM_TRANSPORT_ERROR"
    assert err.status == 524 and err.transport_code == "server_error"
    assert err.attempts == 3 and len(err.attempt_log) == 3
    assert err.retryable is True
    assert not isinstance(err, AgentLLMContractError)
    assert orch.llm_calls == len(transport.calls) == 3 == client.call_count
    assert orch.transport_retry_attempts == 2
    assert SECRET not in str(err)
    assert store.list_versions(pid) == []  # never reached CodeGen / sandbox
    assert "LLM_CONTRACT_ERROR" not in [r.get("error_code") for r in orch.contract_records]


def test_agent_codegen_transport_failure_keeps_repair_rounds_zero(tmp_path):
    steps = [
        (200, _envelope(_clarify_content(P01_SPEC))),
        (503, "x"),
        (503, "x"),
        (503, "x"),
    ]
    orch, store, pid, transport, sleeps, client = _agent(tmp_path, steps)

    with pytest.raises(AgentLLMTransportError) as ei:
        orch.generate(pid, "做一块安装板")

    assert ei.value.status == 503 and ei.value.transport_code == "server_error"
    assert orch.llm_calls == 4 == len(transport.calls)
    assert orch.transport_retry_attempts == 2
    assert orch.contract_records[-1]["step"] == "codegen"
    assert all(rec.get("contract_repair_attempts", 0) == 0 for rec in orch.contract_records)
    assert store.list_versions(pid) == []
    meta = store.load_project(pid)
    assert meta["agent"]["last_error"]["code"] == "LLM_TRANSPORT_ERROR"
