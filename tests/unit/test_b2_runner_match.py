"""Wave 1 track 3 / Scheme B2: normalized-token unique matching + audit trail.

Guardrails (Pachat #292):
  * exact parameter-name match is unchanged and never counted as a B2 hit;
  * B2 only accepts a reference parameter that (1) shares >= 2 normalized
    tokens (lowercase, ``_`` and camelCase split) with the asked parameter,
    (2) has a value strictly equal to ``question.suggested_value``, and
    (3) is the ONLY such candidate across the whole reference parameter set;
  * every B2 hit is audit-traced as {original_parameter, matched_parameter,
    shared_tokens, overlap_count, value} in the per-part record and in the
    suite summary (``b2_fuzzy_answer_hits`` / ``b2_fuzzy_answer_matches``);
  * C1-C5 gates and tolerances are untouched.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import eval.run_benchmark as rb  # noqa: E402
from ais.llm.client import LLMConfig  # noqa: E402

B2_RECORD_KEYS = {
    "original_parameter",
    "matched_parameter",
    "shared_tokens",
    "overlap_count",
    "value",
}


# ---------------------------------------------------------------------------
# Tokenizer / strict value equality
# ---------------------------------------------------------------------------
def test_tokenizer_splits_underscore_and_camel_case():
    assert rb._param_name_tokens("upper_hole_z") == ["upper", "hole", "z"]
    assert rb._param_name_tokens("upperHoleZ") == ["upper", "hole", "z"]
    assert rb._param_name_tokens("HTTPPort") == ["http", "port"]
    assert rb._param_name_tokens("upright-hole-z") == ["upright", "hole", "z"]
    # duplicate tokens collapse into one shared token
    assert rb._param_name_tokens("hole_hole_z") == ["hole", "z"]
    assert rb._param_name_tokens("") == []
    assert rb._param_name_tokens(None) == []


def test_strict_value_equality():
    assert rb._values_strictly_equal(35, 35) is True
    assert rb._values_strictly_equal(35, 35.0) is True
    assert rb._values_strictly_equal(35.0, 35.0000000001) is True  # tiny float tol
    assert rb._values_strictly_equal(35, 35.2) is False
    assert rb._values_strictly_equal(35, 36) is False
    assert rb._values_strictly_equal(True, 1) is False  # bool is not a number here
    assert rb._values_strictly_equal(None, None) is False
    assert rb._values_strictly_equal("35", 35) is False
    assert rb._values_strictly_equal("35", "35") is True


# ---------------------------------------------------------------------------
# _answers_for_questions — B2 matching & audit trail
# ---------------------------------------------------------------------------
def test_exact_match_wins_and_is_not_a_b2_hit():
    ref_spec = {"parameters": [{"name": "hole_d", "value": 6}]}
    questions = [{"id": "Q1", "parameter": "hole_d", "suggested_value": 6}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {"Q1": 6}
    assert matches == []


def test_renamed_parameter_unique_match_is_hit_and_audited():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": "upright_hole_z", "suggested_value": 35}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {"Q1": 35}
    assert matches == [
        {
            "original_parameter": "upright_hole_z",
            "matched_parameter": "upper_hole_z",
            "shared_tokens": ["hole", "z"],
            "overlap_count": 2,
            "value": 35,
        }
    ]
    assert set(matches[0]) == B2_RECORD_KEYS


def test_camel_case_renamed_parameter_is_hit():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": "uprightHoleZ", "suggested_value": 35.0}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {"Q1": 35}
    assert len(matches) == 1
    assert matches[0]["shared_tokens"] == ["hole", "z"]
    assert matches[0]["overlap_count"] == 2


def test_value_mismatch_is_not_answered():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": "upright_hole_z", "suggested_value": 30}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {}
    assert matches == []


def test_fewer_than_two_shared_tokens_is_not_answered():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [
        {"id": "Q1", "parameter": "upright_hole_x", "suggested_value": 35},  # shares {hole} only
        {"id": "Q2", "parameter": "top_z", "suggested_value": 35},  # shares {z} only
    ]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {}
    assert matches == []


def test_multiple_candidates_is_ambiguous_and_not_answered():
    ref_spec = {
        "parameters": [
            {"name": "upper_hole_z", "value": 35},
            {"name": "lower_hole_z", "value": 35},
        ]
    }
    questions = [{"id": "Q1", "parameter": "mid_hole_z", "suggested_value": 35}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {}
    assert matches == []


def test_value_equality_disambiguates_token_overlap():
    ref_spec = {
        "parameters": [
            {"name": "upper_hole_z", "value": 35},
            {"name": "upper_hole_d", "value": 10},
        ]
    }
    questions = [{"id": "Q1", "parameter": "upright_hole_z", "suggested_value": 35}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {"Q1": 35}
    assert len(matches) == 1
    assert matches[0]["matched_parameter"] == "upper_hole_z"


def test_no_suggested_value_never_answers_via_b2():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": "upright_hole_z"}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {}
    assert matches == []


def test_parameter_less_numeric_fallback_is_not_a_b2_hit():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": None, "suggested_value": 3}]
    matches: list[dict] = []
    answers = rb._answers_for_questions(questions, ref_spec, b2_matches=matches)
    assert answers == {"Q1": 3}
    assert matches == []


def test_b2_matches_without_sink_still_answers():
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    questions = [{"id": "Q1", "parameter": "upright_hole_z", "suggested_value": 35}]
    # legacy call signature (no b2_matches) keeps working
    assert rb._answers_for_questions(questions, ref_spec) == {"Q1": 35}


# ---------------------------------------------------------------------------
# run_llm_suite — per-part record + suite summary audit fields
# ---------------------------------------------------------------------------
class _FakeStore:
    def __init__(self, root):
        self.root = Path(root)

    def create_project(self, title=None, project_id=None):
        return {"project_id": project_id, "title": title}


class _FakeOrch:
    behaviour = None

    def __init__(self, client, store, **kwargs):
        self.contract_records: list[dict] = []
        self.llm_calls = 0

    def generate(self, part_id, prompt):
        return type(self).behaviour(self, "generate")

    def confirm(self, part_id, answers):
        return type(self).behaviour(self, "confirm", answers)


def _fake_result(**overrides):
    base = dict(
        state="PREVIEW_READY",
        passed=True,
        outcome="first_pass",
        repair_rounds=0,
        llm_calls=1,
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


def test_run_llm_suite_reports_b2_hits_in_record_and_summary(tmp_path, monkeypatch):
    import ais.llm.client as client_mod
    import ais.pipeline.agent as agent_mod
    import ais.storage.project_store as store_mod

    seen_answers: list[dict] = []

    def behaviour(orch, kind, answers=None):
        if kind == "generate":
            return _fake_result(
                state="CLARIFYING",
                llm_calls=1,
                questions=[
                    {"id": "Q1", "parameter": "upright_hole_z", "question": "?", "suggested_value": 35},
                    {"id": "Q2", "parameter": "upper_hole_d", "question": "?", "suggested_value": 99},
                ],
            )
        seen_answers.append(dict(answers or {}))
        return _fake_result(state="PREVIEW_READY", passed=True, outcome="first_pass", repair_rounds=0, llm_calls=1)

    class BoundOrch(_FakeOrch):
        pass

    BoundOrch.behaviour = staticmethod(behaviour)
    monkeypatch.setattr(client_mod, "LLMClient", lambda cfg: SimpleNamespace(config=cfg))
    monkeypatch.setattr(agent_mod, "SingleAgentOrchestrator", BoundOrch)
    monkeypatch.setattr(store_mod, "ProjectStore", _FakeStore)

    settings = SimpleNamespace(
        llm=LLMConfig(mode="local", provider="openai-compatible", base_url="http://127.0.0.1:1/v1", model="m", temperature=0.0),
        sandbox=None,
        max_llm_calls=8,
        max_clarify_questions=3,
    )
    ref_spec = {"parameters": [{"name": "upper_hole_z", "value": 35}]}
    suite = {"T01": {"prompt": "做一块测试板", "spec": ref_spec, "script_path": "x"}}
    report = rb.run_llm_suite(suite, settings=settings, work_dir=tmp_path)

    # Q1 answered via B2 (renamed, same value); Q2 unanswered (value mismatch)
    assert seen_answers == [{"Q1": 35}]
    rec = report["records"][0]
    expected_match = {
        "original_parameter": "upright_hole_z",
        "matched_parameter": "upper_hole_z",
        "shared_tokens": ["hole", "z"],
        "overlap_count": 2,
        "value": 35,
    }
    assert rec["b2_fuzzy_answer_hits"] == 1
    assert rec["b2_fuzzy_answer_matches"] == [expected_match]
    assert set(rec["b2_fuzzy_answer_matches"][0]) == B2_RECORD_KEYS

    assert report["b2_fuzzy_answer_hits"] == 1
    assert len(report["b2_fuzzy_answer_matches"]) == 1
    summary_match = report["b2_fuzzy_answer_matches"][0]
    assert summary_match["part"] == "T01"
    assert {k: summary_match[k] for k in B2_RECORD_KEYS} == expected_match
    # report stays JSON-serializable and carries no secrets
    blob = json.dumps(report, ensure_ascii=False)
    assert "b2_fuzzy_answer_hits" in blob and "b2_fuzzy_answer_matches" in blob


def test_run_llm_suite_zero_b2_hits_are_still_reported(tmp_path, monkeypatch):
    import ais.llm.client as client_mod
    import ais.pipeline.agent as agent_mod
    import ais.storage.project_store as store_mod

    def behaviour(orch, kind, answers=None):
        return _fake_result(state="PREVIEW_READY", passed=True, outcome="first_pass", repair_rounds=0, llm_calls=1)

    class BoundOrch(_FakeOrch):
        pass

    BoundOrch.behaviour = staticmethod(behaviour)
    monkeypatch.setattr(client_mod, "LLMClient", lambda cfg: SimpleNamespace(config=cfg))
    monkeypatch.setattr(agent_mod, "SingleAgentOrchestrator", BoundOrch)
    monkeypatch.setattr(store_mod, "ProjectStore", _FakeStore)

    settings = SimpleNamespace(
        llm=LLMConfig(mode="local", provider="openai-compatible", base_url="http://127.0.0.1:1/v1", model="m", temperature=0.0),
        sandbox=None,
        max_llm_calls=8,
        max_clarify_questions=3,
    )
    suite = {"T01": {"prompt": "做一块测试板", "spec": {"parameters": []}, "script_path": "x"}}
    report = rb.run_llm_suite(suite, settings=settings, work_dir=tmp_path)
    assert report["b2_fuzzy_answer_hits"] == 0
    assert report["b2_fuzzy_answer_matches"] == []
    rec = report["records"][0]
    assert rec["b2_fuzzy_answer_hits"] == 0
    assert rec["b2_fuzzy_answer_matches"] == []
