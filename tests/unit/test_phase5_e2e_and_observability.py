"""Phase 5 第三棒：端到端内存集成（CloudServiceContract）+ 审计与可观测契约 —— 确定性单元测试。

覆盖（零外部网络调用、零真实云资源、零真实密钥、零 sleep 等待）：
  * Trace 上下文：W3C traceparent 生成 / 解析 / 严格校验（大写、version ff / 非 00、全零、
    段数不符全拒）、child span 续接、入站 traceparent 续接、跨租户 trace 防污染
    （assert_tenant / assert_trace_continuation / 服务层 CROSS_TENANT_DENIED + TRACE_TENANT_MISMATCH）；
  * 指标契约：METRICS_CATALOG 命名（ais_cloud_*）/ 类型 / 单位 / 标签白名单；
    InMemoryMetricsSink 线程安全、拒绝未知指标、拒绝高基数标签（user_id / job_id /
    trace_id / raw_prompt 等）、拒绝未授权标签、数值校验、聚合与 snapshot；
  * 审计契约：ObservabilityAuditEvent 哈希链 append-only、不可变、verify_invariants；
    脱敏校验拒收明文密钥 / token（sk- / AIza / ghp_ / AKIA / Bearer / JWT / PEM /
    ais_ 完整 Key / password=...）与凭据类字段名，异常不回显原文；
  * 端到端：跨租户拒绝（零扣减零入队 + 审计 + 指标）、RBAC 拒绝（viewer 提交 / 取消 →
    PERMISSION_DENIED）、配额不足 429、幂等重放与 409 冲突、主成功链路
    authorize → reserve → submit → lease → start → complete → settle（多退少补）、
    失败进 DLQ 自动释放（不可重试 / 重试耗尽）、取消释放（queued / leased / running /
    终态 409 冲突不释放）、冲正权限（admin / owner 允许，editor / viewer 拒绝）、
    必须带原因、防二次冲正、全链路 verify_invariants() == ()；
  * v1.2 增补 Schema（TraceContext / MetricSample / ObservabilityAuditEvent /
    ServiceCallResult）：结构、全层级 additionalProperties:false、正例全过、负例全拦；
  * ais/cloud 纯 stdlib / 零网络 / 零 DB / 零 server 接线、导出保留 v1/v2 并增补 v3。
"""

from __future__ import annotations

import ast
import json
import socket
import threading
from dataclasses import FrozenInstanceError, replace
from pathlib import Path

import pytest

from ais.cloud import (
    AUDIT_CANCEL,
    AUDIT_CANCEL_CONFIRM,
    AUDIT_COMPLETE,
    AUDIT_FAIL,
    AUDIT_LEASE,
    AUDIT_QUOTA_RELEASE,
    AUDIT_QUOTA_RESERVE,
    AUDIT_QUOTA_REVERSE,
    AUDIT_QUOTA_SETTLE,
    AUDIT_START,
    AUDIT_SUBMIT,
    CANCEL_OUTCOMES,
    CLOUD_CONTRACT_V1_2_VERSION,
    CONTRACT_KINDS,
    CONTRACT_V1_1_KINDS,
    CONTRACT_V1_2_KINDS,
    DIM_EXPORTS,
    DIM_MODEL_TOKENS,
    DRAFT_PLANS,
    FORBIDDEN_LABEL_KEYS,
    LEDGER_OK,
    METRICS_CATALOG,
    METRIC_ALLOWED_LABEL_KEYS,
    METRIC_KINDS,
    METRIC_UNITS,
    OBSERVABILITY_DECISIONS,
    REVERSAL_PERMISSIONS,
    REVERSAL_ROLES,
    SERVICE_ALREADY_REVERSED,
    SERVICE_CALL_OPERATIONS,
    SERVICE_CODES,
    SERVICE_CROSS_TENANT_DENIED,
    SERVICE_HTTP_STATUS,
    SERVICE_IDEMPOTENCY_CONFLICT,
    SERVICE_INVALID_ARGUMENT,
    SERVICE_LEDGER_REJECTED,
    SERVICE_NOT_FOUND,
    SERVICE_OK,
    SERVICE_PERMISSION_DENIED,
    SERVICE_QUOTA_EXCEEDED,
    SERVICE_REASON_MISSING_RESERVATION,
    SERVICE_REASON_REQUIRED,
    SERVICE_REASON_TENANT_NOT_REGISTERED,
    SERVICE_REASON_TRACE_TENANT_MISMATCH,
    SERVICE_STATE_CONFLICT,
    AuditSink,
    CloudServiceContract,
    CrossTenantAccessError,
    InMemoryMetricsSink,
    InvariantViolation,
    MetricDefinition,
    MetricSample,
    ObservabilityAuditEvent,
    ObservabilityBundle,
    Permission,
    Principal,
    QuotaPlan,
    QueuePolicy,
    Role,
    ServiceCallResult,
    TraceContext,
    TraceParent,
    assert_no_plaintext_secret,
    assert_trace_continuation,
    cloud_contract_v1_2_schema_path,
    cloud_contract_v1_1_schema_path,
    cloud_contract_schema_path,
    contract_v1_2_envelope,
    detect_plaintext_secret,
    is_valid_traceparent,
    load_cloud_contract_schema,
    load_cloud_contract_v1_1_schema,
    load_cloud_contract_v1_2_schema,
    parse_traceparent,
    validate_cloud_v1_2_document,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CLOUD_PKG = REPO_ROOT / "ais" / "cloud"
TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
PROJECT = "proj-1"
DIM = DIM_MODEL_TOKENS


# --------------------------------------------------------------------------- #
# 夹具 / 工具
# --------------------------------------------------------------------------- #
class EpochClock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SeqHex:
    """确定性 token_hex（每次调用产出合法且互不相同的十六进制串）。"""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, nbytes: int) -> str:
        self.n += 1
        return f"{self.n:0{nbytes * 2}x}"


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


def _policy(**overrides) -> QueuePolicy:
    base = dict(
        max_attempts=3,
        base_delay_s=10.0,
        backoff_factor=2.0,
        max_delay_s=100.0,
        jitter_ratio=0.2,
        lease_ttl_s=60.0,
        idempotency_ttl_s=3600.0,
        dlq_retention_days=14,
    )
    base.update(overrides)
    return QueuePolicy(**base)


def _principal(role, tenant: str = TENANT_A, pid: str | None = None, **kw) -> Principal:
    role = role if isinstance(role, Role) else Role(role)
    return Principal(principal_id=pid or f"user-{role.value}", tenant_id=tenant, role=role, **kw)


def _make_service(
    *,
    token_limit: float = 1000.0,
    policy: QueuePolicy | None = None,
    start: float = 1_800_000_000.0,
):
    clock = EpochClock(start)
    svc = CloudServiceContract(clock=clock)
    svc.register_tenant(TENANT_A, plan=_plan(token_limit), policy=policy or _policy())
    svc.register_tenant(TENANT_B, plan=DRAFT_PLANS["free"], policy=policy or _policy())
    return svc, clock


def _assert_clean(svc: CloudServiceContract) -> None:
    assert svc.verify_invariants() == ()
    for tid in svc.tenants():
        assert svc.ledger(tid).verify_invariants() == ()
    assert svc.observability.verify_invariants() == ()


def _owner(tenant: str = TENANT_A) -> Principal:
    return _principal("owner", tenant, f"user-owner-{tenant}")


def _submit(svc: CloudServiceContract, principal: Principal, key: str, amount: float = 100.0, **kw):
    return svc.submit_job(
        principal,
        tenant_id=kw.pop("tenant_id", TENANT_A),
        project_id=kw.pop("project_id", PROJECT),
        dimension=kw.pop("dimension", DIM),
        amount=amount,
        idempotency_key=key,
        **kw,
    )


def _run_to_running(svc: CloudServiceContract, job_id: str, worker: str = "worker-1", **kw):
    lease = svc.lease_job(TENANT_A, job_id, worker, **kw)
    assert lease.ok and lease.reason_code == "LEASED", lease
    start = svc.start_job(TENANT_A, job_id, worker, **kw)
    assert start.ok and start.reason_code == "STARTED", start
    return start


def _sample_trace(tenant: str = TENANT_A) -> TraceContext:
    return TraceContext.new(tenant_id=tenant, token_hex=SeqHex())


# =========================================================================== #
# 1) Trace 上下文契约
# =========================================================================== #
def test_trace_context_w3c_traceparent_generation_and_validation():
    tokens = SeqHex()
    trace = TraceContext.new(tenant_id=TENANT_A, token_hex=tokens)
    # 生成顺序：request_id（第 1 个 token）→ trace_id（第 2 个）→ span_id（第 3 个）
    assert trace.request_id == f"req-{1:012x}"
    assert trace.trace_id == f"{2:032x}"
    assert trace.span_id == f"{3:016x}"
    assert trace.version == "00" and trace.flags == "01" and trace.is_sampled
    assert trace.traceparent == f"00-{trace.trace_id}-{trace.span_id}-01"
    assert is_valid_traceparent(trace.traceparent)
    parsed = parse_traceparent(trace.traceparent)
    assert isinstance(parsed, TraceParent)
    assert (parsed.version, parsed.trace_id, parsed.span_id, parsed.flags) == (
        "00",
        trace.trace_id,
        trace.span_id,
        "01",
    )
    assert parsed.to_traceparent() == trace.traceparent
    assert trace.to_dict() == {
        "trace_id": trace.trace_id,
        "span_id": trace.span_id,
        "tenant_id": TENANT_A,
        "request_id": trace.request_id,
        "flags": "01",
        "version": "00",
        "traceparent": trace.traceparent,
    }

    valid = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    assert parse_traceparent(valid).trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"

    bad_traceparents = [
        "",
        None,
        123,
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7",  # 少一段
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",  # 多一段
        "00-4BF92F3577B34DA6A3CE929D0E0E4736-00f067aa0ba902b7-01",  # 大写
        "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",  # version ff 禁止
        "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",  # 非 00 version
        "00-00000000000000000000000000000000-00f067aa0ba902b7-01",  # trace-id 全零
        "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",  # parent-id 全零
        "00-4bf92f3577b34da6a3ce929d0e0e473-00f067aa0ba902b7-01",  # trace-id 太短
        "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902bg-01",  # 非十六进制
    ]
    for bad in bad_traceparents:
        assert not is_valid_traceparent(bad), bad
        with pytest.raises(InvariantViolation):
            parse_traceparent(bad)

    # 字段级非法输入
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="0" * 32, span_id="1" * 16, tenant_id=TENANT_A, request_id="req-1")
    assert ei.value.code == "INVALID_TRACE_ID"
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="a" * 32, span_id="0" * 16, tenant_id=TENANT_A, request_id="req-1")
    assert ei.value.code == "INVALID_SPAN_ID"
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="a" * 32, span_id="1" * 16, parent_span_id="1" * 16, tenant_id=TENANT_A, request_id="req-1")
    assert ei.value.code == "INVALID_PARENT_SPAN_ID"
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="a" * 32, span_id="1" * 16, tenant_id="BAD TENANT", request_id="req-1")
    assert ei.value.code == "INVALID_TENANT_ID"
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="a" * 32, span_id="1" * 16, tenant_id=TENANT_A, request_id="req-1", flags="zz")
    assert ei.value.code == "INVALID_TRACE_FLAGS"
    with pytest.raises(InvariantViolation) as ei:
        TraceContext(trace_id="a" * 32, span_id="1" * 16, tenant_id=TENANT_A, request_id="req-1", version="01")
    assert ei.value.code == "INVALID_TRACE_VERSION"
    # 生成器只产出全零 → 拒绝
    with pytest.raises(InvariantViolation):
        TraceContext.new(tenant_id=TENANT_A, token_hex=lambda n: "0" * (n * 2))


def test_trace_child_span_continuation_and_cross_tenant_pollution_rejected():
    tokens = SeqHex()
    parent = TraceContext.new(tenant_id=TENANT_A, token_hex=tokens)
    child = parent.child(token_hex=tokens)
    assert child.trace_id == parent.trace_id
    assert child.tenant_id == parent.tenant_id
    assert child.request_id == parent.request_id
    assert child.parent_span_id == parent.span_id
    assert child.span_id != parent.span_id
    assert_trace_continuation(parent, child)
    assert parent.assert_tenant(TENANT_A) is parent

    # 跨租户 trace 污染：assert_tenant 拒绝（CROSS_TENANT_DENIED）
    with pytest.raises(CrossTenantAccessError) as ei:
        parent.assert_tenant(TENANT_B)
    assert ei.value.code == "CROSS_TENANT_DENIED"
    with pytest.raises(CrossTenantAccessError):
        parent.assert_tenant("")

    # 把 A 租户 trace 续到 B 租户：assert_trace_continuation 拒绝
    foreign = TraceContext.new(
        tenant_id=TENANT_B, trace_id=parent.trace_id, parent_span_id=parent.span_id, token_hex=tokens
    )
    with pytest.raises(CrossTenantAccessError) as ei:
        assert_trace_continuation(parent, foreign)
    assert ei.value.code == "CROSS_TENANT_DENIED"
    # child() 永远继承同一租户，租户字段不可被续接改变
    assert child.child(token_hex=tokens).tenant_id == TENANT_A

    # trace_id 不一致 / parent_span_id 对不上 / span 相同 → 拒绝
    mismatch = TraceContext.new(tenant_id=TENANT_A, parent_span_id=parent.span_id, token_hex=tokens)
    with pytest.raises(InvariantViolation) as ei:
        assert_trace_continuation(parent, mismatch)
    assert ei.value.code == "TRACE_MISMATCH"
    wrong_parent = TraceContext.new(tenant_id=TENANT_A, trace_id=parent.trace_id, token_hex=tokens)
    with pytest.raises(InvariantViolation) as ei:
        assert_trace_continuation(parent, wrong_parent)
    assert ei.value.code == "TRACE_PARENT_SPAN_MISMATCH"


