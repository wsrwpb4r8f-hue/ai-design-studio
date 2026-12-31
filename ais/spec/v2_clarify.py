"""2a：PartSpec v2.0 澄清回路（用户答复解析 → 写回 v2 → 降级门禁 → 完整审计轨迹）。

⚠️ 声明：本模块与配套测试是 **mock 确定性单测**——不是真实 VLM / 真实用户交互实测。
   这里不调用任何视觉模型或外部 API；所有答复文本、置信度、证据都是确定性 mock 数据。
   用户答复解析是**规则/关键词**级别的确定性原型，不是自然语言理解模型。

设计边界
--------
- 纯函数模块，独立于 v1；复用 ``ais.spec.v2_compat``（``downgrade_v2_to_v1`` /
  ``DEFAULT_CONFIDENCE_THRESHOLD`` / ``DowngradeResult``），**不修改** v2_compat 与任何
  v1 ``ais/spec/*``、schema、drawing、demos、PROGRESS。
- 深拷贝入参，绝不就地篡改调用方传入的 ``v2_spec``。
- 安全原则：**含糊答复绝不擅自猜成已确认**。解析器只有在得到明确数值或明确确认措辞时
  才返回 ``kind="confirmed"``；其余一律 ``kind="ambiguous"`` 并给出拒绝原因，保持
  ``confirmed=False`` + ``open_questions(status="open", blocking=True)``，降级门禁继续
  返回 ``status="needs_clarification"``、``blocks_codegen=True``、``v1_spec=None``。

流程概要
--------
1. ``parse_user_clarification(raw_reply, expected_unit="mm") -> ParsedReply``
   - 明确数值答复（"100 mm" / "确认 100mm" / "就是 100" / "改为 120 mm"）→ confirmed + 数值
   - 明确确认当前估算值（"confirm" / "确认"）→ confirmed + value=None（沿用当前估算值）
   - 含糊/不确定（"差不多 100 吧" / "大概" / "不确定" / "你看着办" / "maybe" / "?" /
     空串 / 多数字冲突 "80 或 100" / 单位矛盾 "100 cm" 当期望 mm）→ ambiguous + reason
2. ``apply_clarification_reply(v2_spec, target_id, raw_reply, ...) -> ClarificationLoopResult``
   - confirmed：更新目标值（如有新数值）→ ``confirmed=True`` → 保留 image_estimate
     原溯源（source/confidence/evidence_ref 原样保留；estimate_note 追加澄清记录；
     assumptions 追加一条 source="user" 的澄清留痕）→ 关联 open_question 置
     ``status="resolved"``（保留原问句，写入 answer）→ 调 ``downgrade_v2_to_v1`` →
     若其他 critical 项均已确认则 ``status="downgraded"``，否则仍 ``needs_clarification``。
   - ambiguous：保持目标未确认、open_question 仍 open+blocking → 写审计
     ``outcome="ambiguous_blocked"`` → 调 ``downgrade_v2_to_v1``（必须仍拦截）。
   - 数值超出参数 min/max 或约束合法性（如 min_wall<=0）→ ``outcome="rejected"``，
     不写回、仍阻塞。
3. ``run_mock_clarification_session``：顺序跑多轮答复并累计完整 ``audit_log``。

关于 v1 映射取舍（显式标注）
------------------------
v1 语义 S11 规定 ``source=user`` 必须 ``confirmed=true``，且 ``ai_default + confirmed=true``
非法；v1 ``source`` 枚举又没有 ``image_estimate``。因此降级时已确认的图生估算项会被映射为
``source="user", confirmed=true``（由 ``v2_compat.downgrade_v2_to_v1`` 完成，并写入
assumptions 溯源）。本模块在 v2 侧**不改** ``source="image_estimate"``，所以 confidence /
evidence_ref / estimate_note 的原始估算溯源完整保留；用户在降级后的 v1 文档里看到的
``source=user, confirmed=true`` 是上述约束下的映射取舍，而不是把图生估算冒充成用户原话。
"""

from __future__ import annotations

import copy
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Sequence

from ais.spec.v2_compat import (
    DEFAULT_CONFIDENCE_THRESHOLD,
    DowngradeResult,
    downgrade_v2_to_v1,
)

__all__ = [
    "ParsedReply",
    "ClarificationAuditEntry",
    "ClarificationLoopResult",
    "parse_user_clarification",
    "apply_clarification_reply",
    "run_mock_clarification_session",
]

