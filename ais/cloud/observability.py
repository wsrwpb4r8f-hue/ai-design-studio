"""Phase 5 第三棒：审计与可观测契约（纯 stdlib，零外部 SDK）。

⚠️ 性质声明（与 ``ais/cloud`` 第一 / 第二棒一致）
--------------------------------------------------
* 本模块是**纯本地契约参考实现**：纯 stdlib（``dataclasses`` / ``hashlib`` / ``json`` /
  ``re`` / ``secrets`` / ``threading`` / ``uuid`` / ``datetime`` / ``pathlib``）+
  可注入时钟与可注入 token 生成器；**零外部服务、零域名、零付款、零真实密钥、
  零网络或数据库依赖**；**不引入 opentelemetry / prometheus_client / statsd 等任何外部 SDK**；
  不读写业务文件、不修改 ``ais/server.py``。
* 全部状态只存在内存中，线程安全由 ``threading.RLock`` 保证。

三大构件
--------
1. **Trace 上下文契约** ``TraceContext``（W3C Trace Context 口径）
   * 字段：``trace_id``（32 位小写十六进制、非全零）、``span_id``（16 位小写十六进制、
     非全零）、``parent_span_id``（可选，同上）、``tenant_id``、``request_id``、
     ``flags``（2 位十六进制，最低位 = sampled）、``version``（固定 ``"00"``）。
   * ``traceparent`` 序列化 / 解析：``00-<trace-id>-<parent-id>-<trace-flags>``，
     ``TraceContext.new()`` / ``TraceContext.child()`` / ``TraceContext.from_traceparent()``
     生成与透传；``parse_traceparent()`` / ``is_valid_traceparent()`` 严格校验
     （仅接受 version ``00``、必须小写十六进制、trace-id / parent-id 不得全零）。
   * **跨租户 trace 防污染**：``TraceContext.assert_tenant(expected_tenant_id)`` 与
     ``assert_trace_continuation(parent, child)`` 一旦发现 trace 绑定租户与请求租户不一致，
     立即抛 ``CrossTenantAccessError("CROSS_TENANT_DENIED")``（fail-closed）；
     ``child()`` 永远继承同一租户，不能把 A 租户的 trace 续到 B 租户。

2. **指标契约** ``MetricDefinition`` / ``METRICS_CATALOG`` + 纯内存 ``InMemoryMetricsSink``
   * 命名：``ais_cloud_<snake_case>``；类型仅 ``counter`` / ``gauge`` / ``histogram``；
     单位白名单 ``1`` / ``s`` / ``ratio`` / ``units``。
   * **标签白名单**：每个指标在目录里声明 ``allowed_labels``（只能取全局白名单
     ``METRIC_ALLOWED_LABEL_KEYS`` 的子集）；**高基数标签**（``user_id`` / ``job_id`` /
     ``request_id`` / ``trace_id`` / ``raw_prompt`` 等，见 ``FORBIDDEN_LABEL_KEYS``）
     一律硬拒 ``METRIC_HIGH_CARDINALITY_LABEL``，未在目录声明过的标签拒绝
     ``METRIC_LABEL_NOT_ALLOWED``，标签值必须是受限字符集（不得夹带空格 / 密钥）。
   * ``InMemoryMetricsSink``：线程安全（``RLock``）、append-only 样本列表 +
     ``inc`` / ``set`` / ``observe`` / ``record`` 与 ``counter_value`` /
     ``gauge_value`` / ``histogram_stats`` / ``snapshot`` 汇总查询。

3. **结构化审计与事件汇总** ``ObservabilityAuditEvent`` / ``AuditSink`` / ``ObservabilityBundle``
   * ``ObservabilityAuditEvent``（不可变）：``event_id``、``sequence``（从 1 递增）、
     ``tenant_id``、``trace_id``、``span_id``、``actor_id``、``action``、``decision``
     （``allow`` / ``deny``）、``reason_code``、``occurred_at``、``request_id``、
     ``resource_type``、``resource_id``、``details``（受限键值对，仅字符串）、
     ``prev_event_id`` 与 SHA-256 ``entry_hash`` 哈希链。
   * **脱敏校验**：写入前递归检查字段名与字段值，拒收明文密钥 / token（OpenAI 风格
     ``sk-...``、Google ``AIza...``、GitHub ``ghp_...``、AWS ``AKIA...``、``Bearer ...``、
     JWT、PEM 私钥块、``ais_...`` 完整 Key、``password=...`` / ``token=...`` 赋值），
     异常信息**不回显密钥原文**。
   * ``AuditSink``：只追加、不可变、线程安全的内存审计沉槽；``append()`` 必须带
     ``TraceContext``（事件租户直接取自 trace，调用方无法把 A 租户事件塞进 B 租户的
     trace）；``verify_invariants()`` 复核序号连续、``prev_event_id`` 链、哈希链与
     无明文密钥。
   * ``ObservabilityBundle``：汇总一个服务的审计沉槽 + 指标沉槽：负责生成 / 续接
     trace、写审计并自动累计 ``ais_cloud_audit_events_total``、写指标时把
     ``tenant_id`` 标签绑定到 trace 租户（不一致即 ``CROSS_TENANT_DENIED``，
     trace_id 等高基数内容**绝不**进标签）、``snapshot()`` 导出事件与指标汇总。

配套 Schema
-----------
* ``docs/schema/cloud_contract.v1_2.schema.json``（Draft 2020-12 风格增补 Schema，
  覆盖 ``TraceContext`` / ``MetricSample`` / ``ObservabilityAuditEvent`` /
  ``ServiceCallResult``；v1 与 v1.1 文件保持零改动）。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ais.cloud.models import (
    AUDIT_ACTION_PATTERN,
    AUDIT_RESOURCE_TYPES,
    CODE_PATTERN,
    ID_PATTERN,
    CrossTenantAccessError,
    InvariantViolation,
    _require_id,
)

# --------------------------------------------------------------------------- #
# v1.2 增补 Schema 常量
# --------------------------------------------------------------------------- #
CLOUD_CONTRACT_V1_2_VERSION = "cloud-contract.v1.2"
CLOUD_CONTRACT_V1_2_SCHEMA_RELPATH = Path("docs") / "schema" / "cloud_contract.v1_2.schema.json"

#: v1.2 信封 kind → JSON Schema ``$defs`` 名（与 cloud_contract.v1_2.schema.json 对齐）。
CONTRACT_V1_2_KINDS: dict[str, str] = {
    "trace_context": "TraceContext",
    "metric_sample": "MetricSample",
    "observability_audit_event": "ObservabilityAuditEvent",
    "service_call_result": "ServiceCallResult",
}

# --------------------------------------------------------------------------- #
# 通用正则
# --------------------------------------------------------------------------- #
TRACE_ID_PATTERN = r"^[0-9a-f]{32}$"
SPAN_ID_PATTERN = r"^[0-9a-f]{16}$"
TRACE_FLAGS_PATTERN = r"^[0-9a-f]{2}$"
TRACEPARENT_PATTERN = r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$"
TRACE_VERSION = "00"
METRIC_NAME_PATTERN = r"^ais_cloud_[a-z][a-z0-9_]{0,52}$"
LABEL_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
LABEL_VALUE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$"
DETAIL_KEY_PATTERN = LABEL_KEY_PATTERN
DETAIL_VALUE_MAX_LENGTH = 256
AUDIT_DETAILS_MAX_ITEMS = 16
EVENT_HASH_PATTERN = r"^[0-9a-f]{64}$"

_TRACE_ID_RE = re.compile(TRACE_ID_PATTERN)
_SPAN_ID_RE = re.compile(SPAN_ID_PATTERN)
_TRACE_FLAGS_RE = re.compile(TRACE_FLAGS_PATTERN)
_TS_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$"
)
_AUDIT_ACTION_RE = re.compile(AUDIT_ACTION_PATTERN)
_CODE_RE = re.compile(CODE_PATTERN)
_ID_RE = re.compile(ID_PATTERN)
_METRIC_NAME_RE = re.compile(METRIC_NAME_PATTERN)
_LABEL_KEY_RE = re.compile(LABEL_KEY_PATTERN)
_LABEL_VALUE_RE = re.compile(LABEL_VALUE_PATTERN)
_DETAIL_KEY_RE = re.compile(DETAIL_KEY_PATTERN)
_HASH_RE = re.compile(EVENT_HASH_PATTERN)

#: 机器码（稳定；错误 / 结果一律用 ``InvariantViolation(code, message)``）。
TRACE_CODE_CROSS_TENANT = "CROSS_TENANT_DENIED"
TRACE_CODE_INVALID_TRACE_ID = "INVALID_TRACE_ID"
TRACE_CODE_INVALID_SPAN_ID = "INVALID_SPAN_ID"
TRACE_CODE_INVALID_PARENT_SPAN_ID = "INVALID_PARENT_SPAN_ID"
TRACE_CODE_INVALID_FLAGS = "INVALID_TRACE_FLAGS"
TRACE_CODE_INVALID_VERSION = "INVALID_TRACE_VERSION"
TRACE_CODE_INVALID_TRACEPARENT = "INVALID_TRACEPARENT"
TRACE_CODE_MISMATCH = "TRACE_MISMATCH"
TRACE_CODE_PARENT_MISMATCH = "TRACE_PARENT_SPAN_MISMATCH"

TRACE_ERROR_CODES: tuple[str, ...] = (
    TRACE_CODE_CROSS_TENANT,
    TRACE_CODE_INVALID_TRACE_ID,
    TRACE_CODE_INVALID_SPAN_ID,
    TRACE_CODE_INVALID_PARENT_SPAN_ID,
    TRACE_CODE_INVALID_FLAGS,
    TRACE_CODE_INVALID_VERSION,
    TRACE_CODE_INVALID_TRACEPARENT,
    TRACE_CODE_MISMATCH,
    TRACE_CODE_PARENT_MISMATCH,
)

OBS_ERROR_CODES: tuple[str, ...] = (
    "INVALID_TRACE_CONTEXT",
    "INVALID_AUDIT_EVENT",
    "INVALID_AUDIT_ACTION",
    "INVALID_AUDIT_DECISION",
    "INVALID_REASON_CODE",
    "INVALID_RESOURCE_TYPE",
    "INVALID_TIMESTAMP",
    "INVALID_DETAILS",
    "SECRET_FIELD_REJECTED",
    "PLAINTEXT_SECRET_REJECTED",
    "ENTRY_HASH_MISMATCH",
    "INVALID_EVENT_HASH",
    "DUPLICATE_EVENT_ID",
    "UNKNOWN_METRIC",
    "METRIC_KIND_MISMATCH",
    "METRIC_INVALID_VALUE",
    "METRIC_INVALID_LABEL",
    "METRIC_LABEL_NOT_ALLOWED",
    "METRIC_HIGH_CARDINALITY_LABEL",
    "INVALID_METRIC_DEFINITION",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_timestamp(value: Any, field_name: str = "timestamp") -> str:
    if not isinstance(value, str) or not _TS_RE.match(value):
        raise InvariantViolation(
            "INVALID_TIMESTAMP",
            f"{field_name} 必须是 ISO-8601 UTC/带时区时间戳（如 2027-01-01T12:00:00Z），收到 {value!r}",
        )
    return value


def _is_all_zero_hex(value: str) -> bool:
    return set(value) <= {"0"}


# =========================================================================== #
# 1) Trace 上下文契约（W3C Trace Context 口径）
# =========================================================================== #
@dataclass(frozen=True)
class TraceParent:
    """解析后的 W3C ``traceparent`` 头（version 00）。"""

    version: str
    trace_id: str
    span_id: str
    flags: str

    def __post_init__(self) -> None:
        if self.version != TRACE_VERSION:
            raise InvariantViolation(
                TRACE_CODE_INVALID_VERSION,
                f"traceparent version 仅支持 {TRACE_VERSION!r}，收到 {self.version!r}",
            )
        if not isinstance(self.trace_id, str) or not _TRACE_ID_RE.match(self.trace_id):
            raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, "trace_id 必须是 32 位小写十六进制")
        if _is_all_zero_hex(self.trace_id):
            raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, "trace_id 不得为全零（W3C 规范禁止）")
        if not isinstance(self.span_id, str) or not _SPAN_ID_RE.match(self.span_id):
            raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, "parent-id 必须是 16 位小写十六进制")
        if _is_all_zero_hex(self.span_id):
            raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, "parent-id 不得为全零（W3C 规范禁止）")
        if not isinstance(self.flags, str) or not _TRACE_FLAGS_RE.match(self.flags):
            raise InvariantViolation(TRACE_CODE_INVALID_FLAGS, "trace-flags 必须是 2 位小写十六进制")

    def to_traceparent(self) -> str:
        return f"{self.version}-{self.trace_id}-{self.span_id}-{self.flags}"


def parse_traceparent(value: Any) -> TraceParent:
    """严格解析 W3C ``traceparent``；任何不合规立即抛 ``InvariantViolation``（fail-closed）。"""
    if not isinstance(value, str):
        raise InvariantViolation(TRACE_CODE_INVALID_TRACEPARENT, f"traceparent 必须是字符串，收到 {type(value).__name__}")
    parts = value.split("-")
    if len(parts) != 4:
        raise InvariantViolation(
            TRACE_CODE_INVALID_TRACEPARENT,
            "traceparent 必须形如 00-<32hex trace-id>-<16hex parent-id>-<2hex flags>（恰好 4 段）",
        )
    version, trace_id, parent_id, flags = parts
    if not re.fullmatch(r"[0-9a-f]{2}", version):
        raise InvariantViolation(TRACE_CODE_INVALID_TRACEPARENT, "traceparent version 必须是 2 位小写十六进制")
    if version == "ff":
        raise InvariantViolation(TRACE_CODE_INVALID_VERSION, "traceparent version=ff 被 W3C 规范禁止")
    if version != TRACE_VERSION:
        raise InvariantViolation(TRACE_CODE_INVALID_VERSION, f"traceparent version 仅支持 {TRACE_VERSION!r}，收到 {version!r}")
    return TraceParent(version=version, trace_id=trace_id, span_id=parent_id, flags=flags)


def is_valid_traceparent(value: Any) -> bool:
    """``parse_traceparent`` 的布尔形式（不抛异常）。"""
    try:
        parse_traceparent(value)
    except (InvariantViolation, ValueError, TypeError):
        return False
    return True


@dataclass(frozen=True)
class TraceContext:
    """租户绑定的 trace 上下文（W3C traceparent 可序列化、可续接、可防跨租户污染）。"""

    trace_id: str
    span_id: str
    tenant_id: str
    request_id: str
    parent_span_id: str | None = None
    flags: str = "01"
    version: str = TRACE_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.trace_id, str) or not _TRACE_ID_RE.match(self.trace_id):
            raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, f"trace_id 必须是 32 位小写十六进制，收到 {self.trace_id!r}")
        if _is_all_zero_hex(self.trace_id):
            raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, "trace_id 不得为全零")
        if not isinstance(self.span_id, str) or not _SPAN_ID_RE.match(self.span_id):
            raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, f"span_id 必须是 16 位小写十六进制，收到 {self.span_id!r}")
        if _is_all_zero_hex(self.span_id):
            raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, "span_id 不得为全零")
        if self.parent_span_id is not None:
            if not isinstance(self.parent_span_id, str) or not _SPAN_ID_RE.match(self.parent_span_id):
                raise InvariantViolation(
                    TRACE_CODE_INVALID_PARENT_SPAN_ID,
                    f"parent_span_id 必须是 16 位小写十六进制或 None，收到 {self.parent_span_id!r}",
                )
            if _is_all_zero_hex(self.parent_span_id):
                raise InvariantViolation(TRACE_CODE_INVALID_PARENT_SPAN_ID, "parent_span_id 不得为全零")
            if self.parent_span_id == self.span_id:
                raise InvariantViolation(TRACE_CODE_INVALID_PARENT_SPAN_ID, "parent_span_id 不得等于 span_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.request_id, "request_id", code="INVALID_IDENTIFIER")
        if not isinstance(self.flags, str) or not _TRACE_FLAGS_RE.match(self.flags):
            raise InvariantViolation(TRACE_CODE_INVALID_FLAGS, f"flags 必须是 2 位小写十六进制，收到 {self.flags!r}")
        if self.version != TRACE_VERSION:
            raise InvariantViolation(TRACE_CODE_INVALID_VERSION, f"version 仅支持 {TRACE_VERSION!r}，收到 {self.version!r}")

    # ------------------------------ 序列化 -------------------------------- #
    @property
    def traceparent(self) -> str:
        """当前 span 的 ``traceparent``（W3C：parent-id 位置放当前 span_id）。"""
        return f"{self.version}-{self.trace_id}-{self.span_id}-{self.flags}"

    @property
    def is_sampled(self) -> bool:
        return bool(int(self.flags, 16) & 0x01)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "tenant_id": self.tenant_id,
            "request_id": self.request_id,
            "flags": self.flags,
            "version": self.version,
            "traceparent": self.traceparent,
        }
        if self.parent_span_id is not None:
            out["parent_span_id"] = self.parent_span_id
        return out

    # ------------------------------ 生成 ---------------------------------- #
    @classmethod
    def new(
        cls,
        *,
        tenant_id: str,
        request_id: str | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        flags: str = "01",
        token_hex: Callable[[int], str] | None = None,
    ) -> "TraceContext":
        """生成新 trace（或按给定 trace_id 续写新 span）；token 生成器可注入以便确定性测试。"""
        gen = token_hex if token_hex is not None else secrets.token_hex
        if request_id is None:
            request_id = f"req-{gen(6)}"
        if trace_id is None:
            for _ in range(8):
                candidate = gen(16)
                if isinstance(candidate, str) and _TRACE_ID_RE.match(candidate) and not _is_all_zero_hex(candidate):
                    trace_id = candidate
                    break
            else:
                raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, "无法生成非全零 32 位 trace_id")
        if span_id is None:
            for _ in range(8):
                candidate_s = gen(8)
                if (
                    isinstance(candidate_s, str)
                    and _SPAN_ID_RE.match(candidate_s)
                    and not _is_all_zero_hex(candidate_s)
                    and candidate_s != parent_span_id
                ):
                    span_id = candidate_s
                    break
            else:
                raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, "无法生成非全零且不同于父 span 的 span_id")
        return cls(
            trace_id=trace_id,
            span_id=span_id,
            tenant_id=tenant_id,
            request_id=request_id,
            parent_span_id=parent_span_id,
            flags=flags,
        )

    @classmethod
    def from_traceparent(
        cls,
        traceparent: str,
        *,
        tenant_id: str,
        request_id: str | None = None,
        span_id: str | None = None,
        token_hex: Callable[[int], str] | None = None,
    ) -> "TraceContext":
        """从入站 ``traceparent`` 续接：沿用 trace_id/flags，以入站 span 作为 parent，生成新 span。"""
        parsed = parse_traceparent(traceparent)
        return cls.new(
            tenant_id=tenant_id,
            request_id=request_id,
            trace_id=parsed.trace_id,
            span_id=span_id,
            parent_span_id=parsed.span_id,
            flags=parsed.flags,
            token_hex=token_hex,
        )

    def child(self, *, span_id: str | None = None, token_hex: Callable[[int], str] | None = None) -> "TraceContext":
        """派生子 span：同一 trace / 租户 / 请求，租户永不变更（跨租户续接不可能）。"""
        return TraceContext.new(
            tenant_id=self.tenant_id,
            request_id=self.request_id,
            trace_id=self.trace_id,
            span_id=span_id,
            parent_span_id=self.span_id,
            flags=self.flags,
            token_hex=token_hex,
        )

    # ------------------------------ 跨租户校验 ---------------------------- #
    def assert_tenant(self, expected_tenant_id: str) -> "TraceContext":
        """跨租户 trace 防污染：trace 绑定租户必须等于期望租户，否则立即拒绝。"""
        if not isinstance(expected_tenant_id, str) or not expected_tenant_id:
            raise CrossTenantAccessError(
                TRACE_CODE_CROSS_TENANT,
                "缺少 expected_tenant_id，无法确认 trace 租户归属（fail-closed）",
            )
        if self.tenant_id != expected_tenant_id:
            raise CrossTenantAccessError(
                TRACE_CODE_CROSS_TENANT,
                f"跨租户 trace 污染：trace 绑定租户 {self.tenant_id!r}，期望租户 {expected_tenant_id!r}",
            )
        return self


def assert_trace_continuation(parent: TraceContext, child: TraceContext) -> None:
    """校验 parent → child 续接合法（同租户、同 trace、parent_span_id 对得上、span 不同）。"""
    if not isinstance(parent, TraceContext) or not isinstance(child, TraceContext):
        raise InvariantViolation("INVALID_TRACE_CONTEXT", "parent / child 必须都是 TraceContext")
    if parent.tenant_id != child.tenant_id:
        raise CrossTenantAccessError(
            TRACE_CODE_CROSS_TENANT,
            f"跨租户 trace 续接被拒：parent 租户 {parent.tenant_id!r} ≠ child 租户 {child.tenant_id!r}",
        )
    if child.trace_id != parent.trace_id:
        raise InvariantViolation(TRACE_CODE_MISMATCH, "child 与 parent 的 trace_id 不一致")
    if child.parent_span_id != parent.span_id:
        raise InvariantViolation(TRACE_CODE_PARENT_MISMATCH, "child.parent_span_id 必须等于 parent.span_id")
    if child.span_id == parent.span_id:
        raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, "child.span_id 不得等于 parent.span_id")


# =========================================================================== #
# 2) 指标契约：MetricDefinition / METRICS_CATALOG / MetricSample / Sink
# =========================================================================== #
METRIC_KIND_COUNTER = "counter"
METRIC_KIND_GAUGE = "gauge"
METRIC_KIND_HISTOGRAM = "histogram"
METRIC_KINDS: tuple[str, ...] = (METRIC_KIND_COUNTER, METRIC_KIND_GAUGE, METRIC_KIND_HISTOGRAM)
METRIC_UNITS: tuple[str, ...] = ("1", "s", "ratio", "units")

#: 高基数 / 敏感标签黑名单（任何指标都不得声明或传入这些标签键）。
FORBIDDEN_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "user_id",
        "job_id",
        "request_id",
        "trace_id",
        "span_id",
        "parent_span_id",
        "principal_id",
        "actor_id",
        "resource_id",
        "artifact_id",
        "session_id",
        "idempotency_key",
        "entry_id",
        "event_id",
        "dlq_id",
        "raw_prompt",
        "prompt",
        "prompt_text",
        "message",
        "last_error",
        "error_message",
        "email",
        "ip",
        "ip_address",
        "url",
        "path",
        "filename",
    }
)

@dataclass(frozen=True)
class MetricDefinition:
    """指标目录条目：标准命名 + 类型 + 单位 + 标签白名单（禁高基数标签）。"""

    name: str
    kind: str
    unit: str
    description: str
    allowed_labels: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _METRIC_NAME_RE.match(self.name):
            raise InvariantViolation(
                "INVALID_METRIC_DEFINITION",
                f"指标名必须匹配 {METRIC_NAME_PATTERN}（ais_cloud_* 标准命名），收到 {self.name!r}",
            )
        if self.kind not in METRIC_KINDS:
            raise InvariantViolation("INVALID_METRIC_DEFINITION", f"kind 必须是 {METRIC_KINDS} 之一，收到 {self.kind!r}")
        if self.unit not in METRIC_UNITS:
            raise InvariantViolation("INVALID_METRIC_DEFINITION", f"unit 必须是 {METRIC_UNITS} 之一，收到 {self.unit!r}")
        if not isinstance(self.description, str) or not self.description.strip() or len(self.description) > 240:
            raise InvariantViolation("INVALID_METRIC_DEFINITION", "description 必须是 1–240 字符的非空说明")
        if isinstance(self.allowed_labels, (str, bytes)) or not hasattr(self.allowed_labels, "__iter__"):
            raise InvariantViolation("INVALID_METRIC_DEFINITION", "allowed_labels 必须是标签键元组")
        labels = tuple(self.allowed_labels)
        seen: set[str] = set()
        for key in labels:
            if not isinstance(key, str) or not _LABEL_KEY_RE.match(key):
                raise InvariantViolation("INVALID_METRIC_DEFINITION", f"标签键 {key!r} 不符合 {LABEL_KEY_PATTERN}")
            if key in FORBIDDEN_LABEL_KEYS:
                raise InvariantViolation(
                    "METRIC_HIGH_CARDINALITY_LABEL",
                    f"标签键 {key!r} 属于高基数/敏感标签黑名单，禁止进入指标标签白名单",
                )
            if key in seen:
                raise InvariantViolation("INVALID_METRIC_DEFINITION", f"allowed_labels 重复：{key!r}")
            seen.add(key)
        object.__setattr__(self, "allowed_labels", tuple(sorted(labels)))

    @property
    def label_set(self) -> frozenset[str]:
        return frozenset(self.allowed_labels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "unit": self.unit,
            "description": self.description,
            "allowed_labels": list(self.allowed_labels),
        }


def _metric_def(name: str, kind: str, unit: str, labels: tuple[str, ...], description: str) -> MetricDefinition:
    return MetricDefinition(name=name, kind=kind, unit=unit, description=description, allowed_labels=labels)


#: 指标目录（唯一真相；Schema v1.2 的 MetricSample.name 枚举与之一一对应）。
METRICS_CATALOG: dict[str, MetricDefinition] = {
    d.name: d
    for d in (
        _metric_def(
            "ais_cloud_service_requests_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "operation", "outcome"),
            "CloudServiceContract 每次编排调用的总次数（operation=操作名，outcome=结果码）",
        ),
        _metric_def(
            "ais_cloud_auth_decisions_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "action", "decision", "role"),
            "RBAC 授权决策计数（decision=allow/deny，role=角色）",
        ),
        _metric_def(
            "ais_cloud_quota_operations_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "dimension", "operation", "code"),
            "配额账本四类流水操作计数（operation=reserve/settle/release/reverse，code=账本结果码）",
        ),
        _metric_def(
            "ais_cloud_jobs_submitted_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id",),
            "任务成功提交入队次数（幂等重放不重复计数）",
        ),
        _metric_def(
            "ais_cloud_jobs_completed_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "outcome"),
            "任务进入终态的次数（outcome=succeeded/failed/canceled/timed_out）",
        ),
        _metric_def(
            "ais_cloud_jobs_dead_lettered_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "source_reason"),
            "任务进入死信队列次数（source_reason=NON_RETRYABLE_ERROR/MAX_ATTEMPTS_EXCEEDED）",
        ),
        _metric_def(
            "ais_cloud_queue_cancel_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "outcome"),
            "取消语义结果计数（outcome=canceled/cancel_requested/conflict）",
        ),
        _metric_def(
            "ais_cloud_job_execution_seconds",
            METRIC_KIND_HISTOGRAM,
            "s",
            ("tenant_id", "outcome"),
            "任务执行时长观测（秒；outcome=succeeded）",
        ),
        _metric_def(
            "ais_cloud_quota_used_units",
            METRIC_KIND_GAUGE,
            "units",
            ("tenant_id", "dimension"),
            "租户各配额维度当前已用数量（来自 QuotaLedger.used）",
        ),
        _metric_def(
            "ais_cloud_quota_utilization_ratio",
            METRIC_KIND_GAUGE,
            "ratio",
            ("tenant_id", "dimension"),
            "租户各配额维度当前利用率（used / limit，0–1）",
        ),
        _metric_def(
            "ais_cloud_audit_events_total",
            METRIC_KIND_COUNTER,
            "1",
            ("tenant_id", "action", "decision"),
            "结构化审计事件计数（action=审计动作，decision=allow/deny）",
        ),
        _metric_def(
            "ais_cloud_ledger_invariant_violations",
            METRIC_KIND_GAUGE,
            "1",
            ("tenant_id",),
            "账本不变量违规条数（verify_invariants() 长度；0 = 全部成立）",
        ),
    )
}

#: 全局标签白名单 = 目录里所有指标声明过的标签键并集（与黑名单必须不相交）。
METRIC_ALLOWED_LABEL_KEYS: frozenset[str] = frozenset(
    key for d in METRICS_CATALOG.values() for key in d.allowed_labels
)


@dataclass(frozen=True)
class MetricSample:
    """一条不可变指标样本（name/kind/unit/value/labels/timestamp）。"""

    name: str
    kind: str
    unit: str
    value: float
    timestamp: str
    labels: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _METRIC_NAME_RE.match(self.name):
            raise InvariantViolation("UNKNOWN_METRIC", f"指标名 {self.name!r} 不符合 {METRIC_NAME_PATTERN}")
        if self.kind not in METRIC_KINDS:
            raise InvariantViolation("INVALID_METRIC_DEFINITION", f"kind 必须是 {METRIC_KINDS} 之一，收到 {self.kind!r}")
        if self.unit not in METRIC_UNITS:
            raise InvariantViolation("INVALID_METRIC_DEFINITION", f"unit 必须是 {METRIC_UNITS} 之一，收到 {self.unit!r}")
        if isinstance(self.value, bool) or not isinstance(self.value, (int, float)):
            raise InvariantViolation("METRIC_INVALID_VALUE", f"value 必须是有限数值，收到 {self.value!r}")
        val = float(self.value)
        if not math.isfinite(val):
            raise InvariantViolation("METRIC_INVALID_VALUE", f"value 必须是有限数值（禁 NaN/inf），收到 {self.value!r}")
        if self.kind in (METRIC_KIND_COUNTER, METRIC_KIND_HISTOGRAM) and val < 0:
            raise InvariantViolation("METRIC_INVALID_VALUE", f"{self.kind} 的 value 不得为负，收到 {val!r}")
        object.__setattr__(self, "value", val)
        _check_timestamp(self.timestamp, "timestamp")
        raw_labels = self.labels
        if isinstance(raw_labels, Mapping):
            items = tuple(sorted((raw_labels.items())))
        elif isinstance(raw_labels, (str, bytes)) or not hasattr(raw_labels, "__iter__"):
            raise InvariantViolation("METRIC_INVALID_LABEL", "labels 必须是映射或 (键, 值) 序列")
        else:
            items = tuple(sorted(tuple(pair) for pair in raw_labels))  # type: ignore[arg-type]
        seen: set[str] = set()
        for pair in items:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise InvariantViolation("METRIC_INVALID_LABEL", f"labels 条目必须是 (键, 值)，收到 {pair!r}")
            key, val_s = pair
            if not isinstance(key, str) or not _LABEL_KEY_RE.match(key):
                raise InvariantViolation("METRIC_INVALID_LABEL", f"标签键 {key!r} 不符合 {LABEL_KEY_PATTERN}")
            if key in FORBIDDEN_LABEL_KEYS:
                raise InvariantViolation("METRIC_HIGH_CARDINALITY_LABEL", f"标签键 {key!r} 是高基数/敏感标签，禁止使用")
            if key in seen:
                raise InvariantViolation("METRIC_INVALID_LABEL", f"标签键重复：{key!r}")
            seen.add(key)
            if not isinstance(val_s, str) or not _LABEL_VALUE_RE.match(val_s):
                raise InvariantViolation(
                    "METRIC_INVALID_LABEL", f"标签 {key!r} 的值必须匹配 {LABEL_VALUE_PATTERN}，收到 {val_s!r}"
                )
            if detect_plaintext_secret(val_s) is not None:
                raise InvariantViolation(
                    "PLAINTEXT_SECRET_REJECTED", f"标签 {key!r} 的值疑似明文密钥/令牌，拒绝写入指标"
                )
        object.__setattr__(self, "labels", items)

    @property
    def labels_dict(self) -> dict[str, str]:
        return dict(self.labels)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "unit": self.unit,
            "value": self.value,
            "timestamp": self.timestamp,
            "labels": dict(self.labels),
        }


class InMemoryMetricsSink:
    """纯内存指标沉槽：线程安全（RLock）、append-only 样本、标签强校验拒绝未授权标签。"""

    def __init__(
        self,
        *,
        clock: Callable[[], str] | None = None,
        catalog: Mapping[str, MetricDefinition] | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 ISO-8601 时间字符串）")
        self._clock: Callable[[], str] = clock if clock is not None else _utc_now_iso
        cat = dict(METRICS_CATALOG if catalog is None else catalog)
        for name, defn in cat.items():
            if not isinstance(defn, MetricDefinition) or defn.name != name:
                raise InvariantViolation("INVALID_METRIC_DEFINITION", f"catalog 条目 {name!r} 与定义不一致")
        self._catalog: dict[str, MetricDefinition] = cat
        self._lock = threading.RLock()
        self._samples: list[MetricSample] = []

    @property
    def catalog(self) -> dict[str, MetricDefinition]:
        return dict(self._catalog)

    def _now(self) -> str:
        value = self._clock()
        _check_timestamp(value, "clock()")
        return value

    def _definition(self, name: Any) -> MetricDefinition:
        if not isinstance(name, str) or name not in self._catalog:
            raise InvariantViolation("UNKNOWN_METRIC", f"未在 METRICS_CATALOG 登记的指标名 {name!r}（拒绝写入）")
        return self._catalog[name]

    def _validate_labels(self, defn: MetricDefinition, labels: Any) -> tuple[tuple[str, str], ...]:
        if labels is None:
            return ()
        if isinstance(labels, (str, bytes)) or not isinstance(labels, Mapping):
            raise InvariantViolation("METRIC_INVALID_LABEL", "labels 必须是 {键: 值} 映射")
        normalized: list[tuple[str, str]] = []
        seen: set[str] = set()
        for key, value in labels.items():
            if not isinstance(key, str) or not _LABEL_KEY_RE.match(key):
                raise InvariantViolation("METRIC_INVALID_LABEL", f"标签键 {key!r} 不符合 {LABEL_KEY_PATTERN}")
            if key in FORBIDDEN_LABEL_KEYS:
                raise InvariantViolation(
                    "METRIC_HIGH_CARDINALITY_LABEL",
                    f"标签键 {key!r} 属于高基数/敏感标签黑名单（禁 user_id/job_id/raw_prompt 等），拒绝写入 {defn.name}",
                )
            if key not in METRIC_ALLOWED_LABEL_KEYS:
                raise InvariantViolation(
                    "METRIC_LABEL_NOT_ALLOWED", f"标签键 {key!r} 不在全局标签白名单内，拒绝写入 {defn.name}"
                )
            if key not in defn.allowed_labels:
                raise InvariantViolation(
                    "METRIC_LABEL_NOT_ALLOWED",
                    f"标签键 {key!r} 未在指标 {defn.name} 的标签白名单 {defn.allowed_labels} 内，拒绝写入",
                )
            if key in seen:
                raise InvariantViolation("METRIC_INVALID_LABEL", f"标签键重复：{key!r}")
            seen.add(key)
            if not isinstance(value, str) or not _LABEL_VALUE_RE.match(value):
                raise InvariantViolation(
                    "METRIC_INVALID_LABEL", f"标签 {key!r} 的值必须匹配 {LABEL_VALUE_PATTERN}，收到 {value!r}"
                )
            if detect_plaintext_secret(value) is not None:
                raise InvariantViolation(
                    "PLAINTEXT_SECRET_REJECTED", f"标签 {key!r} 的值疑似明文密钥/令牌，拒绝写入指标"
                )
            normalized.append((key, value))
        return tuple(sorted(normalized))

    def record(self, name: str, value: float, *, labels: Mapping[str, str] | None = None) -> MetricSample:
        """写入一条样本（按目录声明的 kind 校验数值；标签严格按白名单校验）。"""
        defn = self._definition(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
            raise InvariantViolation("METRIC_INVALID_VALUE", f"{name} 的 value 必须是有限数值，收到 {value!r}")
        val = float(value)
        if val < 0 and defn.kind in (METRIC_KIND_COUNTER, METRIC_KIND_HISTOGRAM):
            raise InvariantViolation("METRIC_INVALID_VALUE", f"{defn.kind} {name} 的增量/观测不得为负，收到 {val!r}")
        if defn.kind == METRIC_KIND_GAUGE and defn.unit == "ratio" and not (0.0 <= val <= 1.0):
            raise InvariantViolation("METRIC_INVALID_VALUE", f"ratio 指标 {name} 必须在 [0, 1] 内，收到 {val!r}")
        norm_labels = self._validate_labels(defn, labels)
        ts = self._now()
        sample = MetricSample(
            name=defn.name,
            kind=defn.kind,
            unit=defn.unit,
            value=val,
            timestamp=ts,
            labels=norm_labels,
        )
        with self._lock:
            self._samples.append(sample)
        return sample

    def inc(self, name: str, amount: float = 1.0, *, labels: Mapping[str, str] | None = None) -> MetricSample:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_COUNTER:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不能使用 inc()（仅 counter）")
        return self.record(name, amount, labels=labels)

    def set(self, name: str, value: float, *, labels: Mapping[str, str] | None = None) -> MetricSample:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_GAUGE:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不能使用 set()（仅 gauge）")
        return self.record(name, value, labels=labels)

    def observe(self, name: str, value: float, *, labels: Mapping[str, str] | None = None) -> MetricSample:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_HISTOGRAM:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不能使用 observe()（仅 histogram）")
        return self.record(name, value, labels=labels)

    def samples(
        self,
        name: str | None = None,
        *,
        labels: Mapping[str, str] | None = None,
    ) -> tuple[MetricSample, ...]:
        if name is not None:
            defn = self._definition(name)
        else:
            defn = None
        want: tuple[tuple[str, str], ...] | None = None
        if labels is not None:
            if not isinstance(labels, Mapping):
                raise InvariantViolation("METRIC_INVALID_LABEL", "labels 必须是 {键: 值} 映射")
            want = tuple(sorted((str(k), str(v)) for k, v in labels.items()))
        with self._lock:
            out: list[MetricSample] = []
            for sample in self._samples:
                if defn is not None and sample.name != defn.name:
                    continue
                if want is not None and sample.labels != want:
                    continue
                out.append(sample)
            return tuple(out)

    def counter_value(self, name: str, *, labels: Mapping[str, str] | None = None) -> float:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_COUNTER:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不是 counter")
        return sum(s.value for s in self.samples(name, labels=labels))

    def gauge_value(self, name: str, *, labels: Mapping[str, str] | None = None) -> float | None:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_GAUGE:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不是 gauge")
        rows = self.samples(name, labels=labels)
        return rows[-1].value if rows else None

    def histogram_stats(self, name: str, *, labels: Mapping[str, str] | None = None) -> dict[str, Any]:
        defn = self._definition(name)
        if defn.kind != METRIC_KIND_HISTOGRAM:
            raise InvariantViolation("METRIC_KIND_MISMATCH", f"{name} 是 {defn.kind}，不是 histogram")
        rows = self.samples(name, labels=labels)
        if not rows:
            return {"count": 0, "sum": 0.0, "min": None, "max": None}
        values = [s.value for s in rows]
        return {"count": len(values), "sum": sum(values), "min": min(values), "max": max(values)}

    @staticmethod
    def _render_labels(labels: tuple[tuple[str, str], ...]) -> str:
        return ",".join(f"{k}={v}" for k, v in labels) or "-"

    def snapshot(self) -> dict[str, Any]:
        """汇总快照：计数总和 / 仪表最新值 / 直方图统计（纯 dict，可直接序列化）。"""
        with self._lock:
            rows = list(self._samples)
        counters: dict[str, float] = {}
        gauges: dict[str, dict[str, float]] = {}
        histograms: dict[str, dict[str, dict[str, Any]]] = {}
        for sample in rows:
            key = self._render_labels(sample.labels)
            if sample.kind == METRIC_KIND_COUNTER:
                counters[sample.name] = counters.get(sample.name, 0.0) + sample.value
            elif sample.kind == METRIC_KIND_GAUGE:
                gauges.setdefault(sample.name, {})[key] = sample.value
            else:
                bucket = histograms.setdefault(sample.name, {}).setdefault(
                    key, {"count": 0, "sum": 0.0, "min": None, "max": None}
                )
                bucket["count"] += 1
                bucket["sum"] += sample.value
                bucket["min"] = sample.value if bucket["min"] is None else min(bucket["min"], sample.value)
                bucket["max"] = sample.value if bucket["max"] is None else max(bucket["max"], sample.value)
        return {
            "sample_count": len(rows),
            "counters": counters,
            "gauges": gauges,
            "histograms": histograms,
        }

    def __len__(self) -> int:
        with self._lock:
            return len(self._samples)


# =========================================================================== #
# 3) 结构化审计：脱敏校验 / ObservabilityAuditEvent / AuditSink / Bundle
# =========================================================================== #
OBSERVABILITY_DECISIONS: tuple[str, ...] = ("allow", "deny")
DECISION_ALLOW = "allow"
DECISION_DENY = "deny"

#: 字段名黑名单：这些键名一律视为凭据类字段（即使值看起来无害也拒绝写入审计）。
SECRET_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "auth_header",
        "credential",
        "credentials",
        "private_key",
        "client_secret",
        "session_cookie",
        "cookie",
        "set_cookie",
    }
)

#: 明文密钥 / 令牌模式（命中即拒收；异常信息不回显匹配原文）。
SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("openai_style_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{16,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("bearer_header", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{6,}\b")),
    # 公开 Key 前缀最多 ais_ + 8 位；更长的 ais_xxx 视为完整密钥明文体
    ("ais_api_key", re.compile(r"\bais_[a-z0-9]{9,}\b")),
    (
        "key_value_secret",
        re.compile(r"(?i)\b(?:api[_-]?key|password|passwd|secret|token|authorization)\s*[:=]\s*\S{4,}"),
    ),
)


def detect_plaintext_secret(value: Any) -> str | None:
    """扫描字符串是否含疑似明文密钥 / token；命中返回规则名，否则 None。"""
    if not isinstance(value, str) or not value:
        return None
    for rule, pattern in SECRET_PATTERNS:
        if pattern.search(value) is not None:
            return rule
    return None


def assert_no_plaintext_secret(value: Any, *, field_name: str = "value") -> None:
    """脱敏校验：命中明文密钥模式立即抛 ``PLAINTEXT_SECRET_REJECTED``（不回显原文）。"""
    rule = detect_plaintext_secret(value)
    if rule is not None:
        raise InvariantViolation(
            "PLAINTEXT_SECRET_REJECTED",
            f"{field_name} 疑似明文密钥/令牌（规则 {rule}），拒绝写入审计/指标（原文不回显）",
        )


def _normalize_details(details: Any) -> tuple[tuple[str, str], ...]:
    if details is None:
        return ()
    if isinstance(details, Mapping):
        raw_items = list(details.items())
    elif isinstance(details, (str, bytes)) or not hasattr(details, "__iter__"):
        raise InvariantViolation("INVALID_DETAILS", "details 必须是 {键: 字符串} 映射（扁平，最多 16 项）")
    else:
        raw_items = []
        for pair in details:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise InvariantViolation("INVALID_DETAILS", f"details 条目必须是 (键, 值)，收到 {pair!r}")
            raw_items.append((pair[0], pair[1]))
    if len(raw_items) > AUDIT_DETAILS_MAX_ITEMS:
        raise InvariantViolation("INVALID_DETAILS", f"details 最多 {AUDIT_DETAILS_MAX_ITEMS} 项，收到 {len(raw_items)} 项")
    items: list[tuple[str, str]] = []
    seen: set[str] = set()
    for key, raw in raw_items:
        if not isinstance(key, str) or not _DETAIL_KEY_RE.match(key):
            # 不回显非法键原文：键位置可能被塞入密钥/令牌明文体
            raise InvariantViolation(
                "INVALID_DETAILS", f"details 键必须匹配 {DETAIL_KEY_PATTERN}（键原文不回显）"
            )
        # 键位置同样做明文密钥扫描（防 ais_xxx 形态密钥藏在 details 键名里被当成合法键）
        assert_no_plaintext_secret(key, field_name="details 键")
        if key in seen:
            raise InvariantViolation("INVALID_DETAILS", f"details 键重复：{key!r}")
        seen.add(key)
        if key in SECRET_FIELD_NAMES:
            raise InvariantViolation(
                "SECRET_FIELD_REJECTED", f"details 含凭据类字段名 {key!r}，拒绝写入审计（脱敏校验）"
            )
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise InvariantViolation(
                "INVALID_DETAILS", f"details[{key!r}] 只能是字符串或数值（布尔/嵌套结构不收）"
            )
        if isinstance(raw, float) and not math.isfinite(raw):
            raise InvariantViolation("INVALID_DETAILS", f"details[{key!r}] 不得为 NaN/inf")
        text = raw if isinstance(raw, str) else str(raw)
        if len(text) > DETAIL_VALUE_MAX_LENGTH:
            raise InvariantViolation(
                "INVALID_DETAILS", f"details[{key!r}] 长度 {len(text)} 超过上限 {DETAIL_VALUE_MAX_LENGTH}"
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            raise InvariantViolation("INVALID_DETAILS", f"details[{key!r}] 不得含控制字符")
        assert_no_plaintext_secret(text, field_name=f"details[{key!r}]")
        items.append((key, text))
    return tuple(sorted(items))


def _compute_audit_event_hash(event: "ObservabilityAuditEvent") -> str:
    payload = {
        "event_id": event.event_id,
        "sequence": event.sequence,
        "tenant_id": event.tenant_id,
        "trace_id": event.trace_id,
        "span_id": event.span_id,
        "actor_id": event.actor_id,
        "action": event.action,
        "decision": event.decision,
        "reason_code": event.reason_code,
        "occurred_at": event.occurred_at,
        "request_id": event.request_id,
        "resource_type": event.resource_type,
        "resource_id": event.resource_id,
        "details": [[k, v] for k, v in event.details],
        "prev_event_id": event.prev_event_id,
    }
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


@dataclass(frozen=True)
class ObservabilityAuditEvent:
    """不可变结构化审计事件（关联 trace_id / tenant_id / actor_id / action / decision / reason_code）。"""

    event_id: str
    sequence: int
    tenant_id: str
    trace_id: str
    span_id: str
    actor_id: str
    action: str
    decision: str
    reason_code: str
    occurred_at: str
    request_id: str
    resource_type: str
    resource_id: str
    details: tuple[tuple[str, str], ...] = ()
    prev_event_id: str | None = None
    entry_hash: str = ""

    def __post_init__(self) -> None:
        _require_id(self.event_id, "event_id")
        if isinstance(self.sequence, bool) or not isinstance(self.sequence, int) or self.sequence < 1:
            raise InvariantViolation("INVALID_AUDIT_EVENT", f"sequence 必须是 ≥1 的整数，收到 {self.sequence!r}")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if not isinstance(self.trace_id, str) or not _TRACE_ID_RE.match(self.trace_id) or _is_all_zero_hex(self.trace_id):
            raise InvariantViolation(TRACE_CODE_INVALID_TRACE_ID, f"trace_id 非法，收到 {self.trace_id!r}")
        if not isinstance(self.span_id, str) or not _SPAN_ID_RE.match(self.span_id) or _is_all_zero_hex(self.span_id):
            raise InvariantViolation(TRACE_CODE_INVALID_SPAN_ID, f"span_id 非法，收到 {self.span_id!r}")
        _require_id(self.actor_id, "actor_id")
        assert_no_plaintext_secret(self.actor_id, field_name="actor_id")
        if not isinstance(self.action, str) or not _AUDIT_ACTION_RE.match(self.action):
            raise InvariantViolation(
                "INVALID_AUDIT_ACTION", f"action 必须匹配 {AUDIT_ACTION_PATTERN}（resource:verb），收到 {self.action!r}"
            )
        if self.decision not in OBSERVABILITY_DECISIONS:
            raise InvariantViolation(
                "INVALID_AUDIT_DECISION", f"decision 必须是 {OBSERVABILITY_DECISIONS} 之一，收到 {self.decision!r}"
            )
        if not isinstance(self.reason_code, str) or not _CODE_RE.match(self.reason_code):
            raise InvariantViolation("INVALID_REASON_CODE", f"reason_code 必须匹配 {CODE_PATTERN}，收到 {self.reason_code!r}")
        _check_timestamp(self.occurred_at, "occurred_at")
        _require_id(self.request_id, "request_id")
        if self.resource_type not in AUDIT_RESOURCE_TYPES:
            raise InvariantViolation(
                "INVALID_RESOURCE_TYPE", f"resource_type 必须是 {AUDIT_RESOURCE_TYPES} 之一，收到 {self.resource_type!r}"
            )
        _require_id(self.resource_id, "resource_id")
        assert_no_plaintext_secret(self.resource_id, field_name="resource_id")
        norm_details = _normalize_details(self.details)
        object.__setattr__(self, "details", norm_details)
        if self.prev_event_id is not None:
            _require_id(self.prev_event_id, "prev_event_id")
        if self.entry_hash == "":
            object.__setattr__(self, "entry_hash", _compute_audit_event_hash(self))
        else:
            if not isinstance(self.entry_hash, str) or not _HASH_RE.match(self.entry_hash):
                raise InvariantViolation("INVALID_EVENT_HASH", "entry_hash 必须是 64 位小写十六进制")
            if self.entry_hash != _compute_audit_event_hash(self):
                raise InvariantViolation("ENTRY_HASH_MISMATCH", f"审计事件 {self.event_id} 的 entry_hash 与字段内容不一致")

    @property
    def details_dict(self) -> dict[str, str]:
        return dict(self.details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "event_id": self.event_id,
            "sequence": self.sequence,
            "tenant_id": self.tenant_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "actor_id": self.actor_id,
            "action": self.action,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "occurred_at": self.occurred_at,
            "request_id": self.request_id,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "details": dict(self.details),
            "entry_hash": self.entry_hash,
        }
        if self.prev_event_id is not None:
            out["prev_event_id"] = self.prev_event_id
        return out


class AuditSink:
    """只追加、不可变、线程安全的结构化审计沉槽（哈希链 + 脱敏校验）。"""

    def __init__(
        self,
        *,
        clock: Callable[[], str] | None = None,
        event_id_factory: Callable[[], str] | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 ISO-8601 时间字符串）")
        if event_id_factory is not None and not callable(event_id_factory):
            raise InvariantViolation("INVALID_CLOCK", "event_id_factory 必须是可调用对象")
        self._clock: Callable[[], str] = clock if clock is not None else _utc_now_iso
        self._event_id_factory: Callable[[], str] = (
            event_id_factory if event_id_factory is not None else (lambda: "evt-" + uuid.uuid4().hex[:20])
        )
        self._lock = threading.RLock()
        self._events: list[ObservabilityAuditEvent] = []
        self._by_id: dict[str, ObservabilityAuditEvent] = {}

    def _now(self) -> str:
        value = self._clock()
        _check_timestamp(value, "clock()")
        return value

    def append(
        self,
        trace: TraceContext,
        *,
        actor_id: str,
        action: str,
        decision: str,
        reason_code: str,
        resource_type: str,
        resource_id: str,
        details: Mapping[str, Any] | None = None,
    ) -> ObservabilityAuditEvent:
        """追加一条不可变审计事件；租户直接取自 trace（跨租户污染在入口即不可能）。"""
        if not isinstance(trace, TraceContext):
            raise InvariantViolation("INVALID_TRACE_CONTEXT", "审计事件必须绑定 TraceContext")
        # 先做输入与脱敏校验（在锁外完成；任何拒绝都不留痕、不改状态）
        _require_id(actor_id, "actor_id")
        if not isinstance(action, str) or not _AUDIT_ACTION_RE.match(action):
            raise InvariantViolation(
                "INVALID_AUDIT_ACTION", f"action 必须匹配 {AUDIT_ACTION_PATTERN}，收到 {action!r}"
            )
        assert_no_plaintext_secret(actor_id, field_name="actor_id")
        if decision not in OBSERVABILITY_DECISIONS:
            raise InvariantViolation(
                "INVALID_AUDIT_DECISION", f"decision 必须是 {OBSERVABILITY_DECISIONS} 之一，收到 {decision!r}"
            )
        if not isinstance(reason_code, str) or not _CODE_RE.match(reason_code):
            raise InvariantViolation("INVALID_REASON_CODE", f"reason_code 必须匹配 {CODE_PATTERN}，收到 {reason_code!r}")
        if resource_type not in AUDIT_RESOURCE_TYPES:
            raise InvariantViolation(
                "INVALID_RESOURCE_TYPE", f"resource_type 必须是 {AUDIT_RESOURCE_TYPES} 之一，收到 {resource_type!r}"
            )
        _require_id(resource_id, "resource_id")
        assert_no_plaintext_secret(resource_id, field_name="resource_id")
        norm_details = _normalize_details(details)
        occurred_at = self._now()
        with self._lock:
            for _ in range(8):
                event_id = self._event_id_factory()
                if isinstance(event_id, str) and _ID_RE.match(event_id) and event_id not in self._by_id:
                    break
            else:
                raise InvariantViolation("DUPLICATE_EVENT_ID", "event_id_factory 连续 8 次生成重复/非法 event_id")
            sequence = len(self._events) + 1
            prev_event_id = self._events[-1].event_id if self._events else None
            event = ObservabilityAuditEvent(
                event_id=event_id,
                sequence=sequence,
                tenant_id=trace.tenant_id,
                trace_id=trace.trace_id,
                span_id=trace.span_id,
                actor_id=actor_id,
                action=action,
                decision=decision,
                reason_code=reason_code,
                occurred_at=occurred_at,
                request_id=trace.request_id,
                resource_type=resource_type,
                resource_id=resource_id,
                details=norm_details,
                prev_event_id=prev_event_id,
            )
            self._events.append(event)
            self._by_id[event.event_id] = event
            return event

    def entries(
        self,
        *,
        tenant_id: str | None = None,
        trace_id: str | None = None,
        action: str | None = None,
        decision: str | None = None,
    ) -> tuple[ObservabilityAuditEvent, ...]:
        with self._lock:
            rows = list(self._events)
        if tenant_id is not None:
            rows = [e for e in rows if e.tenant_id == tenant_id]
        if trace_id is not None:
            rows = [e for e in rows if e.trace_id == trace_id]
        if action is not None:
            rows = [e for e in rows if e.action == action]
        if decision is not None:
            rows = [e for e in rows if e.decision == decision]
        return tuple(rows)

    def get(self, event_id: str) -> ObservabilityAuditEvent | None:
        _require_id(event_id, "event_id")
        with self._lock:
            return self._by_id.get(event_id)

    def count(self) -> int:
        with self._lock:
            return len(self._events)

    def verify_invariants(self) -> tuple[str, ...]:
        """复核审计链：序号连续、prev_event_id 链、哈希链、event_id 唯一、无明文密钥。"""
        with self._lock:
            rows = list(self._events)
            by_id = dict(self._by_id)
        violations: list[str] = []
        seen_ids: set[str] = set()
        prev_id: str | None = None
        if len(by_id) != len(rows):
            violations.append(f"AUDIT_INDEX_COUNT_MISMATCH:{len(by_id)}!={len(rows)}")
        for expected_seq, event in enumerate(rows, start=1):
            if by_id.get(event.event_id) is not event:
                violations.append(f"AUDIT_INDEX_MISMATCH:{event.event_id}")
            if event.event_id in seen_ids:
                violations.append(f"DUPLICATE_EVENT_ID:{event.event_id}")
            seen_ids.add(event.event_id)
            if event.sequence != expected_seq:
                violations.append(f"AUDIT_SEQUENCE_BROKEN:{event.event_id}")
            if event.prev_event_id != prev_id:
                violations.append(f"AUDIT_PREV_CHAIN_BROKEN:{event.event_id}")
            try:
                recomputed = _compute_audit_event_hash(event)
            except Exception:  # pragma: no cover - 防御性
                recomputed = ""
            if event.entry_hash != recomputed:
                violations.append(f"AUDIT_HASH_CHAIN_BROKEN:{event.event_id}")
            fields = [event.actor_id, event.action, event.reason_code, event.resource_id]
            fields.extend(v for _, v in event.details)
            for text in fields:
                if detect_plaintext_secret(text) is not None:
                    violations.append(f"AUDIT_SECRET_FOUND:{event.event_id}")
                    break
            for key, _ in event.details:
                if key in SECRET_FIELD_NAMES:
                    violations.append(f"AUDIT_SECRET_FIELD_FOUND:{event.event_id}")
                    break
                if detect_plaintext_secret(key) is not None:
                    violations.append(f"AUDIT_SECRET_FOUND:{event.event_id}")
                    break
            prev_id = event.event_id
        for event_id in by_id:
            if event_id not in seen_ids:
                violations.append(f"AUDIT_ORPHAN_INDEX:{event_id}")
        return tuple(violations)

    def __len__(self) -> int:
        return self.count()


class ObservabilityBundle:
    """结构化审计 + 指标事件汇总：持有 ``AuditSink`` 与 ``InMemoryMetricsSink``，并管 trace 透传。"""

    def __init__(
        self,
        *,
        clock: Callable[[], str] | None = None,
        token_hex: Callable[[int], str] | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise InvariantViolation("INVALID_CLOCK", "clock 必须是可调用对象（返回 ISO-8601 时间字符串）")
        self._clock: Callable[[], str] = clock if clock is not None else _utc_now_iso
        self._token_hex: Callable[[int], str] = token_hex if token_hex is not None else secrets.token_hex
        self.audit_sink = AuditSink(clock=self._clock)
        self.metrics = InMemoryMetricsSink(clock=self._clock)

    # ------------------------------ trace -------------------------------- #
    def start_trace(
        self,
        *,
        tenant_id: str,
        request_id: str | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
        parent_span_id: str | None = None,
        flags: str = "01",
    ) -> TraceContext:
        return TraceContext.new(
            tenant_id=tenant_id,
            request_id=request_id,
            trace_id=trace_id,
            span_id=span_id,
            parent_span_id=parent_span_id,
            flags=flags,
            token_hex=self._token_hex,
        )

    def child_span(self, trace: TraceContext) -> TraceContext:
        if not isinstance(trace, TraceContext):
            raise InvariantViolation("INVALID_TRACE_CONTEXT", "child_span 需要 TraceContext")
        return trace.child(token_hex=self._token_hex)

    def resume_trace(self, traceparent: str, *, tenant_id: str, request_id: str | None = None) -> TraceContext:
        return TraceContext.from_traceparent(
            traceparent, tenant_id=tenant_id, request_id=request_id, token_hex=self._token_hex
        )

    # ------------------------------ 审计 ---------------------------------- #
    def audit(
        self,
        trace: TraceContext,
        *,
        actor_id: str,
        action: str,
        decision: str,
        reason_code: str,
        resource_type: str,
        resource_id: str,
        details: Mapping[str, Any] | None = None,
    ) -> ObservabilityAuditEvent:
        """写一条结构化审计事件，并自动累计 ``ais_cloud_audit_events_total``。"""
        event = self.audit_sink.append(
            trace,
            actor_id=actor_id,
            action=action,
            decision=decision,
            reason_code=reason_code,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
        )
        self.metrics.inc(
            "ais_cloud_audit_events_total",
            1.0,
            labels={"tenant_id": event.tenant_id, "action": event.action, "decision": event.decision},
        )
        return event

    # ------------------------------ 指标 ---------------------------------- #
    def record_metric(
        self,
        name: str,
        value: float,
        *,
        trace: TraceContext | None = None,
        labels: Mapping[str, str] | None = None,
    ) -> MetricSample:
        """写指标样本；给了 trace 时自动绑定 tenant_id 标签并拒绝跨租户标签污染。"""
        resolved: dict[str, str] = dict(labels or {})
        if trace is not None:
            if not isinstance(trace, TraceContext):
                raise InvariantViolation("INVALID_TRACE_CONTEXT", "trace 必须是 TraceContext 或 None")
            defn = self.metrics.catalog.get(name)
            if defn is not None and "tenant_id" in defn.allowed_labels:
                if "tenant_id" in resolved:
                    trace.assert_tenant(resolved["tenant_id"])
                else:
                    resolved["tenant_id"] = trace.tenant_id
        return self.metrics.record(name, value, labels=resolved)

    def events(
        self,
        *,
        tenant_id: str | None = None,
        trace_id: str | None = None,
        action: str | None = None,
        decision: str | None = None,
    ) -> tuple[ObservabilityAuditEvent, ...]:
        return self.audit_sink.entries(tenant_id=tenant_id, trace_id=trace_id, action=action, decision=decision)

    def samples(
        self, name: str | None = None, *, labels: Mapping[str, str] | None = None
    ) -> tuple[MetricSample, ...]:
        return self.metrics.samples(name, labels=labels)

    def snapshot(self) -> dict[str, Any]:
        """事件汇总 + 指标汇总（可直接序列化的纯 dict）。"""
        events = self.audit_sink.entries()
        by_tenant: dict[str, int] = {}
        by_action: dict[str, int] = {}
        by_decision: dict[str, int] = {"allow": 0, "deny": 0}
        for event in events:
            by_tenant[event.tenant_id] = by_tenant.get(event.tenant_id, 0) + 1
            by_action[event.action] = by_action.get(event.action, 0) + 1
            by_decision[event.decision] = by_decision.get(event.decision, 0) + 1
        return {
            "audit_events": {
                "total": len(events),
                "by_tenant": dict(sorted(by_tenant.items())),
                "by_action": dict(sorted(by_action.items())),
                "by_decision": by_decision,
            },
            "metrics": self.metrics.snapshot(),
        }

    def verify_invariants(self) -> tuple[str, ...]:
        violations = list(self.audit_sink.verify_invariants())
        with self.metrics._lock:  # noqa: SLF001 - 同包内复核全部样本的标签与数值
            rows = list(self.metrics._samples)
        catalog = self.metrics.catalog
        for sample in rows:
            defn = catalog.get(sample.name)
            if defn is None:
                violations.append(f"METRIC_UNKNOWN:{sample.name}")
                continue
            for key, _ in sample.labels:
                if key in FORBIDDEN_LABEL_KEYS:
                    violations.append(f"METRIC_FORBIDDEN_LABEL:{sample.name}:{key}")
                elif key not in defn.allowed_labels:
                    violations.append(f"METRIC_LABEL_NOT_ALLOWED:{sample.name}:{key}")
        return tuple(violations)

    def __repr__(self) -> str:  # pragma: no cover - 调试显示
        return f"ObservabilityBundle(events={len(self.audit_sink)}, metrics={len(self.metrics)})"


# =========================================================================== #
# v1.2 增补 Schema 辅助（本地文件读取，无网络）
# =========================================================================== #
def cloud_contract_v1_2_schema_path() -> Path:
    return Path(__file__).resolve().parents[2] / CLOUD_CONTRACT_V1_2_SCHEMA_RELPATH


def load_cloud_contract_v1_2_schema() -> dict[str, Any]:
    path = cloud_contract_v1_2_schema_path()
    if not path.exists():
        raise InvariantViolation("CONTRACT_SCHEMA_MISSING", f"找不到 v1.2 云端契约 Schema：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def contract_v1_2_envelope(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind not in CONTRACT_V1_2_KINDS:
        raise InvariantViolation(
            "UNKNOWN_CONTRACT_KIND", f"未知 v1.2 契约 kind {kind!r}；允许 {sorted(CONTRACT_V1_2_KINDS)}"
        )
    return {"schema_version": CLOUD_CONTRACT_V1_2_VERSION, "kind": kind, "payload": dict(payload)}


def validate_cloud_v1_2_document(
    kind: str, payload: Mapping[str, Any], schema: dict[str, Any] | None = None
) -> list[str]:
    """用本地轻量 JSON Schema 校验器检查 v1.2 信封 + payload；返回错误列表（空 = 通过）。"""
    from ais.spec.schema import lightweight_validate  # 本地纯函数，无网络

    schema = schema or load_cloud_contract_v1_2_schema()
    envelope = contract_v1_2_envelope(kind, payload)
    return lightweight_validate(envelope, schema, schema, "$")


__all__ = [
    "AUDIT_RESOURCE_TYPES",
    "AUDIT_DETAILS_MAX_ITEMS",
    "AuditSink",
    "CLOUD_CONTRACT_V1_2_SCHEMA_RELPATH",
    "CLOUD_CONTRACT_V1_2_VERSION",
    "CONTRACT_V1_2_KINDS",
    "DECISION_ALLOW",
    "DECISION_DENY",
    "DETAIL_KEY_PATTERN",
    "EVENT_HASH_PATTERN",
    "FORBIDDEN_LABEL_KEYS",
    "InMemoryMetricsSink",
    "LABEL_KEY_PATTERN",
    "LABEL_VALUE_PATTERN",
    "METRICS_CATALOG",
    "METRIC_ALLOWED_LABEL_KEYS",
    "METRIC_KINDS",
    "METRIC_KIND_COUNTER",
    "METRIC_KIND_GAUGE",
    "METRIC_KIND_HISTOGRAM",
    "METRIC_NAME_PATTERN",
    "METRIC_UNITS",
    "MetricDefinition",
    "MetricSample",
    "OBSERVABILITY_DECISIONS",
    "OBS_ERROR_CODES",
    "ObservabilityAuditEvent",
    "ObservabilityBundle",
    "SECRET_FIELD_NAMES",
    "SECRET_PATTERNS",
    "SPAN_ID_PATTERN",
    "TRACEPARENT_PATTERN",
    "TRACE_FLAGS_PATTERN",
    "TRACE_ID_PATTERN",
    "TRACE_VERSION",
    "TraceContext",
    "TraceParent",
    "TRACE_ERROR_CODES",
    "assert_no_plaintext_secret",
    "assert_trace_continuation",
    "cloud_contract_v1_2_schema_path",
    "contract_v1_2_envelope",
    "detect_plaintext_secret",
    "is_valid_traceparent",
    "load_cloud_contract_v1_2_schema",
    "parse_traceparent",
    "validate_cloud_v1_2_document",
]
