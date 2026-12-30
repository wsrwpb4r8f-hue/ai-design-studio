"""M3: single-agent closed-loop state machine tests (MockLLM pipeline tests ONLY).

IMPORTANT: every LLM response in this file comes from a scripted MockLLM
transport (``AIS_LLM_PROVIDER=mock``). These tests prove the deterministic
state machine, repair loop, repair_log.json, budget guard, JSON-repair counting
and key redaction. They are **pipeline tests, NOT a real LLM benchmark score**.
"""

from __future__ import annotations

import copy
import json
import logging

import pytest
from conftest import load_script, load_spec

from ais.llm import LLMClient, LLMConfig
from ais.llm.prompts import (
    CLARIFY_AND_SPEC_PROMPT,
    GENERATE_SCRIPT_PROMPT,
    PROMPT_VERSION,
    REPAIR_PROMPT,
    build_repair_messages,
    prompt_hashes,
    traceback_excerpt,
)
from ais.pipeline import (
    MAX_LLM_CALLS,
    MAX_REPAIR,
    AgentStateError,
    LLMBudgetExceeded,
    SingleAgentOrchestrator,
)
from ais.spec import SpecEditError
from ais.storage import ProjectStore

SECRET = "sk-m3-secret-abcdef1234567890"
P01_SCRIPT = load_script("P01")
P01_SPEC = load_spec("P01")

# Wrong scripts for the repair-path tests
BAD_SYNTAX_SCRIPT = 'PARAMS = {"length": 100.0}\n\n\ndef build(params:\n    return None\n'
BAD_HOLE_D_SCRIPT = P01_SCRIPT.replace("Circle(d / 2, mode=Mode.SUBTRACT)", "Circle(d, mode=Mode.SUBTRACT)")
BAD_HEIGHT_SCRIPT = P01_SCRIPT.replace("extrude(amount=T)", "extrude(amount=T * 2)")
assert BAD_HOLE_D_SCRIPT != P01_SCRIPT and BAD_HEIGHT_SCRIPT != P01_SCRIPT


class ScriptedTransport:
    """Controllable MockLLM transport: returns scripted assistant contents in order."""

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


def make_client(contents: list[str], *, api_key: str = "", mode: str = "local"):
    transport = ScriptedTransport(contents)
    cfg = LLMConfig(
        mode=mode,
        provider="mock",
        base_url="https://api.example.test/v1" if mode == "cloud" else "http://127.0.0.1:11434/v1",
        model="mock-1",
        api_key=api_key,
    )
    return LLMClient(cfg, transport=transport), transport


def ready_spec() -> dict:
    """Fully user-confirmed P01 spec (no clarification needed)."""
    return copy.deepcopy(P01_SPEC)


def clarify_spec() -> dict:
    """P01 spec with one unconfirmed critical ai_default parameter + blocking open question."""
    spec = copy.deepcopy(P01_SPEC)
    for p in spec["parameters"]:
        if p["name"] == "hole_inset":
            p["source"] = "ai_default"
            p["confirmed"] = False
            p["criticality"] = "critical"
    spec["open_questions"] = [
        {
            "id": "Q1",
            "target_kind": "parameter",
            "target_id": "hole_inset",
            "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
            "blocking": True,
            "status": "open",
        }
    ]
    return spec


def clarify_json(spec: dict | None = None, questions: list | None = None, need: bool = True) -> str:
    if questions is None:
        questions = [
            {
                "id": "Q1",
                "parameter": "hole_inset",
                "question": "四角通孔的孔中心距相邻两边多少？建议 10 mm",
                "suggested_value": 10,
                "unit": "mm",
            }
        ]
    return json.dumps({"need_clarification": need, "questions": questions, "spec": spec}, ensure_ascii=False)


def script_json(script: str, **extra) -> str:
    return json.dumps({"script": script, "explanation": "mock", **extra}, ensure_ascii=False)


