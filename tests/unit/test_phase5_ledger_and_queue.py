"""Phase 5 第二棒：配额账本（预占 → 结算 → 冲正）与队列深化契约 —— 确定性单元测试。

覆盖（零外部网络调用、零真实云资源、零真实密钥、零 sleep 等待）：
  * QUOTA_LEDGER：预留幂等重放 / 409 冲突 / 80% 软告警 / 100% 硬拒 429 / 浮点噪声；
  * 结算：实际 == 预占 / < 预占（自动退差额）/ > 预占（默认拒绝隐式透支，显式
    allow_delta_from_available 且余额足够才补扣，不足 429 不扣负）；
  * 失败释放与重复释放幂等；对已结算分录冲正（追加反向分录、保留历史行、防二次冲正）；
  * 多线程并发抢占不扣负压力测试；流水重放余额 == 汇总余额等不变量审计（含篡改检测、
    孤立分录检测）；哈希审计链完整性；跨租户独立；
  * 队列：指数退避 + 抖动边界与非法输入；可重试 vs 不可重试错误码；不可重试错误直进
    DLQ；超 max_attempts 进 DLQ；DLQ inspect / requeue（重置租约 + 保留来源原因与审计）/
    discard（强制带原因）；注入时钟测幂等键 TTL 过期与历史代次；全七态取消语义；
    租约过期回收；
  * v1.1 增补 Schema（LedgerEntry / QueuePolicy / DeadLetterEntry / CancelTransition /
    IdempotencyRecord）：结构、全层级 additionalProperties:false、正例全过、负例全拦；
  * ais/cloud 纯 stdlib / 零网络 / 零 DB 导入 / 零 server.py 引用；v1 Schema 零破坏。
"""

from __future__ import annotations

import ast
import json
import socket
import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ais.cloud import (
    CANCELED,
    CANCEL_CONFLICT,
    CANCEL_NOT_REQUESTED,
    CANCEL_OUTCOME_CANCELED,
    CANCEL_OUTCOME_CONFLICT,
    CANCEL_OUTCOME_REQUESTED,
    CANCEL_REQUESTED,
    CANCEL_REQUESTED_CONFLICT,
    CLOUD_CONTRACT_V1_1_VERSION,
    COMPLETED,
    CONTRACT_V1_1_KINDS,
    DEAD_LETTERED,
    DEFAULT_NON_RETRYABLE_ERROR_CODES,
    DLQ_ALREADY_RESOLVED,
    DLQ_DISCARDED,
    DLQ_NOT_FOUND,
    DLQ_REQUEUED,
    DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED,
    DLQ_SOURCE_NON_RETRYABLE,
    DIM_MODEL_TOKENS,
    ENTRY_KIND_RELEASE,
    ENTRY_KIND_RESERVE,
    ENTRY_KIND_REVERSE,
    ENTRY_KIND_SETTLE,
    IDEMPOTENCY_CONFLICT,
    IDEMPOTENCY_EXPIRED_REENQUEUED,
    IDEMPOTENCY_NEW,
    IDEMPOTENCY_REPLAY,
    INVALID_QUEUE_STATE,
    JOB_NOT_FOUND,
    LEASED,
    LEASE_EXPIRED,
    LEASE_OWNER_MISMATCH,
    LEDGER_ALREADY_RELEASED,
    LEDGER_ALREADY_REVERSED,
    LEDGER_ENTRY_NOT_FOUND,
    LEDGER_IDEMPOTENCY_CONFLICT,
    LEDGER_IDEMPOTENCY_REPLAY,
    LEDGER_INVALID_STATE,
    LEDGER_OK,
    LEDGER_OVERDRAFT_NOT_ALLOWED,
    LEDGER_QUOTA_EXCEEDED,
    MAX_ATTEMPTS_EXCEEDED,
    NOT_YET_DUE,
    QUEUE_RESULT_HTTP,
    QUOTA_SOFT_WARNING_CODE,
    RETRY_SCHEDULED,
    STARTED,
    SUBMITTED,
    SUBMITTED_AFTER_EXPIRY,
    TIMED_OUT,
    CancelTransition,
    CrossTenantAccessError,
    DeadLetterEntry,
    DlqAuditRecord,
    IdempotencyRecord,
    IdempotencyStore,
    InvariantViolation,
    LedgerEntry,
    LedgerResult,
    QueueContract,
    QueueJob,
    QueuePolicy,
    QuotaLedger,
    QuotaPlan,
    cloud_contract_v1_1_schema_path,
    compute_retry_delay_s,
    fingerprint_params,
    is_retryable_error,
    load_cloud_contract_v1_1_schema,
    validate_cloud_v1_1_document,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CLOUD_PKG = REPO_ROOT / "ais" / "cloud"
TENANT = "tenant-a"
OTHER_TENANT = "tenant-b"
DIM = DIM_MODEL_TOKENS


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
def _plan(token_limit: float = 1000.0, **overrides: float) -> QuotaPlan:
    limits = {
        "sandbox_cpu_seconds": 600.0,
        "model_tokens": token_limit,
        "storage_gb_month": 100.0,
        "concurrent_jobs": 100.0,
        "exports": 1000.0,
    }
    limits.update(overrides)
    return QuotaPlan(tier="free", limits=limits, description="test plan")


class IsoClock:
    """注入给 QuotaLedger 的 ISO-8601 时钟（每次调用前进 1 秒）。"""

    def __init__(self, start: datetime | None = None) -> None:
        self.now = start or datetime(2027, 1, 1, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> str:
        out = self.now.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.now += timedelta(seconds=1)
        return out


class EpochClock:
    """注入给 QueueContract / IdempotencyStore 的 epoch 秒时钟。"""

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _ledger(token_limit: float = 1000.0, tenant_id: str = TENANT) -> QuotaLedger:
    return QuotaLedger(tenant_id, _plan(token_limit), clock=IsoClock())


def _policy(**overrides) -> QueuePolicy:
    base = dict(
        max_attempts=3,
        base_delay_s=10.0,
        backoff_factor=2.0,
        max_delay_s=100.0,
        jitter_ratio=0.2,
        lease_ttl_s=60.0,
        idempotency_ttl_s=100.0,
        dlq_retention_days=14,
    )
    base.update(overrides)
    return QueuePolicy(**base)


def _submit(
    q: QueueContract,
    key: str,
    *,
    tenant_id: str = TENANT,
    project_id: str = "proj-1",
    submitted_by: str = "u-editor",
    params=None,
    reserve_entry_id: str | None = None,
    job_id: str | None = None,
):
    return q.submit(
        tenant_id=tenant_id,
        project_id=project_id,
        submitted_by=submitted_by,
        idempotency_key=key,
        params=params,
        job_id=job_id,
        reserve_entry_id=reserve_entry_id,
    )


def _assert_schema_ok(kind: str, payload: dict) -> None:
    errs = validate_cloud_v1_1_document(kind, payload)
    assert errs == [], f"{kind} 应通过 v1.1 Schema，实际错误：{errs}"


# =========================================================================== #
# 1) 配额账本：预占 reserve
# =========================================================================== #
def test_ledger_reserve_soft_warning_replay_conflict_and_hard_429():
    led = _ledger(1000.0)
    assert led.verify_invariants() == ()

    r1 = led.reserve(DIM, 800, "res-1", reason="job 1 estimate")
    assert r1.ok and r1.code == LEDGER_OK and r1.http_status == 200
    assert r1.used_before == 0.0 and r1.used_after == 800.0
    assert r1.limit == 1000.0 and r1.remaining == 200.0
    assert r1.soft_warning is True and r1.warning_code == QUOTA_SOFT_WARNING_CODE
    assert r1.hard_limit_reached is False and r1.overage_billing is False
    assert r1.replayed is False and r1.entry is not None
    entry = r1.entry
    assert isinstance(entry, LedgerEntry)
    assert entry.kind == ENTRY_KIND_RESERVE and entry.dimension == DIM
    assert entry.amount == 800.0 and entry.balance_delta == 800.0
    assert entry.related_entry_id is None and entry.prev_entry_id is None
    assert entry.sequence == 1 and entry.reason == "job 1 estimate"
    assert led.used(DIM) == 800.0 and led.available(DIM) == 200.0

    # 幂等重放：同键同参数不重复扣减
    replay = led.reserve(DIM, 800, "res-1")
    assert replay.ok and replay.code == LEDGER_IDEMPOTENCY_REPLAY and replay.http_status == 200
    assert replay.replayed is True and replay.entry is not None
    assert replay.entry.entry_id == entry.entry_id
    assert led.used(DIM) == 800.0 and len(led.entries()) == 1

    # 同键异参 → 409 冲突，不扣减、不写分录
    for bad in (
        led.reserve(DIM, 700, "res-1"),
        led.reserve("exports", 800, "res-1"),
    ):
        assert not bad.ok and bad.code == LEDGER_IDEMPOTENCY_CONFLICT and bad.http_status == 409
        assert bad.replayed is True and bad.entry is None and bad.overage_billing is False
    assert led.used(DIM) == 800.0 and len(led.entries()) == 1

    # 超限硬拒 429 QUOTA_EXCEEDED：不写分录、余额不变
    rej = led.reserve(DIM, 300, "res-2")
    assert not rej.ok and rej.code == LEDGER_QUOTA_EXCEEDED and rej.http_status == 429
    assert rej.entry is None and rej.used_before == 800.0 and rej.used_after == 800.0
    assert rej.overage_billing is False and rej.soft_warning is True
    assert led.used(DIM) == 800.0 and len(led.entries()) == 1

    # 正好填满 → 允许并标 hard_limit_reached
    r2 = led.reserve(DIM, 200, "res-3")
    assert r2.ok and r2.used_after == 1000.0 and r2.hard_limit_reached is True
    assert r2.remaining == 0.0 and r2.soft_warning is True
    assert r2.entry.sequence == 2 and r2.entry.prev_entry_id == entry.entry_id
    # 已满后任何正请求 429
    rej2 = led.reserve(DIM, 1, "res-4")
    assert rej2.code == LEDGER_QUOTA_EXCEEDED and rej2.http_status == 429
    assert led.used(DIM) == 1000.0
    assert led.verify_invariants() == ()


def test_ledger_reserve_float_noise_and_input_validation():
    led = _ledger(1.0)
    assert led.reserve(DIM, 0.1, "f1").ok
    assert led.reserve(DIM, 0.2, "f2").ok
    r = led.reserve(DIM, 0.7, "f3")  # 0.1 + 0.2 + 0.7 = 1.0000000000000002（EPS 内吸收）
    assert r.ok and r.used_after == pytest.approx(1.0) and r.hard_limit_reached is True
    assert led.used(DIM) <= 1.0 + 1e-9
    assert led.verify_invariants() == ()

    with pytest.raises(InvariantViolation):
        led.reserve("unknown_dim", 1, "x1")
    with pytest.raises(InvariantViolation):
        led.reserve(DIM, 0, "x2")
    with pytest.raises(InvariantViolation):
        led.reserve(DIM, -1, "x3")
    with pytest.raises(InvariantViolation):
        led.reserve(DIM, float("nan"), "x4")
    with pytest.raises(InvariantViolation):
        led.reserve(DIM, True, "x5")
    with pytest.raises(InvariantViolation):
        led.reserve(DIM, 1, "bad\nkey")
    with pytest.raises(InvariantViolation):
        QuotaLedger("BAD TENANT", _plan())
    with pytest.raises(InvariantViolation):
        QuotaLedger(TENANT, "not-a-plan")  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation):
        QuotaLedger(TENANT, _plan(), clock="not-callable")  # type: ignore[arg-type]


def test_ledger_overage_billing_can_never_be_enabled():
    led = _ledger(1000.0)
    r = led.reserve(DIM, 10, "ob-1")
    assert r.overage_billing is False
    with pytest.raises(InvariantViolation):
        replace(r, overage_billing=True)
    rej = led.reserve(DIM, 5000, "ob-2")
    assert rej.overage_billing is False


def test_ledger_clock_injection_and_bad_timestamp_rejected():
    ts = IsoClock(datetime(2030, 5, 6, 7, 8, 9, tzinfo=timezone.utc))
    led = QuotaLedger(TENANT, _plan(), clock=ts)
    r1 = led.reserve(DIM, 10, "t1")
    r2 = led.reserve(DIM, 10, "t2")
    assert r1.entry.timestamp == "2030-05-06T07:08:09Z"
    assert r2.entry.timestamp == "2030-05-06T07:08:10Z"

    class BadClock:
        def __call__(self) -> str:
            return "not-a-timestamp"

    bad = QuotaLedger(TENANT, _plan(), clock=BadClock())
    with pytest.raises(InvariantViolation) as exc:
        bad.reserve(DIM, 10, "t3")
    assert exc.value.code == "INVALID_TIMESTAMP"
    assert bad.entries() == () and bad.used(DIM) == 0.0


# =========================================================================== #
# 2) 配额账本：结算 settle（等于 / 小于 / 大于预占）
# =========================================================================== #
def test_ledger_settle_equal_and_less_auto_refund():
    # 实际 == 预占
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "eq-res")
    s = led.settle(res.entry.entry_id, 100, "eq-settle")
    assert s.ok and s.code == LEDGER_OK and s.http_status == 200
    assert s.used_before == 100.0 and s.used_after == 100.0 and s.remaining == 900.0
    assert s.entry.kind == ENTRY_KIND_SETTLE and s.entry.amount == 100.0
    assert s.entry.balance_delta == 0.0
    assert s.entry.related_entry_id == res.entry.entry_id
    assert len(led.entries()) == 2 and led.verify_invariants() == ()
    # 同键重放
    s_replay = led.settle(res.entry.entry_id, 100, "eq-settle")
    assert s_replay.code == LEDGER_IDEMPOTENCY_REPLAY and s_replay.replayed is True
    assert s_replay.entry.entry_id == s.entry.entry_id and len(led.entries()) == 2
    # 同预占换键再结算 → 409 INVALID_LEDGER_STATE，不写分录
    s_dup = led.settle(res.entry.entry_id, 100, "eq-settle-2")
    assert not s_dup.ok and s_dup.code == LEDGER_INVALID_STATE and s_dup.http_status == 409
    assert len(led.entries()) == 2 and led.used(DIM) == 100.0
    # 同键换实际消耗 → 409 IDEMPOTENCY_CONFLICT
    s_conf = led.settle(res.entry.entry_id, 90, "eq-settle")
    assert s_conf.code == LEDGER_IDEMPOTENCY_CONFLICT and s_conf.http_status == 409

    # 实际 < 预占：自动释放差额
    led2 = _ledger(1000.0)
    res2 = led2.reserve(DIM, 100, "lt-res")
    s2 = led2.settle(res2.entry.entry_id, 60, "lt-settle", reason="actual cgroup usage")
    assert s2.ok and s2.code == LEDGER_OK
    assert s2.used_before == 100.0 and s2.used_after == 60.0
    assert s2.entry.amount == 60.0 and s2.entry.balance_delta == -40.0
    assert s2.entry.related_entry_id == res2.entry.entry_id
    assert s2.remaining == 940.0 and "自动释放差额" in s2.message
    assert s2.entry.reason == "actual cgroup usage"
    assert led2.used(DIM) == 60.0 and len(led2.entries()) == 2
    assert led2.verify_invariants() == ()

    # 实际 = 0：全额退回
    led3 = _ledger(1000.0)
    res3 = led3.reserve(DIM, 50, "zero-res")
    s3 = led3.settle(res3.entry.entry_id, 0, "zero-settle")
    assert s3.ok and s3.entry.amount == 0.0 and s3.entry.balance_delta == -50.0
    assert led3.used(DIM) == 0.0 and led3.verify_invariants() == ()