def test_trace_resume_from_inbound_traceparent():
    tokens = SeqHex()
    inbound = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    resumed = TraceContext.from_traceparent(
        inbound, tenant_id=TENANT_A, request_id="req-abc", token_hex=tokens
    )
    assert resumed.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert resumed.parent_span_id == "00f067aa0ba902b7"
    assert resumed.span_id != "00f067aa0ba902b7"
    assert resumed.tenant_id == TENANT_A and resumed.request_id == "req-abc"
    assert resumed.flags == "01"
    assert resumed.traceparent.startswith("00-4bf92f3577b34da6a3ce929d0e0e4736-")

    bundle = ObservabilityBundle(token_hex=SeqHex())
    again = bundle.resume_trace(inbound, tenant_id=TENANT_A)
    assert again.trace_id == resumed.trace_id and again.parent_span_id == "00f067aa0ba902b7"
    with pytest.raises(InvariantViolation):
        bundle.resume_trace("not-a-traceparent", tenant_id=TENANT_A)


# =========================================================================== #
# 2) 指标契约：MetricDefinition / METRICS_CATALOG / InMemoryMetricsSink
# =========================================================================== #
def test_metrics_catalog_naming_types_units_and_label_whitelist():
    assert len(METRICS_CATALOG) == 12
    assert all(name.startswith("ais_cloud_") for name in METRICS_CATALOG)
    assert all(d.name == name for name, d in METRICS_CATALOG.items())
    assert set(METRIC_KINDS) == {"counter", "gauge", "histogram"}
    assert set(METRIC_UNITS) == {"1", "s", "ratio", "units"}
    kinds_seen = {d.kind for d in METRICS_CATALOG.values()}
    assert kinds_seen == set(METRIC_KINDS)
    for d in METRICS_CATALOG.values():
        assert d.unit in METRIC_UNITS
        assert d.allowed_labels == tuple(sorted(d.allowed_labels))
        assert d.label_set <= METRIC_ALLOWED_LABEL_KEYS
        assert not (d.label_set & FORBIDDEN_LABEL_KEYS)
        assert "tenant_id" in d.allowed_labels
        assert d.description
    # 高基数 / 敏感标签黑名单覆盖 brief 点名的键
    for key in ("user_id", "job_id", "request_id", "trace_id", "span_id", "raw_prompt", "prompt"):
        assert key in FORBIDDEN_LABEL_KEYS
        assert key not in METRIC_ALLOWED_LABEL_KEYS

    # MetricDefinition 自身强校验
    with pytest.raises(InvariantViolation) as ei:
        MetricDefinition(name="ais_cloud_bad_label_total", kind="counter", unit="1", description="x", allowed_labels=("user_id",))
    assert ei.value.code == "METRIC_HIGH_CARDINALITY_LABEL"
    for kwargs in (
        dict(name="not_prefixed_total", kind="counter", unit="1", description="x"),
        dict(name="ais_cloud_Bad_total", kind="counter", unit="1", description="x"),
        dict(name="ais_cloud_ok_total", kind="summary", unit="1", description="x"),
        dict(name="ais_cloud_ok_total", kind="counter", unit="ms", description="x"),
        dict(name="ais_cloud_ok_total", kind="counter", unit="1", description=""),
    ):
        with pytest.raises(InvariantViolation) as ei2:
            MetricDefinition(**kwargs)
        assert ei2.value.code == "INVALID_METRIC_DEFINITION"


def test_metrics_sink_rejects_unknown_metric_high_cardinality_and_unauthorized_labels():
    sink = InMemoryMetricsSink(clock=lambda: "2027-01-01T12:00:00Z")
    base = {"tenant_id": TENANT_A, "operation": "submit_job", "outcome": "OK"}
    sample = sink.inc("ais_cloud_service_requests_total", 1.0, labels=base)
    assert sample.kind == "counter" and sample.labels_dict == base
    assert sample.to_dict()["labels"] == base

    # 未知指标名（包括拼写错误与未登记的新名字）
    for bad_name in ("ais_cloud_not_registered_total", "not_a_metric", ""):
        with pytest.raises(InvariantViolation) as ei:
            sink.inc(bad_name, 1.0, labels=base)
        assert ei.value.code == "UNKNOWN_METRIC"

    # 高基数标签：即使指标拥有 tenant_id 等合法标签，user_id/job_id/trace_id/raw_prompt 也一律硬拒
    for key in ("user_id", "job_id", "request_id", "trace_id", "raw_prompt", "principal_id"):
        with pytest.raises(InvariantViolation) as ei:
            sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, key: "x1"})
        assert ei.value.code == "METRIC_HIGH_CARDINALITY_LABEL", key

    # 非法格式标签键 → METRIC_INVALID_LABEL
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, "Region": "cn"})
    assert ei.value.code == "METRIC_INVALID_LABEL"

    # 格式合法但不在全局白名单的标签 → METRIC_LABEL_NOT_ALLOWED
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, "region": "cn"})
    assert ei.value.code == "METRIC_LABEL_NOT_ALLOWED"

    # 在全局白名单、但不在该指标的 allowed_labels（role 属于 auth 指标）→ METRIC_LABEL_NOT_ALLOWED
    assert "role" in METRIC_ALLOWED_LABEL_KEYS and "role" not in METRICS_CATALOG["ais_cloud_service_requests_total"].allowed_labels
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, "role": "owner"})
    assert ei.value.code == "METRIC_LABEL_NOT_ALLOWED"

    # 标签值格式：空格 / 空串 / 超长 → METRIC_INVALID_LABEL
    for bad_value in ("job submit", "", "x" * 65, " tenant-a"):
        with pytest.raises(InvariantViolation) as ei:
            sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, "outcome": bad_value})
        assert ei.value.code == "METRIC_INVALID_LABEL"
    # labels 不是映射
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_service_requests_total", 1.0, labels="tenant_id=tenant-a")  # type: ignore[arg-type]
    assert ei.value.code == "METRIC_INVALID_LABEL"
    # 标签值夹带明文密钥 → 脱敏拒收
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_service_requests_total", 1.0, labels={**base, "outcome": "sk-abcdefghijklmnop1234"})
    assert ei.value.code == "PLAINTEXT_SECRET_REJECTED"

    # 被拒绝的写入都不留痕
    assert len(sink) == 1


def test_metrics_sink_value_validation_and_kind_specific_methods():
    sink = InMemoryMetricsSink(clock=lambda: "2027-01-01T12:00:00Z")
    t = {"tenant_id": TENANT_A}
    for bad in (-1.0, float("nan"), float("inf"), True, "1"):
        with pytest.raises(InvariantViolation) as ei:
            sink.inc("ais_cloud_service_requests_total", bad, labels={**t, "operation": "op", "outcome": "OK"})  # type: ignore[arg-type]
        assert ei.value.code == "METRIC_INVALID_VALUE", bad
    # ratio 必须在 [0, 1]
    for bad in (-0.1, 1.01):
        with pytest.raises(InvariantViolation) as ei:
            sink.set("ais_cloud_quota_utilization_ratio", bad, labels={**t, "dimension": DIM})
        assert ei.value.code == "METRIC_INVALID_VALUE"
    # histogram 不得为负
    with pytest.raises(InvariantViolation) as ei:
        sink.observe("ais_cloud_job_execution_seconds", -0.5, labels={**t, "outcome": "succeeded"})
    assert ei.value.code == "METRIC_INVALID_VALUE"

    # kind 专用方法不匹配
    with pytest.raises(InvariantViolation) as ei:
        sink.inc("ais_cloud_quota_utilization_ratio", 1.0, labels={**t, "dimension": DIM})
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as ei:
        sink.set("ais_cloud_service_requests_total", 1.0)
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as ei:
        sink.observe("ais_cloud_jobs_submitted_total", 1.0)
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as ei:
        sink.counter_value("ais_cloud_quota_utilization_ratio", labels={**t, "dimension": DIM})
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as ei:
        sink.gauge_value("ais_cloud_jobs_submitted_total")
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as ei:
        sink.histogram_stats("ais_cloud_jobs_submitted_total")
    assert ei.value.code == "METRIC_KIND_MISMATCH"
    assert len(sink) == 0

    # MetricSample 直接构造的强校验
    with pytest.raises(InvariantViolation) as ei:
        MetricSample(name="ais_cloud_service_requests_total", kind="counter", unit="1", value=-1, timestamp="2027-01-01T12:00:00Z")
    assert ei.value.code == "METRIC_INVALID_VALUE"
    with pytest.raises(InvariantViolation) as ei:
        MetricSample(name="ais_cloud_service_requests_total", kind="counter", unit="1", value=1, timestamp="2027-01-01T12:00:00Z", labels={"trace_id": "a" * 32})
    assert ei.value.code == "METRIC_HIGH_CARDINALITY_LABEL"
    with pytest.raises(InvariantViolation) as ei:
        MetricSample(name="ais_cloud_service_requests_total", kind="counter", unit="1", value=1, timestamp="bad-ts")
    assert ei.value.code == "INVALID_TIMESTAMP"


