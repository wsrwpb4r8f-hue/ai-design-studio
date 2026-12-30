"""ApprovalGate — human approval red lines (docs/ARCHITECTURE.md §13).

Four red-line action classes may NEVER be executed automatically:

    publish_github | install_software | spend_money | delete_file

Every request creates a ``Pending`` ApprovalRequest and appends an audit line
to ``data/audit/approvals.jsonl``. Nothing runs until the user approves the
request; only an approved request can be executed, and every decision and
execution is appended to the same append-only audit log. Sandboxed LLM code
has no write access to the audit directory (see ais/sandbox).

This module is intentionally framework-free and has no LLM dependency.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class ApprovalAction(str, Enum):
    PUBLISH_GITHUB = "publish_github"
    INSTALL_SOFTWARE = "install_software"
    SPEND_MONEY = "spend_money"
    DELETE_FILE = "delete_file"


RED_LINE_ACTIONS: frozenset[str] = frozenset(a.value for a in ApprovalAction)

RED_LINE_DESCRIPTIONS: dict[str, str] = {
    "publish_github": "发布 GitHub（git push / PR / Release / Issue / 评论 / 推镜像）",
    "install_software": "安装软件（pip/npm/apt/brew install、下载安装包/模型权重、注册服务）",
    "spend_money": "产生费用（付费 API/云资源/下单/超出预算）",
    "delete_file": "删除文件（项目/版本/产物/日志/缓存，覆盖不可恢复文件）",
}


class ApprovalError(RuntimeError):
    pass


class UnknownActionError(ApprovalError):
    def __init__(self, action: str):
        super().__init__(f"unknown red-line action {action!r}; allowed: {sorted(RED_LINE_ACTIONS)}")
        self.action = action


class NotApprovedError(ApprovalError):
    def __init__(self, request_id: str, status: str):
        super().__init__(f"request {request_id} is {status}, not approved; action refused")
        self.request_id = request_id
        self.status = status


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


@dataclass
class ApprovalRequest:
    request_id: str
    action: str
    payload: dict[str, Any]
    reason: str
    status: str = ApprovalStatus.PENDING.value
    created_at: float = field(default_factory=lambda: time.time())
    decided_at: float | None = None
    decided_by: str | None = None
    payload_sha256: str = field(init=False)

    def __post_init__(self) -> None:
        if self.action not in RED_LINE_ACTIONS:
            raise UnknownActionError(self.action)
        self.payload_sha256 = payload_digest(self.payload)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def payload_digest(payload: Any) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ApprovalGate:
    """Single entry point for red-line actions. Default deny, audit everything."""

    def __init__(self, audit_path: str | os.PathLike = "data/audit/approvals.jsonl"):
        self.audit_path = Path(audit_path)
        self._requests: dict[str, ApprovalRequest] = {}
        self._handlers: dict[str, Callable[[ApprovalRequest], Any]] = {}
        self._lock = threading.Lock()

    # -- static helpers ----------------------------------------------------
    @staticmethod
    def is_red_line(action: str) -> bool:
        return action in RED_LINE_ACTIONS

    @staticmethod
    def red_lines() -> dict[str, str]:
        return dict(RED_LINE_DESCRIPTIONS)

    # -- audit -------------------------------------------------------------
    def _audit(self, event: str, req: ApprovalRequest, **extra: Any) -> None:
        record = {
            "ts": time.time(),
            "event": event,
            "request_id": req.request_id,
            "action": req.action,
            "payload_sha256": req.payload_sha256,
            "payload": req.payload,
            "reason": req.reason,
            "status": req.status,
            "decided_at": req.decided_at,
            "decided_by": req.decided_by,
        }
        record.update(extra)
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    # -- request / decide --------------------------------------------------
    def request(self, action: str, payload: dict[str, Any], reason: str) -> ApprovalRequest:
        """Record a red-line request. Returns PENDING; NEVER executes."""
        if action not in RED_LINE_ACTIONS:
            raise UnknownActionError(action)
        req = ApprovalRequest(
            request_id=f"apr_{uuid.uuid4().hex[:12]}",
            action=action,
            payload=dict(payload),
            reason=reason,
        )
        with self._lock:
            self._requests[req.request_id] = req
            self._audit("request", req, pending=True)
        return req

    def approve(self, request_id: str, decided_by: str = "user") -> ApprovalRequest:
        with self._lock:
            req = self._get_request(request_id)
            if req.status != ApprovalStatus.PENDING.value:
                raise ApprovalError(f"request {request_id} already decided: {req.status}")
            req.status = ApprovalStatus.APPROVED.value
            req.decided_at = time.time()
            req.decided_by = decided_by
            self._audit("decision", req, decision="approved")
            return req

    def reject(self, request_id: str, decided_by: str = "user") -> ApprovalRequest:
        with self._lock:
            req = self._get_request(request_id)
            if req.status != ApprovalStatus.PENDING.value:
                raise ApprovalError(f"request {request_id} already decided: {req.status}")
            req.status = ApprovalStatus.REJECTED.value
            req.decided_at = time.time()
            req.decided_by = decided_by
            self._audit("decision", req, decision="rejected")
            return req

    def _get_request(self, request_id: str) -> ApprovalRequest:
        req = self._requests.get(request_id)
        if req is None:
            raise ApprovalError(f"unknown approval request {request_id!r}")
        return req

    def get(self, request_id: str) -> ApprovalRequest:
        return self._get_request(request_id)

    # -- execution ---------------------------------------------------------
    def execute(self, request_id: str, fn: Callable[[ApprovalRequest], Any] | None = None) -> Any:
        """Run the side effect ONLY if the request was approved; audit outcome."""
        req = self._get_request(request_id)
        if req.status != ApprovalStatus.APPROVED.value:
            with self._lock:
                self._audit("blocked", req, attempted=True)
            raise NotApprovedError(request_id, req.status)
        handler = fn or self._handlers.get(req.action)
        if handler is None:
            raise ApprovalError(f"no handler registered for action {req.action!r}")
        try:
            result = handler(req)
        except Exception as exc:  # audit failure and re-raise
            with self._lock:
                self._audit("execution_failed", req, error=type(exc).__name__)
            raise
        with self._lock:
            self._audit("executed", req, executed=True)
        return result

    def guard(
        self,
        action: str,
        payload: dict[str, Any],
        reason: str,
        fn: Callable[[ApprovalRequest], Any],
    ) -> tuple[ApprovalRequest, Any]:
        """Convenience: request now; execute only if somehow already approved.

        Returns ``(request, result_or_None)``. A fresh request is always
        PENDING, so ``result`` is None and ``fn`` is not called.
        """
        req = self.request(action, payload, reason)
        if req.status == ApprovalStatus.APPROVED.value:
            return req, self.execute(req.request_id, fn)
        return req, None

    def register_handler(self, action: str, fn: Callable[[ApprovalRequest], Any]) -> None:
        if action not in RED_LINE_ACTIONS:
            raise UnknownActionError(action)
        self._handlers[action] = fn

    # -- audit reading (read-only) ----------------------------------------
    def read_audit(self) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        out = []
        for line in self.audit_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out