def test_ledger_settle_greater_rejects_implicit_overdraft_and_explicit_delta():
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "gt-res")
    rid = res.entry.entry_id

    # 实际 > 预占：默认拒绝隐式超额透支（409 OVERDRAFT_NOT_ALLOWED），不写分录、余额不变
    rej = led.settle(rid, 120, "gt-reject")
    assert not rej.ok and rej.code == LEDGER_OVERDRAFT_NOT_ALLOWED and rej.http_status == 409
    assert rej.used_before == 100.0 and rej.used_after == 100.0
    assert rej.entry is None and rej.overage_billing is False
    assert led.used(DIM) == 100.0 and len(led.entries()) == 1

    # 显式 allow_delta_from_available=True 且余额足够 → 补扣差额
    ok = led.settle(rid, 120, "gt-allow", allow_delta_from_available=True)
    assert ok.ok and ok.code == LEDGER_OK
    assert ok.used_before == 100.0 and ok.used_after == 120.0
    assert ok.entry.amount == 120.0 and ok.entry.balance_delta == 20.0
    assert ok.remaining == 880.0 and len(led.entries()) == 2
    assert led.verify_invariants() == ()

    # 显式补扣但可用余额不足 → 429 QUOTA_EXCEEDED，严格拒绝不扣负
    led2 = _ledger(1000.0)
    res2 = led2.reserve(DIM, 950, "gt2-res")
    rej2 = led2.settle(res2.entry.entry_id, 1100, "gt2-settle", allow_delta_from_available=True)
    assert not rej2.ok and rej2.code == LEDGER_QUOTA_EXCEEDED and rej2.http_status == 429
    assert rej2.used_before == 950.0 and rej2.used_after == 950.0
    assert rej2.entry is None and led2.used(DIM) == 950.0
    assert len(led2.entries()) == 1 and led2.verify_invariants() == ()

    # 恰好补到上限允许（不超限）
    led3 = _ledger(1000.0)
    res3 = led3.reserve(DIM, 900, "gt3-res")
    ok3 = led3.settle(res3.entry.entry_id, 1000, "gt3-settle", allow_delta_from_available=True)
    assert ok3.ok and ok3.used_after == 1000.0 and ok3.hard_limit_reached is True
    assert led3.used(DIM) == 1000.0 and led3.verify_invariants() == ()

    # 非法 flag 类型
    with pytest.raises(InvariantViolation):
        led3.settle(res3.entry.entry_id, 1, "gt3-x", allow_delta_from_available="yes")  # type: ignore[arg-type]


def test_ledger_settle_state_errors():
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "se-res")
    rid = res.entry.entry_id
    s = led.settle(rid, 80, "se-settle")

    # 未知预占 id → 404 ENTRY_NOT_FOUND
    nf = led.settle("deadbeefdeadbeefdeadbeefdeadbeef", 10, "se-nf")
    assert nf.code == LEDGER_ENTRY_NOT_FOUND and nf.http_status == 404
    # 对非 reserve 分录结算 → 409 INVALID_LEDGER_STATE
    wrong_kind = led.settle(s.entry.entry_id, 10, "se-wrong-kind")
    assert wrong_kind.code == LEDGER_INVALID_STATE and wrong_kind.http_status == 409

    # 已释放的预占不能结算
    led2 = _ledger(1000.0)
    res2 = led2.reserve(DIM, 100, "se-res2")
    led2.release(res2.entry.entry_id, "se-rel2")
    after_rel = led2.settle(res2.entry.entry_id, 100, "se-settle2")
    assert after_rel.code == LEDGER_INVALID_STATE and after_rel.http_status == 409
    assert led2.used(DIM) == 0.0 and len(led2.entries()) == 2  # reserve + release（被拒的 settle 不写分录）

    # 已结算的预占不能按失败释放
    rel_after_settle = led.release(rid, "se-rel-after")
    assert rel_after_settle.code == LEDGER_INVALID_STATE and rel_after_settle.http_status == 409
    assert led.verify_invariants() == ()


# =========================================================================== #
# 3) 配额账本：释放 release 与冲正 reverse
# =========================================================================== #
def test_ledger_release_full_and_idempotent_no_double_refund():
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "rel-res")
    rid = res.entry.entry_id
    rel = led.release(rid, "rel-key", reason="job failed")
    assert rel.ok and rel.code == LEDGER_OK and rel.http_status == 200
    assert rel.used_before == 100.0 and rel.used_after == 0.0 and rel.remaining == 1000.0
    assert rel.entry.kind == ENTRY_KIND_RELEASE and rel.entry.amount == 100.0
    assert rel.entry.balance_delta == -100.0 and rel.entry.related_entry_id == rid
    assert rel.entry.reason == "job failed"
    assert led.used(DIM) == 0.0 and len(led.entries()) == 2

    # 同键重放：不重复返还
    same = led.release(rid, "rel-key")
    assert same.ok and same.code == LEDGER_IDEMPOTENCY_REPLAY and same.replayed is True
    assert same.entry.entry_id == rel.entry.entry_id and led.used(DIM) == 0.0
    assert len(led.entries()) == 2

    # 不同键重复释放：ALREADY_RELEASED（幂等返回原释放分录，不再返还、不写新分录）
    again = led.release(rid, "rel-key-2")
    assert again.ok and again.code == LEDGER_ALREADY_RELEASED and again.http_status == 200
    assert again.replayed is True and again.entry.entry_id == rel.entry.entry_id
    assert led.used(DIM) == 0.0 and len(led.entries()) == 2
    assert led.verify_invariants() == ()

    # 冲突：同键用于别的预占 → 409
    res2 = led.reserve(DIM, 100, "rel-res-2")
    conf = led.release(res2.entry.entry_id, "rel-key")
    assert conf.code == LEDGER_IDEMPOTENCY_CONFLICT and conf.http_status == 409

    # 未知 / 非 reserve
    assert led.release("deadbeefdeadbeefdeadbeefdeadbeef", "rel-nf").code == LEDGER_ENTRY_NOT_FOUND
    assert led.release(rel.entry.entry_id, "rel-wrong").code == LEDGER_INVALID_STATE
    assert led.verify_invariants() == ()


def test_ledger_reverse_appends_opposite_entry_and_blocks_double_reverse():
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "rev-res")
    rid = res.entry.entry_id
    s = led.settle(rid, 80, "rev-settle")
    sid = s.entry.entry_id
    before = led.entries()
    assert led.used(DIM) == 80.0 and len(before) == 2

    # 冲正必须带非空 reason
    for bad_reason in ("", "   "):
        with pytest.raises(InvariantViolation) as exc:
            led.reverse(sid, "rev-bad", reason=bad_reason)
        assert exc.value.code == "REASON_REQUIRED"
    assert len(led.entries()) == 2 and led.used(DIM) == 80.0

    rev = led.reverse(sid, "rev-key", reason="billing correction: duplicate settlement")
    assert rev.ok and rev.code == LEDGER_OK and rev.http_status == 200
    assert rev.used_before == 80.0 and rev.used_after == 0.0 and rev.remaining == 1000.0
    assert rev.entry.kind == ENTRY_KIND_REVERSE
    assert rev.entry.amount == 80.0 and rev.entry.balance_delta == -80.0
    assert rev.entry.related_entry_id == sid
    assert rev.entry.reason == "billing correction: duplicate settlement"
    # 不删除 / 不修改历史行，只追加反向分录（引用同一对象且内容未变）
    after = led.entries()
    assert len(after) == 3 and after[:2] == before and after[2] == rev.entry
    assert led.used(DIM) == 0.0 and led.verify_invariants() == ()

    # 同键重放：不重复冲正
    replay = led.reverse(sid, "rev-key", reason="billing correction: duplicate settlement")
    assert replay.ok and replay.code == LEDGER_IDEMPOTENCY_REPLAY and replay.replayed is True
    assert replay.entry.entry_id == rev.entry.entry_id and len(led.entries()) == 3

    # 防二次冲正：换键 → 409 ALREADY_REVERSED，不写新分录
    second = led.reverse(sid, "rev-key-2", reason="try again")
    assert not second.ok and second.code == LEDGER_ALREADY_REVERSED and second.http_status == 409
    assert second.entry is None and len(led.entries()) == 3 and led.used(DIM) == 0.0

    # 只能冲正 settle 分录
    for target in (rid, rev.entry.entry_id):
        bad = led.reverse(target, f"rev-wrong-{target[:6]}", reason="wrong target")
        assert bad.code == LEDGER_INVALID_STATE and bad.http_status == 409
    assert led.reverse("deadbeefdeadbeefdeadbeefdeadbeef", "rev-nf", reason="x").code == LEDGER_ENTRY_NOT_FOUND
    assert led.verify_invariants() == ()

    # 实际 > 预占并显式补扣后冲正：整笔已结算消耗冲回
    led2 = _ledger(1000.0)
    res2 = led2.reserve(DIM, 100, "rev2-res")
    s2 = led2.settle(res2.entry.entry_id, 120, "rev2-settle", allow_delta_from_available=True)
    assert led2.used(DIM) == 120.0
    rev2 = led2.reverse(s2.entry.entry_id, "rev2-key", reason="refund full job")
    assert rev2.ok and rev2.entry.amount == 120.0 and rev2.entry.balance_delta == -120.0
    assert led2.used(DIM) == 0.0 and led2.verify_invariants() == ()