def test_metrics_sink_aggregation_snapshot_and_thread_safety():
    sink = InMemoryMetricsSink(clock=lambda: "2027-01-01T12:00:00Z")
    svc_labels = {"tenant_id": TENANT_A, "operation": "submit_job", "outcome": "OK"}
    sink.inc("ais_cloud_service_requests_total", 1.0, labels=svc_labels)
    sink.inc("ais_cloud_service_requests_total", 2.0, labels=svc_labels)
    assert sink.counter_value("ais_cloud_service_requests_total", labels=svc_labels) == 3.0
    for value in (0.2, 0.6, 0.4):
        sink.set("ais_cloud_quota_utilization_ratio", value, labels={"tenant_id": TENANT_A, "dimension": DIM})
    assert sink.gauge_value("ais_cloud_quota_utilization_ratio", labels={"tenant_id": TENANT_A, "dimension": DIM}) == 0.4
    for value in (1.5, 2.5, 3.5):
        sink.observe("ais_cloud_job_execution_seconds", value, labels={"tenant_id": TENANT_A, "outcome": "succeeded"})
    stats = sink.histogram_stats("ais_cloud_job_execution_seconds", labels={"tenant_id": TENANT_A, "outcome": "succeeded"})
    assert stats == {"count": 3, "sum": 7.5, "min": 1.5, "max": 3.5}
    assert sink.histogram_stats("ais_cloud_job_execution_seconds", labels={"tenant_id": TENANT_B, "outcome": "succeeded"}) == {
        "count": 0,
        "sum": 0.0,
        "min": None,
        "max": None,
    }
    snap = sink.snapshot()
    assert snap["sample_count"] == 8
    assert snap["counters"] == {"ais_cloud_service_requests_total": 3.0}
    assert snap["gauges"]["ais_cloud_quota_utilization_ratio"][f"dimension={DIM},tenant_id={TENANT_A}"] == 0.4
    assert snap["histograms"]["ais_cloud_job_execution_seconds"]["outcome=succeeded,tenant_id=tenant-a"]["count"] == 3
    assert len(sink.samples("ais_cloud_service_requests_total")) == 2
    assert len(sink.samples(labels=svc_labels)) == 2

    # 多线程并发写：10 线程 × 100 次自增，计数与样本数严格准确
    sink2 = InMemoryMetricsSink(clock=lambda: "2027-01-01T12:00:00Z")

    def _worker():
        for _ in range(100):
            sink2.inc("ais_cloud_jobs_submitted_total", 1.0, labels={"tenant_id": TENANT_A})

    threads = [threading.Thread(target=_worker) for _ in range(10)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sink2.counter_value("ais_cloud_jobs_submitted_total", labels={"tenant_id": TENANT_A}) == 1000.0
    assert len(sink2) == 1000


# =========================================================================== #
# 3) 结构化审计契约：ObservabilityAuditEvent / AuditSink / ObservableBundle
# =========================================================================== #
def _audit_kwargs(**overrides):
    base = dict(
        actor_id="user-owner",
        action="job:submit",
        decision="allow",
        reason_code="OK",
        resource_type="job",
        resource_id="job-1",
        details={"dimension": DIM},
    )
    base.update(overrides)
    return base


def test_audit_sink_append_only_hash_chain_and_invariants():
    sink = AuditSink(clock=lambda: "2027-01-01T12:00:00Z")
    trace = _sample_trace()
    e1 = sink.append(trace, **_audit_kwargs(action="job:submit"))
    e2 = sink.append(trace, **_audit_kwargs(action="quota:reserve", resource_type="quota", resource_id="entry-1"))
    e3 = sink.append(trace, **_audit_kwargs(action="job:complete", decision="deny", reason_code="CANCEL_CONFLICT"))
    assert [e1.sequence, e2.sequence, e3.sequence] == [1, 2, 3]
    assert e1.prev_event_id is None and e2.prev_event_id == e1.event_id and e3.prev_event_id == e2.event_id
    assert all(len(e.entry_hash) == 64 for e in (e1, e2, e3))
    assert all(e.trace_id == trace.trace_id and e.span_id == trace.span_id for e in (e1, e2, e3))
    assert all(e.tenant_id == TENANT_A and e.request_id == trace.request_id for e in (e1, e2, e3))
    assert sink.count() == 3 == len(sink)
    assert sink.entries() == (e1, e2, e3)
    assert sink.entries(decision="deny") == (e3,)
    assert sink.entries(action="quota:reserve") == (e2,)
    assert sink.entries(tenant_id=TENANT_B) == ()
    assert sink.get(e2.event_id) is e2
    assert sink.get("missing-id") is None
    assert sink.verify_invariants() == ()

    # 不可变（frozen dataclass）
    with pytest.raises(FrozenInstanceError):
        e1.actor_id = "someone-else"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        e1.details = ()  # type: ignore[misc]

    # 篡改字段 → 构造期即哈希不一致
    with pytest.raises(InvariantViolation) as ei:
        replace(e1, actor_id="user-other")
    assert ei.value.code == "ENTRY_HASH_MISMATCH"

    # 审计链破坏（绕过 append 直接改内部列表）可被 verify_invariants 检出
    tampered = AuditSink(clock=lambda: "2027-01-01T12:00:00Z")
    a = tampered.append(trace, **_audit_kwargs())
    b = tampered.append(trace, **_audit_kwargs(action="job:complete"))
    tampered._events.append(b)  # noqa: SLF001 - 故意破坏
    violations = tampered.verify_invariants()
    assert any("AUDIT_SEQUENCE_BROKEN" in v for v in violations)
    assert any("AUDIT_PREV_CHAIN_BROKEN" in v for v in violations)
    assert any("DUPLICATE_EVENT_ID" in v for v in violations)

    # 审计事件必须绑定 TraceContext
    with pytest.raises(InvariantViolation) as ei:
        sink.append("not-a-trace", **_audit_kwargs())  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_TRACE_CONTEXT"
    # 事件租户只能来自 trace（跨租户无法塞进）
    other_trace = _sample_trace(TENANT_B)
    e_other = sink.append(other_trace, **_audit_kwargs())
    assert e_other.tenant_id == TENANT_B and sink.entries(tenant_id=TENANT_B) == (e_other,)
    assert sink.verify_invariants() == ()


def test_audit_rejects_plaintext_secrets_and_secret_fields_without_echo():
    sink = AuditSink(clock=lambda: "2027-01-01T12:00:00Z")
    trace = _sample_trace()
    secrets_samples = [
        ("sk-abcdefghijklmnop1234", "openai_style_key"),
        ("AIzaSyA1234567890abcdefghijklmn", "google_api_key"),
        ("ghp_abcdefghijklmnopqrstuvwxyz0123456789", "github_token"),
        ("AKIAABCDEFGHIJKLMNOP", "aws_access_key"),
        ("Bearer abcdefghijklmnopqrstuvwxyz", "bearer_header"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop", "jwt"),
        ("-----BEGIN RSA PRIVATE KEY-----", "private_key_block"),
        ("ais_abcdefghijklmnop", "ais_api_key"),
        ("password=hunter2", "key_value_secret"),
        ("api_key: abcd1234", "key_value_secret"),
        ("token=abcdef123456", "key_value_secret"),
    ]
    for secret_text, rule in secrets_samples:
        assert detect_plaintext_secret(secret_text) == rule, secret_text
        before = len(sink)
        with pytest.raises(InvariantViolation) as ei:
            sink.append(trace, **_audit_kwargs(details={"note": secret_text}))
        assert ei.value.code == "PLAINTEXT_SECRET_REJECTED"
        # 异常信息不回显密钥原文
        assert secret_text not in str(ei.value) and secret_text not in ei.value.message
        assert len(sink) == before

    # 凭据类字段名：即使值无害也拒绝
    for field in ("password", "token", "secret", "api_key", "authorization", "private_key", "access_token"):
        with pytest.raises(InvariantViolation) as ei:
            sink.append(trace, **_audit_kwargs(details={field: "whatever"}))
        assert ei.value.code == "SECRET_FIELD_REJECTED", field
    # resource_id 夹带密钥：脱敏校验拒收（不回显）
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(resource_id="sk-abcdefghijklmnop1234"))
    assert ei.value.code == "PLAINTEXT_SECRET_REJECTED"
    assert "sk-abcdefghijklmnop1234" not in str(ei.value)
    with pytest.raises(InvariantViolation) as ei:
        assert_no_plaintext_secret("Bearer abcdefghijklmnop", field_name="probe")
    assert ei.value.code == "PLAINTEXT_SECRET_REJECTED"

    # 正常值不误报（32 位 trace_id 十六进制、普通版本号、维度和编码不是密钥）
    for benign in (
        "tenant-a",
        "model_tokens",
        "CROSS_TENANT_DENIED",
        "4bf92f3577b34da6a3ce929d0e0e4736",
        "v1.2",
        None,
        "",
    ):
        assert detect_plaintext_secret(benign) is None, benign
    assert len(sink) == 0
    ok = sink.append(trace, **_audit_kwargs(details={"note": "all clear", "count": 3, "ratio": 0.5}))
    assert ok.details_dict == {"count": "3", "note": "all clear", "ratio": "0.5"}
    assert sink.verify_invariants() == ()


def test_audit_rejects_invalid_details_and_bad_fields():
    sink = AuditSink(clock=lambda: "2027-01-01T12:00:00Z")
    trace = _sample_trace()
    bad_details = [
        {f"k{i:02d}": "v" for i in range(17)},  # 超过 16 项
        {"BadKey": "v"},
        {"ok": {"nested": 1}},
        {"ok": ["a"]},
        {"ok": True},
        {"ok": None},
        {"ok": "x" * 257},
        {"ok": "line1\nline2"},
        {"": "v"},
    ]
    for details in bad_details:
        with pytest.raises(InvariantViolation) as ei:
            sink.append(trace, **_audit_kwargs(details=details))
        assert ei.value.code in ("INVALID_DETAILS",), details
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(details="k=v"))  # type: ignore[arg-type]
    assert ei.value.code == "INVALID_DETAILS"

    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(action="jobsubmit"))
    assert ei.value.code == "INVALID_AUDIT_ACTION"
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(decision="maybe"))
    assert ei.value.code == "INVALID_AUDIT_DECISION"
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(reason_code="not a code"))
    assert ei.value.code == "INVALID_REASON_CODE"
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(resource_type="weird"))
    assert ei.value.code == "INVALID_RESOURCE_TYPE"
    with pytest.raises(InvariantViolation) as ei:
        sink.append(trace, **_audit_kwargs(actor_id="BAD ACTOR"))
    assert ei.value.code == "INVALID_IDENTIFIER"
    assert len(sink) == 0


def test_observability_bundle_trace_bound_metrics_and_tenant_isolation():
    bundle = ObservabilityBundle(clock=lambda: "2027-01-01T12:00:00Z", token_hex=SeqHex())
    trace = bundle.start_trace(tenant_id=TENANT_A)
    event = bundle.audit(trace, **_audit_kwargs())
    assert event.trace_id == trace.trace_id and event.tenant_id == TENANT_A
    assert bundle.metrics.counter_value(
        "ais_cloud_audit_events_total", labels={"tenant_id": TENANT_A, "action": "job:submit", "decision": "allow"}
    ) == 1.0
    sample = bundle.record_metric("ais_cloud_service_requests_total", 1.0, trace=trace, labels={"operation": "submit_job", "outcome": "OK"})
    assert sample.labels_dict["tenant_id"] == TENANT_A
    # 高基数 trace_id 绝不进标签（显式传入被拒绝）
    with pytest.raises(InvariantViolation) as ei:
        bundle.record_metric(
            "ais_cloud_service_requests_total", 1.0, trace=trace,
            labels={"operation": "submit_job", "outcome": "OK", "trace_id": trace.trace_id},
        )
    assert ei.value.code == "METRIC_HIGH_CARDINALITY_LABEL"
    # 显式标签 tenant_id 与 trace 租户不一致 → 跨租户污染拒绝
    with pytest.raises(CrossTenantAccessError) as ei:
        bundle.record_metric(
            "ais_cloud_service_requests_total", 1.0, trace=trace,
            labels={"tenant_id": TENANT_B, "operation": "submit_job", "outcome": "OK"},
        )
    assert ei.value.code == "CROSS_TENANT_DENIED"
    # 显式传入一致 tenant_id 允许
    ok = bundle.record_metric(
        "ais_cloud_service_requests_total", 1.0, trace=trace,
        labels={"tenant_id": TENANT_A, "operation": "submit_job", "outcome": "OK"},
    )
    assert ok.labels_dict["tenant_id"] == TENANT_A

    snap = bundle.snapshot()
    assert snap["audit_events"]["total"] == 1
    assert snap["audit_events"]["by_tenant"] == {TENANT_A: 1}
    assert snap["audit_events"]["by_action"] == {"job:submit": 1}
    assert snap["audit_events"]["by_decision"] == {"allow": 1, "deny": 0}
    assert snap["metrics"]["counters"]["ais_cloud_service_requests_total"] == 2.0
    assert bundle.verify_invariants() == ()
    child = bundle.child_span(trace)
    assert child.trace_id == trace.trace_id and child.parent_span_id == trace.span_id
    assert child.tenant_id == TENANT_A


# =========================================================================== #
# 4) 端到端：CloudServiceContract 编排
# =========================================================================== #
def test_e2e_main_success_chain_exact_settlement_and_invariants():
    svc, clock = _make_service(token_limit=1000.0)
    owner = _owner()
    obs = svc.observability

    # submit：authorize → reserve → submit
    r = _submit(svc, owner, "k-main", amount=400.0, params={"part": "plate"})
    assert r.ok and r.code == SERVICE_OK and r.http_status == 200
    assert r.operation == "submit_job" and r.reason_code == "SUBMITTED"
    assert r.job_id and r.reserve_entry_id and r.job_status == "queued"
    assert r.queue_code == "SUBMITTED" and r.ledger_code == LEDGER_OK
    assert r.trace_id and r.span_id and len(r.audit_event_ids) == 2
    events = [obs.audit_sink.get(eid) for eid in r.audit_event_ids]
    assert [e.action for e in events] == [AUDIT_QUOTA_RESERVE, AUDIT_SUBMIT]
    assert all(e.decision == "allow" and e.trace_id == r.trace_id and e.tenant_id == TENANT_A for e in events)
    assert all(e.actor_id == owner.principal_id for e in events)
    assert events[0].details_dict["dimension"] == DIM
    assert svc.ledger(TENANT_A).used(DIM) == 400.0
    assert len(svc.queue(TENANT_A).jobs()) == 1
    _assert_clean(svc)

    # trace 透传：worker 侧 trace 由 submit trace 派生（同 trace_id、parent=submit span）
    worker_trace = obs.start_trace(tenant_id=TENANT_A, trace_id=r.trace_id, parent_span_id=r.span_id)
    assert worker_trace.trace_id == r.trace_id and worker_trace.parent_span_id == r.span_id

    lease = svc.lease_job(TENANT_A, r.job_id, "worker-1", trace=worker_trace)
    assert lease.ok and lease.reason_code == "LEASED" and lease.job_status == "leased"
    start = svc.start_job(TENANT_A, r.job_id, "worker-1", trace=worker_trace)
    assert start.ok and start.reason_code == "STARTED" and start.job_status == "running"
    clock.advance(3.0)
    complete = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=400.0, trace=worker_trace)
    assert complete.ok and complete.code == SERVICE_OK
    assert complete.reason_code == "COMPLETED" and complete.job_status == "succeeded"
    assert complete.settle_entry_id and complete.reserve_entry_id == r.reserve_entry_id
    assert complete.ledger_code == LEDGER_OK and complete.replayed is False
    assert svc.ledger(TENANT_A).used(DIM) == 400.0
    entries = svc.ledger(TENANT_A).entries()
    assert [e.kind for e in entries] == ["reserve", "settle"]
    assert entries[1].amount == 400.0 and entries[1].balance_delta == 0.0
    assert entries[1].related_entry_id == r.reserve_entry_id

    # 全链路 trace_id 一致（submit / lease / start / complete + quota:settle 都在同一 trace 上）
    trace_events = obs.events(trace_id=r.trace_id)
    assert [e.action for e in trace_events] == [
        AUDIT_QUOTA_RESERVE,
        AUDIT_SUBMIT,
        AUDIT_LEASE,
        AUDIT_START,
        AUDIT_COMPLETE,
        AUDIT_QUOTA_SETTLE,
    ]
    assert {e.span_id for e in trace_events} == {r.span_id, worker_trace.span_id}
    assert all(e.decision == "allow" for e in trace_events)
    _assert_clean(svc)

    # 指标计数：服务请求 / RBAC / 账本操作 / 任务生命周期 / 直方图 / 仪表
    def _svc_total(op: str, outcome: str) -> float:
        return obs.metrics.counter_value(
            "ais_cloud_service_requests_total",
            labels={"tenant_id": TENANT_A, "operation": op, "outcome": outcome},
        )

    assert _svc_total("submit_job", "OK") == 1.0
    assert _svc_total("lease_job", "OK") == 1.0
    assert _svc_total("start_job", "OK") == 1.0
    assert _svc_total("complete_job", "OK") == 1.0
    assert obs.metrics.counter_value(
        "ais_cloud_auth_decisions_total",
        labels={"tenant_id": TENANT_A, "action": "job:submit", "decision": "allow", "role": "owner"},
    ) == 1.0
    for op, code in (("reserve", "OK"), ("settle", "OK")):
        assert obs.metrics.counter_value(
            "ais_cloud_quota_operations_total",
            labels={"tenant_id": TENANT_A, "dimension": DIM, "operation": op, "code": code},
        ) == 1.0
    assert obs.metrics.counter_value("ais_cloud_jobs_submitted_total", labels={"tenant_id": TENANT_A}) == 1.0
    assert obs.metrics.counter_value(
        "ais_cloud_jobs_completed_total", labels={"tenant_id": TENANT_A, "outcome": "succeeded"}
    ) == 1.0
    hist = obs.metrics.histogram_stats(
        "ais_cloud_job_execution_seconds", labels={"tenant_id": TENANT_A, "outcome": "succeeded"}
    )
    assert hist["count"] == 1 and hist["sum"] == pytest.approx(3.0)
    assert obs.metrics.gauge_value(
        "ais_cloud_quota_used_units", labels={"tenant_id": TENANT_A, "dimension": DIM}
    ) == 400.0
    assert obs.metrics.gauge_value(
        "ais_cloud_quota_utilization_ratio", labels={"tenant_id": TENANT_A, "dimension": DIM}
    ) == pytest.approx(0.4)
    assert obs.metrics.gauge_value("ais_cloud_ledger_invariant_violations", labels={"tenant_id": TENANT_A}) == 0.0
    assert obs.metrics.counter_value(
        "ais_cloud_audit_events_total", labels={"tenant_id": TENANT_A, "action": "job:submit", "decision": "allow"}
    ) == 1.0


