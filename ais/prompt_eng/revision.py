"""D2-① 原始 vs 优化提示词对比保留（Prompt Revision & Diff）。

能力
----
* ``optimize_prompt(text)``：把自然语言需求抽成结构化状态，生成结构化优化提示词
  （保留原意，补齐单位 / 一般公差 / 工艺推断 / 边界条件），并给出：
  - 不可变 ``original_text``（调用方原文，一字不改）与 ``optimized_text``；
  - 字段级 diff（``field_diff``）与文本级 unified diff（``text_diff_unified``）；
  - 优化理由 ``rationale[]``、假设 ``assumptions[]``、待澄清问题
    ``clarification_questions[]``；
  - 完整度评分 ``completeness``（用户明确给出多少类需求）与置信度 ``confidence``
    （字段解析/推断/假设的平均置信度）。
* ``RevisionChain``：版本历史链表 ``rev 1 → rev 2 → ...``，每个节点带
  ``parent_revision`` / ``chain`` / ``content_hash``（SHA-256），
  ``verify_integrity()`` 可校验链条与哈希；**绝不覆盖原始文本**。

诚实边界
--------
* 默认补齐（公差 / 工艺推断 / 使用环境）一律以 ``assumed_default`` / ``inferred``
  标注并写入 ``assumptions``，不冒充用户原话；未给出的类别列入
  ``clarification_questions``。
* 纯 stdlib（difflib / hashlib / json / re），零外呼、零 LLM、零新依赖。
"""

from __future__ import annotations

import copy
import difflib
import hashlib
import json
from dataclasses import dataclass
from typing import Any

from ais.prompt_eng.errors import PromptEngError
from ais.prompt_eng.extract import extract_requirement
from ais.prompt_eng.schema import (
    ENVIRONMENT_LABELS,
    FIELD_LABELS,
    FIELD_ORDER,
    FIELD_UNITS,
    JOIN_LABELS,
    MATERIAL_FAMILY,
    MATERIAL_LABELS,
    PROCESS_LABELS,
    values_equal,
    validate_state,
)

__all__ = [
    "DEFAULT_TOLERANCE_BY_PROCESS",
    "COMPLETENESS_WEIGHTS",
    "PromptRevision",
    "RevisionChain",
    "optimize_prompt",
    "build_initial_state",
    "build_optimized_text",
    "diff_states",
    "unified_diff_text",
    "canonical_json",
]

MAX_ORIGINAL_TEXT_LEN = 8000

# 未指定公差时按工艺补齐的「一般公差」经验假设（mm，±）
DEFAULT_TOLERANCE_BY_PROCESS: dict[str, float] = {
    "cnc_milling": 0.1,
    "fdm_3d_print": 0.3,
    "sheet_metal": 0.2,
    "injection_molding": 0.1,
}

# 完整度评分权重（合计 1.0）：只统计「用户明确给出」的类别，假设/推断不计入完整度
COMPLETENESS_WEIGHTS: dict[str, float] = {
    "process": 0.15,
    "material": 0.15,
    "wall_thickness": 0.15,
    "tolerance": 0.15,
    "geometry": 0.15,
    "boundary_conditions": 0.25,
}

_GEOMETRY_FIELDS: tuple[str, ...] = (
    "outer_diameter_mm",
    "inner_diameter_mm",
    "hole_diameter_mm",
    "plate_thickness_mm",
    "mounting_holes",
)
_BOUNDARY_FIELDS: tuple[str, ...] = (
    "load_kg",
    "pressure_mpa",
    "waterproof",
    "seal_groove",
    "enclosure_openings",
    "removable",
    "permanent_join",
    "weight_target_g",
    "cost_target_cny",
    "batch_size",
    "environment",
)
CATEGORY_FIELDS: dict[str, tuple[str, ...]] = {
    "process": ("process",),
    "material": ("material",),
    "wall_thickness": ("wall_thickness_mm",),
    "tolerance": ("tolerance_mm",),
    "geometry": _GEOMETRY_FIELDS,
    "boundary_conditions": _BOUNDARY_FIELDS,
}

CLARIFICATION_BY_CATEGORY: dict[str, str] = {
    "process": "请指定制造工艺（CNC 铣削 / FDM 3D 打印 / 钣金 / 注塑）",
    "material": "请补充材料（如 6061 铝合金、304 不锈钢、PLA、PETG）",
    "wall_thickness": "请补充关键壁厚（mm）",
    "tolerance": "请补充关键尺寸公差（±mm）",
    "geometry": "请补充关键几何尺寸（外径 / 内径 / 孔径 / 板厚 / 安装孔数量）",
    "boundary_conditions": "请补充边界条件（承载 / 压力、是否防水、批量、目标成本或重量）",
}