_EPS = 1e-9
_NOTE_LIMIT = 300
_ANSWER_LIMIT = 500
_ASSUMPTION_TEXT_LIMIT = 500

# ---------------------------------------------------------------------------
# 含糊措辞（保守策略：宁可再问一次，也不把含糊话当已确认）
# ---------------------------------------------------------------------------
# 中文含糊措辞按长度降序匹配，保证 reason 里报告最贴切的触发词。
_CJK_AMBIGUOUS_MARKERS: tuple[str, ...] = tuple(
    sorted(
        (
            "差不多",
            "差不太多",
            "大概",
            "大约",
            "约等于",
            "左右",
            "可能",
            "也许",
            "或许",
            "好像",
            "似乎",
            "应该",
            "估计",
            "不确定",
            "没确定",
            "未确定",
            "不清楚",
            "不知道",
            "想不起来",
            "记不清",
            "看着办",
            "你看着",
            "随便",
            "都行",
            "都可以",
            "你定",
            "你来定",
            "你决定",
            "看情况",
            "说不准",
            "不好说",
            "没想好",
            "再说",
            "貌似",
            "猜",
            "约",
            "吧",
        ),
        key=len,
        reverse=True,
    )
)

_EN_AMBIGUOUS_PHRASES: tuple[str, ...] = (
    "maybe",
    "maybe so",
    "perhaps",
    "possibly",
    "probably",
    "likely",
    "approximately",
    "approx",
    "about",
    "around",
    "roughly",
    "not sure",
    "unsure",
    "uncertain",
    "not certain",
    "don't know",
    "dont know",
    "dunno",
    "whatever",
    "up to you",
    "you decide",
    "guess",
    "i guess",
    "kind of",
    "kinda",
    "sort of",
    "sorta",
    "i think",
    "not right",
)


def _en_phrase_re(phrase: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z])" + re.escape(phrase) + r"(?![a-z])")


_EN_AMBIGUOUS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (p, _en_phrase_re(p)) for p in _EN_AMBIGUOUS_PHRASES
)

# 否定措辞（只在答复里**没有**数字时用于判定「否定但没给新值」）。
_CJK_NEGATION_MARKERS: tuple[str, ...] = (
    "不对",
    "不是",
    "不行",
    "不要",
    "错了",
    "不正确",
    "不同意",
    "别改",
    "不算",
    "拒绝",
)
_EN_NEGATION_PHRASES: tuple[str, ...] = ("no", "nope", "wrong", "incorrect", "reject", "cancel")
_EN_NEGATION_PATTERNS = tuple((p, _en_phrase_re(p)) for p in _EN_NEGATION_PHRASES)

# 明确确认当前估算值的措辞（仅在没有数字且没有含糊/否定措辞之后检查）。
_CJK_STRONG_CONFIRM_TOKENS: tuple[str, ...] = (
    "确认",
    "确定",
    "没错",
    "正确",
    "没问题",
    "同意",
    "就这个",
    "就用这个",
    "按这个",
    "照这个",
    "用这个",
)
_CJK_EXACT_CONFIRM_REPLIES: frozenset[str] = frozenset(
    {
        "确认",
        "确定",
        "可以",
        "好",
        "好的",
        "行",
        "是的",
        "对",
        "对的",
        "嗯",
        "嗯嗯",
        "没问题",
        "没错",
        "正确",
        "同意",
        "就这样",
        "就这个",
        "就用这个",
        "按这个",
        "照这个",
        "用这个",
        "确认无误",
    }
)
_EN_CONFIRM_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    _en_phrase_re(p)
    for p in ("confirm", "confirmed", "correct", "yes", "yeah", "yep", "yup", "sure", "ok", "okay", "right")
)

# ---------------------------------------------------------------------------
# 数字与单位
# ---------------------------------------------------------------------------
_UNIT_TOKENS: tuple[str, ...] = (
    "mm",
    "毫米",
    "cm",
    "厘米",
    "deg",
    "度",
    "°",
    "ratio",
    "inch",
    "英寸",
    "in",
    "m",
    "米",
)
_UNIT_RE_PART = "|".join(re.escape(u) for u in _UNIT_TOKENS)
_NUM_RE = re.compile(r"(-?\d+(?:\.\d+)?)\s*(" + _UNIT_RE_PART + r")?", re.IGNORECASE)