def test_e2e_settlement_refund_when_actual_below_reserved():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    r = _submit(svc, owner, "k-refund", amount=400.0)
    _run_to_running(svc, r.job_id)
    c = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=250.0, reason="token usage lower")
    assert c.ok and c.code == SERVICE_OK
    assert svc.ledger(TENANT_A).used(DIM) == 250.0
    entries = svc.ledger(TENANT_A).entries()
    assert [e.kind for e in entries] == ["reserve", "settle"]
    settle = entries[1]
    assert settle.amount == 250.0 and settle.balance_delta == -150.0
    assert settle.idempotency_key == f"settle-{r.job_id}"
    assert svc.observability.metrics.gauge_value(
        "ais_cloud_quota_used_units", labels={"tenant_id": TENANT_A, "dimension": DIM}
    ) == 250.0
    _assert_clean(svc)


def test_e2e_settlement_overdraft_default_rejected_then_explicit_topup():
    svc, _ = _make_service(token_limit=500.0)
    owner = _owner()
    r = _submit(svc, owner, "k-over", amount=200.0)
    _run_to_running(svc, r.job_id)
    job = svc.queue(TENANT_A).get_job(r.job_id)

    # 实耗 > 预占且未显式允许：拒绝隐式超额透支，任务仍 running、账本不变
    rejected = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=350.0)
    assert not rejected.ok and rejected.code == SERVICE_LEDGER_REJECTED and rejected.http_status == 409
    assert rejected.reason_code == "OVERDRAFT_NOT_ALLOWED"
    assert rejected.ledger_code == "OVERDRAFT_NOT_ALLOWED"
    assert svc.ledger(TENANT_A).used(DIM) == 200.0
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "running"
    assert [e.kind for e in svc.ledger(TENANT_A).entries()] == ["reserve"]
    deny_events = svc.observability.events(action=AUDIT_QUOTA_SETTLE, decision="deny")
    assert deny_events and deny_events[-1].reason_code == "OVERDRAFT_NOT_ALLOWED"
    assert svc.observability.metrics.counter_value(
        "ais_cloud_service_requests_total",
        labels={"tenant_id": TENANT_A, "operation": "complete_job", "outcome": SERVICE_LEDGER_REJECTED},
    ) == 1.0
    _assert_clean(svc)

    # 显式 allow_delta_from_available=True 且可用余额足够 → 补扣成功
    ok = svc.complete_job(
        TENANT_A, r.job_id, "worker-1", actual=350.0, allow_delta_from_available=True, reason="topup approved"
    )
    assert ok.ok and ok.code == SERVICE_OK
    assert svc.ledger(TENANT_A).used(DIM) == 350.0
    entries = svc.ledger(TENANT_A).entries()
    assert [e.kind for e in entries] == ["reserve", "settle"]
    assert entries[1].amount == 350.0 and entries[1].balance_delta == 150.0
    _assert_clean(svc)

    # 补扣超过可用余额：complete 前预校验直接 429，任务保持 running，账本不变
    r2 = _submit(svc, owner, "k-over-2", amount=50.0)
    assert r2.ok  # used 350 + 50 = 400
    _run_to_running(svc, r2.job_id)
    over = svc.complete_job(
        TENANT_A, r2.job_id, "worker-1", actual=200.0, allow_delta_from_available=True
    )
    # 需补扣 150 > 可用 100 → 429 QUOTA_EXCEEDED
    assert not over.ok and over.code == SERVICE_QUOTA_EXCEEDED and over.http_status == 429
    assert over.reason_code == "QUOTA_EXCEEDED"
    assert svc.ledger(TENANT_A).used(DIM) == 400.0
    assert svc.queue(TENANT_A).get_job(r2.job_id).status == "running"
    _assert_clean(svc)
    # 改成实际 150（补扣 100，恰好用尽上限）→ 成功
    ok2 = svc.complete_job(
        TENANT_A, r2.job_id, "worker-1", actual=150.0, allow_delta_from_available=True
    )
    assert ok2.ok and svc.ledger(TENANT_A).used(DIM) == 500.0
    _assert_clean(svc)


def test_cross_tenant_denied_zero_effects_with_audit_and_metrics():
    svc, _ = _make_service(token_limit=1000.0)
    owner_a = _owner(TENANT_A)
    owner_b = _owner(TENANT_B)
    # A 先有 1 个正常任务与 100 预占
    r = _submit(svc, owner_a, "k-a", amount=100.0)
    assert r.ok
    entries_before = len(svc.ledger(TENANT_A).entries())
    jobs_before = len(svc.queue(TENANT_A).jobs())

    # B 的主体访问 A 租户资源：提交 / 取消 / 冲正一律 CROSS_TENANT_DENIED
    cross_submit = svc.submit_job(
        owner_b, tenant_id=TENANT_A, project_id=PROJECT, dimension=DIM, amount=50.0, idempotency_key="k-x"
    )
    assert not cross_submit.ok and cross_submit.code == SERVICE_CROSS_TENANT_DENIED
    assert cross_submit.http_status == 403 and cross_submit.reason_code == "CROSS_TENANT_DENIED"
    cross_cancel = svc.cancel_job(owner_b, tenant_id=TENANT_A, job_id=r.job_id)
    assert not cross_cancel.ok and cross_cancel.code == SERVICE_CROSS_TENANT_DENIED
    cross_reverse = svc.reverse_settlement(
        owner_b, tenant_id=TENANT_A, settle_entry_id=r.reserve_entry_id, idempotency_key="rev-x", reason="x"
    )
    assert not cross_reverse.ok and cross_reverse.code == SERVICE_CROSS_TENANT_DENIED

    # 零扣减、零入队、零新增分录、任务状态不变
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert len(svc.queue(TENANT_A).jobs()) == jobs_before
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "queued"
    assert len(svc.ledger(TENANT_B).entries()) == 0
    assert len(svc.queue(TENANT_B).jobs()) == 0

    # 审计落盘：记录在攻击者（B）租户下，带目标租户与原始机器码；不写入 A 的审计
    for result, action in (
        (cross_submit, AUDIT_SUBMIT),
        (cross_cancel, AUDIT_CANCEL),
        (cross_reverse, AUDIT_QUOTA_REVERSE),
    ):
        assert len(result.audit_event_ids) == 1
        ev = svc.observability.audit_sink.get(result.audit_event_ids[0])
        assert ev.tenant_id == TENANT_B and ev.decision == "deny"
        assert ev.action == action and ev.reason_code == "CROSS_TENANT_DENIED"
        assert ev.actor_id == owner_b.principal_id
        assert ev.details_dict["resource_tenant_id"] == TENANT_A
        assert ev.trace_id == result.trace_id
    assert svc.observability.events(tenant_id=TENANT_A, decision="deny") == ()

    # 指标落盘：B 的拒绝计数 + 授权拒绝计数
    for op in ("submit_job", "cancel_job", "reverse_settlement"):
        assert svc.observability.metrics.counter_value(
            "ais_cloud_service_requests_total",
            labels={"tenant_id": TENANT_B, "operation": op, "outcome": SERVICE_CROSS_TENANT_DENIED},
        ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_auth_decisions_total",
        labels={"tenant_id": TENANT_B, "action": "job:submit", "decision": "deny", "role": "owner"},
    ) == 1.0
    _assert_clean(svc)


def test_rbac_permission_denied_viewer_submit_and_cancel_zero_effects():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    viewer = _principal("viewer")
    r = _submit(svc, owner, "k-owned", amount=100.0)
    assert r.ok
    entries_before = len(svc.ledger(TENANT_A).entries())
    jobs_before = len(svc.queue(TENANT_A).jobs())

    # viewer 提交 → PERMISSION_DENIED（ROLE_DENIED），零扣减零入队
    v_submit = _submit(svc, viewer, "k-viewer", amount=50.0)
    assert not v_submit.ok and v_submit.code == SERVICE_PERMISSION_DENIED and v_submit.http_status == 403
    assert v_submit.reason_code == "ROLE_DENIED"
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert len(svc.queue(TENANT_A).jobs()) == jobs_before
    assert svc.ledger(TENANT_A).used(DIM) == 100.0

    # viewer 取消 → PERMISSION_DENIED，任务保持 queued
    v_cancel = svc.cancel_job(viewer, tenant_id=TENANT_A, job_id=r.job_id, reason="please")
    assert not v_cancel.ok and v_cancel.code == SERVICE_PERMISSION_DENIED
    assert v_cancel.http_status == 403 and v_cancel.reason_code == "ROLE_DENIED"
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "queued"
    assert len(svc.ledger(TENANT_A).entries()) == entries_before

    # 审计 + 指标落盘
    for result, action in ((v_submit, AUDIT_SUBMIT), (v_cancel, AUDIT_CANCEL)):
        ev = svc.observability.audit_sink.get(result.audit_event_ids[0])
        assert ev.tenant_id == TENANT_A and ev.decision == "deny" and ev.action == action
        assert ev.reason_code == "ROLE_DENIED" and ev.actor_id == viewer.principal_id
    assert svc.observability.metrics.counter_value(
        "ais_cloud_service_requests_total",
        labels={"tenant_id": TENANT_A, "operation": "submit_job", "outcome": SERVICE_PERMISSION_DENIED},
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_service_requests_total",
        labels={"tenant_id": TENANT_A, "operation": "cancel_job", "outcome": SERVICE_PERMISSION_DENIED},
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_auth_decisions_total",
        labels={"tenant_id": TENANT_A, "action": "job:submit", "decision": "deny", "role": "viewer"},
    ) == 1.0

    # 作用域不足的 service_agent 与项目级 ACL 不含本项目 → 同样 PERMISSION_DENIED
    agent = Principal(
        principal_id="agent-1", tenant_id=TENANT_A, role=Role.SERVICE_AGENT, kind="service_agent", scopes={"job:read"}
    )
    a_res = _submit(svc, agent, "k-agent", amount=10.0)
    assert not a_res.ok and a_res.code == SERVICE_PERMISSION_DENIED and a_res.reason_code == "SCOPE_DENIED"
    acl_editor = Principal(principal_id="editor-acl", tenant_id=TENANT_A, role=Role.EDITOR, project_ids={"proj-2"})
    e_res = _submit(svc, acl_editor, "k-acl", amount=10.0)
    assert not e_res.ok and e_res.code == SERVICE_PERMISSION_DENIED and e_res.reason_code == "PROJECT_ACL_DENIED"
    # 项目级 ACL 允许的项目可正常提交
    acl_ok = svc.submit_job(
        acl_editor, tenant_id=TENANT_A, project_id="proj-2", dimension=DIM, amount=10.0, idempotency_key="k-acl-ok"
    )
    assert acl_ok.ok
    _assert_clean(svc)


def test_quota_exceeded_rejected_with_audit_and_metric_zero_enqueue():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    first = _submit(svc, owner, "k-1", amount=900.0)
    assert first.ok
    jobs_before = len(svc.queue(TENANT_A).jobs())
    entries_before = len(svc.ledger(TENANT_A).entries())

    second = _submit(svc, owner, "k-2", amount=200.0)
    assert not second.ok and second.code == SERVICE_QUOTA_EXCEEDED and second.http_status == 429
    assert second.reason_code == "QUOTA_EXCEEDED" and second.ledger_code == "QUOTA_EXCEEDED"
    assert svc.ledger(TENANT_A).used(DIM) == 900.0
    assert len(svc.queue(TENANT_A).jobs()) == jobs_before
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    # 审计：quota:reserve 拒绝 + job:submit 拒绝；指标：账本操作 QUOTA_EXCEEDED + 服务结果 429
    actions = [svc.observability.audit_sink.get(e).action for e in second.audit_event_ids]
    assert actions == [AUDIT_QUOTA_RESERVE, AUDIT_SUBMIT]
    assert all(svc.observability.audit_sink.get(e).decision == "deny" for e in second.audit_event_ids)
    assert all(svc.observability.audit_sink.get(e).reason_code == "QUOTA_EXCEEDED" for e in second.audit_event_ids)
    assert svc.observability.metrics.counter_value(
        "ais_cloud_quota_operations_total",
        labels={"tenant_id": TENANT_A, "dimension": DIM, "operation": "reserve", "code": "QUOTA_EXCEEDED"},
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_service_requests_total",
        labels={"tenant_id": TENANT_A, "operation": "submit_job", "outcome": SERVICE_QUOTA_EXCEEDED},
    ) == 1.0
    _assert_clean(svc)

    # 非法入参（负数量 / 未知维度）→ INVALID_ARGUMENT，审计拒绝，零副作用
    bad_amount = _submit(svc, owner, "k-bad", amount=-5.0)
    assert not bad_amount.ok and bad_amount.code == SERVICE_INVALID_ARGUMENT
    bad_dim = _submit(svc, owner, "k-dim", amount=5.0, dimension="not_a_dimension")
    assert not bad_dim.ok and bad_dim.code == SERVICE_INVALID_ARGUMENT
    assert svc.ledger(TENANT_A).used(DIM) == 900.0
    assert len(svc.queue(TENANT_A).jobs()) == jobs_before
    _assert_clean(svc)