# =========================================================================== #
# 4) 账本不变量审计（流水重放 == 汇总余额 / 无负余额 / 无孤立 / 幂等键唯一 / 审计链）
# =========================================================================== #
def test_ledger_verify_invariants_clean_complex_sequence():
    led = _ledger(1000.0)
    r1 = led.reserve(DIM, 100, "c-1")
    r2 = led.reserve("exports", 3, "c-2")
    led.reserve(DIM, 200, "c-3")
    s1 = led.settle(r1.entry.entry_id, 70, "c-4")
    led.release(r2.entry.entry_id, "c-5")
    led.reserve(DIM, 50, "c-6")
    led.reverse(s1.entry.entry_id, "c-7", reason="audit")
    r7 = led.reserve(DIM, 90, "c-8")
    led.settle(r7.entry.entry_id, 90, "c-9")
    assert led.used(DIM) == 340.0  # 300 - 30(settle) + 50 - 70(reverse) + 90 = 340
    assert led.used("exports") == 0.0
    assert led.verify_invariants() == ()
    # sequence 从 1 连续递增
    seqs = [e.sequence for e in led.entries()]
    assert seqs == list(range(1, len(seqs) + 1))
    # 哈希链 prev_entry_id 前后连接
    entries = led.entries()
    for prev, cur in zip(entries, entries[1:]):
        assert cur.prev_entry_id == prev.entry_id
    assert entries[0].prev_entry_id is None


def test_ledger_verify_invariants_detects_tampering_and_orphans():
    # 1) 篡改不可变分录的字段（绕过 __post_init__）→ 哈希链不匹配
    led = _ledger(1000.0)
    res = led.reserve(DIM, 100, "tamper-1")
    led.settle(res.entry.entry_id, 80, "tamper-2")
    assert led.verify_invariants() == ()
    target = led.entries()[1]
    object.__setattr__(target, "reason", "tampered")
    violations = led.verify_invariants()
    assert any(v.startswith("AUDIT_HASH_MISMATCH:") for v in violations), violations

    # 2) 汇总余额被篡改 → 重放余额 != 汇总余额 / 负余额 / 负可用余额
    led2 = _ledger(1000.0)
    led2.reserve(DIM, 100, "bal-1")
    led2._used[DIM] += 5.0  # noqa: SLF001 - 故意破坏内部汇总做负例
    assert any(v == f"BALANCE_MISMATCH:{DIM}" for v in led2.verify_invariants())

    led3 = _ledger(1000.0)
    led3.reserve(DIM, 100, "neg-1")
    led3._used[DIM] = -1.0  # noqa: SLF001
    neg = led3.verify_invariants()
    assert any(v == f"NEGATIVE_BALANCE:{DIM}" for v in neg)

    led3b = _ledger(1000.0)
    led3b.reserve(DIM, 100, "over-1")
    led3b._used[DIM] = 1001.0  # noqa: SLF001
    over = led3b.verify_invariants()
    assert any(v == f"NEGATIVE_AVAILABLE_BALANCE:{DIM}" for v in over)
    assert any(v == f"BALANCE_EXCEEDS_LIMIT:{DIM}" for v in over)

    # 3) 孤立结算（related_entry_id 指向不存在的预占）→ ORPHAN_SETTLE
    led4 = _ledger(1000.0)
    res4 = led4.reserve(DIM, 100, "orphan-base")
    orphan = LedgerEntry(
        entry_id="orphan-settle-1",
        tenant_id=TENANT,
        kind=ENTRY_KIND_SETTLE,
        dimension=DIM,
        amount=10.0,
        balance_delta=0.0,
        timestamp="2027-01-01T10:00:05Z",
        idempotency_key="orphan-settle-key",
        sequence=2,
        reason="orphan",
        related_entry_id="missing-reserve-id",
        prev_entry_id=res4.entry.entry_id,
    )
    led4._entries.append(orphan)  # noqa: SLF001
    led4._by_id[orphan.entry_id] = orphan  # noqa: SLF001
    led4._by_key[orphan.idempotency_key] = orphan  # noqa: SLF001
    led4._sequence = 2  # noqa: SLF001
    led4._last_entry_id = orphan.entry_id  # noqa: SLF001
    orph_violations = led4.verify_invariants()
    assert f"ORPHAN_SETTLE:{orphan.entry_id}" in orph_violations

    # 4) 幂等键重复 → DUPLICATE_IDEMPOTENCY_KEY
    led5 = _ledger(1000.0)
    res5 = led5.reserve(DIM, 100, "dup-key")
    dup = LedgerEntry(
        entry_id="dup-entry-1",
        tenant_id=TENANT,
        kind=ENTRY_KIND_RESERVE,
        dimension=DIM,
        amount=10.0,
        balance_delta=10.0,
        timestamp="2027-01-01T10:00:05Z",
        idempotency_key="dup-key",
        sequence=2,
        reason="dup",
        prev_entry_id=res5.entry.entry_id,
    )
    led5._entries.append(dup)  # noqa: SLF001
    led5._by_id[dup.entry_id] = dup  # noqa: SLF001
    led5._used[DIM] += 10.0  # noqa: SLF001
    led5._sequence = 2  # noqa: SLF001
    led5._last_entry_id = dup.entry_id  # noqa: SLF001
    dup_violations = led5.verify_invariants()
    assert "DUPLICATE_IDEMPOTENCY_KEY:dup-key" in dup_violations

    # 5) 审计链断裂（序号跳号）→ AUDIT_CHAIN_BROKEN
    led6 = _ledger(1000.0)
    res6 = led6.reserve(DIM, 100, "chain-1")
    gap = LedgerEntry(
        entry_id="gap-entry-1",
        tenant_id=TENANT,
        kind=ENTRY_KIND_RELEASE,
        dimension=DIM,
        amount=100.0,
        balance_delta=-100.0,
        timestamp="2027-01-01T10:00:05Z",
        idempotency_key="gap-key",
        sequence=5,
        reason="gap",
        related_entry_id=res6.entry.entry_id,
        prev_entry_id=res6.entry.entry_id,
    )
    led6._entries.append(gap)  # noqa: SLF001
    led6._by_id[gap.entry_id] = gap  # noqa: SLF001
    led6._by_key[gap.idempotency_key] = gap  # noqa: SLF001
    led6._used[DIM] = 0.0  # noqa: SLF001
    led6._sequence = 5  # noqa: SLF001
    led6._last_entry_id = gap.entry_id  # noqa: SLF001
    gap_violations = led6.verify_invariants()
    assert f"AUDIT_CHAIN_BROKEN:{gap.entry_id}" in gap_violations


def test_ledger_entry_construction_invariants_and_hash():
    args = dict(
        entry_id="entry-1",
        tenant_id=TENANT,
        kind=ENTRY_KIND_SETTLE,
        dimension=DIM,
        amount=80.0,
        balance_delta=-20.0,
        timestamp="2027-01-01T10:00:00Z",
        idempotency_key="entry-key-1",
        sequence=2,
        reason="settled",
        related_entry_id="reserve-1",
    )
    e = LedgerEntry(**args)
    assert len(e.entry_hash) == 64 and e.entry_hash == e.entry_hash.lower()
    # 哈希与字段不一致 → 构造期拒绝
    with pytest.raises(InvariantViolation) as exc:
        LedgerEntry(**{**args, "entry_hash": "0" * 64})
    assert exc.value.code == "ENTRY_HASH_MISMATCH"
    # 非 reserve 分录必须有 related_entry_id
    with pytest.raises(InvariantViolation):
        LedgerEntry(**{**args, "related_entry_id": None})
    # reserve 分录不得带 related_entry_id，且 amount > 0
    with pytest.raises(InvariantViolation):
        LedgerEntry(**{**args, "kind": ENTRY_KIND_RESERVE, "balance_delta": 80.0, "related_entry_id": "x"})
    with pytest.raises(InvariantViolation):
        LedgerEntry(**{**args, "kind": ENTRY_KIND_RESERVE, "amount": 0.0, "balance_delta": 0.0, "related_entry_id": None})
    # reverse 必须带非空 reason
    with pytest.raises(InvariantViolation) as exc2:
        LedgerEntry(**{**args, "kind": ENTRY_KIND_REVERSE, "reason": "  "})
    assert exc2.value.code == "REASON_REQUIRED"
    # 非法 kind / dimension / sequence / timestamp / idempotency_key
    for bad in (
        {"kind": "refund"},
        {"dimension": "galaxy"},
        {"sequence": 0},
        {"sequence": True},
        {"timestamp": "2027-01-01"},
        {"idempotency_key": "bad\nkey"},
        {"amount": -1.0},
    ):
        with pytest.raises(InvariantViolation):
            LedgerEntry(**{**args, **bad})


def test_ledger_tenants_are_isolated():
    led_a = _ledger(1000.0, TENANT)
    led_b = _ledger(1000.0, OTHER_TENANT)
    ra = led_a.reserve(DIM, 100, "same-key")
    rb = led_b.reserve(DIM, 100, "same-key")
    assert ra.ok and rb.ok and ra.entry.entry_id != rb.entry.entry_id
    assert ra.entry.tenant_id == TENANT and rb.entry.tenant_id == OTHER_TENANT
    assert led_a.used(DIM) == 100.0 and led_b.used(DIM) == 100.0
    assert all(e.tenant_id == TENANT for e in led_a.entries())
    assert all(e.tenant_id == OTHER_TENANT for e in led_b.entries())
    assert led_a.verify_invariants() == () and led_b.verify_invariants() == ()
    # 账本 A 的分录 id 在账本 B 里找不到
    assert led_b.entry_by_id(ra.entry.entry_id) is None
    assert led_b.settle(ra.entry.entry_id, 100, "a-in-b").code == LEDGER_ENTRY_NOT_FOUND


# =========================================================================== #
# 5) 多线程并发抢占不扣负压力测试
# =========================================================================== #
def test_ledger_concurrent_reserve_never_oversells_or_goes_negative():
    led = _ledger(1000.0)
    n_threads = 40
    amount = 100.0
    barrier = threading.Barrier(n_threads)
    results: list[LedgerResult] = [None] * n_threads  # type: ignore[list-item]
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[i] = led.reserve(DIM, amount, f"race-{i}")
        except BaseException as exc:  # pragma: no cover - 出错即记录
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert errors == []
    assert all(r is not None for r in results)
    accepted = [r for r in results if r.ok]
    rejected = [r for r in results if not r.ok]
    assert len(accepted) == 10  # 1000 / 100 = 10
    assert len(rejected) == 30
    assert all(r.code == LEDGER_OK and r.http_status == 200 for r in accepted)
    assert all(r.code == LEDGER_QUOTA_EXCEEDED and r.http_status == 429 for r in rejected)
    assert led.used(DIM) == 1000.0
    assert led.available(DIM) == 0.0
    assert len(led.entries()) == 10
    assert all(e.tenant_id == TENANT and e.dimension == DIM for e in led.entries())
    assert len({e.idempotency_key for e in led.entries()}) == 10
    assert led.verify_invariants() == ()
    assert led.used(DIM) >= 0.0