# 与目标单位兼容的答复单位写法（不自动做 cm/m/inch 换算，单位不一致一律先问清楚）。
_COMPATIBLE_UNITS: dict[str, frozenset[str]] = {
    "mm": frozenset({"mm", "毫米"}),
    "deg": frozenset({"deg", "度", "°"}),
    "ratio": frozenset({"ratio"}),
}

_PUNCT_STRIP_RE = re.compile(r"[\s,，.。!！;；:：、\"'“”‘’()（）\[\]{}<>《》\-—]+")


# ---------------------------------------------------------------------------
# Datatypes
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ParsedReply:
    """用户答复的确定性解析结果。``kind`` 只会是 ``"confirmed"`` 或 ``"ambiguous"``。"""

    raw_reply: str
    kind: str  # "confirmed" | "ambiguous"
    value: int | float | None  # confirmed 且给出明确数值时有值；"确认当前值" 时为 None
    reason: str
    unit: str | None = None
    matched_marker: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_reply": self.raw_reply,
            "kind": self.kind,
            "value": self.value,
            "reason": self.reason,
            "unit": self.unit,
            "matched_marker": self.matched_marker,
        }


@dataclass
class ClarificationAuditEntry:
    """一轮澄清答复的完整审计记录（旧值/新值/确认状态/原因/证据引用）。"""

    round: int
    target_kind: str
    target_id: str
    question_id: str | None
    raw_reply: str
    outcome: str  # "confirmed" | "ambiguous_blocked" | "rejected"
    old_value: Any
    new_value: Any
    old_confirmed: bool
    new_confirmed: bool
    reason: str
    evidence_ref: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "round": self.round,
            "target_kind": self.target_kind,
            "target_id": self.target_id,
            "question_id": self.question_id,
            "raw_reply": self.raw_reply,
            "outcome": self.outcome,
            "old_value": self.old_value,
            "new_value": self.new_value,
            "old_confirmed": self.old_confirmed,
            "new_confirmed": self.new_confirmed,
            "reason": self.reason,
            "evidence_ref": self.evidence_ref,
        }


@dataclass
class ClarificationLoopResult:
    """一次澄清答复写回后的结果：新 v2 spec、降级结果、审计日志、已完成轮数。"""

    v2_spec: dict[str, Any]
    downgrade_result: DowngradeResult
    audit_log: list[ClarificationAuditEntry] = field(default_factory=list)
    rounds: int = 0

    def to_dict(self) -> dict[str, Any]:
        dr = self.downgrade_result
        return {
            "rounds": self.rounds,
            "downgrade_status": dr.status,
            "downgrade_ok": dr.ok,
            "blocks_codegen": dr.blocks_codegen,
            "v1_spec_present": dr.v1_spec is not None,
            "audit_log": [e.to_dict() for e in self.audit_log],
        }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _json_number(value: float) -> int | float:
    """整数值归一化为 int（120.0→120），其余保留 float。"""
    f = float(value)
    if f.is_integer():
        return int(f)
    return f


def _fmt_num(value: Any) -> str:
    if _is_number(value):
        return f"{float(value):g}"
    return str(value)


def _short(text: str, limit: int = 60) -> str:
    clean = re.sub(r"\s+", " ", text).strip()
    if len(clean) <= limit:
        return clean
    return clean[: max(0, limit - 1)] + "…"


def _normalize_reply(raw_reply: Any) -> str:
    raw = "" if raw_reply is None else str(raw_reply)
    # NFKC 把全角数字/标点归一化为半角（０→0，？→?，㎜→mm）。
    return unicodedata.normalize("NFKC", raw).strip().lower()


def _strip_punct(text: str) -> str:
    return _PUNCT_STRIP_RE.sub("", text)


def _merge_note(old_note: Any, addition: str, limit: int = _NOTE_LIMIT) -> str:
    """把澄清记录追加进 estimate_note，同时尽量保住原估算依据，总长不超过 schema 上限。"""
    addition = addition[:limit]
    old = old_note.strip() if isinstance(old_note, str) else ""
    if not old:
        return addition
    sep = "；"
    room = limit - len(addition) - len(sep)
    if room <= 1:
        return addition[:limit]
    if len(old) <= room:
        return old + sep + addition
    return old[: room - 1] + "…" + sep + addition