# 视为「用户明确给出」的来源（对话补丁也算用户给出）
_USER_SOURCES = ("user", "user_patch")


def canonical_json(obj: Any) -> str:
    """规范化 JSON（sort_keys + 紧凑分隔符 + 拒 NaN/Inf），用于哈希与确定性比较。"""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _ordered_state(state: dict[str, Any]) -> dict[str, Any]:
    return {f: state[f] for f in FIELD_ORDER if f in state and state[f] is not None}


def unified_diff_text(a: str, b: str, fromfile: str = "original", tofile: str = "optimized") -> str:
    """行级 unified diff（空串表示两边完全相同）。"""
    a_lines = a.splitlines() or [""]
    b_lines = b.splitlines() or [""]
    if a_lines == b_lines:
        return ""
    return "\n".join(difflib.unified_diff(a_lines, b_lines, fromfile=fromfile, tofile=tofile, lineterm=""))


def diff_states(prev_state: dict[str, Any], new_state: dict[str, Any]) -> list[dict[str, Any]]:
    """结构化字段级 diff（按 FIELD_ORDER 顺序，只列出有变化的字段）。"""
    out: list[dict[str, Any]] = []
    for field in FIELD_ORDER:
        a = prev_state.get(field)
        b = new_state.get(field)
        if a is None and b is None:
            continue
        if a is None:
            change = "added"
        elif b is None:
            change = "removed"
        elif values_equal(a, b):
            continue
        else:
            change = "changed"
        out.append(
            {
                "field": field,
                "label": FIELD_LABELS[field],
                "unit": FIELD_UNITS.get(field),
                "before": a,
                "after": b,
                "change": change,
            }
        )
    return out


def _fmt_num(v: Any) -> str:
    return f"{float(v):g}"


def build_optimized_text(state: dict[str, Any]) -> str:
    """由结构化状态生成确定性的结构化优化提示词（中文，保留原意 + 补齐项显式呈现）。"""
    s = state
    lines: list[str] = ["【结构化优化提示词】"]
    lines.append(f"零件：{s.get('part_name') or '未命名零件'}")
    lines.append("")

    lines.append("一、工艺与材料")
    if s.get("process"):
        lines.append(f"- 制造工艺：{PROCESS_LABELS[s['process']]}（{s['process']}）")
    else:
        lines.append("- 制造工艺：未指定（待确认）")
    if s.get("material"):
        lines.append(f"- 材料：{MATERIAL_LABELS[s['material']]}（{s['material']}）")
    else:
        lines.append("- 材料：未指定（待确认）")
    if s.get("environment"):
        lines.append(f"- 使用环境：{ENVIRONMENT_LABELS[s['environment']]}（{s['environment']}）")
    lines.append(f"- 长度单位：{s.get('units', 'mm')}（统一）")
    lines.append("")

    lines.append("二、几何与精度")
    geo: list[str] = []
    if s.get("wall_thickness_mm") is not None:
        geo.append(f"- 壁厚：{_fmt_num(s['wall_thickness_mm'])} mm")
    if s.get("tolerance_mm") is not None:
        geo.append(f"- 关键尺寸公差：±{_fmt_num(s['tolerance_mm'])} mm")
    if s.get("plate_thickness_mm") is not None:
        geo.append(f"- 板厚：{_fmt_num(s['plate_thickness_mm'])} mm")
    if s.get("hole_diameter_mm") is not None:
        geo.append(f"- 孔径：{_fmt_num(s['hole_diameter_mm'])} mm")
    if s.get("mounting_holes") is not None:
        geo.append(f"- 安装孔数量：{s['mounting_holes']} 个")
    if s.get("outer_diameter_mm") is not None:
        geo.append(f"- 外径：Ø{_fmt_num(s['outer_diameter_mm'])} mm")
    if s.get("inner_diameter_mm") is not None:
        geo.append(f"- 内径：Ø{_fmt_num(s['inner_diameter_mm'])} mm")
    lines.extend(geo or ["- 未指定"])
    lines.append("")

    lines.append("三、边界条件")
    bnd: list[str] = []
    if s.get("load_kg") is not None:
        bnd.append(f"- 承载：{_fmt_num(s['load_kg'])} kg")
    if s.get("pressure_mpa") is not None:
        bnd.append(f"- 工作压力：{_fmt_num(s['pressure_mpa'])} MPa")
    if s.get("waterproof") is not None:
        bnd.append(f"- 防水要求：{'需要（密封防水）' if s['waterproof'] else '不需要'}")
    if s.get("seal_groove") is not None:
        bnd.append(f"- 密封槽：{'有' if s['seal_groove'] else '无'}")
    if s.get("enclosure_openings") is not None:
        bnd.append(f"- 外壳开口：{s['enclosure_openings']} 处")
    if s.get("removable") is not None:
        bnd.append(f"- 可拆卸：{'是' if s['removable'] else '否'}")
    if s.get("permanent_join"):
        bnd.append(f"- 永久连接方式：{JOIN_LABELS[s['permanent_join']]}")
    if s.get("weight_target_g") is not None:
        bnd.append(f"- 重量目标：≤ {_fmt_num(s['weight_target_g'])} g")
    if s.get("cost_target_cny") is not None:
        bnd.append(f"- 目标成本：≤ {_fmt_num(s['cost_target_cny'])} 元")
    if s.get("batch_size") is not None:
        bnd.append(f"- 批量：{s['batch_size']} 件")
    lines.extend(bnd or ["- 未指定"])
    return "\n".join(lines)


