"""Phase 5 第三棒：端到端内存集成契约 —— ``CloudServiceContract`` 参考编排器。

⚠️ 性质声明（与 ``ais/cloud`` 第一 / 第二 / 第三棒 observability 一致）
--------------------------------------------------------------------------
* **纯本地契约参考实现**：纯 stdlib + 内存状态 + 可注入时钟，**零外部服务、零域名、
  零付款、零真实密钥、零网络或数据库依赖**；不挂 ``ais/server.py``、不写业务文件。
* 把四块契约串成一个干净的参考编排器：

  1. **租户隔离** —— 每个租户一套独立的 ``QuotaLedger`` + ``QueueContract``
     （构造时租户绑定；跨租户访问在 ``authorize()`` 第一步即 ``CROSS_TENANT_DENIED``，
     零账本扣减、零入队、零副作用，但审计与指标必须落盘）。
  2. **RBAC** ``authorize()`` —— 严格 fail-closed；服务层把跨租户拒绝映射为
     ``CROSS_TENANT_DENIED``，其余拒绝（角色 / 作用域 / 吊销 / 项目 ACL）映射为
     ``PERMISSION_DENIED``（``reason_code`` 保留原始 RBAC 机器码）。
  3. **配额账本** ``QuotaLedger`` —— ``reserve``（带幂等键）→ ``settle``（多退少补）
     / ``release``（失败与取消全额返还）/ ``reverse``（已结算冲正）。
  4. **队列契约** ``QueueContract`` —— ``submit`` → ``lease`` → ``start`` →
     ``complete`` / ``fail``（可重试退避 / 进 DLQ 自动释放）/ ``cancel`` /
     ``confirm_cancel``。
  5. **可观测** ``ObservabilityBundle`` —— 每次调用生成或透传 ``TraceContext``；
     每个动作写结构化审计事件（``trace_id`` / ``tenant_id`` / ``actor_id`` /
     ``action`` / ``decision`` / ``reason_code``）并累计指标。

* 一次服务调用必须同时产生：**结构化审计事件**（可多条：业务动作 + 对应账本动作，
  按哈希链顺序落盘）+ **指标计数**（``ais_cloud_service_requests_total`` /
  ``ais_cloud_auth_decisions_total`` / ``ais_cloud_quota_operations_total`` 等）+
  **trace_id 透传**（每个审计事件与 ``ServiceCallResult.trace_id`` 一致）。
* **trace 防跨租户污染**：主体（``principal.tenant_id``）与 trace 绑定租户不一致时一律
  ``CROSS_TENANT_DENIED``（``reason_code=TRACE_TENANT_MISMATCH``），拒绝写入对方 trace，
  在主体自己租户的新 trace 上留审计；worker 路径要求 ``trace.tenant_id == tenant_id``。

核心链路
--------
* **主成功链路**：``authorize`` → ``ledger.reserve``（幂等键）→ ``queue.submit`` →
  ``lease`` → ``start`` → ``complete`` → ``ledger.settle``（实耗 ≤ 预占自动退差额；
  实耗 > 预占默认拒绝隐式透支，显式 ``allow_delta_from_available=True`` 且可用余额
  足够才补扣）→ ``verify_invariants() == ()``。
* **跨租户拒绝**：``CROSS_TENANT_DENIED``，零扣减、零入队，审计 + 拒绝指标落盘。
* **权限不足拒绝**：如 ``viewer`` 提交 / 取消任务 → ``PERMISSION_DENIED``，同上。
* **失败进 DLQ 自动释放**：可重试错误按退避回队；不可重试或重试耗尽 → 进 DLQ →
  ``QueueContract`` 自动调用 ``ledger.release()`` 全额返还 → 不变量成立。
* **取消释放链路**：``queued`` 立即取消并释放；``leased`` / ``running`` 置
  ``cancel_requested``（202 语义），worker 合作式 ``confirm_cancel_job`` 后释放；
  终态取消 409 ``CANCEL_CONFLICT`` 且不释放。
* **冲正审计链路**：已结算任务由授权角色（``admin`` / ``owner``）带非空原因触发
  ``reverse_settlement`` → ``ledger.reverse``；``editor`` / ``viewer`` 拒绝
  ``PERMISSION_DENIED``；防二次冲正（``ALREADY_REVERSED``）。

冲正授权口径（不新增 Permission 枚举，v1 角色矩阵保持唯一真相）
---------------------------------------------------------------
``models.ROLE_PERMISSIONS`` 中 ``BILLING_MANAGE`` 仅 ``owner`` 持有，而 brief 要求
``admin`` / ``owner`` 均可冲正。因此冲正要求角色 ∈ ``REVERSAL_ROLES = {owner, admin}``
且同时通过两项现成 RBAC 动作（``audit:read`` + ``billing:read``，恰好只有 ``owner`` 与
``admin`` 持有，``editor`` / ``viewer`` / ``service_agent`` 均无）；两条任一不通过或
角色不在集合内即 ``PERMISSION_DENIED``（``reason_code`` 为 ``ROLE_DENIED`` 等原始码）。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from ais.cloud.ledger import (
    ENTRY_KIND_RELEASE,
    ENTRY_KIND_RESERVE,
    ENTRY_KIND_SETTLE,
    LEDGER_ALREADY_REVERSED,
    LEDGER_ENTRY_NOT_FOUND,
    LEDGER_IDEMPOTENCY_CONFLICT,
    LEDGER_INVALID_STATE,
    LEDGER_OK,
    LEDGER_OVERDRAFT_NOT_ALLOWED,
    LEDGER_QUOTA_EXCEEDED,
    LedgerResult,
    QuotaLedger,
)
from ais.cloud.models import (
    CODE_PATTERN,
    DRAFT_PLANS,
    ID_PATTERN,
    JOB_STATUSES,
    EPS,
    CloudContractError,
    InvariantViolation,
    Permission,
    Principal,
    QuotaPlan,
    Role,
    _require_id,
    _require_idempotency_key,
    _require_number,
)
from ais.cloud.observability import (
    DECISION_ALLOW,
    DECISION_DENY,
    ObservabilityBundle,
    TraceContext,
)
from ais.cloud.queue_contract import (
    CANCELED,
    CANCEL_CONFLICT,
    CANCEL_OUTCOMES,
    DEFAULT_QUEUE_POLICY,
    DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED,
    DLQ_SOURCE_NON_RETRYABLE,
    IDEMPOTENCY_REPLAY as QUEUE_IDEMPOTENCY_REPLAY,
    JOB_NOT_FOUND as QUEUE_JOB_NOT_FOUND,
    NOT_YET_DUE,
    RETRY_SCHEDULED,
    SUBMITTED_AFTER_EXPIRY,
    QueueContract,
    QueuePolicy,
    QueueResult,
)
from ais.cloud.rbac import AUTH_CROSS_TENANT_DENIED, AUTH_PROJECT_ID_REQUIRED, authorize

# --------------------------------------------------------------------------- #
# 服务层结果码 / HTTP 映射 / 常量
# --------------------------------------------------------------------------- #
SERVICE_OK = "OK"
SERVICE_CROSS_TENANT_DENIED = "CROSS_TENANT_DENIED"
SERVICE_PERMISSION_DENIED = "PERMISSION_DENIED"
SERVICE_QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
SERVICE_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
SERVICE_NOT_FOUND = "NOT_FOUND"
SERVICE_STATE_CONFLICT = "STATE_CONFLICT"
SERVICE_ALREADY_REVERSED = "ALREADY_REVERSED"
SERVICE_REASON_REQUIRED = "REASON_REQUIRED"
SERVICE_INVALID_ARGUMENT = "INVALID_ARGUMENT"
SERVICE_LEDGER_REJECTED = "LEDGER_REJECTED"

SERVICE_CODES: tuple[str, ...] = (
    SERVICE_OK,
    SERVICE_CROSS_TENANT_DENIED,
    SERVICE_PERMISSION_DENIED,
    SERVICE_QUOTA_EXCEEDED,
    SERVICE_IDEMPOTENCY_CONFLICT,
    SERVICE_NOT_FOUND,
    SERVICE_STATE_CONFLICT,
    SERVICE_ALREADY_REVERSED,
    SERVICE_REASON_REQUIRED,
    SERVICE_INVALID_ARGUMENT,
    SERVICE_LEDGER_REJECTED,
)

SERVICE_HTTP_STATUS: dict[str, int] = {
    SERVICE_OK: 200,
    SERVICE_CROSS_TENANT_DENIED: 403,
    SERVICE_PERMISSION_DENIED: 403,
    SERVICE_QUOTA_EXCEEDED: 429,
    SERVICE_IDEMPOTENCY_CONFLICT: 409,
    SERVICE_NOT_FOUND: 404,
    SERVICE_STATE_CONFLICT: 409,
    SERVICE_ALREADY_REVERSED: 409,
    SERVICE_REASON_REQUIRED: 400,
    SERVICE_INVALID_ARGUMENT: 400,
    SERVICE_LEDGER_REJECTED: 409,
}

#: ``ServiceCallResult.operation`` 枚举（与 Schema v1.2 一一对应）。
SERVICE_CALL_OPERATIONS: tuple[str, ...] = (
    "submit_job",
    "lease_job",
    "start_job",
    "complete_job",
    "fail_job",
    "cancel_job",
    "confirm_cancel_job",
    "reverse_settlement",
)

#: trace 防跨租户污染的稳定原因码。
SERVICE_REASON_TRACE_TENANT_MISMATCH = "TRACE_TENANT_MISMATCH"
SERVICE_REASON_TENANT_NOT_REGISTERED = "TENANT_NOT_REGISTERED"
SERVICE_REASON_MISSING_RESERVATION = "MISSING_RESERVATION"

#: 冲正授权：角色集合 + 需同时通过的两项现成 RBAC 动作（见模块 docstring）。
REVERSAL_ROLES: frozenset[Role] = frozenset({Role.OWNER, Role.ADMIN})
REVERSAL_PERMISSIONS: tuple[Permission, ...] = (Permission.AUDIT_READ, Permission.BILLING_READ)

#: 审计动作（``resource:verb``，符合 models.AUDIT_ACTION_PATTERN）。
AUDIT_SUBMIT = "job:submit"
AUDIT_LEASE = "job:lease"
AUDIT_START = "job:start"
AUDIT_COMPLETE = "job:complete"
AUDIT_FAIL = "job:fail"
AUDIT_CANCEL = "job:cancel"
AUDIT_CANCEL_CONFIRM = "job:cancel_confirm"
AUDIT_QUOTA_RESERVE = "quota:reserve"
AUDIT_QUOTA_SETTLE = "quota:settle"
AUDIT_QUOTA_RELEASE = "quota:release"
AUDIT_QUOTA_REVERSE = "quota:reverse"

CODE_RE = re.compile(CODE_PATTERN)
ID_RE = re.compile(ID_PATTERN)


def _utc_iso_from_epoch(epoch: float) -> str:
    """epoch 秒 → ISO-8601 UTC（微秒精度，带 Z）。"""
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _derived_idempotency_key(prefix: str, raw_key: str) -> str:
    """把调用方幂等键确定性派生为账本幂等键（避免与队列键空间混淆，且永不超 128 字符）。"""
    digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}-{digest}"


def _safe_id(value: Any, fallback: str = "invalid-resource") -> str:
    if isinstance(value, str) and ID_RE.match(value):
        return value
    return fallback


def _map_queue_failure_code(queue_code: str) -> str:
    if queue_code == QUEUE_JOB_NOT_FOUND:
        return SERVICE_NOT_FOUND
    if queue_code == "IDEMPOTENCY_CONFLICT":
        return SERVICE_IDEMPOTENCY_CONFLICT
    return SERVICE_STATE_CONFLICT


def _map_ledger_failure_code(ledger_code: str) -> str:
    if ledger_code == LEDGER_QUOTA_EXCEEDED:
        return SERVICE_QUOTA_EXCEEDED
    if ledger_code == LEDGER_IDEMPOTENCY_CONFLICT:
        return SERVICE_IDEMPOTENCY_CONFLICT
    if ledger_code == LEDGER_ALREADY_REVERSED:
        return SERVICE_ALREADY_REVERSED
    if ledger_code == LEDGER_ENTRY_NOT_FOUND:
        return SERVICE_NOT_FOUND
    if ledger_code == LEDGER_INVALID_STATE:
        return SERVICE_STATE_CONFLICT
    if ledger_code in (LEDGER_OVERDRAFT_NOT_ALLOWED, "OVERDRAFT_NOT_ALLOWED"):
        return SERVICE_LEDGER_REJECTED
    return SERVICE_LEDGER_REJECTED


# --------------------------------------------------------------------------- #
# 服务调用结果 ServiceCallResult
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class ServiceCallResult:
    """一次 ``CloudServiceContract`` 编排调用的统一结果（可序列化，入 v1.2 Schema）。"""

    ok: bool
    code: str
    http_status: int
    operation: str
    tenant_id: str
    trace_id: str
    span_id: str
    reason_code: str
    message: str = ""
    replayed: bool = False
    job_id: str | None = None
    job_status: str | None = None
    reserve_entry_id: str | None = None
    settle_entry_id: str | None = None
    release_entry_id: str | None = None
    reverse_entry_id: str | None = None
    dlq_id: str | None = None
    queue_code: str | None = None
    ledger_code: str | None = None
    cancel_outcome: str | None = None
    retry_delay_s: float | None = None
    audit_event_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise InvariantViolation("INVALID_SERVICE_RESULT", "ok 必须是 bool")
        if self.code not in SERVICE_CODES:
            raise InvariantViolation("INVALID_SERVICE_RESULT", f"未知服务结果码 {self.code!r}")
        if self.http_status != SERVICE_HTTP_STATUS[self.code]:
            raise InvariantViolation(
                "INVALID_SERVICE_RESULT",
                f"code={self.code} 必须配 http_status={SERVICE_HTTP_STATUS[self.code]}，收到 {self.http_status}",
            )
        if self.ok and self.code != SERVICE_OK:
            raise InvariantViolation("INVALID_SERVICE_RESULT", "ok=True 时 code 必须是 OK")
        if not self.ok and self.code == SERVICE_OK:
            raise InvariantViolation("INVALID_SERVICE_RESULT", "ok=False 时 code 不能是 OK")
        if self.operation not in SERVICE_CALL_OPERATIONS:
            raise InvariantViolation("INVALID_SERVICE_RESULT", f"未知 operation {self.operation!r}")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if not isinstance(self.trace_id, str) or not re.fullmatch(r"[0-9a-f]{32}", self.trace_id):
            raise InvariantViolation("INVALID_SERVICE_RESULT", "trace_id 必须是 32 位小写十六进制")
        if not isinstance(self.span_id, str) or not re.fullmatch(r"[0-9a-f]{16}", self.span_id):
            raise InvariantViolation("INVALID_SERVICE_RESULT", "span_id 必须是 16 位小写十六进制")
        if not isinstance(self.reason_code, str) or not CODE_RE.match(self.reason_code):
            raise InvariantViolation("INVALID_SERVICE_RESULT", f"reason_code 必须匹配 {CODE_PATTERN}，收到 {self.reason_code!r}")
        if not isinstance(self.message, str) or len(self.message) > 1024:
            raise InvariantViolation("INVALID_SERVICE_RESULT", "message 必须是 ≤1024 字符的字符串")
        if not isinstance(self.replayed, bool):
            raise InvariantViolation("INVALID_SERVICE_RESULT", "replayed 必须是 bool")
        for name in (
            "job_id",
            "reserve_entry_id",
            "settle_entry_id",
            "release_entry_id",
            "reverse_entry_id",
            "dlq_id",
        ):
            value = getattr(self, name)
            if value is not None:
                _require_id(value, name)
        if self.job_status is not None and self.job_status not in JOB_STATUSES:
            raise InvariantViolation("INVALID_SERVICE_RESULT", f"job_status 必须是 {JOB_STATUSES} 之一，收到 {self.job_status!r}")
        for name in ("queue_code", "ledger_code"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, str) or not CODE_RE.match(value)):
                raise InvariantViolation("INVALID_SERVICE_RESULT", f"{name} 必须匹配 {CODE_PATTERN}，收到 {value!r}")
        if self.cancel_outcome is not None and self.cancel_outcome not in CANCEL_OUTCOMES:
            raise InvariantViolation("INVALID_SERVICE_RESULT", f"cancel_outcome 必须是 {CANCEL_OUTCOMES} 之一")
        if self.retry_delay_s is not None:
            value = _require_number(self.retry_delay_s, "retry_delay_s")
            object.__setattr__(self, "retry_delay_s", value)
        raw_ids = self.audit_event_ids
        if isinstance(raw_ids, (str, bytes)) or not hasattr(raw_ids, "__iter__"):
            raise InvariantViolation("INVALID_SERVICE_RESULT", "audit_event_ids 必须是事件 id 序列")
        ids = tuple(_require_id(eid, "audit_event_ids[]") for eid in raw_ids)
        object.__setattr__(self, "audit_event_ids", ids)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "code": self.code,
            "http_status": self.http_status,
            "operation": self.operation,
            "tenant_id": self.tenant_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "reason_code": self.reason_code,
            "message": self.message,
            "replayed": self.replayed,
            "audit_event_ids": list(self.audit_event_ids),
        }
        for name in (
            "job_id",
            "job_status",
            "reserve_entry_id",
            "settle_entry_id",
            "release_entry_id",
            "reverse_entry_id",
            "dlq_id",
            "queue_code",
            "ledger_code",
            "cancel_outcome",
            "retry_delay_s",
        ):
            value = getattr(self, name)
            if value is not None:
                out[name] = value
        return out


@dataclass
class _TenantRuntime:
    tenant_id: str
    plan: QuotaPlan
    ledger: QuotaLedger
    queue: QueueContract


class CloudServiceContract:
    """租户隔离 + RBAC + 配额账本 + 队列 + 可观测 的端到端内存参考编排器。"""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        observability: ObservabilityBundle | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 epoch 秒）")
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self._lock = threading.RLock()
        if observability is None:
            observability = ObservabilityBundle(clock=lambda: self._iso_now())
        elif not isinstance(observability, ObservabilityBundle):
            raise InvariantViolation("INVALID_OBSERVABILITY", "observability 必须是 ObservabilityBundle 或 None")
        self._obs = observability
        self._tenants: dict[str, _TenantRuntime] = {}

    # ------------------------------ 时钟 / 可观测 --------------------------- #
    def _epoch_now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise InvariantViolation("INVALID_CLOCK", f"clock() 必须返回非负 epoch 秒，收到 {value!r}")
        return float(value)

    def _iso_now(self) -> str:
        return _utc_iso_from_epoch(self._epoch_now())

    @property
    def observability(self) -> ObservabilityBundle:
        return self._obs

    # ------------------------------ 租户注册 / 访问 ------------------------- #
    def register_tenant(
        self,
        tenant_id: str,
        *,
        plan: QuotaPlan | str | None = None,
        policy: QueuePolicy | None = None,
    ) -> QuotaLedger:
        """注册一个租户（独立 ``QuotaLedger`` + ``QueueContract``）；重复注册拒绝。"""
        tid = _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if plan is None:
            resolved_plan = DRAFT_PLANS["free"]
        elif isinstance(plan, str):
            if plan not in DRAFT_PLANS:
                raise InvariantViolation("INVALID_PLAN", f"未知计划档 {plan!r}；允许 {sorted(DRAFT_PLANS)}")
            resolved_plan = DRAFT_PLANS[plan]
        elif isinstance(plan, QuotaPlan):
            resolved_plan = plan
        else:
            raise InvariantViolation("INVALID_PLAN", f"plan 必须是 QuotaPlan / 档位名 / None，收到 {type(plan).__name__}")
        if policy is not None and not isinstance(policy, QueuePolicy):
            raise InvariantViolation("INVALID_QUEUE_POLICY", "policy 必须是 QueuePolicy 或 None")
        with self._lock:
            if tid in self._tenants:
                raise InvariantViolation("TENANT_ALREADY_REGISTERED", f"租户 {tid!r} 已注册")
            ledger = QuotaLedger(tid, resolved_plan, clock=lambda: self._iso_now())
            queue = QueueContract(
                policy if policy is not None else DEFAULT_QUEUE_POLICY,
                clock=self._epoch_now,
                ledger=ledger,
            )
            self._tenants[tid] = _TenantRuntime(tenant_id=tid, plan=resolved_plan, ledger=ledger, queue=queue)
            return ledger

    def tenants(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._tenants))

    def _runtime(self, tenant_id: str) -> _TenantRuntime:
        tid = _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        with self._lock:
            runtime = self._tenants.get(tid)
        if runtime is None:
            raise InvariantViolation("TENANT_NOT_REGISTERED", f"租户 {tid!r} 未注册（fail-closed）")
        return runtime

    def ledger(self, tenant_id: str) -> QuotaLedger:
        return self._runtime(tenant_id).ledger

    def queue(self, tenant_id: str) -> QueueContract:
        return self._runtime(tenant_id).queue

    # ------------------------------ 不变量审计 ------------------------------ #
    def verify_invariants(self) -> tuple[str, ...]:
        """全链路不变量：各租户账本不变量 + 队列/预占一致性 + 审计哈希链与标签订阅。"""
        violations: list[str] = []
        with self._lock:
            runtimes = list(self._tenants.values())
        for runtime in runtimes:
            tid = runtime.tenant_id
            for violation in runtime.ledger.verify_invariants():
                violations.append(f"LEDGER:{tid}:{violation}")
            entries = runtime.ledger.entries()
            by_id = {e.entry_id: e for e in entries}
            released = {
                e.related_entry_id for e in entries if e.kind == ENTRY_KIND_RELEASE and e.related_entry_id is not None
            }
            settled = {
                e.related_entry_id for e in entries if e.kind == ENTRY_KIND_SETTLE and e.related_entry_id is not None
            }
            for job in runtime.queue.jobs():
                if job.tenant_id != tid:
                    violations.append(f"JOB_TENANT_MISMATCH:{job.job_id}")
                if job.reserve_entry_id is None:
                    continue
                reserve = by_id.get(job.reserve_entry_id)
                if reserve is None:
                    violations.append(f"ORPHAN_JOB_RESERVATION:{job.job_id}")
                    continue
                if reserve.kind != ENTRY_KIND_RESERVE:
                    violations.append(f"JOB_RESERVATION_NOT_RESERVE:{job.job_id}")
                if reserve.tenant_id != tid:
                    violations.append(f"JOB_RESERVATION_TENANT_MISMATCH:{job.job_id}")
                if job.status == "succeeded" and job.reserve_entry_id not in settled:
                    violations.append(f"SUCCEEDED_JOB_NOT_SETTLED:{job.job_id}")
                if (
                    job.status in ("failed", "canceled", "timed_out")
                    and job.reserve_entry_id not in released
                    and job.reserve_entry_id not in settled
                ):
                    violations.append(f"TERMINAL_JOB_NOT_RELEASED:{job.job_id}")
                if job.status == "queued" and job.reserve_entry_id in released:
                    violations.append(f"QUEUED_JOB_ALREADY_RELEASED:{job.job_id}")
        for violation in self._obs.verify_invariants():
            violations.append(f"AUDIT:{violation}")
        return tuple(violations)

    # ------------------------------ 内部：trace / 指标 / 审计 ----------------- #
    def _begin(
        self,
        operation: str,
        *,
        principal: Any,
        tenant_id: Any,
        trace: TraceContext | None,
        action: str,
        resource_type: str,
        resource_id: str,
    ) -> tuple[TraceContext | None, ServiceCallResult | None]:
        """解析 trace：None → 以主体租户新建；主体租户与 trace 租户不一致 → 跨租户污染拒绝。"""
        actor_tenant = principal.tenant_id if isinstance(principal, Principal) else None
        if trace is None:
            if actor_tenant is not None:
                trace_tenant = actor_tenant
            elif isinstance(tenant_id, str) and ID_RE.match(tenant_id):
                trace_tenant = tenant_id
            else:
                raise InvariantViolation("INVALID_TENANT_ID", "无法确定 trace 归属租户（缺少合法主体与租户 id）")
            return self._obs.start_trace(tenant_id=trace_tenant), None
        if not isinstance(trace, TraceContext):
            raise InvariantViolation("INVALID_TRACE_CONTEXT", "trace 必须是 TraceContext 或 None")
        if actor_tenant is not None and trace.tenant_id != actor_tenant:
            # 跨租户 trace 污染：不把主体动作写进他租户 trace/审计；在主体租户的新 trace 上留拒绝记录
            safe_trace = self._obs.start_trace(tenant_id=actor_tenant, request_id=trace.request_id)
            actor_id = _safe_id(principal.principal_id, "unknown-actor")
            details = {
                "claimed_trace_tenant": _safe_id(trace.tenant_id, "invalid-tenant"),
                "resource_tenant_id": _safe_id(tenant_id, "invalid-tenant"),
            }
            event = self._obs.audit(
                safe_trace,
                actor_id=actor_id,
                action=action,
                decision=DECISION_DENY,
                reason_code=SERVICE_REASON_TRACE_TENANT_MISMATCH,
                resource_type=resource_type,
                resource_id=_safe_id(resource_id, actor_id),
                details=details,
            )
            code = SERVICE_CROSS_TENANT_DENIED
            self._record_service(trace=safe_trace, operation=operation, outcome=code)
            return safe_trace, ServiceCallResult(
                ok=False,
                code=code,
                http_status=SERVICE_HTTP_STATUS[code],
                operation=operation,
                tenant_id=actor_tenant,
                trace_id=safe_trace.trace_id,
                span_id=safe_trace.span_id,
                reason_code=SERVICE_REASON_TRACE_TENANT_MISMATCH,
                message="trace 绑定租户与主体租户不一致：拒绝跨租户 trace 污染（零副作用）",
                audit_event_ids=(event.event_id,),
            )
        return trace, None

    def _begin_worker(
        self,
        operation: str,
        *,
        tenant_id: Any,
        trace: TraceContext | None,
        action: str,
        resource_type: str,
        resource_id: str,
        lease_owner: str,
    ) -> tuple[TraceContext | None, ServiceCallResult | None]:
        """worker 路径（无 Principal）：trace 必须绑定 tenant_id；缺失则按 tenant_id 新建。"""
        if not isinstance(tenant_id, str) or not ID_RE.match(tenant_id):
            raise InvariantViolation("INVALID_TENANT_ID", f"tenant_id={tenant_id!r} 不符合 {ID_PATTERN}")
        if trace is None:
            return self._obs.start_trace(tenant_id=tenant_id), None
        if not isinstance(trace, TraceContext):
            raise InvariantViolation("INVALID_TRACE_CONTEXT", "trace 必须是 TraceContext 或 None")
        if trace.tenant_id != tenant_id:
            safe_trace = self._obs.start_trace(tenant_id=tenant_id, request_id=trace.request_id)
            actor_id = _safe_id(lease_owner, "unknown-worker")
            event = self._obs.audit(
                safe_trace,
                actor_id=actor_id,
                action=action,
                decision=DECISION_DENY,
                reason_code=SERVICE_REASON_TRACE_TENANT_MISMATCH,
                resource_type=resource_type,
                resource_id=_safe_id(resource_id, actor_id),
                details={"claimed_trace_tenant": _safe_id(trace.tenant_id, "invalid-tenant")},
            )
            code = SERVICE_CROSS_TENANT_DENIED
            self._record_service(trace=safe_trace, operation=operation, outcome=code)
            return safe_trace, ServiceCallResult(
                ok=False,
                code=code,
                http_status=SERVICE_HTTP_STATUS[code],
                operation=operation,
                tenant_id=tenant_id,
                trace_id=safe_trace.trace_id,
                span_id=safe_trace.span_id,
                reason_code=SERVICE_REASON_TRACE_TENANT_MISMATCH,
                message="worker trace 租户与目标租户不一致：拒绝跨租户 trace 污染（零副作用）",
                audit_event_ids=(event.event_id,),
            )
        return trace, None

    def _record_service(self, *, trace: TraceContext, operation: str, outcome: str) -> None:
        self._obs.record_metric(
            "ais_cloud_service_requests_total",
            1.0,
            trace=trace,
            labels={"operation": operation, "outcome": outcome},
        )

    def _record_auth(self, *, trace: TraceContext, action: str, decision: bool, role: str) -> None:
        self._obs.record_metric(
            "ais_cloud_auth_decisions_total",
            1.0,
            trace=trace,
            labels={"action": action, "decision": "allow" if decision else "deny", "role": role or "unknown"},
        )

    def _record_quota(self, *, trace: TraceContext, runtime: _TenantRuntime, dimension: str, operation: str, code: str) -> None:
        labels = {"dimension": dimension, "operation": operation, "code": code}
        self._obs.record_metric("ais_cloud_quota_operations_total", 1.0, trace=trace, labels=labels)
        ledger = runtime.ledger
        used = ledger.used(dimension)
        limit = ledger.limit(dimension)
        utilization = 0.0 if limit <= 0 else min(max(used / limit, 0.0), 1.0)
        self._obs.record_metric(
            "ais_cloud_quota_used_units", used, trace=trace, labels={"dimension": dimension}
        )
        self._obs.record_metric(
            "ais_cloud_quota_utilization_ratio", utilization, trace=trace, labels={"dimension": dimension}
        )

    def _record_invariants_metric(self, *, trace: TraceContext, runtime: _TenantRuntime) -> None:
        violations = len(runtime.ledger.verify_invariants())
        self._obs.record_metric(
            "ais_cloud_ledger_invariant_violations", float(violations), trace=trace
        )

    def _result(
        self,
        *,
        ok: bool,
        code: str,
        operation: str,
        trace: TraceContext,
        reason_code: str,
        message: str = "",
        event_ids: list[str] | tuple[str, ...] = (),
        **extra: Any,
    ) -> ServiceCallResult:
        return ServiceCallResult(
            ok=ok,
            code=code,
            http_status=SERVICE_HTTP_STATUS[code],
            operation=operation,
            tenant_id=trace.tenant_id,
            trace_id=trace.trace_id,
            span_id=trace.span_id,
            reason_code=reason_code,
            message=message[:1024],
            audit_event_ids=tuple(event_ids),
            **extra,
        )

    # ----------------------------------------------------------------------- #
    # 1) 提交任务：authorize → ledger.reserve → queue.submit
    # ----------------------------------------------------------------------- #
    def submit_job(
        self,
        principal: Principal,
        *,
        tenant_id: str,
        project_id: str,
        dimension: str,
        amount: float,
        idempotency_key: str,
        params: Mapping[str, Any] | None = None,
        job_id: str | None = None,
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """提交任务：RBAC → 预占配额（幂等键）→ 入队；拒绝时零扣减、零入队但审计 + 指标落盘。"""
        operation = "submit_job"
        with self._lock:
            trace, denied = self._begin(
                operation,
                principal=principal,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_SUBMIT,
                resource_type="project",
                resource_id=_safe_id(project_id, "invalid-project"),
            )
            if denied is not None:
                return denied
            assert trace is not None
            event_ids: list[str] = []

            # 1) RBAC（跨租户在 authorize 第 4 步即拒）
            decision = authorize(principal, Permission.JOB_SUBMIT, tenant_id, resource_project_id=project_id)
            self._record_auth(
                trace=trace,
                action=Permission.JOB_SUBMIT.value,
                decision=decision.allowed,
                role=decision.role,
            )
            if not decision.allowed:
                code = (
                    SERVICE_CROSS_TENANT_DENIED
                    if decision.code == AUTH_CROSS_TENANT_DENIED
                    else SERVICE_PERMISSION_DENIED
                )
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(decision.principal_id, "unknown-actor"),
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=decision.code,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, _safe_id(decision.principal_id, "unknown-actor")),
                    details={
                        "resource_tenant_id": _safe_id(tenant_id, "invalid-tenant"),
                        "resource_project_id": _safe_id(project_id, "invalid-project"),
                    },
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=decision.code,
                    message=decision.reason,
                    event_ids=event_ids,
                )

            runtime = self._tenants.get(tenant_id)
            if runtime is None:
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(decision.principal_id, "unknown-actor"),
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, "invalid-tenant"),
                    details={"resource_tenant_id": _safe_id(tenant_id, "invalid-tenant")},
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    message=f"租户 {tenant_id!r} 未注册（fail-closed，零扣减零入队）",
                    event_ids=event_ids,
                )

            ledger = runtime.ledger
            queue = runtime.queue
            actor_id = decision.principal_id
            try:
                idempotency_key = _require_idempotency_key(idempotency_key)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="project",
                    resource_id=_safe_id(project_id, "invalid-project"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            reserve_key = _derived_idempotency_key("res", idempotency_key)
            # 幂等键在队列侧已过 TTL：本次属于新 generation，账本预占键也带上代次，
            # 避免把新任务挂到旧代次可能已结算/已释放的预占分录上。
            latest_idem = queue.idempotency_store.latest(tenant_id, idempotency_key)
            if latest_idem is not None and queue.idempotency_store.is_expired(latest_idem):
                reserve_key = _derived_idempotency_key(
                    f"res-g{latest_idem.generation + 1}", idempotency_key
                )

            # 2) 预占（幂等键）
            try:
                reserve: LedgerResult = ledger.reserve(dimension, amount, reserve_key, reason=f"job_submit:{project_id}")
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_RESERVE,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="quota",
                    resource_id=_safe_id(project_id, "invalid-project"),
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=event_ids,
                )
            self._record_quota(trace=trace, runtime=runtime, dimension=dimension, operation="reserve", code=reserve.code)
            if not reserve.ok:
                quota_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_RESERVE,
                    decision=DECISION_DENY,
                    reason_code=reserve.code,
                    resource_type="quota",
                    resource_id=_safe_id(project_id, "invalid-project"),
                    details={"dimension": dimension, "requested": str(amount)},
                )
                job_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=reserve.code,
                    resource_type="project",
                    resource_id=_safe_id(project_id, "invalid-project"),
                )
                event_ids.extend([quota_event.event_id, job_event.event_id])
                code = _map_ledger_failure_code(reserve.code)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=reserve.code,
                    message=reserve.message,
                    event_ids=event_ids,
                    ledger_code=reserve.code,
                )

            assert reserve.entry is not None
            reserve_entry_id = reserve.entry.entry_id
            reserve_was_fresh = (not reserve.replayed) and reserve.code == LEDGER_OK

            # 3) 入队
            try:
                qres: QueueResult = queue.submit(
                    tenant_id=tenant_id,
                    project_id=project_id,
                    submitted_by=actor_id,
                    idempotency_key=idempotency_key,
                    params=dict(params) if params is not None else None,
                    job_id=job_id,
                    reserve_entry_id=reserve_entry_id,
                )
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="project",
                    resource_id=_safe_id(project_id, "invalid-project"),
                )
                event_ids.append(event.event_id)
                if reserve_was_fresh:
                    rel = ledger.release(reserve_entry_id, _derived_idempotency_key("rel", idempotency_key), reason="submit_input_rejected")
                    self._record_quota(trace=trace, runtime=runtime, dimension=dimension, operation="release", code=rel.code)
                    rel_event = self._obs.audit(
                        trace,
                        actor_id=actor_id,
                        action=AUDIT_QUOTA_RELEASE,
                        decision=DECISION_ALLOW if rel.ok else DECISION_DENY,
                        reason_code=rel.code,
                        resource_type="quota",
                        resource_id=_safe_id(reserve_entry_id, "invalid-entry"),
                        details={"cause": "submit_input_rejected"},
                    )
                    event_ids.append(rel_event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=event_ids,
                    ledger_code=reserve.code,
                )

            if not qres.ok:
                # 队列拒绝：若本次是新鲜预占，自动释放（零孤儿预占）
                if reserve_was_fresh:
                    rel = ledger.release(
                        reserve_entry_id,
                        _derived_idempotency_key("rel", idempotency_key),
                        reason="queue_submit_rejected",
                    )
                    self._record_quota(trace=trace, runtime=runtime, dimension=dimension, operation="release", code=rel.code)
                    rel_event = self._obs.audit(
                        trace,
                        actor_id=actor_id,
                        action=AUDIT_QUOTA_RELEASE,
                        decision=DECISION_ALLOW if rel.ok else DECISION_DENY,
                        reason_code=rel.code,
                        resource_type="quota",
                        resource_id=_safe_id(reserve_entry_id, "invalid-entry"),
                        details={"cause": qres.code},
                    )
                    event_ids.append(rel_event.event_id)
                job_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_SUBMIT,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="project",
                    resource_id=_safe_id(project_id, "invalid-project"),
                )
                event_ids.append(job_event.event_id)
                code = _map_queue_failure_code(qres.code)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=event_ids,
                    ledger_code=reserve.code,
                    queue_code=qres.code,
                )

            job = qres.job
            assert job is not None
            if qres.code == QUEUE_IDEMPOTENCY_REPLAY:
                # 幂等重放：不重复计数 jobs_submitted
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_SUBMIT,
                    decision=DECISION_ALLOW,
                    reason_code="IDEMPOTENCY_REPLAY",
                    resource_type="job",
                    resource_id=job.job_id,
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
                return self._result(
                    ok=True,
                    code=SERVICE_OK,
                    operation=operation,
                    trace=trace,
                    reason_code="IDEMPOTENCY_REPLAY",
                    message=qres.message,
                    event_ids=event_ids,
                    replayed=True,
                    job_id=job.job_id,
                    job_status=job.status,
                    reserve_entry_id=job.reserve_entry_id or reserve_entry_id,
                    queue_code=qres.code,
                    ledger_code=reserve.code,
                )

            # 首次提交成功（含幂等键 TTL 过期后的新代次 SUBMITTED_AFTER_EXPIRY）
            if qres.code == SUBMITTED_AFTER_EXPIRY and not reserve_was_fresh:
                raise InvariantViolation(
                    "INCONSISTENT_IDEMPOTENCY_GENERATION",
                    "队列判定幂等键已过期并新建任务，但账本预占是重放分录；拒绝挂接旧预占",
                )
            self._obs.record_metric("ais_cloud_jobs_submitted_total", 1.0, trace=trace)
            reserve_event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_QUOTA_RESERVE,
                decision=DECISION_ALLOW,
                reason_code=reserve.code,
                resource_type="quota",
                resource_id=reserve_entry_id,
                details={"dimension": dimension, "requested": str(amount)},
            )
            job_event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_SUBMIT,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=job.job_id,
                details={
                    "project_id": project_id,
                    "reserve_entry_id": reserve_entry_id,
                    "dimension": dimension,
                },
            )
            event_ids.extend([reserve_event.event_id, job_event.event_id])
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=event_ids,
                replayed=False,
                job_id=job.job_id,
                job_status=job.status,
                reserve_entry_id=reserve_entry_id,
                queue_code=qres.code,
                ledger_code=reserve.code,
            )

    # ----------------------------------------------------------------------- #
    # 2) worker 路径：lease / start / complete / fail
    # ----------------------------------------------------------------------- #
    def lease_job(
        self,
        tenant_id: str,
        job_id: str,
        lease_owner: str,
        *,
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """worker 租约任务（queued → leased）。"""
        operation = "lease_job"
        with self._lock:
            trace, denied = self._begin_worker(
                operation,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_LEASE,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
                lease_owner=lease_owner,
            )
            if denied is not None:
                return denied
            assert trace is not None
            runtime = self._runtime(tenant_id)
            event_ids: list[str] = []
            try:
                qres = runtime.queue.lease(job_id, lease_owner)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(lease_owner, "unknown-worker"),
                    action=AUDIT_LEASE,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            if not qres.ok:
                code = _map_queue_failure_code(qres.code)
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(lease_owner, "unknown-worker"),
                    action=AUDIT_LEASE,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                    details={"lease_owner": _safe_id(lease_owner, "unknown-worker")},
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=event_ids,
                    job_id=_safe_id(job_id, "invalid-job"),
                    queue_code=qres.code,
                    retry_delay_s=qres.retry_delay_s if qres.code == NOT_YET_DUE else None,
                )
            job = qres.job
            assert job is not None
            event = self._obs.audit(
                trace,
                actor_id=_safe_id(lease_owner, "unknown-worker"),
                action=AUDIT_LEASE,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=job.job_id,
                details={"lease_owner": _safe_id(lease_owner, "unknown-worker"), "attempt": str(job.attempts)},
            )
            event_ids.append(event.event_id)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=event_ids,
                job_id=job.job_id,
                job_status=job.status,
                reserve_entry_id=job.reserve_entry_id,
                queue_code=qres.code,
            )

    def start_job(
        self,
        tenant_id: str,
        job_id: str,
        lease_owner: str,
        *,
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """worker 开始执行（leased → running）。"""
        operation = "start_job"
        with self._lock:
            trace, denied = self._begin_worker(
                operation,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_START,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
                lease_owner=lease_owner,
            )
            if denied is not None:
                return denied
            assert trace is not None
            runtime = self._runtime(tenant_id)
            try:
                qres = runtime.queue.start(job_id, lease_owner)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(lease_owner, "unknown-worker"),
                    action=AUDIT_START,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            if not qres.ok:
                code = _map_queue_failure_code(qres.code)
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(lease_owner, "unknown-worker"),
                    action=AUDIT_START,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=[event.event_id],
                    job_id=_safe_id(job_id, "invalid-job"),
                    queue_code=qres.code,
                )
            job = qres.job
            assert job is not None
            event = self._obs.audit(
                trace,
                actor_id=_safe_id(lease_owner, "unknown-worker"),
                action=AUDIT_START,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=job.job_id,
                details={"lease_owner": _safe_id(lease_owner, "unknown-worker")},
            )
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=[event.event_id],
                job_id=job.job_id,
                job_status=job.status,
                reserve_entry_id=job.reserve_entry_id,
                queue_code=qres.code,
            )

    def complete_job(
        self,
        tenant_id: str,
        job_id: str,
        lease_owner: str,
        *,
        actual: float,
        idempotency_key: str | None = None,
        allow_delta_from_available: bool = False,
        reason: str = "",
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """worker 完成任务（running → succeeded）→ ``ledger.settle``（多退少补）。

        结算前预校验与 ``QuotaLedger.settle`` 口径一致（实耗 > 预占且未显式
        ``allow_delta_from_available`` → ``LEDGER_REJECTED`` / ``OVERDRAFT_NOT_ALLOWED``；
        补扣后越过上限 → ``QUOTA_EXCEEDED``），失败时任务保持 ``running``、账本零变化。
        边界：若调用方传入的 ``idempotency_key`` 与另一笔结算冲突，可能在 ``complete``
        之后才被 ``settle`` 以 409 拒绝；此时任务为 ``succeeded`` 而预占未结算，
        ``verify_invariants()`` 会报 ``SUCCEEDED_JOB_NOT_SETTLED`` 供人工处理。
        """
        operation = "complete_job"
        with self._lock:
            trace, denied = self._begin_worker(
                operation,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_COMPLETE,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
                lease_owner=lease_owner,
            )
            if denied is not None:
                return denied
            assert trace is not None
            runtime = self._runtime(tenant_id)
            ledger = runtime.ledger
            queue = runtime.queue
            actor_id = _safe_id(lease_owner, "unknown-worker")
            event_ids: list[str] = []

            job = queue.get_job(job_id) if isinstance(job_id, str) and ID_RE.match(job_id) else None
            if job is None:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_COMPLETE,
                    decision=DECISION_DENY,
                    reason_code=QUEUE_JOB_NOT_FOUND,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_NOT_FOUND)
                return self._result(
                    ok=False,
                    code=SERVICE_NOT_FOUND,
                    operation=operation,
                    trace=trace,
                    reason_code=QUEUE_JOB_NOT_FOUND,
                    message=f"找不到任务 {job_id!r}",
                    event_ids=[event.event_id],
                )

            reserve_id = job.reserve_entry_id
            reserve_entry = ledger.entry_by_id(reserve_id) if reserve_id is not None else None
            if reserve_entry is None:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_COMPLETE,
                    decision=DECISION_DENY,
                    reason_code=SERVICE_REASON_MISSING_RESERVATION,
                    resource_type="job",
                    resource_id=job.job_id,
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_STATE_CONFLICT)
                return self._result(
                    ok=False,
                    code=SERVICE_STATE_CONFLICT,
                    operation=operation,
                    trace=trace,
                    reason_code=SERVICE_REASON_MISSING_RESERVATION,
                    message="任务没有可结算的预占分录（拒绝结算，零副作用）",
                    event_ids=[event.event_id],
                    job_id=job.job_id,
                    job_status=job.status,
                )

            # 结算前预校验（与 ledger.settle 口径一致，避免 complete 后才发现无法结算）
            try:
                actual_value = _require_number(actual, "actual", allow_zero=True)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_SETTLE,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="quota",
                    resource_id=reserve_id,
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                    job_id=job.job_id,
                    job_status=job.status,
                )
            dimension = reserve_entry.dimension
            reserved = reserve_entry.amount
            delta = actual_value - reserved
            if delta > EPS and not allow_delta_from_available:
                quota_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_SETTLE,
                    decision=DECISION_DENY,
                    reason_code=LEDGER_OVERDRAFT_NOT_ALLOWED,
                    resource_type="quota",
                    resource_id=reserve_id,
                    details={"dimension": dimension, "reserved": str(reserved), "actual": str(actual_value)},
                )
                job_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_COMPLETE,
                    decision=DECISION_DENY,
                    reason_code=LEDGER_OVERDRAFT_NOT_ALLOWED,
                    resource_type="job",
                    resource_id=job.job_id,
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_LEDGER_REJECTED)
                return self._result(
                    ok=False,
                    code=SERVICE_LEDGER_REJECTED,
                    operation=operation,
                    trace=trace,
                    reason_code=LEDGER_OVERDRAFT_NOT_ALLOWED,
                    message=(
                        f"实际消耗 {actual_value:g} > 预占 {reserved:g}（需补扣 {delta:g} {dimension}）："
                        "拒绝隐式超额透支；如确需按可用余额补扣，请显式 allow_delta_from_available=True"
                    ),
                    event_ids=[quota_event.event_id, job_event.event_id],
                    job_id=job.job_id,
                    job_status=job.status,
                    ledger_code=LEDGER_OVERDRAFT_NOT_ALLOWED,
                )
            if delta > EPS and allow_delta_from_available:
                if ledger.used(dimension) + delta > ledger.limit(dimension) + EPS:
                    quota_event = self._obs.audit(
                        trace,
                        actor_id=actor_id,
                        action=AUDIT_QUOTA_SETTLE,
                        decision=DECISION_DENY,
                        reason_code=LEDGER_QUOTA_EXCEEDED,
                        resource_type="quota",
                        resource_id=reserve_id,
                        details={"dimension": dimension, "reserved": str(reserved), "actual": str(actual_value)},
                    )
                    job_event = self._obs.audit(
                        trace,
                        actor_id=actor_id,
                        action=AUDIT_COMPLETE,
                        decision=DECISION_DENY,
                        reason_code=LEDGER_QUOTA_EXCEEDED,
                        resource_type="job",
                        resource_id=job.job_id,
                    )
                    self._record_service(trace=trace, operation=operation, outcome=SERVICE_QUOTA_EXCEEDED)
                    return self._result(
                        ok=False,
                        code=SERVICE_QUOTA_EXCEEDED,
                        operation=operation,
                        trace=trace,
                        reason_code=LEDGER_QUOTA_EXCEEDED,
                        message=f"补扣 {delta:g} {dimension} 后余额将超过上限（拒绝，不扣负）",
                        event_ids=[quota_event.event_id, job_event.event_id],
                        job_id=job.job_id,
                        job_status=job.status,
                        ledger_code=LEDGER_QUOTA_EXCEEDED,
                    )

            # 1) 队列完成
            qres = queue.complete(job_id, lease_owner)
            if not qres.ok:
                code = _map_queue_failure_code(qres.code)
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_COMPLETE,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=job.job_id,
                    details={"lease_owner": actor_id},
                )
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=[event.event_id],
                    job_id=job.job_id,
                    job_status=job.status,
                    queue_code=qres.code,
                )

            # 2) 账本结算（多退少补）
            settle_key = (
                _require_idempotency_key(idempotency_key)
                if idempotency_key is not None
                else f"settle-{job.job_id}"
            )
            sres: LedgerResult = ledger.settle(
                reserve_id,
                actual_value,
                settle_key,
                reason=reason or "job_completed",
                allow_delta_from_available=allow_delta_from_available,
            )
            self._record_quota(trace=trace, runtime=runtime, dimension=dimension, operation="settle", code=sres.code)
            if not sres.ok:
                quota_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_SETTLE,
                    decision=DECISION_DENY,
                    reason_code=sres.code,
                    resource_type="quota",
                    resource_id=reserve_id,
                    details={"dimension": dimension, "actual": str(actual_value)},
                )
                job_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_COMPLETE,
                    decision=DECISION_DENY,
                    reason_code=sres.code,
                    resource_type="job",
                    resource_id=job.job_id,
                )
                code = _map_ledger_failure_code(sres.code)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=sres.code,
                    message=sres.message,
                    event_ids=[quota_event.event_id, job_event.event_id],
                    job_id=job.job_id,
                    job_status="succeeded",
                    queue_code=qres.code,
                    ledger_code=sres.code,
                )

            assert sres.entry is not None
            settle_entry_id = sres.entry.entry_id
            completed_job = qres.job
            assert completed_job is not None
            # 执行时长 = 完成时刻 - 进入 running（或 lease）时的 updated_at（complete 前取到的快照）
            elapsed = max(0.0, self._epoch_now() - job.updated_at) if job.updated_at else 0.0
            job_event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_COMPLETE,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=completed_job.job_id,
                details={
                    "lease_owner": actor_id,
                    "settle_entry_id": settle_entry_id,
                    "actual": str(actual_value),
                },
            )
            quota_event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_QUOTA_SETTLE,
                decision=DECISION_ALLOW,
                reason_code=sres.code,
                resource_type="quota",
                resource_id=settle_entry_id,
                details={
                    "dimension": dimension,
                    "reserved": str(reserved),
                    "actual": str(actual_value),
                    "reserve_entry_id": reserve_id,
                },
            )
            event_ids.extend([job_event.event_id, quota_event.event_id])
            self._obs.record_metric(
                "ais_cloud_jobs_completed_total", 1.0, trace=trace, labels={"outcome": "succeeded"}
            )
            self._obs.record_metric(
                "ais_cloud_job_execution_seconds",
                elapsed,
                trace=trace,
                labels={"outcome": "succeeded"},
            )
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=f"{qres.message}；{sres.message}",
                event_ids=event_ids,
                replayed=sres.replayed,
                job_id=completed_job.job_id,
                job_status=completed_job.status,
                reserve_entry_id=reserve_id,
                settle_entry_id=settle_entry_id,
                queue_code=qres.code,
                ledger_code=sres.code,
            )

    def fail_job(
        self,
        tenant_id: str,
        job_id: str,
        lease_owner: str,
        error_code: str,
        last_error: str = "",
        *,
        rng_sample: float | None = None,
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """worker 报告失败：可重试 → 退避回队；不可重试 / 重试耗尽 → 进 DLQ 并自动释放预占。"""
        operation = "fail_job"
        with self._lock:
            trace, denied = self._begin_worker(
                operation,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_FAIL,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
                lease_owner=lease_owner,
            )
            if denied is not None:
                return denied
            assert trace is not None
            runtime = self._runtime(tenant_id)
            actor_id = _safe_id(lease_owner, "unknown-worker")
            try:
                qres = runtime.queue.fail(job_id, lease_owner, error_code, last_error, rng_sample=rng_sample)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_FAIL,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            event_ids: list[str] = []
            if not qres.ok:
                code = _map_queue_failure_code(qres.code)
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_FAIL,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=[event.event_id],
                    job_id=_safe_id(job_id, "invalid-job"),
                    queue_code=qres.code,
                )
            job = qres.job
            assert job is not None

            if qres.code == RETRY_SCHEDULED:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_FAIL,
                    decision=DECISION_ALLOW,
                    reason_code=RETRY_SCHEDULED,
                    resource_type="job",
                    resource_id=job.job_id,
                    details={
                        "error_code": error_code,
                        "attempt": str(job.attempts),
                        "retry_delay_s": str(qres.retry_delay_s),
                    },
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
                return self._result(
                    ok=True,
                    code=SERVICE_OK,
                    operation=operation,
                    trace=trace,
                    reason_code=RETRY_SCHEDULED,
                    message=qres.message,
                    event_ids=event_ids,
                    job_id=job.job_id,
                    job_status=job.status,
                    reserve_entry_id=job.reserve_entry_id,
                    queue_code=qres.code,
                    retry_delay_s=qres.retry_delay_s,
                )

            is_cancel = qres.code == CANCELED
            terminal_outcome = "canceled" if is_cancel else "failed"
            source_reason = (
                qres.dead_letter.source_reason if qres.dead_letter is not None else None
            )
            release_entry_id: str | None = None
            release_result = qres.release_result
            if release_result is not None:
                dimension = release_result.dimension or _reserved_dimension(runtime.ledger, job.reserve_entry_id)
                if dimension is not None:
                    self._record_quota(
                        trace=trace,
                        runtime=runtime,
                        dimension=dimension,
                        operation="release",
                        code=release_result.code,
                    )
                rel_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_RELEASE,
                    decision=DECISION_ALLOW if release_result.ok else DECISION_DENY,
                    reason_code=release_result.code,
                    resource_type="quota",
                    resource_id=release_result.entry.entry_id if release_result.entry is not None else job.job_id,
                    details={"cause": qres.code},
                )
                event_ids.append(rel_event.event_id)
                if release_result.entry is not None:
                    release_entry_id = release_result.entry.entry_id

            details = {"error_code": error_code}
            if source_reason is not None:
                details["source_reason"] = source_reason
            if qres.dead_letter is not None:
                details["dlq_id"] = qres.dead_letter.dlq_id
            event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_FAIL,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=job.job_id,
                details=details,
            )
            event_ids.append(event.event_id)
            self._obs.record_metric(
                "ais_cloud_jobs_completed_total", 1.0, trace=trace, labels={"outcome": terminal_outcome}
            )
            if source_reason is not None:
                assert source_reason in (DLQ_SOURCE_NON_RETRYABLE, DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED)
                self._obs.record_metric(
                    "ais_cloud_jobs_dead_lettered_total",
                    1.0,
                    trace=trace,
                    labels={"source_reason": source_reason},
                )
            if is_cancel:
                self._obs.record_metric(
                    "ais_cloud_queue_cancel_total", 1.0, trace=trace, labels={"outcome": "canceled"}
                )
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=event_ids,
                job_id=job.job_id,
                job_status=job.status,
                reserve_entry_id=job.reserve_entry_id,
                release_entry_id=release_entry_id,
                dlq_id=qres.dead_letter.dlq_id if qres.dead_letter is not None else None,
                queue_code=qres.code,
                cancel_outcome="canceled" if is_cancel else None,
            )

    # ----------------------------------------------------------------------- #
    # 3) 取消链路：cancel_job（RBAC）/ confirm_cancel_job（worker）
    # ----------------------------------------------------------------------- #
    def cancel_job(
        self,
        principal: Principal,
        *,
        tenant_id: str,
        job_id: str,
        reason: str = "",
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """取消任务（RBAC ``job:cancel``）：queued 立即释放；leased/running 合作式；终态 409。"""
        operation = "cancel_job"
        with self._lock:
            trace, denied = self._begin(
                operation,
                principal=principal,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_CANCEL,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
            )
            if denied is not None:
                return denied
            assert trace is not None
            event_ids: list[str] = []

            # 第 1 次授权：先判跨租户 / 角色（不依赖任务查询）
            pre_decision = authorize(principal, Permission.JOB_CANCEL, tenant_id)
            if pre_decision.code == AUTH_CROSS_TENANT_DENIED:
                self._record_auth(
                    trace=trace, action=Permission.JOB_CANCEL.value, decision=False, role=pre_decision.role
                )
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(pre_decision.principal_id, "unknown-actor"),
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=pre_decision.code,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, _safe_id(job_id, "job")),
                    details={"resource_tenant_id": _safe_id(tenant_id, "invalid-tenant")},
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_CROSS_TENANT_DENIED)
                return self._result(
                    ok=False,
                    code=SERVICE_CROSS_TENANT_DENIED,
                    operation=operation,
                    trace=trace,
                    reason_code=pre_decision.code,
                    message=pre_decision.reason,
                    event_ids=event_ids,
                    job_id=_safe_id(job_id, "invalid-job"),
                )
            if not pre_decision.allowed and pre_decision.code != AUTH_PROJECT_ID_REQUIRED:
                self._record_auth(
                    trace=trace, action=Permission.JOB_CANCEL.value, decision=False, role=pre_decision.role
                )
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(pre_decision.principal_id, "unknown-actor"),
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=pre_decision.code,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, _safe_id(job_id, "job")),
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_PERMISSION_DENIED)
                return self._result(
                    ok=False,
                    code=SERVICE_PERMISSION_DENIED,
                    operation=operation,
                    trace=trace,
                    reason_code=pre_decision.code,
                    message=pre_decision.reason,
                    event_ids=event_ids,
                    job_id=_safe_id(job_id, "invalid-job"),
                )

            runtime = self._tenants.get(tenant_id)
            if runtime is None:
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(pre_decision.principal_id, "unknown-actor"),
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, "invalid-tenant"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    message=f"租户 {tenant_id!r} 未注册（fail-closed）",
                    event_ids=[event.event_id],
                    job_id=_safe_id(job_id, "invalid-job"),
                )

            job = runtime.queue.get_job(job_id) if isinstance(job_id, str) and ID_RE.match(job_id) else None
            if job is None:
                self._record_auth(
                    trace=trace, action=Permission.JOB_CANCEL.value, decision=pre_decision.allowed, role=pre_decision.role
                )
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(pre_decision.principal_id, "unknown-actor"),
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=QUEUE_JOB_NOT_FOUND,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_NOT_FOUND)
                return self._result(
                    ok=False,
                    code=SERVICE_NOT_FOUND,
                    operation=operation,
                    trace=trace,
                    reason_code=QUEUE_JOB_NOT_FOUND,
                    message=f"找不到任务 {job_id!r}",
                    event_ids=[event.event_id],
                    job_id=_safe_id(job_id, "invalid-job"),
                )

            # 第 2 次授权：带任务所属项目做项目级 ACL 校验
            decision = authorize(principal, Permission.JOB_CANCEL, tenant_id, resource_project_id=job.project_id)
            self._record_auth(
                trace=trace, action=Permission.JOB_CANCEL.value, decision=decision.allowed, role=decision.role
            )
            if not decision.allowed:
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(decision.principal_id, "unknown-actor"),
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=decision.code,
                    resource_type="job",
                    resource_id=job.job_id,
                    details={"project_id": job.project_id},
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_PERMISSION_DENIED)
                return self._result(
                    ok=False,
                    code=SERVICE_PERMISSION_DENIED,
                    operation=operation,
                    trace=trace,
                    reason_code=decision.code,
                    message=decision.reason,
                    event_ids=event_ids,
                    job_id=job.job_id,
                    job_status=job.status,
                )

            qres = runtime.queue.cancel(job_id, actor=decision.principal_id, reason=reason)
            if qres.code == "JOB_NOT_FOUND":
                event = self._obs.audit(
                    trace,
                    actor_id=decision.principal_id,
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=job.job_id,
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_NOT_FOUND)
                return self._result(
                    ok=False,
                    code=SERVICE_NOT_FOUND,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=[event.event_id],
                    job_id=job.job_id,
                    queue_code=qres.code,
                )
            if not qres.ok:
                # 终态取消：409 CANCEL_CONFLICT，不释放
                event = self._obs.audit(
                    trace,
                    actor_id=decision.principal_id,
                    action=AUDIT_CANCEL,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=job.job_id,
                    details={"job_status": job.status},
                )
                event_ids.append(event.event_id)
                if qres.code == CANCEL_CONFLICT:
                    self._obs.record_metric(
                        "ais_cloud_queue_cancel_total", 1.0, trace=trace, labels={"outcome": "conflict"}
                    )
                code = _map_queue_failure_code(qres.code)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=event_ids,
                    job_id=job.job_id,
                    job_status=job.status,
                    queue_code=qres.code,
                    cancel_outcome="conflict" if qres.code == CANCEL_CONFLICT else None,
                )

            canceled_job = qres.job
            assert canceled_job is not None
            release_entry_id: str | None = None
            release_result = qres.release_result
            if release_result is not None:
                dimension = _reserved_dimension(runtime.ledger, canceled_job.reserve_entry_id)
                if dimension is not None:
                    self._record_quota(
                        trace=trace,
                        runtime=runtime,
                        dimension=dimension,
                        operation="release",
                        code=release_result.code,
                    )
                rel_event = self._obs.audit(
                    trace,
                    actor_id=decision.principal_id,
                    action=AUDIT_QUOTA_RELEASE,
                    decision=DECISION_ALLOW if release_result.ok else DECISION_DENY,
                    reason_code=release_result.code,
                    resource_type="quota",
                    resource_id=release_result.entry.entry_id if release_result.entry is not None else job.job_id,
                    details={"cause": qres.code},
                )
                event_ids.append(rel_event.event_id)
                if release_result.entry is not None:
                    release_entry_id = release_result.entry.entry_id

            if qres.code == CANCELED:
                cancel_outcome = "canceled"
                self._obs.record_metric(
                    "ais_cloud_jobs_completed_total", 1.0, trace=trace, labels={"outcome": "canceled"}
                )
            else:
                cancel_outcome = "cancel_requested"
            self._obs.record_metric(
                "ais_cloud_queue_cancel_total", 1.0, trace=trace, labels={"outcome": cancel_outcome}
            )
            event = self._obs.audit(
                trace,
                actor_id=decision.principal_id,
                action=AUDIT_CANCEL,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=canceled_job.job_id,
                details={"cancel_outcome": cancel_outcome},
            )
            event_ids.append(event.event_id)
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=event_ids,
                job_id=canceled_job.job_id,
                job_status=canceled_job.status,
                reserve_entry_id=canceled_job.reserve_entry_id,
                release_entry_id=release_entry_id,
                queue_code=qres.code,
                cancel_outcome=cancel_outcome,
            )

    def confirm_cancel_job(
        self,
        tenant_id: str,
        job_id: str,
        lease_owner: str,
        *,
        reason: str = "",
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """worker 合作式确认取消：leased/running 且已 cancel_requested → canceled 并释放预占。"""
        operation = "confirm_cancel_job"
        with self._lock:
            trace, denied = self._begin_worker(
                operation,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_CANCEL_CONFIRM,
                resource_type="job",
                resource_id=_safe_id(job_id, "invalid-job"),
                lease_owner=lease_owner,
            )
            if denied is not None:
                return denied
            assert trace is not None
            runtime = self._runtime(tenant_id)
            actor_id = _safe_id(lease_owner, "unknown-worker")
            try:
                qres = runtime.queue.confirm_cancel(job_id, lease_owner, reason=reason)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_CANCEL_CONFIRM,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            if not qres.ok:
                code = _map_queue_failure_code(qres.code)
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_CANCEL_CONFIRM,
                    decision=DECISION_DENY,
                    reason_code=qres.code,
                    resource_type="job",
                    resource_id=_safe_id(job_id, "invalid-job"),
                )
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=qres.code,
                    message=qres.message,
                    event_ids=[event.event_id],
                    job_id=_safe_id(job_id, "invalid-job"),
                    job_status=qres.job.status if qres.job is not None else None,
                    queue_code=qres.code,
                    cancel_outcome="conflict" if qres.code == CANCEL_CONFLICT else None,
                )
            job = qres.job
            assert job is not None
            event_ids: list[str] = []
            release_entry_id: str | None = None
            release_result = qres.release_result
            if release_result is not None:
                dimension = _reserved_dimension(runtime.ledger, job.reserve_entry_id)
                if dimension is not None:
                    self._record_quota(
                        trace=trace,
                        runtime=runtime,
                        dimension=dimension,
                        operation="release",
                        code=release_result.code,
                    )
                rel_event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_RELEASE,
                    decision=DECISION_ALLOW if release_result.ok else DECISION_DENY,
                    reason_code=release_result.code,
                    resource_type="quota",
                    resource_id=release_result.entry.entry_id if release_result.entry is not None else job.job_id,
                    details={"cause": CANCELED},
                )
                event_ids.append(rel_event.event_id)
                if release_result.entry is not None:
                    release_entry_id = release_result.entry.entry_id
            event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_CANCEL_CONFIRM,
                decision=DECISION_ALLOW,
                reason_code=qres.code,
                resource_type="job",
                resource_id=job.job_id,
                details={"lease_owner": actor_id, "cancel_outcome": "canceled"},
            )
            event_ids.append(event.event_id)
            self._obs.record_metric(
                "ais_cloud_jobs_completed_total", 1.0, trace=trace, labels={"outcome": "canceled"}
            )
            self._obs.record_metric(
                "ais_cloud_queue_cancel_total", 1.0, trace=trace, labels={"outcome": "canceled"}
            )
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=qres.code,
                message=qres.message,
                event_ids=event_ids,
                job_id=job.job_id,
                job_status=job.status,
                reserve_entry_id=job.reserve_entry_id,
                release_entry_id=release_entry_id,
                queue_code=qres.code,
                cancel_outcome="canceled",
            )

    # ----------------------------------------------------------------------- #
    # 4) 冲正：仅 admin / owner + 必须带原因
    # ----------------------------------------------------------------------- #
    def reverse_settlement(
        self,
        principal: Principal,
        *,
        tenant_id: str,
        settle_entry_id: str,
        idempotency_key: str,
        reason: str,
        trace: TraceContext | None = None,
    ) -> ServiceCallResult:
        """对已结算分录冲正：``admin`` / ``owner`` + 非空原因；普通 editor / viewer 拒绝。"""
        operation = "reverse_settlement"
        with self._lock:
            trace, denied = self._begin(
                operation,
                principal=principal,
                tenant_id=tenant_id,
                trace=trace,
                action=AUDIT_QUOTA_REVERSE,
                resource_type="quota",
                resource_id=_safe_id(settle_entry_id, "invalid-entry"),
            )
            if denied is not None:
                return denied
            assert trace is not None
            event_ids: list[str] = []
            role_value = getattr(getattr(principal, "role", None), "value", "") or "unknown"
            actor_id = _safe_id(getattr(principal, "principal_id", ""), "unknown-actor")

            # 冲正授权：角色 ∈ {owner, admin} 且同时通过 audit:read + billing:read
            decisions = [authorize(principal, perm, tenant_id) for perm in REVERSAL_PERMISSIONS]
            first_denied = next((d for d in decisions if not d.allowed), None)
            role_ok = isinstance(principal, Principal) and principal.role in REVERSAL_ROLES
            if first_denied is not None or not role_ok:
                reason_code = first_denied.code if first_denied is not None else "ROLE_DENIED"
                is_cross = reason_code == AUTH_CROSS_TENANT_DENIED
                self._record_auth(
                    trace=trace, action=AUDIT_QUOTA_REVERSE, decision=False, role=role_value
                )
                event = self._obs.audit(
                    trace,
                    actor_id=_safe_id(getattr(principal, "principal_id", ""), "unknown-actor"),
                    action=AUDIT_QUOTA_REVERSE,
                    decision=DECISION_DENY,
                    reason_code=reason_code,
                    resource_type="auth",
                    resource_id=_safe_id(tenant_id, actor_id),
                    details={"resource_tenant_id": _safe_id(tenant_id, "invalid-tenant")},
                )
                event_ids.append(event.event_id)
                code = SERVICE_CROSS_TENANT_DENIED if is_cross else SERVICE_PERMISSION_DENIED
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=reason_code,
                    message=(
                        "禁止跨租户冲正" if is_cross else "冲正仅限 admin / owner（需 audit:read + billing:read）"
                    ),
                    event_ids=event_ids,
                )
            self._record_auth(trace=trace, action=AUDIT_QUOTA_REVERSE, decision=True, role=role_value)

            if not isinstance(reason, str) or not reason.strip():
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_REVERSE,
                    decision=DECISION_DENY,
                    reason_code=SERVICE_REASON_REQUIRED,
                    resource_type="quota",
                    resource_id=_safe_id(settle_entry_id, "invalid-entry"),
                )
                event_ids.append(event.event_id)
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_REASON_REQUIRED)
                return self._result(
                    ok=False,
                    code=SERVICE_REASON_REQUIRED,
                    operation=operation,
                    trace=trace,
                    reason_code=SERVICE_REASON_REQUIRED,
                    message="冲正必须提供非空 reason（强制审计原因）",
                    event_ids=event_ids,
                )

            runtime = self._tenants.get(tenant_id)
            if runtime is None:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_REVERSE,
                    decision=DECISION_DENY,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    resource_type="quota",
                    resource_id=_safe_id(settle_entry_id, "invalid-entry"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=SERVICE_REASON_TENANT_NOT_REGISTERED,
                    message=f"租户 {tenant_id!r} 未注册（fail-closed）",
                    event_ids=[event.event_id],
                )
            ledger = runtime.ledger
            try:
                res = ledger.reverse(settle_entry_id, idempotency_key, reason=reason)
            except CloudContractError as exc:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_REVERSE,
                    decision=DECISION_DENY,
                    reason_code=exc.code,
                    resource_type="quota",
                    resource_id=_safe_id(settle_entry_id, "invalid-entry"),
                )
                self._record_service(trace=trace, operation=operation, outcome=SERVICE_INVALID_ARGUMENT)
                return self._result(
                    ok=False,
                    code=SERVICE_INVALID_ARGUMENT,
                    operation=operation,
                    trace=trace,
                    reason_code=exc.code,
                    message=exc.message,
                    event_ids=[event.event_id],
                )
            dimension = res.dimension or _reserved_dimension(ledger, settle_entry_id)
            if dimension is None:
                # 找不到分录时取任意合法维度仅用于不记指标分支；res.ok=False 时不强记 quota 指标
                dimension = None
            if dimension is not None:
                self._record_quota(
                    trace=trace, runtime=runtime, dimension=dimension, operation="reverse", code=res.code
                )
            if not res.ok:
                event = self._obs.audit(
                    trace,
                    actor_id=actor_id,
                    action=AUDIT_QUOTA_REVERSE,
                    decision=DECISION_DENY,
                    reason_code=res.code,
                    resource_type="quota",
                    resource_id=_safe_id(settle_entry_id, "invalid-entry"),
                )
                event_ids.append(event.event_id)
                code = _map_ledger_failure_code(res.code)
                self._record_service(trace=trace, operation=operation, outcome=code)
                return self._result(
                    ok=False,
                    code=code,
                    operation=operation,
                    trace=trace,
                    reason_code=res.code,
                    message=res.message,
                    event_ids=event_ids,
                    ledger_code=res.code,
                )

            assert res.entry is not None
            reverse_entry_id = res.entry.entry_id
            event = self._obs.audit(
                trace,
                actor_id=actor_id,
                action=AUDIT_QUOTA_REVERSE,
                decision=DECISION_ALLOW,
                reason_code=res.code,
                resource_type="quota",
                resource_id=reverse_entry_id,
                details={"target_settle_entry_id": _safe_id(settle_entry_id, "invalid-entry")},
            )
            event_ids.append(event.event_id)
            self._record_invariants_metric(trace=trace, runtime=runtime)
            self._record_service(trace=trace, operation=operation, outcome=SERVICE_OK)
            return self._result(
                ok=True,
                code=SERVICE_OK,
                operation=operation,
                trace=trace,
                reason_code=res.code,
                message=res.message,
                event_ids=event_ids,
                replayed=res.replayed,
                reverse_entry_id=reverse_entry_id,
                ledger_code=res.code,
            )


def _reserved_dimension(ledger: QuotaLedger, entry_id: str | None) -> str | None:
    """按分录 id 查维度（predefined 只读查询，任何异常返回 None）。"""
    if entry_id is None:
        return None
    try:
        entry = ledger.entry_by_id(entry_id)
    except CloudContractError:
        return None
    if entry is None:
        return None
    return entry.dimension


__all__ = [
    "AUDIT_CANCEL",
    "AUDIT_CANCEL_CONFIRM",
    "AUDIT_COMPLETE",
    "AUDIT_FAIL",
    "AUDIT_LEASE",
    "AUDIT_QUOTA_RELEASE",
    "AUDIT_QUOTA_RESERVE",
    "AUDIT_QUOTA_REVERSE",
    "AUDIT_QUOTA_SETTLE",
    "AUDIT_START",
    "AUDIT_SUBMIT",
    "CANCEL_OUTCOMES",
    "CloudServiceContract",
    "REVERSAL_PERMISSIONS",
    "REVERSAL_ROLES",
    "SERVICE_ALREADY_REVERSED",
    "SERVICE_CALL_OPERATIONS",
    "SERVICE_CODES",
    "SERVICE_CROSS_TENANT_DENIED",
    "SERVICE_HTTP_STATUS",
    "SERVICE_IDEMPOTENCY_CONFLICT",
    "SERVICE_INVALID_ARGUMENT",
    "SERVICE_LEDGER_REJECTED",
    "SERVICE_NOT_FOUND",
    "SERVICE_OK",
    "SERVICE_PERMISSION_DENIED",
    "SERVICE_QUOTA_EXCEEDED",
    "SERVICE_REASON_MISSING_RESERVATION",
    "SERVICE_REASON_REQUIRED",
    "SERVICE_REASON_TENANT_NOT_REGISTERED",
    "SERVICE_REASON_TRACE_TENANT_MISMATCH",
    "SERVICE_STATE_CONFLICT",
    "ServiceCallResult",
]
