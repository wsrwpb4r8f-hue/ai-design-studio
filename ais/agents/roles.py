"""The 10 E1 multi-agent roles — real deterministic local implementations.

Each role is a real executable class (not an empty dict placeholder) that
calls the repository's existing pure-local functions:

==========================  =============================================  ==========================================
Role                        Tools (real calls)                             External part (honest boundary)
==========================  =============================================  ==========================================
Requirement                 ``ais.prompt_eng.extract.extract_requirement``  LLM extraction not used (deterministic regex)
Vision                      ``ais.intake.sketch.preflight_sketch``          VLM / dimension recognition = not_executed
Prompt                      ``ais.prompt_eng`` optimize / contradictions /  LLM rewrite not used (rule-based)
                            routes
Planning                    ``ais.templates.catalog.validate_params`` + DAG  LLM planner not used (rule-based DAG)
CAD                         ``ais.templates.builders.build_template`` /     build123d + OCCT (real, local)
                            ``export_step_bytes`` / ``export_stl_bytes``
Engineering                 ``ais.engineering.knowledge_base.check_metrics`` 3D FEA/CFD = not_executed (no solver)
                            + ``advanced_analysis.compute_inertia`` /
                            ``overhang_analysis``
Review                      byte-level re-verification of STEP/STL/PNG/zip   — (pure deterministic verification)
Rendering                   ``ais.export.soft_raster`` + PNG encoder +       Blender render = not_executed (probe reports
                            ``ais.render.animation`` + ``blender_export``     availability; dry-run bundle only)
                            dry-run bundle
File                        artifact manifest + SHA-256 + red-line gate     publishing/installing/spending/deleting = gated
                            (``ais.approval.gate``)                          by awaiting_confirmation
Coordinator                 DAG scheduling, retries, checkpoints, progress   deterministic rule engine
==========================  =============================================  ==========================================
"""

from __future__ import annotations

import io
import json
import math
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.agents.artifacts import ArtifactStore
from ais.agents.contracts import (
    ERR_CONFIRMATION_HANDLER_MISSING,
    ERR_CONFIRMATION_REQUIRED,
    ERR_PERMISSION_TOOL,
    ERR_RESULT_CHECK_FAILED,
    GuardrailViolation,
    DeterministicToolError,
    OrchestrationRequest,
    PlanStep,
    PlanningError,
    TaskPlan,
    _jsonable,
    canonical_json,
    sha256_hex,
)
from ais.agents.guards import ConfirmationGate, GuardConfig, PermissionPolicy

# --------------------------------------------------------------------------- #
# tool context / result
# --------------------------------------------------------------------------- #


@dataclass
class ToolContext:
    request: OrchestrationRequest
    blackboard: dict[str, Any]
    artifacts: ArtifactStore
    policy: PermissionPolicy
    run_id: str
    run_dir: Path
    clock: Callable[[], float]
    gate: ConfirmationGate
    step_id: str = ""
    confirmation: dict[str, Any] | None = None


@dataclass
class ToolResult:
    output: dict[str, Any]
    bb_patch: dict[str, Any] = field(default_factory=dict)


def _chk(cid: str, title: str, passed: bool, detail: str = "", *, reworkable: bool = False) -> dict[str, Any]:
    return {"id": cid, "title": title, "passed": bool(passed), "detail": str(detail), "reworkable": bool(reworkable)}


def _moment_values(v: Any) -> list[float]:
    """Normalise a diagonal moment tensor (dict Ixx/Iyy/Izz or list) to a float list."""
    if isinstance(v, Mapping):
        return [float(v[k]) for k in ("Ixx", "Iyy", "Izz") if k in v and isinstance(v[k], (int, float))]
    if isinstance(v, (list, tuple)):
        return [float(x) for x in v if isinstance(x, (int, float))]
    return []


def _require_bb(ctx: ToolContext, key: str, tool: str) -> Any:
    if key not in ctx.blackboard or ctx.blackboard[key] is None:
        raise DeterministicToolError(
            "MISSING_INPUT",
            f"tool {tool!r} requires blackboard key {key!r} from an earlier step",
            missing_key=key,
        )
    return ctx.blackboard[key]


class BaseAgent:
    role: str = ""
    description: str = ""
    execution_mode: str = "deterministic_local"
    external_dependencies: dict[str, Any] = {}
    TOOLS: dict[str, str] = {}

    def __init__(self) -> None:
        self._methods = {tool: getattr(self, method) for tool, method in self.TOOLS.items()}

    def tools(self) -> tuple[str, ...]:
        return tuple(self.TOOLS.keys())

    def invoke(self, tool: str, ctx: ToolContext) -> ToolResult:
        method = self._methods.get(tool)
        if method is None:
            raise GuardrailViolation(
                ERR_PERMISSION_TOOL,
                f"agent {self.role!r} has no tool named {tool!r}",
                role=self.role,
                tool=tool,
                allowed=list(self.TOOLS.keys()),
            )
        res = method(ctx)
        if isinstance(res, ToolResult):
            return res
        return ToolResult(output=dict(res), bb_patch={})

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        """Post-step result validation; empty list means pass (overridden per tool)."""
        return []

    def describe(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "description": self.description,
            "tools": list(self.TOOLS.keys()),
            "execution_mode": self.execution_mode,
            "external_dependencies": _jsonable(self.external_dependencies),
        }


# --------------------------------------------------------------------------- #
# 1) Requirement Agent
# --------------------------------------------------------------------------- #
#: keyword → template_id deterministic matching table (zh + en)
_TEMPLATE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("heatsink_fin_base", ("散热", "鳍片", "heatsink", "heat sink", "fin base", "翅片")),
    ("bearing_housing_pillow", ("轴承座", "轴承壳", "pillow", "bearing housing")),
    ("bushing_flanged", ("法兰套", "衬套", "轴套", "bushing", "flange bushing")),
    ("pulley_grooved", ("皮带轮", "滑轮", "pulley", "grooved pulley")),
    ("t_slot_block", ("t型槽", "t 型槽", "t型槽块", "t-slot", "t_slot", "槽块")),
    ("spacer_standoff", ("隔柱", "支撑柱", "垫柱", "standoff", "spacer")),
    ("ribbed_gusset_plate", ("筋板", "加强筋", "肋板", "安装板", "gusset", "ribbed plate")),
    ("enclosure_box", ("外壳", "盒子", "箱体", "机箱", "壳体", "enclosure", "box")),
    ("u_bracket", ("u形支架", "u 形支架", "u型支架", "u支架", "支架", "u-bracket", "u_bracket", "bracket")),
    ("shaft_stepped", ("阶梯轴", "轴", "shaft")),
)


def select_template(template_id: str | None, text: str) -> tuple[str | None, str]:
    """Deterministic template selection: explicit id first, else keyword match."""
    from ais.templates.catalog import template_ids

    ids = template_ids()
    if template_id:
        tid = str(template_id).strip()
        if tid in ids:
            return tid, "explicit_request.template_id"
        raise DeterministicToolError(
            "UNKNOWN_TEMPLATE",
            f"template_id {template_id!r} is not in the template catalog",
            template_id=str(template_id),
            available=list(ids),
        )
    low = (text or "").lower()
    for tid, kws in _TEMPLATE_KEYWORDS:
        for kw in kws:
            if kw.lower() in low:
                return tid, f"keyword:{kw}"
    return None, "unmatched"


class RequirementAgent(BaseAgent):
    role = "Requirement"
    description = "理解需求：从自然语言抽取结构化需求字段并确定参数化模板（本地确定性规则抽取）"
    external_dependencies = {"llm_api": "not_called_deterministic_local", "note": "no LLM API call in deterministic local mode"}
    TOOLS = {"requirement.extract": "_tool_extract"}

    def _tool_extract(self, ctx: ToolContext) -> ToolResult:
        from ais.prompt_eng.extract import extract_requirement
        from ais.templates.catalog import get_template, template_ids

        text = ctx.request.text
        if not isinstance(text, str) or not text.strip():
            raise DeterministicToolError("INVALID_REQUEST", "requirement text must be a non-empty string")
        ex = extract_requirement(text)
        values = dict(ex.get("values") or {})
        template_id, basis = select_template(ctx.request.template_id, text)
        if template_id is None:
            raise DeterministicToolError(
                "TEMPLATE_NOT_IDENTIFIED",
                "无法从需求文本确定参数化模板；请提供 template_id 或更明确的零件描述（如 散热片 / 支架 / 外壳 / 法兰衬套）",
                extracted_values=values,
                available_templates=list(template_ids()),
            )
        tmpl = get_template(template_id) or {}
        process = ctx.request.process or values.get("process") or None
        material = ctx.request.material_id or values.get("material") or None
        clarification: list[str] = []
        if ex.get("missing_length_unit"):
            clarification.append("原文长度未注明单位，已按 mm 处理，请确认单位是否为毫米")
        if not (ctx.request.params or {}):
            clarification.append("未指定具体尺寸参数，将以模板默认参数建模，请确认关键尺寸")
        if material is None:
            clarification.append("未指定材料；工程分析将使用默认参考密度 2.7 g/cm³（6061 铝）并标注假设")
        output = {
            "agent": "Requirement",
            "status": "ok",
            "execution_mode": "deterministic_local",
            "llm_used": False,
            "requirement": {
                "values": values,
                "provenance": dict(ex.get("provenance") or {}),
                "rationale": list(ex.get("rationale") or []),
                "missing_length_unit": bool(ex.get("missing_length_unit")),
            },
            "template_id": template_id,
            "template_name": tmpl.get("name"),
            "template_match_basis": basis,
            "requested_params": dict(ctx.request.params or {}),
            "process": process,
            "material": material,
            "clarification_questions": clarification,
            "honest_note": "需求字段由 ais.prompt_eng.extract 规则+正则确定性抽取；未调用 LLM，不臆造未出现的字段。",
        }
        patch = {
            "template_id": template_id,
            "template_name": tmpl.get("name"),
            "process": process,
            "material": material,
            "requirement_values": values,
            "requested_params": dict(ctx.request.params or {}),
            "requirement_template_basis": basis,
        }
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        from ais.templates.catalog import template_ids

        req = output.get("requirement") or {}
        values = req.get("values")
        provenance = req.get("provenance") or {}
        return [
            _chk("values_dict", "需求字段为结构化字典", isinstance(values, dict)),
            _chk("template_known", "模板存在于模板库", output.get("template_id") in template_ids(), str(output.get("template_id"))),
            _chk("template_name", "模板名称非空", bool(output.get("template_name"))),
            _chk("provenance_consistent", "字段来源置信度与抽取字段一致", set(provenance) == set(values or {})),
            _chk("llm_not_called", "未调用 LLM（诚实标注）", output.get("llm_used") is False),
        ]