def _new_project(tmp_path, contents, *, api_key="", mode="local", **orch_kw):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("M3 测试项目")["project_id"]
    client, transport = make_client(contents, api_key=api_key, mode=mode)
    orch = SingleAgentOrchestrator(client, store, **orch_kw)
    return orch, store, pid, transport


# ---------------------------------------------------------------------------
# 1. Clarification -> confirm -> first pass (0 repairs)
# ---------------------------------------------------------------------------
def test_clarify_limits_and_confirm_unlocks_first_pass(tmp_path, sandbox_config):
    assert MAX_REPAIR == 3 and MAX_LLM_CALLS == 8
    contents = [
        clarify_json(clarify_spec()),
        script_json(P01_SCRIPT),
    ]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "做一个 100×60×8 的安装板，四角 4 个 Ø6 通孔，圆角 R5")
    assert r.state == "CLARIFYING" and r.outcome == "clarifying"
    assert 1 <= len(r.questions) <= 3
    assert r.questions[0]["parameter"] == "hole_inset"
    assert r.questions[0]["suggested_value"] == 10
    assert r.llm_calls == 1 and len(transport.calls) == 1  # CodeGen NOT called before confirm
    assert [h["to"] for h in r.state_history] == ["CLARIFYING"]
    assert store.list_versions(pid) == []
    meta = store.load_project(pid)
    assert meta["state"] == "CLARIFYING"
    assert meta["agent"]["pending_questions"][0]["parameter"] == "hole_inset"

    # user confirms the critical ai_default parameter
    r2 = orch.confirm(pid, {"hole_inset": 10})
    assert r2.state == "PREVIEW_READY" and r2.outcome == "first_pass"
    assert r2.passed is True and r2.version == 1
    assert r2.repair_rounds == 0
    # per-request budget: confirm request only spent 1 LLM call (codegen); clarify was the previous request
    assert r2.llm_calls == 1 and len(transport.calls) == 2
    assert [h["to"] for h in r2.state_history] == [
        "SPEC_READY",
        "GENERATED",
        "EXECUTED",
        "CHECKED",
        "PREVIEW_READY",
    ]
    assert r2.repair_log == []
    # spec written back: user-confirmed, open question resolved
    hole_inset = next(p for p in r2.spec["parameters"] if p["name"] == "hole_inset")
    assert hole_inset["source"] == "user" and hole_inset["confirmed"] is True
    assert r2.spec["open_questions"][0]["status"] == "resolved"
    # all hard gates passed, C5-approx stays warning
    by_id = {c["id"]: c for c in r2.checks}
    assert by_id["C1"]["status"] == "pass" and by_id["C1"]["severity"] == "gate"
    assert by_id["C4"]["status"] == "pass"
    assert by_id["C5-approx"]["status"] == "warning" and by_id["C5-approx"]["approximate"] is True
    assert by_id["C5-approx"]["severity"] == "warning"

    # full version directory on disk
    vdir = store.version_dir(pid, 1)
    for fname in (
        "spec.json",
        "script.py",
        "part.step",
        "part.stl",
        "measure.json",
        "check.json",
        "repair_log.json",
        "version_meta.json",
    ):
        assert (vdir / fname).exists(), f"missing {fname}"
    assert (vdir / "part.step").read_text(encoding="utf-8", errors="ignore").startswith("ISO-10303-21;")
    repair_doc = json.loads((vdir / "repair_log.json").read_text(encoding="utf-8"))
    assert repair_doc["round"] == 0 and repair_doc["passed_after"] is True and repair_doc["rounds"] == []
    vmeta = json.loads((vdir / "version_meta.json").read_text(encoding="utf-8"))
    assert vmeta["outcome"] == "first_pass" and vmeta["status"] == "preview_ready"
    meta = store.load_project(pid)
    assert meta["state"] == "PREVIEW_READY"
    assert meta["current_version"] == 1 and meta["last_good_version"] == 1 and meta["versions"] == [1]