# ---------------------------------------------------------------------------
# 1. parse_user_clarification
# ---------------------------------------------------------------------------
def parse_user_clarification(raw_reply: str, *, expected_unit: str = "mm") -> ParsedReply:
    """把用户答复确定性解析为 "confirmed" 或 "ambiguous"（绝不猜测已确认）。"""
    raw = "" if raw_reply is None else str(raw_reply)
    norm = _normalize_reply(raw_reply)
    unit_expect = (expected_unit or "mm").strip().lower()

    # (1) 空串 / 只有标点问号
    if not norm:
        return ParsedReply(raw, "ambiguous", None, "empty_reply: 答复为空，不能当作已确认")
    if not any(ch.isalnum() for ch in norm):
        return ParsedReply(raw, "ambiguous", None, "question_only: 答复只有标点/问号，没有明确数值或确认")

    # (2) 含糊措辞优先检查（先于数字解析！"差不多 100 吧" 不能被读成确认 100）
    if "?" in norm:
        return ParsedReply(
            raw, "ambiguous", None, "uncertain_phrasing: 答复带问号「?」，像在反问而非确认", None, "?"
        )
    if "~" in norm:
        return ParsedReply(
            raw, "ambiguous", None, "uncertain_phrasing: 答复含约数符号「~」，不是明确数值", None, "~"
        )
    for marker in _CJK_AMBIGUOUS_MARKERS:
        if marker in norm:
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"uncertain_phrasing: 含含糊措辞「{marker}」，绝不能擅自当作已确认",
                None,
                marker,
            )
    for phrase, pat in _EN_AMBIGUOUS_PATTERNS:
        if pat.search(norm):
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"uncertain_phrasing: 含含糊措辞「{phrase}」，绝不能擅自当作已确认",
                None,
                phrase,
            )

    # (3) 数字解析
    matches = list(_NUM_RE.finditer(norm))
    if matches:
        values: list[float] = []
        units: list[str | None] = []
        for m in matches:
            values.append(float(m.group(1)))
            units.append(m.group(2).lower() if m.group(2) else None)

        distinct = sorted({v for v in values})
        if len(distinct) > 1:
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"conflicting_values: 答复含多个不同数值 {[_fmt_num(v) for v in distinct]}，"
                "无法确定唯一数值，需用户明确",
            )

        val = values[0]
        observed_unit = next((u for u in units if u), None)

        if observed_unit is not None:
            compatible = _COMPATIBLE_UNITS.get(unit_expect, frozenset({unit_expect}))
            if observed_unit not in compatible and observed_unit != unit_expect:
                return ParsedReply(
                    raw,
                    "ambiguous",
                    None,
                    f"unit_mismatch: 答复单位「{observed_unit}」与目标单位「{unit_expect}」不一致，"
                    "不自动换算，需用户用目标单位明确",
                    observed_unit,
                )

        if val < 0:
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"negative_value: 数值 {_fmt_num(val)} 无效（尺寸/约束不能为负）",
                observed_unit,
            )

        return ParsedReply(
            raw,
            "confirmed",
            _json_number(val),
            f"explicit_numeric_reply: 明确数值答复 {_fmt_num(val)} {observed_unit or unit_expect}",
            observed_unit or unit_expect,
        )

    # (4) 没有数字：先看否定，再看明确确认措辞
    for marker in _CJK_NEGATION_MARKERS:
        if marker in norm:
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"negation_without_value: 否定答复「{marker}」但没有给出明确数值或确认",
                None,
                marker,
            )
    for phrase, pat in _EN_NEGATION_PATTERNS:
        if pat.search(norm):
            return ParsedReply(
                raw,
                "ambiguous",
                None,
                f"negation_without_value: 否定答复「{phrase}」但没有给出明确数值或确认",
                None,
                phrase,
            )

    cleaned = _strip_punct(norm)
    if cleaned in _CJK_EXACT_CONFIRM_REPLIES:
        return ParsedReply(
            raw, "confirmed", None, "explicit_confirmation: 明确确认沿用当前估算值"
        )
    for token in _CJK_STRONG_CONFIRM_TOKENS:
        if token in norm:
            return ParsedReply(
                raw, "confirmed", None, "explicit_confirmation: 明确确认沿用当前估算值"
            )
    for pat in _EN_CONFIRM_PATTERNS:
        if pat.search(norm):
            return ParsedReply(
                raw, "confirmed", None, "explicit_confirmation: 明确确认沿用当前估算值"
            )

    # (5) 兜底：解析不出明确数值/确认 → 含糊拦截，绝不猜
    return ParsedReply(
        raw,
        "ambiguous",
        None,
        "unrecognized_reply: 无法从答复中解析出明确数值或确认措辞，保持未确认",
    )