def test_ledger_concurrent_same_idempotency_key_counts_once():
    led = _ledger(1000.0)
    n_threads = 20
    barrier = threading.Barrier(n_threads)
    results: list[LedgerResult] = [None] * n_threads  # type: ignore[list-item]
    errors: list[BaseException] = []

    def worker(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[i] = led.reserve(DIM, 100.0, "shared-key")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert errors == []
    assert all(r is not None and r.ok for r in results)
    codes = [r.code for r in results]
    assert codes.count(LEDGER_OK) == 1
    assert codes.count(LEDGER_IDEMPOTENCY_REPLAY) == n_threads - 1
    entry_ids = {r.entry.entry_id for r in results if r.entry is not None}
    assert len(entry_ids) == 1
    assert led.used(DIM) == 100.0 and len(led.entries()) == 1
    assert led.verify_invariants() == ()


def test_ledger_concurrent_mixed_reserve_settle_release_no_negative():
    led = _ledger(500.0)
    n = 24
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []
    outcomes: list[tuple[str, str]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            r = led.reserve(DIM, 50.0, f"mix-{i}")
            with lock:
                outcomes.append(("reserve", r.code))
            if r.ok and i % 3 == 1:
                rel = led.release(r.entry.entry_id, f"mix-rel-{i}")
                with lock:
                    outcomes.append(("release", rel.code))
            elif r.ok and i % 3 == 2:
                st = led.settle(r.entry.entry_id, 30.0, f"mix-set-{i}")
                with lock:
                    outcomes.append(("settle", st.code))
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    assert errors == []
    assert led.verify_invariants() == ()
    assert 0.0 <= led.used(DIM) <= 500.0
    assert len(led.entries()) == sum(1 for kind, code in outcomes if kind == "reserve" and code == LEDGER_OK) + sum(
        1 for kind, code in outcomes if kind in ("release", "settle") and code == LEDGER_OK
    )
    assert sum(led.used(d) for d in ("sandbox_cpu_seconds", "storage_gb_month", "concurrent_jobs", "exports")) == 0.0


# =========================================================================== #
# 6) QueuePolicy、指数退避 + 抖动、错误可重试判定
# =========================================================================== #
def test_compute_retry_delay_backoff_jitter_boundaries():
    pol = _policy(max_attempts=10, base_delay_s=2.0, backoff_factor=2.0, max_delay_s=10.0, jitter_ratio=0.25)
    # 默认 rng_sample=None → 中点，等价于封顶后的纯指数退避
    assert compute_retry_delay_s(1, pol) == pytest.approx(2.0)
    assert compute_retry_delay_s(2, pol) == pytest.approx(4.0)
    assert compute_retry_delay_s(3, pol) == pytest.approx(8.0)
    assert compute_retry_delay_s(4, pol) == pytest.approx(10.0)  # 16 封顶 10
    assert compute_retry_delay_s(1000, pol) == pytest.approx(10.0)  # 大 attempt 不溢出

    # 抖动边界：sample=0 下界，sample=1 上界（最终仍不超过 max_delay_s）
    assert compute_retry_delay_s(1, pol, rng_sample=0.0) == pytest.approx(1.5)
    assert compute_retry_delay_s(1, pol, rng_sample=1.0) == pytest.approx(2.5)
    assert compute_retry_delay_s(2, pol, rng_sample=0.0) == pytest.approx(3.0)
    assert compute_retry_delay_s(2, pol, rng_sample=1.0) == pytest.approx(5.0)
    assert compute_retry_delay_s(3, pol, rng_sample=1.0) == pytest.approx(10.0)  # 8*1.25=10 封顶
    assert compute_retry_delay_s(4, pol, rng_sample=0.0) == pytest.approx(7.5)

    # jitter_ratio=0 → 与采样无关、确定
    no_jitter = _policy(base_delay_s=3.0, backoff_factor=3.0, max_delay_s=100.0, jitter_ratio=0.0)
    for sample in (0.0, 0.25, 0.5, 1.0, None):
        assert compute_retry_delay_s(2, no_jitter, rng_sample=sample) == pytest.approx(9.0)

    # base=0 → 0
    zero = _policy(base_delay_s=0.0, max_delay_s=10.0)
    assert compute_retry_delay_s(3, zero) == 0.0

    # 默认 policy
    assert compute_retry_delay_s(1) == pytest.approx(1.0)

    # 非法输入
    for bad_attempt in (0, -1, True, 1.5, "2"):
        with pytest.raises(InvariantViolation):
            compute_retry_delay_s(bad_attempt, pol)  # type: ignore[arg-type]
    for bad_sample in (-0.01, 1.01, float("nan"), float("inf"), "0.5"):
        with pytest.raises(InvariantViolation):
            compute_retry_delay_s(1, pol, rng_sample=bad_sample)  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation):
        compute_retry_delay_s(1, "not-policy")  # type: ignore[arg-type]


def test_queue_policy_validation_and_schema():
    pol = _policy()
    assert pol.max_attempts == 3 and pol.dlq_retention_days == 14
    assert "VALIDATION_ERROR" in pol.non_retryable_errors
    assert "QUOTA_EXCEEDED" in pol.non_retryable_errors
    assert set(DEFAULT_NON_RETRYABLE_ERROR_CODES) <= pol.non_retryable_errors
    payload = pol.to_dict()
    assert payload["non_retryable_errors"] == sorted(pol.non_retryable_errors)
    _assert_schema_ok("queue_policy", payload)

    # 传入 list 会被规范为 frozenset
    p2 = QueuePolicy(non_retryable_errors=["MY_FATAL_ERROR", "ANOTHER_FATAL"])  # type: ignore[arg-type]
    assert p2.non_retryable_errors == frozenset({"MY_FATAL_ERROR", "ANOTHER_FATAL"})

    bad_kwargs = [
        {"max_attempts": 0},
        {"max_attempts": True},
        {"base_delay_s": -1.0},
        {"backoff_factor": 0.5},
        {"max_delay_s": -1.0},
        {"jitter_ratio": -0.1},
        {"jitter_ratio": 1.1},
        {"lease_ttl_s": 0.0},
        {"idempotency_ttl_s": 0.0},
        {"dlq_retention_days": 0},
        {"base_delay_s": 200.0, "max_delay_s": 100.0},
        {"non_retryable_errors": "VALIDATION_ERROR"},
        {"non_retryable_errors": ["bad code"]},
    ]
    for kwargs in bad_kwargs:
        with pytest.raises(InvariantViolation):
            QueuePolicy(**kwargs)


def test_is_retryable_error_distinguishes_retryable_and_non_retryable():
    pol = _policy()
    for code in ("VALIDATION_ERROR", "QUOTA_EXCEEDED", "SPEC_INVALID", "POISON_MESSAGE", "CROSS_TENANT_DENIED"):
        assert is_retryable_error(code, pol) is False, code
    for code in ("EXEC_TIMEOUT", "WORKER_CRASHED", "TRANSIENT_NETWORK", "EXEC_MEMORY_LIMIT"):
        assert is_retryable_error(code, pol) is True, code
    # 自定义不可重试集合会替换默认集合
    custom = _policy(non_retryable_errors={"MY_FATAL"})
    assert is_retryable_error("MY_FATAL", custom) is False
    assert is_retryable_error("VALIDATION_ERROR", custom) is True
    # 非法错误码
    for bad in ("bad code", "", "1ABC", "a\nb", 123):
        with pytest.raises(InvariantViolation):
            is_retryable_error(bad, pol)  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation):
        is_retryable_error("EXEC_TIMEOUT", "not-policy")  # type: ignore[arg-type]


# =========================================================================== #
# 7) 队列：重试退避 → 超 max_attempts 进 DLQ；不可重试直进 DLQ
# =========================================================================== #
def test_queue_retry_backoff_then_dead_letter_on_max_attempts():
    clock = EpochClock(1000.0)
    pol = _policy(max_attempts=2, base_delay_s=10.0, backoff_factor=2.0, max_delay_s=100.0, jitter_ratio=0.2)
    q = QueueContract(pol, clock=clock)

    sub = _submit(q, "job-key-1", params={"part": "plate"})
    assert sub.ok and sub.code == SUBMITTED and sub.http_status == 201
    job_id = sub.job.job_id
    assert sub.job.status == "queued" and sub.job.attempts == 0 and sub.job.max_attempts == 2

    leased = q.lease(job_id, "worker-1")
    assert leased.ok and leased.code == LEASED and leased.job.status == "leased"
    assert leased.job.attempts == 1 and leased.job.lease_owner == "worker-1"
    assert leased.job.lease_expires_at == 1060.0
    started = q.start(job_id, "worker-1")
    assert started.ok and started.code == STARTED and started.job.status == "running"

    # 第一次可重试失败 → 指数退避 10s（默认中点无抖动）
    f1 = q.fail(job_id, "worker-1", "EXEC_TIMEOUT", "sandbox timeout", rng_sample=0.5)
    assert f1.ok and f1.code == RETRY_SCHEDULED and f1.retry_delay_s == pytest.approx(10.0)
    j = f1.job
    assert j.status == "queued" and j.attempts == 1 and j.lease_owner is None
    assert j.next_attempt_at == pytest.approx(1010.0)
    assert j.error_code is None and j.last_error_code == "EXEC_TIMEOUT" and j.last_error == "sandbox timeout"

    # 退避未到期：不可租约（409 NOT_YET_DUE，带剩余等待秒数）
    clock.advance(5.0)
    early = q.lease(job_id, "worker-1")
    assert not early.ok and early.code == NOT_YET_DUE and early.http_status == QUEUE_RESULT_HTTP[NOT_YET_DUE]
    assert early.retry_delay_s == pytest.approx(5.0) and early.job.attempts == 1

    # 到期后可再次租约（attempts 递增不重置）
    clock.advance(5.0)
    leased2 = q.lease(job_id, "worker-2")
    assert leased2.ok and leased2.job.attempts == 2 and leased2.job.lease_owner == "worker-2"
    assert q.start(job_id, "worker-2").ok

    # 第二次失败：attempts == max_attempts → 自动进 DLQ
    f2 = q.fail(job_id, "worker-2", "EXEC_TIMEOUT", "timeout again")
    assert f2.ok and f2.code == DEAD_LETTERED and f2.http_status == 200
    assert f2.job.status == "failed" and f2.job.error_code == MAX_ATTEMPTS_EXCEEDED
    assert f2.job.last_error_code == "EXEC_TIMEOUT" and f2.job.lease_owner is None
    dlq = f2.dead_letter
    assert isinstance(dlq, DeadLetterEntry)
    assert dlq.source_reason == DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED
    assert dlq.error_code == MAX_ATTEMPTS_EXCEEDED and dlq.last_error_code == "EXEC_TIMEOUT"
    assert dlq.attempts == 2 and dlq.max_attempts == 2
    assert dlq.status == "pending" and dlq.last_error == "timeout again"
    assert [rec.action for rec in dlq.audit_trail] == ["enqueued"]
    assert q.dlq_inspect(dlq.dlq_id) == (dlq,)
    assert q.dlq_inspect(tenant_id=TENANT, status="pending") == (dlq,)
    assert q.dlq_inspect(tenant_id=OTHER_TENANT) == ()
    assert q.dlq_inspect("deadbeefdeadbeefdeadbeefdeadbeef") == ()
    with pytest.raises(InvariantViolation):
        q.dlq_inspect(status="nonsense")

    # 终态任务不可再租约 / 启动 / 完成 / 取消
    assert q.lease(job_id, "worker-3").code == INVALID_QUEUE_STATE
    assert q.start(job_id, "worker-2").code == INVALID_QUEUE_STATE
    assert q.complete(job_id, "worker-2").code == INVALID_QUEUE_STATE
    assert q.cancel(job_id, actor="u-editor").code == CANCEL_CONFLICT
    assert q.lease("nonexistent-job", "w").code == JOB_NOT_FOUND


