"""F1.3 + F3.1 regression tests.

F1.3 — ``eval/run_benchmark.py`` part records carry a compact, whitelisted
``contract_records`` list (``step`` / ``parse_ok`` / ``attempt`` /
``transport_attempts`` + optional ``finish_reason`` / ``has_tool_calls``) and
never raw model output, prompts, scripts or secrets.

F3.1 — ``ais/llm/prompts.build_repair_messages()`` appends one generic,
deterministic C4 per-feature hole-aggregation hint when a feature misses >= 2
holes; single-hole misses and non-C4 failures add nothing; no part number or
dimension is hard-coded. The m3-v2 prompt lock must stay byte-identical.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import eval.run_benchmark as rb  # noqa: E402
from ais.llm import prompts as prompts_mod  # noqa: E402
from ais.llm.client import LLMConfig  # noqa: E402
from ais.llm.prompt_lock import DEFAULT_LOCK_PATH, verify_prompt_lock  # noqa: E402

LOCK_SHA256 = "8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b"
AUDIT_SCRIPT = ROOT / "scripts" / "audit_m3_v2_prompts.py"
SECRET = "sk-benchmark-secret-1234567890abcdef"


# ---------------------------------------------------------------------------
# F1.3 — compact contract_records in run_llm_suite part records
# ---------------------------------------------------------------------------
def _fake_settings():
    llm = LLMConfig(
        mode="cloud",
        provider="openai-compatible",
        base_url="https://example.invalid/v1",
        model="fake-model",
        api_key=SECRET,
        temperature=0.0,
    )
    return SimpleNamespace(
        llm=llm,
        sandbox=None,
        max_llm_calls=8,
        max_clarify_questions=3,
    )


def _fake_result(**overrides):
    base = dict(
        state="PREVIEW_READY",
        passed=True,
        outcome="first_pass",
        repair_rounds=0,
        llm_calls=2,
        json_repair_attempts=0,
        contract_repair_attempts=0,
        questions=[],
        checks=[{"id": "C1", "status": "pass", "severity": "gate"}],
        validation_errors=[],
        repair_log=[],
        error_code=None,
        error_message=None,
        contract_records=[],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


class _FakeStore:
    def __init__(self, root):
        self.root = Path(root)
        self.created: list[str] = []

    def create_project(self, title=None, project_id=None):
        self.created.append(project_id)
        return {"project_id": project_id, "title": title}


class _FakeOrch:
    """Scripted stand-in for SingleAgentOrchestrator (no LLM, no sandbox)."""

    behaviour = None  # set per test: callable(orch, kind) -> result | raises

    def __init__(self, client, store, **kwargs):
        self.client = client
        self.store = store
        self.kwargs = kwargs
        self.contract_records: list[dict] = []
        self.llm_calls = 0

    def generate(self, part_id, prompt):
        return type(self).behaviour(self, "generate")

    def confirm(self, part_id, answers):
        return type(self).behaviour(self, "confirm")


def _patch_runner(monkeypatch, behaviour):
    import ais.llm.client as client_mod
    import ais.pipeline.agent as agent_mod
    import ais.storage.project_store as store_mod

    class BoundOrch(_FakeOrch):
        pass

    BoundOrch.behaviour = staticmethod(behaviour)
    monkeypatch.setattr(client_mod, "LLMClient", lambda cfg: SimpleNamespace(config=cfg))
    monkeypatch.setattr(agent_mod, "SingleAgentOrchestrator", BoundOrch)
    monkeypatch.setattr(store_mod, "ProjectStore", _FakeStore)


def _one_part_suite():
    return {"T01": {"prompt": "做一块测试板", "spec": {"parameters": []}, "script_path": "x"}}


def test_run_llm_suite_compact_contract_records_keep_only_whitelist(tmp_path, monkeypatch):
    raw_prompt = "RAW_PROMPT_TEXT_" + "x" * 500
    raw_response = "def build(params):\n    return SECRET_SCRIPT_BODY\n" + "y" * 500

    def behaviour(orch, kind):
        recs = [
            # legacy record without finish_reason / has_tool_calls
            {
                "step": "clarify_spec",
                "attempt": 1,
                "parse_ok": True,
                "transport_attempts": 2,
                "json_repair_attempts": 0,
                "repairs_applied": [],
                "redacted_headers": {"Authorization": f"Bearer {SECRET}"},
                "raw_prompt": raw_prompt,
                "raw_response": raw_response,
            },
            # new record carrying finish_reason + has_tool_calls plus raw junk
            {
                "step": "codegen",
                "attempt": 1,
                "parse_ok": True,
                "transport_attempts": 1,
                "finish_reason": "tool_calls",
                "has_tool_calls": True,
                "json_repair_attempts": 0,
                "redacted_headers": {"Authorization": f"Bearer {SECRET}"},
                "raw_prompt": raw_prompt,
                "raw_response": raw_response,
                "script": raw_response,
            },
        ]
        orch.contract_records = recs
        orch.llm_calls = 2
        return _fake_result(llm_calls=2, contract_records=recs)

    _patch_runner(monkeypatch, behaviour)
    report = rb.run_llm_suite(_one_part_suite(), settings=_fake_settings(), work_dir=tmp_path)

    assert report["total"] == 1 and report["first_pass"] == 1
    assert report["first_pass_raw"] == "1/1"
    rec = report["records"][0]
    compact = rec["contract_records"]
    assert compact == [
        {"step": "clarify_spec", "parse_ok": True, "attempt": 1, "transport_attempts": 2},
        {
            "step": "codegen",
            "parse_ok": True,
            "attempt": 1,
            "transport_attempts": 1,
            "finish_reason": "tool_calls",
            "has_tool_calls": True,
        },
    ]
    # only the whitelisted keys survive
    for item in compact:
        assert set(item) <= {
            "step",
            "parse_ok",
            "attempt",
            "transport_attempts",
            "finish_reason",
            "has_tool_calls",
        }
    blob = json.dumps(report, ensure_ascii=False)
    assert raw_prompt not in blob and raw_response not in blob
    assert SECRET not in blob and "Authorization" not in blob
    assert "json_repair_attempts" not in json.dumps(compact)
    assert "redacted_headers" not in json.dumps(compact)


def test_run_llm_suite_contract_records_survive_in_flight_exception(tmp_path, monkeypatch):
    in_flight = [
        {
            "step": "clarify_spec",
            "attempt": 2,
            "parse_ok": False,
            "transport_attempts": 3,
            "finish_reason": "length",
            "has_tool_calls": False,
            "json_repair_attempts": 1,
            "contract_repair_attempts": 0,
            "raw_response": "TEXT_SHOULD_NOT_LEAK " + SECRET,
        }
    ]

    def behaviour(orch, kind):
        orch.contract_records = in_flight
        orch.llm_calls = 3
        raise RuntimeError("boom")

    _patch_runner(monkeypatch, behaviour)
    report = rb.run_llm_suite(_one_part_suite(), settings=_fake_settings(), work_dir=tmp_path)

    rec = report["records"][0]
    assert rec["passed"] is False
    assert rec["error_code"] == "RuntimeError"
    assert rec["llm_calls"] == 3
    assert rec["contract_records"] == [
        {
            "step": "clarify_spec",
            "parse_ok": False,
            "attempt": 2,
            "transport_attempts": 3,
            "finish_reason": "length",
            "has_tool_calls": False,
        }
    ]
    assert "TEXT_SHOULD_NOT_LEAK" not in json.dumps(report, ensure_ascii=False)
    assert SECRET not in json.dumps(rec["contract_records"], ensure_ascii=False)
    assert SECRET not in json.dumps(report, ensure_ascii=False)


# ---------------------------------------------------------------------------
# F3.1 — C4 per-feature hole-aggregation hint in build_repair_messages
# ---------------------------------------------------------------------------
def _c4_failed(missing_by_feature: dict[str, list[int]], totals_by_feature: dict[str, int] | None = None,
               *, extra_message: str = "") -> dict:
    """Build a realistic C4 gate-failure item as produced by check_c4/_failed_items."""
    totals_by_feature = totals_by_feature or {}
    labels: list[str] = []
    mismatches: list[str] = []
    for fid, idxs in missing_by_feature.items():
        total = max(totals_by_feature.get(fid, len(idxs)), len(idxs))
        for i in range(1, total + 1):
            labels.append(f"{fid}:hole{i}")
        for i in idxs:
            mismatches.append(
                f"missing/mismatched hole {fid}:hole{i}: expected Ø6 z-axis at (10.000,10.000) [corner frame]"
            )
    if extra_message:
        mismatches.append(extra_message)
    return {
        "id": "C4",
        "title": "孔位与孔径实测 (合并半圆面; ≤0.01 mm)",
        "status": "fail",
        "severity": "gate",
        "expected": {"count": len(labels), "holes": [{"label": lb, "diameter": 6, "axis": "z", "u": 10.0, "v": 10.0} for lb in labels]},
        "actual": {"count": 0, "holes": []},
        "tolerance": 0.01,
        "message": "; ".join(mismatches),
    }


def _repair_user_content(failed: list[dict]) -> str:
    msgs = prompts_mod.build_repair_messages(
        {"schema_version": "1.0", "parameters": [], "features": [], "constraints": []},
        "from build123d import *\nPARAMS = {}\ndef build(params):\n    return None\n",
        failed,
        round_no=1,
        max_rounds=3,
    )
    assert len(msgs) == 2
    assert msgs[0]["content"] == prompts_mod.REPAIR_PROMPT
    return msgs[1]["content"]


def test_c4_same_feature_multi_hole_miss_appends_aggregated_hint():
    # F3: 4/4 holes missing; F4: 2 of 4 missing; F2: single-hole miss (noise gate)
    failed = [
        _c4_failed({"F3": [1, 2, 3, 4], "F4": [1, 3], "F2": [1]}, {"F3": 4, "F4": 4, "F2": 1})
    ]
    user = _repair_user_content(failed)
    hint = prompts_mod.c4_feature_hole_hint(failed)
    assert hint == (
        "C4 特征聚合提示：特征 F3 有 4/4 个孔缺失；特征 F4 有 2/4 个孔缺失；"
        "请确认减法布尔特征在最终实体上真实切通，避免草图拉伸未生效。"
    )
    assert user.endswith("\n\n" + hint)
    # the failed[] payload is still intact before the appended hint line
    payload_part = user.split("【失败项与 traceback 摘要（只含这些）】")[1].split("\n\nC4 特征聚合提示：")[0]
    payload = json.loads(payload_part)
    assert payload["failed"][0]["id"] == "C4"
    # single-hole feature F2 is never mentioned by the hint
    assert "特征 F2" not in hint.split("请确认")[0]
    # deterministic across calls
    assert _repair_user_content(failed) == user
    assert prompts_mod.c4_feature_hole_hint(failed) == hint


def test_c4_multi_feature_order_and_unknown_total_are_deterministic():
    failed = [_c4_failed({"F10": [1, 2], "F3": [1, 2]})]
    # expected totals are known here (2 each) → shown as 2/2
    hint = prompts_mod.c4_feature_hole_hint(failed)
    assert hint.startswith("C4 特征聚合提示：特征 F3 有 2/2 个孔缺失；特征 F10 有 2/2 个孔缺失；")

    # when expected.holes is unavailable, no fabricated denominator is printed
    msg = "; ".join(f"missing/mismatched hole F7:hole{i}: expected Ø5 z-axis at (1,1)" for i in (1, 2, 3))
    no_expected = [{"id": "C4", "status": "fail", "severity": "gate", "message": msg}]
    hint2 = prompts_mod.c4_feature_hole_hint(no_expected)
    assert hint2.startswith("C4 特征聚合提示：特征 F7 有 3 个孔缺失；")
    assert "3/3" not in hint2


def test_single_hole_or_non_c4_failures_add_no_hint():
    cases = [
        [],
        # single-hole miss only
        [_c4_failed({"F3": [1]}, {"F3": 4})],
        # C4 message mentions only counterbore mismatch (hole not missing/misplaced)
        [
            {
                "id": "C4",
                "status": "fail",
                "severity": "gate",
                "expected": {"count": 4, "holes": [{"label": f"F3:hole{i}"} for i in range(1, 5)]},
                "message": "; ".join(f"F3:hole{i}: expected counterbore Ø12 depth 3 but none detected" for i in range(1, 5)),
            }
        ],
        # C4 message mentions only unexpected extra holes
        [{"id": "C4", "status": "fail", "severity": "gate", "message": "; ".join(["unexpected extra hole Ø6 z-axis at [0,0,0]"] * 4)}],
        # C4 is a warning, not a gate failure
        [dict(_c4_failed({"F3": [1, 2, 3, 4]}, {"F3": 4}), severity="warning")],
        # C4 already passing
        [dict(_c4_failed({"F3": [1, 2, 3, 4]}, {"F3": 4}), status="pass")],
        # other gate failures (C2/C3/C5) never trigger the C4 hint
        [
            {"id": "C2", "status": "fail", "severity": "gate", "message": "missing/mismatched hole F3:hole1: x"},
            {"id": "C3", "status": "fail", "severity": "gate", "message": "F3.diameter: measured 12 vs nominal 6"},
            {"id": "C5", "status": "fail", "severity": "gate", "message": "wall thin"},
        ],
        # legacy C4 failure with no message/expected at all
        [{"id": "C4", "title": "孔位与孔径实测", "status": "fail", "severity": "gate", "expected": "Ø6", "actual": "Ø12"}],
    ]
    for failed in cases:
        assert prompts_mod.c4_feature_hole_hint(failed) == ""
        user = _repair_user_content(failed)
        assert "C4 特征聚合提示" not in user
        # existing payload format is unchanged when no hint is emitted
        if failed:
            payload = json.loads(user.split("【失败项与 traceback 摘要（只含这些）】")[1])
            assert isinstance(payload, dict) and "failed" in payload

    # warning-severity C4 is also never sent to repair at all (gate filter unchanged)
    warn = [dict(_c4_failed({"F3": [1, 2, 3, 4]}, {"F3": 4}), severity="warning")]
    assert "C4 特征聚合提示" not in _repair_user_content(warn)


def test_hint_contains_no_hardcoded_part_number_or_dimension():
    failed = [_c4_failed({"F3": [1, 2, 3, 4], "F12": [1, 2]}, {"F3": 4, "F12": 2})]
    hint = prompts_mod.c4_feature_hole_hint(failed)
    assert not re.search(r"\bP(0[1-9]|10)\b", hint)
    assert not re.search(r"Ø|\bmm\b|\bdeg\b", hint)
    # feature IDs in the hint come only from the failure data
    for fid in re.findall(r"特征 (F\d+)", hint):
        assert fid in ("F3", "F12")
    src = Path(prompts_mod.__file__).read_text(encoding="utf-8")
    fn_src = src.split("def c4_feature_hole_hint", 1)[1].split("\ndef build_clarify_messages", 1)[0]
    assert not re.search(r"\bP(0[1-9]|10)\b", fn_src)
    assert not re.search(r"Ø|\bmm\b", fn_src)


# ---------------------------------------------------------------------------
# Prompt lock integrity (m3-v2 constants untouched)
# ---------------------------------------------------------------------------
def test_prompt_lock_still_passes_with_identical_sha256():
    res = verify_prompt_lock(DEFAULT_LOCK_PATH)
    assert res["ok"] is True, res["mismatches"]
    assert res["mismatches"] == []
    assert res["lock_sha256"] == LOCK_SHA256
    assert res["prompt_version"] == "m3-v2"
    assert "REPAIR_PROMPT" in res["checked"] and "BUILD123D_CHEATSHEET" in res["checked"]

    proc = subprocess.run(
        [sys.executable, str(AUDIT_SCRIPT), "--verify-lock"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    doc = json.loads(proc.stdout)
    assert doc["ok"] is True
    assert doc["verify_lock"]["ok"] is True
    assert doc["verify_lock"]["mismatches"] == []
    assert doc["verify_lock"]["lock_sha256"] == LOCK_SHA256
