"""Phase 5 第一棒：配额与计费口径（Quota & Metering）—— 纯函数草案。

设计口径（与 ``docs/PHASE5_CLOUD_BLUEPRINT.md`` §3 一致）
----------------------------------------------------------
* ``check_and_reserve_quota(plan, current_usage, requested, idempotency_key)`` 是纯函数：
  **不写数据库、不发网络请求、不读时钟之外的任何外部状态**；输入不可变，输出一个
  ``QuotaDecision``，调用方用 ``UsageState.apply(decision)`` 把结果落进下一份状态。
* **幂等防重扣**：同一 ``idempotency_key`` 重放时，不再扣减、不再新增账本条目，
  直接返回原决策的余额（``code="IDEMPOTENCY_REPLAY"``）；同一 key 但维度 / 金额不同
  → 严格拒绝 ``IDEMPOTENCY_CONFLICT``（HTTP 409），绝不「按新请求再扣一次」。
* **软告警 80%**：预留后利用率 ≥ 80% → ``soft_warning=True`` 且
  ``warning_code="QUOTA_SOFT_WARNING_80"``（响应头 / 通知留痕，但请求仍成功）。
* **硬限流 100%**：若 ``used + requested > limit``（即会越过上限）→ 严格拒绝，
  ``allowed=False``、``code="QUOTA_EXCEEDED"``、``http_status=429``；不扣减、余额不变。
  已达到 100% 后的任何正请求同样 429。
* **绝不默认超额扣费**：``overage_billing`` 永远是 ``False``（模型层禁止置 True）；
  超出即拒绝，不存在「先用后付 / 自动超额」路径；超额计费只能来自 Enterprise 单独签约。
* **不允许负余额**：``used_before / used_after / remaining`` 均强制 ≥ 0，负值直接抛
  ``InvariantViolation("NEGATIVE_BALANCE")``。
* 数值容差 ``EPS = 1e-9`` 仅用于吸收 IEEE-754 浮点噪声（如 0.1 + 0.2），不放松上限。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Mapping

from ais.cloud.models import (
    EPS,
    QUOTA_DIMENSIONS,
    CrossTenantAccessError,
    InvariantViolation,
    QuotaLedgerEntry,
    QuotaPlan,
    UsageState,
    _require_id,
    _require_idempotency_key,
    _require_number,
    _require_nonneg,
)

#: 软告警阈值（80%）。
SOFT_WARNING_THRESHOLD = 0.80
#: 硬限流阈值（100%）。
HARD_LIMIT_THRESHOLD = 1.00
QUOTA_SOFT_WARNING_CODE = "QUOTA_SOFT_WARNING_80"

QUOTA_OK = "OK"
QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
QUOTA_IDEMPOTENCY_REPLAY = "IDEMPOTENCY_REPLAY"
QUOTA_IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"

QUOTA_CODES: tuple[str, ...] = (
    QUOTA_OK,
    QUOTA_EXCEEDED,
    QUOTA_IDEMPOTENCY_REPLAY,
    QUOTA_IDEMPOTENCY_CONFLICT,
)

#: 决策码 → HTTP 状态码（429 用于硬限流；409 用于幂等键冲突；重放沿用原结果 200 / 429）。
QUOTA_HTTP_STATUS: dict[str, int] = {
    QUOTA_OK: 200,
    QUOTA_IDEMPOTENCY_REPLAY: 200,
    QUOTA_EXCEEDED: 429,
    QUOTA_IDEMPOTENCY_CONFLICT: 409,
}


# --------------------------------------------------------------------------- #
# 请求
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuotaRequest:
    dimension: str
    amount: float

    def __post_init__(self) -> None:
        if self.dimension not in QUOTA_DIMENSIONS:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {self.dimension!r}；允许 {QUOTA_DIMENSIONS}")
        amt = _require_number(self.amount, "amount", strictly_positive=True)
        object.__setattr__(self, "amount", amt)

    def to_dict(self) -> dict[str, Any]:
        return {"dimension": self.dimension, "amount": self.amount}


# --------------------------------------------------------------------------- #
# 决策
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuotaDecision:
    allowed: bool
    code: str
    http_status: int
    tenant_id: str
    dimension: str
    requested: float
    used_before: float
    used_after: float
    limit: float
    remaining: float
    utilization: float
    soft_warning: bool
    hard_limit_reached: bool
    overage_billing: bool
    replayed: bool
    idempotency_key: str
    message: str = ""
    warning_code: str | None = None
    ledger_entry: QuotaLedgerEntry | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise InvariantViolation("INVALID_DECISION", "allowed 必须是 bool")
        if self.code not in QUOTA_CODES:
            raise InvariantViolation("INVALID_DECISION", f"未知决策码 {self.code!r}")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if self.dimension not in QUOTA_DIMENSIONS:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {self.dimension!r}")
        requested = _require_number(self.requested, "requested", strictly_positive=True)
        used_before = _require_nonneg(self.used_before, "used_before")
        used_after = _require_nonneg(self.used_after, "used_after")
        limit = _require_number(self.limit, "limit", strictly_positive=True)
        remaining = _require_nonneg(self.remaining, "remaining")
        utilization = _require_nonneg(self.utilization, "utilization")
        object.__setattr__(self, "requested", requested)
        object.__setattr__(self, "used_before", used_before)
        object.__setattr__(self, "used_after", used_after)
        object.__setattr__(self, "limit", limit)
        object.__setattr__(self, "remaining", remaining)
        object.__setattr__(self, "utilization", utilization)
        if self.overage_billing is not False:
            raise InvariantViolation("OVERAGE_BILLING_FORBIDDEN", "绝不默认超额扣费：overage_billing 永远为 False")
        if not isinstance(self.soft_warning, bool) or not isinstance(self.hard_limit_reached, bool):
            raise InvariantViolation("INVALID_DECISION", "soft_warning / hard_limit_reached 必须是 bool")
        if self.allowed and self.code not in (QUOTA_OK, QUOTA_IDEMPOTENCY_REPLAY):
            raise InvariantViolation("INCONSISTENT_DECISION", f"allowed=True 不能配 code={self.code}")
        if not self.allowed and self.code in (QUOTA_OK, QUOTA_IDEMPOTENCY_REPLAY):
            raise InvariantViolation("INCONSISTENT_DECISION", f"allowed=False 不能配 code={self.code}")
        if self.http_status != QUOTA_HTTP_STATUS[self.code]:
            raise InvariantViolation(
                "INCONSISTENT_DECISION",
                f"code={self.code} 必须配 http_status={QUOTA_HTTP_STATUS[self.code]}，收到 {self.http_status}",
            )
        if utilization > HARD_LIMIT_THRESHOLD + 1e-6:
            raise InvariantViolation("INCONSISTENT_DECISION", f"utilization={utilization} 不得超过 1.0")
        if self.warning_code is not None and self.warning_code != QUOTA_SOFT_WARNING_CODE:
            raise InvariantViolation("INVALID_DECISION", f"未知 warning_code {self.warning_code!r}")
        _require_idempotency_key(self.idempotency_key)
        if self.ledger_entry is not None:
            if not isinstance(self.ledger_entry, QuotaLedgerEntry):
                raise InvariantViolation("INVALID_DECISION", "ledger_entry 必须是 QuotaLedgerEntry 或 None")
            if self.ledger_entry.tenant_id != self.tenant_id:
                raise CrossTenantAccessError("CROSS_TENANT_DENIED", "决策与其账本条目租户不一致")

    def to_dict(self) -> dict[str, Any]:
        """JSON 可序列化（与 ``cloud_contract.v1.schema.json#/$defs/QuotaDecision`` 对齐）。"""
        out: dict[str, Any] = {
            "allowed": self.allowed,
            "code": self.code,
            "http_status": self.http_status,
            "tenant_id": self.tenant_id,
            "dimension": self.dimension,
            "requested": self.requested,
            "used_before": self.used_before,
            "used_after": self.used_after,
            "limit": self.limit,
            "remaining": self.remaining,
            "utilization": self.utilization,
            "soft_warning": self.soft_warning,
            "hard_limit_reached": self.hard_limit_reached,
            "overage_billing": self.overage_billing,
            "replayed": self.replayed,
            "idempotency_key": self.idempotency_key,
            "message": self.message,
        }
        if self.warning_code is not None:
            out["warning_code"] = self.warning_code
        if self.ledger_entry is not None:
            out["ledger_entry"] = self.ledger_entry.to_dict()
        return out

    def to_error_envelope(self) -> dict[str, Any] | None:
        """拒绝时给出 HTTP 429 / 409 错误信封（与 Schema ``QuotaErrorEnvelope`` 对齐）；允许时返回 None。"""
        if self.allowed:
            return None
        return {
            "error": {
                "code": self.code,
                "http_status": self.http_status,
                "message": self.message,
                "tenant_id": self.tenant_id,
                "dimension": self.dimension,
                "requested": self.requested,
                "remaining": self.remaining,
                "limit": self.limit,
                "idempotency_key": self.idempotency_key,
            }
        }


