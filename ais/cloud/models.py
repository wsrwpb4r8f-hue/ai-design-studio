"""Phase 5 第一棒：多用户云端化 —— 纯契约 / 数据模型草案（Draft only）。

⚠️ 性质声明（必须随模块传播）
--------------------------------
* ``blueprint_only: true`` —— 本包**只是云端化架构蓝图的可执行契约草案**：
  纯 stdlib + ``dataclasses`` + 确定性校验，**不连接任何外部服务、不发任何网络请求、
  不读环境变量里的凭据、不写数据库、不启动容器**。
* **未接入** ``ais/server.py``（默认行为零改动）；不创建任何真实域名 / 账号 / 计费 /
  云资源；不包含任何部署命令。
* 所有配额数字（``DRAFT_PLANS``）都是**草案样例**，不是商业报价或承诺；成本口径见
  ``docs/PHASE5_CLOUD_BLUEPRINT.md``（公开参考估算，未签约未采购，实际以签约账单为准）。

本模块内容
----------
* 标识 / 数值强不变量：``tenant_id`` 必非空且符合安全标识符正则（防对象存储前缀
  穿越）；跨租户访问一律抛 ``CrossTenantAccessError``；余额 / 用量永不为负。
* 角色与权限：``Role``（owner / admin / editor / viewer / service_agent）与
  ``Permission``（细分动作）；角色矩阵在 ``rbac.py`` 的 ``ROLE_PERMISSIONS``。
* 账号：``Tenant``、``Principal``（含项目级 ACL ``project_ids``、API Key 作用域
  ``scopes``、吊销标记 ``revoked``）、``ApiKey``（只存前缀与元数据，绝不存明文密钥）。
* 配额：``QuotaPlan``（四档草案 Free / Pro / Team / Enterprise）、``QuotaLedgerEntry``
  （每笔预留 / 拒绝留痕，不可负余额）、``UsageState``（累计用量 + 已用幂等键账本）。
* 异步任务：``CloudJobStatus``（7 态）、``ALLOWED_JOB_TRANSITIONS``（合法转换表，其余
  一律 ``InvalidJobTransition``）、``CloudJob``（租约 / 重试上限 / 结果对象前缀校验）。
* 审计：``AuditEvent``（谁 / 何时 / 何租户 / 何资源 / 允许或拒绝）。
* 契约 Schema 校验辅助：``load_cloud_contract_schema`` / ``validate_cloud_document``，
  对应 ``docs/schema/cloud_contract.v1.schema.json``（JSON Schema Draft 2020-12 风格）。
"""

from __future__ import annotations

import json
import math
import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

# --------------------------------------------------------------------------- #
# 常量
# --------------------------------------------------------------------------- #
CLOUD_CONTRACT_VERSION = "cloud-contract.v1"
CONTRACT_SCHEMA_RELPATH = Path("docs") / "schema" / "cloud_contract.v1.schema.json"

#: 安全标识符（tenant_id / project_id / principal_id / job_id / lease_owner / ...）：
#: 小写字母或数字开头，仅小写字母 / 数字 / 下划线 / 连字符，1–63 字符。
#: 不含 ``/``、``.``、空白与控制字符 → 直接拼进对象存储前缀 ``tenants/{tenant_id}/...``
#: 或数据库 schema 名时不可能穿越目录。
ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,62}$"
_ID_RE = re.compile(ID_PATTERN)

#: 幂等键：1–128 个可打印非控制字符（不强制 ASCII，但禁控制字符与换行）。
IDEMPOTENCY_KEY_PATTERN = r"^[^\x00-\x1f\x7f]{1,128}$"
_IDEMPOTENCY_RE = re.compile(IDEMPOTENCY_KEY_PATTERN)

#: API Key 只公开不可逆前缀（如 ``ais_ab12``），完整密钥只以哈希形式服务端保存。
KEY_PREFIX_PATTERN = r"^ais_[a-z0-9]{0,8}$"
_KEY_PREFIX_RE = re.compile(KEY_PREFIX_PATTERN)

#: 审计 / 任务错误码形状（大写蛇形）。
CODE_PATTERN = r"^[A-Za-z][A-Za-z0-9_.:-]{0,63}$"
_CODE_RE = re.compile(CODE_PATTERN)

#: 审计动作形状（``resource:verb``，如 ``project:write`` / ``auth:deny``）。
AUDIT_ACTION_PATTERN = r"^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$"
_AUDIT_ACTION_RE = re.compile(AUDIT_ACTION_PATTERN)

PLAN_TIERS: tuple[str, ...] = ("free", "pro", "team", "enterprise")
TENANT_STATUSES: tuple[str, ...] = ("active", "suspended", "deleted")
PRINCIPAL_KINDS: tuple[str, ...] = ("user", "service_agent")

#: 计费 / 配额维度（与文档 §3 一致）。
DIM_SANDBOX_CPU_SECONDS = "sandbox_cpu_seconds"
DIM_MODEL_TOKENS = "model_tokens"  # VLM + LLM token 合计
DIM_STORAGE_GB_MONTH = "storage_gb_month"
DIM_CONCURRENT_JOBS = "concurrent_jobs"
DIM_EXPORTS = "exports"  # PDF / SVG / STEP / STL 导出次数
QUOTA_DIMENSIONS: tuple[str, ...] = (
    DIM_SANDBOX_CPU_SECONDS,
    DIM_MODEL_TOKENS,
    DIM_STORAGE_GB_MONTH,
    DIM_CONCURRENT_JOBS,
    DIM_EXPORTS,
)

EPS = 1e-9


