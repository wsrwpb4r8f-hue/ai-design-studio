"""2a：PartSpec v2.0 澄清回路（用户答复写回 v2 → 确认后降级 / 含糊答复仍 blocked / 完整审计轨迹）。

⚠️ 声明：本文件是 **mock 确定性单测，非真实 VLM / 真实用户交互实测**。
   所有 evidence、confidence、估算值、用户答复文本都是手写 mock 数据；不调用任何
   视觉模型或外部 API，也没有做端到端图生 CAD 验证。

覆盖：
  1. parse_user_clarification：明确数值 / 明确确认 / 含糊措辞 / 多数字冲突 / 单位矛盾。
  2. 正例完整回路：初始模糊尺寸图（length confidence=0.45 未确认）→ needs_clarification
     → 用户答复 "确认，改为 120 mm" → 写回 v2、confirmed=True、open_question resolved
     → 降级成功 status="downgraded"、合法 v1（length.value==120）真过未改动 v1 validate_spec
     → audit_log 完整（round / 旧值 / 新值 / raw_reply / evidence_ref）。
  3. 含糊答复拦截：多种说法全部仍 needs_clarification、blocks_codegen=True、v1_spec=None。
  4. 两轮回路：第 1 轮含糊被拒 → 第 2 轮明确 "120 mm" → downgraded，audit_log 两轮完整保留。
  5. 多参数部分澄清：只答一个仍 blocked（仅剩未答那个）→ 再答第二个才 downgraded。
  6. Constraint 澄清回路：未确认 min_wall → 含糊被拒 → 明确 "3 mm" → 成功降级。
  7. 入参不可变性：原 v2_spec 未被就地修改。
  8. 越界数值答复 → outcome="rejected"，不写回、仍 blocked。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from ais.spec import v2_clarify, validate_spec
from ais.spec.schema import schema_errors
from ais.spec.semantic import semantic_validate as v1_semantic_validate
from ais.spec.v2_clarify import (
    ClarificationAuditEntry,
    ClarificationLoopResult,
    ParsedReply,
    apply_clarification_reply,
    parse_user_clarification,
    run_mock_clarification_session,
)
from ais.spec.v2_compat import (
    DowngradeResult,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"


# ---------------------------------------------------------------------------
# Mock fixtures（全部 evidence / confidence / 答复文本均为手写 mock 数据）
# ---------------------------------------------------------------------------
def _example() -> dict:
    return json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8"))


def _mut(base: dict, fn) -> dict:
    d = copy.deepcopy(base)
    fn(d)
    return d


def _param(doc: dict, name: str) -> dict:
    for p in doc["parameters"]:
        if p["name"] == name:
            return p
    raise KeyError(name)


def _constraint(doc: dict, cid: str) -> dict:
    for c in doc["constraints"]:
        if c["id"] == cid:
            return c
    raise KeyError(cid)


def _add_question(doc: dict, **kw) -> None:
    q = {
        "id": "Q1",
        "target_kind": "parameter",
        "target_id": "length",
        "question": "mock 问题",
        "blocking": True,
        "status": "open",
    }
    q.update(kw)
    doc["open_questions"].append(q)


def _blurred_length(confidence: float = 0.45) -> dict:
    """Mock 一张尺寸标注模糊的图：length critical image_estimate 低置信度未确认 + 关联 Q1。"""

    def _f(d):
        p = _param(d, "length")
        p["confidence"] = confidence
        p["confirmed"] = False
        _add_question(
            d,
            id="Q1",
            target_kind="parameter",
            target_id="length",
            question="俯视图板长标注模糊，是否约为 100 mm？",
            blocking=True,
            status="open",
            reason="unreadable",
        )

    return _mut(_example(), _f)


def _blurred_length_and_width(confidence: float = 0.45) -> dict:
    """两个未确认 critical 参数（length + width），各配一条 blocking open_question。"""

    def _f(d):
        for name in ("length", "width"):
            p = _param(d, name)
            p["confidence"] = confidence
            p["confirmed"] = False
        _add_question(
            d,
            id="Q1",
            target_kind="parameter",
            target_id="length",
            question="俯视图板长标注模糊，是否约为 100 mm？",
            blocking=True,
            status="open",
            reason="unreadable",
        )
        _add_question(
            d,
            id="Q2",
            target_kind="parameter",
            target_id="width",
            question="俯视图板宽标注模糊，是否约为 60 mm？",
            blocking=True,
            status="open",
            reason="unreadable",
        )

    return _mut(_example(), _f)


def _low_conf_constraint(confidence: float = 0.45) -> dict:
    """min_wall 约束来自图片低置信度估算、未确认 + 关联 Q1（target_kind=constraint）。"""

    def _f(d):
        c = _constraint(d, "min_wall")
        c.update(
            {
                "source": "image_estimate",
                "confirmed": False,
                "confidence": confidence,
                "estimated": True,
                "evidence_ref": "E1",
                "estimate_note": "按俯视图标注估算的最小壁厚：约 1",
            }
        )
        _add_question(
            d,
            id="Q1",
            target_kind="constraint",
            target_id="min_wall",
            question="最小壁厚 min_wall 从图上估算约 1 mm（置信度低），是否正确？",
            blocking=True,
            status="open",
            reason="unreadable",
        )

    return _mut(_example(), _f)


def _assert_legal_v1(v1: dict) -> None:
    structural, sem = validate_spec(v1)
    assert structural == [], structural
    assert sem.errors == [], [str(e) for e in sem.errors]
    assert sem.ok is True
    assert sem.blocks_codegen is False
    assert schema_errors(v1) == []


# ===========================================================================
# 0. mock 声明
# ===========================================================================
def test_module_and_test_file_declare_mock_not_real_vlm():
    mod_doc = v2_clarify.__doc__ or ""
    assert "mock 确定性单测" in mod_doc
    assert "不是真实 VLM / 真实用户交互实测" in mod_doc
    assert "mock 确定性单测，非真实 VLM / 真实用户交互实测" in (__doc__ or "")


# ===========================================================================
# 1. parse_user_clarification
# ===========================================================================
@pytest.mark.parametrize(
    "reply,expected_value",
    [
        ("100 mm", 100),
        ("确认 100mm", 100),
        ("就是 100", 100),
        ("改为 120 mm", 120),
        ("确认，改为 120 mm", 120),
        ("120", 120),
        ("3 mm", 3),
        ("2.5 毫米", 2.5),
        ("对，就是 120 毫米！", 120),
    ],
)
def test_parse_clear_numeric_replies_are_confirmed(reply, expected_value):
    parsed = parse_user_clarification(reply)
    assert isinstance(parsed, ParsedReply)
    assert parsed.kind == "confirmed"
    assert parsed.value == expected_value
    assert "explicit_numeric_reply" in parsed.reason
    assert parsed.raw_reply == reply


@pytest.mark.parametrize("reply", ["confirm", "确认", "确认无误", "是的", "对", "OK", "yes"])
def test_parse_explicit_confirmation_without_number_keeps_current_value(reply):
    parsed = parse_user_clarification(reply)
    assert parsed.kind == "confirmed"
    assert parsed.value is None  # 沿用当前估算值
    assert "explicit_confirmation" in parsed.reason


@pytest.mark.parametrize(
    "reply,reason_fragment",
    [
        ("差不多 100 吧", "差不多"),
        ("大概 120", "大概"),
        ("大概", "大概"),
        ("你看着办", "看着办"),
        ("80 或者 100", "conflicting_values"),
        ("80 或 100", "conflicting_values"),
        ("80 or 100", "conflicting_values"),
        ("不确定", "不确定"),
        ("", "empty_reply"),
        ("   ", "empty_reply"),
        ("?", "question_only"),
        ("？", "question_only"),
        ("maybe", "maybe"),
        ("maybe 100", "maybe"),
        ("about 100", "about"),
        ("not sure", "not sure"),
        ("100 cm", "unit_mismatch"),
        ("100 度", "unit_mismatch"),
        ("80~100", "~"),
        ("100 mm?", "?"),
        ("应该是 100", "应该"),
        ("不是", "negation_without_value"),
        ("no", "negation_without_value"),
        ("你看着办 100", "看着办"),
    ],
)
def test_parse_ambiguous_or_uncertain_replies_never_confirmed(reply, reason_fragment):
    parsed = parse_user_clarification(reply)
    assert parsed.kind == "ambiguous"
    assert parsed.value is None
    assert reason_fragment in parsed.reason, parsed.reason
    assert parsed.raw_reply == reply


def test_parse_conflicting_values_lists_the_numbers():
    parsed = parse_user_clarification("80 或 100")
    assert parsed.kind == "ambiguous"
    assert "80" in parsed.reason and "100" in parsed.reason


def test_parse_deg_unit_expected():
    ok = parse_user_clarification("30 deg", expected_unit="deg")
    assert ok.kind == "confirmed" and ok.value == 30
    bad = parse_user_clarification("30 mm", expected_unit="deg")
    assert bad.kind == "ambiguous" and "unit_mismatch" in bad.reason


# ===========================================================================
# 2. 正例完整回路：含糊估算 → 答 "确认，改为 120 mm" → 写回 → downgraded
# ===========================================================================
def test_full_positive_clarification_loop_resolves_and_downgrades():
    doc = _blurred_length(confidence=0.45)
    snapshot = copy.deepcopy(doc)

    # 初始：必须被门禁拦住
    initial = validate_v2_spec(doc)
    assert initial.ok is True
    assert initial.needs_clarification is True
    assert initial.blocks_codegen is True
    assert [q.target_id for q in initial.clarification_questions] == ["length"]
    assert initial.clarification_questions[0].evidence_ref == "E1"
    assert initial.gate_issues == []

    pre = downgrade_v2_to_v1(doc)
    assert pre.status == "needs_clarification"
    assert pre.ok is False and pre.v1_spec is None and pre.blocks_codegen is True

    # 用户答复：明确数值 + 新值
    raw_reply = "确认，改为 120 mm"
    res = apply_clarification_reply(doc, "length", raw_reply, target_kind="parameter", round_num=1)
    assert isinstance(res, ClarificationLoopResult)
    assert res.rounds == 1
    assert isinstance(res.downgrade_result, DowngradeResult)

    # v2 写回
    v2 = res.v2_spec
    length = _param(v2, "length")
    assert length["value"] == 120
    assert length["confirmed"] is True
    # 原 image_estimate 溯源不丢：source / confidence / evidence_ref 原样保留
    assert length["source"] == "image_estimate"
    assert length["confidence"] == 0.45
    assert length["evidence_ref"] == "E1"
    assert length["estimated"] is True
    # estimate_note 保留原估算依据并追加澄清记录
    assert "俯视图线性标注 OCR：100" in length["estimate_note"]
    assert "[澄清r1]" in length["estimate_note"]
    assert "120 mm" in length["estimate_note"]
    assert len(length["estimate_note"]) <= 300

    # open_questions：原问句记录保留，status→resolved，answer 记录原答复
    q1 = next(q for q in v2["open_questions"] if q["id"] == "Q1")
    assert q1["question"] == "俯视图板长标注模糊，是否约为 100 mm？"
    assert q1["status"] == "resolved"
    assert q1["answer"] == raw_reply

    # assumptions 追加 source=user 的澄清留痕
    clar_assumptions = [a for a in v2["assumptions"] if "[用户澄清 r1]" in a["text"]]
    assert len(clar_assumptions) == 1
    assert clar_assumptions[0]["source"] == "user"
    assert "length" in clar_assumptions[0]["affects"]
    assert "120" in clar_assumptions[0]["text"]

    # 降级成功，产出合法 v1
    dg = res.downgrade_result
    assert dg.ok is True
    assert dg.status == "downgraded"
    assert dg.blocks_codegen is False
    assert dg.errors == []
    assert dg.clarification_questions == []
    v1 = dg.v1_spec
    assert v1 is not None
    assert v1["schema_version"] == "1.0"
    length_v1 = next(p for p in v1["parameters"] if p["name"] == "length")
    assert length_v1["value"] == 120
    assert length_v1["source"] == "user"
    assert length_v1["confirmed"] is True
    assert "confidence" not in length_v1 and "evidence_ref" not in length_v1

    # 真过未改动 v1 validate_spec（0 错误、不阻塞）
    _assert_legal_v1(v1)
    _, sem = validate_spec(v1)
    assert sem.ok is True and sem.blocks_codegen is False

    # v1 溯源：降级自带的图生估算溯源（confidence=0.45, evidence_ref=E1）仍在；
    # 用户澄清 assumption（source=user）也被带进 v1。
    prov = next(
        a for a in v1["assumptions"] if "图生估算溯源" in a["text"] and "length" in a["affects"]
    )
    assert "confidence=0.45" in prov["text"]
    assert "evidence_ref=E1" in prov["text"]
    assert "source=user/confirmed=true" in prov["text"]
    v1_clar = next(a for a in v1["assumptions"] if "[用户澄清 r1]" in a["text"])
    assert v1_clar["source"] == "user"
    assert "length" in v1_clar["affects"]
    assert "俯视图线性标注 OCR：100" in prov["text"]

    # audit_log 完整记录
    assert len(res.audit_log) == 1
    entry = res.audit_log[0]
    assert isinstance(entry, ClarificationAuditEntry)
    assert entry.round == 1
    assert entry.target_kind == "parameter"
    assert entry.target_id == "length"
    assert entry.question_id == "Q1"
    assert entry.raw_reply == raw_reply
    assert entry.outcome == "confirmed"
    assert entry.old_value == 100
    assert entry.new_value == 120
    assert entry.old_confirmed is False
    assert entry.new_confirmed is True
    assert "explicit_numeric_reply" in entry.reason
    assert entry.evidence_ref == "E1"
    d = entry.to_dict()
    assert set(d) == {
        "round",
        "target_kind",
        "target_id",
        "question_id",
        "raw_reply",
        "outcome",
        "old_value",
        "new_value",
        "old_confirmed",
        "new_confirmed",
        "reason",
        "evidence_ref",
    }

    # 入参不可变
    assert doc == snapshot


def test_explicit_confirm_keeps_estimated_value_and_downgrades():
    doc = _blurred_length()
    res = apply_clarification_reply(doc, "length", "确认", round_num=1)
    assert res.downgrade_result.status == "downgraded"
    length = _param(res.v2_spec, "length")
    assert length["value"] == 100  # 沿用当前估算值
    assert length["confirmed"] is True
    assert res.audit_log[0].old_value == 100
    assert res.audit_log[0].new_value == 100
    assert res.audit_log[0].outcome == "confirmed"
    _assert_legal_v1(res.downgrade_result.v1_spec)


# ===========================================================================
# 3. 含糊答复拦截（覆盖多种说法）
# ===========================================================================
@pytest.mark.parametrize(
    "raw_reply",
    [
        "差不多 100 吧",
        "大概 120",
        "你看着办",
        "80 或者 100",
        "不确定",
        "",
        "maybe",
        "?",
        "100 cm",
        "应该是 120",
        "80 or 100",
    ],
)
def test_ambiguous_replies_stay_blocked_and_never_confirm(raw_reply):
    doc = _blurred_length(confidence=0.45)
    snapshot = copy.deepcopy(doc)

    res = apply_clarification_reply(doc, "length", raw_reply, round_num=1)
    v2 = res.v2_spec

    # 目标保持未确认、原值不变
    length = _param(v2, "length")
    assert length["value"] == 100
    assert length["confirmed"] is False
    assert length["confidence"] == 0.45
    assert length["evidence_ref"] == "E1"

    # open_question 仍 open + blocking
    q1 = next(q for q in v2["open_questions"] if q["id"] == "Q1")
    assert q1["status"] == "open"
    assert q1["blocking"] is True
    assert q1["question"] == "俯视图板长标注模糊，是否约为 100 mm？"

    # 降级门禁必须仍然拦住
    dg = res.downgrade_result
    assert dg.ok is False
    assert dg.status == "needs_clarification"
    assert dg.blocks_codegen is True
    assert dg.v1_spec is None
    assert dg.errors == []
    assert [q.target_id for q in dg.clarification_questions] == ["length"]
    assert dg.clarification_questions[0].evidence_ref == "E1"

    # 审计记录 ambiguous_blocked + 拒绝原因
    assert len(res.audit_log) == 1
    entry = res.audit_log[0]
    assert entry.outcome == "ambiguous_blocked"
    assert entry.raw_reply == raw_reply
    assert entry.reason  # 非空拒绝原因
    assert entry.old_value == 100 and entry.new_value == 100
    assert entry.old_confirmed is False and entry.new_confirmed is False
    assert entry.question_id == "Q1"
    assert entry.target_kind == "parameter"
    assert entry.target_id == "length"
    assert entry.evidence_ref == "E1"

    # 入参不可变
    assert doc == snapshot


def test_ambiguous_reason_reports_matched_marker_for_hedging_phrases():
    res1 = apply_clarification_reply(_blurred_length(), "length", "差不多 100 吧", round_num=1)
    assert "差不多" in res1.audit_log[0].reason
    res2 = apply_clarification_reply(_blurred_length(), "length", "你看着办", round_num=1)
    assert "看着办" in res2.audit_log[0].reason
    res3 = apply_clarification_reply(_blurred_length(), "length", "80 或者 100", round_num=1)
    assert "conflicting_values" in res3.audit_log[0].reason
    res4 = apply_clarification_reply(_blurred_length(), "length", "100 cm", round_num=1)
    assert "unit_mismatch" in res4.audit_log[0].reason


def test_ambiguous_reply_auto_supplies_open_question_if_none_linked():
    # 没有预置 open_question 的模糊图：含糊答复后自动补一条 blocking+open 追问
    def _f(d):
        p = _param(d, "length")
        p["confidence"] = 0.45
        p["confirmed"] = False

    doc = _mut(_example(), _f)
    assert doc["open_questions"] == []
    res = apply_clarification_reply(doc, "length", "大概 100", round_num=1)
    assert res.audit_log[0].outcome == "ambiguous_blocked"
    assert res.audit_log[0].question_id is not None
    q = next(q for q in res.v2_spec["open_questions"] if q["id"] == res.audit_log[0].question_id)
    assert q["target_kind"] == "parameter" and q["target_id"] == "length"
    assert q["status"] == "open" and q["blocking"] is True
    assert res.downgrade_result.status == "needs_clarification"
    assert res.downgrade_result.v1_spec is None


# ===========================================================================
# 4. 两轮回路：第 1 轮含糊被拒 → 第 2 轮明确 → downgraded，两轮审计都保留
# ===========================================================================
def test_two_round_loop_blocked_then_confirmed_keeps_full_audit():
    doc = _blurred_length(confidence=0.45)

    # 直接串行两次 apply：验证中间状态
    r1 = apply_clarification_reply(doc, "length", "大概 120", round_num=1)
    assert r1.downgrade_result.status == "needs_clarification"
    assert r1.downgrade_result.v1_spec is None
    assert _param(r1.v2_spec, "length")["confirmed"] is False
    q1_after_r1 = next(q for q in r1.v2_spec["open_questions"] if q["id"] == "Q1")
    assert q1_after_r1["status"] == "open" and q1_after_r1["blocking"] is True

    r2 = apply_clarification_reply(r1.v2_spec, "length", "120 mm", round_num=2)
    assert r2.downgrade_result.status == "downgraded"
    v1 = r2.downgrade_result.v1_spec
    assert v1 is not None
    assert next(p for p in v1["parameters"] if p["name"] == "length")["value"] == 120
    _assert_legal_v1(v1)
    assert [e.outcome for e in r2.audit_log] == ["confirmed"]
    assert r2.audit_log[0].round == 2

    # 便捷 helper：一次跑完两轮并累计 audit_log
    session = run_mock_clarification_session(
        doc, [("length", "大概 120"), ("length", "120 mm")]
    )
    assert isinstance(session, ClarificationLoopResult)
    assert session.rounds == 2
    assert session.downgrade_result.status == "downgraded"
    assert len(session.audit_log) == 2
    assert [e.round for e in session.audit_log] == [1, 2]
    assert [e.outcome for e in session.audit_log] == ["ambiguous_blocked", "confirmed"]
    assert session.audit_log[0].raw_reply == "大概 120"
    assert "大概" in session.audit_log[0].reason
    assert session.audit_log[0].old_value == 100 and session.audit_log[0].new_value == 100
    assert session.audit_log[1].raw_reply == "120 mm"
    assert session.audit_log[1].old_value == 100 and session.audit_log[1].new_value == 120
    assert session.audit_log[1].old_confirmed is False
    assert session.audit_log[1].new_confirmed is True
    assert session.audit_log[1].evidence_ref == "E1"
    assert session.audit_log[1].question_id == "Q1"
    v1_s = session.downgrade_result.v1_spec
    assert next(p for p in v1_s["parameters"] if p["name"] == "length")["value"] == 120
    _assert_legal_v1(v1_s)


# ===========================================================================
# 5. 多参数部分澄清：只答一个仍 blocked（仅剩未答的那个）→ 再答第二个才 downgraded
# ===========================================================================
def test_partial_clarification_of_two_parameters_blocks_until_both_answered():
    doc = _blurred_length_and_width(confidence=0.45)

    pre = downgrade_v2_to_v1(doc)
    assert pre.status == "needs_clarification"
    assert {q.target_id for q in pre.clarification_questions} == {"length", "width"}

    # 只答复 length
    res1 = apply_clarification_reply(doc, "length", "120 mm", round_num=1)
    dg1 = res1.downgrade_result
    assert dg1.status == "needs_clarification"
    assert dg1.blocks_codegen is True
    assert dg1.v1_spec is None
    assert [q.target_id for q in dg1.clarification_questions] == ["width"]
    assert dg1.clarification_questions[0].target_kind == "parameter"
    assert dg1.clarification_questions[0].evidence_ref == "E1"
    assert len(res1.audit_log) == 1 and res1.audit_log[0].outcome == "confirmed"

    v2_mid = res1.v2_spec
    assert _param(v2_mid, "length")["confirmed"] is True
    assert _param(v2_mid, "width")["confirmed"] is False
    q1 = next(q for q in v2_mid["open_questions"] if q["id"] == "Q1")
    q2 = next(q for q in v2_mid["open_questions"] if q["id"] == "Q2")
    assert q1["status"] == "resolved"
    assert q2["status"] == "open" and q2["blocking"] is True

    # 再答复 width → 才降级成功
    res2 = apply_clarification_reply(v2_mid, "width", "70 mm", round_num=2)
    dg2 = res2.downgrade_result
    assert dg2.ok is True
    assert dg2.status == "downgraded"
    assert dg2.blocks_codegen is False
    assert dg2.clarification_questions == []
    v1 = dg2.v1_spec
    assert v1 is not None
    by_name = {p["name"]: p for p in v1["parameters"]}
    assert by_name["length"]["value"] == 120 and by_name["length"]["source"] == "user"
    assert by_name["length"]["confirmed"] is True
    assert by_name["width"]["value"] == 70 and by_name["width"]["source"] == "user"
    assert by_name["width"]["confirmed"] is True
    _assert_legal_v1(v1)

    # 用 session helper 跑同一场景也得到相同结论
    session = run_mock_clarification_session(
        doc,
        [{"target_id": "length", "raw_reply": "120 mm"}, ("width", "70 mm")],
    )
    assert session.rounds == 2
    assert session.downgrade_result.status == "downgraded"
    assert [(e.round, e.target_id, e.outcome) for e in session.audit_log] == [
        (1, "length", "confirmed"),
        (2, "width", "confirmed"),
    ]
    assert session.audit_log[0].question_id == "Q1"
    assert session.audit_log[1].question_id == "Q2"
    _assert_legal_v1(session.downgrade_result.v1_spec)


# ===========================================================================
# 6. Constraint 澄清回路：未确认 min_wall → 含糊被拒 → 明确 "3 mm" → 成功降级
# ===========================================================================
def test_constraint_clarification_loop_ambiguous_then_confirmed():
    doc = _low_conf_constraint(confidence=0.45)
    snapshot = copy.deepcopy(doc)

    pre = downgrade_v2_to_v1(doc)
    assert pre.status == "needs_clarification"
    assert pre.blocks_codegen is True and pre.v1_spec is None
    cq = pre.clarification_questions[0]
    assert cq.target_kind == "constraint" and cq.target_id == "min_wall"
    assert cq.evidence_ref == "E1"

    # 第 1 轮：含糊被拒
    r1 = apply_clarification_reply(
        doc, "min_wall", "大概 5", target_kind="constraint", round_num=1
    )
    assert r1.downgrade_result.status == "needs_clarification"
    assert r1.downgrade_result.v1_spec is None
    assert r1.downgrade_result.blocks_codegen is True
    min_wall_mid = _constraint(r1.v2_spec, "min_wall")
    assert min_wall_mid["value"] == 1.0
    assert min_wall_mid["confirmed"] is False
    assert r1.audit_log[0].outcome == "ambiguous_blocked"
    assert r1.audit_log[0].target_kind == "constraint"
    assert r1.audit_log[0].target_id == "min_wall"
    assert r1.audit_log[0].question_id == "Q1"
    assert r1.audit_log[0].evidence_ref == "E1"
    assert "大概" in r1.audit_log[0].reason
    q1 = next(q for q in r1.v2_spec["open_questions"] if q["id"] == "Q1")
    assert q1["status"] == "open" and q1["blocking"] is True

    # 第 2 轮：明确 "3 mm" → 成功降级
    r2 = apply_clarification_reply(
        r1.v2_spec, "min_wall", "3 mm", target_kind="constraint", round_num=2
    )
    dg = r2.downgrade_result
    assert dg.ok is True
    assert dg.status == "downgraded"
    assert dg.blocks_codegen is False
    v1 = dg.v1_spec
    assert v1 is not None
    min_wall_v1 = next(c for c in v1["constraints"] if c["id"] == "min_wall")
    assert min_wall_v1["value"] == 3
    assert min_wall_v1["source"] == "user"
    assert min_wall_v1["confirmed"] is True
    assert min_wall_v1["unit"] == "mm"
    _assert_legal_v1(v1)

    # v2 侧原估算溯源保留（source=image_estimate, confidence=0.45, evidence_ref=E1）
    c2 = _constraint(r2.v2_spec, "min_wall")
    assert c2["value"] == 3
    assert c2["confirmed"] is True
    assert c2["source"] == "image_estimate"
    assert c2["confidence"] == 0.45
    assert c2["evidence_ref"] == "E1"
    assert "按俯视图标注估算的最小壁厚" in c2["estimate_note"]
    assert "[澄清r2]" in c2["estimate_note"]

    assert r2.audit_log[0].outcome == "confirmed"
    assert r2.audit_log[0].old_value == 1.0
    assert r2.audit_log[0].new_value == 3
    assert r2.audit_log[0].target_kind == "constraint"
    assert r2.audit_log[0].evidence_ref == "E1"

    q1_done = next(q for q in r2.v2_spec["open_questions"] if q["id"] == "Q1")
    assert q1_done["status"] == "resolved"
    assert q1_done["answer"] == "3 mm"

    # session 版本：两轮累计
    session = run_mock_clarification_session(
        doc,
        [
            ("constraint", "min_wall", "大概 5"),
            ("constraint", "min_wall", "3 mm"),
        ],
    )
    assert session.rounds == 2
    assert session.downgrade_result.status == "downgraded"
    assert [e.outcome for e in session.audit_log] == ["ambiguous_blocked", "confirmed"]
    _assert_legal_v1(session.downgrade_result.v1_spec)

    assert doc == snapshot


# ===========================================================================
# 7. 入参不可变性
# ===========================================================================
def test_input_v2_spec_is_not_mutated_in_place():
    doc = _blurred_length(confidence=0.45)
    snapshot = copy.deepcopy(doc)

    res_ok = apply_clarification_reply(doc, "length", "120 mm", round_num=1)
    assert doc == snapshot
    assert res_ok.v2_spec is not doc
    assert res_ok.v2_spec["parameters"] is not doc["parameters"]

    # 修改返回结果不影响原入参
    res_ok.v2_spec["parameters"][0]["value"] = 9999
    assert doc == snapshot
    assert _param(doc, "length")["value"] == 100

    # 含糊路径同样不可变
    res_bad = apply_clarification_reply(doc, "length", "差不多 100 吧", round_num=1)
    assert doc == snapshot
    res_bad.v2_spec["parameters"][0]["confidence"] = 0.99
    assert _param(doc, "length")["confidence"] == 0.45

    # 预置 Q1 的原始字典也未被就地改动
    assert next(q for q in doc["open_questions"] if q["id"] == "Q1")["status"] == "open"


# ===========================================================================
# 8. 越界数值：outcome="rejected"，不写回、仍 blocked
# ===========================================================================
def test_out_of_range_numeric_reply_is_rejected_and_stays_blocked():
    doc = _blurred_length(confidence=0.45)
    # length 的 min=10, max=500 → 9999 越界
    res = apply_clarification_reply(doc, "length", "9999 mm", round_num=1)
    length = _param(res.v2_spec, "length")
    assert length["value"] == 100
    assert length["confirmed"] is False
    assert res.downgrade_result.status == "needs_clarification"
    assert res.downgrade_result.v1_spec is None
    assert res.downgrade_result.blocks_codegen is True
    entry = res.audit_log[0]
    assert entry.outcome == "rejected"
    assert "value_rejected" in entry.reason
    assert "max=500" in entry.reason
    assert entry.old_value == 100 and entry.new_value == 100
    assert entry.old_confirmed is False and entry.new_confirmed is False
    q1 = next(q for q in res.v2_spec["open_questions"] if q["id"] == "Q1")
    assert q1["status"] == "open" and q1["blocking"] is True


def test_constraint_non_positive_reply_is_rejected():
    doc = _low_conf_constraint(confidence=0.45)
    res = apply_clarification_reply(
        doc, "min_wall", "0 mm", target_kind="constraint", round_num=1
    )
    c = _constraint(res.v2_spec, "min_wall")
    assert c["value"] == 1.0 and c["confirmed"] is False
    assert res.audit_log[0].outcome == "rejected"
    assert "min_wall" in res.audit_log[0].reason
    assert res.downgrade_result.status == "needs_clarification"
    assert res.downgrade_result.v1_spec is None
