"""Phase 5 第一棒：多用户云端化架构蓝图 —— 纯契约 / 数据模型草案包（Draft only）。

⚠️ **只做蓝图，绝不真上云**：本包是纯 stdlib / ``dataclasses`` / 确定性校验的
**契约草案**，**零外部服务、零域名、零付款、零真实密钥、零部署命令**；
不启任何网络连接、不读写数据库 / 对象存储、不修改 ``ais/server.py`` 默认行为。

模块一览
--------
* ``ais.cloud.models``   —— ``Tenant`` / ``Principal`` / ``Role`` / ``Permission`` /
  ``ApiKey`` / ``QuotaPlan`` / ``QuotaLedgerEntry`` / ``UsageState`` / ``CloudJob`` /
  ``CloudJobStatus`` / ``ALLOWED_JOB_TRANSITIONS`` / ``AuditEvent`` + 强不变量 +
  契约 Schema 校验辅助。
* ``ais.cloud.rbac``     —— 纯函数 ``authorize(principal, action, resource_tenant_id)``
  → ``AuthDecision``（严格默认拒绝 / fail-closed；跨租户即刻 ``CROSS_TENANT_DENIED``）。
* ``ais.cloud.metering`` —— 纯函数 ``check_and_reserve_quota(plan, current_usage,
  requested, idempotency_key)`` → ``QuotaDecision``（幂等防重扣；80% 软告警；
  100% 硬拒 ``429 QUOTA_EXCEEDED``；绝不默认超额扣费；不允许负余额）。

配套文档与 Schema
------------------
* ``docs/PHASE5_CLOUD_BLUEPRINT.md``（六章：租户隔离 / 账号权限 / 配额计费 /
  队列存储 / 部署拓扑与成本估算 / 威胁模型与迁移路径）
* ``docs/schema/cloud_contract.v1.schema.json``（Draft 2020-12 风格纯契约 Schema）
* ``tests/unit/test_phase5_cloud_blueprint.py``（零外部网络调用的确定性单测）
"""

from __future__ import annotations

from ais.cloud.metering import (
    HARD_LIMIT_THRESHOLD,
    QUOTA_CODES,
    QUOTA_EXCEEDED,
    QUOTA_HTTP_STATUS,
    QUOTA_IDEMPOTENCY_CONFLICT,
    QUOTA_IDEMPOTENCY_REPLAY,
    QUOTA_OK,
    QUOTA_SOFT_WARNING_CODE,
    SOFT_WARNING_THRESHOLD,
    QuotaDecision,
    QuotaRequest,
    check_and_reserve_quota,
)
from ais.cloud.models import (
    ALLOWED_JOB_TRANSITIONS,
    AUDIT_DECISIONS,
    AUDIT_RESOURCE_TYPES,
    CLOUD_CONTRACT_VERSION,
    CONTRACT_KINDS,
    DIM_CONCURRENT_JOBS,
    DIM_EXPORTS,
    DIM_MODEL_TOKENS,
    DIM_SANDBOX_CPU_SECONDS,
    DIM_STORAGE_GB_MONTH,
    DRAFT_PLANS,
    ID_PATTERN,
    IDEMPOTENCY_KEY_PATTERN,
    JOB_STATUSES,
    PERMISSIONS,
    PLAN_TIERS,
    QUOTA_DIMENSIONS,
    ROLE_PERMISSIONS,
    ROLES,
    TERMINAL_JOB_STATUSES,
    ApiKey,
    AuditEvent,
    CloudContractError,
    CloudJob,
    CloudJobStatus,
    CrossTenantAccessError,
    InvariantViolation,
    InvalidJobTransition,
    Permission,
    Principal,
    QuotaLedgerEntry,
    QuotaPlan,
    Role,
    Tenant,
    UsageState,
    assert_same_tenant,
    cloud_contract_schema_path,
    contract_envelope,
    load_cloud_contract_schema,
    object_prefix,
    validate_cloud_document,
)
from ais.cloud.rbac import (
    AUTH_ALLOWED,
    AUTH_CODES,
    AUTH_CROSS_TENANT_DENIED,
    AUTH_INVALID_PRINCIPAL,
    AUTH_INVALID_RESOURCE,
    AUTH_PROJECT_ACL_DENIED,
    AUTH_PROJECT_ID_REQUIRED,
    AUTH_PRINCIPAL_REVOKED,
    AUTH_RESOURCE_TENANT_REQUIRED,
    AUTH_ROLE_DENIED,
    AUTH_SCOPE_DENIED,
    AUTH_UNKNOWN_ACTION,
    PROJECT_SCOPED_PERMISSIONS,
    AuthDecision,
    authorize,
    permission_matrix,
)

__all__ = [
    "ALLOWED_JOB_TRANSITIONS",
    "AUDIT_DECISIONS",
    "AUDIT_RESOURCE_TYPES",
    "AUTH_ALLOWED",
    "AUTH_CODES",
    "AUTH_CROSS_TENANT_DENIED",
    "AUTH_INVALID_PRINCIPAL",
    "AUTH_INVALID_RESOURCE",
    "AUTH_PROJECT_ACL_DENIED",
    "AUTH_PROJECT_ID_REQUIRED",
    "AUTH_PRINCIPAL_REVOKED",
    "AUTH_RESOURCE_TENANT_REQUIRED",
    "AUTH_ROLE_DENIED",
    "AUTH_SCOPE_DENIED",
    "AUTH_UNKNOWN_ACTION",
    "ApiKey",
    "AuditEvent",
    "AuthDecision",
    "CLOUD_CONTRACT_VERSION",
    "CONTRACT_KINDS",
    "CloudContractError",
    "CloudJob",
    "CloudJobStatus",
    "CrossTenantAccessError",
    "DIM_CONCURRENT_JOBS",
    "DIM_EXPORTS",
    "DIM_MODEL_TOKENS",
    "DIM_SANDBOX_CPU_SECONDS",
    "DIM_STORAGE_GB_MONTH",
    "DRAFT_PLANS",
    "HARD_LIMIT_THRESHOLD",
    "ID_PATTERN",
    "IDEMPOTENCY_KEY_PATTERN",
    "InvariantViolation",
    "InvalidJobTransition",
    "JOB_STATUSES",
    "PERMISSIONS",
    "PLAN_TIERS",
    "PROJECT_SCOPED_PERMISSIONS",
    "Permission",
    "Principal",
    "QUOTA_CODES",
    "QUOTA_DIMENSIONS",
    "QUOTA_EXCEEDED",
    "QUOTA_HTTP_STATUS",
    "QUOTA_IDEMPOTENCY_CONFLICT",
    "QUOTA_IDEMPOTENCY_REPLAY",
    "QUOTA_OK",
    "QUOTA_SOFT_WARNING_CODE",
    "QuotaDecision",
    "QuotaLedgerEntry",
    "QuotaPlan",
    "QuotaRequest",
    "ROLES",
    "ROLE_PERMISSIONS",
    "Role",
    "SOFT_WARNING_THRESHOLD",
    "TERMINAL_JOB_STATUSES",
    "Tenant",
    "UsageState",
    "assert_same_tenant",
    "authorize",
    "check_and_reserve_quota",
    "cloud_contract_schema_path",
    "contract_envelope",
    "load_cloud_contract_schema",
    "object_prefix",
    "permission_matrix",
    "validate_cloud_document",
]