# --------------------------------------------------------------------------- #
# 2) Vision Agent
# --------------------------------------------------------------------------- #
class VisionAgent(BaseAgent):
    role = "Vision"
    description = "分析图片和草图：对上传草图做本地确定性质量预检（尺寸/清晰度/空白/对比度），不做尺寸识别"
    external_dependencies = {
        "vlm": "not_connected_in_deterministic_local_mode",
        "dimension_recognition": "not_implemented",
    }
    TOOLS = {"vision.sketch_preflight": "_tool_preflight"}

    def _tool_preflight(self, ctx: ToolContext) -> ToolResult:
        raw = ctx.request.image_bytes
        if raw is None:
            output = {
                "agent": "Vision",
                "status": "not_executed",
                "reason": "no_image_input",
                "dimension_recognition_performed": False,
                "vlm_invoked": False,
                "geometry_generated": False,
                "honest_note": "本次请求未提供草图/图片输入，Vision Agent 未做图像分析；不会伪造识别结果。",
            }
            return ToolResult(output=output, bb_patch={"vision": {"status": "not_executed", "reason": "no_image_input"}})

        from ais.intake.errors import IntakeError
        from ais.intake.sketch import preflight_sketch

        try:
            res = preflight_sketch(
                bytes(raw),
                filename=ctx.request.image_filename,
                content_type=ctx.request.image_content_type,
            )
        except IntakeError as exc:
            details = dict(getattr(exc, "details", {}) or {})
            raise DeterministicToolError(str(getattr(exc, "code", "INTAKE_ERROR")), str(getattr(exc, "message", str(exc))), **details) from None

        file_info = dict(res.get("file") or {})
        resolution = dict(res.get("resolution") or {})
        quality = dict(res.get("quality") or {})
        dim = dict(res.get("dimension_recognition") or {})
        output = {
            "agent": "Vision",
            "status": "ok",
            "image": {
                "filename": file_info.get("filename"),
                "content_type": file_info.get("content_type"),
                "size_bytes": file_info.get("size_bytes"),
                "sha256": file_info.get("sha256"),
                "magic_signature": file_info.get("magic_signature"),
                "magic_verified": file_info.get("magic_verified"),
            },
            "resolution": resolution,
            "quality": {
                "status": quality.get("status"),
                "backend": quality.get("backend"),
                "verdict": quality.get("verdict"),
                "mean_luma": quality.get("mean_luma"),
                "std_luma": quality.get("std_luma"),
                "ink_ratio": quality.get("ink_ratio"),
                "laplacian_variance": quality.get("laplacian_variance"),
                "issues": quality.get("issues"),
            },
            "warnings": list(res.get("warnings") or []),
            "has_warnings": bool(res.get("has_warnings")),
            "clarification_questions": list((res.get("clarification") or {}).get("questions") or []),
            "dimension_recognition": {
                "executed": bool(dim.get("executed")),
                "backend_connected": bool(dim.get("backend_connected")),
                "reason": dim.get("reason"),
            },
            "vlm_connected": bool(res.get("vlm_connected")),
            "geometry_generated": bool(res.get("geometry_generated")),
            "honest_note": "本地确定性草图质量预检（分辨率/亮度/对比度/空白阈值）；尺寸与文字识别、VLM 视觉分析在本模式未执行。",
        }
        patch = {
            "vision": {
                "status": "ok",
                "image_sha256": file_info.get("sha256"),
                "width_px": resolution.get("width_px"),
                "height_px": resolution.get("height_px"),
                "quality_verdict": quality.get("verdict"),
                "warning_count": len(output["warnings"]),
                "dimension_recognition_executed": False,
                "vlm_invoked": False,
            }
        }
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        status = output.get("status")
        checks = [_chk("status_known", "Vision 状态为 ok 或 not_executed", status in ("ok", "not_executed"), str(status))]
        if status == "ok":
            res = output.get("resolution") or {}
            img = output.get("image") or {}
            w, h = res.get("width_px") or 0, res.get("height_px") or 0
            expected_sha = sha256_hex(bytes(ctx.request.image_bytes or b""))
            checks += [
                _chk("resolution_valid", "图像分辨率有效 (>=64px)", w >= 64 and h >= 64, f"{w}x{h}"),
                _chk("input_sha_match", "预检图像 SHA-256 与输入字节一致", img.get("sha256") == expected_sha),
                _chk("no_fake_dimension_ocr", "未伪造尺寸/文字识别结果", (output.get("dimension_recognition") or {}).get("executed") is False),
                _chk("no_fake_vlm", "未伪造 VLM 调用", output.get("vlm_connected") is False and output.get("geometry_generated") is False),
            ]
        else:
            checks.append(_chk("honest_not_executed", "无图片输入时诚实标记 not_executed", output.get("reason") == "no_image_input"))
        return checks


# --------------------------------------------------------------------------- #
# 3) Prompt Agent
# --------------------------------------------------------------------------- #
class PromptAgent(BaseAgent):
    role = "Prompt"
    description = "优化设计提示词：结构化优化/字段 diff/假设标注、18 条矛盾规则检查、透明路线推荐（D2 模块）"
    external_dependencies = {"llm_api": "not_called_rule_based"}
    TOOLS = {
        "prompt.optimize": "_tool_optimize",
        "prompt.contradictions": "_tool_contradictions",
        "prompt.routes": "_tool_routes",
    }

    def _tool_optimize(self, ctx: ToolContext) -> ToolResult:
        from ais.prompt_eng.revision import optimize_prompt

        rev = optimize_prompt(ctx.request.text)
        verified = bool(rev.verify_hash())
        output = {
            "agent": "Prompt",
            "status": "ok",
            "execution_mode": "deterministic_local",
            "llm_used": False,
            "revision": rev.revision,
            "original_text_preserved": rev.original_text == ctx.request.text,
            "optimized_text": rev.optimized_text,
            "state": rev.state,
            "assumptions": rev.assumptions,
            "clarification_questions": rev.clarification_questions,
            "field_diff": rev.field_diff,
            "completeness": float(rev.completeness),
            "confidence": float(rev.confidence),
            "content_hash": rev.content_hash,
            "hash_verified": verified,
            "rule_based": True,
        }
        patch = {
            "prompt_state": rev.state,
            "prompt_content_hash": rev.content_hash,
            "prompt_optimized_text": rev.optimized_text,
            "prompt_original_text": rev.original_text,
            "prompt_hash_verified": verified,
            "prompt_original_preserved": rev.original_text == ctx.request.text,
            "prompt_completeness": float(rev.completeness),
        }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_contradictions(self, ctx: ToolContext) -> ToolResult:
        from ais.prompt_eng.contradictions import detect_contradictions

        state = _require_bb(ctx, "prompt_state", "prompt.contradictions")
        res = detect_contradictions(state)
        output = {
            "agent": "Prompt",
            "status": "ok",
            "llm_used": False,
            "count": res["count"],
            "critical_count": res["critical_count"],
            "warn_count": res["warn_count"],
            "contradictions": res["contradictions"],
            "rules_checked": res["rules_checked"],
            "rule_ids": res["checked_rules"],
            "state_unchanged": res["state_unchanged"],
            "auto_fix_applied": res["auto_fix_applied"],
            "disclaimer": res["disclaimer"],
        }
        patch = {
            "contradiction_summary": {
                "count": res["count"],
                "critical_count": res["critical_count"],
                "warn_count": res["warn_count"],
                "rule_ids_triggered": [c.get("rule_id") for c in res["contradictions"]],
            }
        }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_routes(self, ctx: ToolContext) -> ToolResult:
        from ais.prompt_eng.routes import recommend_routes

        state = _require_bb(ctx, "prompt_state", "prompt.routes")
        res = recommend_routes(state)
        routes_summary = [
            {
                "route_id": r.get("route_id"),
                "name": r.get("name"),
                "rank": r.get("rank"),
                "total_score": r.get("total_score"),
                "process_suggestion": r.get("process_suggestion"),
                "material_suggestion": r.get("material_suggestion"),
                "estimated_cost_tier": r.get("estimated_cost_tier"),
            }
            for r in res.get("routes", [])
        ]
        output = {
            "agent": "Prompt",
            "status": "ok",
            "llm_used": False,
            "route_count": res.get("route_count"),
            "recommended_route_id": res.get("recommended_route_id"),
            "recommended_route_name": res.get("recommended_route_name"),
            "ranking": res.get("ranking"),
            "routes": routes_summary,
            "weights": res.get("weights"),
            "feature_snapshot": res.get("feature_snapshot"),
            "rule_based": bool(res.get("rule_based")),
            "simulation_performed": bool(res.get("simulation_performed")),
            "fea_performed": bool(res.get("fea_performed")),
            "disclaimer": res.get("disclaimer"),
        }
        patch = {
            "recommended_route": res.get("recommended_route_id"),
            "route_ranking": res.get("ranking"),
        }
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        if tool == "prompt.optimize":
            return [
                _chk("hash_verified", "优化结果内容哈希校验通过", output.get("hash_verified") is True),
                _chk("original_preserved", "原始提示词一字未改", output.get("original_text_preserved") is True),
                _chk("optimized_nonempty", "优化后提示词非空", bool(str(output.get("optimized_text") or "").strip())),
                _chk("completeness_range", "完整度在 [0,1]", isinstance(output.get("completeness"), (int, float)) and 0.0 <= float(output["completeness"]) <= 1.0),
                _chk("hash_len", "内容哈希为 64 位 hex", len(str(output.get("content_hash") or "")) == 64),
            ]
        if tool == "prompt.contradictions":
            return [
                _chk("state_unchanged", "矛盾检查未修改输入状态", output.get("state_unchanged") is True),
                _chk("no_auto_fix", "矛盾未自动静默修改", output.get("auto_fix_applied") is False),
                _chk("rules_18", "18 条矛盾规则全部执行", output.get("rules_checked") == 18, str(output.get("rules_checked"))),
                _chk(
                    "no_critical_contradiction",
                    "无 critical 级需求矛盾",
                    int(output.get("critical_count") or 0) == 0,
                    f"critical={output.get('critical_count')} warn={output.get('warn_count')}",
                ),
            ]
        return [
            _chk("routes_ge_4", "生成 >=4 条差异化路线", int(output.get("route_count") or 0) >= 4, str(output.get("route_count"))),
            _chk("ranking_nonempty", "路线排名非空", bool(output.get("ranking"))),
            _chk("rule_based_honest", "路线推荐诚实标为规则打分（非仿真）", output.get("rule_based") is True and output.get("simulation_performed") is False and output.get("fea_performed") is False),
            _chk(
                "recommended_in_routes",
                "推荐路线在路线列表中",
                output.get("recommended_route_id") in {r.get("route_id") for r in (output.get("routes") or [])},
            ),
        ]