def test_clarify_questions_are_truncated_to_three(tmp_path, sandbox_config):
    many = [f"尺寸 {i} 取多少？" for i in range(1, 6)]
    contents = [clarify_json(None, questions=many, need=True)]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)
    r = orch.generate(pid, "帮我做个零件")
    assert r.state == "CLARIFYING"
    assert len(r.questions) == 3
    assert r.llm_calls == 1 and len(transport.calls) == 1


def test_confirm_without_pending_clarification_rejected(tmp_path, sandbox_config):
    orch, store, pid, _ = _new_project(tmp_path, [], sandbox_config=sandbox_config)
    with pytest.raises(AgentStateError) as ei:
        orch.confirm(pid, {"hole_inset": 10})
    assert ei.value.code == "NOTHING_TO_CONFIRM"


# ---------------------------------------------------------------------------
# 2. First attempt fails (syntax / dimension / hole diameter) -> repair passes
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "bad_script,expected_fail_id",
    [
        (BAD_SYNTAX_SCRIPT, "BUILD"),
        (BAD_HEIGHT_SCRIPT, "C2"),
        (BAD_HOLE_D_SCRIPT, "C4"),
    ],
    ids=["syntax_error", "dimension_out_of_tolerance", "hole_diameter_wrong"],
)
def test_first_attempt_wrong_then_repair_passes(tmp_path, sandbox_config, bad_script, expected_fail_id):
    contents = [
        clarify_json(ready_spec(), questions=[], need=False),
        script_json(bad_script, explanation="first attempt"),
        script_json(P01_SCRIPT, fix_summary="fixed"),
    ]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    r = orch.generate(pid, "100×60×8 安装板，4×Ø6 通孔，R5 圆角")
    assert r.state == "PREVIEW_READY"
    assert r.outcome == "post_repair"
    assert r.passed is True
    assert r.repair_rounds == 1
    assert r.llm_calls == 3  # clarify/spec + codegen + 1 repair
    assert len(transport.calls) == 3
    assert r.version == 2
    assert [v["version"] for v in r.versions] == [1, 2]
    assert r.versions[0]["passed"] is False and r.versions[1]["passed"] is True

    # repair_log record fields
    assert len(r.repair_log) == 1
    rec = r.repair_log[0]
    assert rec["round"] == 1
    assert rec["passed_after"] is True
    assert rec["failed"], "failed[] must list the failing hard-gate items"
    assert expected_fail_id in [f["id"] for f in rec["failed"]]
    assert rec["failure_reason"]
    assert rec["error_code"]
    assert isinstance(rec["traceback_excerpt"], str)
    assert rec["script_sha256_before"] != rec["script_sha256_after"]
    if expected_fail_id == "BUILD":
        # static-check syntax error: no geometry was produced, only build info is recorded
        assert rec["measurement_before"] is None
        assert rec["error_code"] == "SYNTAX_ERROR"
    else:
        assert rec["measurement_before"] is not None  # geometry was produced (even if wrong)
    assert rec["measurement_after"] is not None
    if expected_fail_id == "C4":
        before_d = sorted(round(h["diameter"], 2) for h in rec["measurement_before"]["holes"])
        after_d = sorted(round(h["diameter"], 2) for h in rec["measurement_after"]["holes"])
        assert before_d == [12.0, 12.0, 12.0, 12.0]
        assert after_d == [6.0, 6.0, 6.0, 6.0]
    if expected_fail_id == "C2":
        assert abs(rec["measurement_before"]["bbox_size"][2] - 16.0) <= 0.01
        assert abs(rec["measurement_after"]["bbox_size"][2] - 8.0) <= 0.01

    # repair_log.json persisted on the repaired version (v2), failed attempt kept as v1
    doc = json.loads((store.version_dir(pid, 2) / "repair_log.json").read_text(encoding="utf-8"))
    assert doc["round"] == 1 and doc["passed_after"] is True
    assert doc["failed"] == rec["failed"]
    assert doc["script_sha256_before"] == rec["script_sha256_before"]
    assert len(doc["rounds"]) == 1
    v1_meta = json.loads((store.version_dir(pid, 1) / "version_meta.json").read_text(encoding="utf-8"))
    assert v1_meta["status"] == "failed" and v1_meta["passed"] is False
    meta = store.load_project(pid)
    assert meta["state"] == "PREVIEW_READY"
    assert meta["current_version"] == 2 and meta["last_good_version"] == 2
    assert meta["latest_version"] == 2
    # failed version v1 stayed persisted, current_version points at the repaired v2
    assert store.version_exists(pid, 1)

    # the Repair LLM prompt only carried failed[] + traceback excerpt
    repair_user = transport.calls[2]["payload"]["messages"][1]["content"]
    assert "失败项与 traceback 摘要" in repair_user
    assert expected_fail_id in repair_user
    assert "fixed" not in repair_user  # not yet, that's the reply

    # state machine walked REPAIRING -> GENERATED -> ... -> PREVIEW_READY
    states = [h["to"] for h in r.state_history]
    assert states == [
        "CLARIFYING",
        "SPEC_READY",
        "GENERATED",
        "EXECUTED",
        "CHECKED",
        "REPAIRING",
        "GENERATED",
        "EXECUTED",
        "CHECKED",
        "PREVIEW_READY",
    ]


