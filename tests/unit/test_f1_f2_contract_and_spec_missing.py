"""F1.1 + F1.2 + F2.1 + F2.2 regression tests (``ais/llm/client.py`` + ``ais/pipeline/agent.py``).

Every LLM response here comes from a scripted stub transport — deterministic
pipeline/contract regression tests, NOT a real LLM benchmark score.

Covers the original bugs:
  * F1.1  ``content: null`` was ``json.dumps(None)``'d into the string ``"null"`` and
          parsed as valid JSON; missing ``content`` raised non-retryable
          ``client_error``; blank content was resent with no feedback;
          ``finish_reason`` / ``has_tool_calls`` were not recorded.
  * F1.2  the parse-failure branch resent the messages unchanged (no reason hint).
  * F2.1  the SPEC_MISSING branch returned SPEC_INVALID without a state transition
          or persisted state (self.state / meta.state left dangling in CLARIFYING).
  * F2.2  a valid-JSON clarify/spec reply with no spec and no questions (e.g. ``{}``
          or ``{"need_clarification": false, "questions": [], "spec": null}``) was
          accepted on the first try and died as SPEC_MISSING with no contract retry.
"""

from __future__ import annotations

import copy
import json

import pytest
from conftest import load_script, load_spec

from ais.llm import LLMClient, LLMConfig, LLMError, LLMJsonContractError
from ais.pipeline import AgentStateError, LLMBudgetExceeded, SingleAgentOrchestrator
from ais.storage import ProjectStore

SECRET = "sk-f1f2-secret-abcdef1234567890"
P01_SPEC = load_spec("P01")
P01_SCRIPT = load_script("P01")
TOOL_ARG_SENTINEL = "RAW-TOOL-ARGUMENTS-MUST-NEVER-LEAK"


# ---------------------------------------------------------------------------
# scripted stub transport + envelope builders
# ---------------------------------------------------------------------------
def _msg_envelope(message: dict, *, finish_reason: str | None = "stop", model: str = "test-model") -> str:
    msg = {"role": "assistant", **message}
    return json.dumps(
        {
            "id": "chatcmpl-test",
            "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )


def _content_body(content: str | None, *, finish_reason: str = "stop") -> str:
    return _msg_envelope({"content": content}, finish_reason=finish_reason)


def _clarify_content(spec: dict | None, *, need: bool = False, questions: list | None = None) -> str:
    return json.dumps(
        {"need_clarification": need, "questions": questions or [], "spec": spec}, ensure_ascii=False
    )


def _script_content(script: str) -> str:
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


class StepTransport:
    def __init__(self, bodies: list[str]):
        self.bodies = list(bodies)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload), "timeout": timeout}
        )
        body = self.bodies.pop(0) if self.bodies else _content_body("not valid json")
        return 200, body


def _client(bodies: list[str], *, api_key: str = "", mode: str = "local") -> tuple[LLMClient, StepTransport]:
    transport = StepTransport(bodies)
    cfg = LLMConfig(
        mode=mode,
        provider="openai-compatible",
        base_url="https://api.example.test/v1" if mode == "cloud" else "http://127.0.0.1:11434/v1",
        model="mock-1",
        api_key=api_key,
        max_retries=2,
        retry_backoff_seconds=0.0,
    )
    return LLMClient(cfg, transport=transport), transport


def _agent(tmp_path, bodies: list[str], *, api_key: str = "", mode: str = "local", **orch_kw):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("F1/F2 回归测试")["project_id"]
    client, transport = _client(bodies, api_key=api_key, mode=mode)
    orch = SingleAgentOrchestrator(client, store, **orch_kw)
    return orch, store, pid, transport


def _assert_retry_prefix_unchanged(transport: StepTransport, req_index: int = 0) -> list[dict]:
    """The retry request keeps the original messages unchanged and appends feedback."""
    first = transport.calls[req_index]["payload"]["messages"]
    retry = transport.calls[req_index + 1]["payload"]["messages"]
    assert retry[: len(first)] == first
    assert retry[-1]["role"] == "user"
    return retry


# ---------------------------------------------------------------------------
# F1.1 — client-level: null / missing / blank content is a retryable contract error
# ---------------------------------------------------------------------------
def test_client_null_content_with_tool_calls_is_contract_error_not_json_null():
    tool_only = _msg_envelope(
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": TOOL_ARG_SENTINEL},
                }
            ],
        },
        finish_reason="tool_calls",
    )
    client, transport = _client([tool_only])
    with pytest.raises(LLMJsonContractError) as ei:
        client.generate_json([{"role": "user", "content": "hi"}])
    err = ei.value
    assert isinstance(err, LLMJsonContractError)
    assert err.code != "client_error"
    rec = err.record
    assert rec.parse_ok is False and rec.json_repair_attempts == 0
    assert rec.finish_reason == "tool_calls"
    assert rec.has_tool_calls is True
    assert err.finish_reason == "tool_calls" and err.has_tool_calls is True
    assert err.empty_content is True
    # one HTTP request; the contract retry belongs to the orchestrator, not the client
    assert len(transport.calls) == 1
    # raw tool arguments are never copied into the record / exception text
    assert TOOL_ARG_SENTINEL not in json.dumps(rec.to_dict(), ensure_ascii=False)
    assert TOOL_ARG_SENTINEL not in str(err)