def build_initial_state(original_text: str) -> dict[str, Any]:
    """文本 → 结构化状态（抽取 + 显式标注的推断/默认补齐）。

    返回 ``{"state", "provenance", "rationale", "missing_length_unit"}``。
    """
    ext = extract_requirement(original_text)
    state = _ordered_state(validate_state(ext["values"]))
    provenance: dict[str, dict[str, Any]] = copy.deepcopy(ext["provenance"])
    rationale: list[str] = list(ext["rationale"])

    # 1) 工艺推断：仅当材料明确且工艺未写时推断，并标 inferred（不冒充用户原话）
    if "process" not in state and "material" in state:
        family = MATERIAL_FAMILY[state["material"]]
        inferred = "fdm_3d_print" if family == "polymer" else "cnc_milling"
        state["process"] = inferred
        reason = (
            f"原文未指定工艺，由材料「{MATERIAL_LABELS[state['material']]}」推断为"
            f" {PROCESS_LABELS[inferred]}（假设，待确认）"
        )
        provenance["process"] = {
            "source": "inferred",
            "confidence": 0.65,
            "evidence": provenance["material"]["evidence"],
            "reason": reason,
        }
        rationale.append(reason)

    # 2) 长度单位统一为 mm；如原文有未标单位的长度，显式标为假设
    if ext.get("missing_length_unit"):
        provenance["units"] = {
            "source": "assumed_default",
            "confidence": 0.5,
            "evidence": "",
            "reason": "原文部分长度未标注单位，按 mm 处理（假设，待确认）",
        }
        rationale.append("原文部分长度未标注单位，按 mm 处理（假设，待确认）")
    else:
        provenance["units"] = {
            "source": "normalized",
            "confidence": 1.0,
            "evidence": "",
            "reason": "长度单位统一为 mm",
        }
    state["units"] = "mm"

    # 3) 公差补齐：按工艺一般公差假设（仅当工艺已知）
    if "tolerance_mm" not in state and "process" in state:
        tol = DEFAULT_TOLERANCE_BY_PROCESS[state["process"]]
        state["tolerance_mm"] = tol
        reason = (
            f"原文未指定公差，按 {PROCESS_LABELS[state['process']]} 一般公差 ±{tol:g} mm 补齐"
            "（工程经验假设，待确认）"
        )
        provenance["tolerance_mm"] = {
            "source": "assumed_default",
            "confidence": 0.45,
            "evidence": "",
            "reason": reason,
        }
        rationale.append(reason)

    # 4) 边界条件补齐：若未给出任何边界条件，按室内一般环境假设补齐（显式标注）
    boundary_present = any(f in state for f in _BOUNDARY_FIELDS if f != "environment")
    if "environment" not in state and not boundary_present:
        state["environment"] = "indoor_general"
        reason = "原文未说明使用环境/载荷/防水/批量等边界条件，按室内一般环境处理（假设，待确认）"
        provenance["environment"] = {
            "source": "assumed_default",
            "confidence": 0.4,
            "evidence": "",
            "reason": reason,
        }
        rationale.append(reason)

    state = _ordered_state(validate_state(state))
    return {
        "state": state,
        "provenance": provenance,
        "rationale": rationale,
        "missing_length_unit": bool(ext.get("missing_length_unit")),
    }


