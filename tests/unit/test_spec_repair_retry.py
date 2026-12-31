"""ROI #2: bounded (max 1) SPEC_INVALID validation-feedback repair in ``ais/pipeline/agent.py``.

Covers:
  * invalid clarify/spec output -> ONE feedback retry (original messages + rejected spec
    JSON + <=10 sanitized validation errors) -> valid spec -> SPEC_READY -> PREVIEW_READY
    with repair_rounds=0 and spec_repair_attempts=1;
  * two consecutive invalid specs stay SPEC_INVALID with the FULL validation_errors and
    never call CodeGen / sandbox;
  * budget exhausted -> no repair request is sent (SPEC_INVALID kept);
  * feedback is capped at 10 errors, redacted and bounded; original schema/validator is
    never relaxed (repaired output goes through the unmodified validate_spec());
  * prompt builder lives in agent.py (prompts.py untouched -> prompt hash lock unchanged).

All LLM responses come from scripted stub transports — deterministic pipeline tests,
NOT a real LLM benchmark score.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest
from conftest import load_script, load_spec

from ais.llm import LLMClient, LLMConfig
from ais.pipeline import AgentLLMContractError, SingleAgentOrchestrator
from ais.pipeline.agent import (
    SPEC_REPAIR_MAX_ATTEMPTS,
    SPEC_REPAIR_MAX_ERRORS,
    _build_spec_repair_messages,
)
from ais.spec import validate_spec
from ais.storage import ProjectStore

SECRET = "sk-roi2-secret-abcdef1234567890"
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


def _clarify_content(spec: dict | None, *, need: bool = False, questions: list | None = None) -> str:
    return json.dumps(
        {"need_clarification": need, "questions": questions or [], "spec": spec}, ensure_ascii=False
    )


def _script_content(script: str) -> str:
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


def _schema_invalid_spec() -> dict:
    """P01 with constraints[0].id = 'C1' (violates R1 pattern ^[a-z][a-z0-9_]{0,31}$)."""
    spec = copy.deepcopy(P01_SPEC)
    spec["constraints"][0]["id"] = "C1"
    return spec


def _semantic_invalid_spec() -> dict:
    """P01 with hole_inset=2 (< hole_d/2=3) -> semantic HOLE_OUT_OF_BOUNDS (schema still valid)."""
    spec = copy.deepcopy(P01_SPEC)
    for p in spec["parameters"]:
        if p["name"] == "hole_inset":
            p["value"] = 2
    return spec


def _assert_invalid(spec: dict) -> None:
    structural, sem = validate_spec(copy.deepcopy(spec))
    assert structural or not sem.ok


class SequenceTransport:
    def __init__(self, steps: list):
        self.steps = list(steps)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append(
            {"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload), "timeout": timeout}
        )
        step = self.steps.pop(0) if self.steps else (200, _envelope("not valid json"))
        return step


def _agent(tmp_path, contents: list[str], *, api_key: str = "", mode: str = "local", **orch_kw):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("ROI2 测试")["project_id"]
    transport = SequenceTransport([(200, _envelope(c)) for c in contents])
    sleeps: list[float] = []
    cfg = LLMConfig(
        mode=mode,
        provider="openai-compatible",
        base_url="https://api.example.test/v1" if mode == "cloud" else "http://127.0.0.1:11434/v1",
        model="mock-1",
        api_key=api_key,
        max_retries=2,
        retry_backoff_seconds=0.0,
    )
    client = LLMClient(cfg, transport=transport, sleep_fn=sleeps.append)
    orch = SingleAgentOrchestrator(client, store, **orch_kw)
    return orch, store, pid, transport


# ---------------------------------------------------------------------------
# 1. invalid -> valid after ONE repair -> SPEC_READY -> PREVIEW_READY, repair_rounds=0
# ---------------------------------------------------------------------------
def test_invalid_spec_repaired_once_then_preview_ready(tmp_path, sandbox_config, caplog):
    bad = _schema_invalid_spec()
    _assert_invalid(bad)
    contents = [
        _clarify_content(bad),
        _clarify_content(copy.deepcopy(P01_SPEC)),
        _script_content(P01_SCRIPT),
    ]
    orch, store, pid, transport = _agent(
        tmp_path, contents, api_key=SECRET, mode="cloud", sandbox_config=sandbox_config
    )

    with caplog.at_level(logging.INFO, logger="ais.llm"):
        r = orch.generate(pid, "做一块 100×60×8 安装板，四角 4 个 Ø6 通孔，圆角 R5")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass" and r.passed is True
    assert r.repair_rounds == 0
    assert r.spec_repair_attempts == 1
    assert r.llm_calls == 3 == len(transport.calls)  # clarify + 1 spec repair + codegen
    assert r.transport_retry_attempts == 0
    assert r.contract_repair_attempts == 0
    assert r.json_repair_attempts == 0
    assert [rec["step"] for rec in r.contract_records] == ["clarify_spec", "clarify_spec_repair", "codegen"]
    assert r.to_dict()["spec_repair_attempts"] == 1

    # ---- repair request = original messages + rejected spec JSON + <=10 sanitized errors ----
    original_msgs = transport.calls[0]["payload"]["messages"]
    repair_msgs = transport.calls[1]["payload"]["messages"]
    assert repair_msgs[: len(original_msgs)] == original_msgs
    assert len(repair_msgs) == len(original_msgs) + 2
    assert repair_msgs[-2]["role"] == "assistant"
    echo = repair_msgs[-2]["content"]
    assert "mounting_plate" in echo and "C1" in echo  # the rejected spec JSON is echoed back
    user_feedback = repair_msgs[-1]["content"]
    assert repair_msgs[-1]["role"] == "user"
    assert "SCHEMA_INVALID" in user_feedback
    assert "does not match pattern" in user_feedback
    assert "PartSpec 校验修复" in user_feedback
    assert SECRET not in json.dumps(repair_msgs, ensure_ascii=False)
    assert SECRET not in caplog.text

    # no ad-hoc prompt turn ever went into prompts.py / prompt hashes are stable per call
    assert r.prompt_version == "m3-v2"

    # ---- persisted metadata ----
    vdir = store.version_dir(pid, 1)
    vmeta = json.loads((vdir / "version_meta.json").read_text(encoding="utf-8"))
    assert vmeta["spec_repair_attempts"] == 1 and vmeta["transport_retry_attempts"] == 0
    assert vmeta["repair_round"] == 0 and vmeta["outcome"] == "first_pass"
    meta = store.load_project(pid)
    assert meta["state"] == "PREVIEW_READY"
    assert meta["agent"]["last_run"]["spec_repair_attempts"] == 1
    # the accepted spec is exactly the original schema-validated P01 spec (validator untouched)
    assert meta["agent"]["draft_spec"] == P01_SPEC


def test_semantic_invalid_spec_feedback_carries_semantic_error_values(tmp_path, sandbox_config):
    bad = _semantic_invalid_spec()
    structural, sem = validate_spec(copy.deepcopy(bad))
    assert structural == [] and sem.error_codes() == ["HOLE_OUT_OF_BOUNDS"]
    contents = [
        _clarify_content(bad),
        _clarify_content(copy.deepcopy(P01_SPEC)),
        _script_content(P01_SCRIPT),
    ]
    orch, store, pid, transport = _agent(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.spec_repair_attempts == 1 and r.repair_rounds == 0
    assert r.llm_calls == 3 == len(transport.calls)
    user_feedback = transport.calls[1]["payload"]["messages"][-1]["content"]
    assert "HOLE_OUT_OF_BOUNDS" in user_feedback
    assert "inset=2.0" in user_feedback
    assert "$.features[F2]" in user_feedback


# ---------------------------------------------------------------------------
# 2. two consecutive invalid specs -> SPEC_INVALID, full validation_errors, NO CodeGen
# ---------------------------------------------------------------------------
def test_two_invalid_specs_stay_spec_invalid_and_never_call_codegen(tmp_path):
    first_bad = _schema_invalid_spec()
    second_bad = _semantic_invalid_spec()
    contents = [
        _clarify_content(first_bad),
        _clarify_content(second_bad),
        _script_content(P01_SCRIPT),  # must NEVER be consumed
    ]
    orch, store, pid, transport = _agent(tmp_path, contents)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "SPEC_INVALID" and r.outcome == "spec_invalid"
    assert r.error_code == "SPEC_INVALID"
    assert r.passed is False
    assert r.spec_repair_attempts == 1
    assert r.llm_calls == 2 == len(transport.calls)  # clarify + exactly one repair attempt
    assert [rec["step"] for rec in r.contract_records] == ["clarify_spec", "clarify_spec_repair"]
    assert store.list_versions(pid) == []  # CodeGen / sandbox never ran
    states = [h["to"] for h in r.state_history]
    assert "SPEC_READY" not in states and "GENERATED" not in states and states[-1] == "SPEC_INVALID"

    # full validation_errors of the final rejected spec (semantic HOLE_OUT_OF_BOUNDS kept)
    assert r.validation_errors and all(e["severity"] == "error" for e in r.validation_errors)
    assert [e["code"] for e in r.validation_errors] == ["HOLE_OUT_OF_BOUNDS"]
    assert "inset=2.0" in r.validation_errors[0]["message"]
    assert r.spec == second_bad
    meta = store.load_project(pid)
    assert meta["state"] == "SPEC_INVALID"
    assert meta["agent"]["pending_questions"] == []


# ---------------------------------------------------------------------------
# 3. budget insufficient -> NO repair request is sent
# ---------------------------------------------------------------------------
def test_budget_insufficient_skips_spec_repair_request(tmp_path):
    bad = _schema_invalid_spec()
    contents = [
        _clarify_content(bad),
        _clarify_content(copy.deepcopy(P01_SPEC)),  # must not be requested
        _script_content(P01_SCRIPT),
    ]
    orch, store, pid, transport = _agent(tmp_path, contents, max_llm_calls=1)

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "SPEC_INVALID" and r.outcome == "spec_invalid" and r.error_code == "SPEC_INVALID"
    assert r.spec_repair_attempts == 0
    assert r.llm_calls == 1 == len(transport.calls)  # only the initial clarify request
    assert [rec["step"] for rec in r.contract_records] == ["clarify_spec"]
    # missing repair means the original spec's full validation errors are returned
    assert r.validation_errors and r.validation_errors[0]["code"] == "SCHEMA_INVALID"
    assert any("does not match pattern" in e["message"] for e in r.validation_errors)
    assert store.list_versions(pid) == []
    assert SPEC_REPAIR_MAX_ATTEMPTS == 1


# ---------------------------------------------------------------------------
# 4. feedback cap (<=10 errors) + redaction + bounded echo; full validation_errors kept
# ---------------------------------------------------------------------------
def test_feedback_lists_at_most_10_errors_but_result_keeps_full_validation_errors(tmp_path):
    # {"a": 1, "b": 2} fails with 9 missing top-level fields + 2 additional-property errors = 11
    bad = {"a": 1, "b": 2}
    structural, _ = validate_spec(copy.deepcopy(bad))
    assert len(structural) == 11
    contents = [_clarify_content(bad), _clarify_content(copy.deepcopy(bad))]
    orch, store, pid, transport = _agent(tmp_path, contents)

    r = orch.generate(pid, "做一块安装板")

    assert r.state == "SPEC_INVALID" and r.error_code == "SPEC_INVALID"
    assert r.spec_repair_attempts == 1
    assert len(r.validation_errors) == 11  # FULL errors preserved in the result
    user_feedback = transport.calls[1]["payload"]["messages"][-1]["content"]
    assert user_feedback.count('"code": "SCHEMA_INVALID"') == SPEC_REPAIR_MAX_ERRORS == 10


def test_repair_feedback_builder_redacts_and_bounds_echo():
    base = [
        {"role": "system", "content": "sys prompt"},
        {"role": "user", "content": "设计一块安装板"},
    ]
    rejected = {"title": "x", "leaked": SECRET, "pad": "A" * 9000}
    issues = [
        {"code": f"E{i}", "path": f"$.p[{i}]", "message": f"bad {i} api_key={SECRET}"}
        for i in range(15)
    ]
    msgs = _build_spec_repair_messages(base, rejected, issues, secrets=[SECRET])

    assert msgs[: len(base)] == base
    assert len(msgs) == len(base) + 2
    assert msgs[-2]["role"] == "assistant" and msgs[-1]["role"] == "user"
    blob = json.dumps(msgs, ensure_ascii=False)
    assert SECRET not in blob
    assert "[REDACTED]" in msgs[-2]["content"] and "[REDACTED]" in msgs[-1]["content"]
    assert len(msgs[-2]["content"]) <= 6000  # echo is truncated
    feedback = msgs[-1]["content"]
    assert "E0" in feedback and "E9" in feedback
    assert '"E10"' not in feedback and '"E14"' not in feedback
    assert feedback.count('"code":') == 10
    assert "PartSpec v1.0" in feedback


def test_prompts_module_not_used_for_repair_builder():
    # The feedback builder is a private agent.py helper; ais/llm/prompts.py has no
    # spec-repair builder and the m3-v2 prompt surface stays untouched.
    import ais.llm.prompts as prompts_mod
    from ais.pipeline import agent as agent_mod

    assert hasattr(agent_mod, "_build_spec_repair_messages")
    assert not hasattr(prompts_mod, "_build_spec_repair_messages")
    assert not hasattr(prompts_mod, "build_spec_repair_messages")
    assert "SPEC_REPAIR" not in prompts_mod.PROMPTS
