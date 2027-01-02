"""D2 提示词工程（模块 B）：对比保留 / 矛盾检查 / 路线推荐 / 多轮修改。

纯 stdlib + 确定性规则引擎：零新依赖、零外呼、零密钥、零 LLM、零仿真。
本包**不修改** ``ais/llm/prompts.py`` 等受保护文件，也不修改 ``ais/server.py``。
"""

from __future__ import annotations

from ais.prompt_eng.contradictions import CONTRADICTION_DISCLAIMER, RULE_IDS, detect_contradictions
from ais.prompt_eng.dialogue import DialogueSession, detect_destructive, merge_patch, parse_instruction
from ais.prompt_eng.errors import ERROR_HTTP_STATUS, PromptEngError
from ais.prompt_eng.revision import (
    COMPLETENESS_WEIGHTS,
    DEFAULT_TOLERANCE_BY_PROCESS,
    PromptRevision,
    RevisionChain,
    build_initial_state,
    build_optimized_text,
    diff_states,
    optimize_prompt,
    unified_diff_text,
)
from ais.prompt_eng.routes import CRITERIA_ORDER, ROUTE_DISCLAIMER, ROUTE_NAMES, recommend_routes
from ais.prompt_eng.schema import (
    FIELD_LABELS,
    FIELD_ORDER,
    MATERIAL_IDS,
    MATERIAL_LABELS,
    PROCESS_IDS,
    PROCESS_LABELS,
    validate_state,
)

MODULE_NAME = "prompt_engineering"
MODULE_VERSION = "1.0.0"

__all__ = [
    "MODULE_NAME",
    "MODULE_VERSION",
    "PromptEngError",
    "ERROR_HTTP_STATUS",
    "PromptRevision",
    "RevisionChain",
    "optimize_prompt",
    "build_initial_state",
    "build_optimized_text",
    "diff_states",
    "unified_diff_text",
    "DEFAULT_TOLERANCE_BY_PROCESS",
    "COMPLETENESS_WEIGHTS",
    "detect_contradictions",
    "RULE_IDS",
    "CONTRADICTION_DISCLAIMER",
    "recommend_routes",
    "CRITERIA_ORDER",
    "ROUTE_NAMES",
    "ROUTE_DISCLAIMER",
    "DialogueSession",
    "parse_instruction",
    "merge_patch",
    "detect_destructive",
    "FIELD_ORDER",
    "FIELD_LABELS",
    "PROCESS_IDS",
    "PROCESS_LABELS",
    "MATERIAL_IDS",
    "MATERIAL_LABELS",
    "validate_state",
]