# --------------------------------------------------------------------------- #
# 4) Planning Agent (also owns the plan DAG)
# --------------------------------------------------------------------------- #
class PlanningAgent(BaseAgent):
    role = "Planning"
    description = "规划建模步骤：校验模板参数并生成依赖 DAG 计划（支持跳过/重排/返工重规划）"
    external_dependencies = {"llm_planner": "not_called_rule_based_dag"}
    TOOLS = {"planning.validate_params": "_tool_validate_params"}

    def _tool_validate_params(self, ctx: ToolContext) -> ToolResult:
        from ais.templates.catalog import get_template, validate_params

        template_id = _require_bb(ctx, "template_id", "planning.validate_params")
        params = dict(ctx.request.params or {})
        resolved, issues = validate_params(template_id, params)
        if issues or resolved is None:
            raise DeterministicToolError(
                "INVALID_PARAMS",
                f"template {template_id!r} 参数校验失败: {issues[0]['message'] if issues else 'unknown'}",
                template_id=template_id,
                issues=issues,
            )
        tmpl = get_template(template_id) or {}
        defaults_applied = sorted(set(resolved.keys()) - set(params.keys()))
        output = {
            "agent": "Planning",
            "status": "ok",
            "llm_used": False,
            "template_id": template_id,
            "template_name": tmpl.get("name"),
            "template_category": tmpl.get("category"),
            "process_tags": list(tmpl.get("process_tags") or []),
            "requested_params": params,
            "resolved_params": resolved,
            "defaults_applied": defaults_applied,
            "constraint_count": len(tmpl.get("constraints") or []),
            "constraints": [
                {"id": c.get("id"), "expr": c.get("expr"), "message": c.get("message")}
                for c in (tmpl.get("constraints") or [])
            ],
            "parameter_bounds": {
                p["name"]: {"min": p.get("min"), "max": p.get("max"), "default": p.get("default"), "unit": p.get("unit")}
                for p in (tmpl.get("parameters") or [])
                if isinstance(p, dict) and "name" in p
            },
            "honest_note": "参数校验与默认值填充由模板目录 validate_params 真实执行；未调用 LLM 规划器。",
        }
        patch = {
            "template_id": template_id,
            "template_name": tmpl.get("name"),
            "template_category": tmpl.get("category"),
            "process_tags": list(tmpl.get("process_tags") or []),
            "resolved_params": resolved,
            "defaults_applied": defaults_applied,
        }
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        resolved = output.get("resolved_params") or {}
        numeric_ok = bool(resolved) and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) for v in resolved.values())
        return [
            _chk("resolved_nonempty", "解析后的参数表非空", bool(resolved)),
            _chk("resolved_finite", "所有参数值为有限数值", numeric_ok),
            _chk("defaults_subset", "默认值填充字段确实是请求未给出的参数", set(output.get("defaults_applied") or []) <= set(resolved.keys())),
            _chk("template_id_known", "模板 ID 与需求阶段一致", output.get("template_id") == ctx.blackboard.get("template_id")),
        ]

    # -- planning -------------------------------------------------------- #
    def build_plan(self, request: OrchestrationRequest) -> TaskPlan:
        """Build the full deterministic DAG covering all 10 agent roles."""
        steps = _default_plan_steps()
        plan = TaskPlan(steps=tuple(steps)).validate()
        if request.skip_steps:
            plan = plan.skip(tuple(request.skip_steps), reason="request.skip_steps")
        if request.plan_order_override:
            plan = plan.reorder(tuple(request.plan_order_override))
        # optional red-line confirmation steps (File Agent) appended at the end
        extra: list[PlanStep] = []
        for i, item in enumerate(request.high_risk_actions or []):
            if not isinstance(item, Mapping):
                raise PlanningError("INVALID_RISK_ACTION", f"high_risk_actions[{i}] must be an object")
            action = str(item.get("action") or "")
            payload = dict(item.get("payload") or {})
            reason = str(item.get("reason") or f"red-line action {action}")
            handler_key = item.get("handler_key")
            extra.append(
                PlanStep(
                    step_id=f"file.confirm.{i}",
                    agent="File",
                    tool="file.high_risk_action",
                    depends_on=("file.package",),
                    optional=False,
                    description=f"red-line action {action} (requires explicit confirmation)",
                    requires_confirmation=True,
                    high_risk_action=action,
                    risk_payload=payload,
                    risk_reason=reason,
                    handler_key=str(handler_key) if handler_key else None,
                )
            )
        if extra:
            plan = TaskPlan(steps=tuple(list(plan.steps) + extra), skipped=dict(plan.skipped)).validate()
        return plan

    def rework_plan(self, failed_step_id: str, rework_round: int) -> list[str]:
        """Return the bounded rework step list for a failed review ('' = none)."""
        if failed_step_id != "review.geometry":
            return []
        # rebuild geometry + re-run the engineering analyses + re-review
        return ["cad.build", "eng.kb_rules", "eng.inertia", "eng.overhang", "review.geometry"]


def _default_plan_steps() -> list[PlanStep]:
    return [
        PlanStep("req.extract", "Requirement", "requirement.extract", (), False, "抽取结构化需求并识别模板"),
        PlanStep("vision.preflight", "Vision", "vision.sketch_preflight", (), False, "草图/图片质量预检（尺寸识别未执行）"),
        PlanStep("prompt.optimize", "Prompt", "prompt.optimize", ("req.extract",), False, "提示词结构化优化"),
        PlanStep("prompt.contradictions", "Prompt", "prompt.contradictions", ("prompt.optimize",), False, "18 条规则矛盾检查"),
        PlanStep("prompt.routes", "Prompt", "prompt.routes", ("prompt.optimize",), False, "透明打分设计路线推荐"),
        PlanStep(
            "planning.validate_params",
            "Planning",
            "planning.validate_params",
            ("req.extract", "prompt.routes"),
            False,
            "校验并解析模板参数",
        ),
        PlanStep("cad.build", "CAD", "cad.build", ("planning.validate_params",), False, "build123d 真实建模与几何自检"),
        PlanStep("cad.export_step", "CAD", "cad.export_step", ("cad.build",), False, "导出真实 STEP 字节"),
        PlanStep("cad.export_stl", "CAD", "cad.export_stl", ("cad.build",), False, "导出真实二进制 STL 字节"),
        PlanStep(
            "eng.kb_rules",
            "Engineering",
            "engineering.kb_rules",
            ("cad.build", "planning.validate_params"),
            False,
            "工程规则知识库检查",
        ),
        PlanStep("eng.inertia", "Engineering", "engineering.inertia", ("cad.build",), False, "质量/质心/转动惯量张量"),
        PlanStep("eng.overhang", "Engineering", "engineering.overhang", ("cad.build",), False, "3D 打印悬垂与支撑风险"),
        PlanStep(
            "review.geometry",
            "Review",
            "review.geometry",
            ("cad.build", "eng.kb_rules", "eng.inertia", "eng.overhang"),
            False,
            "几何/工程/需求评审门禁",
        ),
        PlanStep(
            "render.raster",
            "Rendering",
            "render.raster",
            ("cad.export_stl", "review.geometry"),
            True,
            "本地软件光栅预览 PNG",
        ),
        PlanStep("render.animation", "Rendering", "render.animation", ("review.geometry",), True, "转台关键帧动画（仅关键帧）"),
        PlanStep(
            "render.blender_bundle",
            "Rendering",
            "render.blender_bundle",
            ("cad.export_stl", "render.animation"),
            True,
            "Blender 工程包 dry-run（不执行渲染）",
        ),
        PlanStep(
            "review.artifacts",
            "Review",
            "review.artifacts",
            ("cad.export_step", "cad.export_stl", "review.geometry", "render.raster", "render.animation", "render.blender_bundle"),
            False,
            "产物字节级复核（STEP/STL/PNG/ZIP）",
        ),
        PlanStep(
            "file.package",
            "File",
            "file.package",
            ("review.artifacts", "review.geometry"),
            False,
            "交付清单与 SHA-256 指纹封装",
        ),
    ]


