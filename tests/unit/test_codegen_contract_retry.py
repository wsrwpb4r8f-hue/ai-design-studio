"""Regression tests: CodeGen required-field contract retry + run_llm_suite llm_calls backfill.

Every LLM response in this file comes from a scripted mock transport/fake client —
these are pipeline regression tests, NOT a real LLM benchmark score.
"""

from __future__ import annotations

import copy
import json
import sys

import pytest
from conftest import PARTS_DIR, load_script, load_spec

ROOT = PARTS_DIR.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import eval.run_benchmark as rb  # noqa: E402
from ais.config import Settings  # noqa: E402
from ais.llm import LLMClient, LLMConfig  # noqa: E402
from ais.llm.client import LLMJsonResult, LlmContractRecord, LLMResponse  # noqa: E402
from ais.pipeline import (  # noqa: E402
    MAX_LLM_CALLS,
    AgentLLMContractError,
    LLMBudgetExceeded,
    SingleAgentOrchestrator,
)
from ais.pipeline.agent import JSON_CALL_MAX_ATTEMPTS  # noqa: E402
from ais.storage import ProjectStore  # noqa: E402

P01_SCRIPT = load_script("P01")
P01_SPEC = load_spec("P01")
BAD_SYNTAX_SCRIPT = 'PARAMS = {"length": 100.0}\n\n\ndef build(params:\n    return None\n'


