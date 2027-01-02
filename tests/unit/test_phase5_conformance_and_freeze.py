"""Phase 5 第四棒收口：契约冻结一致性 / 属性测试（纯本地、零网络、确定性）。

覆盖（零外部网络调用、零真实云资源、零真实密钥、零 sleep 等待）：
  * 三方一致性：代码常量 ↔ v1 / v1.1 / v1.2 Schema 枚举 ↔ `docs/PHASE5_CONTRACT_FREEZE.md`
    （kind / 角色 / 权限 / 容量维度 / 状态机 / 取消结果 / 指标名·类型·单位 /
    服务操作名 / 错误码 / HTTP 状态映射 / 原因码）；
  * Schema fuzz 不崩：确定性 seed，对三套轻量校验器喂数百组随机畸形输入
    （深嵌套、超长串、NaN/Inf、错类型、未知字段、缺必填字段、Unicode/控制字符），
    断言永不抛未捕获异常且非法样本被稳定拒绝；
  * 密钥拒收 fuzz 不回显：确定性构造 11+ 类伪造密钥变体（嵌进 details 嵌套
    dict/list、键位置、大小写/前后缀、URL/JSON 转义包装），断言 AuditSink 拒收、
    异常信息与已存记录 0 回显明文子串、零落盘；
  * 跨租户隔离属性测试：多租户 × 多角色 × 多动作 × 多资源组合，跨租户 100%
    `CROSS_TENANT_DENIED`（403）、零账本扣减、零入队、目标租户审计零污染、
    跨租户 trace 续接 100% 拒绝；
  * 哈希链篡改必检出属性测试：QuotaLedger 与 AuditSink 合法链条，穷举 + 随机篡改
    任意首/中/尾记录的任意字段（payload / sequence / prev / hash / tenant /
    amount / 删除 / 重排），`verify_invariants()` 100% 检出；
  * 纯 stdlib / 零网络 / 零 server 接线 / Schema 指纹冻结 / 文档无本机绝对路径。

安全硬加固（本棒最小改动，仅 `ais/cloud/observability.py`）：
  * `_normalize_details` 对 details **键位置**也做明文密钥扫描，且非法键异常不回显键原文；
  * `AuditSink.verify_invariants` 增补 `_by_id` 索引一致性校验（截断 `_events` 尾部可检出）。
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import random
import re
import socket
import string
from dataclasses import fields as dataclass_fields
from pathlib import Path
from urllib.parse import quote

import pytest

from ais.cloud import (
    ALLOWED_JOB_TRANSITIONS,
    AUDIT_DECISIONS,
    AUDIT_RESOURCE_TYPES,
    AUTH_CODES,
    AUTH_ALLOWED,
    CANCEL_OUTCOMES,
    CLOUD_CONTRACT_V1_1_VERSION,
    CLOUD_CONTRACT_V1_2_VERSION,
    CLOUD_CONTRACT_VERSION,
    CONTRACT_KINDS,
    CONTRACT_V1_1_KINDS,
    CONTRACT_V1_2_KINDS,
    CANCELED,
    CrossTenantAccessError,
    CloudContractError,
    CloudServiceContract,
    DEFAULT_NON_RETRYABLE_ERROR_CODES,
    DLQ_SOURCE_REASONS,
    DLQ_STATUSES,
    DRAFT_PLANS,
    FORBIDDEN_LABEL_KEYS,
    JOB_STATUSES,
    LEDGER_CODES,
    LEDGER_ENTRY_KINDS,
    LEDGER_HTTP_STATUS,
    METRICS_CATALOG,
    METRIC_ALLOWED_LABEL_KEYS,
    METRIC_KINDS,
    METRIC_UNITS,
    OBSERVABILITY_DECISIONS,
    OBS_ERROR_CODES,
    PERMISSIONS,
    PLAN_TIERS,
    QUOTA_CODES,
    QUOTA_DIMENSIONS,
    QUOTA_HTTP_STATUS,
    QUEUE_RESULT_CODES,
    QUEUE_RESULT_HTTP,
    ROLE_PERMISSIONS,
    ROLES,
    SECRET_FIELD_NAMES,
    SERVICE_CALL_OPERATIONS,
    SERVICE_CODES,
    SERVICE_HTTP_STATUS,
    SERVICE_REASON_MISSING_RESERVATION,
    SERVICE_REASON_REQUIRED,
    SERVICE_REASON_TENANT_NOT_REGISTERED,
    SERVICE_REASON_TRACE_TENANT_MISMATCH,
    TERMINAL_JOB_STATUSES,
    TRACE_ERROR_CODES,
    TRACE_VERSION,
    AuditSink,
    CloudJobStatus,
    LedgerEntry,
    ObservabilityAuditEvent,
    Permission,
    Principal,
    QuotaLedger,
    QuotaPlan,
    QueuePolicy,
    Role,
    TraceContext,
    assert_trace_continuation,
    authorize,
    detect_plaintext_secret,
    load_cloud_contract_schema,
    load_cloud_contract_v1_1_schema,
    load_cloud_contract_v1_2_schema,
    validate_cloud_document,
    validate_cloud_v1_1_document,
    validate_cloud_v1_2_document,
)
from ais.cloud import ledger as ledger_mod
from ais.cloud import metering as metering_mod
from ais.cloud import models as models_mod
from ais.cloud import observability as obs_mod
from ais.cloud import queue_contract as queue_mod
from ais.cloud import rbac as rbac_mod
from ais.cloud import service_contract as service_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CLOUD_PKG = REPO_ROOT / "ais" / "cloud"
FREEZE_DOC = REPO_ROOT / "docs" / "PHASE5_CONTRACT_FREEZE.md"

V1_SHA256 = "f1c8442d22497c9427daea669f5c71330a27270ca88304291e462f6b9f00022f"
V11_SHA256 = "0e3dd49dc0a4834fa2e9925d8827b35b6a5799d0399efaed0fa87666f71183b6"
V12_SHA256 = "76f43d0756bbe3cef2d6dd92abdcbdf5f0214f11cee1e358b1b8b6b40d201228"

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
TENANT_C = "tenant-c"
TENANTS = (TENANT_A, TENANT_B, TENANT_C)
DIM = models_mod.DIM_MODEL_TOKENS


# --------------------------------------------------------------------------- #
# 通用辅助
# --------------------------------------------------------------------------- #
def _schema(version: str) -> dict:
    return json.loads((REPO_ROOT / "docs" / "schema" / f"cloud_contract.{version}.schema.json").read_text(encoding="utf-8"))


def _all_eq(label: str, code_values, schema_values) -> None:
    assert list(code_values) == list(schema_values), (
        f"{label} 代码与 Schema 枚举不一致：code={list(code_values)} schema={list(schema_values)}"
    )


class _EpochClock:
    def __init__(self, now: float = 1_800_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _SeqHex:
    """确定性 token_hex（合法、互不相同、非全零）。"""

    def __init__(self) -> None:
        self.n = 0

    def __call__(self, nbytes: int) -> str:
        self.n += 1
        return f"{self.n:0{nbytes * 2}x}"


def _plan(token_limit: float = 100_000.0) -> QuotaPlan:
    return QuotaPlan(
        tier="free",
        limits={
            "sandbox_cpu_seconds": 100_000.0,
            "model_tokens": token_limit,
            "storage_gb_month": 1_000.0,
            "concurrent_jobs": 100.0,
            "exports": 1_000.0,
        },
        description="freeze test plan",
    )


def _policy(**overrides) -> QueuePolicy:
    base = dict(
        max_attempts=2,
        base_delay_s=1.0,
        backoff_factor=2.0,
        max_delay_s=10.0,
        jitter_ratio=0.2,
        lease_ttl_s=60.0,
        idempotency_ttl_s=3600.0,
        dlq_retention_days=14,
    )
    base.update(overrides)
    return QueuePolicy(**base)


def _principal(role: Role, tenant: str) -> Principal:
    if role is Role.SERVICE_AGENT:
        return Principal(
            principal_id=f"agent-{tenant}",
            tenant_id=tenant,
            role=Role.SERVICE_AGENT,
            kind="service_agent",
            scopes=frozenset(PERMISSIONS),
        )
    return Principal(
        principal_id=f"user-{role.value}-{tenant}",
        tenant_id=tenant,
        role=role,
    )


# =========================================================================== #
# 1) Schema 三方一致性：代码常量 ↔ v1 / v1.1 / v1.2 Schema 枚举
# =========================================================================== #
def test_v1_schema_code_enum_conformance():
    v1 = _schema("v1")
    defs = v1["$defs"]
    assert models_mod.CLOUD_CONTRACT_VERSION == v1["properties"]["schema_version"]["const"]
    _all_eq("v1 kind", CONTRACT_KINDS.keys(), v1["properties"]["kind"]["enum"])
    # 每个 kind 在 $defs 有同名对象，且 allOf 分支 const 一一对应
    branch_kinds = []
    for branch in v1["allOf"]:
        assert branch["if"]["required"] == ["kind"]
        branch_kinds.append(branch["if"]["properties"]["kind"]["const"])
    _all_eq("v1 kind allOf", CONTRACT_KINDS.keys(), branch_kinds)
    for kind, def_name in CONTRACT_KINDS.items():
        assert def_name in defs, f"v1 kind={kind} 缺 $defs.{def_name}"

    _all_eq("plan_tier(Tenant)", PLAN_TIERS, defs["Tenant"]["properties"]["plan_tier"]["enum"])
    _all_eq("plan_tier(QuotaPlan)", PLAN_TIERS, defs["QuotaPlan"]["properties"]["tier"]["enum"])
    _all_eq("plan_tier(QuotaLedgerEntry)", PLAN_TIERS, defs["QuotaLedgerEntry"]["properties"]["plan_tier"]["enum"])
    _all_eq("tenant status", models_mod.TENANT_STATUSES, defs["Tenant"]["properties"]["status"]["enum"])
    _all_eq("roles", ROLES, defs["Principal"]["properties"]["role"]["enum"])
    _all_eq("principal kinds", models_mod.PRINCIPAL_KINDS, defs["Principal"]["properties"]["kind"]["enum"])
    _all_eq("permissions(Principal.scopes)", PERMISSIONS, defs["Principal"]["properties"]["scopes"]["items"]["enum"])
    _all_eq("permissions(ApiKey.scopes)", PERMISSIONS, defs["ApiKey"]["properties"]["scopes"]["items"]["enum"])
    _all_eq("dimensions(QuotaLedgerEntry)", QUOTA_DIMENSIONS, defs["QuotaLedgerEntry"]["properties"]["dimension"]["enum"])
    _all_eq("dimensions(QuotaDecision)", QUOTA_DIMENSIONS, defs["QuotaDecision"]["properties"]["dimension"]["enum"])
    _all_eq(
        "dimensions(QuotaErrorEnvelope)",
        QUOTA_DIMENSIONS,
        defs["QuotaErrorEnvelope"]["properties"]["error"]["properties"]["dimension"]["enum"],
    )
    _all_eq("QuotaLedgerEntry.outcome", ("reserved", "rejected"), defs["QuotaLedgerEntry"]["properties"]["outcome"]["enum"])
    _all_eq("QuotaLedgerEntry.code", ("OK", "QUOTA_EXCEEDED"), defs["QuotaLedgerEntry"]["properties"]["code"]["enum"])
    _all_eq("job statuses", JOB_STATUSES, defs["CloudJob"]["properties"]["status"]["enum"])
    _all_eq("auth codes", AUTH_CODES, defs["AuthDecision"]["properties"]["code"]["enum"])
    assert sorted({200, 403}) == sorted(defs["AuthDecision"]["properties"]["http_status"]["enum"])
    _all_eq("quota codes", QUOTA_CODES, defs["QuotaDecision"]["properties"]["code"]["enum"])
    assert sorted(set(QUOTA_HTTP_STATUS.values())) == sorted(defs["QuotaDecision"]["properties"]["http_status"]["enum"])
    _all_eq(
        "quota error codes",
        ("QUOTA_EXCEEDED", "IDEMPOTENCY_CONFLICT"),
        defs["QuotaErrorEnvelope"]["properties"]["error"]["properties"]["code"]["enum"],
    )
    assert sorted({409, 429}) == sorted(defs["QuotaErrorEnvelope"]["properties"]["error"]["properties"]["http_status"]["enum"])
    _all_eq("audit resource types(AuditEvent)", AUDIT_RESOURCE_TYPES, defs["AuditEvent"]["properties"]["resource_type"]["enum"])
    _all_eq("audit decisions(AuditEvent)", AUDIT_DECISIONS, defs["AuditEvent"]["properties"]["decision"]["enum"])
    assert metering_mod.QUOTA_SOFT_WARNING_CODE == defs["QuotaDecision"]["properties"]["warning_code"]["const"]
    assert defs["QuotaDecision"]["properties"]["overage_billing"]["const"] is False
    # 角色矩阵：每个角色权限都在 PERMISSIONS 中，owner 全量，admin 少 tenant:manage/billing:manage
    all_perms = frozenset(Permission(p) for p in PERMISSIONS)
    assert ROLE_PERMISSIONS[Role.OWNER] == all_perms
    assert ROLE_PERMISSIONS[Role.ADMIN] == all_perms - {Permission.TENANT_MANAGE, Permission.BILLING_MANAGE}
    for role, perms in ROLE_PERMISSIONS.items():
        assert role.value in ROLES
        assert {p.value for p in perms} <= set(PERMISSIONS)
    # 状态机转移表：键 = 全部状态；目标 ⊆ 状态集合；终态无出边；非终态至少 1 条出边
    assert set(ALLOWED_JOB_TRANSITIONS) == set(CloudJobStatus)
    for status, targets in ALLOWED_JOB_TRANSITIONS.items():
        assert targets <= set(CloudJobStatus)
        if status in TERMINAL_JOB_STATUSES:
            assert targets == frozenset()
        else:
            assert len(targets) >= 1
    assert TERMINAL_JOB_STATUSES == {s for s, t in ALLOWED_JOB_TRANSITIONS.items() if not t}
    assert {s.value for s in TERMINAL_JOB_STATUSES} == {"succeeded", "failed", "canceled", "timed_out"}
    # AuthDecision.http_status 规则：允许 200，其余 403
    assert {200 if c == AUTH_ALLOWED else 403 for c in AUTH_CODES} == {200, 403}


def test_v1_1_schema_code_enum_conformance():
    v11 = _schema("v1_1")
    defs = v11["$defs"]
    assert CLOUD_CONTRACT_V1_1_VERSION == v11["properties"]["schema_version"]["const"]
    _all_eq("v1.1 kind", CONTRACT_V1_1_KINDS.keys(), v11["properties"]["kind"]["enum"])
    branch_kinds = [b["if"]["properties"]["kind"]["const"] for b in v11["allOf"]]
    _all_eq("v1.1 kind allOf", CONTRACT_V1_1_KINDS.keys(), branch_kinds)
    for kind, def_name in CONTRACT_V1_1_KINDS.items():
        assert def_name in defs, f"v1.1 kind={kind} 缺 $defs.{def_name}"
    _all_eq("ledger entry kinds", LEDGER_ENTRY_KINDS, defs["LedgerEntry"]["properties"]["kind"]["enum"])
    _all_eq("ledger dimensions", QUOTA_DIMENSIONS, defs["LedgerEntry"]["properties"]["dimension"]["enum"])
    _all_eq("dlq source reasons", DLQ_SOURCE_REASONS, defs["DeadLetterEntry"]["properties"]["source_reason"]["enum"])
    _all_eq("dlq statuses", DLQ_STATUSES, defs["DeadLetterEntry"]["properties"]["status"]["enum"])
    _all_eq("cancel from_status", JOB_STATUSES, defs["CancelTransition"]["properties"]["from_status"]["enum"])
    _all_eq("cancel to_status", JOB_STATUSES, defs["CancelTransition"]["properties"]["to_status"]["enum"])
    _all_eq("cancel outcome", CANCEL_OUTCOMES, defs["CancelTransition"]["properties"]["outcome"]["enum"])
    # DlqAuditRecord.action 在代码里是内联字面量（无模块常量）；校验 schema 与运行时约束一致
    assert defs["DlqAuditRecord"]["properties"]["action"]["enum"] == ["enqueued", "requeued", "discarded"]
    for action in defs["DlqAuditRecord"]["properties"]["action"]["enum"]:
        rec = queue_mod.DlqAuditRecord(
            at="2027-01-01T00:00:00Z", action=action, actor="user-1", reason="r", detail="d"
        )
        assert rec.action == action
    # v1.1 不枚举结果码，只以 ErrorCode 模式约束形状；所有 ledger/queue 结果码都匹配该模式
    error_code_re = re.compile(defs["ErrorCode"]["pattern"])
    for code in tuple(LEDGER_CODES) + tuple(QUEUE_RESULT_CODES):
        assert error_code_re.match(code), code


def test_v1_2_schema_code_enum_conformance():
    v12 = _schema("v1_2")
    defs = v12["$defs"]
    assert CLOUD_CONTRACT_V1_2_VERSION == v12["properties"]["schema_version"]["const"]
    _all_eq("v1.2 kind", CONTRACT_V1_2_KINDS.keys(), v12["properties"]["kind"]["enum"])
    branch_kinds = [b["if"]["properties"]["kind"]["const"] for b in v12["allOf"]]
    _all_eq("v1.2 kind allOf", CONTRACT_V1_2_KINDS.keys(), branch_kinds)
    for kind, def_name in CONTRACT_V1_2_KINDS.items():
        assert def_name in defs, f"v1.2 kind={kind} 缺 $defs.{def_name}"

    _all_eq("metric names", METRICS_CATALOG.keys(), defs["MetricSample"]["properties"]["name"]["enum"])
    _all_eq("metric kinds", METRIC_KINDS, defs["MetricSample"]["properties"]["kind"]["enum"])
    _all_eq("metric units", METRIC_UNITS, defs["MetricSample"]["properties"]["unit"]["enum"])
    assert all(k in METRIC_KINDS for k in METRIC_KINDS)
    for name, defn in METRICS_CATALOG.items():
        assert defn.name == name
        assert defn.kind in METRIC_KINDS
        assert defn.unit in METRIC_UNITS
        assert set(defn.allowed_labels) <= METRIC_ALLOWED_LABEL_KEYS, name
        assert not (set(defn.allowed_labels) & FORBIDDEN_LABEL_KEYS), name
        assert defn.kind in defs["MetricSample"]["properties"]["kind"]["enum"]
        assert defn.unit in defs["MetricSample"]["properties"]["unit"]["enum"]
    _all_eq(
        "observability decisions",
        OBSERVABILITY_DECISIONS,
        defs["ObservabilityAuditEvent"]["properties"]["decision"]["enum"],
    )
    assert list(OBSERVABILITY_DECISIONS) == list(AUDIT_DECISIONS)
    _all_eq(
        "observability resource types",
        AUDIT_RESOURCE_TYPES,
        defs["ObservabilityAuditEvent"]["properties"]["resource_type"]["enum"],
    )
    _all_eq("service codes", SERVICE_CODES, defs["ServiceCallResult"]["properties"]["code"]["enum"])
    assert sorted(set(SERVICE_HTTP_STATUS.values())) == sorted(
        defs["ServiceCallResult"]["properties"]["http_status"]["enum"]
    )
    _all_eq("service operations", SERVICE_CALL_OPERATIONS, defs["ServiceCallResult"]["properties"]["operation"]["enum"])
    _all_eq("service job_status", JOB_STATUSES, defs["ServiceCallResult"]["properties"]["job_status"]["enum"])
    _all_eq("service cancel_outcome", CANCEL_OUTCOMES, defs["ServiceCallResult"]["properties"]["cancel_outcome"]["enum"])
    assert TRACE_VERSION == defs["TraceContext"]["properties"]["version"]["const"]
    assert obs_mod.TRACEPARENT_PATTERN == defs["Traceparent"]["pattern"]
    assert obs_mod.TRACE_ID_PATTERN == defs["HexTraceId"]["pattern"]
    assert obs_mod.SPAN_ID_PATTERN == defs["HexSpanId"]["pattern"]
    assert obs_mod.TRACE_FLAGS_PATTERN == defs["TraceFlags"]["pattern"]
    assert obs_mod.LABEL_VALUE_PATTERN == defs["MetricSample"]["properties"]["labels"]["additionalProperties"]["pattern"]
    assert models_mod.AUDIT_ACTION_PATTERN == defs["ObservabilityAuditEvent"]["properties"]["action"]["pattern"]
    assert models_mod.CODE_PATTERN == defs["ErrorCode"]["pattern"]
    assert obs_mod.DETAIL_VALUE_MAX_LENGTH == defs["ObservabilityAuditEvent"]["properties"]["details"]["additionalProperties"]["maxLength"]


def test_http_status_maps_total_and_consistent():
    # 账本 / 队列 / 配额 / 服务 HTTP 映射：键与码集合完全一致，OK→200、拒绝→4xx
    assert set(LEDGER_HTTP_STATUS) == set(LEDGER_CODES)
    assert set(QUEUE_RESULT_HTTP) == set(QUEUE_RESULT_CODES)
    assert set(QUOTA_HTTP_STATUS) == set(QUOTA_CODES)
    assert set(SERVICE_HTTP_STATUS) == set(SERVICE_CODES)
    success_200 = {
        "OK", "IDEMPOTENCY_REPLAY", "ALREADY_RELEASED", "LEASED", "STARTED", "COMPLETED",
        "RETRY_SCHEDULED", "DEAD_LETTERED", "TIMED_OUT", "CANCELED", "DLQ_REQUEUED", "DLQ_DISCARDED",
    }
    success_other = {"SUBMITTED": 201, "SUBMITTED_AFTER_EXPIRY": 201, "CANCEL_REQUESTED": 202}
    for mapping in (LEDGER_HTTP_STATUS, QUEUE_RESULT_HTTP, QUOTA_HTTP_STATUS, SERVICE_HTTP_STATUS):
        for code, status in mapping.items():
            assert isinstance(status, int) and not isinstance(status, bool), code
            if code in success_200:
                assert status == 200, (code, status)
            elif code in success_other:
                assert status == success_other[code], (code, status)
            else:
                assert 400 <= status < 500, (code, status)
    assert LEDGER_HTTP_STATUS["OK"] == 200
    assert LEDGER_HTTP_STATUS["QUOTA_EXCEEDED"] == 429
    assert LEDGER_HTTP_STATUS["ENTRY_NOT_FOUND"] == 404
    assert LEDGER_HTTP_STATUS["ALREADY_RELEASED"] == 200
    assert QUOTA_HTTP_STATUS["IDEMPOTENCY_REPLAY"] == 200
    assert QUOTA_HTTP_STATUS["IDEMPOTENCY_CONFLICT"] == 409
    assert QUOTA_HTTP_STATUS["QUOTA_EXCEEDED"] == 429
    assert SERVICE_HTTP_STATUS["CROSS_TENANT_DENIED"] == 403
    assert SERVICE_HTTP_STATUS["PERMISSION_DENIED"] == 403
    assert SERVICE_HTTP_STATUS["REASON_REQUIRED"] == 400
    assert SERVICE_HTTP_STATUS["INVALID_ARGUMENT"] == 400
    assert SERVICE_HTTP_STATUS["NOT_FOUND"] == 404
    assert SERVICE_HTTP_STATUS["STATE_CONFLICT"] == 409
    assert SERVICE_HTTP_STATUS["ALREADY_REVERSED"] == 409
    assert SERVICE_HTTP_STATUS["LEDGER_REJECTED"] == 409
    assert SERVICE_HTTP_STATUS["IDEMPOTENCY_CONFLICT"] == 409
    assert SERVICE_HTTP_STATUS["QUOTA_EXCEEDED"] == 429
    assert QUEUE_RESULT_HTTP["SUBMITTED"] == 201
    assert QUEUE_RESULT_HTTP["CANCEL_REQUESTED"] == 202
    # 所有结果码 / 异常码都匹配 Schema ErrorCode 模式
    code_re = re.compile(models_mod.CODE_PATTERN)
    all_groups = [
        AUTH_CODES,
        QUOTA_CODES,
        LEDGER_CODES,
        QUEUE_RESULT_CODES,
        SERVICE_CODES,
        OBS_ERROR_CODES,
        TRACE_ERROR_CODES,
        DLQ_SOURCE_REASONS,
        (SERVICE_REASON_REQUIRED, SERVICE_REASON_TRACE_TENANT_MISMATCH,
         SERVICE_REASON_TENANT_NOT_REGISTERED, SERVICE_REASON_MISSING_RESERVATION),
        tuple(sorted(DEFAULT_NON_RETRYABLE_ERROR_CODES)),
    ]
    for group in all_groups:
        for code in group:
            assert code_re.match(code), code


def _inline_error_codes_by_module() -> dict[str, list[str]]:
    """AST 提取各模块抛出的 InvariantViolation / CloudContractError 机器码（第一参字符串或 code=）。"""
    out: dict[str, list[str]] = {}
    for path in sorted(CLOUD_PKG.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        codes: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                if name in ("InvariantViolation", "CloudContractError", "CrossTenantAccessError", "InvalidJobTransition"):
                    if node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
                        codes.add(node.args[0].value)
                for kw in node.keywords:
                    if kw.arg == "code" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                        codes.add(kw.value.value)
        out[path.name] = sorted(codes)
    return out


def test_error_catalog_code_schema_freeze_doc_triple_consistency():
    doc = FREEZE_DOC.read_text(encoding="utf-8")
    # 文档不含本机绝对路径
    assert "/workspace" not in doc and ".scratch" not in doc
    # 必需的冻结章节与状态字样
    for needle in (
        "兼容矩阵",
        "错误码目录",
        "破坏性变更禁止条款",
        "未执行 / 待用户批准",
        "三方一致",
        "SHA-256",
        V1_SHA256,
        V11_SHA256,
        V12_SHA256,
        "cloud_contract.v1.schema.json",
        "cloud_contract.v1_1.schema.json",
        "cloud_contract.v1_2.schema.json",
    ):
        assert needle in doc, f"冻结文档缺少：{needle}"
    # 目录完整性：所有协议码 / 原因码 / 内部不变量码都以反引号出现在冻结文档中
    groups = {
        "AUTH_CODES": AUTH_CODES,
        "QUOTA_CODES": QUOTA_CODES,
        "LEDGER_CODES": LEDGER_CODES,
        "QUEUE_RESULT_CODES": QUEUE_RESULT_CODES,
        "SERVICE_CODES": SERVICE_CODES,
        "OBS_ERROR_CODES": OBS_ERROR_CODES,
        "TRACE_ERROR_CODES": TRACE_ERROR_CODES,
        "DLQ_SOURCE_REASONS": DLQ_SOURCE_REASONS,
        "SERVICE_REASON": (
            SERVICE_REASON_REQUIRED,
            SERVICE_REASON_TRACE_TENANT_MISMATCH,
            SERVICE_REASON_TENANT_NOT_REGISTERED,
            SERVICE_REASON_MISSING_RESERVATION,
        ),
        "DEFAULT_NON_RETRYABLE": tuple(sorted(DEFAULT_NON_RETRYABLE_ERROR_CODES)),
    }
    for group_name, codes in groups.items():
        for code in codes:
            assert f"`{code}`" in doc, f"{group_name} 的 {code} 未进入冻结文档错误码目录"
    inline = _inline_error_codes_by_module()
    for module_name, codes in inline.items():
        for code in codes:
            assert f"`{code}`" in doc, f"{module_name} 内部码 {code} 未进入冻结文档错误码目录"
    # 目录里每个内部码都是合法 ErrorCode 形状
    code_re = re.compile(models_mod.CODE_PATTERN)
    for module_name, codes in inline.items():
        for code in codes:
            assert code_re.match(code), (module_name, code)


# =========================================================================== #
# 2) Schema fuzz 不崩：确定性 seed、零外部 fuzz 依赖
# =========================================================================== #
_UNICODE_POOL = (
    "a", "Z", "0", "9", "中", "文", "😀", "\u0301", "\u202e", "\x00", "\x1f", "\x7f",
    "\x0b", "/", "..", "-", "_", "\\", '"', "'", "{", "}", "[", "]", ":", "\n", "\t",
)


def _rand_weird_string(rng: random.Random) -> str:
    k = rng.choice([0, 1, 3, 14, 31, 63, 64, 65, 128, 129, 300, 1500, 5000])
    return "".join(rng.choice(_UNICODE_POOL) for _ in range(k))


def _deep_nested(depth: int, rng: random.Random) -> object:
    node: object = rng.choice(["leaf", 0, None, True, 1.5])
    for level in range(depth):
        if level % 2 == 0:
            node = {"lvl": node}
        else:
            node = [node]
    return node


def _random_json_value(rng: random.Random, depth: int = 0) -> object:
    r = rng.random()
    if r < 0.12:
        return rng.choice([float("nan"), float("inf"), float("-inf")])
    if r < 0.22:
        return rng.choice([0, 1, -1, 10**30, -(10**30), 1.5, -0.0, True, False])
    if r < 0.30:
        return None
    if r < 0.44:
        return _rand_weird_string(rng)
    if r < 0.55 and depth < 5:
        return [_random_json_value(rng, depth + 1) for _ in range(rng.randint(0, 4))]
    if r < 0.66 and depth < 5:
        return {f"k{i}": _random_json_value(rng, depth + 1) for i in range(rng.randint(0, 4))}
    if r < 0.75:
        return _deep_nested(rng.choice([8, 32, 64]), rng)
    return rng.choice(["", "x", "valid-id", "tenant-a", "model_tokens", "OK", "queued"])


def test_schema_fuzz_malformed_inputs_never_crash_and_rejected():
    v1 = load_cloud_contract_schema()
    v11 = load_cloud_contract_v1_1_schema()
    v12 = load_cloud_contract_v1_2_schema()
    validators = [
        ("v1", validate_cloud_document, v1, list(CONTRACT_KINDS)),
        ("v1.1", validate_cloud_v1_1_document, v11, list(CONTRACT_V1_1_KINDS)),
        ("v1.2", validate_cloud_v1_2_document, v12, list(CONTRACT_V1_2_KINDS)),
    ]
    per_validator = 180  # 3 × 180 = 540 组畸形输入

    def _run(seed: int) -> tuple[list[int], list[tuple[str, str, str]]]:
        rng = random.Random(seed)
        counts: list[int] = []
        samples: list[tuple[str, str, str]] = []
        for version, validator, schema, kinds in validators:
            for i in range(per_validator):
                kind = kinds[i % len(kinds)]
                def_name = {
                    "v1": CONTRACT_KINDS,
                    "v1.1": CONTRACT_V1_1_KINDS,
                    "v1.2": CONTRACT_V1_2_KINDS,
                }[version][kind]
                required = schema["$defs"][def_name].get("required", [])
                mode = i % 6
                if mode == 0:
                    payload: dict = {}  # 缺全部必填字段
                elif mode == 1:
                    payload = {"__fuzz_unknown__": _random_json_value(rng)}  # 未知字段
                elif mode == 2:
                    payload = {f"__fuzz_unknown_{i}__": _rand_weird_string(rng), "fake": 1}
                elif mode == 3 and required:
                    payload = {required[rng.randrange(len(required))]: _random_json_value(rng), "__fuzz_unknown__": 1}
                elif mode == 4 and required:
                    # 超长串 / 控制字符 / NaN / Inf 直接塞进真实必填字段路径
                    poison = rng.choice([
                        _rand_weird_string(rng),
                        float("nan"),
                        float("inf"),
                        float("-inf"),
                        _deep_nested(rng.choice([16, 48, 96]), rng),
                        {"nested": [1, 2, 3]},
                    ])
                    payload = {required[rng.randrange(len(required))]: poison, "__fuzz_unknown__": None}
                else:
                    # 极端深嵌套放在未知字段里（不触发递归校验，只走 additionalProperties 拒绝）
                    payload = {"__fuzz_unknown__": _deep_nested(rng.choice([256, 1200]), rng)}
                assert isinstance(payload, dict)
                errors = validator(kind, payload)
                assert isinstance(errors, list)
                assert errors, f"{version}/{kind} 畸形样本未被拒绝：{payload!r}"
                counts.append(len(errors))
                if i < 6:
                    samples.append((version, kind, " | ".join(errors[:2])))
        return counts, samples

    counts_a, samples_a = _run(20270101)
    counts_b, samples_b = _run(20270101)
    assert len(counts_a) == len(validators) * per_validator == 540
    assert counts_a == counts_b and samples_a == samples_b  # 同 seed 完全可复现
    assert all(n >= 1 for n in counts_a)

    # 未知 kind 结构化拒绝（CloudContractError / UNKNOWN_CONTRACT_KIND），不是崩溃
    for validator in (validate_cloud_document, validate_cloud_v1_1_document, validate_cloud_v1_2_document):
        with pytest.raises(CloudContractError) as ei:
            validator("definitely_not_a_kind", {})
        assert ei.value.code == "UNKNOWN_CONTRACT_KIND"


# =========================================================================== #
# 3) 密钥拒收 fuzz 不回显
# =========================================================================== #
_LOWER = string.ascii_lowercase
_UPPER = string.ascii_uppercase
_DIGITS = string.digits
_TOKEN_ALPHABET = _LOWER + _DIGITS


def _secret_templates(rng: random.Random) -> list[tuple[str, str, str]]:
    """返回 (类别, 伪造密钥原文, 哨兵核心子串)——11 类伪造密钥变体。"""
    tok = "".join(rng.choices(_TOKEN_ALPHABET, k=14))  # 唯一哨兵核心（≥12 字符）
    tok_u = "".join(rng.choices(_UPPER + _DIGITS, k=16))
    out = [
        ("openai_style_key", f"sk-{tok}Aa0_{rng.choice(['', 'xx', '-tail'])}", tok),
        ("google_api_key", f"AIza{tok}{''.join(rng.choices(_LOWER + _UPPER + _DIGITS, k=8))}", tok),
        ("github_token", f"{rng.choice(['ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_', 'github_pat_'])}{tok}Q9", tok),
        ("aws_access_key", f"AKIA{tok_u}", tok_u[:14]),
        ("slack_token", f"xox{rng.choice(['a', 'b', 'p', 'r', 's'])}-{tok}-{rng.choice(['abc', 'XYZ9'])}", tok),
        ("bearer_header", f"{rng.choice(['Bearer', 'bearer', 'BEARER'])} {tok}=={rng.choice(['', 'Q'])}", tok),
        ("jwt", f"eyJ{tok}Q.eyJ{tok}B.sig{tok}C", tok),
        ("ais_api_key", f"ais_{tok}{rng.choice(['x', '0', 'q'])}", tok),
        ("private_key_block", f"-----BEGIN {rng.choice(['RSA ', 'EC ', 'OPENSSH ', ''])}PRIVATE KEY-----{tok}-----END PRIVATE KEY-----", tok),
        ("key_value_secret", f"{rng.choice(['api_key', 'api-key', 'password', 'passwd', 'secret', 'token', 'authorization'])}{rng.choice([':', '=', ' = ', ': '])}{tok}", tok),
        ("secret_field_name", "v-" + tok, tok),
    ]
    return out


def _wrap_secret(rng: random.Random, raw: str) -> str:
    style = rng.randrange(6)
    if style == 0:
        return raw
    if style == 1:
        return rng.choice(["note: ", "err=", "x ", "["]) + raw + rng.choice([" end", ";", ".", "]", ""])
    if style == 2:
        return json.dumps({"leak": raw}, ensure_ascii=False)
    if style == 3:
        return "https://example.invalid/cb?x=1&d=" + quote(raw, safe=":=") + "&z=1"
    if style == 4:
        return '{"k":"' + raw + '","note":"\\u4e2d\\u6587\\u0000"}'
    return raw.upper() if raw.startswith(("Bearer", "bearer", "BEARER")) else ("pre " + raw + " post")


def test_secret_rejection_fuzz_no_echo_in_message_or_stored_records():
    rng = random.Random(20270101)
    clock = "2027-01-01T12:00:00Z"
    sink = AuditSink(clock=lambda: clock)
    trace = TraceContext.new(tenant_id=TENANT_A, token_hex=_SeqHex())
    base_kwargs = dict(
        actor_id="user-1",
        action="job:submit",
        decision="allow",
        reason_code="OK",
        resource_type="job",
        resource_id="job-1",
    )
    accepted_codes = {"PLAINTEXT_SECRET_REJECTED", "INVALID_DETAILS", "SECRET_FIELD_REJECTED"}
    attempts = 0
    categories_seen: set[str] = set()

    for round_index in range(6):
        for category, raw, sentinel in _secret_templates(rng):
            categories_seen.add(category)
            if category == "secret_field_name":
                field_name = sorted(SECRET_FIELD_NAMES)[rng.randrange(len(SECRET_FIELD_NAMES))]
                attempts += 1
                with pytest.raises(models_mod.InvariantViolation) as ei:
                    sink.append(trace, details={field_name: raw}, **base_kwargs)
                assert ei.value.code == "SECRET_FIELD_REJECTED"
                assert sentinel not in str(ei.value)
                assert sentinel not in repr(ei.value)
                assert sink.count() == 0
                continue
            # 包装变体：前后缀 / JSON / URL / Unicode 转义
            text = _wrap_secret(rng, raw)
            if detect_plaintext_secret(text) is None:
                # 极小概率包装把边界吃掉（如首字符被字母粘连）：退回原文，保证是真阳性样本
                text = raw
            assert detect_plaintext_secret(text) is not None, (category, text)
            assert len(text) <= 256 or category == "private_key_block"
            # 变体 A：扁平 details 值
            placements = [
                {f"note": text},
                {f"nested": {f"leak": text}},
                {f"items": [text, "ok"]},
                {f"outer": [[{"deep": text}]]},
            ]
            for idx, details in enumerate(placements):
                attempts += 1
                with pytest.raises(models_mod.InvariantViolation) as ei:
                    sink.append(trace, details=details, **base_kwargs)
                assert ei.value.code in accepted_codes, (category, ei.value.code)
                assert sentinel not in str(ei.value), (category, "异常信息回显明文")
                assert sentinel not in repr(ei.value)
                assert sink.count() == 0
            # 变体 B：键位置（包含合法小写键形状的 ais_xxx，也包含非法键字符）
            key_text = text if round_index % 2 else raw
            attempts += 1
            with pytest.raises(models_mod.InvariantViolation) as ei:
                sink.append(trace, details={key_text: "v"}, **base_kwargs)
            assert ei.value.code in accepted_codes, (category, ei.value.code)
            assert sentinel not in str(ei.value), (category, "键位置异常信息回显明文")
            assert sentinel not in repr(ei.value)
            assert sink.count() == 0

    assert attempts >= 200
    assert {"openai_style_key", "google_api_key", "github_token", "aws_access_key", "slack_token",
            "bearer_header", "jwt", "ais_api_key", "private_key_block", "key_value_secret",
            "secret_field_name"} <= categories_seen
    assert sink.count() == 0 and sink.entries() == ()
    assert sink.verify_invariants() == ()

    # 额外定点：合法小写键形状的 ais_ 密钥藏在 details 键里 → 必须被明文密钥扫描拒收（本棒加固点）
    with pytest.raises(models_mod.InvariantViolation) as ei:
        sink.append(trace, details={"ais_abcdefghijkl": "v"}, **base_kwargs)
    assert ei.value.code == "PLAINTEXT_SECRET_REJECTED"
    assert "ais_abcdefghijkl" not in str(ei.value)
    assert sink.count() == 0


# =========================================================================== #
# 4) 跨租户隔离属性测试
# =========================================================================== #
def _make_property_service():
    clock = _EpochClock(1_800_000_000.0)
    svc = CloudServiceContract(clock=clock)
    for tid in TENANTS:
        svc.register_tenant(tid, plan=_plan(), policy=_policy())
    return svc, clock


def _seed_tenant(svc: CloudServiceContract, tid: str) -> tuple[str, str]:
    owner = Principal(principal_id=f"seed-owner-{tid}", tenant_id=tid, role=Role.OWNER)
    queued = svc.submit_job(
        owner, tenant_id=tid, project_id="proj-1", dimension=DIM, amount=20.0,
        idempotency_key=f"seed-q-{tid}",
    )
    assert queued.ok and queued.job_id
    settled = svc.submit_job(
        owner, tenant_id=tid, project_id="proj-1", dimension=DIM, amount=30.0,
        idempotency_key=f"seed-s-{tid}",
    )
    assert settled.ok and settled.job_id
    assert svc.lease_job(tid, settled.job_id, "worker-1").ok
    assert svc.start_job(tid, settled.job_id, "worker-1").ok
    done = svc.complete_job(tid, settled.job_id, "worker-1", actual=25.0)
    assert done.ok and done.settle_entry_id
    return queued.job_id, done.settle_entry_id


def _tenant_state(svc: CloudServiceContract, tid: str) -> dict:
    led = svc.ledger(tid)
    q = svc.queue(tid)
    obs = svc.observability
    return {
        "entries": tuple(e.entry_id for e in led.entries()),
        "used": tuple(led.used(d) for d in QUOTA_DIMENSIONS),
        "jobs": tuple((j.job_id, j.status) for j in q.jobs()),
        "audit": tuple(e.event_id for e in obs.events(tenant_id=tid)),
        "deny_audit_count": len(obs.events(tenant_id=tid, decision="deny")),
    }


def test_cross_tenant_isolation_property_matrix_zero_side_effects():
    svc, _ = _make_property_service()
    targets = {tid: _seed_tenant(svc, tid) for tid in TENANTS}
    roles = (Role.OWNER, Role.ADMIN, Role.EDITOR, Role.VIEWER, Role.SERVICE_AGENT)
    all_perms = [Permission(p) for p in PERMISSIONS]
    actions = ("submit_job", "cancel_job", "reverse_settlement")
    trace_seq = _SeqHex()

    combos = 0
    for attacker in TENANTS:
        for target in TENANTS:
            if attacker == target:
                continue
            queued_job, settle_entry_id = targets[target]
            for role in roles:
                actor = _principal(role, attacker)
                for action in actions:
                    combos += 1
                    before_target = _tenant_state(svc, target)
                    before_attacker = _tenant_state(svc, attacker)
                    # 变体 1：普通调用（无外部 trace）
                    if action == "submit_job":
                        probe = svc.submit_job(
                            actor, tenant_id=target, project_id="proj-1", dimension=DIM, amount=10.0,
                            idempotency_key=f"x-{attacker}-{target}-{role.value}-submit",
                        )
                    elif action == "cancel_job":
                        probe = svc.cancel_job(actor, tenant_id=target, job_id=queued_job)
                    else:
                        probe = svc.reverse_settlement(
                            actor, tenant_id=target, settle_entry_id=settle_entry_id,
                            idempotency_key=f"x-{attacker}-{target}-{role.value}-rev",
                            reason="cross-tenant-probe",
                        )
                    assert probe.ok is False
                    assert probe.code == "CROSS_TENANT_DENIED"
                    assert probe.http_status == 403
                    assert probe.reason_code == "CROSS_TENANT_DENIED"
                    assert _tenant_state(svc, target) == before_target, (attacker, target, role, action, "目标租户被污染")
                    # 攻击者租户：零账本流水、零用量变化、零入队/状态变化；仅多 1 条拒绝审计
                    after_attacker = _tenant_state(svc, attacker)
                    assert after_attacker["entries"] == before_attacker["entries"]
                    assert after_attacker["used"] == before_attacker["used"]
                    assert after_attacker["jobs"] == before_attacker["jobs"]
                    assert len(after_attacker["audit"]) == len(before_attacker["audit"]) + 1
                    deny_ev = svc.observability.audit_sink.get(after_attacker["audit"][-1])
                    assert deny_ev is not None and deny_ev.tenant_id == attacker
                    assert deny_ev.decision == "deny" and deny_ev.reason_code == "CROSS_TENANT_DENIED"
                    assert deny_ev.trace_id == probe.trace_id

                    # 变体 2：拿绑定目标租户的 trace 调目标租户（跨租户 trace 污染）
                    foreign_trace = svc.observability.start_trace(tenant_id=target)
                    before_target2 = _tenant_state(svc, target)
                    before_att2 = _tenant_state(svc, attacker)
                    if action == "submit_job":
                        probe2 = svc.submit_job(
                            actor, tenant_id=target, project_id="proj-1", dimension=DIM, amount=10.0,
                            idempotency_key=f"xt-{attacker}-{target}-{role.value}-submit",
                            trace=foreign_trace,
                        )
                    elif action == "cancel_job":
                        probe2 = svc.cancel_job(actor, tenant_id=target, job_id=queued_job, trace=foreign_trace)
                    else:
                        probe2 = svc.reverse_settlement(
                            actor, tenant_id=target, settle_entry_id=settle_entry_id,
                            idempotency_key=f"xt-{attacker}-{target}-{role.value}-rev",
                            reason="cross-tenant-trace-probe", trace=foreign_trace,
                        )
                    assert probe2.ok is False and probe2.code == "CROSS_TENANT_DENIED"
                    assert probe2.http_status == 403
                    assert probe2.reason_code == SERVICE_REASON_TRACE_TENANT_MISMATCH
                    assert probe2.trace_id != foreign_trace.trace_id
                    assert svc.observability.events(trace_id=foreign_trace.trace_id) == ()
                    assert _tenant_state(svc, target) == before_target2
                    after_att2 = _tenant_state(svc, attacker)
                    assert after_att2["entries"] == before_att2["entries"]
                    assert after_att2["used"] == before_att2["used"]
                    assert after_att2["jobs"] == before_att2["jobs"]
                    assert len(after_att2["audit"]) == len(before_att2["audit"]) + 1

    assert combos == 3 * 2 * 5 * 3 == 90

    # 直接 authorize() 全矩阵：跨租户 × 5 角色 × 17 权限 = 510 组，100% CROSS_TENANT_DENIED
    auth_checks = 0
    for attacker in TENANTS:
        for target in TENANTS:
            if attacker == target:
                continue
            for role in roles:
                actor = _principal(role, attacker)
                for perm in all_perms:
                    d = authorize(actor, perm, target)
                    auth_checks += 1
                    assert d.allowed is False
                    assert d.code == "CROSS_TENANT_DENIED"
                    assert d.http_status == 403
    assert auth_checks == 3 * 2 * 5 * len(all_perms)

    # 跨租户 trace_id 续接 100% 拒绝（assert_trace_continuation / assert_tenant / child 不可能跨租户）
    trace_checks = 0
    for attacker in TENANTS:
        for target in TENANTS:
            if attacker == target:
                continue
            parent = TraceContext.new(tenant_id=attacker, token_hex=trace_seq)
            child = parent.child(token_hex=trace_seq)
            assert_trace_continuation(parent, child)  # 同租户合法续接
            assert child.tenant_id == attacker
            foreign = TraceContext(
                trace_id=parent.trace_id,
                span_id=child.span_id,
                tenant_id=target,
                request_id=parent.request_id,
                parent_span_id=parent.span_id,
                flags=parent.flags,
            )
            with pytest.raises(CrossTenantAccessError) as ei:
                assert_trace_continuation(parent, foreign)
            assert ei.value.code == "CROSS_TENANT_DENIED"
            with pytest.raises(CrossTenantAccessError) as ei2:
                parent.assert_tenant(target)
            assert ei2.value.code == "CROSS_TENANT_DENIED"
            trace_checks += 1
    assert trace_checks == 6

    assert svc.verify_invariants() == ()
    assert svc.observability.verify_invariants() == ()
    for tid in TENANTS:
        assert svc.ledger(tid).verify_invariants() == ()
        assert all(e.tenant_id == tid for e in svc.observability.events(tenant_id=tid))
    assert svc.queue(TENANT_A).get_job(targets[TENANT_A][0]).status == "queued"


# =========================================================================== #
# 5) 哈希链篡改必检出属性测试
# =========================================================================== #
def _build_legitimate_ledger() -> QuotaLedger:
    ledger = QuotaLedger(TENANT_A, _plan(), clock=lambda: "2027-01-01T00:00:00Z")
    r1 = ledger.reserve(DIM, 100.0, "k-res-1")
    assert r1.ok and r1.entry is not None
    r2 = ledger.reserve(DIM, 50.0, "k-res-2")
    assert r2.ok and r2.entry is not None
    s1 = ledger.settle(r1.entry.entry_id, 80.0, "k-set-1")
    assert s1.ok and s1.entry is not None
    rel = ledger.release(r2.entry.entry_id, "k-rel-1")
    assert rel.ok and rel.entry is not None
    r3 = ledger.reserve(DIM, 200.0, "k-res-3")
    assert r3.ok and r3.entry is not None
    rev = ledger.reverse(s1.entry.entry_id, "k-rev-1", reason="audit reversal")
    assert rev.ok and rev.entry is not None
    kinds = [e.kind for e in ledger.entries()]
    assert kinds == ["reserve", "reserve", "settle", "release", "reserve", "reverse"]
    assert ledger.verify_invariants() == ()
    return ledger


def _ledger_tampered_value(entry: LedgerEntry, field_name: str):
    orig = getattr(entry, field_name)
    if field_name in ("amount", "balance_delta"):
        return orig + 1.0
    if field_name == "kind":
        return next(k for k in LEDGER_ENTRY_KINDS if k != orig)
    if field_name == "dimension":
        return next(d for d in QUOTA_DIMENSIONS if d != orig)
    if field_name == "sequence":
        return orig + 1
    if field_name == "timestamp":
        return "2027-01-02T00:00:00Z" if orig != "2027-01-02T00:00:00Z" else "2027-01-03T00:00:00Z"
    if field_name == "idempotency_key":
        return "tampered-key"
    if field_name == "reason":
        return (orig + "-tampered") if orig else "tampered"
    if field_name == "entry_id":
        return "tampered-entry"
    if field_name == "tenant_id":
        return "tenant-z"
    if field_name == "prev_entry_id":
        return None if orig is not None else "tampered-prev"
    if field_name == "related_entry_id":
        return None if orig is not None else "tampered-related"
    if field_name == "entry_hash":
        return "0" * 64 if orig != "0" * 64 else "1" * 64
    raise AssertionError(field_name)


def test_ledger_hash_chain_tamper_always_detected():
    ledger = _build_legitimate_ledger()
    orig_entries = list(ledger._entries)  # noqa: SLF001 - 故意篡改内部状态
    orig_by_id = dict(ledger._by_id)  # noqa: SLF001
    orig_by_key = dict(ledger._by_key)  # noqa: SLF001
    orig_used = dict(ledger._used)  # noqa: SLF001
    orig_last = ledger._last_entry_id  # noqa: SLF001
    orig_seq = ledger._sequence  # noqa: SLF001
    n = len(orig_entries)
    assert n == 6

    def _restore_all() -> None:
        ledger._entries[:] = list(orig_entries)  # noqa: SLF001
        ledger._by_id.clear()  # noqa: SLF001
        ledger._by_id.update(orig_by_id)  # noqa: SLF001
        ledger._by_key.clear()  # noqa: SLF001
        ledger._by_key.update(orig_by_key)  # noqa: SLF001
        ledger._used.clear()  # noqa: SLF001
        ledger._used.update(orig_used)  # noqa: SLF001
        ledger._last_entry_id = orig_last  # noqa: SLF001
        ledger._sequence = orig_seq  # noqa: SLF001

    tamper_fields = [f.name for f in dataclass_fields(LedgerEntry) if f.name != "entry_hash"] + ["entry_hash"]
    expected_fields = {
        "entry_id", "tenant_id", "kind", "dimension", "amount", "balance_delta", "timestamp",
        "idempotency_key", "sequence", "reason", "entry_hash", "related_entry_id", "prev_entry_id",
    }
    assert set(tamper_fields) == expected_fields

    # 穷举：任意一条记录（首 / 中 / 尾及全部中间）× 任意字段
    exhaustive = 0
    for idx in range(n):
        entry = orig_entries[idx]
        for field_name in tamper_fields:
            original_value = getattr(entry, field_name)
            object.__setattr__(entry, field_name, _ledger_tampered_value(entry, field_name))
            try:
                violations = ledger.verify_invariants()
                assert violations, f"篡改未被检出：entry[{idx}].{field_name}"
                exhaustive += 1
            finally:
                object.__setattr__(entry, field_name, original_value)
                assert ledger.verify_invariants() == ()

    # 删除：从流水列表移除任意一条（含首 / 尾）
    deletions = 0
    for idx in range(n):
        del ledger._entries[idx]  # noqa: SLF001
        try:
            assert ledger.verify_invariants(), f"删除 entry[{idx}] 未被检出"
            deletions += 1
        finally:
            _restore_all()
    # 删除：同时从 _entries 与 _by_id 移除任意一条（尾条 reverse 有非零 delta → 余额重放不平）
    deletions_index = 0
    for idx in range(n):
        removed = ledger._entries.pop(idx)  # noqa: SLF001
        del ledger._by_id[removed.entry_id]  # noqa: SLF001
        try:
            assert ledger.verify_invariants(), f"删除 entry[{idx}]（含索引）未被检出"
            deletions_index += 1
        finally:
            _restore_all()

    # 重排：相邻交换（含首 / 尾）与整体反转
    reorders = 0
    for i in range(n - 1):
        ledger._entries[i], ledger._entries[i + 1] = ledger._entries[i + 1], ledger._entries[i]  # noqa: SLF001
        try:
            assert ledger.verify_invariants(), f"重排 swap({i},{i + 1}) 未被检出"
            reorders += 1
        finally:
            _restore_all()
    ledger._entries.reverse()  # noqa: SLF001
    try:
        assert ledger.verify_invariants(), "整体反转未被检出"
        reorders += 1
    finally:
        _restore_all()

    # 随机篡改：确定性 seed，位点 × 字段随机组合
    rng = random.Random(20270101)
    random_cases = 0
    for _ in range(180):
        idx = rng.randrange(n)
        field_name = rng.choice(tamper_fields)
        entry = orig_entries[idx]
        original_value = getattr(entry, field_name)
        object.__setattr__(entry, field_name, _ledger_tampered_value(entry, field_name))
        try:
            assert ledger.verify_invariants(), f"随机篡改未被检出：entry[{idx}].{field_name}"
            random_cases += 1
        finally:
            object.__setattr__(entry, field_name, original_value)
    for _ in range(40):
        idx = rng.randrange(n)
        del ledger._entries[idx]  # noqa: SLF001
        try:
            assert ledger.verify_invariants(), f"随机删除 entry[{idx}] 未被检出"
        finally:
            _restore_all()

    _restore_all()
    assert ledger.verify_invariants() == ()
    assert exhaustive == n * len(tamper_fields) == 78
    assert deletions == n and deletions_index == n
    assert reorders == n
    assert random_cases == 180


def _build_legitimate_audit_sink() -> tuple[AuditSink, TraceContext, list[ObservabilityAuditEvent]]:
    sink = AuditSink(clock=lambda: "2027-01-01T12:00:00Z")
    trace = TraceContext.new(tenant_id=TENANT_A, token_hex=_SeqHex())
    specs = [
        dict(actor_id="user-1", action="job:submit", decision="allow", reason_code="OK",
             resource_type="job", resource_id="job-1", details={"amount": "100"}),
        dict(actor_id="user-1", action="quota:reserve", decision="allow", reason_code="OK",
             resource_type="quota", resource_id="entry-1", details={"dimension": "model_tokens"}),
        dict(actor_id="user-1", action="job:complete", decision="deny", reason_code="CANCEL_CONFLICT",
             resource_type="job", resource_id="job-2", details={"outcome": "conflict"}),
        dict(actor_id="user-1", action="quota:settle", decision="allow", reason_code="OK",
             resource_type="quota", resource_id="entry-2", details={"amount": "80"}),
        dict(actor_id="user-1", action="job:cancel", decision="allow", reason_code="OK",
             resource_type="job", resource_id="job-1", details={}),
        dict(actor_id="user-1", action="job:cancel_confirm", decision="allow", reason_code="OK",
             resource_type="job", resource_id="job-3", details={"relative_entry_id": "entry-3"}),
    ]
    events = [sink.append(trace, **kw) for kw in specs]
    assert sink.verify_invariants() == ()
    assert len(events) == 6
    return sink, trace, events


def _audit_tampered_value(event: ObservabilityAuditEvent, field_name: str):
    orig = getattr(event, field_name)
    if field_name == "event_id":
        return "evt-tampered"
    if field_name == "sequence":
        return orig + 1
    if field_name == "tenant_id":
        return TENANT_B
    if field_name == "trace_id":
        return "1" * 32 if orig != "1" * 32 else "2" * 32
    if field_name == "span_id":
        return "1" * 16 if orig != "1" * 16 else "2" * 16
    if field_name == "actor_id":
        return "user-tampered"
    if field_name == "action":
        return "job:fail" if orig != "job:fail" else "job:lease"
    if field_name == "decision":
        return "deny" if orig == "allow" else "allow"
    if field_name == "reason_code":
        return "TAMPERED_CODE"
    if field_name == "occurred_at":
        return "2027-01-02T00:00:00Z"
    if field_name == "request_id":
        return "req-tampered"
    if field_name == "resource_type":
        return "billing" if orig != "billing" else "tenant"
    if field_name == "resource_id":
        return "res-tampered"
    if field_name == "details":
        return (("tampered_key", "x"),) if orig != (("tampered_key", "x"),) else ()
    if field_name == "prev_event_id":
        return None if orig is not None else "evt-prev-tamper"
    if field_name == "entry_hash":
        return "0" * 64 if orig != "0" * 64 else "1" * 64
    raise AssertionError(field_name)


def test_audit_sink_hash_chain_tamper_always_detected():
    sink, _trace, orig_events = _build_legitimate_audit_sink()
    orig_by_id = dict(sink._by_id)  # noqa: SLF001
    n = len(orig_events)
    assert n == 6

    def _restore() -> None:
        sink._events[:] = list(orig_events)  # noqa: SLF001
        sink._by_id.clear()  # noqa: SLF001
        sink._by_id.update(orig_by_id)  # noqa: SLF001

    tamper_fields = [f.name for f in dataclass_fields(ObservabilityAuditEvent) if f.name != "entry_hash"] + ["entry_hash"]
    expected_fields = {
        "event_id", "sequence", "tenant_id", "trace_id", "span_id", "actor_id", "action", "decision",
        "reason_code", "occurred_at", "request_id", "resource_type", "resource_id", "details",
        "prev_event_id", "entry_hash",
    }
    assert set(tamper_fields) == expected_fields

    exhaustive = 0
    for idx in range(n):
        event = orig_events[idx]
        for field_name in tamper_fields:
            original_value = getattr(event, field_name)
            object.__setattr__(event, field_name, _audit_tampered_value(event, field_name))
            try:
                violations = sink.verify_invariants()
                assert violations, f"审计篡改未被检出：event[{idx}].{field_name}"
                exhaustive += 1
            finally:
                object.__setattr__(event, field_name, original_value)
                assert sink.verify_invariants() == ()

    deletions = 0
    for idx in range(n):
        del sink._events[idx]  # noqa: SLF001
        try:
            assert sink.verify_invariants(), f"审计日志删除 event[{idx}] 未被检出"
            deletions += 1
        finally:
            _restore()

    reorders = 0
    for i in range(n - 1):
        sink._events[i], sink._events[i + 1] = sink._events[i + 1], sink._events[i]  # noqa: SLF001
        try:
            assert sink.verify_invariants(), f"审计重排 swap({i},{i + 1}) 未被检出"
            reorders += 1
        finally:
            _restore()
    sink._events.reverse()  # noqa: SLF001
    try:
        assert sink.verify_invariants(), "审计整体反转未被检出"
        reorders += 1
    finally:
        _restore()

    rng = random.Random(20270101)
    random_cases = 0
    for _ in range(180):
        idx = rng.randrange(n)
        field_name = rng.choice(tamper_fields)
        event = orig_events[idx]
        original_value = getattr(event, field_name)
        object.__setattr__(event, field_name, _audit_tampered_value(event, field_name))
        try:
            assert sink.verify_invariants(), f"审计随机篡改未被检出：event[{idx}].{field_name}"
            random_cases += 1
        finally:
            object.__setattr__(event, field_name, original_value)
    for _ in range(40):
        idx = rng.randrange(n)
        del sink._events[idx]  # noqa: SLF001
        try:
            assert sink.verify_invariants(), f"审计随机删除 event[{idx}] 未被检出"
        finally:
            _restore()

    _restore()
    assert sink.verify_invariants() == ()
    assert exhaustive == n * len(tamper_fields) == 96
    assert deletions == n and reorders == n
    assert random_cases == 180


# =========================================================================== #
# 6) 纯 stdlib / 零网络 / 零 server 接线 / 冻结指纹 / 文档卫生
# =========================================================================== #
ALLOWED_IMPORT_ROOTS = {
    "__future__",
    "dataclasses",
    "datetime",
    "enum",
    "hashlib",
    "hmac",  # C7 connector_runtime：纯 stdlib HMAC-SHA256 请求签名
    "json",
    "math",
    "pathlib",
    "re",
    "secrets",
    "threading",
    "time",
    "typing",
    "uuid",
    "ais",
}
FORBIDDEN_SOURCE_TOKENS = (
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
    "import psycopg",
    "import sqlalchemy",
    "import redis",
    "import subprocess",
    "import asyncio",
    "os.environ",
    "ais.server",
    "/api/cloud",
    "/api/v3",
    "kubectl",
)


def test_freeze_schema_fingerprints_stdlib_boundary_and_no_server_wiring():
    # 三份 Schema 字节级冻结指纹
    for rel, expected in (
        ("docs/schema/cloud_contract.v1.schema.json", V1_SHA256),
        ("docs/schema/cloud_contract.v1_1.schema.json", V11_SHA256),
        ("docs/schema/cloud_contract.v1_2.schema.json", V12_SHA256),
    ):
        digest = hashlib.sha256((REPO_ROOT / rel).read_bytes()).hexdigest()
        assert digest == expected, f"{rel} 指纹漂移：{digest} != {expected}"
    # 8 个模块齐全 + 纯 stdlib / 本包导入边界（顶层与函数内延迟导入一并检查）
    py_files = sorted(CLOUD_PKG.glob("*.py"))
    assert {p.name for p in py_files} == {
        "__init__.py", "models.py", "rbac.py", "metering.py",
        "ledger.py", "queue_contract.py", "observability.py", "service_contract.py",
        # C7：连接器协议运行时（纯 stdlib；回环 HTTP 在 ais/connector_loopback.py，build123d 执行器在 ais/connector_executors.py）
        "connector_runtime.py",
    }
    for path in py_files:
        src = path.read_text(encoding="utf-8")
        for token in FORBIDDEN_SOURCE_TOKENS:
            assert token not in src, f"{path.name} 出现禁止的依赖/调用：{token}"
        tree = ast.parse(src)
        roots: set[str] = set()
        lazy_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
        assert roots <= ALLOWED_IMPORT_ROOTS, (path.name, roots - ALLOWED_IMPORT_ROOTS)
        # 延迟导入只允许本地 pure-python 校验器 ais.spec.schema
        if "lightweight_validate" in src:
            assert "from ais.spec.schema import lightweight_validate" in src
        for dep in ("opentelemetry", "prometheus_client", "statsd", "datadog", "sentry_sdk"):
            low = src.lower()
            assert f"import {dep}" not in low and f"from {dep}" not in low, (path.name, dep)
    # ais/server.py 未接线、不引用 ais.cloud
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    for token in ("ais.cloud", "ais/cloud", "cloud_contract", "observability", "service_contract", "/api/cloud", "/api/v3"):
        assert token not in server_src, f"ais/server.py 出现云端接线痕迹：{token}"
    # 未新增任何云/DB/队列/可观测/校验外部依赖
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for dep in ("boto3", "botocore", "psycopg", "sqlalchemy", "redis", "kubernetes", "opentelemetry", "prometheus", "statsd", "datadog", "sentry"):
        assert dep not in pyproject, f"pyproject.toml 出现未批准依赖：{dep}"
    # 冻结文档 & PROGRESS 新记录不写本机绝对路径
    doc = FREEZE_DOC.read_text(encoding="utf-8")
    assert "/workspace" not in doc and ".scratch" not in doc
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    fourth_baton_lines = [line for line in progress.splitlines() if "第四棒" in line]
    assert fourth_baton_lines, "docs/PROGRESS.md 顶部缺少第四棒记录"
    for line in fourth_baton_lines:
        assert "/workspace" not in line and ".scratch" not in line


def test_cloud_import_does_not_open_sockets(monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("云端契约代码不应创建任何 socket")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)

    svc, _ = _make_property_service()
    _seed_tenant(svc, TENANT_A)
    ledger = _build_legitimate_ledger()
    sink, _, _ = _build_legitimate_audit_sink()
    assert ledger.verify_invariants() == ()
    assert sink.verify_invariants() == ()
    assert svc.verify_invariants() == ()
