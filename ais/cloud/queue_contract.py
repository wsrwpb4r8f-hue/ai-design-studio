"""Phase 5 第二棒：任务队列深化契约（重试退避 / DLQ / 幂等键过期 / 取消语义）。

⚠️ 性质声明（与 ``ais/cloud`` 第一棒一致）
--------------------------------------------
* 本模块是**纯本地契约参考实现**：纯 stdlib（``dataclasses`` / ``threading`` /
  ``uuid`` / ``json`` / ``hashlib``）+ 可注入时钟，**零 Redis / SQS / Postgres 依赖、
  零网络、零外部服务、零真实密钥**；状态全部在内存中，可在单进程内确定性测试。
* 不修改 ``ais/cloud/models.py`` 第一棒的 ``CloudJob`` 七态状态机与
  ``ALLOWED_JOB_TRANSITIONS``；本模块的 ``QueueJob`` 是队列层参考状态（状态名与
  ``CloudJobStatus`` 七态一致），额外承载退避调度（``next_attempt_at``）、租约到期
  （``lease_expires_at``）与合作式取消标记（``cancel_requested``）。队列层的
  「可重试失败回队」由退避时间控制，持久化终态仍以 ``CloudJob`` 为唯一真相。

核心构件
--------
* ``QueuePolicy`` —— 重试上限 / 指数退避 + 抖动 / 租约 TTL / 幂等键 TTL / DLQ
  保留天数 / 不可重试错误码集合。
* ``compute_retry_delay_s(attempt, policy, rng_sample=None)`` —— 确定性可测的指数
  退避 + 抖动：``raw = base_delay_s * backoff_factor ** (attempt - 1)``，先封顶
  ``max_delay_s``，再按 ``jitter_ratio`` 抖动（``rng_sample`` ∈ [0, 1]；None 取
  中点 0.5 ⇒ 不加不减；最终仍不超过 ``max_delay_s``）。
* ``is_retryable_error(error_code, policy)`` —— 区分可重试错误（如 ``EXEC_TIMEOUT``、
  ``WORKER_CRASHED``）与不可重试错误码（默认含 ``VALIDATION_ERROR`` /
  ``QUOTA_EXCEEDED`` / ``SPEC_INVALID`` 等，直接进 DLQ）。
* ``IdempotencyStore`` —— 幂等键 TTL：未过期同键同参重放返回原结果；同键异参
  409 ``IDEMPOTENCY_CONFLICT``；过期后允许重新入队（新 generation）并保留全部历史。
* ``DeadLetterEntry`` / ``DlqAuditRecord`` —— 死信记录：超 ``max_attempts`` 或
  不可重试错误自动进 DLQ；``dlq_inspect`` / ``dlq_requeue``（重置租约、保留来源
  原因与审计字段、新 job + 新幂等键）/ ``dlq_discard``（强制带原因）。
* ``CancelTransition`` —— 取消转换审计：``queued`` 立即 ``canceled`` 并释放预占；
  ``leased`` / ``running`` 先置 ``cancel_requested=True``，worker 合作式
  ``confirm_cancel`` 后进 ``canceled`` 并释放预占；终态不可逆取消，返显式冲突
  ``CANCEL_CONFLICT``（HTTP 409）。
* ``QueueContract`` —— 内存参考队列（线程安全 ``threading.RLock``），可选注入
  ``QuotaLedger``：取消 / 终态失败时自动调用 ``release()`` 释放对应预占。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable

from ais.cloud.ledger import (
    LedgerResult,
    QuotaLedger,
    _check_reason,
    _check_timestamp,
    _require_finite_signed,
)
from ais.cloud.metering import (
    QUOTA_IDEMPOTENCY_CONFLICT,
    QUOTA_IDEMPOTENCY_REPLAY,
)
from ais.cloud.models import (
    CODE_PATTERN,
    JOB_STATUSES,
    CrossTenantAccessError,
    InvariantViolation,
    _require_id,
    _require_idempotency_key,
)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
QUEUE_STATUSES: tuple[str, ...] = tuple(JOB_STATUSES)
TERMINAL_QUEUE_STATUSES: frozenset[str] = frozenset({"succeeded", "failed", "canceled", "timed_out"})

#: 默认不可重试错误码（其余错误码默认按可重试处理，最多重试到 max_attempts 后进 DLQ）。
DEFAULT_NON_RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "VALIDATION_ERROR",
        "QUOTA_EXCEEDED",
        "SPEC_INVALID",
        "SCHEMA_INVALID",
        "INVALID_REQUEST",
        "UNAUTHORIZED",
        "FORBIDDEN",
        "CROSS_TENANT_DENIED",
        "POISON_MESSAGE",
        "CANCELED",
    }
)

#: DLQ 来源原因与状态。
DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED = "MAX_ATTEMPTS_EXCEEDED"
DLQ_SOURCE_NON_RETRYABLE = "NON_RETRYABLE_ERROR"
DLQ_SOURCE_REASONS: tuple[str, ...] = (
    DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED,
    DLQ_SOURCE_NON_RETRYABLE,
)
DLQ_STATUSES: tuple[str, ...] = ("pending", "requeued", "discarded")

#: 取消转换结果。
CANCEL_OUTCOME_CANCELED = "canceled"
CANCEL_OUTCOME_REQUESTED = "cancel_requested"
CANCEL_OUTCOME_CONFLICT = "conflict"
CANCEL_OUTCOMES: tuple[str, ...] = (
    CANCEL_OUTCOME_CANCELED,
    CANCEL_OUTCOME_REQUESTED,
    CANCEL_OUTCOME_CONFLICT,
)

#: 幂等存储结果码（重放 / 冲突沿用第一棒 metering 的稳定码）。
IDEMPOTENCY_NEW = "IDEMPOTENCY_NEW"
IDEMPOTENCY_EXPIRED_REENQUEUED = "IDEMPOTENCY_EXPIRED_REENQUEUED"
IDEMPOTENCY_REPLAY = QUOTA_IDEMPOTENCY_REPLAY
IDEMPOTENCY_CONFLICT = QUOTA_IDEMPOTENCY_CONFLICT

#: 队列操作结果码。
SUBMITTED = "SUBMITTED"
SUBMITTED_AFTER_EXPIRY = "SUBMITTED_AFTER_EXPIRY"
JOB_ALREADY_EXISTS = "JOB_ALREADY_EXISTS"
JOB_NOT_FOUND = "JOB_NOT_FOUND"
INVALID_QUEUE_STATE = "INVALID_QUEUE_STATE"
NOT_YET_DUE = "NOT_YET_DUE"
MAX_ATTEMPTS_EXCEEDED = "MAX_ATTEMPTS_EXCEEDED"
LEASE_OWNER_MISMATCH = "LEASE_OWNER_MISMATCH"
LEASE_EXPIRED = "LEASE_EXPIRED"
LEASED = "LEASED"
STARTED = "STARTED"
COMPLETED = "COMPLETED"
RETRY_SCHEDULED = "RETRY_SCHEDULED"
DEAD_LETTERED = "DEAD_LETTERED"
TIMED_OUT = "TIMED_OUT"
CANCELED = "CANCELED"
CANCEL_REQUESTED = "CANCEL_REQUESTED"
CANCEL_REQUESTED_CONFLICT = "CANCEL_REQUESTED_CONFLICT"
CANCEL_NOT_REQUESTED = "CANCEL_NOT_REQUESTED"
CANCEL_CONFLICT = "CANCEL_CONFLICT"
DLQ_NOT_FOUND = "DLQ_NOT_FOUND"
DLQ_ALREADY_RESOLVED = "DLQ_ALREADY_RESOLVED"
DLQ_REQUEUED = "DLQ_REQUEUED"
DLQ_DISCARDED = "DLQ_DISCARDED"

QUEUE_RESULT_HTTP: dict[str, int] = {
    SUBMITTED: 201,
    SUBMITTED_AFTER_EXPIRY: 201,
    IDEMPOTENCY_REPLAY: 200,
    IDEMPOTENCY_CONFLICT: 409,
    JOB_ALREADY_EXISTS: 409,
    JOB_NOT_FOUND: 404,
    INVALID_QUEUE_STATE: 409,
    NOT_YET_DUE: 409,
    MAX_ATTEMPTS_EXCEEDED: 409,
    LEASE_OWNER_MISMATCH: 409,
    LEASE_EXPIRED: 409,
    LEASED: 200,
    STARTED: 200,
    COMPLETED: 200,
    RETRY_SCHEDULED: 200,
    DEAD_LETTERED: 200,
    TIMED_OUT: 200,
    CANCELED: 200,
    CANCEL_REQUESTED: 202,
    CANCEL_REQUESTED_CONFLICT: 409,
    CANCEL_NOT_REQUESTED: 409,
    CANCEL_CONFLICT: 409,
    DLQ_NOT_FOUND: 404,
    DLQ_ALREADY_RESOLVED: 409,
    DLQ_REQUEUED: 200,
    DLQ_DISCARDED: 200,
}
QUEUE_RESULT_CODES: tuple[str, ...] = tuple(QUEUE_RESULT_HTTP.keys())

_CODE_RE = re.compile(CODE_PATTERN)
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")


# --------------------------------------------------------------------------- #
# 校验辅助
# --------------------------------------------------------------------------- #
def _require_code(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _CODE_RE.match(value):
        raise InvariantViolation(
            "INVALID_ERROR_CODE", f"{field_name} 必须匹配 {CODE_PATTERN}，收到 {value!r}"
        )
    return value


def _require_int(value: Any, field_name: str, *, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise InvariantViolation(
            "INVALID_INTEGER", f"{field_name} 必须是 ≥{minimum} 的整数，收到 {value!r}"
        )
    return value


def _require_plain_text(value: Any, field_name: str, *, max_length: int = 512, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 必须是字符串，收到 {type(value).__name__}")
    if len(value) > max_length:
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 长度 {len(value)} 超过上限 {max_length}")
    if "\x00" in value:
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 不得含 NUL 字符")
    if not allow_empty and not value.strip():
        raise InvariantViolation("REASON_REQUIRED", f"{field_name} 必填")
    return value


def _require_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise InvariantViolation("INVALID_BOOLEAN", f"{field_name} 必须是 bool，收到 {value!r}")
    return value


def _iso_utc(ts: float) -> str:
    if not math.isfinite(ts) or ts < 0:
        raise InvariantViolation("INVALID_TIMESTAMP", f"时间戳必须是非负有限秒数，收到 {ts!r}")
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _utc_now_epoch() -> float:
    return time.time()


# --------------------------------------------------------------------------- #
# QueuePolicy 与重试退避
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QueuePolicy:
    """队列策略（纯数据 + 强不变量）。"""

    max_attempts: int = 3
    base_delay_s: float = 1.0
    backoff_factor: float = 2.0
    max_delay_s: float = 300.0
    jitter_ratio: float = 0.2
    lease_ttl_s: float = 300.0
    idempotency_ttl_s: float = 3600.0
    dlq_retention_days: int = 14
    non_retryable_errors: frozenset[str] = field(
        default_factory=lambda: frozenset(DEFAULT_NON_RETRYABLE_ERROR_CODES)
    )

    def __post_init__(self) -> None:
        _require_int(self.max_attempts, "max_attempts", minimum=1)
        base = _require_finite_signed(self.base_delay_s, "base_delay_s")
        if base < 0:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "base_delay_s 不得为负")
        factor = _require_finite_signed(self.backoff_factor, "backoff_factor")
        if factor < 1.0:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "backoff_factor 必须 ≥ 1.0")
        max_delay = _require_finite_signed(self.max_delay_s, "max_delay_s")
        if max_delay < 0 or max_delay < base:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "max_delay_s 必须 ≥ base_delay_s 且 ≥ 0")
        jitter = _require_finite_signed(self.jitter_ratio, "jitter_ratio")
        if jitter < 0 or jitter > 1:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "jitter_ratio 必须在 [0, 1] 内")
        lease = _require_finite_signed(self.lease_ttl_s, "lease_ttl_s")
        if lease <= 0:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "lease_ttl_s 必须 > 0")
        idem_ttl = _require_finite_signed(self.idempotency_ttl_s, "idempotency_ttl_s")
        if idem_ttl <= 0:
            raise InvariantViolation("INVALID_QUEUE_POLICY", "idempotency_ttl_s 必须 > 0")
        _require_int(self.dlq_retention_days, "dlq_retention_days", minimum=1)
        if isinstance(self.non_retryable_errors, (str, bytes)) or not hasattr(self.non_retryable_errors, "__iter__"):
            raise InvariantViolation(
                "INVALID_QUEUE_POLICY", "non_retryable_errors 必须是错误码字符串集合"
            )
        codes = frozenset(_require_code(code, "non_retryable_errors[]") for code in self.non_retryable_errors)
        object.__setattr__(self, "base_delay_s", base)
        object.__setattr__(self, "backoff_factor", factor)
        object.__setattr__(self, "max_delay_s", max_delay)
        object.__setattr__(self, "jitter_ratio", jitter)
        object.__setattr__(self, "lease_ttl_s", lease)
        object.__setattr__(self, "idempotency_ttl_s", idem_ttl)
        object.__setattr__(self, "non_retryable_errors", codes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_attempts": self.max_attempts,
            "base_delay_s": self.base_delay_s,
            "backoff_factor": self.backoff_factor,
            "max_delay_s": self.max_delay_s,
            "jitter_ratio": self.jitter_ratio,
            "lease_ttl_s": self.lease_ttl_s,
            "idempotency_ttl_s": self.idempotency_ttl_s,
            "dlq_retention_days": self.dlq_retention_days,
            "non_retryable_errors": sorted(self.non_retryable_errors),
        }


DEFAULT_QUEUE_POLICY = QueuePolicy()


def compute_retry_delay_s(
    attempt: int, policy: QueuePolicy | None = None, rng_sample: float | None = None
) -> float:
    """计算第 ``attempt`` 次失败后的重试等待秒数（指数退避 + 抖动，确定性可测）。

    * ``attempt``：第几次尝试失败（1 基：第一次失败后 ``attempt=1`` 得基础延迟）。
    * ``rng_sample``：来自调用方 RNG 的 ``[0, 1]`` 采样；``None`` 取中点 0.5
      （抖动系数恰为 1.0，结果等于封顶后的指数退避值）。
    * 先封顶 ``max_delay_s``，再抖动到 ``[capped*(1-j), capped*(1+j)]``，最终仍
      不超过 ``max_delay_s``、不低于 0。
    """
    if policy is None:
        policy = DEFAULT_QUEUE_POLICY
    if not isinstance(policy, QueuePolicy):
        raise InvariantViolation("INVALID_QUEUE_POLICY", f"policy 必须是 QueuePolicy，收到 {type(policy).__name__}")
    _require_int(attempt, "attempt", minimum=1)
    sample = 0.5
    if rng_sample is not None:
        sample = _require_finite_signed(rng_sample, "rng_sample")
        if sample < 0 or sample > 1:
            raise InvariantViolation("INVALID_RNG_SAMPLE", f"rng_sample 必须在 [0, 1] 内，收到 {rng_sample!r}")
    base = policy.base_delay_s
    if base <= 0 or policy.max_delay_s <= 0:
        return 0.0
    try:
        raw = base * (policy.backoff_factor ** (attempt - 1))
    except OverflowError:
        raw = policy.max_delay_s
    if not math.isfinite(raw):
        raw = policy.max_delay_s
    capped = min(raw, policy.max_delay_s)
    multiplier = 1.0 - policy.jitter_ratio + 2.0 * policy.jitter_ratio * sample
    delay = capped * multiplier
    if delay > policy.max_delay_s:
        delay = policy.max_delay_s
    if delay < 0:
        delay = 0.0
    return float(delay)


def is_retryable_error(error_code: str, policy: QueuePolicy | None = None) -> bool:
    """错误码是否可重试：在 ``policy.non_retryable_errors`` 内的不可重试，其余可重试。"""
    code = _require_code(error_code, "error_code")
    if policy is None:
        policy = DEFAULT_QUEUE_POLICY
    if not isinstance(policy, QueuePolicy):
        raise InvariantViolation("INVALID_QUEUE_POLICY", f"policy 必须是 QueuePolicy，收到 {type(policy).__name__}")
    return code not in policy.non_retryable_errors


# --------------------------------------------------------------------------- #
# 幂等键 TTL 存储 IdempotencyStore
# --------------------------------------------------------------------------- #
def fingerprint_params(params: Any) -> str:
    """把请求参数规范化成 SHA-256 指纹（同键异参判定的依据）。"""
    try:
        canonical = json.dumps(
            params,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise InvariantViolation("INVALID_IDEMPOTENCY_PARAMS", f"幂等参数必须可 JSON 序列化：{exc}") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IdempotencyRecord:
    """幂等键的一代记录（TTL 过期后重新入队会产生新 generation，旧记录保留在历史里）。"""

    tenant_id: str
    idempotency_key: str
    fingerprint: str
    job_id: str
    created_at: float
    expires_at: float
    generation: int

    def __post_init__(self) -> None:
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_idempotency_key(self.idempotency_key)
        if not isinstance(self.fingerprint, str) or not _FINGERPRINT_RE.match(self.fingerprint):
            raise InvariantViolation(
                "INVALID_FINGERPRINT", f"fingerprint 必须是 64 位小写十六进制，收到 {self.fingerprint!r}"
            )
        _require_id(self.job_id, "job_id")
        created = _require_finite_signed(self.created_at, "created_at")
        expires = _require_finite_signed(self.expires_at, "expires_at")
        if created < 0 or expires < created:
            raise InvariantViolation(
                "INVALID_IDEMPOTENCY_TTL", "created_at 必须 ≥0 且 expires_at 必须 ≥ created_at"
            )
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "expires_at", expires)
        _require_int(self.generation, "generation", minimum=1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
            "fingerprint": self.fingerprint,
            "job_id": self.job_id,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "generation": self.generation,
        }


@dataclass(frozen=True)
class IdempotencyDecision:
    """``IdempotencyStore.resolve`` 的决策结果。"""

    kind: str  # "new" | "replay" | "conflict"
    code: str
    http_status: int
    tenant_id: str
    idempotency_key: str
    fingerprint: str
    record: IdempotencyRecord | None
    expired_record: IdempotencyRecord | None = None
    message: str = ""

    def __post_init__(self) -> None:
        if self.kind not in ("new", "replay", "conflict"):
            raise InvariantViolation("INVALID_IDEMPOTENCY_DECISION", f"未知 kind {self.kind!r}")
        if self.code not in (IDEMPOTENCY_NEW, IDEMPOTENCY_EXPIRED_REENQUEUED, IDEMPOTENCY_REPLAY, IDEMPOTENCY_CONFLICT):
            raise InvariantViolation("INVALID_IDEMPOTENCY_DECISION", f"未知 code {self.code!r}")
        expected_http = 409 if self.code == IDEMPOTENCY_CONFLICT else 200
        if self.http_status != expected_http:
            raise InvariantViolation("INVALID_IDEMPOTENCY_DECISION", "http_status 与 code 不一致")
        if self.record is not None and not isinstance(self.record, IdempotencyRecord):
            raise InvariantViolation("INVALID_IDEMPOTENCY_DECISION", "record 必须是 IdempotencyRecord 或 None")
        if self.expired_record is not None and not isinstance(self.expired_record, IdempotencyRecord):
            raise InvariantViolation("INVALID_IDEMPOTENCY_DECISION", "expired_record 必须是 IdempotencyRecord 或 None")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "code": self.code,
            "http_status": self.http_status,
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
            "fingerprint": self.fingerprint,
            "record": self.record.to_dict() if self.record else None,
            "expired_record": self.expired_record.to_dict() if self.expired_record else None,
            "message": self.message,
        }


class IdempotencyStore:
    """幂等键 TTL 存储（可注入时钟 ``clock()`` 返回 epoch 秒；测试零 sleep）。"""

    def __init__(self, ttl_s: float, *, clock: Callable[[], float] | None = None) -> None:
        ttl = _require_finite_signed(ttl_s, "ttl_s")
        if ttl <= 0:
            raise InvariantViolation("INVALID_IDEMPOTENCY_TTL", "ttl_s 必须 > 0")
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 epoch 秒数）")
        self._ttl_s = ttl
        self._clock: Callable[[], float] = clock if clock is not None else _utc_now_epoch
        self._lock = threading.RLock()
        self._history: dict[tuple[str, str], list[IdempotencyRecord]] = {}

    @property
    def ttl_s(self) -> float:
        return self._ttl_s

    def now(self) -> float:
        value = _require_finite_signed(self._clock(), "clock()")
        if value < 0:
            raise InvariantViolation("INVALID_CLOCK", "clock() 不得返回负时间")
        return value

    def is_expired(self, record: IdempotencyRecord, now: float | None = None) -> bool:
        if not isinstance(record, IdempotencyRecord):
            raise InvariantViolation("INVALID_IDEMPOTENCY_RECORD", "record 必须是 IdempotencyRecord")
        current = self.now() if now is None else _require_finite_signed(now, "now")
        return current >= record.expires_at

    def latest(self, tenant_id: str, idempotency_key: str) -> IdempotencyRecord | None:
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_idempotency_key(idempotency_key)
        with self._lock:
            chain = self._history.get((tenant_id, idempotency_key))
            return chain[-1] if chain else None

    def history(self, tenant_id: str, idempotency_key: str) -> tuple[IdempotencyRecord, ...]:
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_idempotency_key(idempotency_key)
        with self._lock:
            return tuple(self._history.get((tenant_id, idempotency_key), ()))

    def all_records(self) -> tuple[IdempotencyRecord, ...]:
        with self._lock:
            return tuple(rec for chain in self._history.values() for rec in chain)

    def resolve(
        self,
        tenant_id: str,
        idempotency_key: str,
        params: Any,
        new_job_id: str,
    ) -> IdempotencyDecision:
        """原子地检查并占用幂等键：新建 / 未过期重放 / 409 冲突 / 过期后重新入队。"""
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        key = _require_idempotency_key(idempotency_key)
        _require_id(new_job_id, "new_job_id")
        fp = fingerprint_params(params)
        with self._lock:
            now = self.now()
            store_key = (tenant_id, key)
            chain = self._history.setdefault(store_key, [])
            latest = chain[-1] if chain else None
            if latest is not None and now < latest.expires_at:
                if latest.fingerprint != fp:
                    return IdempotencyDecision(
                        kind="conflict",
                        code=IDEMPOTENCY_CONFLICT,
                        http_status=409,
                        tenant_id=tenant_id,
                        idempotency_key=key,
                        fingerprint=fp,
                        record=latest,
                        message=(
                            f"幂等键 {key!r} 在 TTL 内已被不同参数占用（原 job {latest.job_id}，"
                            f"第 {latest.generation} 代），拒绝 409 IDEMPOTENCY_CONFLICT"
                        ),
                    )
                return IdempotencyDecision(
                    kind="replay",
                    code=IDEMPOTENCY_REPLAY,
                    http_status=200,
                    tenant_id=tenant_id,
                    idempotency_key=key,
                    fingerprint=fp,
                    record=latest,
                    message=f"幂等重放：{key!r} 未过期，返回原结果（job {latest.job_id}）",
                )
            expired = latest if latest is not None and now >= latest.expires_at else None
            generation = (latest.generation + 1) if latest is not None else 1
            record = IdempotencyRecord(
                tenant_id=tenant_id,
                idempotency_key=key,
                fingerprint=fp,
                job_id=new_job_id,
                created_at=now,
                expires_at=now + self._ttl_s,
                generation=generation,
            )
            chain.append(record)
            code = IDEMPOTENCY_EXPIRED_REENQUEUED if expired is not None else IDEMPOTENCY_NEW
            message = (
                f"幂等键 {key!r} 已过期（原 job {expired.job_id}，第 {expired.generation} 代），"
                f"允许重新入队（第 {generation} 代，job {new_job_id}），历史保留"
                if expired is not None
                else f"新幂等键 {key!r}（第 {generation} 代，job {new_job_id}）"
            )
            return IdempotencyDecision(
                kind="new",
                code=code,
                http_status=200,
                tenant_id=tenant_id,
                idempotency_key=key,
                fingerprint=fp,
                record=record,
                expired_record=expired,
                message=message,
            )


# --------------------------------------------------------------------------- #
# DLQ 记录
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class DlqAuditRecord:
    """DLQ 审计轨迹的一条记录（入队 / 重放 / 丢弃）。"""

    at: str
    action: str  # "enqueued" | "requeued" | "discarded"
    actor: str
    reason: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        _check_timestamp(self.at, "at")
        if self.action not in ("enqueued", "requeued", "discarded"):
            raise InvariantViolation("INVALID_DLQ_AUDIT", f"未知 action {self.action!r}")
        _require_id(self.actor, "actor")
        _require_plain_text(self.reason, "reason", max_length=512)
        _require_plain_text(self.detail, "detail", max_length=1024)

    def to_dict(self) -> dict[str, Any]:
        return {
            "at": self.at,
            "action": self.action,
            "actor": self.actor,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class DeadLetterEntry:
    """死信队列条目（不可变；重放 / 丢弃通过返回新快照并保留审计轨迹）。"""

    dlq_id: str
    tenant_id: str
    job_id: str
    project_id: str
    error_code: str
    last_error_code: str
    source_reason: str
    attempts: int
    max_attempts: int
    last_error: str
    enqueued_at: str
    status: str = "pending"
    audit_trail: tuple[DlqAuditRecord, ...] = ()
    requeued_job_id: str | None = None
    discard_reason: str | None = None
    resolved_at: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.dlq_id, "dlq_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.job_id, "job_id")
        _require_id(self.project_id, "project_id")
        _require_code(self.error_code, "error_code")
        _require_code(self.last_error_code, "last_error_code")
        if self.source_reason not in DLQ_SOURCE_REASONS:
            raise InvariantViolation(
                "INVALID_DLQ_SOURCE", f"source_reason 必须是 {DLQ_SOURCE_REASONS} 之一，收到 {self.source_reason!r}"
            )
        _require_int(self.attempts, "attempts", minimum=1)
        _require_int(self.max_attempts, "max_attempts", minimum=1)
        if self.attempts > self.max_attempts:
            raise InvariantViolation(
                "INVALID_DLQ_ATTEMPTS", f"attempts={self.attempts} 超过 max_attempts={self.max_attempts}"
            )
        _require_plain_text(self.last_error, "last_error", max_length=2000)
        if self.enqueued_at is not None:
            _check_timestamp(self.enqueued_at, "enqueued_at")
        if self.status not in DLQ_STATUSES:
            raise InvariantViolation("INVALID_DLQ_STATUS", f"status 必须是 {DLQ_STATUSES} 之一，收到 {self.status!r}")
        trail = tuple(self.audit_trail)
        if not trail:
            raise InvariantViolation("AUDIT_TRAIL_REQUIRED", "死信条目必须至少有一条审计记录")
        for rec in trail:
            if not isinstance(rec, DlqAuditRecord):
                raise InvariantViolation("INVALID_DLQ_AUDIT", "audit_trail 只能包含 DlqAuditRecord")
        if trail[0].action != "enqueued":
            raise InvariantViolation("INVALID_DLQ_AUDIT", "audit_trail 第一条必须是 enqueued")
        expected_last = {"pending": "enqueued", "requeued": "requeued", "discarded": "discarded"}[self.status]
        if trail[-1].action != expected_last:
            raise InvariantViolation("INVALID_DLQ_AUDIT", f"status={self.status} 的最后一条审计必须是 {expected_last}")
        if self.status == "requeued":
            if self.requeued_job_id is None or self.resolved_at is None or self.discard_reason is not None:
                raise InvariantViolation("INVALID_DLQ_STATE", "status=requeued 必须带 requeued_job_id / resolved_at，且不得带 discard_reason")
        elif self.status == "discarded":
            if not self.discard_reason or not self.discard_reason.strip() or self.resolved_at is None or self.requeued_job_id is not None:
                raise InvariantViolation("INVALID_DLQ_STATE", "status=discarded 必须带非空 discard_reason / resolved_at，且不得带 requeued_job_id")
        else:  # pending
            if self.requeued_job_id is not None or self.discard_reason is not None or self.resolved_at is not None:
                raise InvariantViolation("INVALID_DLQ_STATE", "status=pending 不得带 requeued_job_id / discard_reason / resolved_at")
        if self.requeued_job_id is not None:
            _require_id(self.requeued_job_id, "requeued_job_id")
        if self.discard_reason is not None:
            _require_plain_text(self.discard_reason, "discard_reason", max_length=512, allow_empty=False)
        if self.resolved_at is not None:
            _check_timestamp(self.resolved_at, "resolved_at")
        object.__setattr__(self, "audit_trail", trail)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "dlq_id": self.dlq_id,
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "project_id": self.project_id,
            "error_code": self.error_code,
            "last_error_code": self.last_error_code,
            "source_reason": self.source_reason,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "last_error": self.last_error,
            "enqueued_at": self.enqueued_at,
            "status": self.status,
            "audit_trail": [rec.to_dict() for rec in self.audit_trail],
        }
        if self.requeued_job_id is not None:
            out["requeued_job_id"] = self.requeued_job_id
        if self.discard_reason is not None:
            out["discard_reason"] = self.discard_reason
        if self.resolved_at is not None:
            out["resolved_at"] = self.resolved_at
        return out


# --------------------------------------------------------------------------- #
# 取消转换审计 CancelTransition
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class CancelTransition:
    """一次取消请求 / 确认 / 冲突的审计记录。"""

    transition_id: str
    tenant_id: str
    job_id: str
    from_status: str
    to_status: str
    outcome: str
    cancel_requested: bool
    actor: str
    reason: str
    occurred_at: str
    release_triggered: bool
    release_entry_id: str | None = None
    conflict_code: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.transition_id, "transition_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.job_id, "job_id")
        if self.from_status not in QUEUE_STATUSES:
            raise InvariantViolation("INVALID_JOB_STATUS", f"未知 from_status {self.from_status!r}")
        if self.to_status not in QUEUE_STATUSES:
            raise InvariantViolation("INVALID_JOB_STATUS", f"未知 to_status {self.to_status!r}")
        if self.outcome not in CANCEL_OUTCOMES:
            raise InvariantViolation("INVALID_CANCEL_OUTCOME", f"outcome 必须是 {CANCEL_OUTCOMES} 之一")
        _require_bool(self.cancel_requested, "cancel_requested")
        _require_id(self.actor, "actor")
        _require_plain_text(self.reason, "reason", max_length=512)
        _check_timestamp(self.occurred_at, "occurred_at")
        _require_bool(self.release_triggered, "release_triggered")
        if self.release_entry_id is not None:
            _require_id(self.release_entry_id, "release_entry_id")
        if self.outcome == CANCEL_OUTCOME_CANCELED:
            if self.to_status != "canceled" or self.conflict_code is not None:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", "outcome=canceled 必须 to_status=canceled 且无 conflict_code")
        elif self.outcome == CANCEL_OUTCOME_REQUESTED:
            if self.from_status not in ("leased", "running") or self.to_status != self.from_status:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", "outcome=cancel_requested 只适用于 leased/running 且状态不变")
            if not self.cancel_requested or self.release_triggered or self.release_entry_id is not None or self.conflict_code is not None:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", "outcome=cancel_requested 必须 cancel_requested=True 且未释放预占、无冲突码")
        else:  # conflict
            if self.from_status not in TERMINAL_QUEUE_STATUSES or self.to_status != self.from_status:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", "outcome=conflict 只适用于终态且状态不变")
            if self.cancel_requested or self.release_triggered or self.release_entry_id is not None:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", "outcome=conflict 不得触发取消或释放")
            if self.conflict_code != CANCEL_CONFLICT:
                raise InvariantViolation("INVALID_CANCEL_TRANSITION", f"conflict_code 必须是 {CANCEL_CONFLICT}")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "transition_id": self.transition_id,
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "outcome": self.outcome,
            "cancel_requested": self.cancel_requested,
            "actor": self.actor,
            "reason": self.reason,
            "occurred_at": self.occurred_at,
            "release_triggered": self.release_triggered,
        }
        if self.release_entry_id is not None:
            out["release_entry_id"] = self.release_entry_id
        if self.conflict_code is not None:
            out["conflict_code"] = self.conflict_code
        return out


# --------------------------------------------------------------------------- #
# 队列任务与结果
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QueueJob:
    """队列层任务参考状态（状态名与 ``CloudJobStatus`` 七态一致）。"""

    job_id: str
    tenant_id: str
    project_id: str
    submitted_by: str
    idempotency_key: str
    status: str = "queued"
    attempts: int = 0
    max_attempts: int = 3
    lease_owner: str | None = None
    lease_expires_at: float | None = None
    error_code: str | None = None
    last_error_code: str | None = None
    last_error: str = ""
    cancel_requested: bool = False
    cancel_requested_by: str | None = None
    cancel_reason: str | None = None
    next_attempt_at: float | None = None
    reserve_entry_id: str | None = None
    requeued_from_dlq_id: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        _require_id(self.job_id, "job_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.project_id, "project_id")
        _require_id(self.submitted_by, "submitted_by")
        _require_idempotency_key(self.idempotency_key)
        if self.status not in QUEUE_STATUSES:
            raise InvariantViolation("INVALID_JOB_STATUS", f"status 必须是 {QUEUE_STATUSES} 之一，收到 {self.status!r}")
        _require_int(self.attempts, "attempts", minimum=0)
        _require_int(self.max_attempts, "max_attempts", minimum=1)
        if self.attempts > self.max_attempts:
            raise InvariantViolation(
                "MAX_ATTEMPTS_EXCEEDED", f"attempts={self.attempts} 超过 max_attempts={self.max_attempts}"
            )
        active = self.status in ("leased", "running")
        if active:
            if self.lease_owner is None or self.lease_expires_at is None:
                raise InvariantViolation("LEASE_OWNER_REQUIRED", f"status={self.status} 必须带 lease_owner 与 lease_expires_at")
        else:
            if self.lease_owner is not None or self.lease_expires_at is not None:
                raise InvariantViolation("INVALID_QUEUE_JOB", f"status={self.status} 不得带租约")
        if self.lease_owner is not None:
            _require_id(self.lease_owner, "lease_owner")
        if self.lease_expires_at is not None:
            val = _require_finite_signed(self.lease_expires_at, "lease_expires_at")
            if val < 0:
                raise InvariantViolation("INVALID_QUEUE_JOB", "lease_expires_at 不得为负")
            object.__setattr__(self, "lease_expires_at", val)
        if self.status in ("failed", "timed_out"):
            if self.error_code is None:
                raise InvariantViolation("ERROR_CODE_REQUIRED", f"status={self.status} 必须带 error_code")
        else:
            if self.error_code is not None:
                raise InvariantViolation("INVALID_QUEUE_JOB", f"status={self.status} 不得带 error_code")
        if self.error_code is not None:
            _require_code(self.error_code, "error_code")
        if self.last_error_code is not None:
            _require_code(self.last_error_code, "last_error_code")
        _require_plain_text(self.last_error, "last_error", max_length=2000)
        _require_bool(self.cancel_requested, "cancel_requested")
        if self.cancel_requested and self.cancel_requested_by is None:
            raise InvariantViolation("CANCEL_ACTOR_REQUIRED", "cancel_requested=True 必须记录 cancel_requested_by")
        if self.cancel_requested_by is not None:
            _require_id(self.cancel_requested_by, "cancel_requested_by")
        if self.cancel_reason is not None:
            _require_plain_text(self.cancel_reason, "cancel_reason", max_length=512)
        if self.next_attempt_at is not None:
            val = _require_finite_signed(self.next_attempt_at, "next_attempt_at")
            if val < 0:
                raise InvariantViolation("INVALID_QUEUE_JOB", "next_attempt_at 不得为负")
            object.__setattr__(self, "next_attempt_at", val)
            if self.status != "queued":
                raise InvariantViolation("INVALID_QUEUE_JOB", "next_attempt_at 只对 queued 有意义")
        if self.reserve_entry_id is not None:
            _require_id(self.reserve_entry_id, "reserve_entry_id")
        if self.requeued_from_dlq_id is not None:
            _require_id(self.requeued_from_dlq_id, "requeued_from_dlq_id")
        created = _require_finite_signed(self.created_at, "created_at")
        updated = _require_finite_signed(self.updated_at, "updated_at")
        if created < 0 or updated < 0 or updated < created:
            raise InvariantViolation("INVALID_QUEUE_JOB", "created_at / updated_at 必须非负且 updated_at ≥ created_at")
        object.__setattr__(self, "created_at", created)
        object.__setattr__(self, "updated_at", updated)

    @property
    def is_terminal(self) -> bool:
        return self.status in TERMINAL_QUEUE_STATUSES

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "submitted_by": self.submitted_by,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "last_error": self.last_error,
            "cancel_requested": self.cancel_requested,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        for name in (
            "lease_owner",
            "lease_expires_at",
            "error_code",
            "last_error_code",
            "cancel_requested_by",
            "cancel_reason",
            "next_attempt_at",
            "reserve_entry_id",
            "requeued_from_dlq_id",
        ):
            val = getattr(self, name)
            if val is not None:
                out[name] = val
        return out


@dataclass(frozen=True)
class QueueResult:
    """队列操作统一结果。"""

    ok: bool
    code: str
    http_status: int
    message: str
    job: QueueJob | None = None
    replayed: bool = False
    dead_letter: DeadLetterEntry | None = None
    retry_delay_s: float | None = None
    cancel_transition: CancelTransition | None = None
    release_result: LedgerResult | None = None
    superseded_record: IdempotencyRecord | None = None
    idempotency_record: IdempotencyRecord | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise InvariantViolation("INVALID_QUEUE_RESULT", "ok 必须是 bool")
        if self.code not in QUEUE_RESULT_HTTP:
            raise InvariantViolation("INVALID_QUEUE_RESULT", f"未知结果码 {self.code!r}")
        if self.http_status != QUEUE_RESULT_HTTP[self.code]:
            raise InvariantViolation(
                "INVALID_QUEUE_RESULT",
                f"code={self.code} 必须配 http_status={QUEUE_RESULT_HTTP[self.code]}，收到 {self.http_status}",
            )
        if self.job is not None and not isinstance(self.job, QueueJob):
            raise InvariantViolation("INVALID_QUEUE_RESULT", "job 必须是 QueueJob 或 None")
        if self.dead_letter is not None and not isinstance(self.dead_letter, DeadLetterEntry):
            raise InvariantViolation("INVALID_QUEUE_RESULT", "dead_letter 必须是 DeadLetterEntry 或 None")
        if self.cancel_transition is not None and not isinstance(self.cancel_transition, CancelTransition):
            raise InvariantViolation("INVALID_QUEUE_RESULT", "cancel_transition 必须是 CancelTransition 或 None")
        if self.release_result is not None and not isinstance(self.release_result, LedgerResult):
            raise InvariantViolation("INVALID_QUEUE_RESULT", "release_result 必须是 LedgerResult 或 None")
        if self.retry_delay_s is not None:
            value = _require_finite_signed(self.retry_delay_s, "retry_delay_s")
            if value < 0:
                raise InvariantViolation("INVALID_QUEUE_RESULT", "retry_delay_s 不得为负")
            object.__setattr__(self, "retry_delay_s", value)
        _require_bool(self.replayed, "replayed")


# --------------------------------------------------------------------------- #
# 参考队列契约 QueueContract
# --------------------------------------------------------------------------- #
class QueueContract:
    """内存参考队列（线程安全；零外部依赖；可选注入 QuotaLedger 释放预占）。"""

    def __init__(
        self,
        policy: QueuePolicy | None = None,
        *,
        clock: Callable[[], float] | None = None,
        ledger: QuotaLedger | None = None,
    ) -> None:
        if policy is None:
            policy = DEFAULT_QUEUE_POLICY
        if not isinstance(policy, QueuePolicy):
            raise InvariantViolation("INVALID_QUEUE_POLICY", f"policy 必须是 QueuePolicy，收到 {type(policy).__name__}")
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 epoch 秒数）")
        if ledger is not None and not isinstance(ledger, QuotaLedger):
            raise InvariantViolation("INVALID_LEDGER", "ledger 必须是 QuotaLedger 或 None")
        self._policy = policy
        self._clock: Callable[[], float] = clock if clock is not None else _utc_now_epoch
        self._ledger = ledger
        self._idempotency = IdempotencyStore(policy.idempotency_ttl_s, clock=self._clock)
        self._lock = threading.RLock()
        self._jobs: dict[str, QueueJob] = {}
        self._dlq: dict[str, DeadLetterEntry] = {}
        self._cancel_transitions: list[CancelTransition] = []

    # ------------------------------ 只读属性 / 查询 -------------------------- #
    @property
    def policy(self) -> QueuePolicy:
        return self._policy

    @property
    def idempotency_store(self) -> IdempotencyStore:
        return self._idempotency

    @property
    def ledger(self) -> QuotaLedger | None:
        return self._ledger

    def get_job(self, job_id: str) -> QueueJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def jobs(self, tenant_id: str | None = None) -> tuple[QueueJob, ...]:
        with self._lock:
            if tenant_id is None:
                return tuple(self._jobs.values())
            return tuple(j for j in self._jobs.values() if j.tenant_id == tenant_id)

    def cancel_history(self, job_id: str | None = None) -> tuple[CancelTransition, ...]:
        with self._lock:
            if job_id is None:
                return tuple(self._cancel_transitions)
            return tuple(t for t in self._cancel_transitions if t.job_id == job_id)

    # ------------------------------ 内部工具 -------------------------------- #
    def _now(self) -> float:
        value = _require_finite_signed(self._clock(), "clock()")
        if value < 0:
            raise InvariantViolation("INVALID_CLOCK", "clock() 不得返回负时间")
        return value

    def _release_for_job(self, job: QueueJob) -> LedgerResult | None:
        if self._ledger is None or job.reserve_entry_id is None:
            return None
        return self._ledger.release(
            job.reserve_entry_id,
            f"queue-release-{job.job_id}",
            reason=f"queue_{job.status}_release",
        )

    def _make_transition(
        self,
        *,
        job: QueueJob,
        from_status: str,
        to_status: str,
        outcome: str,
        cancel_requested: bool,
        actor: str,
        reason: str,
        now: float,
        release_result: LedgerResult | None,
        conflict_code: str | None = None,
    ) -> CancelTransition:
        return CancelTransition(
            transition_id=uuid.uuid4().hex,
            tenant_id=job.tenant_id,
            job_id=job.job_id,
            from_status=from_status,
            to_status=to_status,
            outcome=outcome,
            cancel_requested=cancel_requested,
            actor=actor,
            reason=reason or "",
            occurred_at=_iso_utc(now),
            release_triggered=bool(release_result is not None and release_result.ok),
            release_entry_id=(
                release_result.entry.entry_id
                if release_result is not None and release_result.entry is not None
                else None
            ),
            conflict_code=conflict_code,
        )

    def _dead_letter(
        self,
        *,
        job: QueueJob,
        error_code: str,
        last_error_code: str,
        source_reason: str,
        last_error: str,
        now: float,
    ) -> DeadLetterEntry:
        return DeadLetterEntry(
            dlq_id=uuid.uuid4().hex,
            tenant_id=job.tenant_id,
            job_id=job.job_id,
            project_id=job.project_id,
            error_code=error_code,
            last_error_code=last_error_code,
            source_reason=source_reason,
            attempts=job.attempts,
            max_attempts=job.max_attempts,
            last_error=last_error,
            enqueued_at=_iso_utc(now),
            status="pending",
            audit_trail=(
                DlqAuditRecord(
                    at=_iso_utc(now),
                    action="enqueued",
                    actor="system",
                    reason=source_reason,
                    detail=f"job {job.job_id} -> DLQ: {error_code} (last_error_code={last_error_code}, attempts={job.attempts}/{job.max_attempts})",
                ),
            ),
        )

    # ------------------------------ 提交 submit ----------------------------- #
    def submit(
        self,
        *,
        tenant_id: str,
        project_id: str,
        submitted_by: str,
        idempotency_key: str,
        params: Any = None,
        job_id: str | None = None,
        reserve_entry_id: str | None = None,
    ) -> QueueResult:
        """提交任务（幂等键 TTL 内重放原 job；同键异参 409；过期后重新入队并记历史）。"""
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(project_id, "project_id")
        _require_id(submitted_by, "submitted_by")
        key = _require_idempotency_key(idempotency_key)
        if reserve_entry_id is not None:
            _require_id(reserve_entry_id, "reserve_entry_id")
        if self._ledger is not None and tenant_id != self._ledger.tenant_id:
            raise CrossTenantAccessError(
                "CROSS_TENANT_DENIED",
                f"队列租户 {tenant_id!r} 与账本租户 {self._ledger.tenant_id!r} 不一致，拒绝提交",
            )
        with self._lock:
            if job_id is not None:
                _require_id(job_id, "job_id")
                if job_id in self._jobs:
                    return QueueResult(
                        ok=False,
                        code=JOB_ALREADY_EXISTS,
                        http_status=QUEUE_RESULT_HTTP[JOB_ALREADY_EXISTS],
                        message=f"job_id {job_id!r} 已存在，拒绝重复创建",
                        job=self._jobs[job_id],
                    )
            new_job_id = job_id if job_id is not None else uuid.uuid4().hex
            payload = {"project_id": project_id, "params": params if params is not None else {}}
            decision = self._idempotency.resolve(tenant_id, key, payload, new_job_id)
            if decision.kind == "conflict":
                existing_job = self._jobs.get(decision.record.job_id) if decision.record else None
                return QueueResult(
                    ok=False,
                    code=IDEMPOTENCY_CONFLICT,
                    http_status=QUEUE_RESULT_HTTP[IDEMPOTENCY_CONFLICT],
                    message=decision.message,
                    job=existing_job,
                    replayed=True,
                    idempotency_record=decision.record,
                )
            if decision.kind == "replay":
                existing_job = self._jobs.get(decision.record.job_id) if decision.record else None
                return QueueResult(
                    ok=True,
                    code=IDEMPOTENCY_REPLAY,
                    http_status=QUEUE_RESULT_HTTP[IDEMPOTENCY_REPLAY],
                    message=decision.message,
                    job=existing_job,
                    replayed=True,
                    idempotency_record=decision.record,
                )
            now = self._now()
            job = QueueJob(
                job_id=new_job_id,
                tenant_id=tenant_id,
                project_id=project_id,
                submitted_by=submitted_by,
                idempotency_key=key,
                status="queued",
                attempts=0,
                max_attempts=self._policy.max_attempts,
                reserve_entry_id=reserve_entry_id,
                created_at=now,
                updated_at=now,
            )
            self._jobs[job.job_id] = job
            expired = decision.expired_record is not None
            code = SUBMITTED_AFTER_EXPIRY if expired else SUBMITTED
            return QueueResult(
                ok=True,
                code=code,
                http_status=QUEUE_RESULT_HTTP[code],
                message=decision.message,
                job=job,
                replayed=False,
                superseded_record=decision.expired_record,
                idempotency_record=decision.record,
            )

    # ------------------------------ 租约 / 执行 ----------------------------- #
    def lease(self, job_id: str, lease_owner: str) -> QueueResult:
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status != "queued":
                return QueueResult(
                    ok=False,
                    code=INVALID_QUEUE_STATE,
                    http_status=QUEUE_RESULT_HTTP[INVALID_QUEUE_STATE],
                    message=f"任务 {job_id!r} 状态为 {job.status}，只有 queued 可被租约",
                    job=job,
                )
            now = self._now()
            if job.next_attempt_at is not None and now < job.next_attempt_at:
                wait = job.next_attempt_at - now
                return QueueResult(
                    ok=False,
                    code=NOT_YET_DUE,
                    http_status=QUEUE_RESULT_HTTP[NOT_YET_DUE],
                    message=f"任务 {job_id!r} 退避未到期，还需等待 {wait:.3f}s（not_before={job.next_attempt_at:.3f}）",
                    job=job,
                    retry_delay_s=wait,
                )
            if job.attempts + 1 > job.max_attempts:
                return QueueResult(
                    ok=False,
                    code=MAX_ATTEMPTS_EXCEEDED,
                    http_status=QUEUE_RESULT_HTTP[MAX_ATTEMPTS_EXCEEDED],
                    message=f"任务 {job_id!r} 已尝试 {job.attempts} 次达到上限 {job.max_attempts}，不得再租约",
                    job=job,
                )
            new_job = replace(
                job,
                status="leased",
                attempts=job.attempts + 1,
                lease_owner=lease_owner,
                lease_expires_at=now + self._policy.lease_ttl_s,
                next_attempt_at=None,
                error_code=None,
                updated_at=now,
            )
            self._jobs[job.job_id] = new_job
            return QueueResult(
                ok=True,
                code=LEASED,
                http_status=QUEUE_RESULT_HTTP[LEASED],
                message=f"任务 {job_id!r} 已租给 {lease_owner}（第 {new_job.attempts}/{new_job.max_attempts} 次尝试）",
                job=new_job,
            )

    def start(self, job_id: str, lease_owner: str) -> QueueResult:
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status != "leased":
                return QueueResult(
                    ok=False,
                    code=INVALID_QUEUE_STATE,
                    http_status=QUEUE_RESULT_HTTP[INVALID_QUEUE_STATE],
                    message=f"任务 {job_id!r} 状态为 {job.status}，只有 leased 可启动",
                    job=job,
                )
            if job.lease_owner != lease_owner:
                return QueueResult(
                    ok=False,
                    code=LEASE_OWNER_MISMATCH,
                    http_status=QUEUE_RESULT_HTTP[LEASE_OWNER_MISMATCH],
                    message=f"任务 {job_id!r} 的租约属于 {job.lease_owner!r}，不是 {lease_owner!r}",
                    job=job,
                )
            now = self._now()
            if job.lease_expires_at is not None and now >= job.lease_expires_at:
                return QueueResult(
                    ok=False,
                    code=LEASE_EXPIRED,
                    http_status=QUEUE_RESULT_HTTP[LEASE_EXPIRED],
                    message=f"任务 {job_id!r} 租约已过期，应回收后重新租约",
                    job=job,
                )
            new_job = replace(job, status="running", updated_at=now)
            self._jobs[job.job_id] = new_job
            return QueueResult(
                ok=True,
                code=STARTED,
                http_status=QUEUE_RESULT_HTTP[STARTED],
                message=f"任务 {job_id!r} 已由 {lease_owner} 开始执行",
                job=new_job,
            )

    def complete(self, job_id: str, lease_owner: str) -> QueueResult:
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status != "running":
                return QueueResult(
                    ok=False,
                    code=INVALID_QUEUE_STATE,
                    http_status=QUEUE_RESULT_HTTP[INVALID_QUEUE_STATE],
                    message=f"任务 {job_id!r} 状态为 {job.status}，只有 running 可完成",
                    job=job,
                )
            if job.lease_owner != lease_owner:
                return QueueResult(
                    ok=False,
                    code=LEASE_OWNER_MISMATCH,
                    http_status=QUEUE_RESULT_HTTP[LEASE_OWNER_MISMATCH],
                    message=f"任务 {job_id!r} 的租约属于 {job.lease_owner!r}，不是 {lease_owner!r}",
                    job=job,
                )
            if job.cancel_requested:
                return QueueResult(
                    ok=False,
                    code=CANCEL_REQUESTED_CONFLICT,
                    http_status=QUEUE_RESULT_HTTP[CANCEL_REQUESTED_CONFLICT],
                    message=f"任务 {job_id!r} 已收到取消请求（409 冲突），worker 须合作式调用 confirm_cancel 确认取消",
                    job=job,
                )
            now = self._now()
            new_job = replace(
                job,
                status="succeeded",
                lease_owner=None,
                lease_expires_at=None,
                next_attempt_at=None,
                error_code=None,
                updated_at=now,
            )
            self._jobs[job.job_id] = new_job
            return QueueResult(
                ok=True,
                code=COMPLETED,
                http_status=QUEUE_RESULT_HTTP[COMPLETED],
                message=f"任务 {job_id!r} 已完成（第 {job.attempts} 次尝试）",
                job=new_job,
            )

    def fail(
        self,
        job_id: str,
        lease_owner: str,
        error_code: str,
        last_error: str = "",
        *,
        rng_sample: float | None = None,
    ) -> QueueResult:
        """worker 报告失败：可重试 → 指数退避回队；不可重试或超 max_attempts → 自动进 DLQ。"""
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        code = _require_code(error_code, "error_code")
        _require_plain_text(last_error, "last_error", max_length=2000)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status not in ("leased", "running"):
                return QueueResult(
                    ok=False,
                    code=INVALID_QUEUE_STATE,
                    http_status=QUEUE_RESULT_HTTP[INVALID_QUEUE_STATE],
                    message=f"任务 {job_id!r} 状态为 {job.status}，只有 leased/running 可报告失败",
                    job=job,
                )
            if job.lease_owner != lease_owner:
                return QueueResult(
                    ok=False,
                    code=LEASE_OWNER_MISMATCH,
                    http_status=QUEUE_RESULT_HTTP[LEASE_OWNER_MISMATCH],
                    message=f"任务 {job_id!r} 的租约属于 {job.lease_owner!r}，不是 {lease_owner!r}",
                    job=job,
                )
            now = self._now()
            from_status = job.status
            if job.cancel_requested:
                # 合作式取消：取消已请求，worker 的失败报告等同于确认取消
                new_job = replace(
                    job,
                    status="canceled",
                    lease_owner=None,
                    lease_expires_at=None,
                    cancel_requested=False,
                    updated_at=now,
                )
                release_result = self._release_for_job(job)
                transition = self._make_transition(
                    job=new_job,
                    from_status=from_status,
                    to_status="canceled",
                    outcome=CANCEL_OUTCOME_CANCELED,
                    cancel_requested=False,
                    actor=lease_owner,
                    reason=job.cancel_reason or "cancel_requested",
                    now=now,
                    release_result=release_result,
                )
                self._jobs[job.job_id] = new_job
                self._cancel_transitions.append(transition)
                return QueueResult(
                    ok=True,
                    code=CANCELED,
                    http_status=QUEUE_RESULT_HTTP[CANCELED],
                    message=f"任务 {job_id!r} 已按取消请求进入 canceled 并释放预占",
                    job=new_job,
                    cancel_transition=transition,
                    release_result=release_result,
                )
            if not is_retryable_error(code, self._policy):
                # 不可重试错误：直接进 DLQ（任务置 failed）
                new_job = replace(
                    job,
                    status="failed",
                    lease_owner=None,
                    lease_expires_at=None,
                    next_attempt_at=None,
                    error_code=code,
                    last_error_code=code,
                    last_error=last_error,
                    updated_at=now,
                )
                release_result = self._release_for_job(new_job)
                entry = self._dead_letter(
                    job=new_job,
                    error_code=code,
                    last_error_code=code,
                    source_reason=DLQ_SOURCE_NON_RETRYABLE,
                    last_error=last_error,
                    now=now,
                )
                self._jobs[job.job_id] = new_job
                self._dlq[entry.dlq_id] = entry
                return QueueResult(
                    ok=True,
                    code=DEAD_LETTERED,
                    http_status=QUEUE_RESULT_HTTP[DEAD_LETTERED],
                    message=f"任务 {job_id!r} 遇到不可重试错误 {code}，直接进 DLQ（dlq_id={entry.dlq_id}）",
                    job=new_job,
                    dead_letter=entry,
                    release_result=release_result,
                )
            if job.attempts >= job.max_attempts:
                # 重试次数耗尽：进 DLQ
                new_job = replace(
                    job,
                    status="failed",
                    lease_owner=None,
                    lease_expires_at=None,
                    next_attempt_at=None,
                    error_code=MAX_ATTEMPTS_EXCEEDED,
                    last_error_code=code,
                    last_error=last_error,
                    updated_at=now,
                )
                release_result = self._release_for_job(new_job)
                entry = self._dead_letter(
                    job=new_job,
                    error_code=MAX_ATTEMPTS_EXCEEDED,
                    last_error_code=code,
                    source_reason=DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED,
                    last_error=last_error,
                    now=now,
                )
                self._jobs[job.job_id] = new_job
                self._dlq[entry.dlq_id] = entry
                return QueueResult(
                    ok=True,
                    code=DEAD_LETTERED,
                    http_status=QUEUE_RESULT_HTTP[DEAD_LETTERED],
                    message=(
                        f"任务 {job_id!r} 第 {job.attempts}/{job.max_attempts} 次尝试失败（{code}），"
                        f"重试耗尽进 DLQ（dlq_id={entry.dlq_id}）"
                    ),
                    job=new_job,
                    dead_letter=entry,
                    release_result=release_result,
                )
            # 可重试且还有次数：按指数退避 + 抖动重新排队（attempts 保留）
            delay = compute_retry_delay_s(job.attempts, self._policy, rng_sample=rng_sample)
            new_job = replace(
                job,
                status="queued",
                lease_owner=None,
                lease_expires_at=None,
                next_attempt_at=now + delay,
                error_code=None,
                last_error_code=code,
                last_error=last_error,
                updated_at=now,
            )
            self._jobs[job.job_id] = new_job
            return QueueResult(
                ok=True,
                code=RETRY_SCHEDULED,
                http_status=QUEUE_RESULT_HTTP[RETRY_SCHEDULED],
                message=(
                    f"任务 {job_id!r} 第 {job.attempts}/{job.max_attempts} 次尝试失败（{code}，可重试），"
                    f"退避 {delay:.3f}s 后重新排队"
                ),
                job=new_job,
                retry_delay_s=delay,
            )

    def timeout(self, job_id: str, lease_owner: str, reason: str = "") -> QueueResult:
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        _require_plain_text(reason, "reason", max_length=512)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status not in ("leased", "running"):
                return QueueResult(
                    ok=False,
                    code=INVALID_QUEUE_STATE,
                    http_status=QUEUE_RESULT_HTTP[INVALID_QUEUE_STATE],
                    message=f"任务 {job_id!r} 状态为 {job.status}，只有 leased/running 可超时",
                    job=job,
                )
            if job.lease_owner != lease_owner:
                return QueueResult(
                    ok=False,
                    code=LEASE_OWNER_MISMATCH,
                    http_status=QUEUE_RESULT_HTTP[LEASE_OWNER_MISMATCH],
                    message=f"任务 {job_id!r} 的租约属于 {job.lease_owner!r}，不是 {lease_owner!r}",
                    job=job,
                )
            now = self._now()
            new_job = replace(
                job,
                status="timed_out",
                lease_owner=None,
                lease_expires_at=None,
                next_attempt_at=None,
                error_code="EXEC_TIMEOUT",
                last_error_code="EXEC_TIMEOUT",
                last_error=reason,
                updated_at=now,
            )
            release_result = self._release_for_job(new_job)
            self._jobs[job.job_id] = new_job
            return QueueResult(
                ok=True,
                code=TIMED_OUT,
                http_status=QUEUE_RESULT_HTTP[TIMED_OUT],
                message=f"任务 {job_id!r} 已超时进入 timed_out 并释放预占",
                job=new_job,
                release_result=release_result,
            )

    def reap_expired_leases(self) -> tuple[QueueResult, ...]:
        """回收租约已过期的 leased/running 任务：退避回队 / 耗尽进 DLQ / 取消请求直接取消。"""
        results: list[QueueResult] = []
        with self._lock:
            now = self._now()
            for job in list(self._jobs.values()):
                if job.status not in ("leased", "running"):
                    continue
                if job.lease_expires_at is None or now < job.lease_expires_at:
                    continue
                from_status = job.status
                if job.cancel_requested:
                    new_job = replace(
                        job,
                        status="canceled",
                        lease_owner=None,
                        lease_expires_at=None,
                        cancel_requested=False,
                        updated_at=now,
                    )
                    release_result = self._release_for_job(job)
                    transition = self._make_transition(
                        job=new_job,
                        from_status=from_status,
                        to_status="canceled",
                        outcome=CANCEL_OUTCOME_CANCELED,
                        cancel_requested=False,
                        actor="system",
                        reason=job.cancel_reason or "lease_expired_cancel",
                        now=now,
                        release_result=release_result,
                    )
                    self._jobs[job.job_id] = new_job
                    self._cancel_transitions.append(transition)
                    results.append(
                        QueueResult(
                            ok=True,
                            code=CANCELED,
                            http_status=QUEUE_RESULT_HTTP[CANCELED],
                            message=f"任务 {job.job_id!r} 租约过期且已请求取消，直接 canceled 并释放预占",
                            job=new_job,
                            cancel_transition=transition,
                            release_result=release_result,
                        )
                    )
                elif job.attempts >= job.max_attempts:
                    new_job = replace(
                        job,
                        status="failed",
                        lease_owner=None,
                        lease_expires_at=None,
                        next_attempt_at=None,
                        error_code=MAX_ATTEMPTS_EXCEEDED,
                        last_error_code="LEASE_EXPIRED",
                        last_error=f"lease expired after attempt {job.attempts}/{job.max_attempts}",
                        updated_at=now,
                    )
                    release_result = self._release_for_job(new_job)
                    entry = self._dead_letter(
                        job=new_job,
                        error_code=MAX_ATTEMPTS_EXCEEDED,
                        last_error_code="LEASE_EXPIRED",
                        source_reason=DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED,
                        last_error=new_job.last_error,
                        now=now,
                    )
                    self._jobs[job.job_id] = new_job
                    self._dlq[entry.dlq_id] = entry
                    results.append(
                        QueueResult(
                            ok=True,
                            code=DEAD_LETTERED,
                            http_status=QUEUE_RESULT_HTTP[DEAD_LETTERED],
                            message=f"任务 {job.job_id!r} 租约过期且重试耗尽，进 DLQ（dlq_id={entry.dlq_id}）",
                            job=new_job,
                            dead_letter=entry,
                            release_result=release_result,
                        )
                    )
                else:
                    delay = compute_retry_delay_s(job.attempts, self._policy)
                    new_job = replace(
                        job,
                        status="queued",
                        lease_owner=None,
                        lease_expires_at=None,
                        next_attempt_at=now + delay,
                        error_code=None,
                        last_error_code="LEASE_EXPIRED",
                        last_error=f"lease expired after attempt {job.attempts}/{job.max_attempts}",
                        updated_at=now,
                    )
                    self._jobs[job.job_id] = new_job
                    results.append(
                        QueueResult(
                            ok=True,
                            code=RETRY_SCHEDULED,
                            http_status=QUEUE_RESULT_HTTP[RETRY_SCHEDULED],
                            message=f"任务 {job.job_id!r} 租约过期，退避 {delay:.3f}s 后重新排队（attempts 不重置）",
                            job=new_job,
                            retry_delay_s=delay,
                        )
                    )
        return tuple(results)

    # ------------------------------ 取消语义 -------------------------------- #
    def cancel(self, job_id: str, *, actor: str, reason: str = "") -> QueueResult:
        """取消任务：queued 立即 canceled + 释放预占；leased/running 置 cancel_requested 等 worker 确认。"""
        _require_id(job_id, "job_id")
        _require_id(actor, "actor")
        _require_plain_text(reason, "reason", max_length=512)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            now = self._now()
            from_status = job.status
            if job.status == "queued":
                new_job = replace(
                    job,
                    status="canceled",
                    lease_owner=None,
                    lease_expires_at=None,
                    next_attempt_at=None,
                    cancel_requested=False,
                    cancel_requested_by=actor,
                    cancel_reason=reason or "canceled",
                    updated_at=now,
                )
                release_result = self._release_for_job(new_job)
                transition = self._make_transition(
                    job=new_job,
                    from_status="queued",
                    to_status="canceled",
                    outcome=CANCEL_OUTCOME_CANCELED,
                    cancel_requested=False,
                    actor=actor,
                    reason=reason,
                    now=now,
                    release_result=release_result,
                )
                self._jobs[job.job_id] = new_job
                self._cancel_transitions.append(transition)
                return QueueResult(
                    ok=True,
                    code=CANCELED,
                    http_status=QUEUE_RESULT_HTTP[CANCELED],
                    message=f"任务 {job_id!r} 在 queued 状态被立即取消，已触发释放预占",
                    job=new_job,
                    cancel_transition=transition,
                    release_result=release_result,
                )
            if job.status in ("leased", "running"):
                if job.cancel_requested:
                    transition = self._make_transition(
                        job=job,
                        from_status=from_status,
                        to_status=from_status,
                        outcome=CANCEL_OUTCOME_REQUESTED,
                        cancel_requested=True,
                        actor=actor,
                        reason=reason or job.cancel_reason or "",
                        now=now,
                        release_result=None,
                    )
                    self._cancel_transitions.append(transition)
                    return QueueResult(
                        ok=True,
                        code=CANCEL_REQUESTED,
                        http_status=QUEUE_RESULT_HTTP[CANCEL_REQUESTED],
                        message=f"任务 {job_id!r} 已在 {from_status} 状态标记 cancel_requested，等待 worker 确认",
                        job=job,
                        replayed=True,
                        cancel_transition=transition,
                    )
                new_job = replace(
                    job,
                    cancel_requested=True,
                    cancel_requested_by=actor,
                    cancel_reason=reason,
                    updated_at=now,
                )
                transition = self._make_transition(
                    job=new_job,
                    from_status=from_status,
                    to_status=from_status,
                    outcome=CANCEL_OUTCOME_REQUESTED,
                    cancel_requested=True,
                    actor=actor,
                    reason=reason,
                    now=now,
                    release_result=None,
                )
                self._jobs[job.job_id] = new_job
                self._cancel_transitions.append(transition)
                return QueueResult(
                    ok=True,
                    code=CANCEL_REQUESTED,
                    http_status=QUEUE_RESULT_HTTP[CANCEL_REQUESTED],
                    message=f"任务 {job_id!r} 处于 {from_status}，已标记 cancel_requested=True，等待 worker 合作式确认取消",
                    job=new_job,
                    cancel_transition=transition,
                )
            # 终态不可逆取消：显式冲突
            transition = self._make_transition(
                job=job,
                from_status=from_status,
                to_status=from_status,
                outcome=CANCEL_OUTCOME_CONFLICT,
                cancel_requested=False,
                actor=actor,
                reason=reason,
                now=now,
                release_result=None,
                conflict_code=CANCEL_CONFLICT,
            )
            self._cancel_transitions.append(transition)
            return QueueResult(
                ok=False,
                code=CANCEL_CONFLICT,
                http_status=QUEUE_RESULT_HTTP[CANCEL_CONFLICT],
                message=f"任务 {job_id!r} 已处于终态 {from_status}，取消不可逆，返回 409 CANCEL_CONFLICT",
                job=job,
                cancel_transition=transition,
            )

    def confirm_cancel(self, job_id: str, lease_owner: str, *, reason: str = "") -> QueueResult:
        """worker 合作式确认取消：leased/running 且已 cancel_requested → canceled 并释放预占。"""
        _require_id(job_id, "job_id")
        _require_id(lease_owner, "lease_owner")
        _require_plain_text(reason, "reason", max_length=512)
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return QueueResult(ok=False, code=JOB_NOT_FOUND, http_status=404, message=f"找不到任务 {job_id!r}")
            if job.status in TERMINAL_QUEUE_STATUSES:
                return QueueResult(
                    ok=False,
                    code=CANCEL_CONFLICT,
                    http_status=QUEUE_RESULT_HTTP[CANCEL_CONFLICT],
                    message=f"任务 {job_id!r} 已处于终态 {job.status}，不可再确认取消",
                    job=job,
                )
            if job.status not in ("leased", "running") or not job.cancel_requested:
                return QueueResult(
                    ok=False,
                    code=CANCEL_NOT_REQUESTED,
                    http_status=QUEUE_RESULT_HTTP[CANCEL_NOT_REQUESTED],
                    message=f"任务 {job_id!r} 尚未请求取消（status={job.status}, cancel_requested={job.cancel_requested}）",
                    job=job,
                )
            if job.lease_owner != lease_owner:
                return QueueResult(
                    ok=False,
                    code=LEASE_OWNER_MISMATCH,
                    http_status=QUEUE_RESULT_HTTP[LEASE_OWNER_MISMATCH],
                    message=f"任务 {job_id!r} 的租约属于 {job.lease_owner!r}，不是 {lease_owner!r}",
                    job=job,
                )
            now = self._now()
            from_status = job.status
            new_job = replace(
                job,
                status="canceled",
                lease_owner=None,
                lease_expires_at=None,
                cancel_requested=False,
                updated_at=now,
            )
            release_result = self._release_for_job(new_job)
            transition = self._make_transition(
                job=new_job,
                from_status=from_status,
                to_status="canceled",
                outcome=CANCEL_OUTCOME_CANCELED,
                cancel_requested=False,
                actor=lease_owner,
                reason=reason or job.cancel_reason or "cancel_confirmed",
                now=now,
                release_result=release_result,
            )
            self._jobs[job.job_id] = new_job
            self._cancel_transitions.append(transition)
            return QueueResult(
                ok=True,
                code=CANCELED,
                http_status=QUEUE_RESULT_HTTP[CANCELED],
                message=f"任务 {job_id!r} 由 worker {lease_owner} 确认取消（{from_status} -> canceled），已释放预占",
                job=new_job,
                cancel_transition=transition,
                release_result=release_result,
            )

    # ------------------------------ DLQ 处置 -------------------------------- #
    def dlq_inspect(
        self,
        dlq_id: str | None = None,
        *,
        tenant_id: str | None = None,
        status: str | None = None,
    ) -> tuple[DeadLetterEntry, ...]:
        if dlq_id is not None:
            _require_id(dlq_id, "dlq_id")
        if tenant_id is not None:
            _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if status is not None and status not in DLQ_STATUSES:
            raise InvariantViolation("INVALID_DLQ_STATUS", f"status 必须是 {DLQ_STATUSES} 之一，收到 {status!r}")
        with self._lock:
            entries = list(self._dlq.values())
            if dlq_id is not None:
                entries = [e for e in entries if e.dlq_id == dlq_id]
            if tenant_id is not None:
                entries = [e for e in entries if e.tenant_id == tenant_id]
            if status is not None:
                entries = [e for e in entries if e.status == status]
            return tuple(entries)

    def dlq_requeue(
        self,
        dlq_id: str,
        actor: str,
        reason: str = "",
        *,
        new_job_id: str | None = None,
    ) -> QueueResult:
        """人工重放死信：重置租约 / 次数，生成新 job + 新幂等键；保留来源原因与审计字段。"""
        _require_id(dlq_id, "dlq_id")
        _require_id(actor, "actor")
        _require_plain_text(reason, "reason", max_length=512)
        with self._lock:
            entry = self._dlq.get(dlq_id)
            if entry is None:
                return QueueResult(
                    ok=False,
                    code=DLQ_NOT_FOUND,
                    http_status=QUEUE_RESULT_HTTP[DLQ_NOT_FOUND],
                    message=f"找不到死信条目 {dlq_id!r}",
                )
            if entry.status != "pending":
                return QueueResult(
                    ok=False,
                    code=DLQ_ALREADY_RESOLVED,
                    http_status=QUEUE_RESULT_HTTP[DLQ_ALREADY_RESOLVED],
                    message=f"死信条目 {dlq_id!r} 已处置（status={entry.status}），不得重复处理",
                    dead_letter=entry,
                    replayed=True,
                )
            if new_job_id is not None:
                _require_id(new_job_id, "new_job_id")
                if new_job_id in self._jobs:
                    return QueueResult(
                        ok=False,
                        code=JOB_ALREADY_EXISTS,
                        http_status=QUEUE_RESULT_HTTP[JOB_ALREADY_EXISTS],
                        message=f"job_id {new_job_id!r} 已存在，拒绝重放",
                        dead_letter=entry,
                    )
            else:
                new_job_id = uuid.uuid4().hex
            now = self._now()
            new_key = f"dlq-requeue-{entry.dlq_id}"
            # 登记新幂等键（与旧 job 的幂等键不同，历史可追溯）
            self._idempotency.resolve(
                entry.tenant_id,
                new_key,
                {"dlq_id": entry.dlq_id, "original_job_id": entry.job_id, "project_id": entry.project_id},
                new_job_id,
            )
            new_job = QueueJob(
                job_id=new_job_id,
                tenant_id=entry.tenant_id,
                project_id=entry.project_id,
                submitted_by=actor,
                idempotency_key=new_key,
                status="queued",
                attempts=0,
                max_attempts=self._policy.max_attempts,
                requeued_from_dlq_id=entry.dlq_id,
                created_at=now,
                updated_at=now,
            )
            resolved_at = _iso_utc(now)
            updated = replace(
                entry,
                status="requeued",
                requeued_job_id=new_job_id,
                resolved_at=resolved_at,
                audit_trail=entry.audit_trail
                + (
                    DlqAuditRecord(
                        at=resolved_at,
                        action="requeued",
                        actor=actor,
                        reason=reason or "manual_requeue",
                        detail=f"requeued as new job {new_job_id} with new idempotency_key {new_key}",
                    ),
                ),
            )
            self._jobs[new_job.job_id] = new_job
            self._dlq[dlq_id] = updated
            return QueueResult(
                ok=True,
                code=DLQ_REQUEUED,
                http_status=QUEUE_RESULT_HTTP[DLQ_REQUEUED],
                message=(
                    f"死信 {dlq_id!r} 已重放为新任务 {new_job_id!r}（重置租约与尝试次数，新幂等键 {new_key!r}；"
                    f"保留来源原因 {entry.source_reason} / 原错误 {entry.last_error_code}）"
                ),
                job=new_job,
                dead_letter=updated,
            )

    def dlq_discard(self, dlq_id: str, actor: str, reason: str) -> QueueResult:
        """丢弃死信（强制带非空原因，写审计轨迹）。"""
        _require_id(dlq_id, "dlq_id")
        _require_id(actor, "actor")
        if not isinstance(reason, str) or not reason.strip():
            raise InvariantViolation("REASON_REQUIRED", "dlq_discard 必须提供非空 reason（强制审计原因）")
        _require_plain_text(reason, "reason", max_length=512, allow_empty=False)
        with self._lock:
            entry = self._dlq.get(dlq_id)
            if entry is None:
                return QueueResult(
                    ok=False,
                    code=DLQ_NOT_FOUND,
                    http_status=QUEUE_RESULT_HTTP[DLQ_NOT_FOUND],
                    message=f"找不到死信条目 {dlq_id!r}",
                )
            if entry.status != "pending":
                return QueueResult(
                    ok=False,
                    code=DLQ_ALREADY_RESOLVED,
                    http_status=QUEUE_RESULT_HTTP[DLQ_ALREADY_RESOLVED],
                    message=f"死信条目 {dlq_id!r} 已处置（status={entry.status}），不得重复处理",
                    dead_letter=entry,
                    replayed=True,
                )
            now = self._now()
            resolved_at = _iso_utc(now)
            updated = replace(
                entry,
                status="discarded",
                discard_reason=reason,
                resolved_at=resolved_at,
                audit_trail=entry.audit_trail
                + (
                    DlqAuditRecord(
                        at=resolved_at,
                        action="discarded",
                        actor=actor,
                        reason=reason,
                        detail="discarded from DLQ (terminal job remains failed)",
                    ),
                ),
            )
            self._dlq[dlq_id] = updated
            return QueueResult(
                ok=True,
                code=DLQ_DISCARDED,
                http_status=QUEUE_RESULT_HTTP[DLQ_DISCARDED],
                message=f"死信 {dlq_id!r} 已丢弃（原因：{reason}）",
                dead_letter=updated,
            )


__all__ = [
    "CANCELED",
    "CANCEL_CONFLICT",
    "CANCEL_NOT_REQUESTED",
    "CANCEL_OUTCOMES",
    "CANCEL_OUTCOME_CANCELED",
    "CANCEL_OUTCOME_CONFLICT",
    "CANCEL_OUTCOME_REQUESTED",
    "CANCEL_REQUESTED",
    "CANCEL_REQUESTED_CONFLICT",
    "COMPLETED",
    "CancelTransition",
    "DEFAULT_NON_RETRYABLE_ERROR_CODES",
    "DEFAULT_QUEUE_POLICY",
    "DEAD_LETTERED",
    "DLQ_ALREADY_RESOLVED",
    "DLQ_DISCARDED",
    "DLQ_NOT_FOUND",
    "DLQ_REQUEUED",
    "DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED",
    "DLQ_SOURCE_NON_RETRYABLE",
    "DLQ_SOURCE_REASONS",
    "DLQ_STATUSES",
    "DeadLetterEntry",
    "DlqAuditRecord",
    "IDEMPOTENCY_CONFLICT",
    "IDEMPOTENCY_EXPIRED_REENQUEUED",
    "IDEMPOTENCY_NEW",
    "IDEMPOTENCY_REPLAY",
    "INVALID_QUEUE_STATE",
    "IdempotencyDecision",
    "IdempotencyRecord",
    "IdempotencyStore",
    "JOB_ALREADY_EXISTS",
    "JOB_NOT_FOUND",
    "LEASE_EXPIRED",
    "LEASE_OWNER_MISMATCH",
    "LEASED",
    "MAX_ATTEMPTS_EXCEEDED",
    "NOT_YET_DUE",
    "QUEUE_RESULT_CODES",
    "QUEUE_RESULT_HTTP",
    "QUEUE_STATUSES",
    "QueueContract",
    "QueueJob",
    "QueuePolicy",
    "QueueResult",
    "RETRY_SCHEDULED",
    "STARTED",
    "SUBMITTED",
    "SUBMITTED_AFTER_EXPIRY",
    "TERMINAL_QUEUE_STATUSES",
    "TIMED_OUT",
    "compute_retry_delay_s",
    "fingerprint_params",
    "is_retryable_error",
]