# ---------------------------------------------------------------------------
# 2. Spec mutation helpers (operate on a deep copy only)
# ---------------------------------------------------------------------------
def _find_target(spec: dict[str, Any], target_kind: str, target_id: str) -> dict[str, Any]:
    if target_kind == "parameter":
        pool = spec.get("parameters") or []
    elif target_kind == "constraint":
        pool = spec.get("constraints") or []
    else:
        raise ValueError(f"target_kind must be 'parameter' or 'constraint', got {target_kind!r}")
    for item in pool:
        if isinstance(item, dict):
            key = item.get("name") if target_kind == "parameter" else item.get("id")
            if key == target_id:
                return item
    raise ValueError(f"{target_kind} {target_id!r} not found in v2 spec")


def _find_linked_question(
    spec: dict[str, Any], target_kind: str, target_id: str
) -> dict[str, Any] | None:
    questions = [q for q in (spec.get("open_questions") or []) if isinstance(q, dict)]
    for q in questions:
        if (
            q.get("target_kind") == target_kind
            and q.get("target_id") == target_id
            and q.get("status") == "open"
        ):
            return q
    for q in questions:
        if q.get("target_kind") == target_kind and q.get("target_id") == target_id:
            return q
    return None


def _next_question_id(spec: dict[str, Any]) -> str:
    max_n = 0
    for q in spec.get("open_questions") or []:
        if not isinstance(q, dict):
            continue
        qid = q.get("id")
        if isinstance(qid, str) and qid.startswith("Q") and qid[1:].isdigit():
            max_n = max(max_n, int(qid[1:]))
    if max_n >= 999:
        raise ValueError("no free open_question id left in Q1..Q999")
    return f"Q{max_n + 1}"


def _ensure_open_question(
    spec: dict[str, Any],
    target_kind: str,
    target_id: str,
    question: dict[str, Any] | None,
) -> dict[str, Any]:
    """含糊答复时确保存在 blocking+open 的关联追问。"""
    if question is None:
        kind_label = "参数" if target_kind == "parameter" else "约束"
        question = {
            "id": _next_question_id(spec),
            "target_kind": target_kind,
            "target_id": target_id,
            "question": f"{kind_label} {target_id} 的数值尚未确认（用户答复含糊），请给出准确数值。",
            "blocking": True,
            "status": "open",
            "reason": "ambiguous",
        }
        spec.setdefault("open_questions", []).append(question)
    question["status"] = "open"
    question["blocking"] = True
    return question


def _next_assumption_id(spec: dict[str, Any]) -> str:
    max_n = 0
    for a in spec.get("assumptions") or []:
        if not isinstance(a, dict):
            continue
        aid = a.get("id")
        if isinstance(aid, str) and aid.startswith("A") and aid[1:].isdigit():
            max_n = max(max_n, int(aid[1:]))
    if max_n >= 999:
        raise ValueError("no free assumption id left in A1..A999")
    return f"A{max_n + 1}"


def _validate_new_value(target_kind: str, item: dict[str, Any], value: Any) -> str | None:
    """检查用户确认的新值是否合法；合法返回 None，否则返回拒绝原因。"""
    if not _is_number(value):
        return "新值不是数值"
    v = float(value)
    if target_kind == "parameter":
        lo, hi = item.get("min"), item.get("max")
        if _is_number(lo) and v < float(lo) - _EPS:
            return f"值 {_fmt_num(v)} 低于参数 {item.get('name')} 的 min={lo}"
        if _is_number(hi) and v > float(hi) + _EPS:
            return f"值 {_fmt_num(v)} 高于参数 {item.get('name')} 的 max={hi}"
        return None
    kind = item.get("kind")
    if kind == "min_wall" and v <= 0:
        return f"min_wall 必须 > 0，收到 {_fmt_num(v)}"
    if kind == "clearance" and v < 0:
        return f"clearance 必须 >= 0，收到 {_fmt_num(v)}"
    if kind == "max_aspect_ratio" and v <= 0:
        return f"max_aspect_ratio 必须 > 0，收到 {_fmt_num(v)}"
    return None