def _derive_assumptions(state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for field in FIELD_ORDER:
        if field not in state:
            continue
        p = provenance.get(field)
        if not p:
            continue
        if p.get("source") in ("assumed_default", "inferred"):
            out.append(
                {
                    "field": field,
                    "label": FIELD_LABELS[field],
                    "value": copy.deepcopy(state[field]),
                    "source": p["source"],
                    "confidence": p.get("confidence"),
                    "reason": p.get("reason", ""),
                }
            )
    return out


def _category_satisfied(field_names: tuple[str, ...], state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> list[str]:
    return [
        f
        for f in field_names
        if f in state and provenance.get(f, {}).get("source") in _USER_SOURCES
    ]


def _derive_clarification(state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> list[str]:
    questions: list[str] = []
    for cat in COMPLETENESS_WEIGHTS:
        fields = CATEGORY_FIELDS[cat]
        if not _category_satisfied(fields, state, provenance):
            questions.append(CLARIFICATION_BY_CATEGORY[cat])
    return questions


def _compute_completeness(state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> tuple[float, dict[str, Any]]:
    detail: dict[str, Any] = {}
    total = 0.0
    for cat, weight in COMPLETENESS_WEIGHTS.items():
        ev = _category_satisfied(CATEGORY_FIELDS[cat], state, provenance)
        satisfied = bool(ev)
        detail[cat] = {"weight": weight, "satisfied": satisfied, "evidence_fields": ev}
        if satisfied:
            total += weight
    return round(total, 4), detail


def _compute_confidence(state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> float:
    confs = [
        float(provenance[f]["confidence"])
        for f in FIELD_ORDER
        if f in state and f in provenance
    ]
    if not confs:
        return 0.0
    return round(sum(confs) / len(confs), 4)


def _initial_field_diff(state: dict[str, Any], provenance: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for field in FIELD_ORDER:
        if field not in state:
            continue
        p = provenance.get(field, {"source": "user", "confidence": 1.0, "evidence": ""})
        source = p.get("source")
        if source in _USER_SOURCES:
            change = "extracted"
        elif source == "inferred":
            change = "inferred"
        elif source == "normalized":
            change = "normalized"
        else:
            change = "assumed_default"
        entry: dict[str, Any] = {
            "field": field,
            "label": FIELD_LABELS[field],
            "unit": FIELD_UNITS.get(field),
            "before": None,
            "after": copy.deepcopy(state[field]),
            "change": change,
            "evidence": p.get("evidence", ""),
        }
        if p.get("reason"):
            entry["reason"] = p["reason"]
        entries.append(entry)
    return entries


@dataclass(frozen=True)
class PromptRevision:
    """不可变提示词修订快照（嵌套结构以 JSON 字符串内部保存，属性返回副本）。"""

    revision: int
    parent_revision: int | None
    chain: tuple[int, ...]
    original_text: str
    root_original_text: str
    optimized_text: str
    state_json: str
    provenance_json: str
    field_diff_json: str
    rationale_json: str
    confidence: float
    completeness: float
    completeness_detail_json: str
    text_diff_unified: str
    optimized_text_diff_unified: str
    note: str
    content_hash: str

    # ---- 只读属性（每次返回全新副本，外部修改不影响快照） ----
    @property
    def state(self) -> dict[str, Any]:
        return json.loads(self.state_json)

    @property
    def provenance(self) -> dict[str, Any]:
        return json.loads(self.provenance_json)

    @property
    def field_diff(self) -> list[dict[str, Any]]:
        return json.loads(self.field_diff_json)

    @property
    def rationale(self) -> list[str]:
        return json.loads(self.rationale_json)

    @property
    def completeness_detail(self) -> dict[str, Any]:
        return json.loads(self.completeness_detail_json)

    @property
    def assumptions(self) -> list[dict[str, Any]]:
        return _derive_assumptions(self.state, self.provenance)

    @property
    def clarification_questions(self) -> list[str]:
        return _derive_clarification(self.state, self.provenance)

    def _payload(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "parent_revision": self.parent_revision,
            "chain": list(self.chain),
            "original_text": self.original_text,
            "root_original_text": self.root_original_text,
            "optimized_text": self.optimized_text,
            "state_json": self.state_json,
            "provenance_json": self.provenance_json,
            "field_diff_json": self.field_diff_json,
            "rationale_json": self.rationale_json,
            "confidence": self.confidence,
            "completeness": self.completeness,
            "completeness_detail_json": self.completeness_detail_json,
            "text_diff_unified": self.text_diff_unified,
            "optimized_text_diff_unified": self.optimized_text_diff_unified,
            "note": self.note,
        }

    def verify_hash(self) -> bool:
        calc = hashlib.sha256(canonical_json(self._payload()).encode("utf-8")).hexdigest()
        return calc == self.content_hash

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "parent_revision": self.parent_revision,
            "chain": list(self.chain),
            "original_text": self.original_text,
            "root_original_text": self.root_original_text,
            "optimized_text": self.optimized_text,
            "state": self.state,
            "provenance": self.provenance,
            "field_diff": self.field_diff,
            "rationale": self.rationale,
            "assumptions": self.assumptions,
            "clarification_questions": self.clarification_questions,
            "confidence": self.confidence,
            "completeness": self.completeness,
            "completeness_detail": self.completeness_detail,
            "text_diff_unified": self.text_diff_unified,
            "optimized_text_diff_unified": self.optimized_text_diff_unified,
            "note": self.note,
            "content_hash": self.content_hash,
        }


def _validate_original_text(original_text: Any) -> str:
    if not isinstance(original_text, str):
        raise PromptEngError("INVALID_ORIGINAL_TEXT", "original_text 必须是字符串")
    if not original_text.strip():
        raise PromptEngError("INVALID_ORIGINAL_TEXT", "original_text 不能为空")
    if len(original_text) > MAX_ORIGINAL_TEXT_LEN:
        raise PromptEngError(
            "INVALID_ORIGINAL_TEXT",
            f"original_text 过长（{len(original_text)} > {MAX_ORIGINAL_TEXT_LEN} 字符）",
            length=len(original_text),
            max_length=MAX_ORIGINAL_TEXT_LEN,
        )
    return original_text


class RevisionChain:
    """提示词修订历史链表：rev 1 → rev 2 → …（只追加，不覆盖任何历史节点）。"""

    def __init__(self, *, chain_id: str = "prompt-chain") -> None:
        self.chain_id = str(chain_id)
        self._revisions: list[PromptRevision] = []

    # ------------------------------------------------------------ 读取
    def __len__(self) -> int:
        return len(self._revisions)

    @property
    def latest(self) -> PromptRevision | None:
        return self._revisions[-1] if self._revisions else None

    @property
    def original_text(self) -> str | None:
        """链根（rev 1）的原始用户输入；永远不被后续修订覆盖。"""
        return self._revisions[0].original_text if self._revisions else None

    @property
    def history(self) -> list[int]:
        return [r.revision for r in self._revisions]

    def get(self, revision: int) -> PromptRevision:
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1 or revision > len(self._revisions):
            raise PromptEngError(
                "REVISION_NOT_FOUND",
                f"修订版本不存在：{revision!r}",
                revision=revision,
                available=self.history,
            )
        return self._revisions[revision - 1]

    def to_list(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in self._revisions]

    def diff(self, from_rev: int, to_rev: int) -> dict[str, Any]:
        a = self.get(from_rev)
        b = self.get(to_rev)
        return {
            "from_revision": from_rev,
            "to_revision": to_rev,
            "field_changes": diff_states(a.state, b.state),
            "text_unified": unified_diff_text(a.optimized_text, b.optimized_text, f"rev{from_rev}", f"rev{to_rev}"),
        }

    def verify_integrity(self) -> dict[str, Any]:
        errors: list[str] = []
        root_original = self._revisions[0].original_text if self._revisions else None
        for idx, rev in enumerate(self._revisions, start=1):
            if rev.revision != idx:
                errors.append(f"revision_sequence:{idx}:{rev.revision}")
            expected_parent = None if idx == 1 else idx - 1
            if rev.parent_revision != expected_parent:
                errors.append(f"parent_link:{idx}:{rev.parent_revision}")
            if rev.chain != tuple(range(1, idx + 1)):
                errors.append(f"chain:{idx}:{list(rev.chain)}")
            if rev.root_original_text != root_original:
                errors.append(f"root_original:{idx}")
            if idx == 1 and rev.original_text != root_original:
                errors.append("root_original_not_equal_rev1")
            if not rev.verify_hash():
                errors.append(f"hash:{idx}")
        return {
            "ok": not errors,
            "errors": errors,
            "length": len(self._revisions),
            "latest_revision": self._revisions[-1].revision if self._revisions else None,
            "root_original_preserved": bool(self._revisions) and root_original == self._revisions[0].original_text,
            "original_text": root_original,
        }

    # ------------------------------------------------------------ 写入（只追加）
    def add_revision(self, original_text: str, *, note: str = "") -> PromptRevision:
        """对新的完整原始文本做一次优化，并追加为链条下一节点（链根原文不变）。"""
        text = _validate_original_text(original_text)
        init = build_initial_state(text)
        state = init["state"]
        provenance = init["provenance"]
        rationale = init["rationale"]
        prev = self.latest
        if prev is None:
            field_diff = _initial_field_diff(state, provenance)
        else:
            field_diff = diff_states(prev.state, state)
        return self._append(
            original_text=text,
            state=state,
            provenance=provenance,
            field_diff=field_diff,
            rationale=rationale,
            note=note,
        )

    def add_state_revision(
        self,
        original_text: str,
        state: dict[str, Any],
        provenance: dict[str, dict[str, Any]],
        *,
        rationale: list[str] | None = None,
        field_diff: list[dict[str, Any]] | None = None,
        note: str = "",
    ) -> PromptRevision:
        """由调用方已合并好的结构化状态追加新修订（对话修改 / 回退使用）。"""
        text = _validate_original_text(original_text)
        new_state = _ordered_state(validate_state(state))
        new_prov = copy.deepcopy(provenance)
        prev = self.latest
        if prev is None:
            diff = field_diff if field_diff is not None else _initial_field_diff(new_state, new_prov)
        else:
            diff = field_diff if field_diff is not None else diff_states(prev.state, new_state)
        return self._append(
            original_text=text,
            state=new_state,
            provenance=new_prov,
            field_diff=diff,
            rationale=list(rationale) if rationale is not None else [],
            note=note,
        )

    def _append(
        self,
        *,
        original_text: str,
        state: dict[str, Any],
        provenance: dict[str, dict[str, Any]],
        field_diff: list[dict[str, Any]],
        rationale: list[str],
        note: str,
    ) -> PromptRevision:
        prev = self.latest
        new_rev = len(self._revisions) + 1
        optimized_text = build_optimized_text(state)
        completeness, completeness_detail = _compute_completeness(state, provenance)
        confidence = _compute_confidence(state, provenance)
        text_diff = unified_diff_text(original_text, optimized_text, "original", "optimized")
        if prev is None:
            opt_diff = ""
            root_original = original_text
            chain = (1,)
        else:
            opt_diff = unified_diff_text(prev.optimized_text, optimized_text, f"rev{prev.revision}", f"rev{new_rev}")
            root_original = prev.root_original_text
            chain = prev.chain + (new_rev,)
        provisional = PromptRevision(
            revision=new_rev,
            parent_revision=None if prev is None else prev.revision,
            chain=chain,
            original_text=original_text,
            root_original_text=root_original,
            optimized_text=optimized_text,
            state_json=canonical_json(state),
            provenance_json=canonical_json(provenance),
            field_diff_json=canonical_json(field_diff),
            rationale_json=canonical_json(rationale),
            confidence=confidence,
            completeness=completeness,
            completeness_detail_json=canonical_json(completeness_detail),
            text_diff_unified=text_diff,
            optimized_text_diff_unified=opt_diff,
            note=str(note or ""),
            content_hash="",
        )
        digest = hashlib.sha256(canonical_json(provisional._payload()).encode("utf-8")).hexdigest()
        rev = PromptRevision(**{**provisional.__dict__, "content_hash": digest})
        self._revisions.append(rev)
        return rev


def optimize_prompt(original_text: str, *, note: str = "") -> PromptRevision:
    """单次优化（等价于新建链条并写入 rev 1）。"""
    return RevisionChain().add_revision(original_text, note=note)


# 公开别名（供 dialogue.py 等包内模块复用同一套评分/假设/澄清口径）
derive_assumptions = _derive_assumptions
derive_clarification = _derive_clarification
compute_completeness = _compute_completeness
compute_confidence = _compute_confidence
ordered_state = _ordered_state
initial_field_diff = _initial_field_diff