def test_queue_non_retryable_error_goes_directly_to_dlq_and_releases_reservation():
    clock = EpochClock(2000.0)
    led = _ledger(1000.0)
    q = QueueContract(_policy(max_attempts=3), clock=clock, ledger=led)

    res = led.reserve(DIM, 100, "nr-res-1")
    sub = _submit(q, "nr-key-1", params={"x": 1}, reserve_entry_id=res.entry.entry_id)
    assert sub.ok and sub.http_status == 201
    job_id = sub.job.job_id
    assert q.lease(job_id, "w1").ok and q.start(job_id, "w1").ok
    assert led.used(DIM) == 100.0

    # VALIDATION_ERROR 不可重试 → 第一次失败即直进 DLQ，不调度重试
    failed = q.fail(job_id, "w1", "VALIDATION_ERROR", "spec schema invalid")
    assert failed.ok and failed.code == DEAD_LETTERED
    assert failed.retry_delay_s is None
    assert failed.job.status == "failed" and failed.job.error_code == "VALIDATION_ERROR"
    assert failed.job.last_error_code == "VALIDATION_ERROR"
    dlq = failed.dead_letter
    assert dlq.source_reason == DLQ_SOURCE_NON_RETRYABLE
    assert dlq.error_code == "VALIDATION_ERROR" and dlq.last_error_code == "VALIDATION_ERROR"
    assert dlq.attempts == 1 and dlq.max_attempts == 3
    assert dlq.last_error == "spec schema invalid"
    # 进 DLQ 同时释放预占（任务已终态，不再消耗配额）
    assert failed.release_result is not None and failed.release_result.ok
    assert failed.release_result.entry.kind == ENTRY_KIND_RELEASE
    assert led.used(DIM) == 0.0 and led.verify_invariants() == ()
    assert len(led.entries()) == 2

    # QUOTA_EXCEEDED 同样是不可重试错误码
    sub2 = _submit(q, "nr-key-2", params={"x": 2})
    j2 = sub2.job.job_id
    q.lease(j2, "w1")
    q.start(j2, "w1")
    f2 = q.fail(j2, "w1", "QUOTA_EXCEEDED", "upstream quota exceeded")
    assert f2.code == DEAD_LETTERED and f2.job.status == "failed"
    assert f2.dead_letter.source_reason == DLQ_SOURCE_NON_RETRYABLE
    assert f2.dead_letter.error_code == "QUOTA_EXCEEDED"
    assert f2.release_result is None  # 未绑预占


def test_queue_dlq_requeue_and_discard_semantics():
    clock = EpochClock(3000.0)
    led = _ledger(1000.0)
    q = QueueContract(_policy(max_attempts=3), clock=clock, ledger=led)
    res = led.reserve(DIM, 100, "dlq-res-1")
    sub = _submit(q, "dlq-key-1", params={"y": 1}, reserve_entry_id=res.entry.entry_id)
    job_id = sub.job.job_id
    q.lease(job_id, "w1")
    q.start(job_id, "w1")
    f = q.fail(job_id, "w1", "VALIDATION_ERROR", "bad input")
    dlq = f.dead_letter
    original_enqueued_at = dlq.enqueued_at
    original_dlq_id = dlq.dlq_id

    # 人工重放：新 job + 新幂等键 + 重置租约/次数，保留来源原因与审计字段
    rq = q.dlq_requeue(dlq.dlq_id, "ops-1", "retry after spec fix")
    assert rq.ok and rq.code == DLQ_REQUEUED and rq.http_status == 200
    new_job = rq.job
    assert new_job is not None and new_job.job_id != job_id
    assert new_job.status == "queued" and new_job.attempts == 0
    assert new_job.lease_owner is None and new_job.lease_expires_at is None
    assert new_job.max_attempts == 3
    assert new_job.requeued_from_dlq_id == original_dlq_id
    assert new_job.idempotency_key == f"dlq-requeue-{original_dlq_id}"
    assert new_job.idempotency_key != sub.job.idempotency_key
    updated = rq.dead_letter
    assert updated.status == "requeued" and updated.requeued_job_id == new_job.job_id
    assert updated.resolved_at is not None and updated.discard_reason is None
    # 来源原因与审计字段保留
    assert updated.error_code == dlq.error_code and updated.last_error_code == "VALIDATION_ERROR"
    assert updated.source_reason == DLQ_SOURCE_NON_RETRYABLE
    assert updated.attempts == dlq.attempts and updated.last_error == "bad input"
    assert updated.enqueued_at == original_enqueued_at
    assert [rec.action for rec in updated.audit_trail] == ["enqueued", "requeued"]
    assert updated.audit_trail[1].actor == "ops-1" and updated.audit_trail[1].reason == "retry after spec fix"
    # 旧 job 留痕
    assert q.get_job(job_id).status == "failed"
    # 新 job 可以正常 lease/start/complete
    assert q.lease(new_job.job_id, "w2").ok and q.start(new_job.job_id, "w2").ok
    assert q.complete(new_job.job_id, "w2").code == COMPLETED
    # 重复重放同一死信 → 409 DLQ_ALREADY_RESOLVED
    dup = q.dlq_requeue(dlq.dlq_id, "ops-1")
    assert not dup.ok and dup.code == DLQ_ALREADY_RESOLVED and dup.http_status == 409
    assert q.dlq_requeue("deadbeefdeadbeefdeadbeefdeadbeef", "ops-1").code == DLQ_NOT_FOUND
    # inspect 过滤
    assert q.dlq_inspect(status="requeued") == (updated,)
    assert q.dlq_inspect(dlq.dlq_id) == (updated,)

    # 丢弃：必须带非空原因
    sub2 = _submit(q, "dlq-key-2", params={"y": 2})
    j2 = sub2.job.job_id
    q.lease(j2, "w1")
    q.start(j2, "w1")
    dlq2 = q.fail(j2, "w1", "POISON_MESSAGE", "unparseable").dead_letter
    for blank in ("", "   ", None):
        with pytest.raises(InvariantViolation) as exc:
            q.dlq_discard(dlq2.dlq_id, "ops-2", blank)  # type: ignore[arg-type]
        assert exc.value.code == "REASON_REQUIRED"
    disc = q.dlq_discard(dlq2.dlq_id, "ops-2", "not reproducible")
    assert disc.ok and disc.code == DLQ_DISCARDED and disc.http_status == 200
    de = disc.dead_letter
    assert de.status == "discarded" and de.discard_reason == "not reproducible"
    assert de.resolved_at is not None and de.requeued_job_id is None
    assert de.error_code == "POISON_MESSAGE" and de.source_reason == DLQ_SOURCE_NON_RETRYABLE
    assert [rec.action for rec in de.audit_trail] == ["enqueued", "discarded"]
    assert de.audit_trail[-1].actor == "ops-2" and de.audit_trail[-1].reason == "not reproducible"
    assert q.dlq_inspect(dlq2.dlq_id) == (de,)
    assert q.dlq_inspect(status="discarded") == (de,)
    # 已丢弃不得再丢弃 / 重放
    assert q.dlq_discard(dlq2.dlq_id, "ops-2", "again").code == DLQ_ALREADY_RESOLVED
    assert q.dlq_requeue(dlq2.dlq_id, "ops-2").code == DLQ_ALREADY_RESOLVED
    assert q.dlq_discard("deadbeefdeadbeefdeadbeefdeadbeef", "ops-2", "why").code == DLQ_NOT_FOUND
    assert q.dlq_requeue(dlq2.dlq_id, "ops-2", new_job_id=job_id).code in (DLQ_ALREADY_RESOLVED,)


# =========================================================================== #
# 8) 幂等键 TTL 过期语义（注入时钟，零 sleep）
# =========================================================================== #
def test_idempotency_store_ttl_replay_conflict_expiry_and_history():
    clock = EpochClock(1000.0)
    store = IdempotencyStore(ttl_s=60.0, clock=clock)
    params_a = {"a": 1, "b": [1, 2], "nested": {"k": "v"}}
    params_a_reordered = {"nested": {"k": "v"}, "b": [1, 2], "a": 1}
    params_b = {"a": 1, "b": [1, 3]}

    d1 = store.resolve(TENANT, "key-1", params_a, "job-1")
    assert d1.kind == "new" and d1.code == IDEMPOTENCY_NEW and d1.http_status == 200
    rec1 = d1.record
    assert isinstance(rec1, IdempotencyRecord)
    assert rec1.generation == 1 and rec1.job_id == "job-1"
    assert rec1.created_at == 1000.0 and rec1.expires_at == 1060.0
    assert rec1.fingerprint == fingerprint_params(params_a)
    assert d1.expired_record is None

    # 未过期同键同参（键序不同但规范化 JSON 相同）→ 重放原结果
    d2 = store.resolve(TENANT, "key-1", params_a_reordered, "job-2")
    assert d2.kind == "replay" and d2.code == IDEMPOTENCY_REPLAY and d2.http_status == 200
    assert d2.record == rec1 and len(store.history(TENANT, "key-1")) == 1

    # 未过期同键异参 → 409 IDEMPOTENCY_CONFLICT，不记录新代
    d3 = store.resolve(TENANT, "key-1", params_b, "job-3")
    assert d3.kind == "conflict" and d3.code == IDEMPOTENCY_CONFLICT and d3.http_status == 409
    assert d3.record == rec1 and len(store.history(TENANT, "key-1")) == 1

    # 过期前 0.001s 仍重放
    clock.advance(59.999)
    assert store.resolve(TENANT, "key-1", params_a, "job-x").kind == "replay"
    assert store.is_expired(rec1) is False

    # 到达 expires_at 即过期：允许重新入队，新 generation 并记录历史
    clock.advance(0.001)  # now == 1060.0
    assert store.is_expired(rec1) is True
    d4 = store.resolve(TENANT, "key-1", params_a, "job-4")
    assert d4.kind == "new" and d4.code == IDEMPOTENCY_EXPIRED_REENQUEUED
    rec2 = d4.record
    assert rec2.generation == 2 and rec2.job_id == "job-4"
    assert rec2.created_at == 1060.0 and rec2.expires_at == 1120.0
    assert d4.expired_record == rec1
    hist = store.history(TENANT, "key-1")
    assert [r.generation for r in hist] == [1, 2]
    assert [r.job_id for r in hist] == ["job-1", "job-4"]
    assert store.latest(TENANT, "key-1") == rec2

    # 过期后换参数也允许重新入队（TTL 约束只看未过期的当前代）
    clock.advance(60.0)
    d5 = store.resolve(TENANT, "key-1", params_b, "job-5")
    assert d5.code == IDEMPOTENCY_EXPIRED_REENQUEUED and d5.record.generation == 3
    assert d5.expired_record.generation == 2
    assert [r.generation for r in store.history(TENANT, "key-1")] == [1, 2, 3]

    # 不同租户同键完全隔离，各自从第 1 代开始
    other = store.resolve(OTHER_TENANT, "key-1", params_a, "job-b1")
    assert other.kind == "new" and other.code == IDEMPOTENCY_NEW
    assert other.record.generation == 1 and other.record.tenant_id == OTHER_TENANT
    assert [r.job_id for r in store.history(OTHER_TENANT, "key-1")] == ["job-b1"]
    assert len(store.all_records()) == 4  # tenant-a 3 代 + tenant-b 1 代

    # 非法输入
    with pytest.raises(InvariantViolation):
        IdempotencyStore(0.0, clock=clock)
    with pytest.raises(InvariantViolation):
        IdempotencyStore(10.0, clock="not-callable")  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation) as exc:
        store.resolve(TENANT, "key-bad-params", {"bad": object()}, "job-z")
    assert exc.value.code == "INVALID_IDEMPOTENCY_PARAMS"