def _append_clarification_assumption(
    spec: dict[str, Any],
    target_kind: str,
    target_id: str,
    raw_reply: str,
    old_value: Any,
    new_value: Any,
    round_num: int,
    item: dict[str, Any],
    unit: str,
) -> None:
    """在 v2 assumptions 里追加一条 source="user" 的澄清留痕（同时会被降级带进 v1）。"""
    kind_label = "参数" if target_kind == "parameter" else "约束"
    raw_short = _short(raw_reply, 80)
    src = item.get("source")
    if src == "image_estimate":
        conf = item.get("confidence")
        conf_txt = f"{float(conf):.2f}" if _is_number(conf) else "未知"
        origin = (
            f"原图生估算 {_fmt_num(old_value)} {unit}，source=image_estimate，"
            f"confidence={conf_txt}，evidence_ref={item.get('evidence_ref')}"
        )
    else:
        origin = f"原值 {_fmt_num(old_value)} {unit}，source={src}"
    text = (
        f"[用户澄清 r{round_num}] {kind_label} {target_id}：用户答复「{raw_short}」→ "
        f"确认为 {_fmt_num(new_value)} {unit}（{origin}；估算元数据保留未丢，"
        "降级 v1 时按 S11 映射为 source=user/confirmed=true）。"
    )
    if len(text) > _ASSUMPTION_TEXT_LIMIT:
        text = text[: _ASSUMPTION_TEXT_LIMIT - 1] + "…"
    spec.setdefault("assumptions", []).append(
        {
            "id": _next_assumption_id(spec),
            "text": text,
            "source": "user",
            "affects": [target_id],
        }
    )