# --------------------------------------------------------------------------- #
# 核心纯函数
# --------------------------------------------------------------------------- #
def _resolve_request(
    requested: QuotaRequest | Mapping[str, Any] | float | int,
    dimension: str | None,
) -> QuotaRequest:
    if isinstance(requested, QuotaRequest):
        req = requested
    elif isinstance(requested, Mapping):
        if set(requested.keys()) != {"dimension", "amount"}:
            raise InvariantViolation("INVALID_REQUEST", "requested 映射必须恰好含 dimension 与 amount 两个键")
        req = QuotaRequest(requested["dimension"], requested["amount"])
    elif isinstance(requested, (int, float)) and not isinstance(requested, bool):
        if dimension is None:
            raise InvariantViolation("DIMENSION_REQUIRED", "requested 为数值时必须提供 dimension")
        req = QuotaRequest(dimension, requested)
    else:
        raise InvariantViolation("INVALID_REQUEST", f"requested 必须是 QuotaRequest / 映射 / 数值，收到 {requested!r}")
    if dimension is not None and req.dimension != dimension:
        raise InvariantViolation(
            "DIMENSION_MISMATCH",
            f"requested.dimension={req.dimension!r} 与显式参数 dimension={dimension!r} 不一致",
        )
    return req


def _resolve_usage(
    current_usage: UsageState | Mapping[str, float],
    tenant_id: str | None,
) -> tuple[str, dict[str, float], tuple[QuotaLedgerEntry, ...]]:
    if isinstance(current_usage, UsageState):
        if tenant_id is not None:
            if tenant_id != current_usage.tenant_id:
                raise CrossTenantAccessError(
                    "CROSS_TENANT_DENIED",
                    f"tenant_id={tenant_id!r} 与 UsageState.tenant_id={current_usage.tenant_id!r} 不一致",
                )
        return current_usage.tenant_id, dict(current_usage.used), current_usage.ledger
    if isinstance(current_usage, Mapping):
        if tenant_id is None:
            raise InvariantViolation(
                "TENANT_ID_REQUIRED",
                "current_usage 为纯用量映射时必须显式提供 tenant_id（fail-closed，否则无法记账 / 审计）",
            )
        _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        used: dict[str, float] = {}
        for dim, val in current_usage.items():
            if dim not in QUOTA_DIMENSIONS:
                raise InvariantViolation("UNKNOWN_DIMENSION", f"current_usage 含未知计费维度 {dim!r}")
            used[dim] = _require_nonneg(val, f"current_usage.{dim}")
        return tenant_id, used, ()
    raise InvariantViolation("INVALID_USAGE", f"current_usage 必须是 UsageState 或用量映射，收到 {type(current_usage).__name__}")