def test_client_missing_content_key_is_contract_error_not_nonretryable_client_error():
    missing = _msg_envelope({}, finish_reason="stop")  # no "content" key at all
    client, transport = _client([missing])
    with pytest.raises(LLMJsonContractError) as ei:
        client.chat([{"role": "user", "content": "hi"}])
    err = ei.value
    assert isinstance(err, LLMJsonContractError)
    # previously: LLMError(code="client_error", retryable=False) -> AgentLLMTransportError
    assert not (type(err) is LLMError and err.code == "client_error")
    assert err.record.finish_reason == "stop"
    assert err.record.has_tool_calls is False
    assert err.empty_content is True
    assert len(transport.calls) == 1


def test_client_blank_and_non_string_content_are_empty_content_contract_errors():
    for body in (_content_body("   \n  "), _msg_envelope({"content": 0}), _msg_envelope({"content": ["x"]})):
        client, _ = _client([body])
        with pytest.raises(LLMJsonContractError) as ei:
            client.generate_json([{"role": "user", "content": "hi"}])
        assert ei.value.empty_content is True
        assert ei.value.record.parse_ok is False


def test_llm_response_and_record_carry_compact_trace_fields():
    body = _msg_envelope(
        {
            "content": '{"ok": true}',
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "x", "arguments": TOOL_ARG_SENTINEL}}
            ],
        },
        finish_reason="tool_calls",
    )
    client, _ = _client([body])
    res = client.generate_json([{"role": "user", "content": "hi"}])
    assert res.value == {"ok": True}
    assert res.response.finish_reason == "tool_calls"
    assert res.response.has_tool_calls is True
    assert res.record.finish_reason == "tool_calls"
    assert res.record.has_tool_calls is True
    # compact trace only: no raw tool arguments / raw body in the record
    dumped = json.dumps(res.record.to_dict(), ensure_ascii=False)
    assert TOOL_ARG_SENTINEL not in dumped
    assert "arguments" not in dumped