class ScriptedTransport:
    """Mock transport returning scripted assistant contents in order."""

    def __init__(self, contents: list[str]):
        self.contents = list(contents)
        self.calls: list[dict] = []

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": dict(headers), "payload": copy.deepcopy(payload)})
        content = self.contents.pop(0) if self.contents else "not valid json"
        envelope = {
            "id": "chatcmpl-mock",
            "model": "mock-1",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
        return 200, json.dumps(envelope)


def make_client(contents: list[str]):
    transport = ScriptedTransport(contents)
    cfg = LLMConfig(
        mode="local",
        provider="mock",
        base_url="http://127.0.0.1:11434/v1",
        model="mock-1",
        api_key="",
    )
    return LLMClient(cfg, transport=transport), transport


def _clarify_payload(spec: dict | None = None, *, need: bool = False, questions: list | None = None) -> dict:
    return {"need_clarification": need, "questions": questions or [], "spec": spec}


def clarify_ok() -> str:
    return json.dumps(_clarify_payload(copy.deepcopy(P01_SPEC)), ensure_ascii=False)


def script_json(script: str) -> str:
    return json.dumps({"script": script, "explanation": "mock"}, ensure_ascii=False)


def _new_project(tmp_path, contents: list[str], **orch_kw):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("契约重试测试")["project_id"]
    client, transport = make_client(contents)
    orch = SingleAgentOrchestrator(client, store, **orch_kw)
    return orch, store, pid, transport


# ---------------------------------------------------------------------------
# Bug 1: missing/blank 'script' contract error is retried (bounded)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_script_reply", ["{}", '{"script": ""}', '{"script": "   "}', '{"explanation": "x"}'])
def test_codegen_missing_script_retry_recovers_first_pass(tmp_path, sandbox_config, bad_script_reply):
    contents = [clarify_ok(), bad_script_reply, script_json(P01_SCRIPT)]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass" and r.passed is True
    # clarify 1 + codegen attempt 1 (contract violation) + codegen attempt 2 (recovered)
    assert r.llm_calls == 3 and len(transport.calls) == 3
    assert r.json_repair_attempts == 0 and r.contract_repair_attempts == 1

    codegen_recs = [rec for rec in r.contract_records if rec["step"] == "codegen"]
    assert len(codegen_recs) == 2
    assert codegen_recs[0]["attempt"] == 1
    assert codegen_recs[0]["parse_ok"] is True and codegen_recs[0]["contract_ok"] is False
    assert codegen_recs[0]["error_code"] == "LLM_CONTRACT_ERROR"
    assert "script" in codegen_recs[0]["error_message"]
    assert codegen_recs[0]["contract_repair_attempts"] == 1
    assert codegen_recs[1]["attempt"] == 2
    assert codegen_recs[1]["contract_ok"] is True
    assert codegen_recs[1]["contract_repair_attempts"] == 0

    # the retry resends the original CodeGen messages unchanged, plus the rejected output
    # (assistant) and a short contract-fix instruction (user).
    first_messages = transport.calls[1]["payload"]["messages"]
    retry_messages = transport.calls[2]["payload"]["messages"]
    assert retry_messages[: len(first_messages)] == first_messages
    assert len(retry_messages) == len(first_messages) + 2
    assert retry_messages[-2]["role"] == "assistant"
    assert retry_messages[-1]["role"] == "user"
    assert "契约" in retry_messages[-1]["content"] and "script" in retry_messages[-1]["content"]
    assert transport.calls[1]["payload"]["messages"] == first_messages  # first call untouched


def test_codegen_missing_script_all_attempts_raises_bounded(tmp_path, sandbox_config):
    # clarify 1 + exactly JSON_CALL_MAX_ATTEMPTS codegen attempts, all missing 'script'
    contents = [clarify_ok(), "{}", json.dumps({"script": ""})]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    with pytest.raises(AgentLLMContractError) as ei:
        orch.generate(pid, "做一块 100×60×8 安装板")
    assert ei.value.code == "LLM_CONTRACT_ERROR"
    assert "script" in str(ei.value)
    assert JSON_CALL_MAX_ATTEMPTS == 2
    assert orch.llm_calls == 1 + JSON_CALL_MAX_ATTEMPTS == 3
    assert len(transport.calls) == 3
    assert orch.llm_calls <= MAX_LLM_CALLS

    codegen_recs = [rec for rec in orch.contract_records if rec["step"] == "codegen"]
    assert len(codegen_recs) == 2
    assert all(rec["contract_ok"] is False and rec["parse_ok"] is True for rec in codegen_recs)
    # the first failure issued one bounded contract repair retry; the last one did not
    assert [rec["contract_repair_attempts"] for rec in codegen_recs] == [1, 0]
    assert orch._total_contract_repair_attempts() == 1

    # no script ever reached the sandbox: no versions written, state never became PREVIEW_READY
    assert store.list_versions(pid) == []
    assert "PREVIEW_READY" not in [h["to"] for h in orch.state_history]
    meta = store.load_project(pid)
    assert meta["agent"]["last_error"]["code"] == "LLM_CONTRACT_ERROR"


def test_codegen_contract_retry_cannot_exceed_max_llm_calls(tmp_path, sandbox_config):
    # max_llm_calls=2: clarify (call 1) + codegen attempt 1 (call 2, contract violation);
    # the repair retry would be call 3 -> refused with LLMBudgetExceeded.
    contents = [clarify_ok(), "{}", script_json(P01_SCRIPT)]
    orch, store, pid, transport = _new_project(
        tmp_path, contents, sandbox_config=sandbox_config, max_llm_calls=2
    )

    with pytest.raises(LLMBudgetExceeded) as ei:
        orch.generate(pid, "做一块 100×60×8 安装板")
    assert ei.value.code == "LLM_BUDGET_EXCEEDED"
    assert orch.llm_calls == 2 and len(transport.calls) == 2
    codegen_recs = [rec for rec in orch.contract_records if rec["step"] == "codegen"]
    assert len(codegen_recs) == 1 and codegen_recs[0]["contract_ok"] is False
    assert codegen_recs[0]["contract_repair_attempts"] == 1


def test_repair_call_missing_script_is_retried_too(tmp_path, sandbox_config):
    # codegen gives a syntactically broken script (fast static-check failure, no build yet);
    # repair round 1 first replies without 'script', then recovers with the valid script.
    contents = [
        clarify_ok(),
        script_json(BAD_SYNTAX_SCRIPT),
        "{}",
        script_json(P01_SCRIPT),
    ]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一块 100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "post_repair" and r.repair_rounds == 1
    # clarify 1 + codegen 1 + repair_1 attempt 1 + repair_1 attempt 2
    assert r.llm_calls == 4 and len(transport.calls) == 4
    assert r.contract_repair_attempts == 1
    repair_recs = [rec for rec in r.contract_records if rec["step"] == "repair_1"]
    assert len(repair_recs) == 2
    assert repair_recs[0]["contract_ok"] is False and repair_recs[0]["contract_repair_attempts"] == 1
    assert repair_recs[1]["contract_ok"] is True and repair_recs[1]["contract_repair_attempts"] == 0


# ---------------------------------------------------------------------------
# Bug 2: run_llm_suite backfills llm_calls already spent when a part throws
# ---------------------------------------------------------------------------
def _install_fake_llm(monkeypatch, scripted: list[dict]):
    """Patch LLMClient used inside run_llm_suite; returns call counter holder."""
    holder: dict = {"queue": list(scripted), "calls": 0}

    class FakeClient:
        def __init__(self, config):
            self.config = config

        def generate_json(self, messages, *, attempt_guard=None):
            if attempt_guard is not None:
                attempt_guard()
            holder["calls"] += 1
            item = holder["queue"].pop(0)
            content = json.dumps(item, ensure_ascii=False)
            record = LlmContractRecord(
                json_repair_attempts=0,
                parse_ok=True,
                repairs_applied=[],
                redacted_headers={},
                mode=self.config.mode,
                provider=self.config.provider,
                model=self.config.model,
            )
            return LLMJsonResult(
                value=item,
                record=record,
                response=LLMResponse(text=content, model=self.config.model),
            )

    monkeypatch.setattr("ais.llm.client.LLMClient", FakeClient)
    return holder


def _bench_settings(sandbox_config, *, max_llm_calls: int = 8) -> Settings:
    return Settings(
        llm=LLMConfig(
            mode="local",
            provider="openai-compatible",
            base_url="http://127.0.0.1:11434/v1",
            model="fake-model",
            api_key="",
            temperature=0.0,
        ),
        sandbox=sandbox_config,
        max_llm_calls=max_llm_calls,
        max_clarify_questions=3,
    )


def _part(prompt: str = "做一块 100×60×8 安装板") -> dict:
    return {"P02": {"prompt": prompt, "spec": copy.deepcopy(P01_SPEC), "script_path": "unused"}}


def test_run_llm_suite_exception_backfills_llm_calls(tmp_path, sandbox_config, monkeypatch):
    # generate: clarify ok (1) + codegen attempt 1 {} (2) + codegen attempt 2 {} (3) -> raises
    holder = _install_fake_llm(monkeypatch, [_clarify_payload(P01_SPEC), {}, {"script": "   "}])

    report = rb.run_llm_suite(
        _part(), settings=_bench_settings(sandbox_config), work_dir=tmp_path / "work"
    )

    rec = report["records"][0]
    assert rec["part"] == "P02"
    assert rec["passed"] is False and rec["first_pass"] is False and rec["post_repair"] is False
    assert rec["error_code"] == "LLM_CONTRACT_ERROR"
    assert "script" in rec["error_message"]
    # the old bug recorded 0 here even though the orchestrator had really spent 3 calls
    assert holder["calls"] == 3
    assert rec["llm_calls"] == 3
    assert rec["llm_calls"] == holder["calls"]
    assert rec["contract_repair_attempts"] == 1
    assert rec["json_repair_attempts"] == 0
    assert report["first_pass"] == 0 and report["post_repair"] == 0


def test_run_llm_suite_exception_after_confirm_adds_prior_request_calls(tmp_path, sandbox_config, monkeypatch):
    # generate: clarification question only, no spec draft (1 call).
    # confirm request: re-runs clarify/spec -> ready spec (1), then codegen attempt 1
    # ({"explanation": ...}) and attempt 2 ("{}") both fail the 'script' contract (2 more)
    # -> raises with 3 in-flight calls; record must be 1 + 3 = 4, not 0 or 3.
    q = {
        "id": "Q1",
        "parameter": "hole_inset",
        "question": "孔中心距相邻两边多少？建议 10 mm",
        "suggested_value": 10,
        "unit": "mm",
    }
    holder = _install_fake_llm(
        monkeypatch,
        [
            _clarify_payload(None, need=True, questions=[q]),
            _clarify_payload(P01_SPEC),
            {"explanation": "still no script"},
            "{}",
        ],
    )

    report = rb.run_llm_suite(
        _part(), settings=_bench_settings(sandbox_config), work_dir=tmp_path / "work"
    )

    rec = report["records"][0]
    assert rec["error_code"] == "LLM_CONTRACT_ERROR"
    assert holder["calls"] == 4
    assert rec["llm_calls"] == 4
    assert rec["clarify_rounds"] == 1
    assert rec["contract_repair_attempts"] == 1


def test_run_llm_suite_success_path_counts_unchanged(tmp_path, sandbox_config, monkeypatch):
    holder = _install_fake_llm(monkeypatch, [_clarify_payload(P01_SPEC), {"script": P01_SCRIPT}])

    report = rb.run_llm_suite(
        _part(), settings=_bench_settings(sandbox_config), work_dir=tmp_path / "work"
    )

    rec = report["records"][0]
    assert rec["passed"] is True and rec["first_pass"] is True and rec["post_repair"] is True
    assert rec["outcome"] == "first_pass"
    assert holder["calls"] == 2 and rec["llm_calls"] == 2
    assert rec["contract_repair_attempts"] == 0 and rec["json_repair_attempts"] == 0
    assert report["first_pass_raw"] == "1/1" and report["post_repair_raw"] == "1/1"
