"""E1 multi-agent real orchestration engine (Coordinator + tool registry).

Deterministic, local-only orchestration of the 10 roles with the 8 required
mechanisms and 4 hard guardrails:

1. multi-step planning  — validated DAG (``TaskPlan``) with dependency order,
   skip + reorder + bounded rework re-planning;
2. real tool calls      — every step invokes an existing pure-local repository
   function (build123d, prompt engineering, knowledge base, soft raster...);
3. result checks        — per-step post-condition validation (``agent.post_check``)
   that fails the step or triggers a rework cycle;
4. failure retry        — bounded exponential backoff for transient errors only;
   deterministic errors are never retried;
5. intermediate results — every step output + artifact persisted with SHA-256
   and resumable from a checkpoint (integrity verified on resume);
6. progress display     — structured events (step no., percent, agent, status,
   elapsed) via callback + ``events.jsonl`` + snapshot;
7. confirmation gate    — red-line actions stop at ``awaiting_confirmation``
   until explicitly approved (via ``ais.approval.gate``);
8. hard guardrails      — loop/step budget, time budget, resource limits,
   permission whitelist (see ``guards.py``).
"""

from __future__ import annotations

import copy
import json
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.agents.artifacts import ArtifactStore
from ais.agents.checkpoint import (
    APPROVALS_NAME,
    EVENTS_NAME,
    PLAN_NAME,
    atomic_write_json,
    checkpoint_path,
    load_checkpoint,
    new_checkpoint,
    save_checkpoint,
    verify_checkpoint_integrity,
    write_step_output,
)
from ais.agents.contracts import (
    AGENT_ROLES,
    ERR_LOOP_LIMIT,
    ERR_MAX_STEPS,
    ERR_PERMISSION_TOOL,
    ERR_RESOURCE_STEP_OUTPUT,
    ERR_RESULT_CHECK_FAILED,
    ERR_REVIEW_REJECTED,
    ERR_REVIEW_REWORK_EXHAUSTED,
    ERR_STEP_TIMEOUT,
    ERR_TIME_BUDGET,
    STATUS_AWAITING_CONFIRMATION,
    STATUS_BLOCKED,
    STATUS_BLOCKED_BY_CONFIRMATION,
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    STATUS_NOT_EXECUTED,
    STATUS_PENDING,
    STATUS_RUNNING,
    STATUS_SKIPPED,
    STATUS_SUCCEEDED,
    DeterministicToolError,
    GuardrailViolation,
    OrchestrationError,
    OrchestrationRequest,
    OrchestrationResult,
    PlanStep,
    PlanningError,
    ProgressEvent,
    ReviewFailure,
    StepResult,
    TaskPlan,
    TransientToolError,
    _jsonable,
    canonical_json,
    sha256_hex,
)
from ais.agents.guards import (
    CONFIRM_APPROVED,
    CONFIRM_PENDING,
    CONFIRM_REJECTED,
    ConfirmationGate,
    GuardConfig,
    PermissionPolicy,
)
from ais.agents.roles import BaseAgent, PlanningAgent, ReviewAgent, ToolContext, build_agent_roster

# --------------------------------------------------------------------------- #
# Tool registry (role -> tools, single defensive dispatch point)
# --------------------------------------------------------------------------- #


class ToolRegistry:
    """Maps the 10 role agents to their whitelisted tools (double permission check)."""

    def __init__(self, policy: PermissionPolicy | None = None):
        self.policy = policy or PermissionPolicy()
        self.agents: dict[str, BaseAgent] = build_agent_roster()
        self._owner: dict[str, str] = {}
        for role, agent in self.agents.items():
            for tool in agent.tools():
                if tool in self._owner:
                    raise RuntimeError(f"duplicate tool {tool!r} owned by {self._owner[tool]!r} and {role!r}")
                self._owner[tool] = role

    def get_agent(self, role: str) -> BaseAgent:
        if role not in self.agents:
            raise PlanningError("PLAN_UNKNOWN_AGENT", f"unknown agent role {role!r}")
        return self.agents[role]

    def owner_of(self, tool: str) -> str | None:
        return self._owner.get(tool)

    def check_dispatch(self, role: str, tool: str) -> None:
        self.policy.check_tool(role, tool)
        owner = self._owner.get(tool)
        if owner is None:
            raise GuardrailViolation(ERR_PERMISSION_TOOL, f"tool {tool!r} is not registered in the tool registry", role=role, tool=tool)
        if owner != role:
            raise GuardrailViolation(
                ERR_PERMISSION_TOOL,
                f"tool {tool!r} belongs to {owner!r}; role {role!r} may not invoke it",
                role=role,
                tool=tool,
                owner=owner,
            )

    def invoke(self, role: str, tool: str, ctx: ToolContext):
        self.check_dispatch(role, tool)
        return self.agents[role].invoke(tool, ctx)

    def post_check(self, role: str, tool: str, output: dict[str, Any], ctx: ToolContext) -> list[dict[str, Any]]:
        return list(self.agents[role].post_check(tool, output, ctx))

    def roster_description(self) -> dict[str, Any]:
        return {role: agent.describe() for role, agent in self.agents.items()}


# --------------------------------------------------------------------------- #
# internal run state
# --------------------------------------------------------------------------- #
@dataclass
class _RunState:
    run_id: str
    run_dir: Path
    request: OrchestrationRequest
    plan: TaskPlan
    ckpt: dict[str, Any]
    blackboard: dict[str, Any]
    results: dict[str, StepResult]
    artifacts: ArtifactStore
    gate: ConfirmationGate
    events: list[dict[str, Any]]
    clock_start: float
    elapsed_base_ms: float
    fresh: bool
    interrupt_fired: bool = False


