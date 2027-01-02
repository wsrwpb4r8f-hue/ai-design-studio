"""Hard guardrails for the E1 multi-agent orchestrator.

Four families of non-negotiable limits (the "4 guardrails" of the brief):

1. **Loop / step budget** — max executions per run, max attempts per step,
   loop-fingerprint repeats (same agent+tool executed too many times);
2. **Time budget** — total wall-clock budget and per-step timeout;
3. **Resource limits** — total artifact bytes, artifact file count, step
   output JSON size;
4. **Permission whitelist** — per-role tool allowlist + artifact path
   containment (no path traversal / absolute path / env-escape).

Plus the **confirmation gate**: red-line actions (publish / install / spend /
delete) from the existing ``ais.approval.gate`` module must stop at
``awaiting_confirmation`` and can only execute after an explicit approval.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.approval.gate import (
    ApprovalGate,
    ApprovalRequest,
    NotApprovedError,
    UnknownActionError,
    payload_digest,
)
from ais.agents.contracts import (
    ERR_CONFIRMATION_REQUIRED,
    ERR_UNKNOWN_RED_LINE_ACTION,
    GuardrailViolation,
    RED_LINE_ACTIONS,
    DeterministicToolError,
    sha256_hex,
)

#: Per-role tool allowlist.  A role may ONLY call the tools listed here; the
#: Coordinator additionally validates ``role -> tool`` before every dispatch.
#: Coordinator owns orchestration/approval primitives (never content tools).
ROLE_TOOL_WHITELIST: dict[str, tuple[str, ...]] = {
    "Requirement": ("requirement.extract",),
    "Vision": ("vision.sketch_preflight",),
    "Prompt": ("prompt.optimize", "prompt.contradictions", "prompt.routes"),
    "Planning": ("planning.validate_params",),
    "CAD": ("cad.build", "cad.export_step", "cad.export_stl"),
    "Engineering": ("engineering.kb_rules", "engineering.inertia", "engineering.overhang"),
    "Review": ("review.geometry", "review.artifacts"),
    "Rendering": ("render.raster", "render.animation", "render.blender_bundle"),
    "File": ("file.package", "file.high_risk_action"),
    "Coordinator": ("orchestrator.*", "approval.gate"),
}

#: Artifact file extensions permitted in the run directory.
ALLOWED_ARTIFACT_SUFFIXES: tuple[str, ...] = (
    ".json",
    ".step",
    ".stl",
    ".png",
    ".zip",
    ".txt",
    ".md",
    ".jsonl",
    ".glb",
    ".svg",
)


@dataclass
class GuardConfig:
    """All hard limits in one place (overridable per orchestrator / test)."""

    max_total_steps: int = 24  # max tool executions per run (retries + rework included)
    max_retries: int = 2  # retries after the first attempt (=> 3 attempts/step)
    retry_backoff_base_s: float = 0.05
    retry_backoff_max_s: float = 0.5
    max_loop_repeats: int = 2  # same (agent, tool) may be invoked at most N times
    max_rework_rounds: int = 1  # bounded review-driven rework cycles
    total_timeout_s: float = 30.0  # whole-run wall-clock budget
    step_timeout_s: float = 10.0  # per-attempt wall-clock timeout
    max_output_bytes: int = 4 * 1024 * 1024  # total artifact bytes
    max_files: int = 16  # max artifact files
    max_step_output_bytes: int = 256 * 1024  # per-step JSON output size
    max_checkpoint_bytes: int = 4 * 1024 * 1024  # checkpoint JSON safety cap

    def backoff_delay(self, retry_number: int) -> float:
        """Exponential backoff: base * 2^(n-1), capped at max."""
        n = max(1, int(retry_number))
        return float(min(self.retry_backoff_max_s, self.retry_backoff_base_s * (2 ** (n - 1))))


class PermissionPolicy:
    """Role->tool allowlist + artifact path containment (fail-closed)."""

    def __init__(self, whitelist: Mapping[str, tuple[str, ...]] | None = None):
        self._whitelist: dict[str, tuple[str, ...]] = {
            k: tuple(v) for k, v in (whitelist or ROLE_TOOL_WHITELIST).items()
        }

    def allowed_tools(self, role: str) -> tuple[str, ...]:
        return self._whitelist.get(role, ())

    def is_allowed(self, role: str, tool: str) -> bool:
        allowed = self._whitelist.get(role, ())
        for pattern in allowed:
            if pattern.endswith(".*"):
                if tool.startswith(pattern[:-1]):
                    return True
            elif pattern == tool:
                return True
        return False

    def check_tool(self, role: str, tool: str) -> None:
        if role not in self._whitelist:
            raise GuardrailViolation(
                "PERMISSION_DENIED_TOOL",
                f"unknown agent role {role!r}; no tools are whitelisted",
                role=role,
                tool=tool,
            )
        if not self.is_allowed(role, tool):
            raise GuardrailViolation(
                "PERMISSION_DENIED_TOOL",
                f"role {role!r} is not permitted to call tool {tool!r}",
                role=role,
                tool=tool,
                allowed=list(self._whitelist[role]),
            )

    # -- paths ----------------------------------------------------------- #
    def resolve_rel_path(self, run_dir: str | os.PathLike[str], rel_path: Any) -> tuple[str, Path]:
        """Validate a run-relative artifact path; returns ``(normalized_rel, absolute)``.

        Rejects absolute paths, drive letters, backslashes, ``..`` segments,
        NUL bytes, empty paths, disallowed suffixes and any resolved location
        that escapes the run directory (including via existing symlinks).
        """
        if not isinstance(rel_path, (str, os.PathLike)):
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path must be a string", path=repr(rel_path))
        raw = os.fspath(rel_path)
        if not isinstance(raw, str) or not raw.strip():
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path must be non-empty", path=raw)
        if "\x00" in raw or "\\" in raw:
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path contains forbidden characters", path=raw)
        if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "absolute artifact paths are forbidden", path=raw)
        parts = [p for p in raw.split("/") if p not in ("", ".")]
        if not parts:
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path resolves to the run directory", path=raw)
        for p in parts:
            if p == ".." or p.startswith("..") or p.strip() != p:
                raise GuardrailViolation("PERMISSION_DENIED_PATH", "path traversal segment is forbidden", path=raw)
        if parts[0] == "inputs" or parts[0] == "checkpoint.json" or parts[0] == "plan.json":
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "reserved run-directory path is forbidden", path=raw)
        suffix = Path(parts[-1]).suffix.lower()
        if suffix not in ALLOWED_ARTIFACT_SUFFIXES:
            raise GuardrailViolation(
                "PERMISSION_DENIED_PATH",
                f"artifact suffix {suffix or '(none)'!r} is not whitelisted",
                path=raw,
                allowed=list(ALLOWED_ARTIFACT_SUFFIXES),
            )
        root = Path(run_dir).resolve()
        target = (root / Path(*parts)).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            raise GuardrailViolation("PERMISSION_DENIED_PATH", "artifact path escapes the run directory", path=raw) from None
        return "/".join(parts), target


# --------------------------------------------------------------------------- #
# Confirmation gate (red-line actions)
# --------------------------------------------------------------------------- #
CONFIRM_PENDING = "pending"
CONFIRM_APPROVED = "approved"
CONFIRM_REJECTED = "rejected"


class ConfirmationGate:
    """Persistent wrapper around :class:`ais.approval.gate.ApprovalGate`.

    Fresh requests go through the real ``ApprovalGate`` (same red-line list,
    same append-only audit JSONL format).  A pending confirmation can be
    persisted in the run checkpoint and restored on resume: approval/rejection
    decisions and executions are appended to the same audit log so the trail
    is uniform across process restarts.
    """

    def __init__(self, audit_path: str | os.PathLike[str]):
        self.audit_path = Path(audit_path)
        self._gate = ApprovalGate(self.audit_path)
        self._records: dict[str, dict[str, Any]] = {}
        self._live_ids: set[str] = set()

    # -- audit ----------------------------------------------------------- #
    def _append_audit(self, event: str, rec: Mapping[str, Any], **extra: Any) -> None:
        record = {
            "ts": time.time(),
            "event": event,
            "request_id": rec["request_id"],
            "action": rec["action"],
            "payload_sha256": rec["payload_sha256"],
            "payload": rec["payload"],
            "reason": rec["reason"],
            "status": rec["status"],
            "decided_at": rec.get("decided_at"),
            "decided_by": rec.get("decided_by"),
        }
        record.update(extra)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    # -- lifecycle ------------------------------------------------------- #
    def request(self, action: str, payload: Mapping[str, Any], reason: str) -> dict[str, Any]:
        """Create a PENDING red-line approval request (NEVER executes)."""
        if action not in RED_LINE_ACTIONS:
            raise PlanningErrorCompat(
                ERR_UNKNOWN_RED_LINE_ACTION,
                f"unknown red-line action {action!r}; allowed: {list(RED_LINE_ACTIONS)}",
                action=action,
            )
        try:
            req = self._gate.request(action, dict(payload), str(reason))
        except UnknownActionError:  # pragma: no cover - guarded above
            raise PlanningErrorCompat(ERR_UNKNOWN_RED_LINE_ACTION, f"unknown red-line action {action!r}") from None
        rec = req.to_dict()
        rec["decision"] = None
        self._records[req.request_id] = rec
        self._live_ids.add(req.request_id)
        return dict(rec)

    def restore(self, rec: Mapping[str, Any]) -> dict[str, Any]:
        """Restore a persisted confirmation record after resume."""
        restored = dict(rec)
        self._records[str(restored["request_id"])] = restored
        return dict(restored)

    def annotate(self, request_id: str, **fields: Any) -> dict[str, Any]:
        """Attach orchestration metadata (e.g. step_id) to a live request record."""
        rec = self._require(request_id)
        rec.update(fields)
        return dict(rec)

    def get(self, request_id: str) -> dict[str, Any] | None:
        rec = self._records.get(request_id)
        return dict(rec) if rec is not None else None

    def _require(self, request_id: str) -> dict[str, Any]:
        rec = self._records.get(request_id)
        if rec is None:
            raise GuardrailViolation(ERR_CONFIRMATION_REQUIRED, f"unknown approval request {request_id!r}", request_id=request_id)
        return rec

    def approve(self, request_id: str, decided_by: str = "user") -> dict[str, Any]:
        rec = self._require(request_id)
        if rec["status"] != CONFIRM_PENDING:
            raise GuardrailViolation(
                "CONFIRMATION_ALREADY_DECIDED",
                f"request {request_id!r} is already {rec['status']!r}",
                request_id=request_id,
                status=rec["status"],
            )
        if request_id in self._live_ids:
            req = self._gate.approve(request_id, decided_by=decided_by)
            rec.update(req.to_dict())
        else:
            # restored after resume: append the same audit record format
            rec["status"] = CONFIRM_APPROVED
            rec["decided_at"] = time.time()
            rec["decided_by"] = str(decided_by)
            self._append_audit("decision", rec, decision="approved")
        rec["decision"] = CONFIRM_APPROVED
        return dict(rec)

    def reject(self, request_id: str, decided_by: str = "user") -> dict[str, Any]:
        rec = self._require(request_id)
        if rec["status"] != CONFIRM_PENDING:
            raise GuardrailViolation(
                "CONFIRMATION_ALREADY_DECIDED",
                f"request {request_id!r} is already {rec['status']!r}",
                request_id=request_id,
                status=rec["status"],
            )
        if request_id in self._live_ids:
            req = self._gate.reject(request_id, decided_by=decided_by)
            rec.update(req.to_dict())
        else:
            rec["status"] = CONFIRM_REJECTED
            rec["decided_at"] = time.time()
            rec["decided_by"] = str(decided_by)
            self._append_audit("decision", rec, decision="rejected")
        rec["decision"] = CONFIRM_REJECTED
        return dict(rec)

    def execute(self, request_id: str, fn: Callable[[ApprovalRequest], Any]) -> Any:
        """Run the side effect ONLY when the persisted status is approved."""
        rec = self._require(request_id)
        if rec["status"] != CONFIRM_APPROVED:
            self._append_audit("blocked", rec, attempted=True)
            raise NotApprovedError(request_id, str(rec["status"]))
        if request_id in self._live_ids:
            result = self._gate.execute(request_id, fn)
        else:
            req = ApprovalRequest(
                request_id=rec["request_id"],
                action=rec["action"],
                payload=dict(rec["payload"]),
                reason=rec["reason"],
            )
            req.status = CONFIRM_APPROVED
            req.decided_at = rec.get("decided_at")
            req.decided_by = rec.get("decided_by")
            result = fn(req)
            self._append_audit("executed", rec, executed=True)
        return result

    def read_audit(self) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out


class PlanningErrorCompat(DeterministicToolError):
    """Invalid red-line action declared in the plan (planning-time failure)."""


def loop_fingerprint(agent: str, tool: str, args_digest: str) -> str:
    """Stable fingerprint for loop detection."""
    return sha256_hex(f"{agent}|{tool}|{args_digest}")


__all__ = [
    "GuardConfig",
    "PermissionPolicy",
    "ConfirmationGate",
    "ROLE_TOOL_WHITELIST",
    "ALLOWED_ARTIFACT_SUFFIXES",
    "CONFIRM_PENDING",
    "CONFIRM_APPROVED",
    "CONFIRM_REJECTED",
    "PlanningErrorCompat",
    "loop_fingerprint",
    "payload_digest",
]