# ---------------------------------------------------------------------------
# F1.1 + F1.2 — orchestrator rescue: feedback retry recovers on the 2nd attempt
# ---------------------------------------------------------------------------
def test_null_content_with_tool_calls_recovers_via_feedback_retry(tmp_path, sandbox_config):
    tool_only = _msg_envelope(
        {
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_weather", "arguments": TOOL_ARG_SENTINEL},
                }
            ],
        },
        finish_reason="tool_calls",
    )
    bodies = [
        tool_only,
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板，四角 4 个 Ø6 通孔，圆角 R5")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass" and r.passed is True
    assert r.llm_calls == 3 == len(transport.calls)
    assert r.contract_repair_attempts == 1 and r.json_repair_attempts == 0

    rec0 = r.contract_records[0]
    assert rec0["step"] == "clarify_spec" and rec0["attempt"] == 1
    assert rec0["parse_ok"] is False and rec0["contract_ok"] is False
    assert rec0["finish_reason"] == "tool_calls" and rec0["has_tool_calls"] is True
    assert rec0["contract_repair_attempts"] == 1
    rec1 = r.contract_records[1]
    assert rec1["attempt"] == 2 and rec1["contract_ok"] is True
    assert rec1["finish_reason"] == "stop" and rec1["has_tool_calls"] is False

    # the retry carries a concise reason hint (tool_calls without JSON body)
    retry = _assert_retry_prefix_unchanged(transport)
    assert len(retry) == len(transport.calls[0]["payload"]["messages"]) + 1
    hint = retry[-1]["content"]
    assert "tool_calls" in hint and "无 JSON 正文" in hint
    assert "finish_reason=tool_calls" in hint and "has_tool_calls=true" in hint
    assert "JSON" in hint and "tool_calls" in hint
    # raw tool arguments never reach the retry prompt
    assert TOOL_ARG_SENTINEL not in json.dumps(retry, ensure_ascii=False)


def test_missing_content_key_recovers_via_contract_retry(tmp_path, sandbox_config):
    bodies = [
        _msg_envelope({}, finish_reason="stop"),  # no "content" key
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.llm_calls == 3 == len(transport.calls)
    assert r.contract_repair_attempts == 1
    rec0 = r.contract_records[0]
    assert rec0["step"] == "clarify_spec" and rec0["parse_ok"] is False
    assert rec0["contract_repair_attempts"] == 1
    retry = _assert_retry_prefix_unchanged(transport)
    assert "内容为空" in retry[-1]["content"]


def test_blank_content_recovers_via_feedback_retry(tmp_path, sandbox_config):
    bodies = [
        _content_body("   \n  "),
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.llm_calls == 3 and r.contract_repair_attempts == 1
    retry = _assert_retry_prefix_unchanged(transport)
    assert "内容为空" in retry[-1]["content"]
    assert "空串" in retry[-1]["content"] or "全空白" in retry[-1]["content"]


def test_length_truncated_reply_hint_and_recorded_finish_reason(tmp_path, sandbox_config):
    truncated = '{"need_clarification": false, "questions": [], "spec": {"schema_version": "1.0"'
    bodies = [
        _content_body(truncated, finish_reason="length"),
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.llm_calls == 3 and r.contract_repair_attempts == 1
    rec0 = r.contract_records[0]
    assert rec0["step"] == "clarify_spec" and rec0["parse_ok"] is False
    assert rec0["finish_reason"] == "length"
    assert rec0["has_tool_calls"] is False
    assert rec0["contract_repair_attempts"] == 1

    retry = _assert_retry_prefix_unchanged(transport)
    hint = retry[-1]["content"]
    assert "截断" in hint and "finish_reason=length" in hint
    # the truncated text is echoed back (assistant turn) for the syntax-error retry
    assert retry[-2]["role"] == "assistant" and "schema_version" in retry[-2]["content"]


def test_json_syntax_error_feedback_is_redacted_and_mentions_syntax(tmp_path, sandbox_config):
    bodies = [
        _content_body(f"I cannot do that. api_key={SECRET}"),
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(
        tmp_path, bodies, api_key=SECRET, mode="cloud", sandbox_config=sandbox_config
    )

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.llm_calls == 3 and r.contract_repair_attempts == 1
    rec0 = r.contract_records[0]
    assert rec0["parse_ok"] is False and rec0["finish_reason"] == "stop"
    assert SECRET not in json.dumps(r.to_dict(), ensure_ascii=False)
    retry = _assert_retry_prefix_unchanged(transport)
    blob = json.dumps(retry, ensure_ascii=False)
    assert SECRET not in blob
    assert "[REDACTED]" in blob  # the bad output echo is scrubbed
    assert "JSON 语法错" in retry[-1]["content"]
    assert retry[-2]["role"] == "assistant"


def test_repeated_empty_content_stays_bounded_at_two_attempts(tmp_path):
    bodies = [_content_body("   "), _content_body("")]
    orch, store, pid, transport = _agent(tmp_path, bodies)

    with pytest.raises(Exception) as ei:
        orch.generate(pid, "做一块安装板")
    assert getattr(ei.value, "code", None) == "LLM_CONTRACT_ERROR"
    assert orch.llm_calls == 2 == len(transport.calls)  # exactly 1 contract retry
    recs = [rec for rec in orch.contract_records if rec["step"] == "clarify_spec"]
    assert [rec["contract_repair_attempts"] for rec in recs] == [1, 0]
    assert all(rec["parse_ok"] is False for rec in recs)


# ---------------------------------------------------------------------------
# F2.2 — missing spec + no questions: ONE bounded contract retry
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "missing_payload",
    [
        {"need_clarification": False, "questions": [], "spec": None},
        {},
    ],
    ids=["spec_null", "empty_object"],
)
def test_missing_spec_payload_rescued_by_one_contract_retry(tmp_path, sandbox_config, missing_payload):
    bodies = [
        _content_body(json.dumps(missing_payload, ensure_ascii=False)),
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
        _content_body(_script_content(P01_SCRIPT)),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass" and r.passed is True
    assert r.llm_calls == 3 == len(transport.calls)  # clarify + 1 contract retry + codegen
    assert r.contract_repair_attempts == 1
    recs = [rec for rec in r.contract_records if rec["step"] == "clarify_spec"]
    assert [rec["attempt"] for rec in recs] == [1, 2]
    assert [rec["contract_ok"] for rec in recs] == [False, True]
    assert [rec["contract_repair_attempts"] for rec in recs] == [1, 0]

    retry = _assert_retry_prefix_unchanged(transport)
    hint = retry[-1]["content"]
    assert "输出契约修复" in hint or "契约" in hint
    assert "spec" in hint and "questions" in hint


def test_missing_spec_payload_twice_ends_spec_invalid_with_consistent_state(tmp_path):
    # Two consecutive missing payloads: 1 contract retry is spent, then the flow lands
    # in the SPEC_MISSING branch -> SPEC_INVALID with _transition + _store_agent.
    bodies = [
        _content_body(json.dumps({"need_clarification": False, "questions": [], "spec": None})),
        _content_body("{}"),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies)

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "SPEC_INVALID" and r.outcome == "spec_invalid"
    assert r.error_code == "SPEC_MISSING"
    assert r.passed is False
    assert r.llm_calls == 2 == len(transport.calls)
    assert r.contract_repair_attempts == 1
    assert [rec["step"] for rec in r.contract_records] == ["clarify_spec", "clarify_spec"]
    assert [rec["contract_ok"] for rec in r.contract_records] == [False, False]
    assert [rec["contract_repair_attempts"] for rec in r.contract_records] == [1, 0]

    # F2.1: state machine + persisted project state agree with the returned result
    assert orch.state == "SPEC_INVALID"
    assert [h["to"] for h in r.state_history][-1] == "SPEC_INVALID"
    assert any(h["from"] == "CLARIFYING" and h["to"] == "SPEC_INVALID" for h in r.state_history)
    meta = store.load_project(pid)
    assert meta["state"] == "SPEC_INVALID"
    assert meta["agent"]["state"] == "SPEC_INVALID"
    assert meta["agent"]["pending_questions"] == []
    # no longer mistaken for a pending clarification: confirm() refuses consistently
    with pytest.raises(AgentStateError) as ei:
        orch.confirm(pid, {})
    assert ei.value.code == "NOTHING_TO_CONFIRM"
    assert store.list_versions(pid) == []


def test_missing_spec_contract_retry_respects_max_llm_calls(tmp_path):
    bodies = [
        _content_body(json.dumps({"need_clarification": False, "questions": [], "spec": None})),
        _content_body(_clarify_content(copy.deepcopy(P01_SPEC))),
    ]
    orch, store, pid, transport = _agent(tmp_path, bodies, max_llm_calls=1)

    with pytest.raises(LLMBudgetExceeded) as ei:
        orch.generate(pid, "做一块安装板")
    assert ei.value.code == "LLM_BUDGET_EXCEEDED"
    assert orch.llm_calls == 1 == len(transport.calls)  # retry refused before sending
    recs = [rec for rec in orch.contract_records if rec["step"] == "clarify_spec"]
    assert len(recs) == 1 and recs[0]["contract_ok"] is False


# ---------------------------------------------------------------------------
# F2.2 — questions-only clarification (spec=null) must NOT be hurt
# ---------------------------------------------------------------------------
def test_questions_only_clarification_still_returns_clarifying(tmp_path):
    questions = [
        {
            "id": "Q1",
            "parameter": "hole_inset",
            "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
            "suggested_value": 10,
            "unit": "mm",
        }
    ]
    bodies = [_content_body(_clarify_content(None, need=True, questions=questions))]
    orch, store, pid, transport = _agent(tmp_path, bodies)

    r = orch.generate(pid, "帮我做个安装板")

    assert r.state == "CLARIFYING" and r.outcome == "clarifying"
    assert len(r.questions) == 1 and r.questions[0]["parameter"] == "hole_inset"
    assert r.llm_calls == 1 == len(transport.calls)  # no contract retry consumed
    assert r.contract_repair_attempts == 0
    rec = r.contract_records[0]
    assert rec["step"] == "clarify_spec" and rec["contract_ok"] is True
    meta = store.load_project(pid)
    assert meta["state"] == "CLARIFYING"
    assert meta["agent"]["pending_questions"][0]["parameter"] == "hole_inset"


def test_questions_only_as_strings_is_also_accepted(tmp_path):
    bodies = [_content_body(_clarify_content(None, need=True, questions=["板厚多少？", "孔径多少？"]))]
    orch, store, pid, transport = _agent(tmp_path, bodies)

    r = orch.generate(pid, "帮我做个安装板")

    assert r.state == "CLARIFYING" and len(r.questions) == 2
    assert r.llm_calls == 1 and r.contract_repair_attempts == 0


def test_non_object_clarify_payload_still_raises_contract_error(tmp_path):
    # non-dict payloads are NOT routed to SPEC_MISSING; they stay LLM_CONTRACT_ERROR
    bodies = [_content_body("[]"), _content_body('"just a string"')]
    orch, store, pid, transport = _agent(tmp_path, bodies)

    with pytest.raises(Exception) as ei:
        orch.generate(pid, "帮我做个安装板")
    assert getattr(ei.value, "code", None) == "LLM_CONTRACT_ERROR"
    assert orch.llm_calls == 2 == len(transport.calls)