# ---------------------------------------------------------------------------
# 3. 4 consecutive failures (first + 3 repairs) -> NEEDS_HUMAN, last good kept
# ---------------------------------------------------------------------------
def test_four_failures_stop_at_needs_human_and_keep_last_good_version(tmp_path, sandbox_config):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("M3 失败路径")["project_id"]

    # seed a good version first (v1, first_pass)
    client1, transport1 = make_client([clarify_json(ready_spec(), [], False), script_json(P01_SCRIPT)])
    orch1 = SingleAgentOrchestrator(client1, store, sandbox_config=sandbox_config)
    good = orch1.generate(pid, "100×60×8 安装板")
    assert good.state == "PREVIEW_READY" and good.version == 1 and good.passed is True

    # now a second request where all 4 attempts fail (fast static-check syntax errors)
    contents = [
        clarify_json(ready_spec(), [], False),
        script_json(BAD_SYNTAX_SCRIPT + "\n# attempt 0"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# attempt 1"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# attempt 2"),
        script_json(BAD_SYNTAX_SCRIPT + "\n# attempt 3"),
    ]
    client2, transport2 = make_client(contents)
    orch2 = SingleAgentOrchestrator(client2, store, sandbox_config=sandbox_config)
    r = orch2.generate(pid, "再来一次")

    assert r.state == "NEEDS_HUMAN" and r.outcome == "needs_human"
    assert r.passed is False
    assert r.repair_rounds == 3
    assert r.llm_calls == 5  # clarify/spec + codegen + exactly 3 repairs, no silent retries
    assert len(transport2.calls) == 5
    assert [v["version"] for v in r.versions] == [2, 3, 4, 5]
    assert all(v["passed"] is False for v in r.versions)
    assert len(r.repair_log) == 3
    assert [rec["round"] for rec in r.repair_log] == [1, 2, 3]
    assert all(rec["passed_after"] is False for rec in r.repair_log)
    assert all(rec["failed"] and rec["error_code"] == "SYNTAX_ERROR" for rec in r.repair_log)
    # every round recorded sha256 before/after
    assert all(len(rec["script_sha256_before"]) == 64 and len(rec["script_sha256_after"]) == 64 for rec in r.repair_log)
    assert r.repair_log[0]["script_sha256_before"] != r.repair_log[0]["script_sha256_after"]

    # final version carries the full 3-round history
    doc = json.loads((store.version_dir(pid, 5) / "repair_log.json").read_text(encoding="utf-8"))
    assert len(doc["rounds"]) == 3
    assert doc["round"] == 3 and doc["passed_after"] is False

    # state machine stopped exactly at NEEDS_HUMAN after 3 repair rounds
    states = [h["to"] for h in r.state_history]
    assert states[-1] == "NEEDS_HUMAN"
    assert states.count("REPAIRING") == 3
    assert states.count("GENERATED") == 4

    # last usable version is preserved and still current
    meta = store.load_project(pid)
    assert meta["state"] == "NEEDS_HUMAN"
    assert meta["current_version"] == 1 and meta["last_good_version"] == 1
    assert meta["latest_version"] == 5
    assert (store.version_dir(pid, 1) / "part.step").exists()
    view = store.version_view(pid, 1)
    assert view["meta"]["passed"] is True and view["meta"]["outcome"] == "first_pass"
    assert any(c["id"] == "C4" and c["status"] == "pass" for c in view["checks"])


# ---------------------------------------------------------------------------
# 4. MAX_LLM_CALLS=8 budget guard -> LLM_BUDGET_EXCEEDED
# ---------------------------------------------------------------------------
def test_llm_budget_exceeded_at_max_llm_calls(tmp_path, sandbox_config):
    # 1 clarify + 2 codegen (1 malformed) + 2 repair1 (1 malformed) + 2 repair2 (1 malformed)
    # + 1 malformed repair3 = 8 calls; the retry would be call 9 -> LLM_BUDGET_EXCEEDED
    contents = [
        clarify_json(ready_spec(), [], False),  # call 1
        "this is not json at all",  # call 2 (codegen attempt 1 -> contract error, counted)
        script_json(BAD_SYNTAX_SCRIPT),  # call 3
        "```json\n{oops}\n```",  # call 4 (repair 1 attempt 1)
        script_json(BAD_SYNTAX_SCRIPT),  # call 5
        "{broken",  # call 6 (repair 2 attempt 1)
        script_json(BAD_SYNTAX_SCRIPT),  # call 7
        "{still broken",  # call 8 (repair 3 attempt 1) -> next retry would be call 9
    ]
    orch, store, pid, transport = _new_project(tmp_path, contents, sandbox_config=sandbox_config)

    with pytest.raises(LLMBudgetExceeded) as ei:
        orch.generate(pid, "做一个安装板")
    assert ei.value.code == "LLM_BUDGET_EXCEEDED"
    assert orch.llm_calls == 8
    assert len(transport.calls) == 8
    assert min(r["json_repair_attempts"] for r in orch.contract_records if not r.get("parse_ok")) >= 0
    meta = store.load_project(pid)
    assert meta["agent"]["last_error"]["code"] == "LLM_BUDGET_EXCEEDED"


# ---------------------------------------------------------------------------
# 5. JSON repair fallback is counted + API key is redacted everywhere
# ---------------------------------------------------------------------------
def test_json_repair_counted_and_key_never_leaks(tmp_path, sandbox_config, caplog):
    fenced = "```json\n" + json.dumps({"need_clarification": False, "questions": [], "spec": ready_spec()}) + "\n```"
    contents = [fenced, script_json(P01_SCRIPT)]
    orch, store, pid, transport = _new_project(
        tmp_path, contents, api_key=SECRET, mode="cloud", sandbox_config=sandbox_config
    )
    with caplog.at_level(logging.INFO, logger="ais.llm"):
        r = orch.generate(pid, "100×60×8 安装板")

    assert r.state == "PREVIEW_READY" and r.outcome == "first_pass"
    assert r.json_repair_attempts == 1
    clarify_rec = next(rec for rec in r.contract_records if rec["step"] == "clarify_spec")
    assert clarify_rec["json_repair_attempts"] == 1
    assert clarify_rec["parse_ok"] is True
    assert clarify_rec["repairs_applied"] == ["strip_code_fence"]
    codegen_rec = next(rec for rec in r.contract_records if rec["step"] == "codegen")
    assert codegen_rec["json_repair_attempts"] == 0

    # the key reached the transport header (the only place it may appear) …
    assert transport.calls[0]["headers"]["Authorization"] == f"Bearer {SECRET}"
    # … but never the result, contract records, logs or disk files
    assert SECRET not in json.dumps(r.to_dict(), ensure_ascii=False)
    assert SECRET not in caplog.text
    assert "Bearer " + SECRET not in caplog.text
    assert "Authorization" in caplog.text  # header name logged, value hashed
    assert "json_repair_attempts=1" in caplog.text
    for f in store.project_dir(pid).rglob("*"):
        if f.is_file():
            assert SECRET not in f.read_text(encoding="utf-8", errors="ignore"), f"secret leaked into {f}"


# ---------------------------------------------------------------------------
# 6. Prompt templates + traceback/secret scrubbing
# ---------------------------------------------------------------------------
def test_prompt_templates_contract():
    assert PROMPT_VERSION
    hashes = prompt_hashes()
    assert set(hashes) == {
        "CLARIFY_AND_SPEC_PROMPT",
        "GENERATE_SCRIPT_PROMPT",
        "REPAIR_PROMPT",
        "BUILD123D_CHEATSHEET",
    }
    assert all(len(h) == 64 for h in hashes.values())
    assert prompt_hashes() == hashes

    # Clarify/Spec prompt forces source/criticality distinction + ≤3 questions
    for token in ("ai_default", "criticality", "critical", "secondary", "open_questions", "need_clarification", "最多 3 个"):
        assert token in CLARIFY_AND_SPEC_PROMPT
    # CodeGen prompt pins build123d 0.15.0 + PARAMS/build(params) + forbidden APIs
    for token in ("build123d 0.15.0", "PARAMS", "def build(params)", "export_step", "is_closed", "open", "os"):
        assert token in GENERATE_SCRIPT_PROMPT
    assert "失败项" in REPAIR_PROMPT and "traceback" in REPAIR_PROMPT


def test_traceback_excerpt_max_20_lines_and_secrets_scrubbed():
    raw = "\n".join([f'File "/workspace/secret-host/path/x.py", line {i}, in build' for i in range(1, 101)])
    raw += f"\nAuthorization: Bearer {SECRET}\napi_key={SECRET}\n"
    tb = traceback_excerpt(raw, max_lines=20)
    assert len(tb.splitlines()) <= 20
    assert SECRET not in tb
    assert "[REDACTED]" in tb


def test_repair_messages_only_pass_gate_failures_and_trimmed_traceback():
    failed = [
        {"id": "C4", "title": "孔位与孔径实测", "status": "fail", "severity": "gate", "expected": "Ø6", "actual": "Ø12", "secret_host": "nope"},
        {"id": "C5-approx", "title": "近似壁厚", "status": "warning", "severity": "warning", "message": "warning only"},
    ]
    tb = "\n".join(f"trace line {i}" for i in range(60))
    msgs = build_repair_messages(ready_spec(), P01_SCRIPT, failed, traceback_excerpt_text=tb, round_no=2, max_rounds=3)
    assert len(msgs) == 2 and msgs[0]["content"] == REPAIR_PROMPT
    user = msgs[1]["content"]
    assert "C4" in user
    assert "C5-approx" not in user  # warnings are never sent to Repair
    assert "secret_host" not in user and "nope" not in user
    assert "trace line 0" not in user and "trace line 40" in user
    payload = json.loads(user.split("【失败项与 traceback 摘要（只含这些）】")[1])
    assert payload["round"] == 2 and payload["max_rounds"] == 3
    assert len(payload["traceback_excerpt"].splitlines()) <= 20
    assert payload["failed"][0]["id"] == "C4"


# ---------------------------------------------------------------------------
# 7. 0-LLM param edit guards on the orchestrator
# ---------------------------------------------------------------------------
def test_edit_params_requires_a_preview_version(tmp_path, sandbox_config):
    store = ProjectStore(tmp_path / "data")
    pid = store.create_project("无版本")["project_id"]
    orch = SingleAgentOrchestrator(None, store, sandbox_config=sandbox_config)
    with pytest.raises(AgentStateError) as ei:
        orch.edit_params(pid, {"hole_d": 8})
    assert ei.value.code == "NO_USABLE_VERSION"