# ---------------------------------------------------------------------------
# 3. apply_clarification_reply
# ---------------------------------------------------------------------------
def apply_clarification_reply(
    v2_spec: dict[str, Any],
    target_id: str,
    raw_reply: str,
    *,
    target_kind: str = "parameter",
    round_num: int = 1,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> ClarificationLoopResult:
    """把一轮用户答复写回 v2 副本，写审计，并重新跑降级门禁。"""
    if not isinstance(round_num, int) or isinstance(round_num, bool) or round_num < 1:
        raise ValueError(f"round_num must be an int >= 1, got {round_num!r}")
    if not isinstance(v2_spec, dict):
        raise ValueError("v2_spec must be a dict")

    spec = copy.deepcopy(v2_spec)
    raw = "" if raw_reply is None else str(raw_reply)

    item = _find_target(spec, target_kind, target_id)
    unit = str(item.get("unit") or ("mm" if target_kind == "parameter" else "mm"))
    old_value = item.get("value")
    old_confirmed = item.get("confirmed") is True
    evidence_ref = item.get("evidence_ref") if isinstance(item.get("evidence_ref"), str) else None

    question = _find_linked_question(spec, target_kind, target_id)
    question_id = question.get("id") if isinstance(question, dict) else None

    parsed = parse_user_clarification(raw, expected_unit=unit)

    audit_entry: ClarificationAuditEntry

    if parsed.kind == "confirmed":
        new_value = old_value if parsed.value is None else parsed.value
        reject_reason = _validate_new_value(target_kind, item, new_value)
        if reject_reason is not None:
            # 明确数值但非法（越界等）：不写回，保持原状态。
            if isinstance(question, dict):
                question["status"] = "open"
                question["blocking"] = True
            audit_entry = ClarificationAuditEntry(
                round=round_num,
                target_kind=target_kind,
                target_id=target_id,
                question_id=question_id,
                raw_reply=raw,
                outcome="rejected",
                old_value=old_value,
                new_value=old_value,
                old_confirmed=old_confirmed,
                new_confirmed=old_confirmed,
                reason=f"value_rejected: {reject_reason}",
                evidence_ref=evidence_ref,
            )
        else:
            item["value"] = new_value
            item["confirmed"] = True

            # 保留 image_estimate 原溯源，仅追加来自用户澄清的说明。
            if item.get("source") == "image_estimate" or "estimate_note" in item:
                addition = (
                    f"[澄清r{round_num}] 用户答复「{_short(raw, 40)}」→ 确认 "
                    f"{_fmt_num(new_value)} {unit}"
                )
                item["estimate_note"] = _merge_note(item.get("estimate_note"), addition)

            _append_clarification_assumption(
                spec,
                target_kind,
                target_id,
                raw,
                old_value,
                new_value,
                round_num,
                item,
                unit,
            )

            if isinstance(question, dict):
                question["status"] = "resolved"
                question["answer"] = raw[:_ANSWER_LIMIT]
                question_id = question.get("id")

            audit_entry = ClarificationAuditEntry(
                round=round_num,
                target_kind=target_kind,
                target_id=target_id,
                question_id=question_id,
                raw_reply=raw,
                outcome="confirmed",
                old_value=old_value,
                new_value=new_value,
                old_confirmed=old_confirmed,
                new_confirmed=True,
                reason=parsed.reason,
                evidence_ref=evidence_ref,
            )
    else:
        # 含糊/不确定：绝不改值、绝不置 confirmed=True、追问保持 open+blocking。
        question = _ensure_open_question(spec, target_kind, target_id, question)
        question_id = question.get("id")
        audit_entry = ClarificationAuditEntry(
            round=round_num,
            target_kind=target_kind,
            target_id=target_id,
            question_id=question_id,
            raw_reply=raw,
            outcome="ambiguous_blocked",
            old_value=old_value,
            new_value=old_value,
            old_confirmed=old_confirmed,
            new_confirmed=old_confirmed,
            reason=parsed.reason,
            evidence_ref=evidence_ref,
        )

    downgrade = downgrade_v2_to_v1(spec, confidence_threshold=confidence_threshold)
    return ClarificationLoopResult(
        v2_spec=spec,
        downgrade_result=downgrade,
        audit_log=[audit_entry],
        rounds=round_num,
    )


# ---------------------------------------------------------------------------
# 4. run_mock_clarification_session
# ---------------------------------------------------------------------------
def run_mock_clarification_session(
    v2_spec: dict[str, Any],
    replies: Sequence[Any],
    *,
    target_kind: str = "parameter",
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    start_round: int = 1,
) -> ClarificationLoopResult:
    """按顺序跑多轮 mock 澄清答复，累计完整 audit_log。

    每个 reply 可以是：
      - dict：{"target_id": ..., "raw_reply": ..., "target_kind": 可选}
      - (target_id, raw_reply) 二元组（使用默认 target_kind）
      - (target_kind, target_id, raw_reply) 三元组
    """
    if not isinstance(start_round, int) or isinstance(start_round, bool) or start_round < 1:
        raise ValueError(f"start_round must be an int >= 1, got {start_round!r}")

    current = copy.deepcopy(v2_spec)
    audit_log: list[ClarificationAuditEntry] = []
    rounds = start_round - 1
    last: ClarificationLoopResult | None = None

    for offset, rep in enumerate(replies):
        round_num = start_round + offset
        if isinstance(rep, dict):
            tid = rep["target_id"]
            raw = rep.get("raw_reply", rep.get("reply", ""))
            tk = rep.get("target_kind", target_kind)
        elif isinstance(rep, (tuple, list)):
            if len(rep) == 2:
                tk = target_kind
                tid, raw = rep
            elif len(rep) == 3:
                tk, tid, raw = rep
            else:
                raise ValueError(
                    "reply tuple/list must be (target_id, raw_reply) or (target_kind, target_id, raw_reply)"
                )
        else:
            raise ValueError(
                "each reply must be a dict, (target_id, raw_reply) tuple, or "
                "(target_kind, target_id, raw_reply) tuple"
            )
        res = apply_clarification_reply(
            current,
            str(tid),
            raw,
            target_kind=str(tk),
            round_num=round_num,
            confidence_threshold=confidence_threshold,
        )
        audit_log.extend(res.audit_log)
        current = res.v2_spec
        rounds = round_num
        last = res

    if last is None:
        downgrade = downgrade_v2_to_v1(current, confidence_threshold=confidence_threshold)
        return ClarificationLoopResult(
            v2_spec=current, downgrade_result=downgrade, audit_log=[], rounds=rounds
        )

    return ClarificationLoopResult(
        v2_spec=last.v2_spec,
        downgrade_result=last.downgrade_result,
        audit_log=audit_log,
        rounds=rounds,
    )
