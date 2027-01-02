"""E1 multi-agent orchestration contracts (10 roles, DAG plan, results, events).

Pure-stdlib data contracts for the deterministic, local-only multi-agent
orchestrator.  Every structure here is JSON-serialisable and carries explicit
status/provenance fields so partial and honest outcomes can be checkpointed,
resumed and reported without pretending external work happened.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

# --------------------------------------------------------------------------- #
# The 10 roles from the product requirements (Phase 5: AI Agent system)
# --------------------------------------------------------------------------- #
AGENT_ROLES: tuple[str, ...] = (
    "Requirement",
    "Vision",
    "Prompt",
    "Planning",
    "CAD",
    "Engineering",
    "Review",
    "Rendering",
    "File",
    "Coordinator",
)

#: Red-line actions that may NEVER run without explicit user confirmation.
#: (kept in sync with ``ais.approval.gate.RED_LINE_ACTIONS``)
RED_LINE_ACTIONS: tuple[str, ...] = (
    "publish_github",
    "install_software",
    "spend_money",
    "delete_file",
)

# --------------------------------------------------------------------------- #
# status constants
# --------------------------------------------------------------------------- #
STATUS_PENDING = "pending"
STATUS_RUNNING = "running"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
STATUS_AWAITING_CONFIRMATION = "awaiting_confirmation"
STATUS_BLOCKED = "blocked"
STATUS_INTERRUPTED = "interrupted"
STATUS_BLOCKED_BY_CONFIRMATION = "blocked_by_confirmation"
STATUS_NOT_EXECUTED = "not_executed"

STEP_FINAL_STATUSES: frozenset[str] = frozenset(
    {STATUS_SUCCEEDED, STATUS_FAILED, STATUS_SKIPPED, STATUS_BLOCKED}
)

# --------------------------------------------------------------------------- #
# error codes
# --------------------------------------------------------------------------- #
ERR_LOOP_LIMIT = "LOOP_LIMIT_EXCEEDED"
ERR_MAX_STEPS = "MAX_STEPS_EXCEEDED"
ERR_TIME_BUDGET = "TIME_BUDGET_EXCEEDED"
ERR_STEP_TIMEOUT = "STEP_TIMEOUT"
ERR_RESOURCE_BYTES = "RESOURCE_LIMIT_OUTPUT_BYTES"
ERR_RESOURCE_FILES = "RESOURCE_LIMIT_FILES"
ERR_RESOURCE_STEP_OUTPUT = "RESOURCE_LIMIT_STEP_OUTPUT"
ERR_PERMISSION_TOOL = "PERMISSION_DENIED_TOOL"
ERR_PERMISSION_PATH = "PERMISSION_DENIED_PATH"
ERR_CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
ERR_RESULT_CHECK_FAILED = "RESULT_CHECK_FAILED"
ERR_REVIEW_REJECTED = "REVIEW_REJECTED"
ERR_REVIEW_REWORK_EXHAUSTED = "REVIEW_REWORK_EXHAUSTED"
ERR_CHECKPOINT_CORRUPTED = "CHECKPOINT_CORRUPTED"
ERR_CHECKPOINT_NOT_FOUND = "CHECKPOINT_NOT_FOUND"
ERR_CONFIRMATION_HANDLER_MISSING = "CONFIRMATION_HANDLER_MISSING"
ERR_UNKNOWN_RED_LINE_ACTION = "UNKNOWN_RED_LINE_ACTION"

PLAN_VERSION = "e1.plan.v1"
CHECKPOINT_VERSION = "e1.checkpoint.v1"
PACKAGE_SCHEMA_VERSION = "e1.package.v1"


# --------------------------------------------------------------------------- #
# errors
# --------------------------------------------------------------------------- #
class OrchestrationError(RuntimeError):
    """Structured orchestration error (always carries a stable ``code``)."""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": _jsonable(self.details)}


class PlanningError(OrchestrationError):
    """Invalid / impossible plan (cycle, unknown dependency, invalid reorder...)."""


class GuardrailViolation(OrchestrationError):
    """Hard guardrail hit (loop / step budget / time / resources / permission)."""


class TransientToolError(OrchestrationError):
    """Transient tool failure — retryable with bounded exponential backoff."""


class DeterministicToolError(OrchestrationError):
    """Deterministic tool failure — NEVER retried (would loop pointlessly)."""


class ReviewFailure(DeterministicToolError):
    """Review agent rejected a result; may request a bounded rework cycle."""

    def __init__(self, message: str, *, findings: Sequence[dict[str, Any]] | None = None, reworkable: bool = True, **details: Any):
        super().__init__(ERR_REVIEW_REJECTED, message, findings=list(findings or []), **details)
        self.findings: list[dict[str, Any]] = list(findings or [])
        self.reworkable = bool(reworkable)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _jsonable(obj: Any) -> Any:
    """Convert common python values to JSON-safe structures deterministically."""
    if obj is None or isinstance(obj, (str, bool, int, float)):
        return obj
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in sorted(obj.items(), key=lambda kv: str(kv[0]))}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (set, frozenset)):
        return sorted(_jsonable(v) for v in obj)
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, bytes):
        return f"<bytes:{len(obj)}:{hashlib.sha256(obj).hexdigest()}>"
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _jsonable(obj.to_dict())
    return str(obj)


def canonical_json(obj: Any) -> str:
    """Deterministic canonical JSON text (sorted keys, compact separators)."""
    return json.dumps(_jsonable(obj), sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_hex(data: bytes | str) -> str:
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    return hashlib.sha256(raw).hexdigest()


# --------------------------------------------------------------------------- #
# plan DAG
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PlanStep:
    """One node of the orchestration DAG."""

    step_id: str
    agent: str
    tool: str
    depends_on: tuple[str, ...] = ()
    optional: bool = False
    description: str = ""
    requires_confirmation: bool = False
    high_risk_action: str | None = None
    risk_payload: dict[str, Any] = field(default_factory=dict)
    risk_reason: str = ""
    handler_key: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent": self.agent,
            "tool": self.tool,
            "depends_on": list(self.depends_on),
            "optional": bool(self.optional),
            "description": self.description,
            "requires_confirmation": bool(self.requires_confirmation),
            "high_risk_action": self.high_risk_action,
            "risk_payload": _jsonable(self.risk_payload),
            "risk_reason": self.risk_reason,
            "handler_key": self.handler_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "PlanStep":
        return cls(
            step_id=str(data["step_id"]),
            agent=str(data["agent"]),
            tool=str(data["tool"]),
            depends_on=tuple(str(x) for x in (data.get("depends_on") or ())),
            optional=bool(data.get("optional", False)),
            description=str(data.get("description") or ""),
            requires_confirmation=bool(data.get("requires_confirmation", False)),
            high_risk_action=(str(data["high_risk_action"]) if data.get("high_risk_action") else None),
            risk_payload=dict(data.get("risk_payload") or {}),
            risk_reason=str(data.get("risk_reason") or ""),
            handler_key=(str(data["handler_key"]) if data.get("handler_key") else None),
        )


_SAFE_STEP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,63}$")
MAX_PLAN_STEPS = 64


@dataclass(frozen=True)
class TaskPlan:
    """Deterministic DAG of steps (ordered step list + dependency edges + skips)."""

    steps: tuple[PlanStep, ...]
    skipped: dict[str, str] = field(default_factory=dict)
    plan_version: str = PLAN_VERSION

    # -- lookup --------------------------------------------------------- #
    def step_map(self) -> dict[str, PlanStep]:
        return {s.step_id: s for s in self.steps}

    def step(self, step_id: str) -> PlanStep:
        for s in self.steps:
            if s.step_id == step_id:
                return s
        raise PlanningError("PLAN_UNKNOWN_STEP", f"unknown step_id {step_id!r}")

    def active_steps(self) -> list[PlanStep]:
        return [s for s in self.steps if s.step_id not in self.skipped]

    # -- validation ------------------------------------------------------ #
    def validate(self) -> "TaskPlan":
        if len(self.steps) > MAX_PLAN_STEPS:
            raise PlanningError("PLAN_TOO_LARGE", f"plan has {len(self.steps)} steps (max {MAX_PLAN_STEPS})")
        ids: list[str] = []
        for s in self.steps:
            if not _SAFE_STEP_ID_RE.match(s.step_id):
                raise PlanningError("PLAN_INVALID_STEP_ID", f"invalid step_id {s.step_id!r}")
            if s.agent not in AGENT_ROLES or s.agent == "Coordinator":
                raise PlanningError("PLAN_UNKNOWN_AGENT", f"step {s.step_id!r} has invalid agent {s.agent!r}")
            if not s.tool or not isinstance(s.tool, str):
                raise PlanningError("PLAN_INVALID_TOOL", f"step {s.step_id!r} has no tool")
            if s.requires_confirmation and s.high_risk_action not in RED_LINE_ACTIONS:
                raise PlanningError(
                    ERR_UNKNOWN_RED_LINE_ACTION,
                    f"step {s.step_id!r} requires confirmation for unknown red-line action {s.high_risk_action!r}",
                    allowed=list(RED_LINE_ACTIONS),
                )
            ids.append(s.step_id)
        if len(set(ids)) != len(ids):
            dup = sorted({i for i in ids if ids.count(i) > 1})
            raise PlanningError("PLAN_DUPLICATE_STEP", f"duplicate step_id(s): {dup}")
        id_set = set(ids)
        for s in self.steps:
            for dep in s.depends_on:
                if dep == s.step_id:
                    raise PlanningError("PLAN_CYCLE", f"step {s.step_id!r} depends on itself")
                if dep not in id_set:
                    raise PlanningError("PLAN_UNKNOWN_DEPENDENCY", f"step {s.step_id!r} depends on unknown step {dep!r}")
        for k in self.skipped:
            if k not in id_set:
                raise PlanningError("PLAN_UNKNOWN_STEP", f"skipped step {k!r} is not in the plan")
        # cycle detection (Kahn) over the full graph
        self._kahn(order=None)
        return self

    def _kahn(self, order: Mapping[str, int] | None) -> list[str]:
        active = self.active_steps()
        active_ids = {s.step_id for s in active}
        deps: dict[str, set[str]] = {}
        for s in active:
            deps[s.step_id] = {d for d in s.depends_on if d in active_ids}
        idx = {sid: i for i, sid in enumerate(order.keys())} if order is not None else None
        base_pos = {s.step_id: i for i, s in enumerate(self.steps)}

        def sort_key(sid: str) -> tuple[int, int, str]:
            if idx is not None and sid in idx:
                return (0, idx[sid], sid)
            return (1, base_pos[sid], sid)

        remaining = {sid: set(d) for sid, d in deps.items()}
        done: list[str] = []
        ready = sorted([sid for sid, d in remaining.items() if not d], key=sort_key)
        while ready:
            cur = ready.pop(0)
            done.append(cur)
            for sid, d in remaining.items():
                if cur in d:
                    d.discard(cur)
                    if not d and sid not in done and sid not in ready:
                        ready.append(sid)
            ready.sort(key=sort_key)
        if len(done) != len(active_ids):
            stuck = sorted(active_ids - set(done))
            raise PlanningError("PLAN_CYCLE", f"dependency cycle detected among steps: {stuck}")
        return done

    def topological_order(self) -> list[str]:
        """Dependency-respecting execution order (stable on plan list order)."""
        return self._kahn(order=None)

    # -- skip / reorder -------------------------------------------------- #
    def skip(self, step_ids: Sequence[str], reason: str = "requested") -> "TaskPlan":
        """Return a copy with the given optional steps skipped (dependents tolerate absence)."""
        skip_map = dict(self.skipped)
        by_id = self.step_map()
        for sid in step_ids:
            if sid not in by_id:
                raise PlanningError("PLAN_UNKNOWN_STEP", f"cannot skip unknown step {sid!r}")
            if not by_id[sid].optional:
                raise PlanningError("STEP_NOT_OPTIONAL", f"step {sid!r} is not optional and cannot be skipped")
            skip_map[sid] = str(reason)
        return TaskPlan(steps=self.steps, skipped=skip_map, plan_version=self.plan_version).validate()

    def reorder(self, order: Sequence[str]) -> "TaskPlan":
        """Return a copy with active steps explicitly reordered (must remain dependency-valid)."""
        active = self.active_steps()
        active_ids = {s.step_id for s in active}
        seq = [str(x) for x in order]
        if len(seq) != len(set(seq)) or set(seq) != active_ids:
            raise PlanningError(
                "PLAN_REORDER_INVALID",
                "reorder must list every active step_id exactly once",
                expected=sorted(active_ids),
                got=seq,
            )
        pos = {sid: i for i, sid in enumerate(seq)}
        for s in active:
            for dep in s.depends_on:
                if dep in active_ids and pos[dep] > pos[s.step_id]:
                    raise PlanningError(
                        "PLAN_REORDER_INVALID",
                        f"reorder puts {s.step_id!r} before its dependency {dep!r}",
                    )
        by_id = self.step_map()
        new_steps = tuple(by_id[sid] for sid in seq) + tuple(s for s in self.steps if s.step_id in self.skipped)
        return TaskPlan(steps=new_steps, skipped=dict(self.skipped), plan_version=self.plan_version).validate()

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_version": self.plan_version,
            "steps": [s.to_dict() for s in self.steps],
            "skipped": dict(self.skipped),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskPlan":
        plan = cls(
            steps=tuple(PlanStep.from_dict(s) for s in (data.get("steps") or ())),
            skipped=dict(data.get("skipped") or {}),
            plan_version=str(data.get("plan_version") or PLAN_VERSION),
        )
        return plan.validate()


# --------------------------------------------------------------------------- #
# requests / step results / events / result
# --------------------------------------------------------------------------- #
@dataclass
class OrchestrationRequest:
    """User request submitted to the multi-agent orchestrator."""

    text: str
    output_dir: str
    template_id: str | None = None
    params: dict[str, Any] | None = None
    material_id: str | None = None
    process: str | None = None
    image_bytes: bytes | None = None
    image_filename: str = "sketch.png"
    image_content_type: str = "image/png"
    skip_steps: tuple[str, ...] = ()
    plan_order_override: tuple[str, ...] | None = None
    stop_after_step: str | None = None
    high_risk_actions: list[dict[str, Any]] = field(default_factory=list)
    action_handlers: dict[str, Any] = field(default_factory=dict)
    project_name: str = "e1_run"
    review_mode: str = "standard"
    rework_enabled: bool = True

    def meta_dict(self) -> dict[str, Any]:
        """Serialisable subset persisted in checkpoint / plan (no bytes, no handlers)."""
        return {
            "text": self.text,
            "template_id": self.template_id,
            "params": _jsonable(self.params or {}),
            "material_id": self.material_id,
            "process": self.process,
            "image_filename": self.image_filename,
            "image_content_type": self.image_content_type,
            "has_image": self.image_bytes is not None,
            "skip_steps": list(self.skip_steps),
            "plan_order_override": list(self.plan_order_override) if self.plan_order_override else None,
            "high_risk_actions": _jsonable(self.high_risk_actions or []),
            "project_name": self.project_name,
            "review_mode": self.review_mode,
            "rework_enabled": bool(self.rework_enabled),
        }


@dataclass
class StepResult:
    step_id: str
    agent: str
    tool: str
    status: str = STATUS_PENDING
    attempts: int = 0
    elapsed_ms: float = 0.0
    output: dict[str, Any] = field(default_factory=dict)
    output_sha256: str = ""
    bb_patch: dict[str, Any] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    checks: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STATUS_SUCCEEDED

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent": self.agent,
            "tool": self.tool,
            "status": self.status,
            "attempts": int(self.attempts),
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "output": _jsonable(self.output),
            "output_sha256": self.output_sha256,
            "bb_patch": _jsonable(self.bb_patch),
            "artifacts": _jsonable(self.artifacts),
            "checks": _jsonable(self.checks),
            "error": _jsonable(self.error),
            "detail": _jsonable(self.detail),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "StepResult":
        return cls(
            step_id=str(data["step_id"]),
            agent=str(data["agent"]),
            tool=str(data["tool"]),
            status=str(data.get("status") or STATUS_PENDING),
            attempts=int(data.get("attempts") or 0),
            elapsed_ms=float(data.get("elapsed_ms") or 0.0),
            output=dict(data.get("output") or {}),
            output_sha256=str(data.get("output_sha256") or ""),
            bb_patch=dict(data.get("bb_patch") or {}),
            artifacts=list(data.get("artifacts") or []),
            checks=list(data.get("checks") or []),
            error=(dict(data["error"]) if data.get("error") else None),
            detail=dict(data.get("detail") or {}),
        )


@dataclass
class ProgressEvent:
    """Structured progress event emitted for every orchestration transition."""

    seq: int
    event: str
    run_id: str
    step_id: str | None
    step_index: int
    total_steps: int
    percent: float
    agent: str | None
    status: str
    elapsed_ms: float
    timestamp: float
    detail: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": int(self.seq),
            "event": self.event,
            "run_id": self.run_id,
            "step_id": self.step_id,
            "step_index": int(self.step_index),
            "total_steps": int(self.total_steps),
            "percent": round(float(self.percent), 1),
            "agent": self.agent,
            "status": self.status,
            "elapsed_ms": round(float(self.elapsed_ms), 3),
            "timestamp": round(float(self.timestamp), 6),
            "detail": _jsonable(self.detail),
        }


@dataclass
class OrchestrationResult:
    run_id: str
    status: str
    output_dir: str
    plan: dict[str, Any] = field(default_factory=dict)
    steps: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    confirmation: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    counters: dict[str, Any] = field(default_factory=dict)
    agents: dict[str, Any] = field(default_factory=dict)
    honest_boundaries: dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    progress: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _jsonable(
            {
                "run_id": self.run_id,
                "status": self.status,
                "output_dir": self.output_dir,
                "plan": self.plan,
                "steps": self.steps,
                "events": self.events,
                "artifacts": self.artifacts,
                "confirmation": self.confirmation,
                "error": self.error,
                "counters": self.counters,
                "agents": self.agents,
                "honest_boundaries": self.honest_boundaries,
                "elapsed_ms": round(float(self.elapsed_ms), 3),
                "progress": self.progress,
            }
        )

    def step(self, step_id: str) -> dict[str, Any] | None:
        for s in self.steps:
            if s.get("step_id") == step_id:
                return s
        return None


__all__ = [
    "AGENT_ROLES",
    "RED_LINE_ACTIONS",
    "PLAN_VERSION",
    "CHECKPOINT_VERSION",
    "PACKAGE_SCHEMA_VERSION",
    "STATUS_PENDING",
    "STATUS_RUNNING",
    "STATUS_SUCCEEDED",
    "STATUS_FAILED",
    "STATUS_SKIPPED",
    "STATUS_AWAITING_CONFIRMATION",
    "STATUS_BLOCKED",
    "STATUS_INTERRUPTED",
    "STATUS_BLOCKED_BY_CONFIRMATION",
    "STATUS_NOT_EXECUTED",
    "OrchestrationError",
    "PlanningError",
    "GuardrailViolation",
    "TransientToolError",
    "DeterministicToolError",
    "ReviewFailure",
    "PlanStep",
    "TaskPlan",
    "OrchestrationRequest",
    "StepResult",
    "ProgressEvent",
    "OrchestrationResult",
    "canonical_json",
    "sha256_hex",
]