# --------------------------------------------------------------------------- #
# 异常
# --------------------------------------------------------------------------- #
class CloudContractError(ValueError):
    """云端契约错误基类：带稳定机器码 ``code``（大写蛇形）。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


class InvariantViolation(CloudContractError):
    """强不变量被违反（输入非法、负余额、非法状态等）。"""


class CrossTenantAccessError(InvariantViolation):
    """跨租户访问被拒绝（fail-closed，永远是错误，不是警告）。"""


class InvalidJobTransition(InvariantViolation):
    """``CloudJob`` 状态机非法转换。"""


# --------------------------------------------------------------------------- #
# 角色与权限
# --------------------------------------------------------------------------- #
class Role(str, Enum):
    OWNER = "owner"
    ADMIN = "admin"
    EDITOR = "editor"
    VIEWER = "viewer"
    SERVICE_AGENT = "service_agent"

    def __str__(self) -> str:  # pragma: no cover - 仅影响显示
        return self.value


ROLES: tuple[str, ...] = tuple(r.value for r in Role)


class Permission(str, Enum):
    TENANT_READ = "tenant:read"
    TENANT_MANAGE = "tenant:manage"  # 改名 / 删除租户 / 转移所有权
    MEMBER_INVITE = "member:invite"
    MEMBER_MANAGE = "member:manage"  # 改角色 / 移除成员
    PROJECT_CREATE = "project:create"
    PROJECT_READ = "project:read"
    PROJECT_WRITE = "project:write"
    PROJECT_DELETE = "project:delete"
    JOB_SUBMIT = "job:submit"
    JOB_READ = "job:read"
    JOB_CANCEL = "job:cancel"
    ARTIFACT_READ = "artifact:read"
    ARTIFACT_EXPORT = "artifact:export"
    APIKEY_MANAGE = "apikey:manage"
    AUDIT_READ = "audit:read"
    BILLING_READ = "billing:read"
    BILLING_MANAGE = "billing:manage"

    def __str__(self) -> str:  # pragma: no cover - 仅影响显示
        return self.value


PERMISSIONS: tuple[str, ...] = tuple(p.value for p in Permission)

#: 角色矩阵（唯一真相；与 docs/PHASE5_CLOUD_BLUEPRINT.md §2.2 表格一一对应）。
#: owner = 全部权限；admin = 除「租户管理（删除/转移）」与「计费管理」外的全部；
#: editor = 项目创建/读写 + 提交/读/取消任务 + 读/导出产物；viewer = 只读；
#: service_agent = 受 API Key scopes 进一步收窄的项目读 / 任务提交·读 / 产物读。
ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.OWNER: frozenset(Permission),
    Role.ADMIN: frozenset(
        p for p in Permission if p not in (Permission.TENANT_MANAGE, Permission.BILLING_MANAGE)
    ),
    Role.EDITOR: frozenset(
        {
            Permission.TENANT_READ,
            Permission.PROJECT_CREATE,
            Permission.PROJECT_READ,
            Permission.PROJECT_WRITE,
            Permission.JOB_SUBMIT,
            Permission.JOB_READ,
            Permission.JOB_CANCEL,
            Permission.ARTIFACT_READ,
            Permission.ARTIFACT_EXPORT,
        }
    ),
    Role.VIEWER: frozenset(
        {
            Permission.TENANT_READ,
            Permission.PROJECT_READ,
            Permission.JOB_READ,
            Permission.ARTIFACT_READ,
        }
    ),
    Role.SERVICE_AGENT: frozenset(
        {
            Permission.PROJECT_READ,
            Permission.JOB_SUBMIT,
            Permission.JOB_READ,
            Permission.ARTIFACT_READ,
        }
    ),
}


# --------------------------------------------------------------------------- #
# 基础校验器
# --------------------------------------------------------------------------- #
def _coerce_enum(enum_cls, value: Any, code: str, field_name: str):
    if isinstance(value, enum_cls):
        return value
    if isinstance(value, str):
        try:
            return enum_cls(value)
        except ValueError:
            pass
    allowed = [m.value for m in enum_cls]
    raise InvariantViolation(code, f"{field_name} 必须是 {allowed} 之一，收到 {value!r}")


def _require_id(value: Any, field_name: str, code: str = "INVALID_IDENTIFIER") -> str:
    if not isinstance(value, str) or not value:
        raise InvariantViolation(code, f"{field_name} 必非空，收到 {value!r}")
    if not _ID_RE.match(value):
        raise InvariantViolation(code, f"{field_name}={value!r} 不符合安全标识符正则 {ID_PATTERN}")
    return value


def _require_nonempty_text(value: Any, field_name: str, *, max_length: int, code: str = "INVALID_TEXT") -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvariantViolation(code, f"{field_name} 必非空，收到 {value!r}")
    if len(value) > max_length:
        raise InvariantViolation(code, f"{field_name} 长度 {len(value)} 超过上限 {max_length}")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise InvariantViolation(code, f"{field_name} 不得含控制字符")
    return value


def _require_idempotency_key(value: Any) -> str:
    if not isinstance(value, str) or not _IDEMPOTENCY_RE.match(value):
        raise InvariantViolation(
            "INVALID_IDEMPOTENCY_KEY",
            f"idempotency_key 必须是 1–128 个非控制字符，收到 {value!r}",
        )
    return value


def _require_number(
    value: Any,
    field_name: str,
    *,
    code: str = "INVALID_NUMBER",
    allow_zero: bool = True,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InvariantViolation(code, f"{field_name} 必须是有限数值，收到 {value!r}")
    num = float(value)
    if not math.isfinite(num):
        raise InvariantViolation(code, f"{field_name} 必须是有限数值（禁 NaN / inf），收到 {value!r}")
    if strictly_positive and num <= 0:
        raise InvariantViolation(code, f"{field_name} 必须 > 0，收到 {value!r}")
    if not allow_zero and num < 0:
        raise InvariantViolation(code, f"{field_name} 不得为负，收到 {value!r}")
    if num < 0:
        raise InvariantViolation("NEGATIVE_BALANCE", f"{field_name} 不得为负（不允许负余额），收到 {value!r}")
    return num


def _require_nonneg(value: Any, field_name: str, code: str = "INVALID_NUMBER") -> float:
    return _require_number(value, field_name, code=code, allow_zero=True, strictly_positive=False)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_iso_text(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or len(value) < 10:
        raise InvariantViolation("INVALID_TIMESTAMP", f"{field_name} 必须是 ISO-8601 字符串，收到 {value!r}")
    return value


def _coerce_permission_set(values: Any, field_name: str) -> frozenset[str]:
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        raise InvariantViolation("INVALID_SCOPE", f"{field_name} 必须是权限值集合，收到 {values!r}")
    out: set[str] = set()
    for raw in values:
        perm = _coerce_enum(Permission, raw, "INVALID_SCOPE", field_name)
        out.add(perm.value)
    return frozenset(out)


def _coerce_id_set(values: Any, field_name: str) -> frozenset[str]:
    if isinstance(values, (str, bytes)) or not hasattr(values, "__iter__"):
        raise InvariantViolation("INVALID_IDENTIFIER", f"{field_name} 必须是项目 id 集合，收到 {values!r}")
    return frozenset(_require_id(v, f"{field_name}[]") for v in values)


def object_prefix(tenant_id: str, project_id: str) -> str:
    """对象存储强制前缀：``tenants/{tenant_id}/projects/{project_id}/``。"""
    _require_id(tenant_id, "tenant_id", code="INVALID_TENANT_ID")
    _require_id(project_id, "project_id")
    return f"tenants/{tenant_id}/projects/{project_id}/"


def assert_same_tenant(left_tenant_id: str, right_tenant_id: str) -> None:
    """租户一致性断言：不同即抛 ``CrossTenantAccessError``（fail-closed）。"""
    _require_id(left_tenant_id, "tenant_id", code="INVALID_TENANT_ID")
    _require_id(right_tenant_id, "tenant_id", code="INVALID_TENANT_ID")
    if left_tenant_id != right_tenant_id:
        raise CrossTenantAccessError(
            "CROSS_TENANT_DENIED",
            f"禁止跨租户访问：{left_tenant_id!r} != {right_tenant_id!r}",
        )


# --------------------------------------------------------------------------- #
# Tenant
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    name: str
    plan_tier: str = "free"
    status: str = "active"
    created_at: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_nonempty_text(self.name, "name", max_length=120)
        if self.plan_tier not in PLAN_TIERS:
            raise InvariantViolation("INVALID_PLAN_TIER", f"plan_tier 必须是 {PLAN_TIERS} 之一，收到 {self.plan_tier!r}")
        if self.status not in TENANT_STATUSES:
            raise InvariantViolation("INVALID_TENANT_STATUS", f"status 必须是 {TENANT_STATUSES} 之一，收到 {self.status!r}")
        if self.created_at is not None:
            _check_iso_text(self.created_at, "created_at")

    def assert_active(self) -> "Tenant":
        if self.status != "active":
            raise InvariantViolation("TENANT_NOT_ACTIVE", f"租户 {self.tenant_id} 状态为 {self.status!r}，拒绝操作")
        return self

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "name": self.name,
            "plan_tier": self.plan_tier,
            "status": self.status,
        }
        if self.created_at is not None:
            out["created_at"] = self.created_at
        return out


# --------------------------------------------------------------------------- #
# Principal / ApiKey
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Principal:
    """调用主体（用户或服务代理）。

    * ``project_ids is None`` → 租户内全项目有效；非 None（含空集）→ 项目级 ACL 白名单，
      只能访问列出的 ``project_id``；空集表示没有任何项目权限（fail-closed）。
    * ``scopes is not None`` → API Key 作用域交集：只允许 ``scopes`` 内的动作；
      ``service_agent`` 强制要求显式 ``scopes``（不得为 None）。
    * ``revoked=True`` → 所有请求一律拒绝（``PRINCIPAL_REVOKED``）。
    """

    principal_id: str
    tenant_id: str
    role: Role
    kind: str = "user"
    project_ids: frozenset[str] | None = None
    scopes: frozenset[str] | None = None
    revoked: bool = False
    api_key_id: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.principal_id, "principal_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        role = _coerce_enum(Role, self.role, "INVALID_ROLE", "role")
        object.__setattr__(self, "role", role)
        if self.kind not in PRINCIPAL_KINDS:
            raise InvariantViolation("INVALID_PRINCIPAL_KIND", f"kind 必须是 {PRINCIPAL_KINDS} 之一，收到 {self.kind!r}")
        if (role is Role.SERVICE_AGENT) != (self.kind == "service_agent"):
            raise InvariantViolation(
                "ROLE_KIND_MISMATCH",
                f"role={role.value!r} 与 kind={self.kind!r} 不一致（service_agent 角色必须配 service_agent 主体，反之亦然）",
            )
        if self.kind == "service_agent" and self.scopes is None:
            raise InvariantViolation("SCOPES_REQUIRED", "service_agent 主体必须显式声明 scopes（fail-closed，无可执行动作）")
        if self.scopes is not None:
            object.__setattr__(self, "scopes", _coerce_permission_set(self.scopes, "scopes"))
        if self.project_ids is not None:
            object.__setattr__(self, "project_ids", _coerce_id_set(self.project_ids, "project_ids"))
        if not isinstance(self.revoked, bool):
            raise InvariantViolation("INVALID_REVOKED_FLAG", "revoked 必须是 bool")
        if self.api_key_id is not None:
            _require_id(self.api_key_id, "api_key_id")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "role": self.role.value,
            "kind": self.kind,
            "revoked": self.revoked,
        }
        if self.project_ids is not None:
            out["project_ids"] = sorted(self.project_ids)
        if self.scopes is not None:
            out["scopes"] = sorted(self.scopes)
        if self.api_key_id is not None:
            out["api_key_id"] = self.api_key_id
        return out


@dataclass(frozen=True)
class ApiKey:
    """API Key 元数据（**绝不含明文密钥**；服务端只保存哈希）。

    ``scopes`` 是作用域白名单（必须非空集合的子集语义由授权层交集执行；空集 = 无权限）。
    ``revoked=True`` 的 Key 不可用，且其对应 Principal 必须同步标 ``revoked=True``。
    """

    key_id: str
    tenant_id: str
    principal_id: str
    scopes: frozenset[str]
    revoked: bool = False
    key_prefix: str = "ais_"
    created_at: str | None = None
    revoked_at: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.key_id, "key_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.principal_id, "principal_id")
        object.__setattr__(self, "scopes", _coerce_permission_set(self.scopes, "scopes"))
        if not isinstance(self.revoked, bool):
            raise InvariantViolation("INVALID_REVOKED_FLAG", "revoked 必须是 bool")
        if not isinstance(self.key_prefix, str) or not _KEY_PREFIX_RE.match(self.key_prefix):
            raise InvariantViolation("INVALID_KEY_PREFIX", f"key_prefix 必须匹配 {KEY_PREFIX_PATTERN}，收到 {self.key_prefix!r}")
        if self.created_at is not None:
            _check_iso_text(self.created_at, "created_at")
        if self.revoked_at is not None:
            _check_iso_text(self.revoked_at, "revoked_at")
        if self.revoked and self.revoked_at is None:
            raise InvariantViolation("REVOKED_AT_REQUIRED", "revoked=True 时必须记录 revoked_at")
        if not self.revoked and self.revoked_at is not None:
            raise InvariantViolation("INCONSISTENT_REVOCATION", "未吊销的 Key 不得带 revoked_at")

    def revoke(self, revoked_at: str | None = None) -> "ApiKey":
        if self.revoked:
            return self
        return replace(self, revoked=True, revoked_at=revoked_at or _utc_now_iso())

    def assert_usable(self) -> "ApiKey":
        if self.revoked:
            raise InvariantViolation("API_KEY_REVOKED", f"API Key {self.key_id} 已吊销")
        return self

    def to_principal(self, role: Role | str | None = None) -> Principal:
        """构造带作用域与吊销状态的 Principal（service_agent 用）。"""
        self.assert_usable()
        return Principal(
            principal_id=self.principal_id,
            tenant_id=self.tenant_id,
            role=Role.SERVICE_AGENT if role is None else role,
            kind="service_agent",
            scopes=self.scopes,
            revoked=False,
            api_key_id=self.key_id,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "key_id": self.key_id,
            "tenant_id": self.tenant_id,
            "principal_id": self.principal_id,
            "scopes": sorted(self.scopes),
            "revoked": self.revoked,
            "key_prefix": self.key_prefix,
        }
        if self.created_at is not None:
            out["created_at"] = self.created_at
        if self.revoked_at is not None:
            out["revoked_at"] = self.revoked_at
        return out


# --------------------------------------------------------------------------- #
# 配额：QuotaPlan / QuotaLedgerEntry / UsageState
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class QuotaPlan:
    """配额套餐（纯数据；四档草案见 ``DRAFT_PLANS``）。"""

    tier: str
    limits: Mapping[str, float]
    description: str = ""

    def __post_init__(self) -> None:
        if self.tier not in PLAN_TIERS:
            raise InvariantViolation("INVALID_PLAN_TIER", f"tier 必须是 {PLAN_TIERS} 之一，收到 {self.tier!r}")
        if not isinstance(self.limits, Mapping):
            raise InvariantViolation("INVALID_PLAN", "limits 必须是 {维度: 上限} 映射")
        keys = set(self.limits.keys())
        unknown = keys - set(QUOTA_DIMENSIONS)
        if unknown:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"limits 含未知计费维度 {sorted(unknown)}")
        missing = set(QUOTA_DIMENSIONS) - keys
        if missing:
            raise InvariantViolation("INCOMPLETE_PLAN", f"limits 缺少维度 {sorted(missing)}（缺省不得视为无限，fail-closed）")
        normalized: dict[str, float] = {}
        for dim in QUOTA_DIMENSIONS:
            normalized[dim] = _require_number(
                self.limits[dim], f"limits.{dim}", code="INVALID_PLAN_LIMIT", strictly_positive=True
            )
        object.__setattr__(self, "limits", normalized)
        if not isinstance(self.description, str):
            raise InvariantViolation("INVALID_PLAN", "description 必须是字符串")

    def limit_for(self, dimension: str) -> float:
        if dimension not in self.limits:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {dimension!r}")
        return self.limits[dimension]

    def with_limits(self, **overrides: float) -> "QuotaPlan":
        merged = dict(self.limits)
        for k, v in overrides.items():
            if k not in QUOTA_DIMENSIONS:
                raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {k!r}")
            merged[k] = v
        return QuotaPlan(tier=self.tier, limits=merged, description=self.description)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "limits": {dim: self.limits[dim] for dim in QUOTA_DIMENSIONS},
            "description": self.description,
        }


#: 四档套餐**草案**（非商业报价、非承诺；数字只为契约测试与文档对齐）。
DRAFT_PLANS: dict[str, QuotaPlan] = {
    "free": QuotaPlan(
        tier="free",
        limits={
            DIM_SANDBOX_CPU_SECONDS: 600,
            DIM_MODEL_TOKENS: 50_000,
            DIM_STORAGE_GB_MONTH: 0.5,
            DIM_CONCURRENT_JOBS: 1,
            DIM_EXPORTS: 20,
        },
        description="Free 草案：个人试用；并发 1；不承诺 SLA。",
    ),
    "pro": QuotaPlan(
        tier="pro",
        limits={
            DIM_SANDBOX_CPU_SECONDS: 20_000,
            DIM_MODEL_TOKENS: 2_000_000,
            DIM_STORAGE_GB_MONTH: 20,
            DIM_CONCURRENT_JOBS: 3,
            DIM_EXPORTS: 500,
        },
        description="Pro 草案：个人 / 小团队；月度配额 + 软告警。",
    ),
    "team": QuotaPlan(
        tier="team",
        limits={
            DIM_SANDBOX_CPU_SECONDS: 200_000,
            DIM_MODEL_TOKENS: 20_000_000,
            DIM_STORAGE_GB_MONTH: 200,
            DIM_CONCURRENT_JOBS: 10,
            DIM_EXPORTS: 5_000,
        },
        description="Team 草案：10–50 人团队；项目级 ACL + 审计。",
    ),
    "enterprise": QuotaPlan(
        tier="enterprise",
        limits={
            DIM_SANDBOX_CPU_SECONDS: 2_000_000,
            DIM_MODEL_TOKENS: 200_000_000,
            DIM_STORAGE_GB_MONTH: 2_000,
            DIM_CONCURRENT_JOBS: 50,
            DIM_EXPORTS: 100_000,
        },
        description="Enterprise 草案：合同谈判上限、可单独覆写；强隔离档。",
    ),
}


@dataclass(frozen=True)
class QuotaLedgerEntry:
    """配额账本条目：每笔预留 / 拒绝一条，带幂等键；余额永不为负。"""

    entry_id: str
    tenant_id: str
    plan_tier: str
    dimension: str
    amount: float
    used_before: float
    used_after: float
    outcome: str  # "reserved" | "rejected"
    code: str  # "OK" | "QUOTA_EXCEEDED"
    idempotency_key: str
    created_at: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.entry_id, "entry_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if self.plan_tier not in PLAN_TIERS:
            raise InvariantViolation("INVALID_PLAN_TIER", f"plan_tier 必须是 {PLAN_TIERS} 之一，收到 {self.plan_tier!r}")
        if self.dimension not in QUOTA_DIMENSIONS:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {self.dimension!r}")
        amount = _require_number(self.amount, "amount", strictly_positive=True)
        used_before = _require_nonneg(self.used_before, "used_before")
        used_after = _require_nonneg(self.used_after, "used_after")
        object.__setattr__(self, "amount", amount)
        object.__setattr__(self, "used_before", used_before)
        object.__setattr__(self, "used_after", used_after)
        if self.outcome not in ("reserved", "rejected"):
            raise InvariantViolation("INVALID_LEDGER_OUTCOME", f"outcome 必须是 reserved / rejected，收到 {self.outcome!r}")
        if self.outcome == "reserved":
            if self.code != "OK":
                raise InvariantViolation("INCONSISTENT_LEDGER_ENTRY", "outcome=reserved 必须 code=OK")
            if abs(used_after - (used_before + amount)) > 1e-6:
                raise InvariantViolation(
                    "INCONSISTENT_LEDGER_ENTRY",
                    f"outcome=reserved 必须满足 used_after == used_before + amount（{used_before} + {amount} != {used_after}）",
                )
        else:
            if self.code != "QUOTA_EXCEEDED":
                raise InvariantViolation("INCONSISTENT_LEDGER_ENTRY", "outcome=rejected 必须 code=QUOTA_EXCEEDED")
            if abs(used_after - used_before) > EPS:
                raise InvariantViolation("INCONSISTENT_LEDGER_ENTRY", "outcome=rejected 不得改变余额（used_after 必须等于 used_before）")
        _require_idempotency_key(self.idempotency_key)
        if self.created_at is not None:
            _check_iso_text(self.created_at, "created_at")

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "entry_id": self.entry_id,
            "tenant_id": self.tenant_id,
            "plan_tier": self.plan_tier,
            "dimension": self.dimension,
            "amount": self.amount,
            "used_before": self.used_before,
            "used_after": self.used_after,
            "outcome": self.outcome,
            "code": self.code,
            "idempotency_key": self.idempotency_key,
        }
        if self.created_at is not None:
            out["created_at"] = self.created_at
        return out


@dataclass(frozen=True)
class UsageState:
    """某租户的配额用量快照 + 幂等账本（不可变；用 ``apply`` 推进）。"""

    tenant_id: str
    used: Mapping[str, float] = field(default_factory=dict)
    ledger: tuple[QuotaLedgerEntry, ...] = ()

    def __post_init__(self) -> None:
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        if not isinstance(self.used, Mapping):
            raise InvariantViolation("INVALID_USAGE", "used 必须是 {维度: 已用量} 映射")
        normalized: dict[str, float] = {}
        for dim, val in self.used.items():
            if dim not in QUOTA_DIMENSIONS:
                raise InvariantViolation("UNKNOWN_DIMENSION", f"used 含未知计费维度 {dim!r}")
            normalized[dim] = _require_nonneg(val, f"used.{dim}")
        object.__setattr__(self, "used", normalized)
        ledger = tuple(self.ledger)
        for entry in ledger:
            if not isinstance(entry, QuotaLedgerEntry):
                raise InvariantViolation("INVALID_USAGE", "ledger 只能包含 QuotaLedgerEntry")
            if entry.tenant_id != self.tenant_id:
                raise CrossTenantAccessError(
                    "CROSS_TENANT_DENIED",
                    f"账本条目 {entry.entry_id} 属于租户 {entry.tenant_id!r}，不能放进租户 {self.tenant_id!r} 的用量状态",
                )
        keys = [e.idempotency_key for e in ledger]
        if len(keys) != len(set(keys)):
            raise InvariantViolation("DUPLICATE_IDEMPOTENCY_KEY", "ledger 内同一 idempotency_key 不得重复记账（防重扣）")
        object.__setattr__(self, "ledger", ledger)

    def used_for(self, dimension: str) -> float:
        if dimension not in QUOTA_DIMENSIONS:
            raise InvariantViolation("UNKNOWN_DIMENSION", f"未知计费维度 {dimension!r}")
        return float(self.used.get(dimension, 0.0))

    def apply(self, decision: "Any") -> "UsageState":
        """把一次配额决策落进新的 ``UsageState``（幂等：同一 entry_id 不重复记账）。"""
        ledger_entry = getattr(decision, "ledger_entry", None)
        decision_tenant = getattr(decision, "tenant_id", None)
        if decision_tenant is not None and decision_tenant != self.tenant_id:
            raise CrossTenantAccessError(
                "CROSS_TENANT_DENIED",
                f"决策属于租户 {decision_tenant!r}，不能应用到租户 {self.tenant_id!r} 的用量状态",
            )
        if ledger_entry is None:
            return self
        if not isinstance(ledger_entry, QuotaLedgerEntry):
            raise InvariantViolation("INVALID_USAGE", "decision.ledger_entry 必须是 QuotaLedgerEntry")
        if ledger_entry.tenant_id != self.tenant_id:
            raise CrossTenantAccessError("CROSS_TENANT_DENIED", "账本条目租户与用量状态租户不一致")
        existing = {e.idempotency_key: e for e in self.ledger}
        if ledger_entry.idempotency_key in existing:
            # 幂等重放：账本已记，不重复扣减
            return self
        used = dict(self.used)
        used[ledger_entry.dimension] = ledger_entry.used_after
        return UsageState(tenant_id=self.tenant_id, used=used, ledger=self.ledger + (ledger_entry,))


# --------------------------------------------------------------------------- #
# 异步任务状态机：CloudJobStatus / ALLOWED_JOB_TRANSITIONS / CloudJob
# --------------------------------------------------------------------------- #
class CloudJobStatus(str, Enum):
    QUEUED = "queued"
    LEASED = "leased"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELED = "canceled"
    TIMED_OUT = "timed_out"

    def __str__(self) -> str:  # pragma: no cover - 仅影响显示
        return self.value


JOB_STATUSES: tuple[str, ...] = tuple(s.value for s in CloudJobStatus)

TERMINAL_JOB_STATUSES: frozenset[CloudJobStatus] = frozenset(
    {CloudJobStatus.SUCCEEDED, CloudJobStatus.FAILED, CloudJobStatus.CANCELED, CloudJobStatus.TIMED_OUT}
)

#: 合法状态转换表（唯一真相）。表外的任何转换一律 ``InvalidJobTransition``。
ALLOWED_JOB_TRANSITIONS: dict[CloudJobStatus, frozenset[CloudJobStatus]] = {
    CloudJobStatus.QUEUED: frozenset(
        {CloudJobStatus.LEASED, CloudJobStatus.CANCELED, CloudJobStatus.TIMED_OUT}
    ),
    CloudJobStatus.LEASED: frozenset(
        {
            CloudJobStatus.RUNNING,
            CloudJobStatus.QUEUED,  # 租约过期 → 重新排队
            CloudJobStatus.CANCELED,
            CloudJobStatus.TIMED_OUT,
        }
    ),
    CloudJobStatus.RUNNING: frozenset(
        {
            CloudJobStatus.SUCCEEDED,
            CloudJobStatus.FAILED,
            CloudJobStatus.CANCELED,
            CloudJobStatus.TIMED_OUT,
        }
    ),
    CloudJobStatus.SUCCEEDED: frozenset(),
    CloudJobStatus.FAILED: frozenset(),
    CloudJobStatus.CANCELED: frozenset(),
    CloudJobStatus.TIMED_OUT: frozenset(),
}

_UNSET: Any = object()


@dataclass(frozen=True)
class CloudJob:
    """云端异步建模任务（纯数据 + 状态机不变量）。

    * ``result_ref`` 若非空，必须位于本租户本项目的对象存储前缀
      ``tenants/{tenant_id}/projects/{project_id}/`` 之下（禁跨租户引用）。
    * 进入 ``leased`` / ``running`` 必须有 ``lease_owner``；进入 ``failed`` /
      ``timed_out`` 必须有 ``error_code``；进入 ``succeeded`` 不得带 ``error_code``。
    * ``attempts`` 每次 ``queued → leased`` 加 1，且不得超过 ``max_attempts``。
    """

    job_id: str
    tenant_id: str
    project_id: str
    submitted_by: str
    idempotency_key: str
    status: CloudJobStatus = CloudJobStatus.QUEUED
    attempts: int = 0
    max_attempts: int = 3
    lease_owner: str | None = None
    error_code: str | None = None
    result_ref: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.job_id, "job_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.project_id, "project_id")
        _require_id(self.submitted_by, "submitted_by")
        _require_idempotency_key(self.idempotency_key)
        status = _coerce_enum(CloudJobStatus, self.status, "INVALID_JOB_STATUS", "status")
        object.__setattr__(self, "status", status)
        if isinstance(self.attempts, bool) or not isinstance(self.attempts, int) or self.attempts < 0:
            raise InvariantViolation("INVALID_ATTEMPTS", f"attempts 必须是非负整数，收到 {self.attempts!r}")
        if isinstance(self.max_attempts, bool) or not isinstance(self.max_attempts, int) or self.max_attempts < 1:
            raise InvariantViolation("INVALID_ATTEMPTS", f"max_attempts 必须是正整数，收到 {self.max_attempts!r}")
        if self.attempts > self.max_attempts:
            raise InvariantViolation(
                "MAX_ATTEMPTS_EXCEEDED",
                f"attempts={self.attempts} 超过 max_attempts={self.max_attempts}",
            )
        if self.lease_owner is not None:
            _require_id(self.lease_owner, "lease_owner")
        if self.error_code is not None:
            if not isinstance(self.error_code, str) or not _CODE_RE.match(self.error_code):
                raise InvariantViolation("INVALID_ERROR_CODE", f"error_code 必须匹配 {CODE_PATTERN}，收到 {self.error_code!r}")
        if self.result_ref is not None:
            prefix = object_prefix(self.tenant_id, self.project_id)
            if not isinstance(self.result_ref, str) or not self.result_ref.startswith(prefix) or len(self.result_ref) <= len(prefix):
                raise InvariantViolation(
                    "RESULT_REF_OUTSIDE_TENANT_PREFIX",
                    f"result_ref 必须位于 {prefix!r} 之下（对象存储前缀隔离），收到 {self.result_ref!r}",
                )
        if status in (CloudJobStatus.LEASED, CloudJobStatus.RUNNING) and self.lease_owner is None:
            raise InvariantViolation("LEASE_OWNER_REQUIRED", f"status={status.value} 必须带 lease_owner")
        if status in (CloudJobStatus.FAILED, CloudJobStatus.TIMED_OUT) and self.error_code is None:
            raise InvariantViolation("ERROR_CODE_REQUIRED", f"status={status.value} 必须带 error_code（诚实失败原因）")
        if status is CloudJobStatus.SUCCEEDED and self.error_code is not None:
            raise InvariantViolation("SUCCESS_WITH_ERROR_CODE", "status=succeeded 不得带 error_code")

    def can_transition(self, target: CloudJobStatus | str) -> bool:
        target_enum = _coerce_enum(CloudJobStatus, target, "INVALID_JOB_STATUS", "target")
        return target_enum in ALLOWED_JOB_TRANSITIONS[self.status]

    def transition(
        self,
        target: CloudJobStatus | str,
        *,
        lease_owner: str | None = _UNSET,
        error_code: str | None = _UNSET,
        result_ref: str | None = _UNSET,
    ) -> "CloudJob":
        """返回转换后的新 ``CloudJob``（不可变）；非法转换抛 ``InvalidJobTransition``。"""
        target_enum = _coerce_enum(CloudJobStatus, target, "INVALID_JOB_STATUS", "target")
        if target_enum not in ALLOWED_JOB_TRANSITIONS[self.status]:
            raise InvalidJobTransition(
                "INVALID_JOB_TRANSITION",
                f"非法任务状态转换：{self.status.value} -> {target_enum.value}（job {self.job_id}）",
            )
        new_attempts = self.attempts
        new_lease = self.lease_owner
        new_error = self.error_code
        new_result = self.result_ref

        if target_enum is CloudJobStatus.LEASED:
            new_attempts = self.attempts + 1
            if new_attempts > self.max_attempts:
                raise InvariantViolation(
                    "MAX_ATTEMPTS_EXCEEDED",
                    f"job {self.job_id} 已尝试 {self.attempts} 次，达到 max_attempts={self.max_attempts}，不得再租约",
                )
            if lease_owner is _UNSET or lease_owner is None:
                raise InvariantViolation("LEASE_OWNER_REQUIRED", "queued -> leased 必须提供 lease_owner")
            new_lease = lease_owner
        elif target_enum is CloudJobStatus.RUNNING:
            if lease_owner is not _UNSET and lease_owner is not None:
                new_lease = lease_owner
            if new_lease is None:
                raise InvariantViolation("LEASE_OWNER_REQUIRED", "leased -> running 必须有 lease_owner")
        elif target_enum is CloudJobStatus.QUEUED:
            # 租约过期回收：清空租约（attempts 已计数，保留）
            new_lease = None
            new_error = None
        elif target_enum is CloudJobStatus.SUCCEEDED:
            if error_code is not _UNSET and error_code is not None:
                raise InvariantViolation("SUCCESS_WITH_ERROR_CODE", "成功任务不得写 error_code")
            new_error = None
            if result_ref is not _UNSET:
                new_result = result_ref
        elif target_enum in (CloudJobStatus.FAILED, CloudJobStatus.TIMED_OUT):
            if error_code is _UNSET or error_code is None:
                raise InvariantViolation("ERROR_CODE_REQUIRED", f"进入 {target_enum.value} 必须提供 error_code")
            new_error = error_code
        elif target_enum is CloudJobStatus.CANCELED:
            # 取消：保留已有 error_code（若有），清空租约
            new_lease = None

        return replace(
            self,
            status=target_enum,
            attempts=new_attempts,
            lease_owner=new_lease,
            error_code=new_error,
            result_ref=new_result,
        )

    def assert_tenant_access(self, tenant_id: str) -> "CloudJob":
        assert_same_tenant(self.tenant_id, tenant_id)
        return self

    def assert_project_access(self, tenant_id: str, project_id: str) -> "CloudJob":
        assert_same_tenant(self.tenant_id, tenant_id)
        _require_id(project_id, "project_id")
        if project_id != self.project_id:
            raise InvariantViolation(
                "PROJECT_ACCESS_DENIED",
                f"job {self.job_id} 属于项目 {self.project_id!r}，拒绝来自项目 {project_id!r} 的访问",
            )
        return self

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "tenant_id": self.tenant_id,
            "project_id": self.project_id,
            "submitted_by": self.submitted_by,
            "idempotency_key": self.idempotency_key,
            "status": self.status.value,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
        }
        if self.lease_owner is not None:
            out["lease_owner"] = self.lease_owner
        if self.error_code is not None:
            out["error_code"] = self.error_code
        if self.result_ref is not None:
            out["result_ref"] = self.result_ref
        return out


# --------------------------------------------------------------------------- #
# 审计事件
# --------------------------------------------------------------------------- #
AUDIT_RESOURCE_TYPES: tuple[str, ...] = (
    "tenant",
    "project",
    "job",
    "artifact",
    "member",
    "api_key",
    "billing",
    "quota",
    "auth",
)
AUDIT_DECISIONS: tuple[str, ...] = ("allow", "deny")


@dataclass(frozen=True)
class AuditEvent:
    """审计日志条目：谁 / 何时 / 何租户 / 何资源 / 何动作 / 允许或拒绝。"""

    event_id: str
    tenant_id: str
    actor_principal_id: str
    action: str
    resource_type: str
    resource_id: str
    decision: str
    reason_code: str
    occurred_at: str
    request_id: str | None = None

    def __post_init__(self) -> None:
        _require_id(self.event_id, "event_id")
        _require_id(self.tenant_id, "tenant_id", code="INVALID_TENANT_ID")
        _require_id(self.actor_principal_id, "actor_principal_id")
        if not isinstance(self.action, str) or not _AUDIT_ACTION_RE.match(self.action):
            raise InvariantViolation("INVALID_AUDIT_ACTION", f"action 必须匹配 {AUDIT_ACTION_PATTERN}，收到 {self.action!r}")
        if self.resource_type not in AUDIT_RESOURCE_TYPES:
            raise InvariantViolation("INVALID_RESOURCE_TYPE", f"resource_type 必须是 {AUDIT_RESOURCE_TYPES} 之一，收到 {self.resource_type!r}")
        _require_id(self.resource_id, "resource_id")
        if self.decision not in AUDIT_DECISIONS:
            raise InvariantViolation("INVALID_AUDIT_DECISION", f"decision 必须是 {AUDIT_DECISIONS} 之一，收到 {self.decision!r}")
        if not isinstance(self.reason_code, str) or not _CODE_RE.match(self.reason_code):
            raise InvariantViolation("INVALID_REASON_CODE", f"reason_code 必须匹配 {CODE_PATTERN}，收到 {self.reason_code!r}")
        _check_iso_text(self.occurred_at, "occurred_at")
        if self.request_id is not None:
            _require_id(self.request_id, "request_id")

    @classmethod
    def new(
        cls,
        *,
        tenant_id: str,
        actor_principal_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        decision: str,
        reason_code: str,
        occurred_at: str | None = None,
        request_id: str | None = None,
    ) -> "AuditEvent":
        return cls(
            event_id=uuid.uuid4().hex[:32],
            tenant_id=tenant_id,
            actor_principal_id=actor_principal_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            decision=decision,
            reason_code=reason_code,
            occurred_at=occurred_at or _utc_now_iso(),
            request_id=request_id,
        )

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "event_id": self.event_id,
            "tenant_id": self.tenant_id,
            "actor_principal_id": self.actor_principal_id,
            "action": self.action,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "decision": self.decision,
            "reason_code": self.reason_code,
            "occurred_at": self.occurred_at,
        }
        if self.request_id is not None:
            out["request_id"] = self.request_id
        return out


# --------------------------------------------------------------------------- #
# 契约 Schema 校验辅助（本地文件读取，无网络）
# --------------------------------------------------------------------------- #
#: 契约信封 kind → JSON Schema ``$defs`` 名（与 ``cloud_contract.v1.schema.json`` 对齐）。
CONTRACT_KINDS: dict[str, str] = {
    "tenant": "Tenant",
    "principal": "Principal",
    "api_key": "ApiKey",
    "quota_plan": "QuotaPlan",
    "quota_ledger_entry": "QuotaLedgerEntry",
    "cloud_job": "CloudJob",
    "auth_decision": "AuthDecision",
    "quota_decision": "QuotaDecision",
    "quota_error_envelope": "QuotaErrorEnvelope",
    "audit_event": "AuditEvent",
}


def cloud_contract_schema_path() -> Path:
    return Path(__file__).resolve().parents[2] / CONTRACT_SCHEMA_RELPATH


def load_cloud_contract_schema() -> dict[str, Any]:
    path = cloud_contract_schema_path()
    if not path.exists():
        raise InvariantViolation("CONTRACT_SCHEMA_MISSING", f"找不到云端契约 Schema：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def contract_envelope(kind: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    if kind not in CONTRACT_KINDS:
        raise InvariantViolation("UNKNOWN_CONTRACT_KIND", f"未知契约 kind {kind!r}；允许 {sorted(CONTRACT_KINDS)}")
    return {"schema_version": CLOUD_CONTRACT_VERSION, "kind": kind, "payload": dict(payload)}


def validate_cloud_document(kind: str, payload: Mapping[str, Any], schema: dict[str, Any] | None = None) -> list[str]:
    """用本地轻量 JSON Schema 校验器检查信封 + payload；返回错误列表（空 = 通过）。"""
    from ais.spec.schema import lightweight_validate  # 本地纯函数，无网络

    schema = schema or load_cloud_contract_schema()
    envelope = contract_envelope(kind, payload)
    return lightweight_validate(envelope, schema, schema, "$")


__all__ = [
    "ALLOWED_JOB_TRANSITIONS",
    "AUDIT_DECISIONS",
    "AUDIT_RESOURCE_TYPES",
    "AUDIT_ACTION_PATTERN",
    "ApiKey",
    "AuditEvent",
    "CLOUD_CONTRACT_VERSION",
    "CODE_PATTERN",
    "CONTRACT_KINDS",
    "CONTRACT_SCHEMA_RELPATH",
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
    "EPS",
    "ID_PATTERN",
    "IDEMPOTENCY_KEY_PATTERN",
    "InvariantViolation",
    "InvalidJobTransition",
    "JOB_STATUSES",
    "KEY_PREFIX_PATTERN",
    "PERMISSIONS",
    "PLAN_TIERS",
    "PRINCIPAL_KINDS",
    "Permission",
    "Principal",
    "QUOTA_DIMENSIONS",
    "QuotaLedgerEntry",
    "ROLE_PERMISSIONS",
    "QuotaPlan",
    "ROLES",
    "Role",
    "TENANT_STATUSES",
    "TERMINAL_JOB_STATUSES",
    "Tenant",
    "UsageState",
    "assert_same_tenant",
    "cloud_contract_schema_path",
    "contract_envelope",
    "load_cloud_contract_schema",
    "object_prefix",
    "validate_cloud_document",
]