def test_submit_idempotency_replay_and_conflict():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    # 非法幂等键（空串）→ INVALID_ARGUMENT，零副作用，审计拒绝
    bad_key = _submit(svc, owner, "", amount=10.0)
    assert not bad_key.ok and bad_key.code == SERVICE_INVALID_ARGUMENT
    assert bad_key.reason_code == "INVALID_IDEMPOTENCY_KEY"
    assert bad_key.http_status == 400
    assert svc.ledger(TENANT_A).entries() == () and len(svc.queue(TENANT_A).jobs()) == 0
    deny = svc.observability.audit_sink.get(bad_key.audit_event_ids[0])
    assert deny.decision == "deny" and deny.action == AUDIT_SUBMIT
    _assert_clean(svc)

    r1 = _submit(svc, owner, "k-idem", amount=100.0, params={"a": 1})
    assert r1.ok and not r1.replayed
    assert len(svc.ledger(TENANT_A).entries()) == 1
    assert len(svc.queue(TENANT_A).jobs()) == 1

    # 同键同参：重放原 job，不重复预占 / 不重复入队 / 不重复计数
    r2 = _submit(svc, owner, "k-idem", amount=100.0, params={"a": 1})
    assert r2.ok and r2.replayed and r2.reason_code == "IDEMPOTENCY_REPLAY"
    assert r2.job_id == r1.job_id and r2.reserve_entry_id == r1.reserve_entry_id
    assert len(svc.ledger(TENANT_A).entries()) == 1
    assert len(svc.queue(TENANT_A).jobs()) == 1
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert svc.observability.metrics.counter_value("ais_cloud_jobs_submitted_total", labels={"tenant_id": TENANT_A}) == 1.0
    replay_event = svc.observability.audit_sink.get(r2.audit_event_ids[0])
    assert replay_event.decision == "allow" and replay_event.reason_code == "IDEMPOTENCY_REPLAY"

    # 同键异数量：账本层 409 IDEMPOTENCY_CONFLICT，零新增
    r3 = _submit(svc, owner, "k-idem", amount=150.0, params={"a": 1})
    assert not r3.ok and r3.code == SERVICE_IDEMPOTENCY_CONFLICT and r3.http_status == 409
    assert r3.reason_code == "IDEMPOTENCY_CONFLICT"
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert len(svc.queue(TENANT_A).jobs()) == 1

    # 同键异参（数量相同）：预占重放后被队列层 409 拦截；不释放原预占、不留孤儿
    r4 = _submit(svc, owner, "k-idem", amount=100.0, params={"a": 2})
    assert not r4.ok and r4.code == SERVICE_IDEMPOTENCY_CONFLICT and r4.http_status == 409
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert len(svc.ledger(TENANT_A).entries()) == 1
    assert len(svc.queue(TENANT_A).jobs()) == 1
    _assert_clean(svc)

    # 已完成任务后同键重放仍返回同一 job
    _run_to_running(svc, r1.job_id)
    assert svc.complete_job(TENANT_A, r1.job_id, "worker-1", actual=80.0).ok
    r5 = _submit(svc, owner, "k-idem", amount=100.0, params={"a": 1})
    assert r5.ok and r5.replayed and r5.job_id == r1.job_id
    _assert_clean(svc)


def test_failure_non_retryable_goes_dlq_and_auto_releases():
    svc, _ = _make_service(token_limit=1000.0, policy=_policy(max_attempts=3))
    owner = _owner()
    r = _submit(svc, owner, "k-dlq", amount=100.0)
    assert r.ok
    _run_to_running(svc, r.job_id)
    assert svc.ledger(TENANT_A).used(DIM) == 100.0

    failed = svc.fail_job(TENANT_A, r.job_id, "worker-1", "VALIDATION_ERROR", "bad spec")
    assert failed.ok and failed.code == SERVICE_OK
    assert failed.reason_code == "DEAD_LETTERED" and failed.job_status == "failed"
    assert failed.dlq_id is not None and failed.release_entry_id is not None
    assert failed.queue_code == "DEAD_LETTERED"
    # 自动释放全额返还
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    entries = svc.ledger(TENANT_A).entries()
    assert [e.kind for e in entries] == ["reserve", "release"]
    assert entries[1].balance_delta == -100.0 and entries[1].amount == 100.0
    assert entries[1].related_entry_id == r.reserve_entry_id
    # 队列状态与 DLQ 条目
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "failed"
    dlq = svc.queue(TENANT_A).dlq_inspect(tenant_id=TENANT_A)
    assert len(dlq) == 1 and dlq[0].dlq_id == failed.dlq_id
    assert dlq[0].source_reason == "NON_RETRYABLE_ERROR" and dlq[0].status == "pending"
    # 审计与指标
    actions = [svc.observability.audit_sink.get(e).action for e in failed.audit_event_ids]
    assert actions == [AUDIT_QUOTA_RELEASE, AUDIT_FAIL]
    assert all(svc.observability.audit_sink.get(e).decision == "allow" for e in failed.audit_event_ids)
    fail_event = svc.observability.audit_sink.get(failed.audit_event_ids[1])
    assert fail_event.details_dict["error_code"] == "VALIDATION_ERROR"
    assert fail_event.details_dict["source_reason"] == "NON_RETRYABLE_ERROR"
    assert fail_event.details_dict["dlq_id"] == failed.dlq_id
    assert svc.observability.metrics.counter_value(
        "ais_cloud_jobs_completed_total", labels={"tenant_id": TENANT_A, "outcome": "failed"}
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_jobs_dead_lettered_total",
        labels={"tenant_id": TENANT_A, "source_reason": "NON_RETRYABLE_ERROR"},
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_quota_operations_total",
        labels={"tenant_id": TENANT_A, "dimension": DIM, "operation": "release", "code": "OK"},
    ) == 1.0
    assert svc.observability.metrics.gauge_value(
        "ais_cloud_quota_used_units", labels={"tenant_id": TENANT_A, "dimension": DIM}
    ) == 0.0
    _assert_clean(svc)

    # 已 DLQ 的任务再次 fail → STATE_CONFLICT（不重复释放，账本不双退）
    again = svc.fail_job(TENANT_A, r.job_id, "worker-1", "EXEC_TIMEOUT")
    assert not again.ok and again.code == SERVICE_STATE_CONFLICT and again.http_status == 409
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    assert len(svc.ledger(TENANT_A).entries()) == 2
    _assert_clean(svc)


def test_retryable_failure_backoff_then_max_attempts_dlq_releases():
    svc, clock = _make_service(token_limit=1000.0, policy=_policy(max_attempts=2, base_delay_s=10.0, jitter_ratio=0.0))
    owner = _owner()
    r = _submit(svc, owner, "k-retry", amount=100.0)
    _run_to_running(svc, r.job_id)

    # 第 1 次失败（可重试）→ 退避回队，预占保持、不释放
    first = svc.fail_job(TENANT_A, r.job_id, "worker-1", "EXEC_TIMEOUT", "timeout", rng_sample=0.5)
    assert first.ok and first.reason_code == "RETRY_SCHEDULED" and first.job_status == "queued"
    assert first.queue_code == "RETRY_SCHEDULED" and first.retry_delay_s == pytest.approx(10.0)
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert [e.kind for e in svc.ledger(TENANT_A).entries()] == ["reserve"]
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "queued"

    # 退避未到期不能租约（409 STATE_CONFLICT，原因 NOT_YET_DUE）
    not_due = svc.lease_job(TENANT_A, r.job_id, "worker-1")
    assert not not_due.ok and not_due.code == SERVICE_STATE_CONFLICT and not_due.reason_code == "NOT_YET_DUE"
    assert not_due.retry_delay_s == pytest.approx(10.0)

    clock.advance(10.0)
    leased = svc.lease_job(TENANT_A, r.job_id, "worker-1")
    assert leased.ok and leased.reason_code == "LEASED" and leased.job_status == "leased"
    assert svc.start_job(TENANT_A, r.job_id, "worker-1").ok

    # 第 2 次失败：重试耗尽 → DLQ + 自动释放
    exhausted = svc.fail_job(TENANT_A, r.job_id, "worker-1", "EXEC_TIMEOUT", "timeout again")
    assert exhausted.ok and exhausted.reason_code == "DEAD_LETTERED"
    assert exhausted.job_status == "failed" and exhausted.dlq_id and exhausted.release_entry_id
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    assert [e.kind for e in svc.ledger(TENANT_A).entries()] == ["reserve", "release"]
    dlq = svc.queue(TENANT_A).dlq_inspect(tenant_id=TENANT_A)
    assert len(dlq) == 1 and dlq[0].source_reason == "MAX_ATTEMPTS_EXCEEDED"
    assert dlq[0].attempts == 2 and dlq[0].max_attempts == 2
    assert svc.observability.metrics.counter_value(
        "ais_cloud_jobs_dead_lettered_total",
        labels={"tenant_id": TENANT_A, "source_reason": "MAX_ATTEMPTS_EXCEEDED"},
    ) == 1.0
    _assert_clean(svc)


def test_cancel_queued_immediate_release():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    r = _submit(svc, owner, "k-cq", amount=100.0)
    assert r.ok and svc.ledger(TENANT_A).used(DIM) == 100.0

    cancelled = svc.cancel_job(owner, tenant_id=TENANT_A, job_id=r.job_id, reason="not needed")
    assert cancelled.ok and cancelled.code == SERVICE_OK and cancelled.http_status == 200
    assert cancelled.reason_code == "CANCELED" and cancelled.cancel_outcome == "canceled"
    assert cancelled.job_status == "canceled" and cancelled.release_entry_id is not None
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    entries = svc.ledger(TENANT_A).entries()
    assert [e.kind for e in entries] == ["reserve", "release"]
    assert entries[1].balance_delta == -100.0
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "canceled"

    actions = [svc.observability.audit_sink.get(e).action for e in cancelled.audit_event_ids]
    assert actions == [AUDIT_QUOTA_RELEASE, AUDIT_CANCEL]
    cancel_ev = svc.observability.audit_sink.get(cancelled.audit_event_ids[1])
    assert cancel_ev.decision == "allow" and cancel_ev.reason_code == "CANCELED"
    assert cancel_ev.details_dict["cancel_outcome"] == "canceled"
    assert svc.observability.metrics.counter_value(
        "ais_cloud_queue_cancel_total", labels={"tenant_id": TENANT_A, "outcome": "canceled"}
    ) == 1.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_jobs_completed_total", labels={"tenant_id": TENANT_A, "outcome": "canceled"}
    ) == 1.0
    _assert_clean(svc)


def test_cancel_running_cooperative_confirm_release():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    editor = _principal("editor")
    r = _submit(svc, owner, "k-cr", amount=100.0)
    _run_to_running(svc, r.job_id)
    assert svc.ledger(TENANT_A).used(DIM) == 100.0

    # running 取消：标记 cancel_requested，不立即释放
    requested = svc.cancel_job(editor, tenant_id=TENANT_A, job_id=r.job_id, reason="stop please")
    assert requested.ok and requested.code == SERVICE_OK and requested.http_status == 200
    assert requested.reason_code == "CANCEL_REQUESTED" and requested.cancel_outcome == "cancel_requested"
    assert requested.job_status == "running" and requested.release_entry_id is None
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    job = svc.queue(TENANT_A).get_job(r.job_id)
    assert job.cancel_requested is True and job.cancel_requested_by == editor.principal_id
    assert svc.observability.metrics.counter_value(
        "ais_cloud_queue_cancel_total", labels={"tenant_id": TENANT_A, "outcome": "cancel_requested"}
    ) == 1.0

    # 已请求取消的 running 任务不能 complete（409 CANCEL_REQUESTED_CONFLICT），账本不变
    conflict = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=80.0)
    assert not conflict.ok and conflict.code == SERVICE_STATE_CONFLICT and conflict.http_status == 409
    assert conflict.reason_code == "CANCEL_REQUESTED_CONFLICT"
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "running"

    # 重复取消：幂等返回 CANCEL_REQUESTED（replayed）
    repeat = svc.cancel_job(editor, tenant_id=TENANT_A, job_id=r.job_id, reason="again")
    assert repeat.ok and repeat.reason_code == "CANCEL_REQUESTED" and repeat.cancel_outcome == "cancel_requested"

    # 错误 lease_owner 确认取消 → STATE_CONFLICT LEASE_OWNER_MISMATCH
    wrong = svc.confirm_cancel_job(TENANT_A, r.job_id, "worker-2")
    assert not wrong.ok and wrong.code == SERVICE_STATE_CONFLICT and wrong.reason_code == "LEASE_OWNER_MISMATCH"
    assert svc.ledger(TENANT_A).used(DIM) == 100.0

    # 正确 worker 合作式确认取消 → canceled + 释放
    confirmed = svc.confirm_cancel_job(TENANT_A, r.job_id, "worker-1", reason="acked")
    assert confirmed.ok and confirmed.reason_code == "CANCELED" and confirmed.cancel_outcome == "canceled"
    assert confirmed.job_status == "canceled" and confirmed.release_entry_id is not None
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    assert [e.kind for e in svc.ledger(TENANT_A).entries()] == ["reserve", "release"]
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "canceled"
    actions = [svc.observability.audit_sink.get(e).action for e in confirmed.audit_event_ids]
    assert actions == [AUDIT_QUOTA_RELEASE, AUDIT_CANCEL_CONFIRM]
    assert svc.observability.metrics.counter_value(
        "ais_cloud_queue_cancel_total", labels={"tenant_id": TENANT_A, "outcome": "canceled"}
    ) == 1.0
    _assert_clean(svc)

    # leased 状态取消同理：lease → cancel → confirm
    r2 = _submit(svc, owner, "k-cr2", amount=50.0)
    assert svc.lease_job(TENANT_A, r2.job_id, "worker-1").ok
    req2 = svc.cancel_job(owner, tenant_id=TENANT_A, job_id=r2.job_id, reason="cancel before start")
    assert req2.ok and req2.reason_code == "CANCEL_REQUESTED" and req2.job_status == "leased"
    assert svc.ledger(TENANT_A).used(DIM) == 50.0
    conf2 = svc.confirm_cancel_job(TENANT_A, r2.job_id, "worker-1")
    assert conf2.ok and conf2.cancel_outcome == "canceled" and svc.ledger(TENANT_A).used(DIM) == 0.0
    _assert_clean(svc)


