"""D2-④ 持续对话修改的真链路（Iterative Dialogue Revision）。

能力
----
* 多轮自然语言增量修改指令 → 结构化 ``patch``（set / remove / delta）→ 合并当前
  需求状态 → **每轮重新触发矛盾检查** → 生成「原始 / 上一版 / 新版」diff →
  记录回退点（``turn 0 = 第 1 版``，支持 ``rollback`` 到任意历史轮次）。
* 修改会引入新矛盾或属于**破坏性变更**（移除安装孔 / 删除约束字段 / 壁厚腰斩）时：
  **不覆盖当前有效状态**，返回 ``status="needs_confirmation"`` + 警告 + 确认提示 +
  ``confirmation_id``；只有 ``confirm()`` 或回复「确认」才会应用（矛盾标记为
  ``acknowledged=true`` 并保留在记录里，绝不静默吞掉）。
* 回退（``rollback`` / 「回到上一版」「回到初始版」「回到第 N 版」）**不销毁任何
  历史**：在链条末尾追加一个「回退轮次」，旧轮次与旧修订全部保留。
* 纯确定性规则解析（不是 LLM）；零外呼、零新依赖。
"""

from __future__ import annotations

import copy
import re
import unicodedata
from typing import Any, Mapping

from ais.prompt_eng.contradictions import detect_contradictions
from ais.prompt_eng.errors import PromptEngError
from ais.prompt_eng.extract import extract_requirement, normalized_text, parse_count
from ais.prompt_eng.revision import (
    RevisionChain,
    _compute_completeness,
    _compute_confidence,
    _derive_assumptions,
    _derive_clarification,
    _ordered_state,
    build_optimized_text,
    diff_states,
    unified_diff_text,
)
from ais.prompt_eng.schema import (
    FIELD_LABELS,
    FIELD_ORDER,
    JOIN_LABELS,
    MATERIAL_LABELS,
    PROCESS_LABELS,
    state_summary_line,
    validate_state,
)

__all__ = ["DialogueSession", "parse_instruction", "merge_patch", "detect_destructive"]

_CNT = r"(?:\d+|[一二两三四五六七八九十]+)"
_FLAGS = re.IGNORECASE

_CONFIRM_RE = re.compile(
    r"^(?:确认|确定|确认应用|仍然应用|仍要应用|继续应用|强制应用|确认修改|force|confirm|apply\s+anyway)[。.!！\s]*$",
    _FLAGS,
)
_CANCEL_RE = re.compile(r"^(?:取消|算了|放弃|不应用|不要了|cancel)[。.!！\s]*$", _FLAGS)
_ROLLBACK_VERSION_RE = re.compile(
    r"(?:回到|回退到|回退至|退回至|退回|恢复到|切换到)\s*第\s*(?P<v>\d+|[一二两三四五六七八九十]+)\s*(?:版|轮|次)", _FLAGS
)
_ROLLBACK_ORIG_RE = re.compile(
    r"(?:回到|回退到|回退至|退回至|退回|恢复到|重置到)\s*(?:初始版本?|最初版本?|原始状态|初始状态)|^(?:重置到初始|恢复初始|重置)$",
    _FLAGS,
)
_ROLLBACK_PREV_RE = re.compile(
    r"(?:回到|回退到|回退至|退回至|退回|恢复到|撤销|撤回)\s*(?:上一版|上一轮|上一步|上一次修改)|^(?:上一版|撤销|撤回|undo)[。.!！\s]*$",
    _FLAGS,
)

_HOLES_DELTA_RE = re.compile(
    rf"(?:去掉|删除|移除|减少|减掉|拿掉|拆掉)\s*(?P<cnt>{_CNT})\s*个?\s*(?:M\d+(?:\.\d+)?\s*)?(?:安装孔|固定孔|螺丝孔|螺纹孔)", _FLAGS
)
_HOLES_ADD_RE = re.compile(
    rf"(?:增加|加上|添加|新增|加)\s*(?P<cnt>{_CNT})\s*个?\s*(?:M\d+(?:\.\d+)?\s*)?(?:安装孔|固定孔|螺丝孔|螺纹孔)", _FLAGS
)
_HOLES_SET0_RE = re.compile(r"(?:去掉|删除|移除|不要|取消)\s*(?:所有|全部)?\s*(?:的)?\s*(?:安装孔|固定孔|螺丝孔|螺纹孔)", _FLAGS)

