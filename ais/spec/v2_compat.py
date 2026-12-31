"""PartSpec v2.0（图生 CAD）→ v1.0 降级转换与低置信度澄清门禁（原型，纯函数）。

⚠️ 声明：本模块是确定性的协议/门禁原型（**mock evidence / 确定性单测**），
不调用任何真实 VLM，也不是真实 VLM 图生 CAD 实测（端到端图生 CAD 尚未实测）。
所有置信度、证据与估算都由调用方（或测试中的 mock 数据）提供。

独立于 v1：本文件不修改 ``ais/spec/*`` 任何现有文件，也不修改
``docs/schema/part_spec.v1.schema.json`` / ``part_spec.v2.schema.json``。
降级产出的 v1 文档必须真实通过**未改动**的 v1 ``validate_spec``。

设计要点
--------
1. ``validate_v2_spec``：
   - 结构校验：加载 ``docs/schema/part_spec.v2.schema.json``，复用
     ``ais.spec.schema.schema_errors``（jsonschema 或内置轻量校验器）。
   - 语义校验：v1 S1–S12（直接委托 ``ais.spec.semantic.semantic_validate``）
     + v2 新增 S13–S16（与 ``tests/unit/test_part_spec_v2_schema.py`` 的
     原型规则保持完全一致）：
       S13  input_mode 含 image（image / text_and_image）必须有非空 evidence[]
       S14  source == "image_estimate" 必须带 confidence(0..1) + 可解析的 evidence_ref
       S15  critical + image_estimate + confirmed=false 必须有
            open_questions(blocking=true, status=open)，且阻塞代码生成；
            **缺少问题时这里不当作硬错误**，而是记入 gate_issues 并自动补充
            澄清问题（needs_clarification=True），避免把「需要问用户」误报成
            「spec 非法」。
       S16  evidence[].bbox_norm 在 [0,1] 且 x2>x1、y2>y1
   - 低置信度门禁（核心）：
       对任何 ``source == "image_estimate"``、``confidence < confidence_threshold``
       且 ``confirmed != True`` 的 Parameter / Constraint：
         * critical 参数 / 任意未确认约束（Constraint 无 criticality，按关键处理）：
           绝不静默降级或硬生成 —— ``blocks_codegen=True``、
           ``needs_clarification=True``，并输出结构化 ``clarification_questions``。
         * secondary 参数：只记录 warning（标明 ``estimated/low_confidence``，
           不谎称已确认）与澄清建议，不阻塞降级。
       另外：**任何未确认的 critical image_estimate（即使 confidence ≥ 阈值）**
       都必须先澄清（``reason="unconfirmed_critical"``）。

2. ``downgrade_v2_to_v1``：严格硬闸 + 降级映射
   - 结构/语义错误 → ``ok=False, status="invalid_v2", v1_spec=None, blocks_codegen=True``
   - 任何阻塞性澄清项 → ``ok=False, status="needs_clarification",
     v1_spec=None, blocks_codegen=True``，输出结构化澄清问题
   - 只有全部关键估算已确认（或高置信度规则满足且无阻塞问题）才产出合法 v1：
       * ``schema_version`` → ``"1.0"``，移除 ``input_mode`` / ``evidence``
       * ``image_estimate`` 参数/约束：**已确认的**映射为
         ``source="user", confirmed=true``；**未确认的次要参数**映射为
         ``source="ai_default", confirmed=false``。
         原因：v1 语义 S11 明确禁止 ``ai_default + confirmed=true``
         （「已确认的默认值必须转成 source=user, confirmed=true」），
         而 v1 ``source`` 枚举也没有 ``image_estimate``。
       * 移除 ``confidence`` / ``estimated`` / ``evidence_ref`` / ``estimate_note``，
         并把每个条目的原值记录到 ``dropped_v2_fields``，同时在 ``assumptions``
         里追加溯源备注（affects 指向原参数/约束），**绝不静默丢弃来源信息**。
       * ``Assumption.source == "image_estimate"`` → ``"ai_default"``（并留痕）
       * 移除 ``OpenQuestion.reason``（留痕）
       * 最终断言（防御）：降级后的文档通过未改动 v1 ``validate_spec`` 的 0 错误。
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from ais.spec import validate_spec as _v1_validate_spec
from ais.spec.schema import schema_errors
from ais.spec.semantic import semantic_validate as _v1_semantic_validate

_REPO_ROOT = Path(__file__).resolve().parents[2]
V2_SCHEMA_PATH = _REPO_ROOT / "docs" / "schema" / "part_spec.v2.schema.json"

# 默认置信度阈值。
# 理由：0.80 是「可直接采信、无需再问」的下限。带尺寸标注的直接 OCR/直读通常
# ≥ 0.85–0.95；靠像素比例或透视换算出来的估算通常落在 0.5–0.75。把门槛定在
# 0.80，意味着「不是几乎确定读到的关键尺寸」都要先向用户澄清（确认后才允许
# 降级 / 生成），而不是静默硬生成。该值可按场景通过参数覆盖。
DEFAULT_CONFIDENCE_THRESHOLD = 0.80

_EPS = 1e-9
_V2_ONLY_ESTIMATE_FIELDS = ("confidence", "estimated", "evidence_ref", "estimate_note")
_DROP_FIELD_REASON = "v1.0 无此字段（v2 图生估算元数据，已写入 assumptions 溯源）"

__all__ = [
    "DEFAULT_CONFIDENCE_THRESHOLD",
    "ClarificationQuestion",
    "DowngradeResult",
    "V2ValidationResult",
    "downgrade_v2_to_v1",
    "validate_v2_spec",
]


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------
@dataclass
class ClarificationQuestion:
    """结构化澄清问题（含参数名、估算值、置信度、证据 evidence_ref、建议提问文案）。"""

    target_kind: str  # "parameter" | "constraint"
    target_id: str
    value: Any
    unit: str
    confidence: float | None
    evidence_ref: str | None
    evidence_note: str | None
    criticality: str
    reason: str  # "low_confidence" | "unconfirmed_critical" | "unconfirmed_ai_default_critical"
    suggested_question: str
    blocking: bool = True

    @property
    def name(self) -> str:
        return self.target_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "name": self.target_id,
            "value": self.value,
            "unit": self.unit,
            "confidence": self.confidence,
            "evidence_ref": self.evidence_ref,
            "evidence_note": self.evidence_note,
            "criticality": self.criticality,
            "reason": self.reason,
            "suggested_question": self.suggested_question,
            "blocking": self.blocking,
        }


@dataclass
class V2ValidationResult:
    structural_errors: list[str] = field(default_factory=list)
    semantic_errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    gate_issues: list[str] = field(default_factory=list)
    blocks_codegen: bool = False
    needs_clarification: bool = False
    clarification_questions: list[ClarificationQuestion] = field(default_factory=list)
    low_confidence_items: list[dict[str, Any]] = field(default_factory=list)

    @property
    def errors(self) -> list[str]:
        return self.structural_errors + self.semantic_errors

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class DowngradeResult:
    ok: bool
    status: str  # "downgraded" | "needs_clarification" | "invalid_v2" | "downgrade_failed"
    v1_spec: dict[str, Any] | None
    blocks_codegen: bool
    clarification_questions: list[ClarificationQuestion]
    warnings: list[str]
    errors: list[str]
    dropped_v2_fields: list[dict[str, Any]]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
@lru_cache(maxsize=1)
def _load_v2_schema() -> dict[str, Any]:
    if not V2_SCHEMA_PATH.exists():
        raise FileNotFoundError(f"PartSpec v2 schema not found: {V2_SCHEMA_PATH}")
    return json.loads(V2_SCHEMA_PATH.read_text(encoding="utf-8"))


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fmt_num(value: Any) -> str:
    if _is_number(value):
        return f"{float(value):g}"
    return str(value)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def _suggest_question(
    kind_label: str,
    ident: str,
    value: Any,
    unit: str,
    confidence: float | None,
    evidence_ref: str | None,
    evidence_note: str | None,
    reason: str,
) -> str:
    conf_txt = f"{confidence:.2f}" if confidence is not None else "未知"
    ev_txt = f"证据 {evidence_ref}" if evidence_ref else "无证据引用"
    if evidence_note:
        ev_txt += f"（{_truncate(evidence_note, 80)}）"
    val_txt = f"{_fmt_num(value)} {unit}".strip()
    if reason == "low_confidence":
        head = (
            f"{kind_label} {ident} 的图生估算值 {val_txt} 置信度偏低（{conf_txt}，低于可采信门槛），"
            "不能直接用于建模。"
        )
    elif reason == "unconfirmed_critical":
        head = f"{kind_label} {ident} 的图生估算值 {val_txt} 尚未经你确认（置信度 {conf_txt}）。"
    else:
        head = f"{kind_label} {ident} 的默认值 {val_txt} 尚未经你确认。"
    return f"{head}请对照{ev_txt}确认：该值是否为 {val_txt}？如果不是，请给出准确数值。"


# ---------------------------------------------------------------------------
# v2 extended semantics (S13–S16), consistent with
# tests/unit/test_part_spec_v2_schema.py::v2_semantic_validate
# ---------------------------------------------------------------------------
def _run_v2_extended_semantics(spec: dict[str, Any]) -> list[str]:
    errors: list[str] = []

    input_mode = spec.get("input_mode")
    evidence = spec.get("evidence")
    ev_list = [e for e in evidence if isinstance(e, dict)] if isinstance(evidence, list) else []
    ev_ids = {e.get("id") for e in ev_list if isinstance(e.get("id"), str)}

    # S13: image input requires non-empty evidence[]
    if input_mode in ("image", "text_and_image"):
        if not isinstance(evidence, list) or len(evidence) == 0:
            errors.append(f"[S13] input_mode={input_mode!r} requires a non-empty evidence[] list")

    # S14: image_estimate requires confidence (0..1) + resolvable evidence_ref
    def _check_estimate_meta(kind: str, ident: Any, item: dict[str, Any]) -> None:
        conf = item.get("confidence")
        if not _is_number(conf) or not (0.0 - _EPS <= float(conf) <= 1.0 + _EPS):
            errors.append(
                f"[S14] {kind} {ident!r}: source=image_estimate requires confidence (number in 0..1)"
            )
        ref = item.get("evidence_ref")
        if not isinstance(ref, str) or not ref:
            errors.append(f"[S14] {kind} {ident!r}: source=image_estimate requires evidence_ref")
        elif ref not in ev_ids:
            errors.append(
                f"[S14] {kind} {ident!r}: evidence_ref {ref!r} does not resolve to any evidence[].id"
            )

    for p in spec.get("parameters") or []:
        if isinstance(p, dict) and p.get("source") == "image_estimate":
            _check_estimate_meta("parameter", p.get("name"), p)
    for c in spec.get("constraints") or []:
        if isinstance(c, dict) and c.get("source") == "image_estimate":
            _check_estimate_meta("constraint", c.get("id"), c)

    # (S15 is enforced by the clarification gate in ``validate_v2_spec`` so a
    #  missing blocking open_question becomes needs_clarification rather than a
    #  hard invalid_v2 error.)

    # S16: bbox_norm in [0,1] and x2 > x1, y2 > y1
    for i, e in enumerate(ev_list):
        bbox = e.get("bbox_norm")
        if bbox is None:
            continue
        eid = e.get("id", f"evidence[{i}]")
        coords: dict[str, float] = {}
        ok_numeric = True
        for k in ("x1", "y1", "x2", "y2"):
            v = bbox.get(k) if isinstance(bbox, dict) else None
            if not _is_number(v):
                errors.append(f"[S16] evidence {eid}: bbox_norm.{k} must be a number")
                ok_numeric = False
                continue
            coords[k] = float(v)
            if not (0.0 - _EPS <= float(v) <= 1.0 + _EPS):
                errors.append(f"[S16] evidence {eid}: bbox_norm.{k}={v} outside [0, 1]")
        if ok_numeric:
            if not coords["x2"] > coords["x1"]:
                errors.append(
                    f"[S16] evidence {eid}: bbox_norm requires x2 > x1 "
                    f"(got x1={coords['x1']}, x2={coords['x2']})"
                )
            if not coords["y2"] > coords["y1"]:
                errors.append(
                    f"[S16] evidence {eid}: bbox_norm requires y2 > y1 "
                    f"(got y1={coords['y1']}, y2={coords['y2']})"
                )

    return errors


# ---------------------------------------------------------------------------
# validate_v2_spec
# ---------------------------------------------------------------------------
def validate_v2_spec(
    spec: dict[str, Any],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> V2ValidationResult:
    """Structural (v2 schema) + semantic (v1 S1–S12, v2 S13–S16) + confidence gate."""
    result = V2ValidationResult()

    if not isinstance(spec, dict):
        result.structural_errors.append("$: v2 spec must be a JSON object")
        result.blocks_codegen = True
        return result

    if not _is_number(confidence_threshold) or not (0.0 <= float(confidence_threshold) <= 1.0):
        raise ValueError(
            f"confidence_threshold must be a number in [0, 1], got {confidence_threshold!r}"
        )
    threshold = float(confidence_threshold)

    result.structural_errors = list(schema_errors(spec, _load_v2_schema()))

    base = _v1_semantic_validate(spec)
    result.semantic_errors = [f"[{e.code}] {e.path}: {e.message}" for e in base.errors]
    result.warnings = [f"[{w.code}] {w.path}: {w.message}" for w in base.warnings]
    result.semantic_errors.extend(_run_v2_extended_semantics(spec))
    # 任何结构/语义错误都阻塞代码生成（与 v2 规则原型 V2Result.add 的语义一致）
    result.blocks_codegen = bool(base.blocks_codegen) or bool(result.errors)

    evidence = spec.get("evidence")
    ev_by_id: dict[Any, dict[str, Any]] = (
        {e.get("id"): e for e in evidence if isinstance(e, dict)} if isinstance(evidence, list) else {}
    )
    questions = [q for q in (spec.get("open_questions") or []) if isinstance(q, dict)]

    def _linked_open_question(kind: str, ident: Any) -> bool:
        return any(
            q.get("target_kind") == kind
            and q.get("target_id") == ident
            and q.get("blocking") is True
            and q.get("status") == "open"
            for q in questions
        )

    def _ev_note(ev_ref: Any) -> str | None:
        if not isinstance(ev_ref, str):
            return None
        ev = ev_by_id.get(ev_ref)
        note = ev.get("note") if isinstance(ev, dict) else None
        return note if isinstance(note, str) else None

    seen_clarification: set[tuple[str, str]] = set()

    def _add_clarification(q: ClarificationQuestion) -> None:
        key = (q.target_kind, q.target_id)
        if key in seen_clarification:
            return
        seen_clarification.add(key)
        result.clarification_questions.append(q)

    # ---- Parameters: image_estimate confidence gate ------------------------
    for p in spec.get("parameters") or []:
        if not isinstance(p, dict) or p.get("source") != "image_estimate":
            continue
        name = p.get("name")
        conf = p.get("confidence")
        conf_f = float(conf) if _is_number(conf) else None
        confirmed = p.get("confirmed") is True
        is_critical = p.get("criticality") == "critical"
        is_low = conf_f is None or conf_f < threshold - _EPS

        if confirmed:
            continue

        if is_low:
            result.low_confidence_items.append(
                {
                    "target_kind": "parameter",
                    "target_id": name,
                    "value": p.get("value"),
                    "unit": p.get("unit"),
                    "confidence": conf_f,
                    "threshold": threshold,
                    "criticality": p.get("criticality"),
                    "evidence_ref": p.get("evidence_ref"),
                    "blocking": bool(is_critical),
                }
            )

        ev_ref = p.get("evidence_ref")
        ev_note = _ev_note(ev_ref)

        if is_critical:
            reason = "low_confidence" if is_low else "unconfirmed_critical"
            _add_clarification(
                ClarificationQuestion(
                    target_kind="parameter",
                    target_id=str(name),
                    value=p.get("value"),
                    unit=str(p.get("unit", "")),
                    confidence=conf_f,
                    evidence_ref=ev_ref if isinstance(ev_ref, str) else None,
                    evidence_note=ev_note,
                    criticality="critical",
                    reason=reason,
                    suggested_question=_suggest_question(
                        "参数",
                        str(name),
                        p.get("value"),
                        str(p.get("unit", "")),
                        conf_f,
                        ev_ref if isinstance(ev_ref, str) else None,
                        ev_note,
                        reason,
                    ),
                )
            )
            result.blocks_codegen = True
            result.needs_clarification = True
            if not _linked_open_question("parameter", name):
                result.gate_issues.append(
                    f"[S15] parameter {name!r}: unconfirmed critical image_estimate has no linked "
                    "open_questions(blocking=true, status=open) entry; auto-supplied clarification question"
                )
        elif is_low:
            suggestion = _suggest_question(
                "参数",
                str(name),
                p.get("value"),
                str(p.get("unit", "")),
                conf_f,
                ev_ref if isinstance(ev_ref, str) else None,
                ev_note,
                "low_confidence",
            )
            result.warnings.append(
                f"[LOW_CONFIDENCE_SECONDARY] parameter {name!r}: estimated/low_confidence "
                f"(confidence={conf_f}, threshold={threshold}) and confirmed=false; "
                f"not confirmed, non-blocking, downgraded as ai_default with trace. "
                f"澄清建议：{suggestion}"
            )
        else:
            result.warnings.append(
                f"[UNCONFIRMED_SECONDARY] parameter {name!r}: estimated (image_estimate) "
                f"confirmed=false, confidence={conf_f} >= threshold={threshold}; "
                "non-blocking, downgraded as ai_default with trace."
            )

    # ---- Constraints: image_estimate confidence gate -----------------------
    # Constraint 在 schema 中没有 criticality 字段，工程约束一律按关键处理。
    for c in spec.get("constraints") or []:
        if not isinstance(c, dict) or c.get("source") != "image_estimate":
            continue
        cid = c.get("id")
        conf = c.get("confidence")
        conf_f = float(conf) if _is_number(conf) else None
        if c.get("confirmed") is True:
            continue
        is_low = conf_f is None or conf_f < threshold - _EPS
        reason = "low_confidence" if is_low else "unconfirmed_critical"
        ev_ref = c.get("evidence_ref")
        ev_note = _ev_note(ev_ref)

        if is_low:
            result.low_confidence_items.append(
                {
                    "target_kind": "constraint",
                    "target_id": cid,
                    "value": c.get("value"),
                    "unit": c.get("unit"),
                    "confidence": conf_f,
                    "threshold": threshold,
                    "criticality": "critical",
                    "evidence_ref": ev_ref,
                    "blocking": True,
                }
            )

        _add_clarification(
            ClarificationQuestion(
                target_kind="constraint",
                target_id=str(cid),
                value=c.get("value"),
                unit=str(c.get("unit", "")),
                confidence=conf_f,
                evidence_ref=ev_ref if isinstance(ev_ref, str) else None,
                evidence_note=ev_note,
                criticality="critical",
                reason=reason,
                suggested_question=_suggest_question(
                    "约束",
                    str(cid),
                    c.get("value"),
                    str(c.get("unit", "")),
                    conf_f,
                    ev_ref if isinstance(ev_ref, str) else None,
                    ev_note,
                    reason,
                ),
            )
        )
        result.blocks_codegen = True
        result.needs_clarification = True
        if not _linked_open_question("constraint", cid):
            result.gate_issues.append(
                f"[S15] constraint {cid!r}: unconfirmed image_estimate has no linked "
                "open_questions(blocking=true, status=open) entry; auto-supplied clarification question"
            )

    # ---- Unconfirmed critical ai_default parameters (v1 S10 semantics) ----
    for p in spec.get("parameters") or []:
        if not isinstance(p, dict):
            continue
        if (
            p.get("source") == "ai_default"
            and p.get("criticality") == "critical"
            and p.get("confirmed") is False
        ):
            name = p.get("name")
            reason = "unconfirmed_ai_default_critical"
            _add_clarification(
                ClarificationQuestion(
                    target_kind="parameter",
                    target_id=str(name),
                    value=p.get("value"),
                    unit=str(p.get("unit", "")),
                    confidence=None,
                    evidence_ref=None,
                    evidence_note=None,
                    criticality="critical",
                    reason=reason,
                    suggested_question=_suggest_question(
                        "参数", str(name), p.get("value"), str(p.get("unit", "")), None, None, None, reason
                    ),
                )
            )
            result.blocks_codegen = True
            result.needs_clarification = True

    return result


# ---------------------------------------------------------------------------
# downgrade_v2_to_v1
# ---------------------------------------------------------------------------
def _next_assumption_id_factory(assumptions: list[dict[str, Any]]):
    max_id = 0
    for a in assumptions:
        if not isinstance(a, dict):
            continue
        aid = a.get("id")
        if isinstance(aid, str) and aid.startswith("A") and aid[1:].isdigit():
            max_id = max(max_id, int(aid[1:]))

    def _new_id() -> str:
        nonlocal max_id
        max_id += 1
        if max_id > 999:
            raise ValueError("no free assumption id left in A1..A999 (v1/v2 schema pattern)")
        return f"A{max_id}"

    return _new_id


def _estimate_provenance_text(
    kind_label: str,
    ident: str,
    orig: dict[str, Any],
    *,
    confirmed: bool,
    threshold: float,
) -> str:
    conf = orig.get("confidence")
    conf_txt = f"{float(conf):.2f}" if _is_number(conf) else "未知"
    ev_ref = orig.get("evidence_ref") or "无"
    note = _truncate(str(orig.get("estimate_note") or "（无 estimate_note）"), 120)
    if confirmed:
        mapping = (
            "source=user/confirmed=true（v1 语义 S11 禁止 ai_default+confirmed=true，"
            "已确认的图生估算按用户确认值记录）"
        )
    else:
        mapping = "source=ai_default/confirmed=false（次要参数，估算值未确认，不阻塞代码生成）"
    text = (
        f"图生估算溯源：{kind_label} {ident}={_fmt_num(orig.get('value'))} {orig.get('unit', '')} "
        f"原为 v2 source=image_estimate（confidence={conf_txt}，阈值={threshold:.2f}，"
        f"evidence_ref={ev_ref}，estimated={orig.get('estimated', '未给出')}）；"
        f"estimate_note={note}。降级 v1.0 后记为 {mapping}；v2 估算元数据保留于本条假设。"
    )
    return _truncate(text, 500)


def downgrade_v2_to_v1(
    v2_spec: dict[str, Any],
    *,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> DowngradeResult:
    """v2 → v1 降级：低置信度/未确认关键估算必须先澄清，绝不硬生成。"""
    validation = validate_v2_spec(v2_spec, confidence_threshold=confidence_threshold)

    # Hard gate 1: structural or semantic errors -> invalid_v2, never downgrade.
    if validation.errors:
        return DowngradeResult(
            ok=False,
            status="invalid_v2",
            v1_spec=None,
            blocks_codegen=True,
            clarification_questions=[],
            warnings=list(validation.warnings),
            errors=list(validation.errors),
            dropped_v2_fields=[],
        )

    # Hard gate 2: any blocking clarification -> needs_clarification, never downgrade.
    if validation.needs_clarification or validation.blocks_codegen:
        return DowngradeResult(
            ok=False,
            status="needs_clarification",
            v1_spec=None,
            blocks_codegen=True,
            clarification_questions=list(validation.clarification_questions),
            warnings=list(validation.warnings),
            errors=[],
            dropped_v2_fields=[],
        )

    threshold = float(confidence_threshold)
    spec = copy.deepcopy(v2_spec)
    dropped: list[dict[str, Any]] = []

    spec["schema_version"] = "1.0"
    for key, reason in (
        ("input_mode", "v1.0 schema 无顶层字段 input_mode（图生 CAD 专用）"),
        ("evidence", "v1.0 schema 无顶层字段 evidence（图生证据列表；引用关系已写入 assumptions 溯源）"),
    ):
        if key in spec:
            value = spec.pop(key)
            dropped.append({"path": f"$.{key}", "field": key, "value": value, "reason": reason})

    assumptions: list[dict[str, Any]] = spec.setdefault("assumptions", [])
    new_assumption_id = _next_assumption_id_factory(assumptions)

    # ---- Parameters ---------------------------------------------------------
    for p in spec.get("parameters") or []:
        if not isinstance(p, dict):
            continue
        name = p.get("name")
        orig = copy.deepcopy(p)
        for k in _V2_ONLY_ESTIMATE_FIELDS:
            if k in p:
                dropped.append(
                    {
                        "path": f"$.parameters[{name}].{k}",
                        "field": k,
                        "value": p.pop(k),
                        "reason": _DROP_FIELD_REASON,
                    }
                )
        if p.get("source") == "image_estimate":
            confirmed = p.get("confirmed") is True
            new_source = "user" if confirmed else "ai_default"
            dropped.append(
                {
                    "path": f"$.parameters[{name}].source",
                    "field": "source",
                    "value": "image_estimate",
                    "reason": (
                        "v1.0 Parameter.source 枚举仅 user/ai_default；"
                        + (
                            "已确认 → user（保留 confirmed=true）"
                            if confirmed
                            else "未确认次要 → ai_default（保留 confirmed=false）"
                        )
                        + "；溯源见 assumptions"
                    ),
                }
            )
            p["source"] = new_source
            assumptions.append(
                {
                    "id": new_assumption_id(),
                    "text": _estimate_provenance_text(
                        "参数", str(name), orig, confirmed=confirmed, threshold=threshold
                    ),
                    "source": "ai_default",
                    "affects": [name],
                }
            )

    # ---- Constraints --------------------------------------------------------
    for c in spec.get("constraints") or []:
        if not isinstance(c, dict):
            continue
        cid = c.get("id")
        orig = copy.deepcopy(c)
        for k in _V2_ONLY_ESTIMATE_FIELDS:
            if k in c:
                dropped.append(
                    {
                        "path": f"$.constraints[{cid}].{k}",
                        "field": k,
                        "value": c.pop(k),
                        "reason": _DROP_FIELD_REASON,
                    }
                )
        if c.get("source") == "image_estimate":
            confirmed = c.get("confirmed") is True
            new_source = "user" if confirmed else "ai_default"
            dropped.append(
                {
                    "path": f"$.constraints[{cid}].source",
                    "field": "source",
                    "value": "image_estimate",
                    "reason": (
                        "v1.0 Constraint.source 枚举仅 user/ai_default；"
                        + ("已确认 → user（保留 confirmed=true）" if confirmed else "未确认 → ai_default")
                        + "；溯源见 assumptions"
                    ),
                }
            )
            c["source"] = new_source
            assumptions.append(
                {
                    "id": new_assumption_id(),
                    "text": _estimate_provenance_text(
                        "约束", str(cid), orig, confirmed=confirmed, threshold=threshold
                    ),
                    "source": "ai_default",
                    "affects": [cid],
                }
            )

    # ---- Assumptions: image_estimate -> ai_default (keep the text) ---------
    for a in assumptions:
        if not isinstance(a, dict):
            continue
        if a.get("source") == "image_estimate":
            a["source"] = "ai_default"
            dropped.append(
                {
                    "path": f"$.assumptions[{a.get('id')}].source",
                    "field": "source",
                    "value": "image_estimate",
                    "reason": "v1.0 Assumption.source 枚举仅 user/ai_default（image_estimate 归入 ai_default，原文保留）",
                }
            )

    # ---- OpenQuestion.reason removed ---------------------------------------
    for q in spec.get("open_questions") or []:
        if isinstance(q, dict) and "reason" in q:
            dropped.append(
                {
                    "path": f"$.open_questions[{q.get('id')}].reason",
                    "field": "reason",
                    "value": q.pop("reason"),
                    "reason": "v1.0 OpenQuestion 无 reason 字段（v2 图生追问原因）",
                }
            )

    # ---- Final guard: must pass the UNTOUCHED v1 validator with 0 errors ---
    structural, sem = _v1_validate_spec(spec)
    if structural or not sem.ok:
        errors = [f"[SCHEMA_INVALID] {m}" for m in structural] + [
            f"[{e.code}] {e.path}: {e.message}" for e in sem.errors
        ]
        return DowngradeResult(
            ok=False,
            status="downgrade_failed",
            v1_spec=None,
            blocks_codegen=True,
            clarification_questions=[],
            warnings=list(validation.warnings),
            errors=errors,
            dropped_v2_fields=dropped,
        )
    if sem.blocks_codegen:
        return DowngradeResult(
            ok=False,
            status="downgrade_failed",
            v1_spec=None,
            blocks_codegen=True,
            clarification_questions=[],
            warnings=list(validation.warnings),
            errors=["[DOWNGRADE_GATE] downgraded v1 spec still blocks codegen"],
            dropped_v2_fields=dropped,
        )

    warnings = list(validation.warnings)
    warnings.extend(f"[{w.code}] {w.path}: {w.message}" for w in sem.warnings)
    warnings.append(
        "[DOWNGRADE_NOTE] image_estimate 降级规则：已确认项 → source=user/confirmed=true"
        "（v1 S11 不允许 ai_default+confirmed=true）；未确认次要项 → source=ai_default/confirmed=false；"
        "confidence/estimated/evidence_ref/estimate_note 与 evidence/input_mode 均已记入 "
        "dropped_v2_fields 并写入 assumptions 溯源，未静默丢弃。"
    )

    return DowngradeResult(
        ok=True,
        status="downgraded",
        v1_spec=spec,
        blocks_codegen=False,
        clarification_questions=[],
        warnings=warnings,
        errors=[],
        dropped_v2_fields=dropped,
    )