def test_cancel_terminal_conflict_409_no_release():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    r = _submit(svc, owner, "k-ct", amount=100.0)
    _run_to_running(svc, r.job_id)
    done = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=60.0)
    assert done.ok
    entries_before = len(svc.ledger(TENANT_A).entries())
    assert svc.ledger(TENANT_A).used(DIM) == 60.0

    conflict = svc.cancel_job(owner, tenant_id=TENANT_A, job_id=r.job_id, reason="too late")
    assert not conflict.ok and conflict.code == SERVICE_STATE_CONFLICT and conflict.http_status == 409
    assert conflict.reason_code == "CANCEL_CONFLICT" and conflict.cancel_outcome == "conflict"
    assert conflict.job_status == "succeeded" and conflict.release_entry_id is None
    assert svc.ledger(TENANT_A).used(DIM) == 60.0
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "succeeded"
    assert svc.observability.metrics.counter_value(
        "ais_cloud_queue_cancel_total", labels={"tenant_id": TENANT_A, "outcome": "conflict"}
    ) == 1.0
    deny = svc.observability.events(action=AUDIT_CANCEL, decision="deny")
    assert deny and deny[-1].reason_code == "CANCEL_CONFLICT"
    _assert_clean(svc)

    # 已失败（DLQ）任务取消同样是终态冲突
    r2 = _submit(svc, owner, "k-ct2", amount=50.0)
    _run_to_running(svc, r2.job_id)
    assert svc.fail_job(TENANT_A, r2.job_id, "worker-1", "VALIDATION_ERROR").reason_code == "DEAD_LETTERED"
    c2 = svc.cancel_job(owner, tenant_id=TENANT_A, job_id=r2.job_id)
    assert not c2.ok and c2.code == SERVICE_STATE_CONFLICT and c2.reason_code == "CANCEL_CONFLICT"
    _assert_clean(svc)

    # 不存在的任务 → NOT_FOUND
    missing = svc.cancel_job(owner, tenant_id=TENANT_A, job_id="nonexistent-job")
    assert not missing.ok and missing.code == SERVICE_NOT_FOUND and missing.http_status == 404
    assert missing.reason_code == "JOB_NOT_FOUND"
    _assert_clean(svc)


def test_reverse_authorization_admin_owner_allowed_editor_viewer_denied():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    admin = _principal("admin")
    editor = _principal("editor")
    viewer = _principal("viewer")

    # 两个已结算任务（分别用于 admin / owner 冲正）
    settled = []
    for key, amount, actual in (("k-rev-a", 300.0, 200.0), ("k-rev-b", 150.0, 150.0)):
        r = _submit(svc, owner, key, amount=amount)
        assert r.ok
        _run_to_running(svc, r.job_id)
        c = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=actual)
        assert c.ok
        settled.append(c.settle_entry_id)
    assert svc.ledger(TENANT_A).used(DIM) == 350.0
    entries_before = len(svc.ledger(TENANT_A).entries())

    assert REVERSAL_ROLES == frozenset({Role.OWNER, Role.ADMIN})
    assert REVERSAL_PERMISSIONS == (Permission.AUDIT_READ, Permission.BILLING_READ)

    # editor / viewer / service_agent 一律拒绝：零账本变化，审计拒绝 + 指标
    agent = Principal(
        principal_id="agent-rev", tenant_id=TENANT_A, role=Role.SERVICE_AGENT, kind="service_agent",
        scopes={"job:submit", "job:read", "job:cancel", "project:read", "artifact:read"},
    )
    for who, expected_reason in ((editor, "ROLE_DENIED"), (viewer, "ROLE_DENIED"), (agent, "SCOPE_DENIED")):
        res = svc.reverse_settlement(
            who, tenant_id=TENANT_A, settle_entry_id=settled[0], idempotency_key=f"rev-{who.principal_id}", reason="try"
        )
        assert not res.ok and res.code == SERVICE_PERMISSION_DENIED and res.http_status == 403
        assert res.reason_code == expected_reason
        ev = svc.observability.audit_sink.get(res.audit_event_ids[0])
        assert ev.action == AUDIT_QUOTA_REVERSE and ev.decision == "deny" and ev.reason_code == expected_reason
        assert ev.actor_id == who.principal_id
    assert svc.ledger(TENANT_A).used(DIM) == 350.0
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert svc.observability.metrics.counter_value(
        "ais_cloud_auth_decisions_total",
        labels={"tenant_id": TENANT_A, "action": AUDIT_QUOTA_REVERSE, "decision": "deny", "role": "editor"},
    ) == 1.0
    _assert_clean(svc)

    # admin 冲正成功：整笔冲回，只追加反向分录，历史行保留
    admin_rev = svc.reverse_settlement(
        admin, tenant_id=TENANT_A, settle_entry_id=settled[0], idempotency_key="rev-admin", reason="billing correction"
    )
    assert admin_rev.ok and admin_rev.code == SERVICE_OK and admin_rev.reason_code == "OK"
    assert admin_rev.reverse_entry_id is not None and admin_rev.replayed is False
    assert svc.ledger(TENANT_A).used(DIM) == 150.0
    entries = svc.ledger(TENANT_A).entries()
    assert entries[-1].kind == "reverse" and entries[-1].amount == 200.0 and entries[-1].balance_delta == -200.0
    assert entries[-1].related_entry_id == settled[0] and entries[-1].reason == "billing correction"
    assert len(entries) == entries_before + 1
    rev_event = svc.observability.audit_sink.get(admin_rev.audit_event_ids[0])
    assert rev_event.action == AUDIT_QUOTA_REVERSE and rev_event.decision == "allow"
    assert rev_event.details_dict["target_settle_entry_id"] == settled[0]
    assert svc.observability.metrics.counter_value(
        "ais_cloud_quota_operations_total",
        labels={"tenant_id": TENANT_A, "dimension": DIM, "operation": "reverse", "code": "OK"},
    ) == 1.0
    _assert_clean(svc)

    # owner 冲正另一笔成功
    owner_rev = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id=settled[1], idempotency_key="rev-owner", reason="goodwill"
    )
    assert owner_rev.ok and owner_rev.reverse_entry_id is not None
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    _assert_clean(svc)


def test_reverse_requires_reason_and_prevents_double_reverse_and_replays():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    r = _submit(svc, owner, "k-rev", amount=200.0)
    _run_to_running(svc, r.job_id)
    c = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=120.0)
    settle_id = c.settle_entry_id
    assert settle_id
    entries_before = len(svc.ledger(TENANT_A).entries())

    # 空 / 纯空白 / 非字符串 reason → REASON_REQUIRED（400），账本不变
    for bad_reason in ("", "   ", None):
        res = svc.reverse_settlement(
            owner, tenant_id=TENANT_A, settle_entry_id=settle_id, idempotency_key=f"rev-bad-{bad_reason}", reason=bad_reason  # type: ignore[arg-type]
        )
        assert not res.ok and res.code == SERVICE_REASON_REQUIRED and res.http_status == 400
        assert res.reason_code == SERVICE_REASON_REQUIRED
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert svc.ledger(TENANT_A).used(DIM) == 120.0

    # 对 reserve 分录冲正（不是 settle）→ STATE_CONFLICT INVALID_LEDGER_STATE
    not_settle = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id=r.reserve_entry_id, idempotency_key="rev-res", reason="wrong entry"
    )
    assert not not_settle.ok and not_settle.code == SERVICE_STATE_CONFLICT
    assert not_settle.reason_code == "INVALID_LEDGER_STATE"

    # 不存在的分录 → NOT_FOUND ENTRY_NOT_FOUND
    not_found = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id="missing-entry-id", idempotency_key="rev-missing", reason="x"
    )
    assert not not_found.ok and not_found.code == SERVICE_NOT_FOUND and not_found.reason_code == "ENTRY_NOT_FOUND"

    # 首次冲正成功
    first = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id=settle_id, idempotency_key="rev-ok", reason="refund"
    )
    assert first.ok and first.reverse_entry_id and svc.ledger(TENANT_A).used(DIM) == 0.0

    # 同键重放 → 幂等返回同一反向分录，不重复返还
    replay = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id=settle_id, idempotency_key="rev-ok", reason="refund"
    )
    assert replay.ok and replay.replayed and replay.reverse_entry_id == first.reverse_entry_id
    assert svc.ledger(TENANT_A).used(DIM) == 0.0

    # 换键二次冲正 → ALREADY_REVERSED（409），不重复返还
    second = svc.reverse_settlement(
        owner, tenant_id=TENANT_A, settle_entry_id=settle_id, idempotency_key="rev-twice", reason="again"
    )
    assert not second.ok and second.code == SERVICE_ALREADY_REVERSED and second.http_status == 409
    assert second.reason_code == "ALREADY_REVERSED" and second.ledger_code == "ALREADY_REVERSED"
    assert svc.ledger(TENANT_A).used(DIM) == 0.0
    assert len(svc.ledger(TENANT_A).entries()) == entries_before + 1
    _assert_clean(svc)


def test_service_trace_pollution_rejected_and_not_written_to_victim_tenant():
    svc, _ = _make_service(token_limit=1000.0)
    owner_a = _owner(TENANT_A)
    r = _submit(svc, owner_a, "k-tp", amount=100.0)
    assert r.ok
    obs = svc.observability
    entries_before = len(svc.ledger(TENANT_A).entries())
    jobs_before = len(svc.queue(TENANT_A).jobs())

    # 主体 A 拿着「绑定租户 B」的 trace 调 A 的接口 → 跨租户污染拒绝
    foreign_trace = obs.start_trace(tenant_id=TENANT_B)
    polluted_submit = svc.submit_job(
        owner_a, tenant_id=TENANT_A, project_id=PROJECT, dimension=DIM, amount=10.0,
        idempotency_key="k-tp-2", trace=foreign_trace,
    )
    assert not polluted_submit.ok and polluted_submit.code == SERVICE_CROSS_TENANT_DENIED
    assert polluted_submit.http_status == 403 and polluted_submit.reason_code == SERVICE_REASON_TRACE_TENANT_MISMATCH
    assert polluted_submit.trace_id != foreign_trace.trace_id  # 拒绝记录在主体自己的新 trace 上
    # 被拒绝的调用零副作用
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    assert len(svc.queue(TENANT_A).jobs()) == jobs_before
    assert svc.ledger(TENANT_A).used(DIM) == 100.0
    # 没有任何审计事件写进那条他租户 trace（防污染）
    assert obs.events(trace_id=foreign_trace.trace_id) == ()
    ev = obs.audit_sink.get(polluted_submit.audit_event_ids[0])
    assert ev.tenant_id == TENANT_A and ev.decision == "deny"
    assert ev.reason_code == SERVICE_REASON_TRACE_TENANT_MISMATCH
    assert ev.details_dict["claimed_trace_tenant"] == TENANT_B

    # 取消接口同理
    polluted_cancel = svc.cancel_job(owner_a, tenant_id=TENANT_A, job_id=r.job_id, trace=foreign_trace)
    assert not polluted_cancel.ok and polluted_cancel.code == SERVICE_CROSS_TENANT_DENIED
    assert polluted_cancel.reason_code == SERVICE_REASON_TRACE_TENANT_MISMATCH
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "queued"

    # worker 路径：trace 租户必须等于目标租户
    polluted_lease = svc.lease_job(TENANT_A, r.job_id, "worker-1", trace=foreign_trace)
    assert not polluted_lease.ok and polluted_lease.code == SERVICE_CROSS_TENANT_DENIED
    assert polluted_lease.reason_code == SERVICE_REASON_TRACE_TENANT_MISMATCH
    assert svc.queue(TENANT_A).get_job(r.job_id).status == "queued"
    # 正确租户 trace 正常工作
    good_trace = obs.start_trace(tenant_id=TENANT_A, request_id=r.trace_id[:0] or None)
    assert svc.lease_job(TENANT_A, r.job_id, "worker-1", trace=good_trace).ok

    # 冲正接口：跨租户 trace 同样拒绝且不触碰账本
    polluted_rev = svc.reverse_settlement(
        owner_a, tenant_id=TENANT_A, settle_entry_id=r.reserve_entry_id, idempotency_key="rev-tp",
        reason="x", trace=foreign_trace,
    )
    assert not polluted_rev.ok and polluted_rev.code == SERVICE_CROSS_TENANT_DENIED
    assert len(svc.ledger(TENANT_A).entries()) == entries_before
    _assert_clean(svc)


