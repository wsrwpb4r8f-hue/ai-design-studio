"""2a：PartSpec v2.0 → v1.0 降级转换与低置信度澄清门禁 —— 确定性 mock 单测。

⚠️ 声明：本文件里的全部 evidence、confidence、估算值都是**手写 mock 数据**
（mock evidence / 确定性单测），**不是真实 VLM 图生 CAD 实测**：
没有调用任何视觉模型，也没有做端到端图生 CAD 验证。

覆盖：
  1. 正例 ``mounting_plate_from_image.v2.json`` → 降级成功，产出合法 v1，
     真实通过未改动 v1 ``validate_spec``（0 错误），dropped_v2_fields 与
     assumptions 溯源完整记录。
  2. 低置信度阻塞（核心）：E1 + length critical image_estimate confidence=0.45
     confirmed=false → status="needs_clarification"、v1_spec=None、
     blocks_codegen=True、clarification_questions 含 length 与 E1。
  3. 阈值边界：0.79 vs 0.80（未确认 critical）均被拦；confirmed=true 后才放行。
  4. Constraint 低置信度未确认 → 同样拦截进入澄清。
  5. S13（缺 evidence）/ S14（悬空 evidence_ref 等）/ S16（非法 bbox_norm）
     → invalid_v2，绝不降级。
  6. v1 零回归 + 降级为纯函数/确定性。
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from ais.spec import v2_compat, validate_spec
from ais.spec.schema import DEFAULT_EXAMPLE_PATH, load_schema, schema_errors
from ais.spec.semantic import semantic_validate as v1_semantic_validate
from ais.spec.v2_compat import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    ClarificationQuestion,
    DowngradeResult,
    V2ValidationResult,
    downgrade_v2_to_v1,
    validate_v2_spec,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"
V1_EXAMPLE_PATH = DEFAULT_EXAMPLE_PATH


# ---------------------------------------------------------------------------
# Mock fixtures / mutation helpers (all evidence is hand-written mock data)
# ---------------------------------------------------------------------------
def _example() -> dict:
    return json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8"))


def _v1_example() -> dict:
    return json.loads(V1_EXAMPLE_PATH.read_text(encoding="utf-8"))


def _mut(base: dict, fn) -> dict:
    d = copy.deepcopy(base)
    fn(d)
    return d


def _set_param(doc: dict, name: str, **kw) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            p.update(kw)
            return
    raise KeyError(name)


def _pop_param(doc: dict, name: str, *keys: str) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            for k in keys:
                p.pop(k, None)
            return
    raise KeyError(name)


def _set_constraint(doc: dict, cid: str, **kw) -> None:
    for c in doc["constraints"]:
        if c["id"] == cid:
            c.update(kw)
            return
    raise KeyError(cid)


def _set_evidence(doc: dict, eid: str, **kw) -> None:
    for e in doc["evidence"]:
        if e["id"] == eid:
            e.update(kw)
            return
    raise KeyError(eid)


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


def _blurred_length(confidence: float = 0.45, confirmed: bool = False, with_question: bool = False) -> dict:
    """Mock 一张尺寸标注模糊的图：length critical image_estimate 低置信度未确认。"""

    def _f(d):
        _set_param(d, "length", confidence=confidence, confirmed=confirmed)
        if with_question:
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


def _low_conf_constraint(confidence: float = 0.45, confirmed: bool = False) -> dict:
    """Mock 一条从图片估算、低置信度且未确认的工程约束（min_wall）。"""

    def _f(d):
        _set_constraint(
            d,
            "min_wall",
            source="image_estimate",
            confirmed=confirmed,
            confidence=confidence,
            estimated=True,
            evidence_ref="E1",
            estimate_note="按俯视图标注估算的最小壁厚",
        )

    return _mut(_example(), _f)


def _dropped_paths(result: DowngradeResult) -> set[str]:
    return {d["path"] for d in result.dropped_v2_fields}


# ===========================================================================
# 0. 默认阈值 + mock 声明
# ===========================================================================
def test_default_confidence_threshold_is_0_80():
    assert DEFAULT_CONFIDENCE_THRESHOLD == 0.80
    assert 0.0 < DEFAULT_CONFIDENCE_THRESHOLD < 1.0


def test_module_explicitly_declares_mock_not_real_vlm():
    doc = v2_compat.__doc__ or ""
    assert "mock evidence / 确定性单测" in doc
    assert "不是真实 VLM 图生 CAD 实测" in doc


# ===========================================================================
# 1. 正例：v2 example → 降级成功 → 合法 v1（未改动 validate_spec 0 错误）
# ===========================================================================
def test_validate_v2_positive_example_ok_with_secondary_low_confidence_warning():
    r = validate_v2_spec(_example())
    assert isinstance(r, V2ValidationResult)
    assert r.ok is True
    assert r.errors == []
    assert r.blocks_codegen is False
    assert r.needs_clarification is False
    assert r.clarification_questions == []
    # corner_r 是 secondary、未确认、confidence=0.6 → 只警告，不阻塞
    assert any("[LOW_CONFIDENCE_SECONDARY]" in w and "corner_r" in w for w in r.warnings), r.warnings
    assert any(
        it["target_id"] == "corner_r" and it["blocking"] is False and it["confidence"] == 0.6
        for it in r.low_confidence_items
    )
    # 已确认的 critical 低置信度（thickness 0.7 / hole_inset 0.75）不算未确认阻塞项
    assert {it["target_id"] for it in r.low_confidence_items} == {"corner_r"}


def test_positive_example_downgrades_to_valid_v1_with_full_provenance():
    example = _example()
    original_snapshot = copy.deepcopy(example)

    res = downgrade_v2_to_v1(example)
    assert isinstance(res, DowngradeResult)
    assert res.ok is True
    assert res.status == "downgraded"
    assert res.blocks_codegen is False
    assert res.errors == []
    assert res.clarification_questions == []
    assert res.warnings  # 至少有 secondary 低置信度警告 + 降级说明

    v1 = res.v1_spec
    assert v1 is not None
    assert v1["schema_version"] == "1.0"
    assert "input_mode" not in v1
    assert "evidence" not in v1

    # 真实通过未改动的 v1 校验器（0 错误 + 不阻塞）
    structural, sem = validate_spec(v1)
    assert structural == [], structural
    assert sem.errors == [], [str(e) for e in sem.errors]
    assert sem.ok is True
    assert sem.blocks_codegen is False
    assert schema_errors(v1) == []

    # 参数降级映射
    by_name = {p["name"]: p for p in v1["parameters"]}
    for name in ("length", "width", "thickness", "hole_d", "hole_inset"):
        assert by_name[name]["source"] == "user", name
        assert by_name[name]["confirmed"] is True, name
    assert by_name["corner_r"]["source"] == "ai_default"
    assert by_name["corner_r"]["confirmed"] is False

    # v2 专有估算字段一个都不剩
    for p in v1["parameters"]:
        for k in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            assert k not in p, (p["name"], k)
    for c in v1["constraints"]:
        for k in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            assert k not in c, (c["id"], k)
        assert c["source"] in ("user", "ai_default")

    # 约束 min_wall 未被改动（ai_default 未确认，非阻塞）
    min_wall = next(c for c in v1["constraints"] if c["id"] == "min_wall")
    assert min_wall["source"] == "ai_default"
    assert min_wall["confirmed"] is False

    # assumptions：来源枚举合法 + 每个 image_estimate 参数都有溯源备注
    assert all(a["source"] in ("user", "ai_default") for a in v1["assumptions"])
    a1 = next(a for a in v1["assumptions"] if a["id"] == "A1")
    assert a1["source"] == "ai_default"  # 原 image_estimate → ai_default

    traced = {}
    for a in v1["assumptions"]:
        if "图生估算溯源" in a["text"]:
            for ref in a["affects"]:
                traced[ref] = a["text"]
    assert set(traced) == {"length", "width", "thickness", "hole_d", "hole_inset", "corner_r"}
    for name in traced:
        assert "source=image_estimate" in traced[name], name
        assert "confidence=" in traced[name], name
        assert "evidence_ref=E" in traced[name], name
    assert "confidence=0.95" in traced["length"] and "evidence_ref=E1" in traced["length"]
    assert "confidence=0.60" in traced["corner_r"] and "evidence_ref=E2" in traced["corner_r"]
    assert "source=user/confirmed=true" in traced["length"]
    assert "source=ai_default/confirmed=false" in traced["corner_r"]

    # dropped_v2_fields 完整记录（绝不静默丢弃）
    paths = _dropped_paths(res)
    for want in (
        "$.input_mode",
        "$.evidence",
        "$.parameters[length].confidence",
        "$.parameters[length].estimated",
        "$.parameters[length].evidence_ref",
        "$.parameters[length].estimate_note",
        "$.parameters[length].source",
        "$.parameters[corner_r].source",
        "$.assumptions[A1].source",
    ):
        assert want in paths, (want, sorted(paths))
    length_conf = next(
        d for d in res.dropped_v2_fields if d["path"] == "$.parameters[length].confidence"
    )
    assert length_conf["value"] == 0.95
    length_ref = next(
        d for d in res.dropped_v2_fields if d["path"] == "$.parameters[length].evidence_ref"
    )
    assert length_ref["value"] == "E1"
    ev_drop = next(d for d in res.dropped_v2_fields if d["path"] == "$.evidence")
    assert [e["id"] for e in ev_drop["value"]] == ["E1", "E2"]

    # 纯函数：原始 v2 输入未被修改
    assert example == original_snapshot


def test_downgrade_is_deterministic_and_pure():
    example = _example()
    snapshot = copy.deepcopy(example)
    r1 = downgrade_v2_to_v1(example)
    r2 = downgrade_v2_to_v1(example)
    assert r1.v1_spec == r2.v1_spec
    assert r1.dropped_v2_fields == r2.dropped_v2_fields
    assert r1.status == r2.status == "downgraded"
    assert example == snapshot


def test_downgraded_v1_secondary_estimate_is_traced_no_missing_assumption_warning():
    res = downgrade_v2_to_v1(_example())
    _, sem = validate_spec(res.v1_spec)
    assert sem.ok
    # corner_r 已由溯源假设 affects 覆盖 → 不应出现 MISSING_ASSUMPTION_TRACE
    assert "MISSING_ASSUMPTION_TRACE" not in sem.warning_codes(), sem.warning_codes()
    # 次要 AI 默认仍标记为 AI_DEFAULT_USED（留痕、不谎称已确认）
    assert "AI_DEFAULT_USED" in sem.warning_codes()


# ===========================================================================
# 2. 低置信度阻塞（核心！）
# ===========================================================================
@pytest.mark.parametrize("with_question", [False, True])
def test_core_low_confidence_critical_blocks_codegen_and_requires_clarification(with_question):
    doc = _blurred_length(confidence=0.45, confirmed=False, with_question=with_question)

    r = validate_v2_spec(doc)
    assert r.errors == []  # 结构/语义合法（S15 缺失问题走澄清门禁而非硬错误）
    assert r.blocks_codegen is True
    assert r.needs_clarification is True

    assert len(r.clarification_questions) == 1
    q = r.clarification_questions[0]
    assert isinstance(q, ClarificationQuestion)
    assert q.target_kind == "parameter"
    assert q.target_id == "length" and q.name == "length"
    assert q.value == 100
    assert q.unit == "mm"
    assert q.confidence == pytest.approx(0.45)
    assert q.evidence_ref == "E1"
    assert q.evidence_note and "俯视带尺寸标注照片" in q.evidence_note
    assert q.criticality == "critical"
    assert q.reason == "low_confidence"
    assert q.blocking is True
    assert "length" in q.suggested_question
    assert "E1" in q.suggested_question
    assert "100" in q.suggested_question
    assert "0.45" in q.suggested_question

    if with_question:
        assert r.gate_issues == []
    else:
        assert any("[S15]" in g and "length" in g for g in r.gate_issues), r.gate_issues

    # 绝不硬生成：降级必须是 needs_clarification，v1_spec 为 None
    res = downgrade_v2_to_v1(doc)
    assert res.ok is False
    assert res.status == "needs_clarification"
    assert res.v1_spec is None
    assert res.blocks_codegen is True
    assert res.errors == []
    assert len(res.clarification_questions) == 1
    cq = res.clarification_questions[0]
    assert cq.target_id == "length"
    assert cq.evidence_ref == "E1"
    assert cq.confidence == pytest.approx(0.45)
    assert "E1" in cq.suggested_question and "length" in cq.suggested_question


# ===========================================================================
# 3. 阈值边界：0.79 vs 0.80（未确认 critical）→ confirmed=true 后才放行
# ===========================================================================
@pytest.mark.parametrize(
    "conf,expected_reason",
    [
        (0.79, "low_confidence"),
        (0.80, "unconfirmed_critical"),
    ],
)
def test_threshold_boundary_unconfirmed_critical_blocked(conf, expected_reason):
    doc = _blurred_length(confidence=conf, confirmed=False)

    r = validate_v2_spec(doc)
    assert r.ok is True
    assert r.blocks_codegen is True
    assert r.needs_clarification is True
    assert r.clarification_questions[0].confidence == pytest.approx(conf)
    assert r.clarification_questions[0].reason == expected_reason

    res = downgrade_v2_to_v1(doc)
    assert res.ok is False
    assert res.status == "needs_clarification"
    assert res.v1_spec is None
    assert res.blocks_codegen is True
    assert res.clarification_questions[0].reason == expected_reason


@pytest.mark.parametrize("conf", [0.79, 0.80])
def test_threshold_boundary_confirmed_then_downgrade_passes(conf):
    # 用户确认后（confirmed=true）才允许降级通过
    doc = _blurred_length(confidence=conf, confirmed=True)
    r = validate_v2_spec(doc)
    assert r.ok is True
    assert r.blocks_codegen is False
    assert r.needs_clarification is False
    assert r.clarification_questions == []

    res = downgrade_v2_to_v1(doc)
    assert res.ok is True
    assert res.status == "downgraded"
    assert res.v1_spec is not None
    assert res.blocks_codegen is False
    structural, sem = validate_spec(res.v1_spec)
    assert structural == []
    assert sem.errors == []
    assert sem.blocks_codegen is False

    length_v1 = next(p for p in res.v1_spec["parameters"] if p["name"] == "length")
    assert length_v1["source"] == "user"
    assert length_v1["confirmed"] is True
    # 溯源仍保留原始置信度与证据引用（含 0.79 < 阈值 0.80 的说明）
    prov = next(
        a for a in res.v1_spec["assumptions"] if "图生估算溯源" in a["text"] and "length" in a["affects"]
    )
    assert f"confidence={conf:.2f}" in prov["text"]
    assert "evidence_ref=E1" in prov["text"]
    assert "source=user/confirmed=true" in prov["text"]


def test_custom_confidence_threshold_is_configurable():
    doc = _blurred_length(confidence=0.70, confirmed=False)

    # 阈值 0.75 → 0.70 < 0.75 属于低置信度
    res_hi = downgrade_v2_to_v1(doc, confidence_threshold=0.75)
    assert res_hi.status == "needs_clarification"
    assert res_hi.clarification_questions[0].reason == "low_confidence"

    # 阈值 0.65 → 0.70 ≥ 0.65，但未确认的 critical 仍必须澄清
    res_lo = downgrade_v2_to_v1(doc, confidence_threshold=0.65)
    assert res_lo.status == "needs_clarification"
    assert res_lo.clarification_questions[0].reason == "unconfirmed_critical"

    # 确认后两种阈值都放行
    confirmed = _blurred_length(confidence=0.70, confirmed=True)
    for th in (0.75, 0.65):
        res = downgrade_v2_to_v1(confirmed, confidence_threshold=th)
        assert res.status == "downgraded"
        prov = next(
            a for a in res.v1_spec["assumptions"] if "图生估算溯源" in a["text"] and "length" in a["affects"]
        )
        assert f"阈值={th:.2f}" in prov["text"]


def test_invalid_confidence_threshold_rejected():
    with pytest.raises(ValueError):
        validate_v2_spec(_example(), confidence_threshold=1.5)
    with pytest.raises(ValueError):
        validate_v2_spec(_example(), confidence_threshold=-0.1)


@pytest.mark.parametrize(
    "conf,expect_low_warning",
    [
        (0.79, True),
        (0.80, False),
        (0.45, True),
    ],
)
def test_secondary_low_confidence_is_warning_only_and_still_downgrades(conf, expect_low_warning):
    doc = _mut(_example(), lambda d: _set_param(d, "corner_r", confidence=conf, confirmed=False))
    r = validate_v2_spec(doc)
    assert r.ok is True
    assert r.blocks_codegen is False
    assert r.needs_clarification is False
    assert r.clarification_questions == []
    has_low = any("[LOW_CONFIDENCE_SECONDARY]" in w and "corner_r" in w for w in r.warnings)
    has_unconf = any("[UNCONFIRMED_SECONDARY]" in w and "corner_r" in w for w in r.warnings)
    assert has_low is expect_low_warning
    assert has_unconf is (not expect_low_warning)
    # 不谎称已确认
    assert all("confirmed=true" not in w or "confirmed=false" in w for w in r.warnings)

    res = downgrade_v2_to_v1(doc)
    assert res.ok is True
    assert res.status == "downgraded"
    corner_v1 = next(p for p in res.v1_spec["parameters"] if p["name"] == "corner_r")
    assert corner_v1["source"] == "ai_default"
    assert corner_v1["confirmed"] is False
    structural, sem = validate_spec(res.v1_spec)
    assert structural == [] and sem.errors == []


# ===========================================================================
# 4. Constraint 低置信度未确认 → 同样拦截进入澄清
# ===========================================================================
def test_constraint_low_confidence_unconfirmed_blocks_clarification():
    doc = _low_conf_constraint(confidence=0.45, confirmed=False)

    r = validate_v2_spec(doc)
    assert r.errors == []
    assert r.blocks_codegen is True
    assert r.needs_clarification is True
    q = r.clarification_questions[0]
    assert q.target_kind == "constraint"
    assert q.target_id == "min_wall"
    assert q.value == 1.0
    assert q.unit == "mm"
    assert q.confidence == pytest.approx(0.45)
    assert q.evidence_ref == "E1"
    assert q.reason == "low_confidence"
    assert q.blocking is True
    assert "min_wall" in q.suggested_question and "E1" in q.suggested_question

    res = downgrade_v2_to_v1(doc)
    assert res.ok is False
    assert res.status == "needs_clarification"
    assert res.v1_spec is None
    assert res.blocks_codegen is True
    assert res.clarification_questions[0].target_kind == "constraint"
    assert res.clarification_questions[0].target_id == "min_wall"


def test_constraint_high_confidence_but_unconfirmed_still_blocks():
    doc = _low_conf_constraint(confidence=0.90, confirmed=False)
    res = downgrade_v2_to_v1(doc)
    assert res.status == "needs_clarification"
    assert res.v1_spec is None
    assert res.clarification_questions[0].reason == "unconfirmed_critical"


def test_constraint_confirmed_downgrades_to_valid_v1_with_provenance():
    doc = _low_conf_constraint(confidence=0.45, confirmed=True)
    res = downgrade_v2_to_v1(doc)
    assert res.ok is True
    assert res.status == "downgraded"
    v1 = res.v1_spec
    structural, sem = validate_spec(v1)
    assert structural == []
    assert sem.errors == [], [str(e) for e in sem.errors]
    min_wall = next(c for c in v1["constraints"] if c["id"] == "min_wall")
    assert min_wall["source"] == "user"
    assert min_wall["confirmed"] is True
    for k in ("confidence", "estimated", "evidence_ref", "estimate_note"):
        assert k not in min_wall
    prov = next(
        a for a in v1["assumptions"] if "图生估算溯源" in a["text"] and "min_wall" in a["affects"]
    )
    assert "约束 min_wall" in prov["text"]
    assert "confidence=0.45" in prov["text"]
    assert "evidence_ref=E1" in prov["text"]
    assert "source=user/confirmed=true" in prov["text"]
    assert "$.constraints[min_wall].source" in _dropped_paths(res)
    assert "$.constraints[min_wall].confidence" in _dropped_paths(res)


# ===========================================================================
# 5. S13 / S14 / S16 → invalid_v2，绝不降级
# ===========================================================================
@pytest.mark.parametrize("mode", ["image", "text_and_image"])
def test_s13_missing_evidence_is_invalid_v2(mode):
    doc = _mut(_example(), lambda d: (d.update({"input_mode": mode}), d.pop("evidence")))
    assert schema_errors(doc, json.loads(v2_compat.V2_SCHEMA_PATH.read_text(encoding="utf-8"))) == []

    r = validate_v2_spec(doc)
    assert r.ok is False
    assert any(e.startswith("[S13]") for e in r.semantic_errors), r.semantic_errors
    assert r.blocks_codegen is True

    res = downgrade_v2_to_v1(doc)
    assert res.ok is False
    assert res.status == "invalid_v2"
    assert res.v1_spec is None
    assert res.blocks_codegen is True
    assert any("[S13]" in e for e in res.errors)
    assert res.dropped_v2_fields == []


def test_s14_dangling_evidence_ref_is_invalid_v2():
    doc = _mut(_example(), lambda d: _set_param(d, "length", evidence_ref="E9"))
    assert schema_errors(doc, json.loads(v2_compat.V2_SCHEMA_PATH.read_text(encoding="utf-8"))) == []
    r = validate_v2_spec(doc)
    assert any(e.startswith("[S14]") and "E9" in e for e in r.semantic_errors), r.semantic_errors
    res = downgrade_v2_to_v1(doc)
    assert res.status == "invalid_v2"
    assert res.ok is False and res.v1_spec is None and res.blocks_codegen is True
    assert any("[S14]" in e and "E9" in e for e in res.errors)


def test_s14_missing_confidence_and_evidence_ref_are_invalid_v2():
    no_conf = _mut(_example(), lambda d: _pop_param(d, "length", "confidence"))
    r = validate_v2_spec(no_conf)
    assert r.structural_errors  # 结构层 if/then 已报缺失
    assert any(e.startswith("[S14]") for e in r.semantic_errors)
    res = downgrade_v2_to_v1(no_conf)
    assert res.status == "invalid_v2" and res.v1_spec is None and res.blocks_codegen is True

    no_ref = _mut(_example(), lambda d: _pop_param(d, "length", "evidence_ref"))
    res2 = downgrade_v2_to_v1(no_ref)
    assert res2.status == "invalid_v2" and res2.v1_spec is None
    assert any("[S14]" in e for e in res2.errors)

    bad_conf = _mut(_example(), lambda d: _set_param(d, "length", confidence=1.5))
    res3 = downgrade_v2_to_v1(bad_conf)
    assert res3.status == "invalid_v2" and res3.v1_spec is None
    assert any("[S14]" in e for e in res3.errors)


def test_s14_constraint_dangling_evidence_ref_is_invalid_v2():
    doc = _low_conf_constraint(confidence=0.45, confirmed=True)
    doc = _mut(doc, lambda d: _set_constraint(d, "min_wall", evidence_ref="E7"))
    res = downgrade_v2_to_v1(doc)
    assert res.status == "invalid_v2" and res.v1_spec is None
    assert any("[S14]" in e and "E7" in e for e in res.errors)


@pytest.mark.parametrize(
    "bbox",
    [
        {"x1": 0.6, "y1": 0.2, "x2": 0.4, "y2": 0.8},  # x2 < x1
        {"x1": 0.4, "y1": 0.2, "x2": 0.4, "y2": 0.8},  # x2 == x1
        {"x1": 0.1, "y1": 0.7, "x2": 0.9, "y2": 0.3},  # y2 < y1
        {"x1": 0.1, "y1": 0.5, "x2": 0.9, "y2": 0.5},  # y2 == y1
    ],
)
def test_s16_bbox_ordering_violation_is_invalid_v2(bbox):
    doc = _mut(_example(), lambda d: _set_evidence(d, "E1", bbox_norm=bbox))
    # 顺序问题结构层合法，只有 S16 语义能拦
    assert schema_errors(doc, json.loads(v2_compat.V2_SCHEMA_PATH.read_text(encoding="utf-8"))) == []
    r = validate_v2_spec(doc)
    assert any(e.startswith("[S16]") and "E1" in e for e in r.semantic_errors), r.semantic_errors
    res = downgrade_v2_to_v1(doc)
    assert res.status == "invalid_v2"
    assert res.ok is False and res.v1_spec is None and res.blocks_codegen is True
    assert any("[S16]" in e for e in res.errors)


def test_s16_bbox_out_of_range_is_invalid_v2():
    doc = _mut(
        _example(),
        lambda d: _set_evidence(d, "E2", bbox_norm={"x1": 0.1, "y1": 0.1, "x2": 1.2, "y2": 0.9}),
    )
    r = validate_v2_spec(doc)
    assert r.structural_errors  # maximum 1.0 违反
    assert any(e.startswith("[S16]") and "E2" in e and "x2" in e for e in r.semantic_errors)
    res = downgrade_v2_to_v1(doc)
    assert res.status == "invalid_v2" and res.v1_spec is None
    assert any("[S16]" in e for e in res.errors)


# ===========================================================================
# 6. OpenQuestion.reason 移除 + Assumption 来源降级留痕
# ===========================================================================
def test_open_question_reason_removed_and_recorded_on_downgrade():
    doc = _mut(
        _example(),
        lambda d: _add_question(
            d,
            id="Q1",
            target_kind="parameter",
            target_id="length",
            blocking=True,
            status="open",
            reason="ambiguous",
        ),
    )
    r = validate_v2_spec(doc)
    assert r.ok is True and r.blocks_codegen is False and r.needs_clarification is False

    res = downgrade_v2_to_v1(doc)
    assert res.status == "downgraded", res.errors
    v1 = res.v1_spec
    assert v1["open_questions"][0]["id"] == "Q1"
    assert "reason" not in v1["open_questions"][0]
    dropped = next(d for d in res.dropped_v2_fields if d["path"] == "$.open_questions[Q1].reason")
    assert dropped["value"] == "ambiguous"
    structural, sem = validate_spec(v1)
    assert structural == [] and sem.errors == []


def test_assumption_source_converted_and_recorded():
    res = downgrade_v2_to_v1(_example())
    v1 = res.v1_spec
    a1 = next(a for a in v1["assumptions"] if a["id"] == "A1")
    assert a1["source"] == "ai_default"
    assert a1["text"]  # 原文保留
    dropped = next(d for d in res.dropped_v2_fields if d["path"] == "$.assumptions[A1].source")
    assert dropped["value"] == "image_estimate"


# ===========================================================================
# 7. v1 零回归 + 版本隔离
# ===========================================================================
def test_v1_zero_regression_untouched_validator_and_example():
    v1_schema = load_schema()
    assert v1_schema["$id"] == "urn:ai-design-studio:schema:part-spec:v1.0"
    assert "input_mode" not in v1_schema["properties"]
    assert "image_estimate" not in v1_schema["$defs"]["Parameter"]["properties"]["source"]["enum"]

    v1_example = _v1_example()
    assert schema_errors(v1_example) == []
    structural, sem = validate_spec(v1_example)
    assert structural == []
    assert sem.ok is True
    assert sem.errors == []
    assert sem.blocks_codegen is False
    assert v1_semantic_validate(v1_example).ok is True


def test_v1_document_is_rejected_as_invalid_v2_never_downgraded():
    res = downgrade_v2_to_v1(_v1_example())
    assert res.ok is False
    assert res.status == "invalid_v2"
    assert res.v1_spec is None
    assert res.blocks_codegen is True
    assert res.errors


def test_v2_example_still_rejected_by_v1_schema():
    errs = schema_errors(_example(), load_schema())
    assert errs
    assert any("schema_version" in e for e in errs)
