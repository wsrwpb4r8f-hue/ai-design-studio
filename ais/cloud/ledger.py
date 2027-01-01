"""Phase 5 第二棒：配额「预占 → 结算 → 冲正」账本契约（纯 stdlib，内存可测，线程安全）。

⚠️ 性质声明（与 ``ais/cloud`` 第一棒一致）
--------------------------------------------
* 本模块是**纯本地契约参考实现**：纯 stdlib（``dataclasses`` / ``hashlib`` /
  ``threading`` / ``json``）+ 注入时钟，**零外部服务、零域名、零付款、零真实密钥、
  零网络或数据库依赖**；不读写任何文件、不启动容器、不接入服务端默认行为。
* 全部状态只存在内存中（一个 ``QuotaLedger`` 实例 = 一个租户的账本），调用方用
  ``threading.RLock`` 保证并发安全；可在单进程内用多线程压力测试。

分录（``LedgerEntry``，不可变，append-only）
-------------------------------------------
四类流水（``kind``）：

* ``reserve`` —— 预占：``balance_delta = +amount``（预占额计入已用量，占住配额）。
* ``settle``  —— 结算：``amount = 实际消耗``，``balance_delta = 实际 - 预占``；
  实际 ≤ 预占时差额自动退回（``balance_delta <= 0``），实际 > 预占时只有在显式
  ``allow_delta_from_available=True`` 且可用余额足够时才允许补扣（否则拒绝，绝不
  隐式超额透支、绝不扣负）。
* ``release`` —— 失败 / 取消释放：仅对**未结算**的预占全额释放
  （``balance_delta = -预占额``）；幂等（同键重放或已释放后再调用都不会重复返还）。
* ``reverse`` —— 冲正：对**已结算**分录追加反向分录（``balance_delta = -settle.amount``，
  把该笔已结算消耗整笔冲回），不删除、不修改历史行；同一 settle 分录只能冲正一次
  （防二次冲正）。

每条分录带：``entry_id``、``tenant_id``、``kind``、``dimension``、``amount``、
``balance_delta``、``timestamp``（注入时钟返回 ISO-8601 字符串）、``idempotency_key``、
``related_entry_id``（settle/release 指向 reserve；reverse 指向 settle）、``reason``、
``sequence``（租户内从 1 单调递增）、``prev_entry_id`` 与 ``entry_hash``（SHA-256 哈希链）。

幂等与并发
----------
* 同一 ``idempotency_key`` 重放（同操作、同参数）→ ``IDEMPOTENCY_REPLAY``（HTTP 200），
  返回原分录、不重复扣减 / 不重复新增分录。
* 同一 ``idempotency_key`` 但参数 / 操作不同 → ``IDEMPOTENCY_CONFLICT``（HTTP 409）。
* 预占越过上限 → 严格拒绝 ``QUOTA_EXCEEDED``（HTTP 429），不写分录、余额不变；
  ``overage_billing`` 恒为 ``False``（模型层禁止置 True）。
* 预占后利用率 ≥ 80% → 结果带 ``soft_warning=True`` 与
  ``warning_code="QUOTA_SOFT_WARNING_80"``（不拦截请求）。
* 多线程并发抢占：所有读写都在 ``threading.RLock`` 内完成，预占前先检查
  ``used + amount <= limit + EPS``，因此并发下严格不会扣负、不会越过上限。

不变量审计
----------
``QuotaLedger.verify_invariants()`` 返回违规码元组（空 = 全部成立）：
流水按序重放余额 == 当前汇总余额、无负余额 / 无负可用余额、无孤立结算 / 释放 /
冲正、同一预占不被重复结算 / 释放、同一结算不被重复冲正、幂等键全局唯一、
租户一致、审计链（sequence + prev_entry_id + entry_hash 哈希链）完整。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.cloud.metering import (
    HARD_LIMIT_THRESHOLD,
    QUOTA_EXCEEDED,
    QUOTA_IDEMPOTENCY_CONFLICT,
    QUOTA_IDEMPOTENCY_REPLAY,
    QUOTA_OK,
    QUOTA_SOFT_WARNING_CODE,
    SOFT_WARNING_THRESHOLD,
)
from ais.cloud.models import (
    EPS,
    QUOTA_DIMENSIONS,
    CrossTenantAccessError,
    InvariantViolation,
    QuotaPlan,
    _require_id,
    _require_idempotency_key,
    _require_number,
)

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
ENTRY_KIND_RESERVE = "reserve"
ENTRY_KIND_SETTLE = "settle"
ENTRY_KIND_RELEASE = "release"
ENTRY_KIND_REVERSE = "reverse"
LEDGER_ENTRY_KINDS: tuple[str, ...] = (
    ENTRY_KIND_RESERVE,
    ENTRY_KIND_SETTLE,
    ENTRY_KIND_RELEASE,
    ENTRY_KIND_REVERSE,
)

#: 账本操作结果码。
LEDGER_OK = QUOTA_OK  # "OK"
LEDGER_IDEMPOTENCY_REPLAY = QUOTA_IDEMPOTENCY_REPLAY  # "IDEMPOTENCY_REPLAY"
LEDGER_IDEMPOTENCY_CONFLICT = QUOTA_IDEMPOTENCY_CONFLICT  # "IDEMPOTENCY_CONFLICT"
LEDGER_QUOTA_EXCEEDED = QUOTA_EXCEEDED  # "QUOTA_EXCEEDED"（HTTP 429）
LEDGER_OVERDRAFT_NOT_ALLOWED = "OVERDRAFT_NOT_ALLOWED"
LEDGER_ENTRY_NOT_FOUND = "ENTRY_NOT_FOUND"
LEDGER_INVALID_STATE = "INVALID_LEDGER_STATE"
LEDGER_ALREADY_RELEASED = "ALREADY_RELEASED"
LEDGER_ALREADY_REVERSED = "ALREADY_REVERSED"

LEDGER_CODES: tuple[str, ...] = (
    LEDGER_OK,
    LEDGER_IDEMPOTENCY_REPLAY,
    LEDGER_IDEMPOTENCY_CONFLICT,
    LEDGER_QUOTA_EXCEEDED,
    LEDGER_OVERDRAFT_NOT_ALLOWED,
    LEDGER_ENTRY_NOT_FOUND,
    LEDGER_INVALID_STATE,
    LEDGER_ALREADY_RELEASED,
    LEDGER_ALREADY_REVERSED,
)

LEDGER_HTTP_STATUS: dict[str, int] = {
    LEDGER_OK: 200,
    LEDGER_IDEMPOTENCY_REPLAY: 200,
    LEDGER_ALREADY_RELEASED: 200,
    LEDGER_IDEMPOTENCY_CONFLICT: 409,
    LEDGER_OVERDRAFT_NOT_ALLOWED: 409,
    LEDGER_INVALID_STATE: 409,
    LEDGER_ALREADY_REVERSED: 409,
    LEDGER_ENTRY_NOT_FOUND: 404,
    LEDGER_QUOTA_EXCEEDED: 429,
}

#: 浮点比较容差（与 models.EPS 一致；求和重放用稍宽的累加容差）。
EPS_SUM = 1e-6
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)

#: v1.1 增补 Schema 常量（覆盖 LedgerEntry / QueuePolicy / DeadLetterEntry /
#: CancelTransition / IdempotencyRecord；v1 文件保持零改动）。
CLOUD_CONTRACT_V1_1_VERSION = "cloud-contract.v1.1"
CLOUD_CONTRACT_V1_1_SCHEMA_RELPATH = Path("docs") / "schema" / "cloud_contract.v1_1.schema.json"
CONTRACT_V1_1_KINDS: dict[str, str] = {
    "ledger_entry": "LedgerEntry",
    "queue_policy": "QueuePolicy",
    "dead_letter_entry": "DeadLetterEntry",
    "cancel_transition": "CancelTransition",
    "idempotency_record": "IdempotencyRecord",
}


# --------------------------------------------------------------------------- #
# 校验辅助
# --------------------------------------------------------------------------- #
def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_timestamp(value: Any, field_name: str = "timestamp") -> str:
    if not isinstance(value, str) or not _TS_RE.match(value):
        raise InvariantViolation(
            "INVALID_TIMESTAMP",
            f"{field_name} 必须是 ISO-8601 时间字符串（如 2027-01-01T09:00:00Z），收到 {value!r}",
        )
    return value


def _check_reason(value: Any, *, field_name: str = "reason", required: bool = False, max_length: int = 512) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 必须是字符串，收到 {type(value).__name__}")
    if len(value) > max_length:
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 长度 {len(value)} 超过上限 {max_length}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise InvariantViolation("INVALID_TEXT", f"{field_name} 不得含控制字符")
    if required and not value.strip():
        raise InvariantViolation("REASON_REQUIRED", f"{field_name} 必填（审计可追溯）")
    return value


def _require_finite_signed(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvariantViolation("INVALID_NUMBER", f"{field_name} 必须是有限数值，收到 {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise InvariantViolation("INVALID_NUMBER", f"{field_name} 必须是有限数值（禁 NaN / inf），收到 {value!r}")
    return num


def _require_dimension(dimension: Any) -> str:
    if not isinstance(dimension, str) or dimension not in QUOTA_DIMENSIONS:
        raise InvariantViolation(
            "UNKNOWN_DIMENSION", f"未知计费维度 {dimension!r}；允许 {QUOTA_DIMENSIONS}"
        )
    return dimension


def _close(a: float, b: float, tol: float = EPS_SUM) -> bool:
    return abs(a - b) <= tol


# --------------------------------------------------------------------------- #
# 不可变账本分录 LedgerEntry
# --------------------------------------------------------------------------- #
def _hash_payload(
    *,
    entry_id: str,
    tenant_id: str,
    kind: str,
    dimension: str,
    amount: float,
    balance_delta: float,
    timestamp: str,
    idempotency_key: str,
    sequence: int,
    reason: str,
    related_entry_id: str | None,
    prev_entry_id: str | None,
) -> str:
    canonical = json.dumps(
        {
            "entry_id": entry_id,
            "tenant_id": tenant_id,
            "kind": kind,
            "dimension": dimension,
            "amount": amount,
            "balance_delta": balance_delta,
            "timestamp": timestamp,
            "idempotency_key": idempotency_key,
            "sequence": sequence,
            "reason": reason,
            "related_entry_id": related_entry_id,
            "prev_entry_id": prev_entry_id,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_entry_hash(entry: "LedgerEntry") -> str:
    return _hash_payload(
        entry_id=entry.entry_id,
        tenant_id=entry.tenant_id,
        kind=entry.kind,
        dimension=entry.dimension,
        amount=entry.amount,
        balance_delta=entry.balance_delta,
        timestamp=entry.timestamp,
        idempotency_key=entry.idempotency_key,
        sequence=entry.sequence,
        reason=entry.reason,
        related_entry_id=entry.related_entry_id,
        prev_entry_id=entry.prev_entry_id,
    )


@dataclass(frozen=True)
class LedgerEntry:
    """不可变账本分录（append-only；带租户、维度、数量、幂等键、关联分录与审计哈希链）。"""

    entry_id: str
    tenant_id: str
    kind: str
    dimension: str
    amount: float
    balance_delta: float
    timestamp: str
    idempotency_key: str
    sequence: int
    reason: str = ""
    entry_hash: str = ""
    related_entry_id: str | None = None
    prev_entry_id: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.entry_id, "entry_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if self.kind not in LEDGER_ENTRY_KINDS:
            raise InvariantViolation(
                "INVALID_LEDGER_KIND",
                f"kind 必须是 {LEDGER_ENTRY_KINDS} 之一，收到 {self.kind!r}",
            )
        _require_dimension(self.dimension)
        amount = _require_number(self.amount, "amount", allow_zero=True)
        object.__setattr__(self, "amount", amount)
        delta = _require_finite_signed(self.balance_delta, "balance_delta")
        object.__setattr__(self, "balance_delta", delta)
        _check_timestamp(self.timestamp, "timestamp")
        _require_idempotency_key(self.idempotency_key)
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise InvariantViolation(
                "INVALID_SEQUENCE", f"sequence 必须是 ≥1 的整数，收到 {self.sequence!r}"
            )
        reason = _check_reason(self.reason, required=(self.kind == ENTRY_KIND_REVERSE))
        object.__setattr__(self, "reason", reason)
        if self.related_entry_id is not None:
            _require_id(self.related_entry_id, "related_entry_id")
        if self.prev_entry_id is not None:
            _require_id(self.prev_entry_id, "prev_entry_id")
        if self.kind == ENTRY_KIND_RESERVE and self.related_entry_id is not None:
            raise InvariantViolation(
                "INVALID_LEDGER_ENTRY", "reserve 分录不得带 related_entry_id（它是一切的起点）"
            )
        if self.kind in (ENTRY_KIND_SETTLE, ENTRY_KIND_RELEASE, ENTRY_KIND_REVERSE) and self.related_entry_id is None:
            raise InvariantViolation(
                "RELATED_ENTRY_REQUIRED", f"{self.kind} 分录必须带 related_entry_id"
            )
        if self.kind == ENTRY_KIND_RESERVE and amount <= 0:
            raise InvariantViolation("INVALID_LEDGER_AMOUNT", "reserve 分录 amount 必须 > 0")
        if self.entry_hash == "":
            object.__setattr__(self, "entry_hash", _compute_entry_hash(self))
        else:
            if not _HASH_RE.match(self.entry_hash):
                raise InvariantViolation(
                    "INVALID_ENTRY_HASH", f"entry_hash 必须是 64 位小写十六进制，收到 {self.entry_hash!r}"
                )
            if self.entry_hash != _compute_entry_hash(self):
                raise InvariantViolation(
                    "ENTRY_HASH_MISMATCH", f"分录 {self.entry_id} 的 entry_hash 与字段内容不一致"
                )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "entry_id": self.entry_id,
            "tenant_id": self.tenant_id,
            "kind": self.kind,
            "dimension": self.dimension,
            "amount": self.amount,
            "balance_delta": self.balance_delta,
            "timestamp": self.timestamp,
            "idempotency_key": self.idempotency_key,
            "sequence": self.sequence,
            "reason": self.reason,
            "entry_hash": self.entry_hash,
        }
        if self.related_entry_id is not None:
            out["related_entry_id"] = self.related_entry_id
        if self.prev_entry_id is not None:
            out["prev_entry_id"] = self.prev_entry_id
        return out


# --------------------------------------------------------------------------- #
# 操作结果 LedgerResult
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LedgerResult:
    """账本操作结果（预占 / 结算 / 释放 / 冲正统一返回）。"""

    ok: bool
    code: str
    http_status: int
    operation: str
    tenant_id: str
    idempotency_key: str
    message: str = ""
    dimension: str = ""
    amount: float = 0.0
    used_before: float = 0.0
    used_after: float = 0.0
    limit: float = 0.0
    remaining: float = 0.0
    utilization: float = 0.0
    soft_warning: bool = False
    hard_limit_reached: bool = False
    warning_code: str | None = None
    replayed: bool = False
    entry: LedgerEntry | None = None
    overage_billing: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.ok, bool):
            raise InvariantViolation("INVALID_LEDGER_RESULT", "ok 必须是 bool")
        if self.code not in LEDGER_CODES:
            raise InvariantViolation("INVALID_LEDGER_RESULT", f"未知结果码 {self.code!r}")
        if self.http_status != LEDGER_HTTP_STATUS[self.code]:
            raise InvariantViolation(
                "INVALID_LEDGER_RESULT",
                f"code={self.code} 必须配 http_status={LEDGER_HTTP_STATUS[self.code]}，收到 {self.http_status}",
            )
        if self.operation not in LEDGER_ENTRY_KINDS:
            raise InvariantViolation("INVALID_LEDGER_RESULT", f"未知 operation {self.operation!r}")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_idempotency_key(self.idempotency_key)
        if self.overage_billing is not False:
            raise InvariantViolation(
                "OVERAGE_BILLING_FORBIDDEN", "绝不默认超额扣费：overage_billing 永远为 False"
            )
        if self.dimension != "":
            _require_dimension(self.dimension)
        for name in ("amount", "used_before", "used_after", "limit", "remaining", "utilization"):
            value = _require_finite_signed(getattr(self, name), name)
            if value < 0:
                raise InvariantViolation("NEGATIVE_BALANCE", f"{name} 不得为负（不允许负余额），收到 {value!r}")
            object.__setattr__(self, name, value)
        if self.utilization > HARD_LIMIT_THRESHOLD + 1e-6:
            raise InvariantViolation("INVALID_LEDGER_RESULT", "utilization 不得超过 1.0")
        if not isinstance(self.soft_warning, bool) or not isinstance(self.hard_limit_reached, bool):
            raise InvariantViolation("INVALID_LEDGER_RESULT", "soft_warning / hard_limit_reached 必须是 bool")
        if self.warning_code is not None and self.warning_code != QUOTA_SOFT_WARNING_CODE:
            raise InvariantViolation("INVALID_LEDGER_RESULT", f"未知 warning_code {self.warning_code!r}")
        if not isinstance(self.replayed, bool):
            raise InvariantViolation("INVALID_LEDGER_RESULT", "replayed 必须是 bool")
        if self.entry is not None:
            if not isinstance(self.entry, LedgerEntry):
                raise InvariantViolation("INVALID_LEDGER_RESULT", "entry 必须是 LedgerEntry 或 None")
            if self.entry.tenant_id != self.tenant_id:
                raise CrossTenantAccessError("CROSS_TENANT_DENIED", "结果与其分录租户不一致")
        if self.ok and self.entry is None:
            raise InvariantViolation("INVALID_LEDGER_RESULT", "ok=True 的账本结果必须携带分录")
        if not self.ok and self.entry is not None:
            raise InvariantViolation("INVALID_LEDGER_RESULT", "ok=False 的账本结果不得携带分录")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "ok": self.ok,
            "code": self.code,
            "http_status": self.http_status,
            "operation": self.operation,
            "tenant_id": self.tenant_id,
            "idempotency_key": self.idempotency_key,
            "message": self.message,
            "dimension": self.dimension,
            "amount": self.amount,
            "used_before": self.used_before,
            "used_after": self.used_after,
            "limit": self.limit,
            "remaining": self.remaining,
            "utilization": self.utilization,
            "soft_warning": self.soft_warning,
            "hard_limit_reached": self.hard_limit_reached,
            "replayed": self.replayed,
            "overage_billing": self.overage_billing,
        }
        if self.warning_code is not None:
            out["warning_code"] = self.warning_code
        if self.entry is not None:
            out["entry"] = self.entry.to_dict()
        return out


# --------------------------------------------------------------------------- #
# 配额账本 QuotaLedger
# --------------------------------------------------------------------------- #
class QuotaLedger:
    """租户级配额账本参考实现（内存，线程安全，append-only 流水）。

    ``tenant_id`` 在构造时绑定；账本内所有分录自动带该租户 id。每次操作需传入
    ``idempotency_key``；重复同参数调用返回重放结果，同键异参返 409。
    """

    def __init__(
        self,
        tenant_id: str,
        plan: QuotaPlan,
        *,
        clock: Callable[[], str] | None = None,
    ) -> None:
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if not isinstance(plan, QuotaPlan):
            raise InvariantViolation("INVALID_PLAN", f"plan 必须是 QuotaPlan，收到 {type(plan).__name__}")
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 ISO-8601 时间字符串）")
        self._tenant_id = tenant_id
        self._plan = plan
        self._clock: Callable[[], str] = clock if clock is not None else _utc_now_iso
        self._lock = threading.RLock()
        self._entries: list[LedgerEntry] = []
        self._by_id: dict[str, LedgerEntry] = {}
        self._by_key: dict[str, LedgerEntry] = {}
        self._used: dict[str, float] = {dim: 0.0 for dim in QUOTA_DIMENSIONS}
        self._settle_by_reserve: dict[str, LedgerEntry] = {}
        self._release_by_reserve: dict[str, LedgerEntry] = {}
        self._reverse_by_settle: dict[str, LedgerEntry] = {}
        self._last_entry_id: str | None = None
        self._sequence = 0

    # ------------------------------ 只读属性 / 查询 -------------------------- #
    @property
    def tenant_id(self) -> str:
        return self._tenant_id

    @property
    def plan(self) -> QuotaPlan:
        return self._plan

    def used(self, dimension: str) -> float:
        dim = _require_dimension(dimension)
        with self._lock:
            return float(self._used[dim])

    def available(self, dimension: str) -> float:
        dim = _require_dimension(dimension)
        with self._lock:
            return max(self._plan.limit_for(dim) - self._used[dim], 0.0)

    def limit(self, dimension: str) -> float:
        return self._plan.limit_for(_require_dimension(dimension))

    def entries(self) -> tuple[LedgerEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def entry_by_id(self, entry_id: str) -> LedgerEntry | None:
        _require_id(entry_id, "entry_id")
        with self._lock:
            return self._by_id.get(entry_id)

    def entry_by_key(self, idempotency_key: str) -> LedgerEntry | None:
        _require_idempotency_key(idempotency_key)
        with self._lock:
            return self._by_key.get(idempotency_key)

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "tenant_id": self._tenant_id,
                "plan_tier": self._plan.tier,
                "used": {dim: self._used[dim] for dim in QUOTA_DIMENSIONS},
                "available": {
                    dim: max(self._plan.limit_for(dim) - self._used[dim], 0.0)
                    for dim in QUOTA_DIMENSIONS
                },
                "limit": {dim: self._plan.limit_for(dim) for dim in QUOTA_DIMENSIONS},
                "entry_count": len(self._entries),
            }

    # ------------------------------ 内部工具 -------------------------------- #
    def _now(self) -> str:
        ts = self._clock()
        return _check_timestamp(ts, "clock()")

    def _append(
        self,
        *,
        kind: str,
        dimension: str,
        amount: float,
        balance_delta: float,
        idempotency_key: str,
        related_entry_id: str | None,
        reason: str,
        timestamp: str,
    ) -> LedgerEntry:
        sequence = self._sequence + 1
        prev_entry_id = self._last_entry_id
        entry_id = uuid.uuid4().hex
        if abs(balance_delta) <= EPS:
            balance_delta = 0.0
        entry_hash = _hash_payload(
            entry_id=entry_id,
            tenant_id=self._tenant_id,
            kind=kind,
            dimension=dimension,
            amount=amount,
            balance_delta=balance_delta,
            timestamp=timestamp,
            idempotency_key=idempotency_key,
            sequence=sequence,
            reason=reason,
            related_entry_id=related_entry_id,
            prev_entry_id=prev_entry_id,
        )
        entry = LedgerEntry(
            entry_id=entry_id,
            tenant_id=self._tenant_id,
            kind=kind,
            dimension=dimension,
            amount=amount,
            balance_delta=balance_delta,
            timestamp=timestamp,
            idempotency_key=idempotency_key,
            sequence=sequence,
            reason=reason,
            entry_hash=entry_hash,
            related_entry_id=related_entry_id,
            prev_entry_id=prev_entry_id,
        )
        limit = self._plan.limit_for(dimension)
        new_used = self._used[dimension] + entry.balance_delta
        if abs(new_used) <= EPS:
            new_used = 0.0
        if new_used < -EPS:
            raise InvariantViolation(
                "NEGATIVE_BALANCE", f"{dimension} 余额将被扣成负数（{new_used}），严格拒绝"
            )
        if new_used < 0:
            new_used = 0.0
        if new_used > limit + EPS:
            raise InvariantViolation(
                "BALANCE_EXCEEDS_LIMIT", f"{dimension} 余额 {new_used} 超过上限 {limit}，严格拒绝"
            )
        if new_used > limit:
            new_used = limit
        self._entries.append(entry)
        self._by_id[entry.entry_id] = entry
        self._by_key[entry.idempotency_key] = entry
        self._used[dimension] = new_used
        self._last_entry_id = entry.entry_id
        self._sequence = sequence
        return entry

    def _metrics(
        self, dimension: str, used: float
    ) -> tuple[float, float, float, bool, bool, str | None]:
        limit = self._plan.limit_for(dimension)
        remaining = max(limit - used, 0.0)
        ratio = used / limit if limit > 0 else 0.0
        utilization = min(max(ratio, 0.0), HARD_LIMIT_THRESHOLD)
        soft = ratio >= SOFT_WARNING_THRESHOLD - EPS
        hard = ratio >= HARD_LIMIT_THRESHOLD - EPS
        warning = QUOTA_SOFT_WARNING_CODE if soft else None
        return limit, remaining, utilization, soft, hard, warning

    def _result_from_entry(
        self,
        *,
        entry: LedgerEntry,
        operation: str,
        used_before: float,
        code: str,
        replayed: bool,
        message: str,
    ) -> LedgerResult:
        dimension = entry.dimension
        used_after = self._used[dimension]
        limit, remaining, utilization, soft, hard, warning = self._metrics(dimension, used_after)
        return LedgerResult(
            ok=True,
            code=code,
            http_status=LEDGER_HTTP_STATUS[code],
            operation=operation,
            tenant_id=self._tenant_id,
            idempotency_key=entry.idempotency_key,
            message=message,
            dimension=dimension,
            amount=entry.amount,
            used_before=max(used_before, 0.0),
            used_after=used_after,
            limit=limit,
            remaining=remaining,
            utilization=utilization,
            soft_warning=soft,
            hard_limit_reached=hard,
            warning_code=warning,
            replayed=replayed,
            entry=entry,
        )

    def _error_result(
        self,
        *,
        code: str,
        operation: str,
        idempotency_key: str,
        message: str,
        dimension: str = "",
        amount: float = 0.0,
        replayed: bool = False,
    ) -> LedgerResult:
        used_before = self._used[dimension] if dimension else 0.0
        if dimension:
            limit, remaining, utilization, soft, hard, warning = self._metrics(dimension, used_before)
        else:
            limit, remaining, utilization, soft, hard, warning = 0.0, 0.0, 0.0, False, False, None
        return LedgerResult(
            ok=False,
            code=code,
            http_status=LEDGER_HTTP_STATUS[code],
            operation=operation,
            tenant_id=self._tenant_id,
            idempotency_key=idempotency_key,
            message=message,
            dimension=dimension,
            amount=amount,
            used_before=used_before,
            used_after=used_before,
            limit=limit,
            remaining=remaining,
            utilization=utilization,
            soft_warning=soft,
            hard_limit_reached=hard,
            warning_code=warning,
            replayed=replayed,
            entry=None,
        )

    def _replay_result(self, entry: LedgerEntry, operation: str) -> LedgerResult:
        dimension = entry.dimension
        used_after = self._used[dimension]
        if entry.kind == ENTRY_KIND_RESERVE:
            used_before = max(used_after - entry.balance_delta, 0.0)
        else:
            used_before = max(used_after - entry.balance_delta, 0.0)
        return self._result_from_entry(
            entry=entry,
            operation=operation,
            used_before=used_before,
            code=LEDGER_IDEMPOTENCY_REPLAY,
            replayed=True,
            message=f"幂等重放：{entry.idempotency_key!r} 已记账（原分录 {entry.entry_id}），不重复扣减",
        )

    def _conflict_result(
        self, *, operation: str, dimension: str, amount: float, idempotency_key: str, existing: LedgerEntry
    ) -> LedgerResult:
        return self._error_result(
            code=LEDGER_IDEMPOTENCY_CONFLICT,
            operation=operation,
            idempotency_key=idempotency_key,
            message=(
                f"幂等键 {idempotency_key!r} 已被 {existing.kind} 分录 {existing.entry_id} 占用"
                f"（{existing.dimension} x {existing.amount}），本次 {operation}（{dimension} x {amount}）拒绝为 409 冲突"
            ),
            dimension=dimension,
            amount=amount,
            replayed=True,
        )

    # ------------------------------ 预占 reserve ---------------------------- #
    def reserve(
        self,
        dimension: str,
        amount: float,
        idempotency_key: str,
        *,
        reason: str = "",
    ) -> LedgerResult:
        """预占配额：幂等重放 / 409 冲突 / 超限硬拒 429 / 80% 软告警 / 并发不扣负。"""
        dim = _require_dimension(dimension)
        amt = _require_number(amount, "amount", strictly_positive=True)
        key = _require_idempotency_key(idempotency_key)
        rsn = _check_reason(reason) or "reserved"
        with self._lock:
            existing = self._by_key.get(key)
            if existing is not None:
                if (
                    existing.kind == ENTRY_KIND_RESERVE
                    and existing.dimension == dim
                    and abs(existing.amount - amt) <= EPS
                ):
                    return self._replay_result(existing, "reserve")
                return self._conflict_result(
                    operation="reserve", dimension=dim, amount=amt, idempotency_key=key, existing=existing
                )
            used_before = self._used[dim]
            limit = self._plan.limit_for(dim)
            if used_before + amt > limit + EPS:
                return self._error_result(
                    code=LEDGER_QUOTA_EXCEEDED,
                    operation="reserve",
                    idempotency_key=key,
                    message=(
                        f"配额不足：{dim} 已用 {used_before:g} + 本次 {amt:g} > 上限 {limit:g}"
                        f"（{self._plan.tier} 档）；严格拒绝，不超额扣费"
                    ),
                    dimension=dim,
                    amount=amt,
                )
            ts = self._now()
            entry = self._append(
                kind=ENTRY_KIND_RESERVE,
                dimension=dim,
                amount=amt,
                balance_delta=amt,
                idempotency_key=key,
                related_entry_id=None,
                reason=rsn,
                timestamp=ts,
            )
            used_after = self._used[dim]
            limit2, remaining, utilization, soft, hard, warning = self._metrics(dim, used_after)
            message = f"已预占 {amt:g} {dim}（{used_before:g} -> {used_after:g} / 上限 {limit2:g}）"
            if hard:
                message += "；已达 100% 硬上限，后续请求将返回 429 QUOTA_EXCEEDED"
            elif soft:
                message += "；已进入 80% 软告警区"
            return self._result_from_entry(
                entry=entry,
                operation="reserve",
                used_before=used_before,
                code=LEDGER_OK,
                replayed=False,
                message=message,
            )

    # ------------------------------ 结算 settle ----------------------------- #
    def settle(
        self,
        reserve_entry_id: str,
        actual: float,
        idempotency_key: str,
        *,
        reason: str = "",
        allow_delta_from_available: bool = False,
    ) -> LedgerResult:
        """按实际消耗结算预占（多退少补；实际 > 预占默认拒绝隐式透支）。"""
        rid = _require_id(reserve_entry_id, "reserve_entry_id")
        act = _require_number(actual, "actual", allow_zero=True)
        key = _require_idempotency_key(idempotency_key)
        rsn = _check_reason(reason) or "settled"
        if not isinstance(allow_delta_from_available, bool):
            raise InvariantViolation(
                "INVALID_SETTLE_FLAG", "allow_delta_from_available 必须是 bool"
            )
        with self._lock:
            existing = self._by_key.get(key)
            if existing is not None:
                if (
                    existing.kind == ENTRY_KIND_SETTLE
                    and existing.related_entry_id == rid
                    and abs(existing.amount - act) <= EPS
                ):
                    return self._replay_result(existing, "settle")
                return self._conflict_result(
                    operation="settle",
                    dimension=existing.dimension,
                    amount=act,
                    idempotency_key=key,
                    existing=existing,
                )
            reserve_entry = self._by_id.get(rid)
            if reserve_entry is None:
                return self._error_result(
                    code=LEDGER_ENTRY_NOT_FOUND,
                    operation="settle",
                    idempotency_key=key,
                    message=f"找不到预占分录 {rid!r}，无法结算",
                    amount=act,
                )
            dim = reserve_entry.dimension
            if reserve_entry.kind != ENTRY_KIND_RESERVE:
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="settle",
                    idempotency_key=key,
                    message=f"分录 {rid!r} 是 {reserve_entry.kind}，只能对 reserve 分录结算",
                    dimension=dim,
                    amount=act,
                )
            if rid in self._release_by_reserve:
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="settle",
                    idempotency_key=key,
                    message=f"预占 {rid!r} 已被释放，不能再结算",
                    dimension=dim,
                    amount=act,
                )
            if rid in self._settle_by_reserve:
                done = self._settle_by_reserve[rid]
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="settle",
                    idempotency_key=key,
                    message=f"预占 {rid!r} 已结算过（分录 {done.entry_id}），不得重复结算",
                    dimension=dim,
                    amount=act,
                )
            reserved = reserve_entry.amount
            diff = act - reserved
            delta = 0.0 if abs(diff) <= EPS else diff
            used_before = self._used[dim]
            limit = self._plan.limit_for(dim)
            if delta > 0:
                if not allow_delta_from_available:
                    return self._error_result(
                        code=LEDGER_OVERDRAFT_NOT_ALLOWED,
                        operation="settle",
                        idempotency_key=key,
                        message=(
                            f"实际消耗 {act:g} > 预占 {reserved:g}（需补扣 {delta:g} {dim}）："
                            "拒绝隐式超额透支；如确需按可用余额补扣，请显式 allow_delta_from_available=True"
                        ),
                        dimension=dim,
                        amount=act,
                    )
                if used_before + delta > limit + EPS:
                    return self._error_result(
                        code=LEDGER_QUOTA_EXCEEDED,
                        operation="settle",
                        idempotency_key=key,
                        message=(
                            f"补扣 {delta:g} {dim} 后余额将超过上限 {limit:g}"
                            f"（已用 {used_before:g}，可用 {max(limit - used_before, 0.0):g}）；"
                            "严格拒绝，不扣负"
                        ),
                        dimension=dim,
                        amount=act,
                    )
            ts = self._now()
            entry = self._append(
                kind=ENTRY_KIND_SETTLE,
                dimension=dim,
                amount=act,
                balance_delta=delta,
                idempotency_key=key,
                related_entry_id=rid,
                reason=rsn,
                timestamp=ts,
            )
            self._settle_by_reserve[rid] = entry
            used_after = self._used[dim]
            if delta < 0:
                detail = f"自动释放差额 {-delta:g}"
            elif delta > 0:
                detail = f"按可用余额补扣 {delta:g}"
            else:
                detail = "与预占一致，无差额"
            return self._result_from_entry(
                entry=entry,
                operation="settle",
                used_before=used_before,
                code=LEDGER_OK,
                replayed=False,
                message=(
                    f"已结算：预占 {reserved:g} -> 实际 {act:g} {dim}（{detail}；"
                    f"已用 {used_before:g} -> {used_after:g} / 上限 {limit:g}）"
                ),
            )

    # ------------------------------ 释放 release ---------------------------- #
    def release(
        self,
        reserve_entry_id: str,
        idempotency_key: str,
        *,
        reason: str = "",
    ) -> LedgerResult:
        """任务失败 / 取消时全额释放未结算的预占；幂等（重复释放不重复返还）。"""
        rid = _require_id(reserve_entry_id, "reserve_entry_id")
        key = _require_idempotency_key(idempotency_key)
        rsn = _check_reason(reason) or "released"
        with self._lock:
            existing = self._by_key.get(key)
            if existing is not None:
                if existing.kind == ENTRY_KIND_RELEASE and existing.related_entry_id == rid:
                    return self._replay_result(existing, "release")
                return self._conflict_result(
                    operation="release",
                    dimension=existing.dimension,
                    amount=existing.amount,
                    idempotency_key=key,
                    existing=existing,
                )
            reserve_entry = self._by_id.get(rid)
            if reserve_entry is None:
                return self._error_result(
                    code=LEDGER_ENTRY_NOT_FOUND,
                    operation="release",
                    idempotency_key=key,
                    message=f"找不到预占分录 {rid!r}，无法释放",
                )
            dim = reserve_entry.dimension
            if reserve_entry.kind != ENTRY_KIND_RESERVE:
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="release",
                    idempotency_key=key,
                    message=f"分录 {rid!r} 是 {reserve_entry.kind}，只能释放 reserve 分录",
                    dimension=dim,
                )
            prior_release = self._release_by_reserve.get(rid)
            if prior_release is not None:
                return self._result_from_entry(
                    entry=prior_release,
                    operation="release",
                    used_before=self._used[dim],
                    code=LEDGER_ALREADY_RELEASED,
                    replayed=True,
                    message=(
                        f"预占 {rid!r} 已释放过（分录 {prior_release.entry_id}）；幂等返回，不重复返还"
                    ),
                )
            if rid in self._settle_by_reserve:
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="release",
                    idempotency_key=key,
                    message=f"预占 {rid!r} 已结算，不能按失败释放（如需撤销请对结算分录做冲正 reverse）",
                    dimension=dim,
                )
            used_before = self._used[dim]
            ts = self._now()
            entry = self._append(
                kind=ENTRY_KIND_RELEASE,
                dimension=dim,
                amount=reserve_entry.amount,
                balance_delta=-reserve_entry.amount,
                idempotency_key=key,
                related_entry_id=rid,
                reason=rsn,
                timestamp=ts,
            )
            self._release_by_reserve[rid] = entry
            used_after = self._used[dim]
            return self._result_from_entry(
                entry=entry,
                operation="release",
                used_before=used_before,
                code=LEDGER_OK,
                replayed=False,
                message=(
                    f"已释放预占 {reserve_entry.amount:g} {dim}（{used_before:g} -> {used_after:g}）"
                ),
            )

    # ------------------------------ 冲正 reverse ---------------------------- #
    def reverse(
        self,
        settle_entry_id: str,
        idempotency_key: str,
        *,
        reason: str,
    ) -> LedgerResult:
        """对已结算分录做审计可追溯冲正：只追加反向分录，不删除历史行；防二次冲正。"""
        sid = _require_id(settle_entry_id, "settle_entry_id")
        key = _require_idempotency_key(idempotency_key)
        rsn = _check_reason(reason, required=True)
        with self._lock:
            existing = self._by_key.get(key)
            if existing is not None:
                if existing.kind == ENTRY_KIND_REVERSE and existing.related_entry_id == sid:
                    return self._replay_result(existing, "reverse")
                return self._conflict_result(
                    operation="reverse",
                    dimension=existing.dimension,
                    amount=existing.amount,
                    idempotency_key=key,
                    existing=existing,
                )
            settle_entry = self._by_id.get(sid)
            if settle_entry is None:
                return self._error_result(
                    code=LEDGER_ENTRY_NOT_FOUND,
                    operation="reverse",
                    idempotency_key=key,
                    message=f"找不到结算分录 {sid!r}，无法冲正",
                )
            dim = settle_entry.dimension
            if settle_entry.kind != ENTRY_KIND_SETTLE:
                return self._error_result(
                    code=LEDGER_INVALID_STATE,
                    operation="reverse",
                    idempotency_key=key,
                    message=f"分录 {sid!r} 是 {settle_entry.kind}，只能对已结算（settle）分录冲正",
                    dimension=dim,
                    amount=settle_entry.amount,
                )
            prior_reverse = self._reverse_by_settle.get(sid)
            if prior_reverse is not None:
                return self._error_result(
                    code=LEDGER_ALREADY_REVERSED,
                    operation="reverse",
                    idempotency_key=key,
                    message=f"结算分录 {sid!r} 已被冲正过（反向分录 {prior_reverse.entry_id}），拒绝二次冲正",
                    dimension=dim,
                    amount=settle_entry.amount,
                )
            used_before = self._used[dim]
            ts = self._now()
            entry = self._append(
                kind=ENTRY_KIND_REVERSE,
                dimension=dim,
                amount=settle_entry.amount,
                balance_delta=-settle_entry.amount,
                idempotency_key=key,
                related_entry_id=sid,
                reason=rsn,
                timestamp=ts,
            )
            self._reverse_by_settle[sid] = entry
            used_after = self._used[dim]
            return self._result_from_entry(
                entry=entry,
                operation="reverse",
                used_before=used_before,
                code=LEDGER_OK,
                replayed=False,
                message=(
                    f"已冲正结算分录 {sid!r}：追加反向分录 {entry.entry_id}，冲回 {settle_entry.amount:g} {dim}"
                    f"（已用 {used_before:g} -> {used_after:g}）；历史行保留"
                ),
            )

    # ------------------------------ 不变量审计 ------------------------------ #
    def verify_invariants(self) -> tuple[str, ...]:
        """审计账本不变量；返回违规码元组（空元组 = 全部成立）。"""
        with self._lock:
            violations: list[str] = []
            limit_cache = {dim: self._plan.limit_for(dim) for dim in QUOTA_DIMENSIONS}
            replayed = {dim: 0.0 for dim in QUOTA_DIMENSIONS}
            seen_keys: set[str] = set()
            prev_id: str | None = None
            expected_seq = 1
            arrange: dict[str, list[LedgerEntry]] = {"reserve": [], "settle": [], "release": [], "reverse": []}
            for entry in self._entries:
                arrange[entry.kind].append(entry)
                # 租户一致
                if entry.tenant_id != self._tenant_id:
                    violations.append(f"TENANT_MISMATCH:{entry.entry_id}")
                # 幂等键唯一
                if entry.idempotency_key in seen_keys:
                    violations.append(f"DUPLICATE_IDEMPOTENCY_KEY:{entry.idempotency_key}")
                seen_keys.add(entry.idempotency_key)
                # 审计链：sequence 连续 + prev_entry_id 链 + entry_hash 哈希链
                if entry.sequence != expected_seq:
                    violations.append(f"AUDIT_CHAIN_BROKEN:{entry.entry_id}")
                if entry.prev_entry_id != prev_id:
                    violations.append(f"AUDIT_CHAIN_BROKEN_PREV:{entry.entry_id}")
                try:
                    recomputed = _compute_entry_hash(entry)
                except Exception:
                    recomputed = ""
                if entry.entry_hash != recomputed:
                    violations.append(f"AUDIT_HASH_MISMATCH:{entry.entry_id}")
                prev_id = entry.entry_id
                expected_seq += 1
                # 流水重放余额（逐笔前缀）
                replayed[entry.dimension] += entry.balance_delta
                if replayed[entry.dimension] < -EPS:
                    violations.append(f"PREFIX_NEGATIVE_BALANCE:{entry.entry_id}")
                if replayed[entry.dimension] > limit_cache[entry.dimension] + EPS:
                    violations.append(f"PREFIX_EXCEEDS_LIMIT:{entry.entry_id}")
                # 索引一致
                if self._by_id.get(entry.entry_id) is not entry:
                    violations.append(f"ENTRY_INDEX_MISMATCH:{entry.entry_id}")
                if self._by_key.get(entry.idempotency_key) is not entry:
                    violations.append(f"IDEMPOTENCY_INDEX_MISMATCH:{entry.entry_id}")
            # 重放余额 == 当前汇总余额；无负余额 / 无负可用余额
            for dim in QUOTA_DIMENSIONS:
                current = self._used.get(dim, 0.0)
                if not _close(current, replayed[dim]):
                    violations.append(f"BALANCE_MISMATCH:{dim}")
                if current < -EPS:
                    violations.append(f"NEGATIVE_BALANCE:{dim}")
                if limit_cache[dim] - current < -EPS:
                    violations.append(f"NEGATIVE_AVAILABLE_BALANCE:{dim}")
                if current > limit_cache[dim] + EPS:
                    violations.append(f"BALANCE_EXCEEDS_LIMIT:{dim}")
            # 孤立 / 重复 / 错配的关联分录
            by_id = self._by_id
            reserve_settles: dict[str, list[LedgerEntry]] = {}
            reserve_releases: dict[str, list[LedgerEntry]] = {}
            settle_reverses: dict[str, list[LedgerEntry]] = {}
            for entry in arrange["reserve"]:
                if entry.related_entry_id is not None:
                    violations.append(f"RESERVE_WITH_RELATED:{entry.entry_id}")
                if not _close(entry.balance_delta, entry.amount):
                    violations.append(f"RESERVE_DELTA_MISMATCH:{entry.entry_id}")
            for entry in arrange["settle"]:
                target = by_id.get(entry.related_entry_id or "")
                if target is None:
                    violations.append(f"ORPHAN_SETTLE:{entry.entry_id}")
                    continue
                if target.kind != ENTRY_KIND_RESERVE:
                    violations.append(f"INVALID_SETTLE_TARGET:{entry.entry_id}")
                    continue
                reserve_settles.setdefault(target.entry_id, []).append(entry)
                if not _close(entry.balance_delta, entry.amount - target.amount):
                    violations.append(f"SETTLE_DELTA_MISMATCH:{entry.entry_id}")
            for entry in arrange["release"]:
                target = by_id.get(entry.related_entry_id or "")
                if target is None:
                    violations.append(f"ORPHAN_RELEASE:{entry.entry_id}")
                    continue
                if target.kind != ENTRY_KIND_RESERVE:
                    violations.append(f"INVALID_RELEASE_TARGET:{entry.entry_id}")
                    continue
                reserve_releases.setdefault(target.entry_id, []).append(entry)
                if not _close(entry.amount, target.amount) or not _close(entry.balance_delta, -target.amount):
                    violations.append(f"RELEASE_AMOUNT_MISMATCH:{entry.entry_id}")
            for entry in arrange["reverse"]:
                target = by_id.get(entry.related_entry_id or "")
                if target is None:
                    violations.append(f"ORPHAN_REVERSE:{entry.entry_id}")
                    continue
                if target.kind != ENTRY_KIND_SETTLE:
                    violations.append(f"INVALID_REVERSE_TARGET:{entry.entry_id}")
                    continue
                settle_reverses.setdefault(target.entry_id, []).append(entry)
                if not _close(entry.amount, target.amount) or not _close(entry.balance_delta, -target.amount):
                    violations.append(f"REVERSE_AMOUNT_MISMATCH:{entry.entry_id}")
            for reserve in arrange["reserve"]:
                settles = reserve_settles.get(reserve.entry_id, [])
                releases = reserve_releases.get(reserve.entry_id, [])
                if len(settles) > 1:
                    violations.append(f"MULTIPLE_SETTLES:{reserve.entry_id}")
                if len(releases) > 1:
                    violations.append(f"MULTIPLE_RELEASES:{reserve.entry_id}")
                if settles and releases:
                    violations.append(f"CONFLICTING_SETTLE_RELEASE:{reserve.entry_id}")
            for settle in arrange["settle"]:
                if len(settle_reverses.get(settle.entry_id, [])) > 1:
                    violations.append(f"MULTIPLE_REVERSES:{settle.entry_id}")
            return tuple(violations)


# --------------------------------------------------------------------------- #
# v1.1 增补 Schema 辅助（本地文件读取，无网络）
# --------------------------------------------------------------------------- #
def cloud_contract_v1_1_schema_path() -> Path:
    return Path(__file__).resolve().parents[2] / CLOUD_CONTRACT_V1_1_SCHEMA_RELPATH


def load_cloud_contract_v1_1_schema() -> dict[str, Any]:
    path = cloud_contract_v1_1_schema_path()
    if not path.exists():
        raise InvariantViolation("CONTRACT_SCHEMA_MISSING", f"找不到 v1.1 云端契约 Schema：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def contract_v1_1_envelope(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind not in CONTRACT_V1_1_KINDS:
        raise InvariantViolation(
            "UNKNOWN_CONTRACT_KIND", f"未知 v1.1 契约 kind {kind!r}；允许 {sorted(CONTRACT_V1_1_KINDS)}"
        )
    return {"schema_version": CLOUD_CONTRACT_V1_1_VERSION, "kind": kind, "payload": dict(payload)}


def validate_cloud_v1_1_document(
    kind: str, payload: Mapping[str, Any], schema: dict[str, Any] | None = None
) -> list[str]:
    """用本地轻量 JSON Schema 校验器检查 v1.1 信封 + payload；返回错误列表（空 = 通过）。"""
    from ais.spec.schema import lightweight_validate  # 本地纯函数，无网络

    schema = schema or load_cloud_contract_v1_1_schema()
    envelope = contract_v1_1_envelope(kind, payload)
    return lightweight_validate(envelope, schema, schema, "$")


__all__ = [
    "CLOUD_CONTRACT_V1_1_SCHEMA_RELPATH",
    "CLOUD_CONTRACT_V1_1_VERSION",
    "CONTRACT_V1_1_KINDS",
    "ENTRY_KIND_RELEASE",
    "ENTRY_KIND_RESERVE",
    "ENTRY_KIND_REVERSE",
    "ENTRY_KIND_SETTLE",
    "LEDGER_ALREADY_RELEASED",
    "LEDGER_ALREADY_REVERSED",
    "LEDGER_CODES",
    "LEDGER_ENTRY_KINDS",
    "LEDGER_ENTRY_NOT_FOUND",
    "LEDGER_HTTP_STATUS",
    "LEDGER_IDEMPOTENCY_CONFLICT",
    "LEDGER_IDEMPOTENCY_REPLAY",
    "LEDGER_INVALID_STATE",
    "LEDGER_OK",
    "LEDGER_OVERDRAFT_NOT_ALLOWED",
    "LEDGER_QUOTA_EXCEEDED",
    "LedgerEntry",
    "LedgerResult",
    "QuotaLedger",
    "cloud_contract_v1_1_schema_path",
    "contract_v1_1_envelope",
    "load_cloud_contract_v1_1_schema",
    "validate_cloud_v1_1_document",
]