def test_service_traceparent_resume_propagates_trace_id_everywhere():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    obs = svc.observability
    # 入站 traceparent（外部调用方传入）→ 续接为本服务 span
    inbound = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"
    resumed = obs.resume_trace(inbound, tenant_id=TENANT_A, request_id="req-inbound")
    assert resumed.trace_id == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert resumed.parent_span_id == "00f067aa0ba902b7"
    r = _submit(svc, owner, "k-tp-resume", amount=50.0, trace=resumed)
    assert r.ok and r.trace_id == inbound.split("-")[1] and r.span_id == resumed.span_id
    ev = obs.audit_sink.get(r.audit_event_ids[0])
    assert ev.trace_id == r.trace_id and ev.span_id == resumed.span_id
    assert ev.request_id == "req-inbound"
    # 结果对象可回填出站 traceparent，沿用同一 trace_id 与本次 span_id
    assert f"00-{r.trace_id}-{r.span_id}-01" == resumed.traceparent
    # 派生 child span 继续透传
    child = obs.child_span(resumed)
    lease = svc.lease_job(TENANT_A, r.job_id, "worker-1", trace=child)
    assert lease.ok and lease.trace_id == r.trace_id and lease.span_id == child.span_id
    # 全部事件在同一 trace_id 上
    trace_events = obs.events(trace_id=r.trace_id)
    assert len(trace_events) == 3 and {e.span_id for e in trace_events} == {resumed.span_id, child.span_id}
    _assert_clean(svc)


def test_tenant_registration_and_unknown_tenant_fail_closed():
    svc, _ = _make_service()
    with pytest.raises(InvariantViolation) as ei:
        svc.register_tenant(TENANT_A)
    assert ei.value.code == "TENANT_ALREADY_REGISTERED"
    with pytest.raises(InvariantViolation) as ei:
        svc.ledger("tenant-zz")
    assert ei.value.code == "TENANT_NOT_REGISTERED"
    with pytest.raises(InvariantViolation) as ei:
        svc.register_tenant("tenant-c", plan="nonexistent-tier")
    assert ei.value.code == "INVALID_PLAN"

    # 注册 C 租户后按字符串档位注册可用；未注册租户的主体调用 → INVALID_ARGUMENT（fail-closed）
    ghost = _principal("owner", "tenant-ghost", "ghost-owner")
    res = svc.submit_job(
        ghost, tenant_id="tenant-ghost", project_id=PROJECT, dimension=DIM, amount=10.0, idempotency_key="k-ghost"
    )
    assert not res.ok and res.code == SERVICE_INVALID_ARGUMENT
    assert res.reason_code == SERVICE_REASON_TENANT_NOT_REGISTERED
    assert svc.observability.events(tenant_id="tenant-ghost", decision="deny") != ()
    _assert_clean(svc)

    svc.register_tenant("tenant-c", plan="pro")
    assert svc.ledger("tenant-c").limit(DIM) == DRAFT_PLANS["pro"].limit_for(DIM)
    _assert_clean(svc)


def test_missing_reservation_job_rejected_without_side_effects():
    svc, _ = _make_service(token_limit=1000.0)
    # 直接向队列塞一个没有预占分录入队的任务（绕过服务层）
    q = svc.queue(TENANT_A)
    sub = q.submit(
        tenant_id=TENANT_A, project_id=PROJECT, submitted_by="user-owner", idempotency_key="raw-key", params=None
    )
    assert sub.ok and sub.job is not None
    job_id = sub.job.job_id
    assert svc.lease_job(TENANT_A, job_id, "worker-1").ok
    assert svc.start_job(TENANT_A, job_id, "worker-1").ok
    res = svc.complete_job(TENANT_A, job_id, "worker-1", actual=10.0)
    assert not res.ok and res.code == SERVICE_STATE_CONFLICT
    assert res.reason_code == SERVICE_REASON_MISSING_RESERVATION
    assert svc.queue(TENANT_A).get_job(job_id).status == "running"
    assert svc.ledger(TENANT_A).entries() == ()
    # 该任务没有预占 → 不触发「终态未释放」类假阳性
    _assert_clean(svc)


def test_worker_ops_on_unknown_job_and_wrong_owner_return_not_found_or_conflict():
    svc, _ = _make_service(token_limit=1000.0)
    r = _submit(svc, _owner(), "k-w", amount=100.0)
    assert r.ok
    nf = svc.lease_job(TENANT_A, "missing-job", "worker-1")
    assert not nf.ok and nf.code == SERVICE_NOT_FOUND and nf.http_status == 404
    done = svc.complete_job(TENANT_A, "missing-job", "worker-1", actual=1.0)
    assert not done.ok and done.code == SERVICE_NOT_FOUND and done.reason_code == "JOB_NOT_FOUND"
    # queued 状态直接 complete → STATE_CONFLICT INVALID_QUEUE_STATE
    bad = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=10.0)
    assert not bad.ok and bad.code == SERVICE_STATE_CONFLICT and bad.reason_code == "INVALID_QUEUE_STATE"
    # 租约给 w1 后 w2 start → LEASE_OWNER_MISMATCH
    assert svc.lease_job(TENANT_A, r.job_id, "worker-1").ok
    wrong = svc.start_job(TENANT_A, r.job_id, "worker-2")
    assert not wrong.ok and wrong.code == SERVICE_STATE_CONFLICT and wrong.reason_code == "LEASE_OWNER_MISMATCH"
    # start 后再次 lease → STATE_CONFLICT INVALID_QUEUE_STATE
    assert svc.start_job(TENANT_A, r.job_id, "worker-1").ok
    rel = svc.lease_job(TENANT_A, r.job_id, "worker-1")
    assert not rel.ok and rel.code == SERVICE_STATE_CONFLICT and rel.reason_code == "INVALID_QUEUE_STATE"
    _assert_clean(svc)


def test_concurrent_submits_share_quota_without_overdraw():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    results: list[ServiceCallResult] = []
    lock = threading.Lock()

    def _worker(i: int) -> None:
        res = _submit(svc, owner, f"k-thread-{i}", amount=100.0)
        with lock:
            results.append(res)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(16)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    ok_results = [r for r in results if r.ok]
    quota_rejected = [r for r in results if not r.ok and r.code == SERVICE_QUOTA_EXCEEDED]
    assert len(ok_results) == 10 and len(quota_rejected) == 6
    assert svc.ledger(TENANT_A).used(DIM) == 1000.0
    assert len(svc.queue(TENANT_A).jobs()) == 10
    assert len(svc.ledger(TENANT_A).entries()) == 10
    assert svc.observability.metrics.counter_value("ais_cloud_jobs_submitted_total", labels={"tenant_id": TENANT_A}) == 10.0
    assert svc.observability.metrics.counter_value(
        "ais_cloud_service_requests_total",
        labels={"tenant_id": TENANT_A, "operation": "submit_job", "outcome": SERVICE_QUOTA_EXCEEDED},
    ) == 6.0
    assert svc.verify_invariants() == ()
    # 审计哈希链在并发写入下依然连续完整
    assert svc.observability.audit_sink.verify_invariants() == ()


# =========================================================================== #
# 5) v1.2 增补 Schema 正负例
# =========================================================================== #
def _assert_closed_objects(node, path="$"):
    """递归检查 Schema 中所有 object 定义都带 additionalProperties:false（labels/details 映射除外）。"""
    if isinstance(node, dict):
        if node.get("type") == "object" and "additionalProperties" not in node:
            # 信封里只用于 allOf 的局部 properties 片段允许无 additionalProperties
            if not (set(node.keys()) <= {"properties", "required"} and path != "$"):
                raise AssertionError(f"{path} 缺少 additionalProperties:false")
        for key, value in node.items():
            _assert_closed_objects(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _assert_closed_objects(value, f"{path}[{i}]")


def test_v1_2_schema_structure_and_closed_objects():
    path = cloud_contract_v1_2_schema_path()
    assert path == REPO_ROOT / "docs" / "schema" / "cloud_contract.v1_2.schema.json"
    assert path.exists()
    schema = load_cloud_contract_v1_2_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.2"
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert set(schema["required"]) == {"schema_version", "kind", "payload"}
    assert schema["properties"]["schema_version"]["const"] == CLOUD_CONTRACT_V1_2_VERSION
    assert set(schema["properties"]["kind"]["enum"]) == set(CONTRACT_V1_2_KINDS)
    assert set(CONTRACT_V1_2_KINDS) == {
        "trace_context",
        "metric_sample",
        "observability_audit_event",
        "service_call_result",
    }
    assert set(CONTRACT_V1_2_KINDS.values()) <= set(schema["$defs"])
    assert set(schema["$defs"]) - set(CONTRACT_V1_2_KINDS.values()) == {
        "Id",
        "Timestamp",
        "ErrorCode",
        "HexTraceId",
        "HexSpanId",
        "TraceFlags",
        "Traceparent",
    }
    # kind → $ref 绑定完整且一一对应
    bound = {}
    for branch in schema["allOf"]:
        kind = branch["if"]["properties"]["kind"]["const"]
        ref = branch["then"]["properties"]["payload"]["$ref"]
        assert ref.startswith("#/$defs/")
        bound[kind] = ref.split("/")[-1]
    assert bound == CONTRACT_V1_2_KINDS
    # 枚举与代码唯一真相一致
    assert schema["$defs"]["MetricSample"]["properties"]["name"]["enum"] == list(METRICS_CATALOG)
    assert schema["$defs"]["MetricSample"]["properties"]["kind"]["enum"] == list(METRIC_KINDS)
    assert schema["$defs"]["MetricSample"]["properties"]["unit"]["enum"] == list(METRIC_UNITS)
    assert schema["$defs"]["ObservabilityAuditEvent"]["properties"]["decision"]["enum"] == list(OBSERVABILITY_DECISIONS)
    assert schema["$defs"]["ServiceCallResult"]["properties"]["code"]["enum"] == list(SERVICE_CODES)
    assert schema["$defs"]["ServiceCallResult"]["properties"]["operation"]["enum"] == list(SERVICE_CALL_OPERATIONS)
    assert schema["$defs"]["ServiceCallResult"]["properties"]["cancel_outcome"]["enum"] == list(CANCEL_OUTCOMES)
    # 全层级 object 关闭（additionalProperties:false；labels / details 用 additionalProperties: schema 映射）
    for name, defn in schema["$defs"].items():
        if defn.get("type") == "object":
            assert "additionalProperties" in defn, name
        _assert_closed_objects(defn, f"$defs.{name}")
    assert schema["$defs"]["MetricSample"]["properties"]["labels"]["additionalProperties"]["type"] == "string"
    assert schema["$defs"]["ObservabilityAuditEvent"]["properties"]["details"]["additionalProperties"]["type"] == "string"
    # 信封本体也不允许附加字段
    assert schema["additionalProperties"] is False


def test_v1_2_schema_positive_and_negative_samples():
    svc, _ = _make_service(token_limit=1000.0)
    owner = _owner()
    obs = svc.observability
    r = _submit(svc, owner, "k-schema", amount=100.0)
    _run_to_running(svc, r.job_id)
    complete = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=80.0)
    assert complete.ok
    svc.cancel_job(_principal("viewer"), tenant_id=TENANT_A, job_id="missing-job")  # 制造一条 deny 审计

    trace_payload = obs.start_trace(tenant_id=TENANT_A, request_id="req-schema", parent_span_id="00f067aa0ba902b7").to_dict()
    audit_event = obs.audit_sink.get(r.audit_event_ids[0]).to_dict()
    deny_event = obs.audit_sink.entries(decision="deny")[0].to_dict()
    metric_sample = obs.samples("ais_cloud_service_requests_total")[-1].to_dict()
    result_payload = r.to_dict()
    complete_payload = complete.to_dict()
    deny_payload = svc.submit_job(
        _principal("viewer"), tenant_id=TENANT_A, project_id=PROJECT, dimension=DIM, amount=10.0, idempotency_key="k-sd"
    ).to_dict()

    for kind, payload in (
        ("trace_context", trace_payload),
        ("metric_sample", metric_sample),
        ("observability_audit_event", audit_event),
        ("observability_audit_event", deny_event),
        ("service_call_result", result_payload),
        ("service_call_result", complete_payload),
        ("service_call_result", deny_payload),
    ):
        assert validate_cloud_v1_2_document(kind, payload) == [], (kind, payload)
        env = contract_v1_2_envelope(kind, payload)
        assert env["schema_version"] == "cloud-contract.v1.2" and env["kind"] == kind

    schema = load_cloud_contract_v1_2_schema()
    from ais.spec.schema import lightweight_validate

    # 信封层负例：版本错 / kind 错 / 少字段 / 多字段
    good_env = contract_v1_2_envelope("trace_context", trace_payload)
    assert lightweight_validate({**good_env, "schema_version": "cloud-contract.v1.1"}, schema, schema, "$")
    assert lightweight_validate({**good_env, "kind": "nope"}, schema, schema, "$")
    assert lightweight_validate({**good_env, "extra": 1}, schema, schema, "$")
    assert lightweight_validate({"schema_version": CLOUD_CONTRACT_V1_2_VERSION, "kind": "trace_context"}, schema, schema, "$")
    with pytest.raises(InvariantViolation) as ei:
        contract_v1_2_envelope("nope", {})
    assert ei.value.code == "UNKNOWN_CONTRACT_KIND"

    def _bad(kind: str, payload: dict) -> None:
        errs = validate_cloud_v1_2_document(kind, payload)
        assert errs, (kind, payload)

    # TraceContext 负例
    _bad("trace_context", {**trace_payload, "trace_id": "UPPERCASE" + "0" * 23})
    _bad("trace_context", {**trace_payload, "span_id": "short"})
    _bad("trace_context", {**trace_payload, "flags": "1"})
    _bad("trace_context", {**trace_payload, "version": "01"})
    _bad("trace_context", {**trace_payload, "traceparent": "01-" + "a" * 32 + "-" + "b" * 16 + "-01"})
    _bad("trace_context", {**trace_payload, "tenant_id": "BAD TENANT"})
    _bad("trace_context", {k: v for k, v in trace_payload.items() if k != "trace_id"})
    _bad("trace_context", {**trace_payload, "extra": "x"})

    # MetricSample 负例
    _bad("metric_sample", {**metric_sample, "name": "not_in_catalog_total"})
    _bad("metric_sample", {**metric_sample, "name": "user_signups_total"})
    _bad("metric_sample", {**metric_sample, "kind": "summary"})
    _bad("metric_sample", {**metric_sample, "unit": "ms"})
    _bad("metric_sample", {**metric_sample, "value": "1.0"})
    _bad("metric_sample", {**metric_sample, "timestamp": "yesterday"})
    _bad("metric_sample", {**metric_sample, "labels": {"tenant_id": 123}})
    _bad("metric_sample", {**metric_sample, "labels": {"tenant_id": "bad value with spaces"}})
    _bad("metric_sample", {**metric_sample, "extra": 1})
    _bad("metric_sample", {k: v for k, v in metric_sample.items() if k != "labels"})

    # ObservabilityAuditEvent 负例
    _bad("observability_audit_event", {**audit_event, "action": "jobsubmit"})
    _bad("observability_audit_event", {**audit_event, "decision": "maybe"})
    _bad("observability_audit_event", {**audit_event, "reason_code": "has space"})
    _bad("observability_audit_event", {**audit_event, "resource_type": "weird"})
    _bad("observability_audit_event", {**audit_event, "entry_hash": "not-a-hash"})
    _bad("observability_audit_event", {**audit_event, "sequence": 0})
    _bad("observability_audit_event", {**audit_event, "details": {"note": 123}})
    _bad("observability_audit_event", {**audit_event, "extra": "x"})
    _bad("observability_audit_event", {k: v for k, v in audit_event.items() if k != "entry_hash"})

    # ServiceCallResult 负例
    _bad("service_call_result", {**result_payload, "code": "NOT_A_CODE"})
    _bad("service_call_result", {**result_payload, "http_status": 500})
    _bad("service_call_result", {**result_payload, "http_status": "200"})
    _bad("service_call_result", {**result_payload, "operation": "rollback_job"})
    _bad("service_call_result", {**result_payload, "job_status": "exploded"})
    _bad("service_call_result", {**result_payload, "cancel_outcome": "maybe"})
    _bad("service_call_result", {**result_payload, "trace_id": "zz"})
    _bad("service_call_result", {**result_payload, "retry_delay_s": -1})
    _bad("service_call_result", {**result_payload, "audit_event_ids": "evt-1"})
    _bad("service_call_result", {**result_payload, "extra": "x"})
    _bad("service_call_result", {k: v for k, v in result_payload.items() if k != "trace_id"})