# --------------------------------------------------------------------------- #
# 5) CAD Agent
# --------------------------------------------------------------------------- #
class CADAgent(BaseAgent):
    role = "CAD"
    description = "生成并执行建模任务：调用模板 build123d 真实建模、几何自检并导出 STEP/STL"
    external_dependencies = {"cad_kernel": "build123d_0.15_occt_local"}
    TOOLS = {"cad.build": "_tool_build", "cad.export_step": "_tool_export_step", "cad.export_stl": "_tool_export_stl"}

    def _params(self, ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        tid = _require_bb(ctx, "template_id", ctx.step_id)
        params = _require_bb(ctx, "resolved_params", ctx.step_id)
        return str(tid), dict(params)

    def _tool_build(self, ctx: ToolContext) -> ToolResult:
        from ais.templates.builders import build_template

        tid, params = self._params(ctx)
        res = build_template(tid, params)
        ok = bool(res.get("ok"))
        output = {
            "agent": "CAD",
            "status": "ok" if ok else "failed",
            "llm_used": False,
            "template_id": tid,
            "build": res,
            "honest_note": "build123d/OCCT 真实 B-rep 建模与测量（体积/包围盒/实体数/is_valid），并对照模板解析公式自检。",
        }
        patch: dict[str, Any] = {}
        if ok:
            patch = {
                "build": {
                    "ok": True,
                    "template_id": tid,
                    "bbox_mm": res.get("bbox_mm"),
                    "volume_mm3": res.get("volume_mm3"),
                    "solid_count": res.get("solid_count"),
                    "expected_solid_count": res.get("expected_solid_count"),
                    "is_valid": res.get("is_valid"),
                    "analytic_bbox_size_mm": res.get("analytic_bbox_size_mm"),
                    "analytic_volume_mm3": res.get("analytic_volume_mm3"),
                    "bbox_max_error_mm": res.get("bbox_max_error_mm"),
                    "volume_rel_error": res.get("volume_rel_error"),
                }
            }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_export_step(self, ctx: ToolContext) -> ToolResult:
        from ais.templates.builders import export_step_bytes

        tid, params = self._params(ctx)
        raw = export_step_bytes(tid, params)
        rec = ctx.artifacts.write_bytes("artifacts/part.step", raw, kind="step", producer_step=ctx.step_id)
        head = raw[:64].decode("ascii", errors="replace")
        tail = raw[-64:].decode("ascii", errors="replace")
        output = {
            "agent": "CAD",
            "status": "ok",
            "llm_used": False,
            "format": "step",
            "artifact": rec,
            "bytes": len(raw),
            "sha256": rec["sha256"],
            "header": head.splitlines()[0] if head else "",
            "trailer": (tail.strip().splitlines()[-1] if tail.strip() else ""),
            "manifold_solid_brep_count": int(raw.count(b"MANIFOLD_SOLID_BREP")),
            "timestamp_pinned": True,
            "honest_note": "真实 ISO-10303-21 STEP 字节（build123d export_step，固定导出时间戳以保证字节确定性）。",
        }
        return ToolResult(output=output, bb_patch={"step_artifact": rec})

    def _tool_export_stl(self, ctx: ToolContext) -> ToolResult:
        from ais.templates.builders import export_stl_bytes

        tid, params = self._params(ctx)
        raw = export_stl_bytes(tid, params)
        rec = ctx.artifacts.write_bytes("artifacts/part.stl", raw, kind="stl", producer_step=ctx.step_id)
        triangles = int.from_bytes(raw[80:84], "little") if len(raw) >= 84 else -1
        output = {
            "agent": "CAD",
            "status": "ok",
            "llm_used": False,
            "format": "stl",
            "artifact": rec,
            "bytes": len(raw),
            "sha256": rec["sha256"],
            "binary": True,
            "triangles": triangles,
            "expected_bytes": 84 + 50 * triangles if triangles >= 0 else -1,
            "honest_note": "真实二进制 STL（build123d 对 B-rep 三角化导出）。",
        }
        return ToolResult(output=output, bb_patch={"stl_artifact": rec, "stl_triangles": triangles})

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        from ais.templates.builders import BBOX_TOLERANCE_MM, VOLUME_REL_TOLERANCE

        if tool == "cad.build":
            b = output.get("build") or {}
            return [
                _chk("build_ok", "build123d 建模成功", b.get("ok") is True, str(b.get("error"))),
                _chk("shape_valid", "B-rep 实体有效 (is_valid)", b.get("is_valid") is True),
                _chk("solid_count", "实体数量符合模板预期", b.get("solid_count") == b.get("expected_solid_count"), f"{b.get('solid_count')} vs {b.get('expected_solid_count')}"),
                _chk("volume_positive", "体积为正", float(b.get("volume_mm3") or 0.0) > 0.0, str(b.get("volume_mm3"))),
                _chk(
                    "bbox_analytic_match",
                    f"包围盒与解析公式误差 <= {BBOX_TOLERANCE_MM} mm",
                    float(b.get("bbox_max_error_mm", 1e9)) <= BBOX_TOLERANCE_MM,
                    str(b.get("bbox_max_error_mm")),
                    reworkable=True,
                ),
                _chk(
                    "volume_analytic_match",
                    f"体积与解析公式相对误差 <= {VOLUME_REL_TOLERANCE}",
                    float(b.get("volume_rel_error", 1e9)) <= VOLUME_REL_TOLERANCE,
                    str(b.get("volume_rel_error")),
                    reworkable=True,
                ),
            ]
        if tool == "cad.export_step":
            rec = output.get("artifact") or {}
            try:
                stored = ctx.artifacts.read_bytes(str(rec.get("path") or ""))
            except Exception:
                stored = b""
            return [
                _chk("step_written", "STEP 已落盘", bool(stored)),
                _chk("step_sha_match", "落盘字节 SHA-256 与记录一致", sha256_hex(stored) == rec.get("sha256")),
                _chk("step_header", "STEP 以 ISO-10303-21; 开头", stored.startswith(b"ISO-10303-21;")),
                _chk("step_trailer", "STEP 以 END-ISO-10303-21; 结尾", stored.rstrip().endswith(b"END-ISO-10303-21;")),
                _chk("step_entity", "STEP 含 MANIFOLD_SOLID_BREP 实体", b"MANIFOLD_SOLID_BREP" in stored),
                _chk("step_size", "STEP 字节数合理 (>1000)", len(stored) > 1000, str(len(stored))),
            ]
        rec = output.get("artifact") or {}
        try:
            stored = ctx.artifacts.read_bytes(str(rec.get("path") or ""))
        except Exception:
            stored = b""
        tri = int.from_bytes(stored[80:84], "little") if len(stored) >= 84 else -1
        return [
            _chk("stl_written", "STL 已落盘", bool(stored)),
            _chk("stl_sha_match", "落盘字节 SHA-256 与记录一致", sha256_hex(stored) == rec.get("sha256")),
            _chk("stl_binary_length", "二进制 STL 长度 = 84 + 50×三角形数", len(stored) >= 84 and (len(stored) - 84) % 50 == 0 and len(stored) == 84 + 50 * tri),
            _chk("stl_triangles", "三角形数 > 0 且与输出一致", tri > 0 and tri == output.get("triangles"), str(tri)),
        ]


# --------------------------------------------------------------------------- #
# 6) Engineering Agent
# --------------------------------------------------------------------------- #
def _derive_wall_thickness(template_id: str, params: Mapping[str, Any]) -> float | None:
    def g(k: str) -> float | None:
        v = params.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0:
            return float(v)
        return None

    if template_id == "heatsink_fin_base":
        vals = [v for v in (g("base_t"), g("fin_t")) if v is not None]
        return min(vals) if vals else None
    if template_id == "enclosure_box":
        return g("wall")
    if template_id == "u_bracket":
        return g("thickness")
    if template_id == "ribbed_gusset_plate":
        vals = [v for v in (g("thickness"), g("rib_thickness")) if v is not None]
        return min(vals) if vals else None
    if template_id == "bushing_flanged":
        od, bore, ft = g("od"), g("bore_d"), g("flange_t")
        if od is not None and bore is not None and od > bore:
            cand = [(od - bore) / 2.0]
            if ft is not None:
                cand.append(ft)
            return min(cand)
        return ft
    if template_id == "spacer_standoff":
        af, hd = g("af"), g("hole_d")
        if af is not None and hd is not None and af > hd:
            return (af - hd) / 2.0
        return None
    if template_id == "pulley_grooved":
        od, bore, gd = g("od"), g("bore_d"), g("groove_depth")
        if od is not None and bore is not None and od > bore:
            outer = (od - bore) / 2.0
            return max(outer - (gd or 0.0), 0.0) or None
        return None
    if template_id == "t_slot_block":
        w, sw = g("width"), g("slot_w")
        if w is not None and sw is not None and w > sw:
            return (w - sw) / 2.0
        return None
    if template_id == "bearing_housing_pillow":
        bt, hd, bore = g("base_t"), g("housing_d"), g("bore_d")
        cand = []
        if hd is not None and bore is not None and hd > bore:
            cand.append((hd - bore) / 2.0)
        if bt is not None:
            cand.append(bt)
        return min(cand) if cand else bt
    if template_id == "shaft_stepped":
        return None  # a stepped solid shaft has no shell wall thickness
    return None


def derive_kb_metrics(bb: Mapping[str, Any]) -> dict[str, float]:
    """Derive real knowledge-base metrics from the measured build + resolved params."""
    tid = str(bb.get("template_id") or "")
    params = dict(bb.get("resolved_params") or {})
    build = dict(bb.get("build") or {})
    metrics: dict[str, float] = {}
    wall = _derive_wall_thickness(tid, params)
    if wall is not None and wall > 0:
        metrics["wall_thickness_mm"] = round(float(wall), 4)
    size = ((build.get("bbox_mm") or {}).get("size")) or []
    if isinstance(size, list) and len(size) == 3:
        for key, val in zip(("bbox_x_mm", "bbox_y_mm", "bbox_z_mm"), size):
            if isinstance(val, (int, float)) and math.isfinite(float(val)):
                metrics[key] = round(float(val), 4)
    for key in ("hole_d", "bore_d", "post_hole_d", "bolt_d"):
        v = params.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0:
            metrics["hole_diameter_mm"] = round(float(v), 4)
            break
    for key in ("hole_inset", "bolt_inset"):
        v = params.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and float(v) > 0:
            metrics["hole_center_to_edge_mm"] = round(float(v), 4)
            break
    return metrics


class EngineeringAgent(BaseAgent):
    role = "Engineering"
    description = "工程分析：工程规则知识库检查、质量/质心/转动惯量张量、3D 打印悬垂与支撑风险（真实本地计算）"
    external_dependencies = {
        "fea_3d": "not_executed_no_solver",
        "cfd": "not_executed_no_solver",
        "modal": "not_executed_no_solver",
        "fatigue": "not_executed_no_solver",
    }
    TOOLS = {
        "engineering.kb_rules": "_tool_kb_rules",
        "engineering.inertia": "_tool_inertia",
        "engineering.overhang": "_tool_overhang",
    }

    def _shape(self, ctx: ToolContext) -> Any:
        from ais.templates.builders import build_shape

        tid = _require_bb(ctx, "template_id", ctx.step_id)
        params = _require_bb(ctx, "resolved_params", ctx.step_id)
        return build_shape(str(tid), dict(params))

    def _tool_kb_rules(self, ctx: ToolContext) -> ToolResult:
        from ais.engineering.knowledge_base import CATEGORIES, KnowledgeBaseFilterError, check_metrics
        from ais.engineering.advanced_analysis import probe_3d_solvers

        metrics = derive_kb_metrics(ctx.blackboard)
        if not metrics:
            raise DeterministicToolError("MISSING_METRICS", "no measurable engineering metrics could be derived from the build")
        process = ctx.blackboard.get("process")
        categories = [process] if process in CATEGORIES else None
        try:
            res = check_metrics(metrics, categories=categories)
        except KnowledgeBaseFilterError as exc:
            raise DeterministicToolError("KB_FILTER_ERROR", str(exc)) from None
        hits = [
            {
                "rule_id": h.get("rule_id"),
                "category": h.get("category"),
                "severity": h.get("severity"),
                "title": h.get("title"),
                "message": h.get("message"),
                "observed": h.get("observed"),
                "threshold": h.get("threshold"),
            }
            for h in res.get("hits", [])
        ]
        probe = probe_3d_solvers()
        solver_names = sorted((probe.get("solvers") or {}).keys()) if isinstance(probe.get("solvers"), Mapping) else []
        available = bool(probe.get("available"))
        output = {
            "agent": "Engineering",
            "status": "ok",
            "execution_mode": "deterministic_local",
            "llm_used": False,
            "metrics": metrics,
            "categories": categories if categories is not None else list(CATEGORIES),
            "summary": res.get("summary"),
            "hits": hits,
            "considered_count": res.get("considered_count"),
            "ignored_metric_keys": res.get("ignored_metric_keys"),
            "disclaimer": res.get("disclaimer"),
            "honest_limits": {
                "fea_3d_available": available,
                "fea_3d_performed": False,
                "cfd_performed": False,
                "modal_performed": False,
                "fatigue_performed": False,
                "solver_probe": {
                    "available": available,
                    "solvers_checked": len(solver_names),
                    "reasons": list(probe.get("reasons") or []),
                },
                "note": "工程规则知识库为离线经验规则机检；3D FEA/CFD/模态/疲劳未执行（本机无求解器）。",
            },
        }
        patch = {
            "kb_summary": res.get("summary"),
            "kb_metrics": metrics,
            "kb_hits": hits,
            "kb_categories": categories if categories is not None else list(CATEGORIES),
        }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_inertia(self, ctx: ToolContext) -> ToolResult:
        from ais.engineering.advanced_analysis import AnalysisInputError, compute_inertia
        from ais.engineering.materials import material_ids

        shape = self._shape(ctx)
        material = ctx.blackboard.get("material") or ctx.request.material_id
        if isinstance(material, str) and material in material_ids():
            kw: dict[str, Any] = {"material_id": material}
            density_basis = f"material_library:{material}"
        else:
            kw = {"density_g_cm3": 2.7}
            density_basis = "default_reference_density_g_cm3=2.7(no_material_specified; aluminum_6061_t6 reference)"
        try:
            res = compute_inertia(shape, source="occt", **kw)
        except AnalysisInputError as exc:
            raise DeterministicToolError(exc.code, exc.message) from None
        compact = {
            "executed": bool(res.get("executed")),
            "simulation_performed": bool(res.get("simulation_performed")),
            "method": res.get("method"),
            "source": res.get("source"),
            "density_g_cm3": res.get("density_g_cm3"),
            "density_basis": density_basis,
            "volume_mm3": res.get("volume_mm3"),
            "mass_g": res.get("mass_g"),
            "mass_kg": res.get("mass_kg"),
            "centroid_mm": res.get("centroid_mm"),
            "inertia_tensor_g_mm2": res.get("inertia_tensor_g_mm2"),
            "diagonal_moments_g_mm2": res.get("diagonal_moments_g_mm2"),
            "principal_moments_g_mm2": res.get("principal_moments_g_mm2"),
            "principal_axes": res.get("principal_axes"),
            "units": res.get("units"),
            "basis": res.get("basis"),
            "assumptions": res.get("assumptions"),
            "limitations": res.get("limitations"),
        }
        output = {
            "agent": "Engineering",
            "status": "ok",
            "llm_used": False,
            "inertia": compact,
            "honest_note": "OCCT 质量属性（Shape.volume / center() / matrix_of_inertia）× 密度，真实刚体质量属性计算；非 3D FEA。",
        }
        return ToolResult(output=output, bb_patch={"inertia": compact})

    def _tool_overhang(self, ctx: ToolContext) -> ToolResult:
        from ais.engineering.advanced_analysis import AnalysisInputError, overhang_analysis

        shape = self._shape(ctx)
        try:
            res = overhang_analysis(shape)
        except AnalysisInputError as exc:
            raise DeterministicToolError(exc.code, exc.message) from None
        advice = res.get("orientation_advice") or {}
        compact = {
            "executed": True,
            "heuristic": bool(res.get("heuristic")),
            "simulation_performed": bool(res.get("simulation_performed")),
            "slicer_verification_performed": bool(res.get("slicer_verification_performed")),
            "geometry_source": res.get("geometry_source"),
            "build_direction": res.get("build_direction"),
            "total_surface_area_mm2": res.get("total_surface_area_mm2"),
            "on_bed_area_mm2": res.get("on_bed_area_mm2"),
            "non_bed_area_mm2": res.get("non_bed_area_mm2"),
            "by_threshold": res.get("by_threshold"),
            "support_risk": res.get("support_risk"),
            "support_region_count": res.get("support_region_count"),
            "orientation_advice": {
                "recommended_build_direction": advice.get("recommended_build_direction"),
                "recommended_overhang_fraction_45": advice.get("recommended_overhang_fraction_45"),
                "improvement_vs_requested": advice.get("improvement_vs_requested"),
                "search_space": advice.get("search_space"),
                "not_global_optimum": advice.get("not_global_optimum"),
            },
            "basis": res.get("basis"),
            "assumptions": res.get("assumptions"),
            "limitations": res.get("limitations"),
        }
        output = {
            "agent": "Engineering",
            "status": "ok",
            "llm_used": False,
            "overhang": compact,
            "honest_note": "真实三角网格面法向面积加权悬垂统计（启发式，未运行切片器）。",
        }
        return ToolResult(output=output, bb_patch={"overhang": compact})

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        if tool == "engineering.kb_rules":
            s = output.get("summary") or {}
            hits = output.get("hits") or []
            by_sev = s.get("hits_by_severity") or {}
            cnt = {k: sum(1 for h in hits if h.get("severity") == k) for k in ("critical", "warn", "info")}
            hl = output.get("honest_limits") or {}
            return [
                _chk("considered_positive", "规则检查条数 > 0", int(s.get("considered") or 0) > 0, str(s.get("considered"))),
                _chk("metrics_nonempty", "输入工程指标非空", bool(output.get("metrics"))),
                _chk("hits_consistent", "命中列表与严重度统计一致", cnt == {k: int(by_sev.get(k) or 0) for k in cnt}, f"{cnt} vs {by_sev}"),
                _chk("disclaimer", "含知识库免责声明", bool(output.get("disclaimer"))),
                _chk(
                    "fea_honest",
                    "3D FEA/CFD 未执行（诚实标注）",
                    hl.get("fea_3d_performed") is False and hl.get("cfd_performed") is False,
                ),
            ]
        if tool == "engineering.inertia":
            it = output.get("inertia") or {}
            diag = _moment_values(it.get("diagonal_moments_g_mm2"))
            cent = it.get("centroid_mm") or []
            finite = lambda xs: isinstance(xs, list) and all(isinstance(x, (int, float)) and math.isfinite(float(x)) for x in xs)
            return [
                _chk("inertia_executed", "惯量计算已执行（OCCT 质量属性）", it.get("executed") is True and it.get("method") == "occt_shape_mass_properties"),
                _chk("mass_positive", "质量 > 0", float(it.get("mass_g") or 0.0) > 0.0, str(it.get("mass_g"))),
                _chk("diagonal_positive", "主对角惯量 3 项均 > 0", len(diag) == 3 and all(math.isfinite(x) and x > 0 for x in diag), str(diag)),
                _chk("centroid_finite", "质心为有限 3 元坐标", len(cent) == 3 and finite(cent), str(cent)),
                _chk("no_simulation_claim", "未冒充仿真", it.get("simulation_performed") is False),
            ]
        ov = output.get("overhang") or {}
        bt = ov.get("by_threshold") or {}
        return [
            _chk("overhang_executed", "悬垂分析已执行", ov.get("executed") is True),
            _chk("overhang_heuristic_honest", "诚实标为启发式（非切片/仿真）", ov.get("heuristic") is True and ov.get("simulation_performed") is False),
            _chk("surface_area_positive", "网格表面积 > 0", float(ov.get("total_surface_area_mm2") or 0.0) > 0.0),
            _chk("risk_level_valid", "支撑风险等级合法", ov.get("support_risk") in ("none", "low", "moderate", "high"), str(ov.get("support_risk"))),
            _chk("thresholds_present", "45°/60° 双阈值统计存在", "45" in bt and "60" in bt),
        ]


# --------------------------------------------------------------------------- #
# 7) Review Agent
# --------------------------------------------------------------------------- #
class ReviewAgent(BaseAgent):
    role = "Review"
    description = "检查模型：几何/工程/需求评审门禁 + 产物字节级复核（STEP/STL/PNG/ZIP）"
    external_dependencies = {}
    TOOLS = {"review.geometry": "_tool_geometry", "review.artifacts": "_tool_artifacts"}

    def _tool_geometry(self, ctx: ToolContext) -> ToolResult:
        from ais.templates.builders import BBOX_TOLERANCE_MM, VOLUME_REL_TOLERANCE

        bb = ctx.blackboard
        b = dict(bb.get("build") or {})
        kb = dict(bb.get("kb_result") or {})
        kb_summary = dict(bb.get("kb_summary") or {})
        inertia = dict(bb.get("inertia") or {})
        overhang = dict(bb.get("overhang") or {})

        checks: list[dict[str, Any]] = []
        checks.append(
            _chk(
                "build_valid",
                "建模结果有效（ok/is_valid/实体数）",
                b.get("ok") is True and b.get("is_valid") is True and b.get("solid_count") == b.get("expected_solid_count"),
                f"ok={b.get('ok')} valid={b.get('is_valid')} solids={b.get('solid_count')}/{b.get('expected_solid_count')}",
                reworkable=True,
            )
        )
        checks.append(
            _chk(
                "analytic_match",
                "包围盒/体积与解析公式吻合",
                float(b.get("bbox_max_error_mm", 1e9)) <= BBOX_TOLERANCE_MM and float(b.get("volume_rel_error", 1e9)) <= VOLUME_REL_TOLERANCE,
                f"bbox_err={b.get('bbox_max_error_mm')} vol_rel={b.get('volume_rel_error')}",
                reworkable=True,
            )
        )
        by_sev = kb_summary.get("hits_by_severity") or {}
        critical_ids = [h.get("rule_id") for h in (bb.get("kb_hits") or []) if h.get("severity") == "critical"]
        checks.append(
            _chk(
                "kb_no_critical",
                "工程规则知识库无 critical 命中",
                int(by_sev.get("critical") or 0) == 0,
                f"critical={critical_ids}",
                reworkable=False,
            )
        )
        diag = _moment_values(inertia.get("diagonal_moments_g_mm2"))
        checks.append(
            _chk(
                "inertia_sane",
                "质量与惯量物理合理（正质量/正惯量）",
                float(inertia.get("mass_g") or 0.0) > 0.0 and len(diag) == 3 and all(x > 0 for x in diag),
                f"mass_g={inertia.get('mass_g')}",
                reworkable=True,
            )
        )
        checks.append(
            _chk(
                "prompt_integrity",
                "提示词修订哈希校验通过、原文未改",
                bb.get("prompt_hash_verified") is True and bb.get("prompt_original_preserved") is True,
                "",
                reworkable=False,
            )
        )
        risk = overhang.get("support_risk")
        checks.append(
            _chk(
                "overhang_evaluated",
                "悬垂体风险已评估（记录不做硬失败）",
                risk in ("none", "low", "moderate", "high"),
                f"support_risk={risk} regions={overhang.get('support_region_count')}",
                reworkable=False,
            )
        )
        failed = [c["id"] for c in checks if not c["passed"]]
        passed = not failed
        warn_findings = [h for h in (bb.get("kb_hits") or []) if h.get("severity") in ("warn", "info")]
        if risk in ("moderate", "high"):
            warn_findings = warn_findings + [{"rule_id": "overhang_support_risk", "severity": "warn", "message": f"support risk={risk}"}]
        reworkable = bool(failed) and all(c.get("reworkable") for c in checks if not c["passed"])
        output = {
            "agent": "Review",
            "status": "ok" if passed else "rejected",
            "passed": passed,
            "checks": checks,
            "failed_checks": failed,
            "warn_findings": warn_findings,
            "reworkable": reworkable,
            "reviewed_inputs": ["build", "kb_rules", "inertia", "overhang", "prompt"],
            "honest_note": "确定性评审门禁（数值比对 + 规则结果核对），无 LLM 评审、无 3D 仿真。",
        }
        patch = {"review_geometry": {"passed": passed, "failed_checks": failed, "reworkable": reworkable, "warn_count": len(warn_findings)}}
        return ToolResult(output=output, bb_patch=patch)

    def _tool_artifacts(self, ctx: ToolContext) -> ToolResult:
        from ais.intake.image_probe import parse_png_dimensions

        store = ctx.artifacts
        checks: list[dict[str, Any]] = []
        verified: dict[str, Any] = {}

        def exists(rel: str) -> bool:
            return store.exists(rel)

        # --- global SHA-256 verification of everything on disk so far ---
        ver = store.verify_all()
        checks.append(
            _chk(
                "all_artifacts_sha256",
                "所有已落盘产物 SHA-256/字节数复核一致",
                ver["all_ok"] is True and ver["count"] >= 2,
                f"count={ver['count']} all_ok={ver['all_ok']}",
                reworkable=False,
            )
        )
        # --- STEP ---
        step_rec = store.get("artifacts/part.step")
        step_ok = False
        step_detail = "missing"
        if step_rec is not None:
            raw = store.read_bytes("artifacts/part.step")
            step_ok = (
                sha256_hex(raw) == step_rec.sha256
                and raw.startswith(b"ISO-10303-21;")
                and raw.rstrip().endswith(b"END-ISO-10303-21;")
                and b"MANIFOLD_SOLID_BREP" in raw
                and len(raw) > 1000
            )
            step_detail = f"bytes={len(raw)} sha={sha256_hex(raw)[:12]}"
            verified["part.step"] = {"bytes": len(raw), "sha256": sha256_hex(raw)}
        checks.append(_chk("step_bytes_valid", "STEP 字节结构与指纹复核通过", step_ok, step_detail))
        # --- STL ---
        stl_rec = store.get("artifacts/part.stl")
        stl_ok = False
        stl_detail = "missing"
        if stl_rec is not None:
            raw = store.read_bytes("artifacts/part.stl")
            tri = int.from_bytes(raw[80:84], "little") if len(raw) >= 84 else -1
            recorded = (ctx.blackboard.get("stl_artifact") or {}).get("sha256")
            stl_ok = (
                sha256_hex(raw) == stl_rec.sha256 == recorded
                and len(raw) >= 84
                and (len(raw) - 84) % 50 == 0
                and tri > 0
                and len(raw) == 84 + 50 * tri
            )
            stl_detail = f"bytes={len(raw)} triangles={tri}"
            verified["part.stl"] = {"bytes": len(raw), "triangles": tri, "sha256": sha256_hex(raw)}
        checks.append(_chk("stl_bytes_valid", "STL 字节结构与指纹复核通过", stl_ok, stl_detail))
        # --- preview.png (optional) ---
        if exists("artifacts/preview.png"):
            raw = store.read_bytes("artifacts/preview.png")
            dims = parse_png_dimensions(raw)
            raster = ctx.blackboard.get("preview_png") or {}
            png_ok = (
                raw[:8] == b"\x89PNG\r\n\x1a\n"
                and dims == (int(raster.get("width") or -1), int(raster.get("height") or -1))
                and sha256_hex(raw) == (store.get("artifacts/preview.png") or {}).sha256
            )
            verified["preview.png"] = {"bytes": len(raw), "width": dims[0] if dims else 0, "height": dims[1] if dims else 0}
            checks.append(_chk("preview_png_valid", "预览 PNG 魔数/尺寸/SHA 复核通过", png_ok, f"dims={dims}"))
        else:
            checks.append(_chk("preview_png_optional", "预览 PNG 未生成（可选步骤跳过/未执行）", True, "absent"))
        # --- animation.json (optional) ---
        if exists("artifacts/animation.json"):
            doc = json.loads(store.read_bytes("artifacts/animation.json").decode("utf-8"))
            tracks = doc.get("tracks") or []
            kfs = (tracks[0].get("keyframes") if tracks else []) or []
            frames = [k.get("frame") for k in kfs]
            anim_ok = len(tracks) == 1 and len(kfs) >= 2 and frames == sorted(frames) and frames[0] == 1 and frames[-1] == 24
            verified["animation.json"] = {"tracks": len(tracks), "keyframes": len(kfs), "frames": [frames[0], frames[-1]] if frames else []}
            checks.append(_chk("animation_keyframes_valid", "动画关键帧轨道结构复核通过", anim_ok, f"keyframes={len(kfs)}"))
        else:
            checks.append(_chk("animation_optional", "动画关键帧未生成（可选步骤跳过/未执行）", True, "absent"))
        # --- blender_project.zip (optional) ---
        if exists("artifacts/blender_project.zip"):
            raw = store.read_bytes("artifacts/blender_project.zip")
            zip_ok = False
            zip_detail = "invalid zip"
            try:
                zf = zipfile.ZipFile(io.BytesIO(raw))
                names = zf.namelist()
                manifest = json.loads(zf.read("scene_manifest.json").decode("utf-8"))
                embedded = zf.read("assets/part.stl")
                stl_sha = ((ctx.blackboard.get("stl_artifact") or {}).get("sha256"))
                zip_ok = (
                    {"scene_manifest.json", "render_scene.py", "README_BLENDER.txt", "assets/part.stl"} <= set(names)
                    and manifest.get("dry_run") is True
                    and manifest.get("executed") is False
                    and manifest.get("has_rendered_output") is False
                    and sha256_hex(embedded) == stl_sha
                )
                zip_detail = f"entries={len(names)} dry_run={manifest.get('dry_run')} executed={manifest.get('executed')}"
                verified["blender_project.zip"] = {"bytes": len(raw), "entries": names}
            except Exception as exc:  # noqa: BLE001
                zip_detail = f"zip error: {type(exc).__name__}"
            checks.append(_chk("blender_bundle_valid", "Blender 工程包结构/嵌入 STL 复核通过", zip_ok, zip_detail))
        else:
            checks.append(_chk("blender_bundle_optional", "Blender 工程包未生成（可选步骤跳过/未执行）", True, "absent"))

        failed = [c["id"] for c in checks if not c["passed"]]
        passed = not failed
        output = {
            "agent": "Review",
            "status": "ok" if passed else "rejected",
            "passed": passed,
            "checks": checks,
            "failed_checks": failed,
            "reworkable": False,
            "verified_artifacts": verified,
            "warn_findings": [],
            "honest_note": "从磁盘重新读取并逐字节复核产物（不信任内存记录）；缺失的可选产物不会伪造通过。",
        }
        patch = {"review_artifacts": {"passed": passed, "failed_checks": failed, "verified": verified}}
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        checks = list(output.get("checks") or [])
        failed = [c.get("id") for c in checks if not c.get("passed")]
        consistent = bool(checks) and (output.get("passed") is True) == (not failed) and list(output.get("failed_checks") or []) == failed
        # add the consistency check on top of the review's own checks
        return checks + [_chk("review_output_consistent", "评审输出自洽（passed 与逐项检查一致）", consistent)]


# --------------------------------------------------------------------------- #
# 8) Rendering Agent
# --------------------------------------------------------------------------- #
class RenderingAgent(BaseAgent):
    role = "Rendering"
    description = "渲染和动画：本地软件光栅预览 PNG、转台关键帧轨道、Blender 工程包 dry-run（真实 Blender 渲染未执行）"
    external_dependencies = {
        "blender_render": "not_executed_dry_run_only",
        "video_encoding": "not_executed",
        "local_soft_raster": "ais.export.soft_raster (real)",
    }
    TOOLS = {
        "render.raster": "_tool_raster",
        "render.animation": "_tool_animation",
        "render.blender_bundle": "_tool_blender_bundle",
    }

    RASTER_W, RASTER_H = 640, 480
    ANIM_FRAMES = 24

    def _tool_raster(self, ctx: ToolContext) -> ToolResult:
        from ais.export.geometry_io import load_mesh_arrays
        from ais.export.soft_raster import RasterError, rasterize_mesh, validate_camera
        from ais.intake.image_probe import encode_png_rgb

        stl = _require_bb(ctx, "stl_artifact", "render.raster")
        stl_path = ctx.run_dir / str(stl.get("path"))
        try:
            mesh = load_mesh_arrays(stl_path, expected_suffixes=frozenset({".stl"}))
            cam = validate_camera(self.RASTER_W, self.RASTER_H, 35.0, 25.0)
            rgb, stats = rasterize_mesh(mesh.vertices_mm, mesh.faces, mesh.unit_normals, camera=cam, supersample=1)
        except RasterError as exc:
            raise DeterministicToolError(exc.code, exc.message) from None
        png = encode_png_rgb(self.RASTER_W, self.RASTER_H, rgb)
        rec = ctx.artifacts.write_bytes("artifacts/preview.png", png, kind="png_preview", producer_step=ctx.step_id)
        output = {
            "agent": "Rendering",
            "status": "ok",
            "llm_used": False,
            "renderer": "soft_raster_orthographic",
            "png": rec,
            "width": self.RASTER_W,
            "height": self.RASTER_H,
            "stats": stats,
            "source_mesh": {
                "triangles": mesh.face_count,
                "vertices": mesh.vertex_count,
                "bbox_mm": (mesh.bbox.get("size") if isinstance(mesh.bbox, Mapping) else None),
                "sha256": stl.get("sha256"),
            },
            "blender_render_executed": False,
            "honest_note": "真实本地软件光栅预览（正交投影 + z-buffer + Lambert/Blinn-Phong，numpy 实现）；不是 Blender/Cycles 渲染，未生成渲染动画或视频。",
        }
        patch = {
            "preview_png": {
                "path": rec["path"],
                "sha256": rec["sha256"],
                "width": self.RASTER_W,
                "height": self.RASTER_H,
                "unique_colors": stats.get("unique_colors"),
                "coverage_fraction": stats.get("coverage_fraction"),
                "triangles_drawn": stats.get("triangles_drawn"),
                "renderer": "soft_raster_orthographic",
            }
        }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_animation(self, ctx: ToolContext) -> ToolResult:
        from ais.render.animation import summarize_tracks, turntable_animation, validate_tracks
        from ais.render.scene import make_studio_scene

        scene = make_studio_scene("part.stl", material="aluminum_6061", frame_end=self.ANIM_FRAMES)
        track = turntable_animation("part_main", self.ANIM_FRAMES, turns=1.0, start_frame=1)
        validate_tracks([track], scene)
        summary = summarize_tracks([track], max_samples=5)
        tracks_dump = [track.model_dump(mode="json")]
        doc = {
            "schema_version": "e1.animation.v1",
            "animation_kind": "turntable_keyframes",
            "frames": [1, self.ANIM_FRAMES],
            "turns": 1.0,
            "tracks": tracks_dump,
            "summary": summary,
            "rendered": False,
            "honest_note": "真实关键帧轨道（首尾 360° 闭环，validate_tracks 通过）；未执行任何渲染帧/视频编码。",
        }
        raw = canonical_json(doc).encode("utf-8")
        rec = ctx.artifacts.write_bytes("artifacts/animation.json", raw, kind="animation_keyframes", producer_step=ctx.step_id)
        s0 = summary[0] if summary else {}
        output = {
            "agent": "Rendering",
            "status": "ok",
            "llm_used": False,
            "animation": {
                "track_id": s0.get("track_id"),
                "target": s0.get("target"),
                "target_id": s0.get("target_id"),
                "keyframe_count": s0.get("keyframe_count"),
                "frame_start": s0.get("frame_start"),
                "frame_end": s0.get("frame_end"),
                "turns": 1.0,
                "closure": True,
                "summary": summary,
                "rendered": False,
                "render_mode": "keyframes_only_blender_not_executed",
            },
            "artifact": rec,
            "honest_note": "turntable_animation 生成 5 个关键帧的 360° 转台轨道并 validate_tracks 通过；渲染出片等待 Blender 可用后由执行器完成。",
        }
        patch = {
            "animation_info": {
                "artifact": rec,
                "track_id": s0.get("track_id"),
                "keyframe_count": s0.get("keyframe_count"),
                "frame_start": s0.get("frame_start"),
                "frame_end": s0.get("frame_end"),
                "turns": 1.0,
                "rendered": False,
            }
        }
        return ToolResult(output=output, bb_patch=patch)

    def _tool_blender_bundle(self, ctx: ToolContext) -> ToolResult:
        from ais.render.animation import turntable_animation
        from ais.render.blender_export import export_blender_bundle_bytes
        from ais.render.probe import probe_blender
        from ais.render.scene import make_studio_scene

        stl = _require_bb(ctx, "stl_artifact", "render.blender_bundle")
        stl_bytes = ctx.artifacts.read_bytes(str(stl.get("path")))
        scene = make_studio_scene("part.stl", material="aluminum_6061", frame_end=self.ANIM_FRAMES)
        track = turntable_animation("part_main", self.ANIM_FRAMES, turns=1.0, start_frame=1)
        bundle = export_blender_bundle_bytes(scene, [track], asset_files={"part.stl": stl_bytes}, mode="render")
        rec = ctx.artifacts.write_bytes("artifacts/blender_project.zip", bundle, kind="blender_project_zip", producer_step=ctx.step_id)
        zf = zipfile.ZipFile(io.BytesIO(bundle))
        manifest = json.loads(zf.read("scene_manifest.json").decode("utf-8"))
        blender_runtime = probe_blender().to_dict()
        compact_manifest = {
            "manifest_version": manifest.get("manifest_version"),
            "mode": manifest.get("mode"),
            "dry_run": manifest.get("dry_run"),
            "executed": manifest.get("executed"),
            "has_rendered_output": manifest.get("has_rendered_output"),
            "files": manifest.get("files"),
            "embedded_asset_files": manifest.get("embedded_asset_files"),
            "checksums": manifest.get("checksums"),
        }
        output = {
            "agent": "Rendering",
            "status": "ok",
            "llm_used": False,
            "bundle": rec,
            "bundle_entries": zf.namelist(),
            "bundle_manifest": compact_manifest,
            "blender_runtime": {
                "available": bool(blender_runtime.get("available")),
                "reasons": list(blender_runtime.get("reasons") or []),
                "version": blender_runtime.get("version"),
                "minimum_supported_version": blender_runtime.get("minimum_supported_version"),
            },
            "blender_render_executed": False,
            "execution_note": "Blender 工程包为 dry-run 交付物（render_scene.py + scene_manifest.json + README + 嵌入真实 STL）；本编排不启动 Blender，未生成任何渲染帧/视频。",
        }
        patch = {
            "blender_bundle": {
                "artifact": rec,
                "entries": zf.namelist(),
                "dry_run": manifest.get("dry_run"),
                "executed": manifest.get("executed"),
                "blender_available": bool(blender_runtime.get("available")),
                "blender_render_executed": False,
            }
        }
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        from ais.intake.image_probe import parse_png_dimensions

        if tool == "render.raster":
            rec = output.get("png") or {}
            try:
                raw = ctx.artifacts.read_bytes(str(rec.get("path") or ""))
            except Exception:
                raw = b""
            dims = parse_png_dimensions(raw)
            stats = output.get("stats") or {}
            cov = float(stats.get("coverage_fraction") or 0.0)
            return [
                _chk("png_magic", "PNG 魔数正确", raw[:8] == b"\x89PNG\r\n\x1a\n"),
                _chk("png_dims", "PNG 尺寸为 640×480", dims == (self.RASTER_W, self.RASTER_H), str(dims)),
                _chk("png_sha_match", "PNG SHA-256 与记录一致", sha256_hex(raw) == rec.get("sha256")),
                _chk("not_blank", "预览非空白（>=2 颜色、覆盖率>5%）", int(stats.get("unique_colors") or 0) >= 2 and cov > 0.05, f"colors={stats.get('unique_colors')} cov={cov}"),
                _chk("renderer_honest", "诚实标注本地软件光栅且未执行 Blender", output.get("renderer") == "soft_raster_orthographic" and output.get("blender_render_executed") is False),
            ]
        if tool == "render.animation":
            anim = output.get("animation") or {}
            rec = output.get("artifact") or {}
            try:
                doc = json.loads(ctx.artifacts.read_bytes(str(rec.get("path") or "")).decode("utf-8"))
            except Exception:
                doc = {}
            tracks = doc.get("tracks") or []
            kfs = (tracks[0].get("keyframes") if tracks else []) or []
            frames = [k.get("frame") for k in kfs]
            rz = [float(k.get("rotation_deg", [0, 0, 0])[2]) for k in kfs] if kfs else []
            closed = bool(rz) and abs((rz[-1] - rz[0]) - 360.0) < 1e-6
            return [
                _chk("keyframes_ge_2", "关键帧数 >= 2", len(kfs) >= 2, str(len(kfs))),
                _chk("frames_ordered", "帧号严格递增且覆盖 1..24", frames == sorted(frames) and len(set(frames)) == len(frames) and frames and frames[0] == 1 and frames[-1] == 24, str(frames)),
                _chk("rotation_closure", "转台首尾旋转 360° 闭环", closed, f"delta={rz[-1] - rz[0] if len(rz) >= 2 else None}"),
                _chk("not_rendered_honest", "未伪造渲染出片", anim.get("rendered") is False and doc.get("rendered") is False),
            ]
        # blender bundle
        rec = output.get("bundle") or {}
        try:
            raw = ctx.artifacts.read_bytes(str(rec.get("path") or ""))
            zf = zipfile.ZipFile(io.BytesIO(raw))
            names = sorted(zf.namelist())
            manifest = json.loads(zf.read("scene_manifest.json").decode("utf-8"))
            embedded = zf.read("assets/part.stl")
            import ast as _ast

            script_ok = isinstance(_ast.parse(zf.read("render_scene.py").decode("utf-8")), _ast.Module)
        except Exception:
            names, manifest, embedded, script_ok = [], {}, b"", False
        stl_sha = (ctx.blackboard.get("stl_artifact") or {}).get("sha256")
        return [
            _chk("zip_valid", "Blender 工程包为合法 zip 且条目齐全", names == ["README_BLENDER.txt", "assets/part.stl", "render_scene.py", "scene_manifest.json"], str(names)),
            _chk("script_parses", "render_scene.py 通过 AST 语法解析", script_ok),
            _chk("dry_run_honest", "清单诚实标注 dry_run=true / executed=false / 无渲染输出", manifest.get("dry_run") is True and manifest.get("executed") is False and manifest.get("has_rendered_output") is False),
            _chk("embedded_stl_sha", "嵌入 STL 字节与导出 STL SHA-256 一致", sha256_hex(embedded) == stl_sha),
            _chk("blender_not_executed", "诚实标注未执行 Blender 渲染", output.get("blender_render_executed") is False),
        ]


# --------------------------------------------------------------------------- #
# 9) File Agent
# --------------------------------------------------------------------------- #
class FileAgent(BaseAgent):
    role = "File"
    description = "文件管理和交付：产物清单 + SHA-256 封装；红线动作（发布/安装/花钱/删除）停在确认门禁后执行"
    external_dependencies = {"red_line_actions": "blocked_until_confirmed", "remote_publish": "not_executed_without_approval"}
    TOOLS = {"file.package": "_tool_package", "file.high_risk_action": "_tool_high_risk_action"}

    def _tool_package(self, ctx: ToolContext) -> ToolResult:
        from ais.agents.contracts import PACKAGE_SCHEMA_VERSION

        store = ctx.artifacts
        ver = store.verify_all()
        records = store.records_dict()
        required = [r for r in records if r["path"] in ("artifacts/part.step", "artifacts/part.stl")]
        required_paths = {r["path"] for r in required}
        manifest_doc = {
            "schema_version": PACKAGE_SCHEMA_VERSION,
            "run_id": ctx.run_id,
            "project_name": ctx.request.project_name,
            "template_id": ctx.blackboard.get("template_id"),
            "resolved_params": ctx.blackboard.get("resolved_params"),
            "artifact_count": len(records),
            "artifacts_total_bytes": sum(int(r["bytes"]) for r in records),
            "artifacts": records,
            "core_artifacts_present": {
                "part.step": "artifacts/part.step" in required_paths,
                "part.stl": "artifacts/part.stl" in required_paths,
            },
            "verification": ver,
            "honest_boundaries": {
                "llm_api_called": False,
                "external_network_called": False,
                "vlm_invoked": False,
                "fea_3d_performed": False,
                "cfd_performed": False,
                "blender_render_executed": False,
                "dimension_recognition_performed": False,
                "note": "全流程纯本地确定性执行；外部 LLM/VLM/Blender/FEA 均未调用，不做任何伪造。",
            },
        }
        raw = canonical_json(manifest_doc).encode("utf-8")
        rec = store.write_bytes("artifacts/manifest.json", raw, kind="manifest", producer_step=ctx.step_id)
        package_files = [r["path"] for r in records] + [rec["path"]]
        prior_bytes = sum(int(r["bytes"]) for r in records)
        output = {
            "agent": "File",
            "status": "ok",
            "llm_used": False,
            "manifest": rec,
            "artifact_count": len(records),
            "artifacts_total_bytes": prior_bytes,
            "package_total_bytes": prior_bytes + int(rec["bytes"]),
            "package_files": package_files,
            "verification": ver,
            "core_artifacts_present": manifest_doc["core_artifacts_present"],
            "honest_note": "交付清单由 File Agent 封装：每个产物带字节数与 SHA-256，并在写清单前把磁盘文件逐一重读复核。",
        }
        patch = {"manifest": rec, "package_files": package_files, "package_total_bytes": output["package_total_bytes"]}
        return ToolResult(output=output, bb_patch=patch)

    def _tool_high_risk_action(self, ctx: ToolContext) -> ToolResult:
        from ais.approval.gate import NotApprovedError

        conf = ctx.confirmation
        if not conf or conf.get("status") != "approved":
            raise GuardrailViolation(
                ERR_CONFIRMATION_REQUIRED,
                "red-line action requires explicit user confirmation before execution",
                action=(conf or {}).get("action"),
                request_id=(conf or {}).get("request_id"),
            )
        action = str(conf["action"])
        request_id = str(conf["request_id"])
        handler = None
        if ctx.request.action_handlers:
            handler = ctx.request.action_handlers.get(action)
            if handler is None:
                # allow handler_key lookup by any custom key matching the action handler keys with prefix
                handler = ctx.request.action_handlers.get(f"action:{action}")
        if handler is None:
            raise DeterministicToolError(
                ERR_CONFIRMATION_HANDLER_MISSING,
                f"no action handler registered for approved red-line action {action!r}",
                action=action,
                request_id=request_id,
            )
        try:
            result = ctx.gate.execute(request_id, lambda req: handler(dict(req.payload)))
        except NotApprovedError as exc:
            raise GuardrailViolation(ERR_CONFIRMATION_REQUIRED, f"red-line action {action!r} was not approved", action=action, request_id=request_id) from None
        output = {
            "agent": "File",
            "status": "ok",
            "llm_used": False,
            "executed": True,
            "action": action,
            "request_id": request_id,
            "request_status": "approved",
            "decided_by": conf.get("decided_by"),
            "handler_result": _jsonable(result),
            "side_effect_after_confirmation": True,
        }
        patch = {"confirmation_result": {"action": action, "request_id": request_id, "executed": True}}
        return ToolResult(output=output, bb_patch=patch)

    def post_check(self, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        if tool == "file.package":
            rec = output.get("manifest") or {}
            try:
                raw = ctx.artifacts.read_bytes("artifacts/manifest.json")
                manifest = json.loads(raw.decode("utf-8"))
            except Exception:
                raw, manifest = b"", {}
            files = set(output.get("package_files") or [])
            return [
                _chk("manifest_written", "manifest.json 已落盘且 SHA 一致", sha256_hex(raw) == rec.get("sha256") and bool(raw)),
                _chk("verification_all_ok", "写清单前所有产物磁盘复核通过", (output.get("verification") or {}).get("all_ok") is True),
                _chk("core_present", "核心产物 part.step + part.stl 均在清单中", all((output.get("core_artifacts_present") or {}).values())),
                _chk("manifest_counts", "清单计数与文件列表一致", manifest.get("artifact_count") == len(output.get("package_files") or []) - 1),
                _chk("package_files_contain_manifest", "交付文件列表包含 manifest.json", "artifacts/manifest.json" in files),
            ]
        conf = ctx.confirmation or {}
        return [
            _chk("executed_after_approval", "红线动作仅在批准后执行", output.get("executed") is True and output.get("request_status") == "approved"),
            _chk("action_matches_confirmation", "执行动作与确认记录一致", output.get("action") == conf.get("action") and output.get("request_id") == conf.get("request_id")),
        ]


# --------------------------------------------------------------------------- #
# 10) Coordinator Agent (descriptor + rule engine lives in orchestrator.py)
# --------------------------------------------------------------------------- #
class CoordinatorAgent(BaseAgent):
    role = "Coordinator"
    description = "协调各个 Agent：DAG 调度、重试/返工、断点存档、进度事件、确认门禁与四类硬上限执行"
    execution_mode = "deterministic_rule_engine"
    external_dependencies = {}
    TOOLS: dict[str, str] = {}

    def describe(self) -> dict[str, Any]:
        d = super().describe()
        d["tools"] = ["orchestrator.schedule", "orchestrator.retry", "orchestrator.checkpoint", "orchestrator.progress", "approval.gate"]
        return d


def build_agent_roster() -> dict[str, BaseAgent]:
    """Instantiate all 10 role agents (real classes, not dict placeholders)."""
    agents: list[BaseAgent] = [
        RequirementAgent(),
        VisionAgent(),
        PromptAgent(),
        PlanningAgent(),
        CADAgent(),
        EngineeringAgent(),
        ReviewAgent(),
        RenderingAgent(),
        FileAgent(),
        CoordinatorAgent(),
    ]
    return {a.role: a for a in agents}


__all__ = [
    "ToolContext",
    "ToolResult",
    "BaseAgent",
    "RequirementAgent",
    "VisionAgent",
    "PromptAgent",
    "PlanningAgent",
    "CADAgent",
    "EngineeringAgent",
    "ReviewAgent",
    "RenderingAgent",
    "FileAgent",
    "CoordinatorAgent",
    "build_agent_roster",
    "select_template",
    "derive_kb_metrics",
]
