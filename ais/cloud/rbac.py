"""Phase 5 第一棒：账号与权限（RBAC + 项目级 ACL + API Key 作用域）—— 纯函数草案。

设计口径（与 ``docs/PHASE5_CLOUD_BLUEPRINT.md`` §2 一致）
----------------------------------------------------------
* **严格默认拒绝（fail-closed）**：任何无法确认的输入（未知动作、空租户、非 Principal、
  已吊销主体、超出作用域、角色不授予、项目不在 ACL 白名单）一律返回
  ``AuthDecision(allowed=False, ...)``，**绝不抛异常式放行、绝不默认允许**。
* **跨租户即刻拒**：只要 ``resource_tenant_id != principal.tenant_id``，无论角色是
  ``owner`` 还是 ``service_agent``，一律 ``CROSS_TENANT_DENIED``（在角色判断之前）。
* **角色矩阵**：``ROLE_PERMISSIONS`` 是唯一真相（见下表），与文档 §2.2 一一对应。
* **项目级 ACL**：``Principal.project_ids`` 为 None 表示租户内全项目；给出（含空集）
  则只有白名单内项目可访问；对项目级动作若未提供 ``resource_project_id`` 或不在白名单，
  分别拒绝 ``PROJECT_ID_REQUIRED`` / ``PROJECT_ACL_DENIED``。
* **API Key 作用域**：``Principal.scopes`` 非 None 时动作必须落在 scopes 内，否则
  ``SCOPE_DENIED``；``service_agent`` 主体强制带 scopes（模型中已校验）。
* 本模块**不发网络请求、不读写文件、不读环境变量**；纯数据进、纯数据出。

决策顺序（与文档 §2.5 一致）
---------------------------
1. 动作合法？（``Permission`` 枚举，否则 ``UNKNOWN_ACTION``）
2. 主体是 ``Principal``？（否则 ``INVALID_PRINCIPAL``）
3. ``resource_tenant_id`` 合法且非空？（否则 ``RESOURCE_TENANT_REQUIRED`` / ``INVALID_RESOURCE``）
4. 跨租户？→ ``CROSS_TENANT_DENIED``（立即，无例外）
5. 主体已吊销？→ ``PRINCIPAL_REVOKED``
6. API Key 作用域不含该动作？→ ``SCOPE_DENIED``
7. 角色矩阵不授予该动作？→ ``ROLE_DENIED``
8. 项目 id 非法？→ ``INVALID_RESOURCE``
9. 项目级 ACL 不含该项目？→ ``PROJECT_ACL_DENIED``
10. 主体带项目 ACL 且执行项目级动作但没给项目 id？→ ``PROJECT_ID_REQUIRED``
11. 全部通过 → ``ALLOWED``
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ais.cloud.models import (
    ID_PATTERN,
    PERMISSIONS,
    ROLE_PERMISSIONS,
    Permission,
    Principal,
)

_ID_RE = re.compile(ID_PATTERN)

# --------------------------------------------------------------------------- #
# 决策码（稳定机器码；AuthDecision.code 只允许取这些值）
# --------------------------------------------------------------------------- #
AUTH_ALLOWED = "ALLOWED"
AUTH_CROSS_TENANT_DENIED = "CROSS_TENANT_DENIED"
AUTH_PRINCIPAL_REVOKED = "PRINCIPAL_REVOKED"
AUTH_SCOPE_DENIED = "SCOPE_DENIED"
AUTH_ROLE_DENIED = "ROLE_DENIED"
AUTH_PROJECT_ACL_DENIED = "PROJECT_ACL_DENIED"
AUTH_PROJECT_ID_REQUIRED = "PROJECT_ID_REQUIRED"
AUTH_UNKNOWN_ACTION = "UNKNOWN_ACTION"
AUTH_INVALID_PRINCIPAL = "INVALID_PRINCIPAL"
AUTH_RESOURCE_TENANT_REQUIRED = "RESOURCE_TENANT_REQUIRED"
AUTH_INVALID_RESOURCE = "INVALID_RESOURCE"

AUTH_CODES: tuple[str, ...] = (
    AUTH_ALLOWED,
    AUTH_CROSS_TENANT_DENIED,
    AUTH_PRINCIPAL_REVOKED,
    AUTH_SCOPE_DENIED,
    AUTH_ROLE_DENIED,
    AUTH_PROJECT_ACL_DENIED,
    AUTH_PROJECT_ID_REQUIRED,
    AUTH_UNKNOWN_ACTION,
    AUTH_INVALID_PRINCIPAL,
    AUTH_RESOURCE_TENANT_REQUIRED,
    AUTH_INVALID_RESOURCE,
)

#: 项目级动作：受项目级 ACL 与 ``resource_project_id`` 约束。
PROJECT_SCOPED_PERMISSIONS: frozenset[str] = frozenset(
    {
        Permission.PROJECT_READ.value,
        Permission.PROJECT_WRITE.value,
        Permission.PROJECT_DELETE.value,
        Permission.JOB_SUBMIT.value,
        Permission.JOB_READ.value,
        Permission.JOB_CANCEL.value,
        Permission.ARTIFACT_READ.value,
        Permission.ARTIFACT_EXPORT.value,
    }
)


def permission_matrix() -> dict[str, list[str]]:
    """返回 ``{角色: 排序后的权限值列表}``（供文档 / 测试 / 审计导出）。"""
    return {role.value: sorted(p.value for p in perms) for role, perms in ROLE_PERMISSIONS.items()}


@dataclass(frozen=True)
class AuthDecision:
    allowed: bool
    code: str
    reason: str
    principal_id: str
    tenant_id: str
    action: str
    resource_tenant_id: str
    role: str
    resource_project_id: str | None = None
    matched_rule: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise ValueError("allowed 必须是 bool")
        if self.code not in AUTH_CODES:
            raise ValueError(f"未知 AuthDecision.code {self.code!r}，允许 {AUTH_CODES}")
        if self.allowed and self.code != AUTH_ALLOWED:
            raise ValueError("allowed=True 时 code 必须是 ALLOWED")
        if not self.allowed and self.code == AUTH_ALLOWED:
            raise ValueError("allowed=False 时 code 不能是 ALLOWED")

    @property
    def http_status(self) -> int:
        """允许 → 200；拒绝 → 403（跨租户在对外 API 可用 404 掩蔽存在性，文档 §1.1）。"""
        return 200 if self.allowed else 403

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "allowed": self.allowed,
            "code": self.code,
            "reason": self.reason,
            "principal_id": self.principal_id,
            "tenant_id": self.tenant_id,
            "action": self.action,
            "resource_tenant_id": self.resource_tenant_id,
            "role": self.role,
            "http_status": self.http_status,
            "matched_rule": self.matched_rule,
        }
        if self.resource_project_id is not None:
            out["resource_project_id"] = self.resource_project_id
        return out


def _decision(
    *,
    allowed: bool,
    code: str,
    reason: str,
    principal: Principal | None,
    action: str,
    resource_tenant_id: str,
    resource_project_id: str | None = None,
    matched_rule: str = "",
) -> AuthDecision:
    return AuthDecision(
        allowed=allowed,
        code=code,
        reason=reason,
        principal_id=getattr(principal, "principal_id", "") or "",
        tenant_id=getattr(principal, "tenant_id", "") or "",
        action=action,
        resource_tenant_id=resource_tenant_id if isinstance(resource_tenant_id, str) else "",
        role=getattr(getattr(principal, "role", None), "value", "") or "",
        resource_project_id=resource_project_id if isinstance(resource_project_id, str) and resource_project_id else None,
        matched_rule=matched_rule,
    )


def authorize(
    principal: Principal,
    action: Permission | str,
    resource_tenant_id: str,
    *,
    resource_project_id: str | None = None,
) -> AuthDecision:
    """唯一的授权入口（纯函数，fail-closed）。

    参数
    ----
    principal : ``Principal``
    action : ``Permission`` 或权限字符串（如 ``"project:write"``）
    resource_tenant_id : 目标资源所属租户 id（必填且必须等于 principal 的租户）
    resource_project_id : 可选；项目级动作建议必填（带项目 ACL 的主体必填）
    """
    raw_action = action.value if isinstance(action, Permission) else action

    # 1) 动作合法？ ---------------------------------------------------------
    try:
        perm = action if isinstance(action, Permission) else Permission(raw_action)
    except (ValueError, TypeError):
        return _decision(
            allowed=False,
            code=AUTH_UNKNOWN_ACTION,
            reason=f"未知动作 {action!r}（fail-closed）",
            principal=principal if isinstance(principal, Principal) else None,
            action=str(raw_action),
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:unknown_action",
        )

    # 2) 主体类型 -----------------------------------------------------------
    if not isinstance(principal, Principal):
        return _decision(
            allowed=False,
            code=AUTH_INVALID_PRINCIPAL,
            reason="主体不是 Principal（fail-closed）",
            principal=None,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:invalid_principal",
        )

    # 3) 目标租户 -----------------------------------------------------------
    if not isinstance(resource_tenant_id, str) or not resource_tenant_id:
        return _decision(
            allowed=False,
            code=AUTH_RESOURCE_TENANT_REQUIRED,
            reason="缺少 resource_tenant_id（fail-closed）",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id if isinstance(resource_tenant_id, str) else "",
            resource_project_id=resource_project_id,
            matched_rule="deny:resource_tenant_required",
        )
    if not _ID_RE.match(resource_tenant_id):
        return _decision(
            allowed=False,
            code=AUTH_INVALID_RESOURCE,
            reason=f"resource_tenant_id={resource_tenant_id!r} 不符合安全标识符正则 {ID_PATTERN}",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:invalid_resource",
        )

    # 4) 跨租户：立即拒绝（无例外） -----------------------------------------
    if resource_tenant_id != principal.tenant_id:
        return _decision(
            allowed=False,
            code=AUTH_CROSS_TENANT_DENIED,
            reason=(
                f"禁止跨租户访问：主体租户 {principal.tenant_id!r} 请求租户 "
                f"{resource_tenant_id!r} 的 {perm.value}"
            ),
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:cross_tenant",
        )

    # 5) 主体 / Key 吊销 ----------------------------------------------------
    if principal.revoked:
        return _decision(
            allowed=False,
            code=AUTH_PRINCIPAL_REVOKED,
            reason=f"主体 {principal.principal_id} 已被吊销",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:principal_revoked",
        )

    # 6) API Key 作用域交集 -------------------------------------------------
    if principal.scopes is not None and perm.value not in principal.scopes:
        return _decision(
            allowed=False,
            code=AUTH_SCOPE_DENIED,
            reason=f"动作 {perm.value} 不在 API Key 作用域 {sorted(principal.scopes)} 内",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:scope",
        )

    # 7) 角色矩阵 -----------------------------------------------------------
    role_perms = ROLE_PERMISSIONS.get(principal.role, frozenset())
    if perm not in role_perms:
        return _decision(
            allowed=False,
            code=AUTH_ROLE_DENIED,
            reason=f"角色 {principal.role.value} 不授予动作 {perm.value}",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            resource_project_id=resource_project_id,
            matched_rule="deny:role",
        )

    # 8) 项目 id 形状 -------------------------------------------------------
    if resource_project_id is not None:
        if not isinstance(resource_project_id, str) or not _ID_RE.match(resource_project_id):
            return _decision(
                allowed=False,
                code=AUTH_INVALID_RESOURCE,
                reason=f"resource_project_id={resource_project_id!r} 不符合安全标识符正则 {ID_PATTERN}",
                principal=principal,
                action=perm.value,
                resource_tenant_id=resource_tenant_id,
                resource_project_id=None,
                matched_rule="deny:invalid_resource",
            )

    # 9) 项目级 ACL 白名单 --------------------------------------------------
    if resource_project_id is not None and principal.project_ids is not None:
        if resource_project_id not in principal.project_ids:
            return _decision(
                allowed=False,
                code=AUTH_PROJECT_ACL_DENIED,
                reason=(
                    f"项目 {resource_project_id!r} 不在主体 {principal.principal_id} 的项目级 ACL "
                    f"{sorted(principal.project_ids)} 内"
                ),
                principal=principal,
                action=perm.value,
                resource_tenant_id=resource_tenant_id,
                resource_project_id=resource_project_id,
                matched_rule="deny:project_acl",
            )

    # 10) 带项目 ACL 的主体执行项目级动作必须指明项目 -------------------------
    if (
        principal.project_ids is not None
        and perm.value in PROJECT_SCOPED_PERMISSIONS
        and resource_project_id is None
    ):
        return _decision(
            allowed=False,
            code=AUTH_PROJECT_ID_REQUIRED,
            reason=f"主体带项目级 ACL，执行项目级动作 {perm.value} 必须提供 resource_project_id（fail-closed）",
            principal=principal,
            action=perm.value,
            resource_tenant_id=resource_tenant_id,
            matched_rule="deny:project_id_required",
        )

    # 11) 允许 --------------------------------------------------------------
    return _decision(
        allowed=True,
        code=AUTH_ALLOWED,
        reason=(
            f"角色 {principal.role.value} 授予 {perm.value}"
            + (f"（项目 {resource_project_id}）" if resource_project_id is not None else "")
        ),
        principal=principal,
        action=perm.value,
        resource_tenant_id=resource_tenant_id,
        resource_project_id=resource_project_id,
        matched_rule="allow:role_matrix",
    )


__all__ = [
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
    "AuthDecision",
    "PERMISSIONS",
    "PROJECT_SCOPED_PERMISSIONS",
    "authorize",
    "permission_matrix",
]