def test_v1_schema_and_v1_1_schema_untouched():
    v1 = load_cloud_contract_schema()
    v11 = load_cloud_contract_v1_1_schema()
    v12 = load_cloud_contract_v1_2_schema()
    assert v1["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1"
    assert v11["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.1"
    assert v12["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.2"
    assert cloud_contract_schema_path().name == "cloud_contract.v1.schema.json"
    assert cloud_contract_v1_1_schema_path().name == "cloud_contract.v1_1.schema.json"
    assert len(CONTRACT_KINDS) == 10
    assert len(CONTRACT_V1_1_KINDS) == 5
    assert len(CONTRACT_V1_2_KINDS) == 4
    # 三份 Schema 的 kind 集合互不重叠（增量增补，不破坏旧契约）
    assert not (set(CONTRACT_V1_2_KINDS) & set(CONTRACT_KINDS))
    assert not (set(CONTRACT_V1_2_KINDS) & set(CONTRACT_V1_1_KINDS))
    # v1 / v1.1 的 $defs 不含 v1.2 的四个对象（文件未被本棒改写）
    for old in (v1, v11):
        assert not ({"TraceContext", "MetricSample", "ObservabilityAuditEvent", "ServiceCallResult"} & set(old["$defs"]))


# =========================================================================== #
# 6) 纯 stdlib / 零网络 / 零 server 接线 / 导出完整性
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
THIRD_BATON_ALLOWED_IMPORTS = {
    "__future__",
    "hashlib",
    "json",
    "math",
    "re",
    "secrets",
    "threading",
    "time",
    "uuid",
    "dataclasses",
    "datetime",
    "pathlib",
    "typing",
    "ais",
}


def test_cloud_package_v3_modules_stdlib_only_and_no_server_wiring():
    py_files = sorted(CLOUD_PKG.glob("*.py"))
    assert {p.name for p in py_files} == {
        "__init__.py",
        "models.py",
        "rbac.py",
        "metering.py",
        "ledger.py",
        "queue_contract.py",
        "observability.py",
        "service_contract.py",
        # C7：连接器协议运行时（纯 stdlib，零 http/socket/urllib 导入；回环 HTTP 与 build123d 执行器在 ais/ 下独立模块）
        "connector_runtime.py",
    }
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_IMPORT_TOKENS:
            assert token not in src, f"{path.name} 出现禁止的依赖/调用：{token}"
        assert "ais.server" not in src, path.name
        assert "docker " not in src and "kubectl" not in src, path.name
    # 第三棒两个新模块：AST 级 import 白名单（纯 stdlib + 本包）
    for name in ("observability.py", "service_contract.py"):
        tree = ast.parse((CLOUD_PKG / name).read_text(encoding="utf-8"))
        roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    roots.add(node.module.split(".")[0])
        assert roots <= THIRD_BATON_ALLOWED_IMPORTS, (name, roots - THIRD_BATON_ALLOWED_IMPORTS)
        # 无任何外部 SDK / 遥测库 import（源码字符串扫描）
        low = (CLOUD_PKG / name).read_text(encoding="utf-8").lower()
        for dep in ("opentelemetry", "prometheus_client", "statsd", "datadog", "sentry_sdk"):
            assert f"import {dep}" not in low and f"from {dep}" not in low, (name, dep)
    # 不新增依赖
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for dep in ("boto3", "psycopg", "sqlalchemy", "redis", "kubernetes", "opentelemetry", "prometheus"):
        assert dep not in pyproject
    # ais/server.py 零改动 / 不引用 ais.cloud
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "ais.cloud" not in server_src and "ais/cloud" not in server_src
    assert "observability" not in server_src and "service_contract" not in server_src
    assert "/api/cloud" not in server_src and "/api/v3" not in server_src


def test_cloud_exports_preserve_v1_v2_and_add_v3_symbols():
    import ais.cloud as cloud

    assert len(cloud.__all__) == len(set(cloud.__all__))
    expected_v1 = {
        "Tenant", "Principal", "Role", "Permission", "QuotaPlan", "QuotaLedgerEntry", "UsageState",
        "CloudJob", "CloudJobStatus", "ALLOWED_JOB_TRANSITIONS", "AuditEvent", "authorize", "AuthDecision",
        "check_and_reserve_quota", "QuotaDecision", "QuotaRequest", "load_cloud_contract_schema",
        "validate_cloud_document", "cloud_contract_schema_path",
    }
    expected_v2 = {
        "QuotaLedger", "LedgerEntry", "LedgerResult", "LEDGER_ENTRY_KINDS", "LEDGER_CODES", "LEDGER_HTTP_STATUS",
        "QueuePolicy", "QueueContract", "QueueJob", "QueueResult", "compute_retry_delay_s", "is_retryable_error",
        "IdempotencyStore", "IdempotencyRecord", "IdempotencyDecision", "fingerprint_params", "DeadLetterEntry",
        "DlqAuditRecord", "CancelTransition", "CLOUD_CONTRACT_V1_1_VERSION", "CONTRACT_V1_1_KINDS",
        "load_cloud_contract_v1_1_schema", "validate_cloud_v1_1_document", "cloud_contract_v1_1_schema_path",
    }
    expected_v3 = {
        "TraceContext", "TraceParent", "parse_traceparent", "is_valid_traceparent", "assert_trace_continuation",
        "TRACEPARENT_PATTERN", "TRACE_ERROR_CODES", "MetricDefinition", "METRICS_CATALOG", "MetricSample",
        "InMemoryMetricsSink", "METRIC_ALLOWED_LABEL_KEYS", "FORBIDDEN_LABEL_KEYS", "ObservabilityAuditEvent",
        "AuditSink", "ObservabilityBundle", "OBSERVABILITY_DECISIONS", "SECRET_FIELD_NAMES", "SECRET_PATTERNS",
        "detect_plaintext_secret", "assert_no_plaintext_secret", "CloudServiceContract", "ServiceCallResult",
        "SERVICE_OK", "SERVICE_CROSS_TENANT_DENIED", "SERVICE_PERMISSION_DENIED", "SERVICE_QUOTA_EXCEEDED",
        "SERVICE_IDEMPOTENCY_CONFLICT", "SERVICE_NOT_FOUND", "SERVICE_STATE_CONFLICT", "SERVICE_ALREADY_REVERSED",
        "SERVICE_REASON_REQUIRED", "SERVICE_INVALID_ARGUMENT", "SERVICE_LEDGER_REJECTED", "SERVICE_CODES",
        "SERVICE_HTTP_STATUS", "SERVICE_CALL_OPERATIONS", "REVERSAL_ROLES", "REVERSAL_PERMISSIONS",
        "SERVICE_REASON_TRACE_TENANT_MISMATCH", "SERVICE_REASON_TENANT_NOT_REGISTERED",
        "SERVICE_REASON_MISSING_RESERVATION", "AUDIT_SUBMIT", "AUDIT_COMPLETE", "AUDIT_CANCEL",
        "AUDIT_QUOTA_RESERVE", "AUDIT_QUOTA_SETTLE", "AUDIT_QUOTA_RELEASE", "AUDIT_QUOTA_REVERSE",
        "CLOUD_CONTRACT_V1_2_VERSION", "CONTRACT_V1_2_KINDS", "load_cloud_contract_v1_2_schema",
        "validate_cloud_v1_2_document", "cloud_contract_v1_2_schema_path", "contract_v1_2_envelope",
    }
    assert expected_v1 <= set(cloud.__all__)
    assert expected_v2 <= set(cloud.__all__)
    assert expected_v3 <= set(cloud.__all__)
    for name in cloud.__all__:
        assert hasattr(cloud, name), name
    # 服务层 HTTP 映射自洽：ok ⇔ 200；拒绝码非 2xx
    for code, status in SERVICE_HTTP_STATUS.items():
        if code == SERVICE_OK:
            assert status == 200
        else:
            assert status >= 400, code


def test_full_e2e_makes_zero_socket_calls(monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("云端契约 / 可观测 / 端到端编排代码不应创建任何 socket")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)

    svc, clock = _make_service(token_limit=1000.0, policy=_policy(max_attempts=1))
    owner = _owner()
    # 正常成功链路
    r = _submit(svc, owner, "net-1", amount=100.0)
    assert r.ok
    _run_to_running(svc, r.job_id)
    c = svc.complete_job(TENANT_A, r.job_id, "worker-1", actual=90.0)
    assert c.ok and c.settle_entry_id
    # 冲正
    rev = svc.reverse_settlement(owner, tenant_id=TENANT_A, settle_entry_id=c.settle_entry_id, idempotency_key="net-rev", reason="audit")
    assert rev.ok
    # 取消
    r2 = _submit(svc, owner, "net-2", amount=50.0)
    assert svc.cancel_job(owner, tenant_id=TENANT_A, job_id=r2.job_id).ok
    # DLQ 释放
    r3 = _submit(svc, owner, "net-3", amount=50.0)
    _run_to_running(svc, r3.job_id)
    assert svc.fail_job(TENANT_A, r3.job_id, "worker-1", "VALIDATION_ERROR").reason_code == "DEAD_LETTERED"
    assert svc.verify_invariants() == ()
    assert svc.observability.verify_invariants() == ()
    assert validate_cloud_v1_2_document("service_call_result", c.to_dict()) == []
    assert validate_cloud_v1_2_document("observability_audit_event", svc.observability.audit_sink.get(c.audit_event_ids[0]).to_dict()) == []
    assert validate_cloud_v1_2_document("metric_sample", svc.observability.samples("ais_cloud_audit_events_total")[-1].to_dict()) == []
    assert validate_cloud_v1_2_document("trace_context", svc.observability.start_trace(tenant_id=TENANT_A).to_dict()) == []
    assert load_cloud_contract_v1_2_schema()["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1.2"
    assert json.dumps(svc.observability.snapshot())[:1] == "{"