# 删除/放宽需求约束字段的指令（会作为破坏性变更要求确认）
_REMOVE_FIELD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (field, re.compile(pat, _FLAGS))
    for field, pat in (
        ("waterproof", r"(?:取消|去掉|删除|移除|不要|不需要|无需|不再要求|解除)\s*(?:防水要求|密封防水|防水)"),
        ("tolerance_mm", r"(?:取消|去掉|删除|移除|不要|不需要|无需|解除|不再要求)\s*(?:公差要求|公差|精度要求|精度)"),
        ("weight_target_g", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:重量目标|重量要求|重量限制|重量)"),
        ("cost_target_cny", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:成本目标|成本要求|成本限制|目标成本|预算|成本)"),
        ("batch_size", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:批量要求|批量)"),
        ("load_kg", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:承重要求|载荷要求|负载要求|承重|载荷|负载)"),
        ("pressure_mpa", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:压力要求|耐压要求|压力|耐压)"),
        ("removable", r"(?:取消|去掉|删除|移除|不要|不需要|无需|不再要求)\s*(?:可拆卸要求|可拆卸|可拆)"),
        ("permanent_join", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:焊接|一体成型|粘接)"),
        ("environment", r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:使用环境|环境要求)"),
    )
)

_SEAL_FALSE_RE = re.compile(r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:密封槽|密封圈槽|O\s*圈槽)", _FLAGS)
_OPENINGS_ZERO_RE = re.compile(r"(?:取消|去掉|删除|移除|不要|不需要|无需)\s*(?:外壳)?\s*(?:开口|出线孔|穿线孔|散热口)", _FLAGS)

_SUPPORTED_EXAMPLES: tuple[str, ...] = (
    "把壁厚改成 4 mm",
    "把公差改成 ±0.05 mm",
    "改用 CNC 6061",
    "承重改成 50 kg / 批量改成 1000 件",
    "去掉两个安装孔",
    "取消公差要求",
    "回到上一版 / 回到初始版 / 回到第 2 版",
    "确认 / 取消（有待确认修改时）",
)


def _mask_match(text: str, m: re.Match[str]) -> str:
    return text[: m.start()] + (" " * (m.end() - m.start())) + text[m.end() :]


def _fmt_field_value(field: str, value: Any) -> str:
    if value is None:
        return "未设置"
    if isinstance(value, bool):
        return "是" if value else "否"
    if field == "process":
        return PROCESS_LABELS.get(value, str(value))
    if field == "material":
        return MATERIAL_LABELS.get(value, str(value))
    if field == "permanent_join":
        return JOIN_LABELS.get(value, str(value))
    if isinstance(value, (int, float)):
        return f"{value:g}"
    return str(value)


def parse_instruction(text: str) -> dict[str, Any]:
    """把一句自然语言指令解析成结构化意图（confirm / cancel / rollback / modify / unknown）。

    ``modify`` 时 ``operations`` 为 patch 操作列表::

        {"op": "set", "field": str, "value": Any, "evidence": str, "confidence": float}
        {"op": "remove", "field": str, ...}
        {"op": "delta", "field": str, "delta": int, ...}
    """
    if not isinstance(text, str) or not text.strip():
        raise PromptEngError("INVALID_INSTRUCTION", "指令文本不能为空")
    norm = normalized_text(text).strip()

    if _CONFIRM_RE.fullmatch(norm):
        return {"intent": "confirm", "operations": [], "evidence": norm}
    if _CANCEL_RE.fullmatch(norm):
        return {"intent": "cancel", "operations": [], "evidence": norm}

    m = _ROLLBACK_VERSION_RE.search(norm)
    if m:
        v = parse_count(m.group("v"))
        return {"intent": "rollback", "target": "version", "version": v, "operations": [], "evidence": m.group(0)}
    m = _ROLLBACK_ORIG_RE.search(norm)
    if m:
        return {"intent": "rollback", "target": "original", "version": None, "operations": [], "evidence": m.group(0)}
    m = _ROLLBACK_PREV_RE.search(norm)
    if m:
        return {"intent": "rollback", "target": "previous", "version": None, "operations": [], "evidence": m.group(0)}

    ops: list[dict[str, Any]] = []
    masked = norm

    for m in list(_HOLES_DELTA_RE.finditer(masked))[:1]:
        cnt = parse_count(m.group("cnt"))
        ops.append(
            {"op": "delta", "field": "mounting_holes", "delta": -int(cnt), "evidence": m.group(0), "confidence": 0.95}
        )
        masked = _mask_match(masked, m)

    for m in list(_HOLES_ADD_RE.finditer(masked))[:1]:
        cnt = parse_count(m.group("cnt"))
        ops.append(
            {"op": "delta", "field": "mounting_holes", "delta": int(cnt), "evidence": m.group(0), "confidence": 0.95}
        )
        masked = _mask_match(masked, m)

    m = _HOLES_SET0_RE.search(masked)
    if m:
        ops.append(
            {"op": "set", "field": "mounting_holes", "value": 0, "evidence": m.group(0), "confidence": 0.95}
        )
        masked = _mask_match(masked, m)

    for field, pat in _REMOVE_FIELD_PATTERNS:
        m = pat.search(masked)
        if m:
            ops.append({"op": "remove", "field": field, "evidence": m.group(0), "confidence": 0.95})
            masked = _mask_match(masked, m)

    m = _SEAL_FALSE_RE.search(masked)
    if m:
        ops.append({"op": "set", "field": "seal_groove", "value": False, "evidence": m.group(0), "confidence": 0.95})
        masked = _mask_match(masked, m)

    m = _OPENINGS_ZERO_RE.search(masked)
    if m:
        ops.append(
            {"op": "set", "field": "enclosure_openings", "value": 0, "evidence": m.group(0), "confidence": 0.95}
        )
        masked = _mask_match(masked, m)

    ext = extract_requirement(masked)
    seen: set[str] = set()
    for field in FIELD_ORDER:
        if field not in ext["values"]:
            continue
        if field in seen:
            continue
        seen.add(field)
        prov = ext["provenance"][field]
        ops.append(
            {
                "op": "set",
                "field": field,
                "value": ext["values"][field],
                "evidence": prov.get("evidence", ""),
                "confidence": float(prov.get("confidence", 1.0)),
            }
        )

    if not ops:
        return {"intent": "unknown", "operations": [], "evidence": norm}
    return {"intent": "modify", "operations": ops, "evidence": norm}