class MultiAgentOrchestrator:
    """Coordinator-driven deterministic multi-agent orchestrator."""

    def __init__(
        self,
        *,
        guards: GuardConfig | None = None,
        policy: PermissionPolicy | None = None,
        registry: ToolRegistry | None = None,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
        progress_callback: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.guards = guards or GuardConfig()
        self.policy = policy or PermissionPolicy()
        self.registry = registry or ToolRegistry(self.policy)
        self._clock: Callable[[], float] = clock or time.monotonic
        self._sleep: Callable[[float], None] = sleeper or time.sleep
        self._progress_callback = progress_callback
        self._latest_snapshot: dict[str, Any] = {}
        self._runners: dict[str, _RunState] = {}
        self._event_sink: list[dict[str, Any]] | None = None

    # ------------------------------------------------------------------ #
    # public: run / resume / approve / reject
    # ------------------------------------------------------------------ #
    def run(self, request: OrchestrationRequest, plan: TaskPlan | None = None) -> OrchestrationResult:
        if not isinstance(request, OrchestrationRequest):
            raise TypeError("request must be an OrchestrationRequest")
        run_dir = Path(request.output_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        if checkpoint_path(run_dir).exists():
            raise OrchestrationError(
                "RUN_DIR_IN_USE",
                "output_dir already contains a checkpoint; use resume() or a fresh directory",
                output_dir=str(run_dir),
            )
        planning_agent = self.registry.get_agent("Planning")
        assert isinstance(planning_agent, PlanningAgent)
        task_plan = plan if plan is not None else planning_agent.build_plan(request)
        task_plan.validate()

        # persist optional input image copy (inputs/ is outside artifact budget)
        if request.image_bytes is not None:
            _save_input_image(run_dir, request)

        run_id = "e1-" + uuid.uuid4().hex[:12]
        started_at = time.time()
        ckpt = new_checkpoint(run_id, task_plan.to_dict(), request.meta_dict(), started_at=started_at)
        atomic_write_json(run_dir / PLAN_NAME, task_plan.to_dict())
        artifacts = ArtifactStore(
            run_dir,
            self.policy,
            max_output_bytes=self.guards.max_output_bytes,
            max_files=self.guards.max_files,
        )
        gate = ConfirmationGate(run_dir / APPROVALS_NAME)
        state = _RunState(
            run_id=run_id,
            run_dir=run_dir,
            request=request,
            plan=task_plan,
            ckpt=ckpt,
            blackboard={},
            results={},
            artifacts=artifacts,
            gate=gate,
            events=[],
            clock_start=self._clock(),
            elapsed_base_ms=0.0,
            fresh=True,
        )
        self._runners[str(run_dir.resolve())] = state
        # pre-populate skipped steps + emit skip events
        for sid, reason in task_plan.skipped.items():
            step = task_plan.step_map()[sid]
            state.results[sid] = StepResult(
                step_id=sid,
                agent=step.agent,
                tool=step.tool,
                status=STATUS_SKIPPED,
                detail={"reason": reason},
            )
        active_order = task_plan.topological_order()
        total = len(task_plan.steps)
        self._emit(
            state,
            "run_started",
            agent="Coordinator",
            status=STATUS_RUNNING,
            step_index=0,
            total_steps=total,
            percent=0.0,
            detail={
                "plan_steps": total,
                "active_steps": len(active_order),
                "skipped_steps": sorted(task_plan.skipped),
                "plan_version": task_plan.plan_version,
            },
        )
        for sid in task_plan.skipped:
            step = task_plan.step_map()[sid]
            self._emit(
                state,
                "step_skipped",
                step_id=sid,
                agent=step.agent,
                status=STATUS_SKIPPED,
                step_index=self._step_index(task_plan, sid),
                total_steps=total,
                percent=self._percent(state, total),
                detail={"reason": task_plan.skipped[sid]},
            )
        self._persist(state)
        return self._execute_loop(state)

    def resume(self, output_dir: str, *, request: OrchestrationRequest | None = None) -> OrchestrationResult:
        run_dir = Path(output_dir)
        ckpt = load_checkpoint(run_dir)
        status = str(ckpt.get("status") or "")
        if status == "succeeded":
            # idempotent: rebuild and return the finished result without re-running
            restored = verify_checkpoint_integrity(run_dir, ckpt)
            state = self._restore_state(run_dir, ckpt, restored, request)
            return self._build_result(state, STATUS_SUCCEEDED, None, final=True)
        if status in ("failed", "blocked_by_confirmation"):
            raise OrchestrationError(
                "RUN_NOT_RESUMABLE",
                f"run in {run_dir.name!r} ended with status {status!r} and cannot be resumed",
                status=status,
                output_dir=str(run_dir),
            )
        restored = verify_checkpoint_integrity(run_dir, ckpt)
        state = self._restore_state(run_dir, ckpt, restored, request)
        self._runners[str(run_dir.resolve())] = state
        active_order = state.plan.topological_order()
        total = len(state.plan.steps)
        self._emit(
            state,
            "run_resumed",
            agent="Coordinator",
            status=STATUS_RUNNING,
            step_index=0,
            total_steps=total,
            percent=self._percent(state, total),
            detail={
                "restored_steps": sorted(k for k, r in state.results.items() if r.status == STATUS_SUCCEEDED),
                "active_steps": len(active_order),
            },
        )
        return self._execute_loop(state)

    def approve(self, request_id: str, decided_by: str = "user") -> dict[str, Any]:
        state = self._runner_with_request(request_id)
        rec = state.gate.approve(request_id, decided_by=decided_by)
        state.ckpt["confirmation"] = rec
        self._persist(state)
        self._emit(
            state,
            "confirmation_decided",
            step_id=rec.get("step_id"),
            agent="Coordinator",
            status="approved",
            step_index=self._step_index(state.plan, str(rec.get("step_id") or "")),
            total_steps=len(state.plan.steps),
            percent=self._percent(state, len(state.plan.steps)),
            detail={"request_id": request_id, "action": rec.get("action"), "decision": "approved", "decided_by": decided_by},
        )
        return rec

    def reject(self, request_id: str, decided_by: str = "user") -> dict[str, Any]:
        state = self._runner_with_request(request_id)
        rec = state.gate.reject(request_id, decided_by=decided_by)
        state.ckpt["confirmation"] = rec
        self._persist(state)
        self._emit(
            state,
            "confirmation_decided",
            step_id=rec.get("step_id"),
            agent="Coordinator",
            status="rejected",
            step_index=self._step_index(state.plan, str(rec.get("step_id") or "")),
            total_steps=len(state.plan.steps),
            percent=self._percent(state, len(state.plan.steps)),
            detail={"request_id": request_id, "action": rec.get("action"), "decision": "rejected", "decided_by": decided_by},
        )
        return rec

    @property
    def latest_snapshot(self) -> dict[str, Any]:
        return dict(self._latest_snapshot)

    # ------------------------------------------------------------------ #
    # state restore
    # ------------------------------------------------------------------ #
    def _restore_state(
        self,
        run_dir: Path,
        ckpt: dict[str, Any],
        restored: dict[str, dict[str, Any]],
        request: OrchestrationRequest | None,
    ) -> _RunState:
        plan = TaskPlan.from_dict(ckpt["plan"])
        if request is None:
            request = self._request_from_meta(run_dir, dict(ckpt.get("request_meta") or {}))
        results: dict[str, StepResult] = {}
        for sid, meta in (ckpt.get("step_results") or {}).items():
            if sid in restored:
                doc = restored[sid]
                results[sid] = StepResult.from_dict({**meta, "output": doc["output"], "bb_patch": doc["bb_patch"]})
            else:
                results[sid] = StepResult.from_dict(meta)
        # skipped steps (from plan) exist even if not in checkpoint results
        for sid, reason in plan.skipped.items():
            if sid not in results:
                step = plan.step_map()[sid]
                results[sid] = StepResult(step_id=sid, agent=step.agent, tool=step.tool, status=STATUS_SKIPPED, detail={"reason": reason})
        # rebuild blackboard deterministically by replaying succeeded step patches in plan order
        blackboard: dict[str, Any] = {}
        ordered_success = [s.step_id for s in plan.steps if s.step_id in results and results[s.step_id].status == STATUS_SUCCEEDED]
        for sid in ordered_success:
            blackboard.update(copy.deepcopy(results[sid].bb_patch))
        artifacts = ArtifactStore(
            run_dir,
            self.policy,
            max_output_bytes=self.guards.max_output_bytes,
            max_files=self.guards.max_files,
        )
        all_records: list[dict[str, Any]] = []
        for sid in ordered_success:
            all_records.extend(results[sid].artifacts or [])
        artifacts.restore(all_records)
        gate = ConfirmationGate(run_dir / APPROVALS_NAME)
        if ckpt.get("confirmation"):
            gate.restore(ckpt["confirmation"])
        events = _load_events(run_dir)
        state = _RunState(
            run_id=str(ckpt["run_id"]),
            run_dir=run_dir,
            request=request,
            plan=plan,
            ckpt=ckpt,
            blackboard=blackboard,
            results=results,
            artifacts=artifacts,
            gate=gate,
            events=events,
            clock_start=self._clock(),
            elapsed_base_ms=float((ckpt.get("counters") or {}).get("total_elapsed_ms") or 0.0),
            fresh=False,
        )
        return state

    def _request_from_meta(self, run_dir: Path, meta: dict[str, Any]) -> OrchestrationRequest:
        image_bytes = None
        if meta.get("has_image"):
            p = run_dir / "inputs" / str(meta.get("image_filename") or "sketch.png")
            if p.is_file():
                image_bytes = p.read_bytes()
        return OrchestrationRequest(
            text=str(meta.get("text") or ""),
            output_dir=str(run_dir),
            template_id=meta.get("template_id"),
            params=dict(meta.get("params") or {}),
            material_id=meta.get("material_id"),
            process=meta.get("process"),
            image_bytes=image_bytes,
            image_filename=str(meta.get("image_filename") or "sketch.png"),
            image_content_type=str(meta.get("image_content_type") or "image/png"),
            skip_steps=tuple(meta.get("skip_steps") or ()),
            plan_order_override=tuple(meta["plan_order_override"]) if meta.get("plan_order_override") else None,
            stop_after_step=None,
            high_risk_actions=list(meta.get("high_risk_actions") or []),
            action_handlers={},
            project_name=str(meta.get("project_name") or "e1_run"),
            review_mode=str(meta.get("review_mode") or "standard"),
            rework_enabled=bool(meta.get("rework_enabled", True)),
        )

    # ------------------------------------------------------------------ #
    # execution loop
    # ------------------------------------------------------------------ #
    def _execute_loop(self, state: _RunState) -> OrchestrationResult:
        plan = state.plan
        order = plan.topological_order()
        idx_of = {sid: i for i, sid in enumerate(order)}
        steps_by_id = plan.step_map()
        total = len(plan.steps)
        i = 0
        while i < len(order):
            sid = order[i]
            step = steps_by_id[sid]
            existing = state.results.get(sid)
            if sid in plan.skipped or (existing is not None and existing.status == STATUS_SUCCEEDED):
                i += 1
                continue
            # dependency satisfaction check
            for dep in step.depends_on:
                if dep in plan.skipped:
                    continue
                dr = state.results.get(dep)
                if dr is None:
                    raise PlanningError("DEPENDENCY_UNSATISFIED", f"step {sid!r} ran before dependency {dep!r}")
                if dr.status == STATUS_SUCCEEDED:
                    continue
                dep_step = steps_by_id[dep]
                if dep_step.optional and dr.status in (STATUS_FAILED, STATUS_NOT_EXECUTED):
                    continue
                raise PlanningError("DEPENDENCY_UNSATISFIED", f"step {sid!r} dependency {dep!r} is {dr.status!r}")
            # total time budget guard before starting
            if self._elapsed_ms(state) > self.guards.total_timeout_s * 1000.0:
                return self._terminate_guard(state, GuardrailViolation(
                    ERR_TIME_BUDGET,
                    f"total time budget exceeded before step {sid!r}: {self._elapsed_ms(state):.0f} ms > {self.guards.total_timeout_s * 1000.0:.0f} ms",
                    elapsed_ms=round(self._elapsed_ms(state), 3),
                    total_timeout_s=self.guards.total_timeout_s,
                ), sid, total)
            outcome = self._run_step(state, step, i, total)
            kind = outcome["kind"]
            if kind == "awaiting":
                state.ckpt["status"] = STATUS_AWAITING_CONFIRMATION
                self._persist(state)
                return self._build_result(state, STATUS_AWAITING_CONFIRMATION, None, final=True)
            if kind == "blocked":
                state.ckpt["status"] = STATUS_BLOCKED_BY_CONFIRMATION
                self._persist(state)
                return self._build_result(state, STATUS_BLOCKED_BY_CONFIRMATION, None, final=True)
            if kind == "guardrail":
                return self._terminate_guard(state, outcome["error"], sid, total)
            if kind == "rework":
                review_step = step
                exc: ReviewFailure = outcome["error"]
                rounds = int(state.ckpt["counters"].get("rework_rounds") or 0)
                can_rework = (
                    bool(exc.reworkable)
                    and bool(state.request.rework_enabled)
                    and rounds < self.guards.max_rework_rounds
                )
                if can_rework:
                    planning_agent = self.registry.get_agent("Planning")
                    assert isinstance(planning_agent, PlanningAgent)
                    rework_ids = planning_agent.rework_plan(review_step.step_id, rounds + 1)
                    if rework_ids:
                        state.ckpt["counters"]["rework_rounds"] = rounds + 1
                        carried = state.ckpt["counters"].setdefault("carried_attempts", {})
                        for rid in rework_ids:
                            if rid in state.results:
                                carried[rid] = int(state.results[rid].attempts)
                                del state.results[rid]
                        self._emit(
                            state,
                            "rework_scheduled",
                            step_id=review_step.step_id,
                            agent="Planning",
                            status="rework_scheduled",
                            step_index=self._step_index(plan, review_step.step_id),
                            total_steps=total,
                            percent=self._percent(state, total),
                            detail={
                                "rework_round": rounds + 1,
                                "max_rework_rounds": self.guards.max_rework_rounds,
                                "reset_steps": rework_ids,
                                "failed_checks": [c.get("id") for c in (outcome.get("checks") or []) if not c.get("passed")],
                            },
                        )
                        self._persist(state)
                        i = min(idx_of[rid] for rid in rework_ids if rid in idx_of)
                        continue
                # rework not possible / exhausted: final failure
                res = outcome["result"]
                res.status = STATUS_FAILED
                code = ERR_REVIEW_REWORK_EXHAUSTED if (exc.reworkable and state.request.rework_enabled and self.guards.max_rework_rounds >= 1) else ERR_REVIEW_REJECTED
                res.error = {"code": code, "message": exc.message, "details": _jsonable(exc.details)}
                state.results[sid] = res
                self._emit(
                    state,
                    "step_failed",
                    step_id=sid,
                    agent=step.agent,
                    status=STATUS_FAILED,
                    step_index=self._step_index(plan, sid),
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"error": res.error, "attempts": res.attempts},
                )
                return self._finish_failed(state, res.error, total)
            if kind == "failed":
                res = outcome["result"]
                state.results[sid] = res
                if step.optional:
                    # optional steps may fail without aborting the run (honest recorded failure)
                    self._persist(state)
                    i += 1
                    continue
                return self._finish_failed(state, res.error, total)
            # kind == "done"
            res = outcome["result"]
            state.results[sid] = res
            if outcome.get("interrupted"):
                state.ckpt["status"] = STATUS_INTERRUPTED
                self._persist(state)
                self._emit(
                    state,
                    "run_paused",
                    step_id=sid,
                    agent="Coordinator",
                    status=STATUS_INTERRUPTED,
                    step_index=self._step_index(plan, sid),
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"stop_after_step": sid, "reason": "diagnostic_interrupt", "resumable": True},
                )
                return self._build_result(state, STATUS_INTERRUPTED, None, final=True)
            i += 1
        state.ckpt["status"] = STATUS_SUCCEEDED
        state.ckpt["error"] = None
        self._emit(
            state,
            "run_finished",
            agent="Coordinator",
            status=STATUS_SUCCEEDED,
            step_index=total,
            total_steps=total,
            percent=100.0,
            detail={"status": STATUS_SUCCEEDED, "steps_succeeded": sum(1 for r in state.results.values() if r.status == STATUS_SUCCEEDED)},
        )
        self._persist(state)
        return self._build_result(state, STATUS_SUCCEEDED, None, final=True)

    # ------------------------------------------------------------------ #
    # one step (with confirmation gate + bounded retries)
    # ------------------------------------------------------------------ #
    def _run_step(self, state: _RunState, step: PlanStep, order_index: int, total: int) -> dict[str, Any]:
        guards = self.guards
        plan = state.plan
        step_index = self._step_index(plan, step.step_id)
        res = StepResult(
            step_id=step.step_id,
            agent=step.agent,
            tool=step.tool,
            status=STATUS_PENDING,
            attempts=int((state.ckpt["counters"].get("carried_attempts") or {}).get(step.step_id, 0)),
        )
        state.results[step.step_id] = res

        # 1) permission whitelist (role -> tool + registry ownership)
        try:
            self.registry.check_dispatch(step.agent, step.tool)
        except GuardrailViolation as exc:
            res.status = STATUS_FAILED
            res.error = exc.to_dict()
            self._emit(state, "step_failed", step_id=step.step_id, agent=step.agent, status=STATUS_FAILED, step_index=step_index, total_steps=total, percent=self._percent(state, total), detail={"error": res.error})
            return {"kind": "guardrail", "error": exc, "result": res}

        # 2) confirmation gate: never execute a red-line action without explicit approval
        ctx_confirmation: dict[str, Any] | None = None
        if step.requires_confirmation:
            conf = state.ckpt.get("confirmation")
            if not conf or conf.get("step_id") != step.step_id:
                try:
                    conf = state.gate.request(str(step.high_risk_action), dict(step.risk_payload), step.risk_reason)
                except DeterministicToolError as exc:
                    res.status = STATUS_FAILED
                    res.error = exc.to_dict()
                    return {"kind": "failed", "result": res}
                conf["step_id"] = step.step_id
                conf["decision"] = None
                conf = state.gate.annotate(conf["request_id"], step_id=step.step_id, decision=None)
                state.ckpt["confirmation"] = conf
                res.status = STATUS_AWAITING_CONFIRMATION
                res.detail = {
                    "request_id": conf["request_id"],
                    "action": conf["action"],
                    "payload_sha256": conf["payload_sha256"],
                    "reason": conf["reason"],
                }
                self._emit(
                    state,
                    "confirmation_required",
                    step_id=step.step_id,
                    agent="Coordinator",
                    status=STATUS_AWAITING_CONFIRMATION,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"request_id": conf["request_id"], "action": conf["action"], "payload_sha256": conf["payload_sha256"], "reason": conf["reason"]},
                )
                return {"kind": "awaiting"}
            if conf.get("status") == CONFIRM_PENDING:
                res.status = STATUS_AWAITING_CONFIRMATION
                res.detail = {
                    "request_id": conf["request_id"],
                    "action": conf["action"],
                    "payload_sha256": conf.get("payload_sha256"),
                    "reason": conf.get("reason"),
                }
                return {"kind": "awaiting"}
            if conf.get("status") == CONFIRM_REJECTED:
                res.status = STATUS_BLOCKED
                res.error = {
                    "code": "CONFIRMATION_REJECTED",
                    "message": f"red-line action {conf.get('action')!r} was rejected by user; step not executed",
                    "details": {"request_id": conf.get("request_id"), "action": conf.get("action"), "decided_by": conf.get("decided_by")},
                }
                self._emit(
                    state,
                    "step_blocked",
                    step_id=step.step_id,
                    agent=step.agent,
                    status=STATUS_BLOCKED,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"error": res.error},
                )
                return {"kind": "blocked"}
            if conf.get("status") != CONFIRM_APPROVED:  # pragma: no cover - defensive
                res.status = STATUS_BLOCKED
                res.error = {"code": "CONFIRMATION_INVALID_STATUS", "message": "unknown confirmation status", "details": {"status": conf.get("status")}}
                return {"kind": "blocked"}
            ctx_confirmation = conf

        # 3) loop fingerprint (same agent+tool invocation count across the whole run)
        fp = f"{step.agent}|{step.tool}"
        inv_map = state.ckpt["counters"].setdefault("step_invocations", {})
        prev_inv = int(inv_map.get(fp, 0))
        if prev_inv + 1 > guards.max_loop_repeats:
            exc = GuardrailViolation(
                ERR_LOOP_LIMIT,
                f"loop limit exceeded: ({step.agent}, {step.tool}) invoked {prev_inv + 1} times > max_loop_repeats={guards.max_loop_repeats}",
                agent=step.agent,
                tool=step.tool,
                invocations=prev_inv + 1,
                max_loop_repeats=guards.max_loop_repeats,
            )
            res.status = STATUS_FAILED
            res.error = exc.to_dict()
            res.detail = {"invocations": prev_inv}
            return {"kind": "guardrail", "error": exc, "result": res}
        inv_map[fp] = prev_inv + 1

        # 4) attempts loop with transient-only exponential backoff retry
        attempt_local = 0
        while True:
            if int(state.ckpt["counters"].get("attempts_used") or 0) >= guards.max_total_steps:
                exc = GuardrailViolation(
                    ERR_MAX_STEPS,
                    f"max total steps guard: attempts_used reached max_total_steps={guards.max_total_steps}",
                    attempts_used=int(state.ckpt["counters"]["attempts_used"]),
                    max_total_steps=guards.max_total_steps,
                    step_id=step.step_id,
                )
                res.status = STATUS_FAILED
                res.error = exc.to_dict()
                return {"kind": "guardrail", "error": exc, "result": res}
            if self._elapsed_ms(state) > guards.total_timeout_s * 1000.0:
                exc = GuardrailViolation(
                    ERR_TIME_BUDGET,
                    f"total time budget exceeded: {self._elapsed_ms(state):.0f} ms > {guards.total_timeout_s * 1000.0:.0f} ms",
                    elapsed_ms=round(self._elapsed_ms(state), 3),
                    total_timeout_s=guards.total_timeout_s,
                    step_id=step.step_id,
                )
                res.status = STATUS_FAILED
                res.error = exc.to_dict()
                return {"kind": "guardrail", "error": exc, "result": res}

            state.ckpt["counters"]["attempts_used"] = int(state.ckpt["counters"].get("attempts_used") or 0) + 1
            attempt_local += 1
            res.attempts += 1
            if attempt_local == 1:
                self._emit(
                    state,
                    "step_started",
                    step_id=step.step_id,
                    agent=step.agent,
                    status=STATUS_RUNNING,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"tool": step.tool, "attempt": attempt_local, "description": step.description},
                )
            attempt_start = self._clock()
            elapsed_recorded = False
            attempt_elapsed_ms = 0.0
            output: dict[str, Any] = {}
            ctx = ToolContext(
                request=state.request,
                blackboard=state.blackboard,
                artifacts=state.artifacts,
                policy=self.policy,
                run_id=state.run_id,
                run_dir=state.run_dir,
                clock=self._clock,
                gate=state.gate,
                step_id=step.step_id,
                confirmation=ctx_confirmation,
            )
            try:
                tr = self.registry.invoke(step.agent, step.tool, ctx)
                output = _jsonable(tr.output)
                patch = _jsonable(tr.bb_patch)
                out_size = len(canonical_json({"output": output, "bb_patch": patch}).encode("utf-8"))
                if out_size > guards.max_step_output_bytes:
                    raise GuardrailViolation(
                        ERR_RESOURCE_STEP_OUTPUT,
                        f"step output JSON size {out_size} > max_step_output_bytes={guards.max_step_output_bytes}",
                        step_id=step.step_id,
                        bytes=out_size,
                        max_step_output_bytes=guards.max_step_output_bytes,
                    )
                checks = self.registry.post_check(step.agent, step.tool, output, ctx)
                attempt_elapsed_ms = (self._clock() - attempt_start) * 1000.0
                res.elapsed_ms += attempt_elapsed_ms
                elapsed_recorded = True
                if attempt_elapsed_ms > guards.step_timeout_s * 1000.0:
                    raise GuardrailViolation(
                        ERR_STEP_TIMEOUT,
                        f"step {step.step_id!r} exceeded per-step timeout: {attempt_elapsed_ms:.0f} ms > {guards.step_timeout_s * 1000.0:.0f} ms",
                        step_id=step.step_id,
                        elapsed_ms=round(attempt_elapsed_ms, 3),
                        step_timeout_s=guards.step_timeout_s,
                    )
                failed_checks = [c for c in checks if not c.get("passed")]
                if failed_checks:
                    msg = f"{step.tool} post-check failed: " + ", ".join(str(c.get("id")) for c in failed_checks)
                    if isinstance(self.registry.get_agent(step.agent), ReviewAgent):
                        reworkable = bool(output.get("reworkable", False))
                        exc = ReviewFailure(msg, findings=failed_checks, reworkable=reworkable, checks=checks)
                        raise exc
                    raise DeterministicToolError(ERR_RESULT_CHECK_FAILED, msg, checks=checks, failed_check_ids=[c.get("id") for c in failed_checks])
                if self._elapsed_ms(state) > guards.total_timeout_s * 1000.0:
                    raise GuardrailViolation(
                        ERR_TIME_BUDGET,
                        f"total time budget exceeded after step {step.step_id!r}: {self._elapsed_ms(state):.0f} ms > {guards.total_timeout_s * 1000.0:.0f} ms",
                        elapsed_ms=round(self._elapsed_ms(state), 3),
                        total_timeout_s=guards.total_timeout_s,
                        step_id=step.step_id,
                    )
            except GuardrailViolation as exc:
                if not elapsed_recorded:
                    res.elapsed_ms += (self._clock() - attempt_start) * 1000.0
                    elapsed_recorded = True
                res.status = STATUS_FAILED
                res.error = exc.to_dict()
                return {"kind": "guardrail", "error": exc, "result": res}
            except ReviewFailure as exc:
                if not elapsed_recorded:
                    res.elapsed_ms += (self._clock() - attempt_start) * 1000.0
                res.status = STATUS_FAILED
                res.error = exc.to_dict()
                res.checks = list(getattr(exc, "details", {}).get("checks") or [])
                res.output = output or {}
                return {"kind": "rework", "error": exc, "result": res, "checks": res.checks}
            except TransientToolError as exc:
                if not elapsed_recorded:
                    res.elapsed_ms += (self._clock() - attempt_start) * 1000.0
                    elapsed_recorded = True
                if attempt_local <= guards.max_retries:
                    delay = guards.backoff_delay(attempt_local)
                    state.ckpt["counters"]["retry_count"] = int(state.ckpt["counters"].get("retry_count") or 0) + 1
                    state.ckpt["counters"]["retry_backoff_total_s"] = round(
                        float(state.ckpt["counters"].get("retry_backoff_total_s") or 0.0) + delay, 6
                    )
                    self._emit(
                        state,
                        "step_retry",
                        step_id=step.step_id,
                        agent=step.agent,
                        status="retrying",
                        step_index=step_index,
                        total_steps=total,
                        percent=self._percent(state, total),
                        detail={
                            "tool": step.tool,
                            "attempt": attempt_local,
                            "max_retries": guards.max_retries,
                            "delay_s": delay,
                            "error": exc.to_dict(),
                        },
                    )
                    self._sleep(delay)
                    continue
                res.status = STATUS_FAILED
                res.error = {
                    "code": exc.code,
                    "message": exc.message,
                    "details": {**_jsonable(exc.details), "attempts": attempt_local, "retries_exhausted": True},
                }
                self._emit(
                    state,
                    "step_failed",
                    step_id=step.step_id,
                    agent=step.agent,
                    status=STATUS_FAILED,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"error": res.error, "attempts": attempt_local},
                )
                return {"kind": "failed", "result": res}
            except DeterministicToolError as exc:
                if not elapsed_recorded:
                    res.elapsed_ms += (self._clock() - attempt_start) * 1000.0
                res.status = STATUS_FAILED
                res.error = exc.to_dict()
                res.checks = list((exc.details or {}).get("checks") or [])
                res.output = output or {}
                self._emit(
                    state,
                    "step_failed",
                    step_id=step.step_id,
                    agent=step.agent,
                    status=STATUS_FAILED,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"error": res.error, "attempts": attempt_local, "retried": False},
                )
                return {"kind": "failed", "result": res}
            except Exception as exc:  # noqa: BLE001 - unexpected tool crash is recorded honestly
                if not elapsed_recorded:
                    res.elapsed_ms += (self._clock() - attempt_start) * 1000.0
                res.status = STATUS_FAILED
                res.error = {"code": "TOOL_EXCEPTION", "message": f"{type(exc).__name__}: {exc}", "details": {"step_id": step.step_id, "tool": step.tool}}
                self._emit(
                    state,
                    "step_failed",
                    step_id=step.step_id,
                    agent=step.agent,
                    status=STATUS_FAILED,
                    step_index=step_index,
                    total_steps=total,
                    percent=self._percent(state, total),
                    detail={"error": res.error, "attempts": attempt_local},
                )
                return {"kind": "failed", "result": res}

            # ---- success path ----
            sha = write_step_output(state.run_dir, step.step_id, output, patch)
            res.output = output
            res.bb_patch = patch
            res.output_sha256 = sha
            res.checks = checks
            res.status = STATUS_SUCCEEDED
            res.error = None
            res.artifacts = state.artifacts.records_for_step(step.step_id)
            state.blackboard.update(copy.deepcopy(patch))
            state.results[step.step_id] = res
            self._persist(state)
            self._emit(
                state,
                "step_succeeded",
                step_id=step.step_id,
                agent=step.agent,
                status=STATUS_SUCCEEDED,
                step_index=step_index,
                total_steps=total,
                percent=self._percent(state, total),
                detail={
                    "tool": step.tool,
                    "attempts": res.attempts,
                    "artifacts": len(res.artifacts),
                    "checks_passed": len(checks),
                },
            )
            interrupted = False
            stop_after = state.request.stop_after_step
            if state.fresh and stop_after and stop_after == step.step_id and not state.interrupt_fired:
                state.interrupt_fired = True
                interrupted = True
            return {"kind": "done", "result": res, "interrupted": interrupted}

    # ------------------------------------------------------------------ #
    # termination helpers
    # ------------------------------------------------------------------ #
    def _terminate_guard(self, state: _RunState, exc: GuardrailViolation, step_id: str, total: int) -> OrchestrationResult:
        state.ckpt["status"] = STATUS_FAILED
        state.ckpt["error"] = exc.to_dict()
        self._persist(state)
        step = state.plan.step_map().get(step_id)
        self._emit(
            state,
            "guardrail_triggered",
            step_id=step_id,
            agent=(step.agent if step is not None else "Coordinator"),
            status=STATUS_FAILED,
            step_index=self._step_index(state.plan, step_id),
            total_steps=total,
            percent=self._percent(state, total),
            detail={"code": exc.code, "message": exc.message, "details": exc.details},
        )
        self._emit(
            state,
            "run_finished",
            agent="Coordinator",
            status=STATUS_FAILED,
            step_id=step_id,
            step_index=self._step_index(state.plan, step_id),
            total_steps=total,
            percent=self._percent(state, total),
            detail={"status": STATUS_FAILED, "error_code": exc.code, "message": exc.message},
        )
        return self._build_result(state, STATUS_FAILED, exc.to_dict(), final=True)

    def _finish_failed(self, state: _RunState, error: dict[str, Any], total: int) -> OrchestrationResult:
        state.ckpt["status"] = STATUS_FAILED
        state.ckpt["error"] = error
        self._persist(state)
        self._emit(
            state,
            "run_finished",
            agent="Coordinator",
            status=STATUS_FAILED,
            step_index=0,
            total_steps=total,
            percent=self._percent(state, total),
            detail={"status": STATUS_FAILED, "error_code": (error or {}).get("code")},
        )
        return self._build_result(state, STATUS_FAILED, error, final=True)

    # ------------------------------------------------------------------ #
    # persistence / progress helpers
    # ------------------------------------------------------------------ #
    def _persist(self, state: _RunState) -> None:
        state.ckpt["counters"]["total_elapsed_ms"] = round(self._elapsed_ms(state), 3)
        state.ckpt["step_results"] = {sid: self._meta_dict(r) for sid, r in state.results.items()}
        state.ckpt["updated_at"] = time.time()
        save_checkpoint(state.run_dir, state.ckpt, max_bytes=self.guards.max_checkpoint_bytes)

    @staticmethod
    def _meta_dict(res: StepResult) -> dict[str, Any]:
        d = res.to_dict()
        d.pop("output", None)
        d.pop("bb_patch", None)
        return d

    def _elapsed_ms(self, state: _RunState) -> float:
        return state.elapsed_base_ms + max(0.0, (self._clock() - state.clock_start) * 1000.0)

    @staticmethod
    def _step_index(plan: TaskPlan, step_id: str) -> int:
        for i, s in enumerate(plan.steps):
            if s.step_id == step_id:
                return i + 1
        return 0

    @staticmethod
    def _percent(state: _RunState, total: int) -> float:
        if total <= 0:
            return 0.0
        done = sum(1 for r in state.results.values() if r.status in (STATUS_SUCCEEDED, STATUS_SKIPPED))
        return round(min(100.0, 100.0 * done / total), 1)

    def _emit(
        self,
        state: _RunState,
        event: str,
        *,
        step_id: str | None = None,
        agent: str | None = None,
        status: str = "",
        step_index: int = 0,
        total_steps: int = 0,
        percent: float = 0.0,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        state.ckpt["event_seq"] = int(state.ckpt.get("event_seq") or 0) + 1
        ev = ProgressEvent(
            seq=state.ckpt["event_seq"],
            event=event,
            run_id=state.run_id,
            step_id=step_id,
            step_index=int(step_index),
            total_steps=int(total_steps),
            percent=float(percent),
            agent=agent,
            status=str(status),
            elapsed_ms=self._elapsed_ms(state),
            timestamp=time.time(),
            detail=dict(detail or {}),
        ).to_dict()
        state.events.append(ev)
        line = canonical_json(ev) + "\n"
        with (state.run_dir / EVENTS_NAME).open("a", encoding="utf-8") as fh:
            fh.write(line)
        self._latest_snapshot = {
            "seq": ev["seq"],
            "event": ev["event"],
            "step_id": ev["step_id"],
            "step_index": ev["step_index"],
            "total_steps": ev["total_steps"],
            "percent": ev["percent"],
            "agent": ev["agent"],
            "status": ev["status"],
            "elapsed_ms": ev["elapsed_ms"],
            "detail": ev["detail"],
        }
        if self._progress_callback is not None:
            self._progress_callback(ev)
        return ev

    def _runner_with_request(self, request_id: str) -> _RunState:
        for state in reversed(list(self._runners.values())):
            conf = state.ckpt.get("confirmation")
            if conf and conf.get("request_id") == request_id:
                return state
            if state.gate.get(request_id) is not None:
                return state
        raise OrchestrationError("UNKNOWN_APPROVAL_REQUEST", f"no active run holds approval request {request_id!r}", request_id=request_id)

    # ------------------------------------------------------------------ #
    # result assembly
    # ------------------------------------------------------------------ #
    def _build_result(
        self,
        state: _RunState,
        status: str,
        error: dict[str, Any] | None,
        *,
        final: bool,
    ) -> OrchestrationResult:
        plan = state.plan
        total = len(plan.steps)
        steps_out: list[dict[str, Any]] = []
        for step in plan.steps:
            res = state.results.get(step.step_id)
            if res is None:
                res = StepResult(step_id=step.step_id, agent=step.agent, tool=step.tool, status=STATUS_PENDING)
            steps_out.append(res.to_dict())
        # per-agent summary
        roster = self.registry.roster_description()
        agents_out: dict[str, Any] = {}
        for role in AGENT_ROLES:
            role_steps = [s for s in plan.steps if s.agent == role]
            succ = [s.step_id for s in role_steps if state.results.get(s.step_id) and state.results[s.step_id].status == STATUS_SUCCEEDED]
            fail = [s.step_id for s in role_steps if state.results.get(s.step_id) and state.results[s.step_id].status == STATUS_FAILED]
            skip = [s.step_id for s in role_steps if state.results.get(s.step_id) and state.results[s.step_id].status == STATUS_SKIPPED]
            desc = roster.get(role, {})
            agents_out[role] = {
                "role": role,
                "description": desc.get("description"),
                "execution_mode": desc.get("execution_mode"),
                "tools": desc.get("tools") or [],
                "external_dependencies": desc.get("external_dependencies") or {},
                "steps_total": len(role_steps),
                "steps_succeeded": succ,
                "steps_failed": fail,
                "steps_skipped": skip,
                "executed": bool(succ) or (role == "Coordinator" and bool(state.events)),
            }
        bb = state.blackboard
        vision = bb.get("vision") or {}
        blender = bb.get("blender_bundle") or {}
        kb_limits = (state.results.get("eng.kb_rules").output.get("honest_limits") if state.results.get("eng.kb_rules") else None) or {}
        honest = {
            "llm_api_called": False,
            "external_network_called": False,
            "vlm_invoked": False,
            "dimension_recognition_performed": bool(vision.get("dimension_recognition_executed", False)),
            "fea_3d_performed": bool(kb_limits.get("fea_3d_performed", False)),
            "cfd_performed": bool(kb_limits.get("cfd_performed", False)),
            "blender_render_executed": bool(blender.get("blender_render_executed", False)),
            "blender_available": blender.get("blender_available"),
            "dimension_recognition_note": "hand-drawn dimension recognition / VLM not executed in deterministic local mode",
            "fea_note": "3D FEA/CFD/modal/fatigue not executed (no solver); 1D/analytic estimates only",
            "render_note": "local soft-raster PNG preview + keyframe track + Blender dry-run bundle; no Blender render/video",
        }
        confirmation = copy.deepcopy(state.ckpt.get("confirmation"))
        counters = copy.deepcopy(state.ckpt.get("counters") or {})
        done = sum(1 for r in state.results.values() if r.status in (STATUS_SUCCEEDED, STATUS_SKIPPED))
        percent = 100.0 if status == STATUS_SUCCEEDED else round(min(100.0, 100.0 * done / total) if total else 0.0, 1)
        progress = {
            "completed_steps": done,
            "total_steps": total,
            "percent": percent,
            "status": status,
            "current_agent": (state.events[-1].get("agent") if state.events else None),
            "snapshot": dict(self._latest_snapshot),
        }
        return OrchestrationResult(
            run_id=state.run_id,
            status=status,
            output_dir=str(state.run_dir),
            plan=plan.to_dict(),
            steps=steps_out,
            events=list(state.events),
            artifacts=state.artifacts.records_dict(),
            confirmation=confirmation,
            error=error,
            counters=counters,
            agents=agents_out,
            honest_boundaries=honest,
            elapsed_ms=round(self._elapsed_ms(state), 3),
            progress=progress,
        )


def _save_input_image(run_dir: Path, request: OrchestrationRequest) -> None:
    """Persist the uploaded sketch input copy under ``<run_dir>/inputs``."""
    suffix = Path(str(request.image_filename or "sketch.png")).suffix.lower()
    if suffix not in (".png", ".jpg", ".jpeg", ".webp"):
        suffix = ".png"
    target = run_dir / "inputs" / f"sketch{suffix}"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(bytes(request.image_bytes or b""))


def _load_events(run_dir: Path) -> list[dict[str, Any]]:
    path = run_dir / EVENTS_NAME
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(dict(json.loads(line)))
            except Exception:  # pragma: no cover - defensive
                continue
    return out


__all__ = ["ToolRegistry", "MultiAgentOrchestrator"]