def test_queue_submit_idempotency_ttl_expiry_requeues_new_job():
    clock = EpochClock(2000.0)
    pol = _policy(idempotency_ttl_s=100.0, max_attempts=3)
    q = QueueContract(pol, clock=clock)

    s1 = _submit(q, "req-1", params={"part": "plate"}, submitted_by="u-1")
    assert s1.ok and s1.code == SUBMITTED and s1.http_status == 201
    j1 = s1.job
    assert s1.idempotency_record.generation == 1
    assert s1.idempotency_record.expires_at == 2100.0

    # TTL 内同键同参重放：不新建 job、不重复扣配额
    s2 = _submit(q, "req-1", params={"part": "plate"}, submitted_by="u-2")
    assert s2.ok and s2.code == IDEMPOTENCY_REPLAY and s2.http_status == 200 and s2.replayed is True
    assert s2.job.job_id == j1.job_id and s2.job.submitted_by == "u-1"
    assert len(q.jobs()) == 1
    # 同键异参 → 409
    s3 = _submit(q, "req-1", params={"part": "bracket"})
    assert not s3.ok and s3.code == IDEMPOTENCY_CONFLICT and s3.http_status == 409
    assert s3.replayed is True and len(q.jobs()) == 1
    # 同键同参但换了项目 → 仍视为异参 409
    s4 = _submit(q, "req-1", params={"part": "plate"}, project_id="proj-2")
    assert s4.code == IDEMPOTENCY_CONFLICT and len(q.jobs()) == 1

    # TTL 过期后允许重新入队：新 job + 新代幂等记录 + 旧记录保留在历史
    clock.advance(100.0)
    s5 = _submit(q, "req-1", params={"part": "plate"}, submitted_by="u-1")
    assert s5.ok and s5.code == SUBMITTED_AFTER_EXPIRY and s5.http_status == 201
    j2 = s5.job
    assert j2.job_id != j1.job_id and j2.status == "queued"
    assert s5.idempotency_record.generation == 2
    assert s5.superseded_record is not None and s5.superseded_record.generation == 1
    assert s5.superseded_record.job_id == j1.job_id
    assert len(q.jobs()) == 2
    hist = q.idempotency_store.history(TENANT, "req-1")
    assert [r.generation for r in hist] == [1, 2]
    assert [r.job_id for r in hist] == [j1.job_id, j2.job_id]
    assert q.get_job(j1.job_id).status == "queued"  # 旧 job 留痕不动

    # 新 job 正常执行到 succeeded
    assert q.lease(j2.job_id, "w1").code == LEASED
    assert q.start(j2.job_id, "w1").code == STARTED
    done = q.complete(j2.job_id, "w1")
    assert done.ok and done.code == COMPLETED and done.job.status == "succeeded"
    # 已完成终态：再次 complete → INVALID_QUEUE_STATE
    assert q.complete(j2.job_id, "w1").code == INVALID_QUEUE_STATE
    # 不同租户同键互不影响
    sb = _submit(q, "req-1", params={"part": "plate"}, tenant_id=OTHER_TENANT)
    assert sb.ok and sb.code == SUBMITTED and sb.job.job_id not in (j1.job_id, j2.job_id)


# =========================================================================== #
# 9) 取消语义（全七态）
# =========================================================================== #
def test_cancel_queued_is_immediate_and_releases_reservation():
    clock = EpochClock(4000.0)
    led = _ledger(1000.0)
    q = QueueContract(_policy(), clock=clock, ledger=led)
    res = led.reserve(DIM, 100, "cancel-q-res")
    sub = _submit(q, "cancel-q-key", reserve_entry_id=res.entry.entry_id)
    job_id = sub.job.job_id
    assert led.used(DIM) == 100.0

    c = q.cancel(job_id, actor="u-editor", reason="user canceled")
    assert c.ok and c.code == CANCELED and c.http_status == 200
    assert c.job.status == "canceled" and c.job.cancel_requested is False
    assert c.job.lease_owner is None and c.job.cancel_requested_by == "u-editor"
    assert c.release_result is not None and c.release_result.ok
    assert led.used(DIM) == 0.0 and led.verify_invariants() == ()
    tr = c.cancel_transition
    assert isinstance(tr, CancelTransition)
    assert tr.outcome == CANCEL_OUTCOME_CANCELED
    assert tr.from_status == "queued" and tr.to_status == "canceled"
    assert tr.cancel_requested is False and tr.actor == "u-editor" and tr.reason == "user canceled"
    assert tr.release_triggered is True and tr.release_entry_id == c.release_result.entry.entry_id
    assert tr.conflict_code is None

    # 终态不可逆取消：再次取消 → 409 CANCEL_CONFLICT，不重复释放
    again = q.cancel(job_id, actor="u-editor")
    assert not again.ok and again.code == CANCEL_CONFLICT and again.http_status == 409
    assert again.job.status == "canceled"
    assert again.cancel_transition.outcome == CANCEL_OUTCOME_CONFLICT
    assert again.cancel_transition.conflict_code == CANCEL_CONFLICT
    assert again.cancel_transition.release_triggered is False
    assert led.used(DIM) == 0.0 and len(led.entries()) == 2
    assert q.cancel_history(job_id)[-1] == again.cancel_transition
    assert q.cancel_history() == q.cancel_history(job_id)


def test_cancel_leased_and_running_is_cooperative_then_releases():
    # -------- leased：先标记 cancel_requested，worker 确认后才进 canceled --------
    clock = EpochClock(4100.0)
    led = _ledger(1000.0)
    q = QueueContract(_policy(), clock=clock, ledger=led)
    res = led.reserve(DIM, 100, "cancel-l-res")
    sub = _submit(q, "cancel-l-key", reserve_entry_id=res.entry.entry_id)
    job_id = sub.job.job_id
    assert q.lease(job_id, "worker-1").code == LEASED
    assert led.used(DIM) == 100.0

    c1 = q.cancel(job_id, actor="u-editor", reason="stop please")
    assert c1.ok and c1.code == CANCEL_REQUESTED and c1.http_status == 202
    assert c1.job.status == "leased" and c1.job.cancel_requested is True
    assert c1.job.cancel_requested_by == "u-editor" and c1.job.cancel_reason == "stop please"
    assert c1.release_result is None and led.used(DIM) == 100.0  # 尚未到终态，不释放
    tr = c1.cancel_transition
    assert tr.outcome == CANCEL_OUTCOME_REQUESTED
    assert tr.from_status == "leased" and tr.to_status == "leased"
    assert tr.cancel_requested is True and tr.release_triggered is False

    # 重复取消：幂等返回 202 CANCEL_REQUESTED
    c2 = q.cancel(job_id, actor="u-editor", reason="still stop")
    assert c2.ok and c2.code == CANCEL_REQUESTED and c2.http_status == 202 and c2.replayed is True
    assert c2.job.status == "leased" and c2.job.cancel_requested is True

    # 未请求 cancel 时不能 confirm_cancel（另一任务单独验证）
    sub_nr = _submit(q, "cancel-nr-key")
    noreq = q.confirm_cancel(sub_nr.job.job_id, "w")
    assert noreq.code in (CANCEL_NOT_REQUESTED, INVALID_QUEUE_STATE) or noreq.code == CANCEL_NOT_REQUESTED

    # worker 合作式确认：错误 owner 拒绝，正确 owner → canceled + 释放预占
    wrong = q.confirm_cancel(job_id, "worker-other")
    assert not wrong.ok and wrong.code == LEASE_OWNER_MISMATCH and wrong.http_status == 409
    assert q.get_job(job_id).status == "leased" and led.used(DIM) == 100.0

    done = q.confirm_cancel(job_id, "worker-1", reason="stopped at safe point")
    assert done.ok and done.code == CANCELED and done.http_status == 200
    assert done.job.status == "canceled" and done.job.cancel_requested is False
    assert done.job.lease_owner is None and done.job.lease_expires_at is None
    assert done.release_result is not None and done.release_result.ok
    assert led.used(DIM) == 0.0 and led.verify_invariants() == ()
    tr2 = done.cancel_transition
    assert tr2.outcome == CANCEL_OUTCOME_CANCELED
    assert tr2.from_status == "leased" and tr2.to_status == "canceled"
    assert tr2.release_triggered is True and tr2.actor == "worker-1"
    # 终态后再确认 / 再取消 → 409 冲突
    assert q.confirm_cancel(job_id, "worker-1").code == CANCEL_CONFLICT
    assert q.cancel(job_id, actor="u-editor").code == CANCEL_CONFLICT

    # -------- running：运行中取消请求 → complete 被拒；confirm 后 canceled + 释放 --------
    clock2 = EpochClock(4200.0)
    led2 = _ledger(1000.0)
    q2 = QueueContract(_policy(), clock=clock2, ledger=led2)
    res2 = led2.reserve(DIM, 200, "cancel-r-res")
    sub2 = _submit(q2, "cancel-r-key", reserve_entry_id=res2.entry.entry_id)
    job2 = sub2.job.job_id
    assert q2.lease(job2, "worker-2").ok and q2.start(job2, "worker-2").ok
    assert q2.confirm_cancel(job2, "worker-2").code == CANCEL_NOT_REQUESTED
    c = q2.cancel(job2, actor="u-admin", reason="abort run")
    assert c.ok and c.code == CANCEL_REQUESTED and c.http_status == 202
    assert c.job.status == "running" and c.job.cancel_requested is True
    assert led2.used(DIM) == 200.0
    # 取消已请求：worker 不能把任务标成功，必须走 confirm_cancel / fail
    blocked = q2.complete(job2, "worker-2")
    assert not blocked.ok and blocked.code == CANCEL_REQUESTED_CONFLICT and blocked.http_status == 409
    assert q2.get_job(job2).status == "running"
    done2 = q2.confirm_cancel(job2, "worker-2")
    assert done2.ok and done2.code == CANCELED and done2.job.status == "canceled"
    assert led2.used(DIM) == 0.0 and led2.verify_invariants() == ()
    assert done2.cancel_transition.from_status == "running"
    assert done2.cancel_transition.to_status == "canceled"
    assert done2.cancel_transition.release_triggered is True

    # -------- running 且 cancel_requested：worker 上报失败也按取消处理 --------
    clock3 = EpochClock(4300.0)
    led3 = _ledger(1000.0)
    q3 = QueueContract(_policy(), clock=clock3, ledger=led3)
    res3 = led3.reserve(DIM, 300, "cancel-rf-res")
    sub3 = _submit(q3, "cancel-rf-key", reserve_entry_id=res3.entry.entry_id)
    job3 = sub3.job.job_id
    q3.lease(job3, "worker-3")
    q3.start(job3, "worker-3")
    q3.cancel(job3, actor="u-admin", reason="abort")
    f = q3.fail(job3, "worker-3", "EXEC_TIMEOUT", "killed")
    assert f.ok and f.code == CANCELED and f.job.status == "canceled"
    assert f.release_result is not None and f.release_result.ok
    assert led3.used(DIM) == 0.0 and led3.verify_invariants() == ()
    assert f.cancel_transition.outcome == CANCEL_OUTCOME_CANCELED


def test_cancel_terminal_states_return_explicit_conflict():
    clock = EpochClock(4500.0)
    pol = _policy(max_attempts=3)

    # succeeded
    q = QueueContract(pol, clock=clock)
    j = _submit(q, "term-s").job.job_id
    q.lease(j, "w1")
    q.start(j, "w1")
    assert q.complete(j, "w1").code == COMPLETED
    c = q.cancel(j, actor="u-1")
    assert not c.ok and c.code == CANCEL_CONFLICT and c.http_status == 409
    assert c.job.status == "succeeded" and c.cancel_transition.outcome == CANCEL_OUTCOME_CONFLICT
    assert c.cancel_transition.from_status == "succeeded" and c.cancel_transition.to_status == "succeeded"
    assert c.cancel_transition.conflict_code == CANCEL_CONFLICT and c.release_result is None
    assert q.get_job(j).status == "succeeded"

    # failed（DLQ）
    j2 = _submit(q, "term-f").job.job_id
    q.lease(j2, "w1")
    q.start(j2, "w1")
    assert q.fail(j2, "w1", "VALIDATION_ERROR", "bad").job.status == "failed"
    c2 = q.cancel(j2, actor="u-1")
    assert c2.code == CANCEL_CONFLICT and c2.job.status == "failed"
    assert c2.cancel_transition.from_status == "failed"

    # timed_out
    led = _ledger(1000.0)
    q2 = QueueContract(pol, clock=clock, ledger=led)
    res = led.reserve(DIM, 50, "term-t-res")
    j3 = _submit(q2, "term-t", reserve_entry_id=res.entry.entry_id).job.job_id
    q2.lease(j3, "w1")
    q2.start(j3, "w1")
    t = q2.timeout(j3, "w1", "exceeded wall clock")
    assert t.ok and t.code == TIMED_OUT and t.job.status == "timed_out"
    assert t.job.error_code == "EXEC_TIMEOUT" and led.used(DIM) == 0.0
    c3 = q2.cancel(j3, actor="u-1")
    assert c3.code == CANCEL_CONFLICT and c3.job.status == "timed_out"
    assert c3.cancel_transition.from_status == "timed_out"
    assert led.verify_invariants() == ()

    # canceled（已终态）
    j4 = _submit(q2, "term-c").job.job_id
    assert q2.cancel(j4, actor="u-1").code == CANCELED
    c4 = q2.cancel(j4, actor="u-1")
    assert c4.code == CANCEL_CONFLICT and c4.job.status == "canceled"

    # 未知任务
    assert q.cancel("nonexistent-job", actor="u-1").code == JOB_NOT_FOUND
    assert q.confirm_cancel("nonexistent-job", "w1").code == JOB_NOT_FOUND