def merge_patch(current_state: Mapping[str, Any], operations: list[dict[str, Any]]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """把 patch 操作合并到当前状态副本上（绝不改原 state），返回 (new_state, resolved_ops)。"""
    state = validate_state(dict(current_state))
    resolved: list[dict[str, Any]] = []
    for op in operations:
        field = op.get("field")
        if field not in FIELD_LABELS:
            raise PromptEngError("INVALID_INSTRUCTION", f"patch 含未知字段：{field!r}", field=field)
        kind = op.get("op")
        if kind == "set":
            value = op.get("value")
            if value is None:
                state.pop(field, None)
            else:
                state[field] = value
        elif kind == "remove":
            state.pop(field, None)
        elif kind == "delta":
            base = state.get(field) or 0
            new_val = int(base) + int(op.get("delta", 0))
            if field in ("mounting_holes", "enclosure_openings", "batch_size") and new_val < 0:
                new_val = 0
            state[field] = new_val
        else:
            raise PromptEngError("INVALID_INSTRUCTION", f"未知 patch 操作：{kind!r}", op=kind)
        new_state = validate_state(state)
        resolved.append({**op, "resolved_value": new_state.get(field)})
        state = new_state
    final = validate_state(state)
    # resolved_value 以最终状态为准（同一字段多次操作时以最后一次为准）
    for r in resolved:
        r["resolved_value"] = final.get(r["field"])
    return final, resolved


def detect_destructive(
    resolved_ops: list[dict[str, Any]], current_state: Mapping[str, Any], new_state: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """检测破坏性变更（需要用户确认后才允许应用）。"""
    flags: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def _add(code: str, field: str, message: str) -> None:
        key = (code, field)
        if key in seen:
            return
        seen.add(key)
        flags.append({"code": code, "field": field, "message": message})

    for op in resolved_ops:
        field = op.get("field")
        if field == "mounting_holes":
            old = current_state.get("mounting_holes")
            new = new_state.get("mounting_holes")
            old_n = 0 if old is None else int(old)
            new_n = 0 if new is None else int(new)
            if new_n < old_n or (old is None and new_n == 0):
                _add(
                    "REMOVES_MOUNTING_HOLES",
                    "mounting_holes",
                    f"减少/移除安装孔（{old if old is not None else '未指定'} → {new}）：可能影响装配与固定",
                )
        if field == "wall_thickness_mm" and op.get("op") == "set":
            old = current_state.get("wall_thickness_mm")
            new = new_state.get("wall_thickness_mm")
            if old is not None and new is not None and new < 0.5 * old - 1e-12:
                _add(
                    "DRASTIC_WALL_REDUCTION",
                    "wall_thickness_mm",
                    f"壁厚大幅减薄（{old:g} → {new:g} mm，降幅超过 50%）：刚强度风险显著，建议确认",
                )
        if op.get("op") == "remove" and current_state.get(field) is not None:
            _add(
                "REMOVES_REQUIREMENT_FIELD",
                field,
                f"删除约束字段「{FIELD_LABELS[field]}」（原值 {_fmt_field_value(field, current_state.get(field))}）：会放宽需求约束",
            )
    return flags


class DialogueSession:
    """多轮对话式需求修改会话（初始版本 turn 0 / 第 1 版，之后每轮递增）。"""

    def __init__(self, initial_text: str, *, session_id: str = "pe-session") -> None:
        if not isinstance(initial_text, str) or not initial_text.strip():
            raise PromptEngError("INVALID_ORIGINAL_TEXT", "初始需求文本不能为空")
        self.session_id = str(session_id)
        self.chain = RevisionChain(chain_id=self.session_id)
        self._turns: list[dict[str, Any]] = []
        self._pending: dict[str, Any] | None = None
        self._conf_seq = 0
        self._create_initial(initial_text)

    # ------------------------------------------------------------------ 基础属性
    @property
    def current_turn(self) -> int:
        return len(self._turns) - 1

    @property
    def current_record(self) -> dict[str, Any]:
        return copy.deepcopy(self._turns[-1])

    @property
    def current_state(self) -> dict[str, Any]:
        return copy.deepcopy(self._turns[-1]["state"])

    @property
    def pending_confirmation(self) -> dict[str, Any] | None:
        if self._pending is None:
            return None
        return {
            "confirmation_id": self._pending["confirmation_id"],
            "turn_base": self._pending["turn_base"],
            "text": self._pending["text"],
            "confirmation_prompt": self._pending["confirmation_prompt"],
            "contradictions": copy.deepcopy(self._pending["contradictions"]),
            "destructive": copy.deepcopy(self._pending["destructive"]),
        }

    def _contradictions_with_ack(self, state: Mapping[str, Any], ack_ids: list[str]) -> list[dict[str, Any]]:
        ack_set = set(ack_ids)
        items = detect_contradictions(state)["contradictions"]
        for c in items:
            c["acknowledged"] = c["rule_id"] in ack_set
        return items

    def _make_turn(
        self,
        *,
        turn: int,
        revision: int,
        kind: str,
        label: str,
        user_text: str,
        status: str,
        state: dict[str, Any],
        provenance: dict[str, Any],
        optimized_text: str,
        patch: list[dict[str, Any]] | None,
        destructive: list[dict[str, Any]],
        contradictions: list[dict[str, Any]],
        acknowledged_rule_ids: list[str],
        rollback_from_turn: int | None,
        rollback_target_turn: int | None,
        prev: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if prev is None:
            prev_state = {}
            prev_opt = ""
            prev_turn = None
        else:
            prev_state = prev["state"]
            prev_opt = prev["optimized_text"]
            prev_turn = prev["turn"]
        root_state = self._turns[0]["state"] if self._turns else {}
        root_opt = self._turns[0]["optimized_text"] if self._turns else ""
        completeness, completeness_detail = _compute_completeness(state, provenance)
        return {
            "turn": turn,
            "version": turn + 1,
            "revision": revision,
            "kind": kind,
            "label": label,
            "user_text": user_text,
            "status": status,
            "state": copy.deepcopy(state),
            "provenance": copy.deepcopy(provenance),
            "optimized_text": optimized_text,
            "patch": copy.deepcopy(patch),
            "destructive": copy.deepcopy(destructive),
            "contradictions": copy.deepcopy(contradictions),
            "acknowledged_rule_ids": sorted(acknowledged_rule_ids),
            "rollback_from_turn": rollback_from_turn,
            "rollback_target_turn": rollback_target_turn,
            "completeness": completeness,
            "completeness_detail": completeness_detail,
            "confidence": _compute_confidence(state, provenance),
            "assumptions": _derive_assumptions(state, provenance),
            "clarification_questions": _derive_clarification(state, provenance),
            "diff_previous_to_new": {
                "field_changes": diff_states(prev_state, state),
                "text_unified": (
                    ""
                    if prev is None
                    else unified_diff_text(prev_opt, optimized_text, f"turn{prev_turn}", f"turn{turn}")
                ),
            },
            "diff_original_to_new": {
                "field_changes": diff_states(root_state, state),
                "text_unified": unified_diff_text(root_opt, optimized_text, "original", f"turn{turn}"),
            },
        }

    def _create_initial(self, initial_text: str) -> None:
        rev = self.chain.add_revision(initial_text, note="初始需求")
        state = rev.state
        contra = self._contradictions_with_ack(state, [])
        turn = self._make_turn(
            turn=0,
            revision=rev.revision,
            kind="initial",
            label="初始版本",
            user_text=initial_text,
            status="applied",
            state=state,
            provenance=rev.provenance,
            optimized_text=rev.optimized_text,
            patch=None,
            destructive=[],
            contradictions=contra,
            acknowledged_rule_ids=[],
            rollback_from_turn=None,
            rollback_target_turn=None,
            prev=None,
        )
        # turn 0 的上一版为空状态：字段级 diff 表示从空到初始的全部字段
        turn["diff_previous_to_new"] = {
            "field_changes": diff_states({}, state),
            "text_unified": rev.text_diff_unified,
        }
        self._turns.append(turn)

    def _rollback_point(self, turn: dict[str, Any]) -> dict[str, Any]:
        return {
            "turn": turn["turn"],
            "version": turn["version"],
            "revision": turn["revision"],
            "kind": turn["kind"],
            "status": turn["status"],
            "label": turn["label"],
            "summary": state_summary_line(turn["state"]),
            "contradiction_count": len(turn["contradictions"]),
            "acknowledged_count": sum(1 for c in turn["contradictions"] if c.get("acknowledged")),
        }

    def rollback_points(self) -> list[dict[str, Any]]:
        return [self._rollback_point(t) for t in self._turns]

    # ------------------------------------------------------------------ 确认提示
    def _build_confirmation_prompt(
        self, new_unack: list[dict[str, Any]], destructive: list[dict[str, Any]], current_turn: int
    ) -> str:
        lines = [
            f"⚠️ 该修改触发 {len(new_unack)} 项矛盾 / {len(destructive)} 项破坏性变更，"
            f"当前有效状态（第 {current_turn + 1} 版）未被覆盖："
        ]
        for c in new_unack:
            lines.append(f"- [{c['severity']}] {c['title']}（{c['rule_id']}）：{c['quantitative_basis']}")
            if c.get("suggestions"):
                lines.append(f"  建议：{c['suggestions'][0]}")
        for d in destructive:
            lines.append(f"- [destructive] {d['message']}（{d['code']}）")
        lines.append("确认仍要应用吗？回复「确认」应用（矛盾将标记为已确认），或回复「取消」并先调整参数。")
        return "\n".join(lines)

    # ------------------------------------------------------------------ 应用修改
    def _apply_state_change(
        self,
        *,
        user_text: str,
        kind: str,
        label: str,
        status: str,
        state: dict[str, Any],
        provenance: dict[str, Any],
        resolved_ops: list[dict[str, Any]],
        destructive: list[dict[str, Any]],
        ack_ids: list[str],
        rationale: list[str],
        note: str,
        rollback_from_turn: int | None = None,
        rollback_target_turn: int | None = None,
    ) -> dict[str, Any]:
        new_idx = len(self._turns)
        prev = self._turns[-1]
        rev = self.chain.add_state_revision(user_text, state, provenance, rationale=rationale, note=note)
        contra = self._contradictions_with_ack(state, ack_ids)
        # 只保留仍实际存在的 rule_id 的确认记录
        present_rules = {c["rule_id"] for c in contra}
        ack_kept = sorted(r for r in ack_ids if r in present_rules)
        for c in contra:
            c["acknowledged"] = c["rule_id"] in present_rules and c["rule_id"] in set(ack_ids)
        turn = self._make_turn(
            turn=new_idx,
            revision=rev.revision,
            kind=kind,
            label=label,
            user_text=user_text,
            status=status,
            state=state,
            provenance=provenance,
            optimized_text=rev.optimized_text,
            patch=resolved_ops,
            destructive=destructive,
            contradictions=contra,
            acknowledged_rule_ids=ack_kept,
            rollback_from_turn=rollback_from_turn,
            rollback_target_turn=rollback_target_turn,
            prev=prev,
        )
        self._turns.append(turn)
        return {
            "status": status,
            "applied": True,
            "session_id": self.session_id,
            "turn": new_idx,
            "version": new_idx + 1,
            "revision": rev.revision,
            "kind": kind,
            "user_text": user_text,
            "patch": copy.deepcopy(resolved_ops),
            "destructive": copy.deepcopy(destructive),
            "state": copy.deepcopy(state),
            "optimized_text": rev.optimized_text,
            "contradictions": copy.deepcopy(contra),
            "acknowledged_rule_ids": ack_kept,
            "assumptions": rev.assumptions,
            "clarification_questions": rev.clarification_questions,
            "completeness": rev.completeness,
            "confidence": rev.confidence,
            "rationale": rev.rationale,
            "diff": {
                "previous_turn": prev["turn"],
                "previous_to_new": copy.deepcopy(turn["diff_previous_to_new"]),
                "original_to_new": copy.deepcopy(turn["diff_original_to_new"]),
            },
            "confirmation_required": False,
            "rolled_back_from_turn": rollback_from_turn,
            "rollback_from_turn": rollback_from_turn,
            "rollback_target_turn": rollback_target_turn,
            "rollback_point": self._rollback_point(turn),
        }

    # ------------------------------------------------------------------ 主入口
    def apply_message(self, text: str) -> dict[str, Any]:
        """处理一条用户消息（自然语言修改 / 确认 / 取消 / 回退）。"""
        if not isinstance(text, str) or not text.strip():
            raise PromptEngError("INVALID_INSTRUCTION", "消息文本不能为空")
        parsed = parse_instruction(text)
        intent = parsed["intent"]

        if intent == "confirm":
            if self._pending is None:
                return {
                    "status": "no_pending_confirmation",
                    "applied": False,
                    "message": "当前没有待确认的修改。",
                    "turn": self.current_turn,
                    "state": self.current_state,
                }
            return self.confirm()

        if intent == "cancel":
            if self._pending is None:
                return {
                    "status": "no_pending_confirmation",
                    "applied": False,
                    "message": "当前没有待确认的修改。",
                    "turn": self.current_turn,
                    "state": self.current_state,
                }
            return self.cancel()

        if intent == "rollback":
            self._pending = None
            target = self._resolve_rollback_target(parsed)
            return self.rollback(target)

        if intent == "unknown":
            return {
                "status": "not_understood",
                "applied": False,
                "message": "未识别出可执行的修改指令，当前状态保持不变。",
                "supported_examples": list(_SUPPORTED_EXAMPLES),
                "turn": self.current_turn,
                "version": self.current_turn + 1,
                "state": self.current_state,
                "contradictions": self.current_record["contradictions"],
            }

        # ---- modify ----
        self._pending = None  # 新的修改指令会取代之前尚未确认的请求
        current = self._turns[-1]
        cur_state = current["state"]
        cur_ack = list(current["acknowledged_rule_ids"])
        proposed_state, resolved_ops = merge_patch(cur_state, parsed["operations"])

        changes = diff_states(cur_state, proposed_state)
        if not changes:
            return {
                "status": "no_change",
                "applied": False,
                "message": "修改后的状态与当前版本一致，未生成新轮次。",
                "patch": resolved_ops,
                "turn": self.current_turn,
                "state": copy.deepcopy(cur_state),
                "contradictions": copy.deepcopy(current["contradictions"]),
            }

        proposed_prov = copy.deepcopy(current["provenance"])
        for op in resolved_ops:
            field = op["field"]
            if op["op"] == "remove":
                proposed_prov.pop(field, None)
            else:
                proposed_prov[field] = {
                    "source": "user_patch",
                    "confidence": round(float(op.get("confidence", 0.95)), 4),
                    "evidence": str(op.get("evidence", ""))[:80],
                }
            if field == "units" and op.get("value") == "mm":
                proposed_prov["units"] = {"source": "normalized", "confidence": 1.0, "evidence": ""}

        proposed_contra_all = detect_contradictions(proposed_state)["contradictions"]
        ack_set = set(cur_ack)
        new_unack = [c for c in proposed_contra_all if c["rule_id"] not in ack_set]
        destructive = detect_destructive(resolved_ops, cur_state, proposed_state)

        if new_unack or destructive:
            self._conf_seq += 1
            cid = f"conf-{self.session_id}-{self._conf_seq}"
            prompt = self._build_confirmation_prompt(new_unack, destructive, self.current_turn)
            proposed_opt = build_optimized_text(proposed_state)
            self._pending = {
                "confirmation_id": cid,
                "turn_base": self.current_turn,
                "text": text,
                "operations": copy.deepcopy(resolved_ops),
                "proposed_state": copy.deepcopy(proposed_state),
                "provenance": copy.deepcopy(proposed_prov),
                "contradictions": copy.deepcopy(new_unack),
                "destructive": copy.deepcopy(destructive),
                "confirmation_prompt": prompt,
            }
            warnings = [f"[{c['severity']}] {c['rule_id']} {c['title']}：{c['message']}" for c in new_unack] + [
                f"[destructive] {d['code']} {d['message']}" for d in destructive
            ]
            return {
                "status": "needs_confirmation",
                "applied": False,
                "confirmation_required": True,
                "confirmation_id": cid,
                "session_id": self.session_id,
                "turn": self.current_turn,
                "version": self.current_turn + 1,
                "patch": copy.deepcopy(resolved_ops),
                "proposed_state": copy.deepcopy(proposed_state),
                "contradictions": copy.deepcopy(new_unack),
                "destructive": copy.deepcopy(destructive),
                "warnings": warnings,
                "confirmation_prompt": prompt,
                "current_state": copy.deepcopy(cur_state),
                "current_contradictions": copy.deepcopy(current["contradictions"]),
                "diff_preview": {
                    "previous_to_proposed": {
                        "field_changes": diff_states(cur_state, proposed_state),
                        "text_unified": unified_diff_text(
                            current["optimized_text"], proposed_opt, f"turn{self.current_turn}", "proposed"
                        ),
                    },
                    "original_to_proposed": {
                        "field_changes": diff_states(self._turns[0]["state"], proposed_state),
                        "text_unified": unified_diff_text(self._turns[0]["optimized_text"], proposed_opt, "original", "proposed"),
                    },
                },
            }

        # 无新矛盾、无破坏性 → 直接应用
        ack_kept = [r for r in cur_ack if any(c["rule_id"] == r for c in proposed_contra_all)]
        rationale = [self._patch_rationale(resolved_ops, cur_state, proposed_state)]
        status = "applied_with_acknowledged_contradictions" if any(r for r in ack_kept) else "applied"
        new_idx = len(self._turns)
        return self._apply_state_change(
            user_text=text,
            kind="modify",
            label=f"第 {new_idx} 轮修改：{text.strip()[:30]}",
            status=status,
            state=proposed_state,
            provenance=proposed_prov,
            resolved_ops=resolved_ops,
            destructive=[],
            ack_ids=ack_kept,
            rationale=rationale,
            note=f"turn_{new_idx}_modify",
        )

    def _patch_rationale(
        self, resolved_ops: list[dict[str, Any]], cur_state: Mapping[str, Any], new_state: Mapping[str, Any]
    ) -> str:
        parts: list[str] = []
        for op in resolved_ops:
            f = op["field"]
            before = cur_state.get(f)
            after = new_state.get(f)
            label = FIELD_LABELS[f]
            if op["op"] == "delta":
                parts.append(
                    f"{label}：{_fmt_field_value(f, before)} → {_fmt_field_value(f, after)}"
                    f"（{op.get('delta'):+d}，「{op.get('evidence', '')}」）"
                )
            elif op["op"] == "remove":
                parts.append(f"删除{label}（原值 {_fmt_field_value(f, before)}，「{op.get('evidence', '')}」）")
            else:
                parts.append(
                    f"{label}：{_fmt_field_value(f, before)} → {_fmt_field_value(f, after)}（「{op.get('evidence', '')}」）"
                )
        return "对话修改：" + "；".join(parts)

    # ------------------------------------------------------------------ 确认 / 取消
    def confirm(self, confirmation_id: str | None = None) -> dict[str, Any]:
        if self._pending is None:
            raise PromptEngError("NO_PENDING_CONFIRMATION", "当前没有待确认的修改", http_status=409)
        p = self._pending
        if confirmation_id is not None and confirmation_id != p["confirmation_id"]:
            raise PromptEngError(
                "CONFIRMATION_MISMATCH",
                f"确认号不匹配：当前待确认号是 {p['confirmation_id']}",
                expected=p["confirmation_id"],
                got=confirmation_id,
            )
        if p["turn_base"] != self.current_turn:
            self._pending = None
            raise PromptEngError("STALE_CONFIRMATION", "会话状态已变化，原确认请求失效，请重新发出修改指令")
        self._pending = None
        state = p["proposed_state"]
        contra_all = detect_contradictions(state)["contradictions"]
        ack_ids = sorted({c["rule_id"] for c in contra_all})
        rationale = [self._patch_rationale(p["operations"], self._turns[-1]["state"], state)]
        if ack_ids:
            rationale.append(f"用户确认后应用；矛盾 {ack_ids} 已标记为 acknowledged（未自动修复参数）")
        new_idx = len(self._turns)
        status = "applied_with_acknowledged_contradictions" if contra_all else "applied"
        return self._apply_state_change(
            user_text=p["text"],
            kind="confirmed_forced",
            label=f"第 {new_idx} 轮修改（已确认）：{p['text'].strip()[:24]}",
            status=status,
            state=state,
            provenance=p["provenance"],
            resolved_ops=p["operations"],
            destructive=p["destructive"],
            ack_ids=ack_ids,
            rationale=rationale,
            note=f"turn_{new_idx}_confirmed",
        )

    def cancel(self, confirmation_id: str | None = None) -> dict[str, Any]:
        if self._pending is None:
            raise PromptEngError("NO_PENDING_CONFIRMATION", "当前没有待确认的修改", http_status=409)
        p = self._pending
        if confirmation_id is not None and confirmation_id != p["confirmation_id"]:
            raise PromptEngError(
                "CONFIRMATION_MISMATCH",
                f"确认号不匹配：当前待确认号是 {p['confirmation_id']}",
                expected=p["confirmation_id"],
                got=confirmation_id,
            )
        self._pending = None
        return {
            "status": "cancelled",
            "applied": False,
            "cancelled_confirmation_id": p["confirmation_id"],
            "session_id": self.session_id,
            "turn": self.current_turn,
            "version": self.current_turn + 1,
            "state": self.current_state,
            "contradictions": self.current_record["contradictions"],
            "message": "已取消待确认修改，当前有效状态保持不变。",
        }

    # ------------------------------------------------------------------ 回退
    def _resolve_rollback_target(self, parsed: Mapping[str, Any]) -> int:
        target = parsed.get("target")
        if target == "original":
            return 0
        if target == "previous":
            if self.current_turn <= 0:
                raise PromptEngError("NO_PREVIOUS_TURN", "当前已是初始版本，没有上一版可回退", http_status=409)
            return self.current_turn - 1
        if target == "version":
            v = parsed.get("version")
            if not isinstance(v, int) or v < 1:
                raise PromptEngError("INVALID_TARGET", f"非法版本号：{v!r}")
            t = v - 1
            if t >= len(self._turns):
                raise PromptEngError(
                    "TURN_NOT_FOUND",
                    f"第 {v} 版不存在（当前共 {len(self._turns)} 版）",
                    version=v,
                    available_versions=list(range(1, len(self._turns) + 1)),
                )
            return t
        raise PromptEngError("INVALID_TARGET", f"未知回退目标：{target!r}")

    def rollback(self, target_turn: int) -> dict[str, Any]:
        """一键回退到任意历史轮次（追加回退轮次，绝不销毁任何历史）。"""
        if isinstance(target_turn, bool) or not isinstance(target_turn, int):
            raise PromptEngError("INVALID_TARGET", "target_turn 必须是整数")
        if target_turn < 0 or target_turn >= len(self._turns):
            raise PromptEngError(
                "TURN_NOT_FOUND",
                f"历史轮次不存在：{target_turn}",
                target_turn=target_turn,
                available_turns=list(range(len(self._turns))),
            )
        if target_turn == self.current_turn:
            raise PromptEngError("ALREADY_AT_TURN", f"当前已经位于第 {target_turn + 1} 版，无需回退", http_status=409)
        self._pending = None
        prev_idx = self.current_turn
        target = self._turns[target_turn]
        state = copy.deepcopy(target["state"])
        provenance = copy.deepcopy(target["provenance"])
        ack_ids = list(target["acknowledged_rule_ids"])
        text = f"回退到第 {target['version']} 版（原始轮次 turn {target_turn}）"
        rationale = [f"回退到第 {target['version']} 版（turn {target_turn}）的状态；历史版本全部保留"]
        new_idx = len(self._turns)
        return self._apply_state_change(
            user_text=text,
            kind="rollback",
            label=f"回退到第 {target['version']} 版",
            status="rolled_back",
            state=state,
            provenance=provenance,
            resolved_ops=[],
            destructive=[],
            ack_ids=ack_ids,
            rationale=rationale,
            note=f"turn_{new_idx}_rollback_to_{target_turn}",
            rollback_from_turn=prev_idx,
            rollback_target_turn=target_turn,
        )

    # ------------------------------------------------------------------ 视图
    def to_dict(self) -> dict[str, Any]:
        current = self._turns[-1]
        return {
            "session_id": self.session_id,
            "current_turn": self.current_turn,
            "current_version": self.current_turn + 1,
            "state": copy.deepcopy(current["state"]),
            "optimized_text": current["optimized_text"],
            "contradictions": copy.deepcopy(current["contradictions"]),
            "assumptions": copy.deepcopy(current["assumptions"]),
            "clarification_questions": list(current["clarification_questions"]),
            "completeness": current["completeness"],
            "confidence": current["confidence"],
            "pending_confirmation": self.pending_confirmation,
            "turns": copy.deepcopy(self._turns),
            "rollback_points": self.rollback_points(),
            "revision_history": self.chain.to_list(),
            "revision_integrity": self.chain.verify_integrity(),
        }
