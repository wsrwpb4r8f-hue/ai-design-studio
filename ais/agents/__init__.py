"""E1 multi-agent orchestration package (10 roles, deterministic local).

Public entry points::

    from ais.agents import MultiAgentOrchestrator, OrchestrationRequest, GuardConfig

    orch = MultiAgentOrchestrator()
    result = orch.run(OrchestrationRequest(text="设计一个铝制散热片底座 ...", output_dir="out/e1"))
"""

from ais.agents.contracts import (
    AGENT_ROLES,
    RED_LINE_ACTIONS,
    DeterministicToolError,
    GuardrailViolation,
    OrchestrationError,
    OrchestrationRequest,
    OrchestrationResult,
    PlanningError,
    PlanStep,
    ProgressEvent,
    ReviewFailure,
    StepResult,
    TaskPlan,
    TransientToolError,
)
from ais.agents.guards import ConfirmationGate, GuardConfig, PermissionPolicy
from ais.agents.orchestrator import MultiAgentOrchestrator, ToolRegistry
from ais.agents.roles import build_agent_roster

__all__ = [
    "AGENT_ROLES",
    "RED_LINE_ACTIONS",
    "GuardConfig",
    "PermissionPolicy",
    "ConfirmationGate",
    "OrchestrationRequest",
    "OrchestrationResult",
    "OrchestrationError",
    "PlanningError",
    "GuardrailViolation",
    "TransientToolError",
    "DeterministicToolError",
    "ReviewFailure",
    "PlanStep",
    "TaskPlan",
    "StepResult",
    "ProgressEvent",
    "ToolRegistry",
    "MultiAgentOrchestrator",
    "build_agent_roster",
]