def test_queue_lease_expiry_reaper_and_state_guards():
    clock = EpochClock(5000.0)
    pol = _policy(max_attempts=2, lease_ttl_s=50.0, base_delay_s=10.0, backoff_factor=2.0, max_delay_s=100.0, jitter_ratio=0.0)
    q = QueueContract(pol, clock=clock)
    j = _submit(q, "reap-1").job.job_id
    l1 = q.lease(j, "w1")
    assert l1.ok and l1.job.lease_expires_at == 5050.0
    # 状态守卫
    assert q.start(j, "w2").code == LEASE_OWNER_MISMATCH
    assert q.complete(j, "w1").code == INVALID_QUEUE_STATE  # leased 不能直接 complete
    assert q.start(j, "w1").code == STARTED
    # 租约过期后再 start/complete 会拒绝（运行中过期由 reaper 处理）
    clock.advance(50.0)  # t=5050 → lease expired
    assert q.start(j, "w1").code == INVALID_QUEUE_STATE  # 已 running
    assert q.complete(j, "w1").code == COMPLETED  # running 完成不受 lease 到期拦截（reaper 前完成）
    # 用新任务测试 reaper
    j2 = _submit(q, "reap-2").job.job_id
    q.lease(j2, "w1")  # attempts=1 lease_expires=5100
    clock.advance(60.0)  # t=5160 > 5100
    reaped = q.reap_expired_leases()
    assert len(reaped) == 1 and reaped[0].code == RETRY_SCHEDULED
    job2 = q.get_job(j2)
    assert job2.status == "queued" and job2.attempts == 1 and job2.lease_owner is None
    assert job2.last_error_code == "LEASE_EXPIRED" and job2.next_attempt_at == pytest.approx(5120.0)
    # 未到期不可租
    early = q.lease(j2, "w2")
    assert early.code == NOT_YET_DUE and early.retry_delay_s == pytest.approx(10.0)
    clock.advance(10.0)
    l2 = q.lease(j2, "w2")
    assert l2.ok and l2.job.attempts == 2
    q.start(j2, "w2")
    clock.advance(60.0)  # 第二次租约过期且 attempts == max_attempts → DLQ
    reaped2 = q.reap_expired_leases()
    assert len(reaped2) == 1 and reaped2[0].code == DEAD_LETTERED
    assert reaped2[0].dead_letter.source_reason == DLQ_SOURCE_MAX_ATTEMPTS_EXCEEDED
    assert reaped2[0].dead_letter.last_error_code == "LEASE_EXPIRED"
    assert q.get_job(j2).status == "failed" and q.get_job(j2).error_code == MAX_ATTEMPTS_EXCEEDED
    assert q.reap_expired_leases() == ()

    # 已请求取消的租约过期 → 直接 canceled 并释放预占
    led = _ledger(1000.0)
    q2 = QueueContract(pol, clock=clock, ledger=led)
    res = led.reserve(DIM, 80, "reap-cancel-res")
    jc = _submit(q2, "reap-cancel", reserve_entry_id=res.entry.entry_id).job.job_id
    q2.lease(jc, "w1")
    assert q2.cancel(jc, actor="u-1", reason="cancel").code == CANCEL_REQUESTED
    clock.advance(60.0)
    reaped3 = q2.reap_expired_leases()
    assert len(reaped3) == 1 and reaped3[0].code == CANCELED
    assert reaped3[0].job.status == "canceled"
    assert reaped3[0].release_result is not None and reaped3[0].release_result.ok
    assert led.used(DIM) == 0.0 and led.verify_invariants() == ()


def test_queue_cross_tenant_ledger_mismatch_fails_closed():
    led = _ledger(1000.0, TENANT)
    q = QueueContract(_policy(), clock=EpochClock(6000.0), ledger=led)
    with pytest.raises(CrossTenantAccessError) as exc:
        _submit(q, "xt-1", tenant_id=OTHER_TENANT)
    assert exc.value.code == "CROSS_TENANT_DENIED"
    assert q.jobs() == ()


# =========================================================================== #
# 10) v1.1 增补 Schema：结构 + 正例 + 负例
# =========================================================================== #
def _walk_schema_nodes(node, path="$"):
    if isinstance(node, dict):
        yield path, node
        for key, val in node.items():
            if key in ("$defs", "properties"):
                for k, v in val.items():
                    yield from _walk_schema_nodes(v, f"{path}.{key}.{k}")
            elif key in ("allOf", "oneOf", "anyOf"):
                for i, sub in enumerate(val):
                    yield from _walk_schema_nodes(sub, f"{path}.{key}[{i}]")
            elif key in ("if", "then", "else", "items", "additionalProperties") and isinstance(val, (dict, list)):
                if isinstance(val, dict):
                    yield from _walk_schema_nodes(val, f"{path}.{key}")
                else:
                    for i, sub in enumerate(val):
                        yield from _walk_schema_nodes(sub, f"{path}.{key}[{i}]")


