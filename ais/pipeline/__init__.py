"""Deterministic pipeline + M3 single-agent closed-loop orchestrator.

- ``parametric``: PartSpec -> sandbox build -> measure -> C1-C5 -> param edit (0 LLM)
- ``agent``: single-agent state machine (Clarify/Spec -> CodeGen -> sandbox ->
  C1-C5 -> ≤3 repairs -> PREVIEW_READY / NEEDS_HUMAN)
"""

from ais.pipeline.agent import (
    MAX_CLARIFY_QUESTIONS,
    MAX_LLM_CALLS,
    MAX_REPAIR,
    AgentConfigError,
    AgentError,
    AgentLLMContractError,
    AgentRunResult,
    AgentState,
    AgentStateError,
    LLMBudgetExceeded,
    SingleAgentOrchestrator,
)
from ais.pipeline.parametric import PartRunResult, recompute_with_edits, run_part

__all__ = [
    "AgentConfigError",
    "AgentError",
    "AgentLLMContractError",
    "AgentRunResult",
    "AgentState",
    "AgentStateError",
    "LLMBudgetExceeded",
    "MAX_CLARIFY_QUESTIONS",
    "MAX_LLM_CALLS",
    "MAX_REPAIR",
    "PartRunResult",
    "SingleAgentOrchestrator",
    "recompute_with_edits",
    "run_part",
]