def check_and_reserve_quota(
    plan: QuotaPlan,
    current_usage: UsageState | Mapping[str, float],
    requested: QuotaRequest | Mapping[str, Any] | float | int,
    idempotency_key: str,
    *,
    tenant_id: str | None = None,
    dimension: str | None = None,
) -> QuotaDecision:
    """检查配额并预留（纯函数；幂等；软告警 80%；硬限流 100% 返 429；不扣负）。

    参数
    ----
    plan : ``QuotaPlan``（四档草案见 ``DRAFT_PLANS``）。
    current_usage : ``UsageState``（推荐：带租户 id、已用量与幂等账本）；或纯用量映射
        ``{维度: 已用量}``（此时必须显式给 ``tenant_id``）。
    requested : ``QuotaRequest``；或 ``{"dimension": ..., "amount": ...}``；或正数
        （同时给 ``dimension=...``）。
    idempotency_key : 1–128 个非控制字符；同一 key 重放不重扣，同 key 不同请求 409。
    tenant_id / dimension : 可选关键字参数，见上。
    """
    if not isinstance(plan, QuotaPlan):
        raise InvariantViolation("INVALID_PLAN", f"plan 必须是 QuotaPlan，收到 {type(plan).__name__}")
    key = _require_idempotency_key(idempotency_key)
    tenant, used, ledger = _resolve_usage(current_usage, tenant_id)
    req = _resolve_request(requested, dimension)
    limit = plan.limit_for(req.dimension)
    used_before = float(used.get(req.dimension, 0.0))

    # ---- 幂等重放 / 冲突（先于任何扣减判断） --------------------------------
    prior = next((e for e in ledger if e.idempotency_key == key), None)
    if prior is not None:
        if prior.tenant_id != tenant:
            raise CrossTenantAccessError(
                "CROSS_TENANT_DENIED",
                f"幂等键 {key!r} 的既有账本属于租户 {prior.tenant_id!r}，拒绝租户 {tenant!r} 复用",
            )
        same_request = prior.dimension == req.dimension and abs(prior.amount - req.amount) <= EPS
        if not same_request:
            return QuotaDecision(
                allowed=False,
                code=QUOTA_IDEMPOTENCY_CONFLICT,
                http_status=QUOTA_HTTP_STATUS[QUOTA_IDEMPOTENCY_CONFLICT],
                tenant_id=tenant,
                dimension=req.dimension,
                requested=req.amount,
                used_before=used_before,
                used_after=used_before,
                limit=limit,
                remaining=max(limit - used_before, 0.0),
                utilization=min(used_before / limit, HARD_LIMIT_THRESHOLD),
                soft_warning=(used_before / limit) >= SOFT_WARNING_THRESHOLD - EPS,
                hard_limit_reached=used_before >= limit - EPS,
                overage_billing=False,
                replayed=True,
                idempotency_key=key,
                message=(
                    f"幂等键 {key!r} 已被另一请求占用（{prior.dimension} x {prior.amount}），"
                    f"本次请求（{req.dimension} x {req.amount}）被拒为 IDEMPOTENCY_CONFLICT"
                ),
                warning_code=(
                    QUOTA_SOFT_WARNING_CODE if (used_before / limit) >= SOFT_WARNING_THRESHOLD - EPS else None
                ),
                ledger_entry=None,
            )
        if prior.outcome == "reserved":
            return QuotaDecision(
                allowed=True,
                code=QUOTA_IDEMPOTENCY_REPLAY,
                http_status=QUOTA_HTTP_STATUS[QUOTA_IDEMPOTENCY_REPLAY],
                tenant_id=tenant,
                dimension=req.dimension,
                requested=req.amount,
                used_before=prior.used_before,
                used_after=prior.used_after,
                limit=limit,
                remaining=max(limit - prior.used_after, 0.0),
                utilization=min(prior.used_after / limit, HARD_LIMIT_THRESHOLD),
                soft_warning=(prior.used_after / limit) >= SOFT_WARNING_THRESHOLD - EPS,
                hard_limit_reached=prior.used_after >= limit - EPS,
                overage_billing=False,
                replayed=True,
                idempotency_key=key,
                message=f"幂等重放：{key!r} 已预留，不重复扣减（原账本 {prior.entry_id}）",
                warning_code=(
                    QUOTA_SOFT_WARNING_CODE if (prior.used_after / limit) >= SOFT_WARNING_THRESHOLD - EPS else None
                ),
                ledger_entry=prior,
            )
        # 原结果是拒绝：幂等重放同一拒绝，不改变余额
        return QuotaDecision(
            allowed=False,
            code=QUOTA_EXCEEDED,
            http_status=QUOTA_HTTP_STATUS[QUOTA_EXCEEDED],
            tenant_id=tenant,
            dimension=req.dimension,
            requested=req.amount,
            used_before=prior.used_before,
            used_after=prior.used_after,
            limit=limit,
            remaining=max(limit - prior.used_after, 0.0),
            utilization=min(prior.used_after / limit, HARD_LIMIT_THRESHOLD),
            soft_warning=(prior.used_after / limit) >= SOFT_WARNING_THRESHOLD - EPS,
            hard_limit_reached=prior.used_after >= limit - EPS,
            overage_billing=False,
            replayed=True,
            idempotency_key=key,
            message=f"幂等重放：{key!r} 原已因配额不足被拒（原账本 {prior.entry_id}），维持拒绝",
            warning_code=(
                QUOTA_SOFT_WARNING_CODE if (prior.used_after / limit) >= SOFT_WARNING_THRESHOLD - EPS else None
            ),
            ledger_entry=prior,
        )

    # ---- 硬限流：used + requested 越过上限 → 严格拒绝，不扣减 ----------------
    projected = used_before + req.amount
    if projected > limit + EPS:
        entry = QuotaLedgerEntry(
            entry_id=uuid.uuid4().hex,
            tenant_id=tenant,
            plan_tier=plan.tier,
            dimension=req.dimension,
            amount=req.amount,
            used_before=used_before,
            used_after=used_before,
            outcome="rejected",
            code=QUOTA_EXCEEDED,
            idempotency_key=key,
        )
        ratio = used_before / limit
        return QuotaDecision(
            allowed=False,
            code=QUOTA_EXCEEDED,
            http_status=QUOTA_HTTP_STATUS[QUOTA_EXCEEDED],
            tenant_id=tenant,
            dimension=req.dimension,
            requested=req.amount,
            used_before=used_before,
            used_after=used_before,
            limit=limit,
            remaining=max(limit - used_before, 0.0),
            utilization=min(max(ratio, 0.0), HARD_LIMIT_THRESHOLD),
            soft_warning=ratio >= SOFT_WARNING_THRESHOLD - EPS,
            hard_limit_reached=used_before >= limit - EPS,
            overage_billing=False,
            replayed=False,
            idempotency_key=key,
            message=(
                f"配额不足：{req.dimension} 已用 {used_before:g} + 本次 {req.amount:g} > 上限 {limit:g}"
                f"（{plan.tier} 档）；严格拒绝，不超额扣费"
            ),
            warning_code=QUOTA_SOFT_WARNING_CODE if ratio >= SOFT_WARNING_THRESHOLD - EPS else None,
            ledger_entry=entry,
        )

    # ---- 预留成功（不超过上限） --------------------------------------------
    # 吸收浮点噪声：若 projected 只比 limit 大 EPS 以内，则夹到 limit，避免 utilization > 1。
    used_after = limit if projected > limit else projected
    ratio_after = used_after / limit
    soft_warning = ratio_after >= SOFT_WARNING_THRESHOLD - EPS
    hard_reached = ratio_after >= HARD_LIMIT_THRESHOLD - EPS
    entry = QuotaLedgerEntry(
        entry_id=uuid.uuid4().hex,
        tenant_id=tenant,
        plan_tier=plan.tier,
        dimension=req.dimension,
        amount=req.amount,
        used_before=used_before,
        used_after=used_after,
        outcome="reserved",
        code=QUOTA_OK,
        idempotency_key=key,
    )
    message = f"已预留 {req.amount:g} {req.dimension}（{used_before:g} -> {used_after:g} / 上限 {limit:g}）"
    if hard_reached:
        message += "；已达 100% 硬上限，后续请求将返回 429 QUOTA_EXCEEDED"
    elif soft_warning:
        message += "；已进入 80% 软告警区"
    return QuotaDecision(
        allowed=True,
        code=QUOTA_OK,
        http_status=QUOTA_HTTP_STATUS[QUOTA_OK],
        tenant_id=tenant,
        dimension=req.dimension,
        requested=req.amount,
        used_before=used_before,
        used_after=used_after,
        limit=limit,
        remaining=max(limit - used_after, 0.0),
        utilization=min(max(ratio_after, 0.0), HARD_LIMIT_THRESHOLD),
        soft_warning=soft_warning,
        hard_limit_reached=hard_reached,
        overage_billing=False,
        replayed=False,
        idempotency_key=key,
        message=message,
        warning_code=QUOTA_SOFT_WARNING_CODE if soft_warning else None,
        ledger_entry=entry,
    )


__all__ = [
    "HARD_LIMIT_THRESHOLD",
    "QUOTA_CODES",
    "QUOTA_EXCEEDED",
    "QUOTA_HTTP_STATUS",
    "QUOTA_IDEMPOTENCY_CONFLICT",
    "QUOTA_IDEMPOTENCY_REPLAY",
    "QUOTA_OK",
    "QUOTA_SOFT_WARNING_CODE",
    "QuotaDecision",
    "QuotaRequest",
    "SOFT_WARNING_THRESHOLD",
    "check_and_reserve_quota",
]