def test_v1_1_schema_structure_is_closed_and_binds_every_kind():
    path = cloud_contract_v1_1_schema_path()
    assert path == REPO_ROOT / "docs" / "schema" / "cloud_contract.v1_1.schema.json"
    assert path.exists()
    schema = load_cloud_contract_v1_1_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.1"
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert set(schema["required"]) == {"schema_version", "kind", "payload"}
    assert schema["properties"]["schema_version"]["const"] == CLOUD_CONTRACT_V1_1_VERSION
    assert set(schema["properties"]["kind"]["enum"]) == set(CONTRACT_V1_1_KINDS)
    assert set(CONTRACT_V1_1_KINDS.values()) <= set(schema["$defs"])
    # 全层级对象闭合
    for node_path, node in _walk_schema_nodes(schema):
        if node_path == "$.properties.payload":
            continue
        if isinstance(node, dict) and node.get("type") == "object":
            assert node.get("additionalProperties") is False, f"{node_path} 未闭合 additionalProperties:false"
    object_defs = [k for k, v in schema["$defs"].items() if v.get("type") == "object"]
    assert set(object_defs) >= {
        "LedgerEntry",
        "QueuePolicy",
        "DeadLetterEntry",
        "CancelTransition",
        "IdempotencyRecord",
        "DlqAuditRecord",
    }
    for name in object_defs:
        assert schema["$defs"][name]["additionalProperties"] is False, name
    # 5 个 kind 全部有 if/then 绑定
    bound = {sub["if"]["properties"]["kind"]["const"] for sub in schema["allOf"]}
    assert bound == set(CONTRACT_V1_1_KINDS)
    # v1 文件零破坏：仍是 v1、仍有 10 个对象定义
    v1 = json.loads((REPO_ROOT / "docs" / "schema" / "cloud_contract.v1.schema.json").read_text(encoding="utf-8"))
    assert v1["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1"
    assert len([k for k, v in v1["$defs"].items() if v.get("type") == "object"]) == 10


def test_v1_1_schema_positive_samples_for_all_kinds():
    led = _ledger(1000.0)
    r = led.reserve(DIM, 100, "sch-res")
    s = led.settle(r.entry.entry_id, 80, "sch-settle")
    r2 = led.reserve(DIM, 50, "sch-res2")
    rel = led.release(r2.entry.entry_id, "sch-rel")
    rev = led.reverse(s.entry.entry_id, "sch-rev", reason="audit")
    for entry in (r.entry, s.entry, rel.entry, rev.entry, r2.entry):
        _assert_schema_ok("ledger_entry", entry.to_dict())

    pol = _policy()
    _assert_schema_ok("queue_policy", pol.to_dict())

    # DLQ 三种状态（pending / requeued / discarded）
    clock = EpochClock(7000.0)
    q = QueueContract(pol, clock=clock)
    j = _submit(q, "sch-dlq").job.job_id
    q.lease(j, "w1")
    q.start(j, "w1")
    dlq = q.fail(j, "w1", "VALIDATION_ERROR", "bad").dead_letter
    pending = q.dlq_inspect(dlq.dlq_id)[0]
    _assert_schema_ok("dead_letter_entry", pending.to_dict())
    requeued = q.dlq_requeue(dlq.dlq_id, "ops-1", "retry").dead_letter
    _assert_schema_ok("dead_letter_entry", requeued.to_dict())

    j2 = _submit(q, "sch-dlq-2").job.job_id
    q.lease(j2, "w1")
    q.start(j2, "w1")
    dlq2 = q.fail(j2, "w1", "POISON_MESSAGE", "bad").dead_letter
    discarded = q.dlq_discard(dlq2.dlq_id, "ops-1", "not reproducible").dead_letter
    _assert_schema_ok("dead_letter_entry", discarded.to_dict())

    # CancelTransition 三种 outcome
    led2 = _ledger(1000.0)
    q2 = QueueContract(pol, clock=clock, ledger=led2)
    res = led2.reserve(DIM, 30, "sch-c-res")
    jq = _submit(q2, "sch-c", reserve_entry_id=res.entry.entry_id).job.job_id
    canceled_tr = q2.cancel(jq, actor="u-1", reason="cancel").cancel_transition
    conflict_tr = q2.cancel(jq, actor="u-1").cancel_transition
    jr = _submit(q2, "sch-c2").job.job_id
    q2.lease(jr, "w1")
    q2.start(jr, "w1")
    requested_tr = q2.cancel(jr, actor="u-1", reason="stop").cancel_transition
    for tr, expected_outcome in (
        (canceled_tr, CANCEL_OUTCOME_CANCELED),
        (requested_tr, CANCEL_OUTCOME_REQUESTED),
        (conflict_tr, CANCEL_OUTCOME_CONFLICT),
    ):
        assert tr.outcome == expected_outcome
        _assert_schema_ok("cancel_transition", tr.to_dict())

    # IdempotencyRecord
    q3 = QueueContract(_policy(idempotency_ttl_s=10.0), clock=EpochClock(7100.0))
    rec = _submit(q3, "sch-idem").idempotency_record
    _assert_schema_ok("idempotency_record", rec.to_dict())


def test_v1_1_schema_negative_samples_are_rejected():
    schema = load_cloud_contract_v1_1_schema()

    def _bad(kind: str, payload: dict) -> None:
        assert validate_cloud_v1_1_document(kind, payload, schema), f"负例应被拦：{kind} {payload}"

    # 信封层
    good_ledger = LedgerEntry(
        entry_id="neg-entry-1",
        tenant_id=TENANT,
        kind=ENTRY_KIND_RESERVE,
        dimension=DIM,
        amount=10.0,
        balance_delta=10.0,
        timestamp="2027-01-01T10:00:00Z",
        idempotency_key="neg-key-1",
        sequence=1,
        reason="reserved",
    ).to_dict()
    base = {"schema_version": CLOUD_CONTRACT_V1_1_VERSION, "kind": "ledger_entry", "payload": good_ledger}
    from ais.spec.schema import lightweight_validate

    assert lightweight_validate(base, schema, schema, "$") == []
    assert lightweight_validate({**base, "schema_version": "cloud-contract.v1"}, schema, schema, "$")
    assert lightweight_validate({**base, "kind": "unknown_kind"}, schema, schema, "$")
    assert lightweight_validate({**base, "extra": 1}, schema, schema, "$")
    assert lightweight_validate({"schema_version": CLOUD_CONTRACT_V1_1_VERSION, "kind": "ledger_entry"}, schema, schema, "$")
    # kind 与 payload 不匹配
    assert lightweight_validate(
        {"schema_version": CLOUD_CONTRACT_V1_1_VERSION, "kind": "queue_policy", "payload": good_ledger},
        schema,
        schema,
        "$",
    )

    # LedgerEntry 负例
    _bad("ledger_entry", {**good_ledger, "kind": "refund"})
    _bad("ledger_entry", {**good_ledger, "dimension": "galaxy"})
    _bad("ledger_entry", {**good_ledger, "amount": -1})
    _bad("ledger_entry", {**good_ledger, "sequence": 0})
    _bad("ledger_entry", {**good_ledger, "entry_hash": "zz"})
    _bad("ledger_entry", {**good_ledger, "tenant_id": "BAD TENANT"})
    _bad("ledger_entry", {**good_ledger, "idempotency_key": "bad\nkey"})
    _bad("ledger_entry", {**good_ledger, "unknown_field": 1})
    _bad("ledger_entry", {**good_ledger, "timestamp": "2027"})
    # settle 缺 related_entry_id；reverse 缺非空 reason
    settle_no_rel = {k: v for k, v in good_ledger.items() if k != "related_entry_id"}
    _bad("ledger_entry", {**settle_no_rel, "kind": "settle", "amount": 5, "balance_delta": 0})
    _bad(
        "ledger_entry",
        {**good_ledger, "kind": "reverse", "related_entry_id": "some-settle", "reason": ""},
    )

    # QueuePolicy 负例
    good_pol = _policy().to_dict()
    _bad("queue_policy", {**good_pol, "max_attempts": 0})
    _bad("queue_policy", {**good_pol, "backoff_factor": 0.5})
    _bad("queue_policy", {**good_pol, "jitter_ratio": 1.5})
    _bad("queue_policy", {**good_pol, "lease_ttl_s": 0})
    _bad("queue_policy", {**good_pol, "idempotency_ttl_s": 0})
    _bad("queue_policy", {**good_pol, "dlq_retention_days": 0})
    _bad("queue_policy", {**good_pol, "non_retryable_errors": ["bad code"]})
    _bad("queue_policy", {**good_pol, "non_retryable_errors": ["VALIDATION_ERROR", "VALIDATION_ERROR"]})
    _bad("queue_policy", {**good_pol, "extra": 1})
    missing = {k: v for k, v in good_pol.items() if k != "max_attempts"}
    _bad("queue_policy", missing)

    # DeadLetterEntry 负例
    clock = EpochClock(8000.0)
    q = QueueContract(_policy(), clock=clock)
    j = _submit(q, "neg-dlq").job.job_id
    q.lease(j, "w1")
    q.start(j, "w1")
    good_dlq = q.fail(j, "w1", "VALIDATION_ERROR", "bad").dead_letter.to_dict()
    _assert_schema_ok("dead_letter_entry", good_dlq)
    _bad("dead_letter_entry", {**good_dlq, "status": "requeued"})  # 缺 requeued_job_id / resolved_at
    _bad("dead_letter_entry", {**good_dlq, "status": "discarded"})  # 缺 discard_reason / resolved_at
    _bad("dead_letter_entry", {**good_dlq, "status": "paused"})
    _bad("dead_letter_entry", {**good_dlq, "source_reason": "MYSTERY"})
    _bad("dead_letter_entry", {**good_dlq, "error_code": "bad code"})
    _bad("dead_letter_entry", {**good_dlq, "audit_trail": []})
    _bad("dead_letter_entry", {**good_dlq, "attempts": 0})
    _bad("dead_letter_entry", {**good_dlq, "extra": 1})

    # CancelTransition 负例
    led = _ledger(1000.0)
    q2 = QueueContract(_policy(), clock=clock, ledger=led)
    res = led.reserve(DIM, 10, "neg-c-res")
    jc = _submit(q2, "neg-c", reserve_entry_id=res.entry.entry_id).job.job_id
    good_tr = q2.cancel(jc, actor="u-1", reason="x").cancel_transition.to_dict()
    _assert_schema_ok("cancel_transition", good_tr)
    _bad("cancel_transition", {**good_tr, "outcome": "canceled", "to_status": "failed"})
    _bad("cancel_transition", {**good_tr, "status": "x"})
    _bad("cancel_transition", {**good_tr, "outcome": "mystery"})
    requested_like = {**good_tr, "outcome": "cancel_requested", "cancel_requested": False, "to_status": "queued"}
    _bad("cancel_transition", requested_like)
    conflict_like = {**good_tr, "outcome": "conflict"}
    conflict_like.pop("conflict_code", None)
    _bad("cancel_transition", conflict_like)
    _bad("cancel_transition", {**good_tr, "actor": "BAD ACTOR"})
    _bad("cancel_transition", {**good_tr, "extra": 1})

    # IdempotencyRecord 负例
    q3 = QueueContract(_policy(), clock=clock)
    good_rec = _submit(q3, "neg-idem").idempotency_record.to_dict()
    _assert_schema_ok("idempotency_record", good_rec)
    _bad("idempotency_record", {**good_rec, "fingerprint": "abc"})
    _bad("idempotency_record", {**good_rec, "fingerprint": "Z" * 64})
    _bad("idempotency_record", {**good_rec, "generation": 0})
    _bad("idempotency_record", {**good_rec, "created_at": -1})
    _bad("idempotency_record", {**good_rec, "expires_at": -1})
    _bad("idempotency_record", {**good_rec, "tenant_id": "BAD"})
    _bad("idempotency_record", {**good_rec, "extra": 1})
    missing_rec = {k: v for k, v in good_rec.items() if k != "job_id"}
    _bad("idempotency_record", missing_rec)


# =========================================================================== #
# 11) 纯 stdlib / 零网络 / 零 DB / 零 server.py 引用 / 导出完整性
# =========================================================================== #
FORBIDDEN_IMPORT_TOKENS = (
    "import socket",
    "from socket",
    "import requests",
    "from requests",
    "import httpx",
    "from httpx",
    "import urllib",
    "from urllib",
    "import http.client",
    "from http",
    "import boto3",
    "import botocore",
    "import psycopg",
    "import sqlalchemy",
    "import redis",
    "import subprocess",
    "import asyncio",
    "os.environ",
)

ALLOWED_TOP_IMPORTS = {
    "__future__",
    "hashlib",
    "json",
    "math",
    "re",
    "threading",
    "time",
    "uuid",
    "dataclasses",
    "datetime",
    "pathlib",
    "typing",
    "ais",
}
DISALLOWED_TOP_IMPORTS = {
    "socket",
    "asyncio",
    "subprocess",
    "urllib",
    "http",
    "requests",
    "httpx",
    "sqlite3",
    "redis",
    "psycopg",
    "psycopg2",
    "sqlalchemy",
    "boto3",
    "botocore",
}


def test_cloud_package_new_modules_stdlib_only_and_no_server_references():
    py_files = sorted(CLOUD_PKG.glob("*.py"))
    # 第三棒增补 observability.py 与 service_contract.py（仅文件名集合断言更新，其余不动）
    assert {p.name for p in py_files} == {
        "__init__.py",
        "models.py",
        "rbac.py",
        "metering.py",
        "ledger.py",
        "queue_contract.py",
        "observability.py",
        "service_contract.py",
        # C7：连接器协议运行时（纯 stdlib，零 http/socket/urllib 导入；回环 HTTP 在 ais/connector_loopback.py）
        "connector_runtime.py",
    }
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_IMPORT_TOKENS:
            assert token not in src, f"{path.name} 出现禁止的依赖/调用：{token}"
        assert "ais.server" not in src, path.name
        assert "docker " not in src and "kubectl" not in src, path.name
        if path.name in ("ledger.py", "queue_contract.py"):
            assert "server.py" not in src, path.name
            assert "server" not in src.lower(), path.name

    # 第二棒两个模块的 import 只用标准库白名单 + 本包/本地 schema 校验函数
    for name in ("ledger.py", "queue_contract.py"):
        tree = ast.parse((CLOUD_PKG / name).read_text(encoding="utf-8"))
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    roots.add(node.module.split(".")[0])
        assert roots <= ALLOWED_TOP_IMPORTS, (name, roots - ALLOWED_TOP_IMPORTS)
        assert not (roots & DISALLOWED_TOP_IMPORTS), (name, roots & DISALLOWED_TOP_IMPORTS)

    # 不新增依赖
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for dep in ("boto3", "psycopg", "sqlalchemy", "redis", "kubernetes"):
        assert dep not in pyproject

    # ais/server.py 零改动 / 不引用 ais.cloud
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "ais.cloud" not in server_src and "ais/cloud" not in server_src
    assert "/api/cloud" not in server_src and "/api/v3" not in server_src


def test_cloud_package_exports_preserve_v1_and_add_v2_symbols():
    import ais.cloud as cloud

    assert len(cloud.__all__) == len(set(cloud.__all__))
    expected_v1_exports = {
        "Tenant",
        "Principal",
        "Role",
        "Permission",
        "QuotaPlan",
        "QuotaLedgerEntry",
        "UsageState",
        "CloudJob",
        "CloudJobStatus",
        "ALLOWED_JOB_TRANSITIONS",
        "AuditEvent",
        "authorize",
        "AuthDecision",
        "check_and_reserve_quota",
        "QuotaDecision",
        "QuotaRequest",
        "load_cloud_contract_schema",
        "validate_cloud_document",
        "cloud_contract_schema_path",
    }
    assert expected_v1_exports <= set(cloud.__all__)
    expected_v2_exports = {
        "QuotaLedger",
        "LedgerEntry",
        "LedgerResult",
        "LEDGER_ENTRY_KINDS",
        "LEDGER_CODES",
        "LEDGER_HTTP_STATUS",
        "QueuePolicy",
        "QueueContract",
        "QueueJob",
        "QueueResult",
        "compute_retry_delay_s",
        "is_retryable_error",
        "IdempotencyStore",
        "IdempotencyRecord",
        "IdempotencyDecision",
        "fingerprint_params",
        "DeadLetterEntry",
        "DlqAuditRecord",
        "CancelTransition",
        "CLOUD_CONTRACT_V1_1_VERSION",
        "CONTRACT_V1_1_KINDS",
        "load_cloud_contract_v1_1_schema",
        "validate_cloud_v1_1_document",
        "cloud_contract_v1_1_schema_path",
    }
    assert expected_v2_exports <= set(cloud.__all__)
    for name in cloud.__all__:
        assert hasattr(cloud, name), name


def test_ledger_and_queue_operations_make_zero_socket_calls(monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("配额账本 / 队列契约代码不应创建任何 socket")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)

    led = _ledger(1000.0)
    r = led.reserve(DIM, 100, "net-res")
    s = led.settle(r.entry.entry_id, 80, "net-settle")
    assert led.reverse(s.entry.entry_id, "net-rev", reason="audit").ok
    r2 = led.reserve(DIM, 100, "net-res2")
    assert led.release(r2.entry.entry_id, "net-rel").ok
    assert led.verify_invariants() == ()

    clock = EpochClock(9000.0)
    q = QueueContract(_policy(), clock=clock, ledger=led)
    r3 = led.reserve(DIM, 100, "net-res3")
    sub = _submit(q, "net-key", params={"a": 1}, reserve_entry_id=r3.entry.entry_id)
    j = sub.job.job_id
    assert q.lease(j, "w1").ok and q.start(j, "w1").ok
    assert q.cancel(j, actor="u-1", reason="cleanup").code == CANCEL_REQUESTED
    assert q.confirm_cancel(j, "w1").code == CANCELED
    assert led.used(DIM) == 0.0
    assert led.verify_invariants() == ()
    assert validate_cloud_v1_1_document("ledger_entry", r.entry.to_dict()) == []
    assert validate_cloud_v1_1_document("queue_policy", _policy().to_dict()) == []
    assert load_cloud_contract_v1_1_schema()["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.1"
