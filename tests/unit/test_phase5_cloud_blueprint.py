"""Phase 5 第一棒：多用户云端架构蓝图 + 纯契约 / 数据模型草案 —— 确定性单元测试。

覆盖（零外部网络调用、零真实云资源、零真实密钥）：
  * RBAC 角色矩阵逐格核对（owner / admin / editor / viewer / service_agent × 17 权限）；
  * 跨租户严格拒绝（所有角色 + owner + 吊销主体 + 带项目参数，先于角色即刻 CROSS_TENANT_DENIED）；
  * fail-closed 负例：未知动作、非 Principal、空 / 非法租户、已吊销、作用域外、角色不授予、
    项目级 ACL 白名单 / 缺项目 id、非法项目 id；
  * 数据模型强不变量：tenant_id 必非空且安全、service_agent 必带 scopes、负余额拒绝、
    overage_billing 强制 false、result_ref 必须在本租户本项目对象前缀下；
  * CloudJob 状态机：ALLOWED_JOB_TRANSITIONS 合法转换穷举 + 全部非法转换穷举（7×7）、
    租约 / 重试上限 / error_code / succeeded 不变量、跨租户 / 跨项目访问拒绝；
  * 配额：幂等重放防重扣、幂等冲突 409、80% 软告警、100% 硬拒 429 QUOTA_EXCEEDED、
    余额不为负、浮点噪声容差、并发维度、跨租户账本拒绝、错误信封；
  * 契约 JSON Schema（Draft 2020-12 风格）：结构、全层级 additionalProperties:false、
    每个模型的 to_dict() 正例全过、负例全被拦；
  * 蓝图文档 docs/PHASE5_CLOUD_BLUEPRINT.md：存在性、关键章节、关键词、免责声明、
    无任何可执行部署命令；ais/cloud 纯 stdlib 且无网络 / 无 server.py 改动。
"""

from __future__ import annotations

import socket
from pathlib import Path

import pytest

from ais.cloud import (
    ALLOWED_JOB_TRANSITIONS,
    AUDIT_DECISIONS,
    AUDIT_RESOURCE_TYPES,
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
    CLOUD_CONTRACT_VERSION,
    CONTRACT_KINDS,
    DIM_CONCURRENT_JOBS,
    DIM_EXPORTS,
    DIM_MODEL_TOKENS,
    DIM_STORAGE_GB_MONTH,
    DRAFT_PLANS,
    ID_PATTERN,
    JOB_STATUSES,
    PERMISSIONS,
    PLAN_TIERS,
    PROJECT_SCOPED_PERMISSIONS,
    QUOTA_DIMENSIONS,
    QUOTA_EXCEEDED,
    QUOTA_IDEMPOTENCY_CONFLICT,
    QUOTA_IDEMPOTENCY_REPLAY,
    QUOTA_OK,
    QUOTA_SOFT_WARNING_CODE,
    ROLE_PERMISSIONS,
    ROLES,
    TERMINAL_JOB_STATUSES,
    ApiKey,
    AuditEvent,
    AuthDecision,
    CloudJob,
    CloudJobStatus,
    CrossTenantAccessError,
    InvariantViolation,
    InvalidJobTransition,
    Permission,
    Principal,
    QuotaLedgerEntry,
    QuotaPlan,
    QuotaRequest,
    Role,
    Tenant,
    UsageState,
    assert_same_tenant,
    authorize,
    check_and_reserve_quota,
    cloud_contract_schema_path,
    load_cloud_contract_schema,
    object_prefix,
    permission_matrix,
    validate_cloud_document,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = REPO_ROOT / "docs" / "PHASE5_CLOUD_BLUEPRINT.md"
CLOUD_PKG = REPO_ROOT / "ais" / "cloud"

# --------------------------------------------------------------------------- #
# 独立写死的期望值（不从被测代码读取，避免「自己考自己」）
# --------------------------------------------------------------------------- #
EXPECTED_ROLE_MATRIX: dict[str, set[str]] = {
    "owner": set(PERMISSIONS),
    "admin": set(PERMISSIONS) - {"tenant:manage", "billing:manage"},
    "editor": {
        "tenant:read",
        "project:create",
        "project:read",
        "project:write",
        "job:submit",
        "job:read",
        "job:cancel",
        "artifact:read",
        "artifact:export",
    },
    "viewer": {"tenant:read", "project:read", "job:read", "artifact:read"},
    "service_agent": {"project:read", "job:submit", "job:read", "artifact:read"},
}

EXPECTED_TRANSITIONS: dict[str, set[str]] = {
    "queued": {"leased", "canceled", "timed_out"},
    "leased": {"running", "queued", "canceled", "timed_out"},
    "running": {"succeeded", "failed", "canceled", "timed_out"},
    "succeeded": set(),
    "failed": set(),
    "canceled": set(),
    "timed_out": set(),
}

TENANT = "tenant-a"
OTHER_TENANT = "tenant-b"


def _principal(role: str, *, tenant_id: str = TENANT, **kwargs) -> Principal:
    role_enum = Role(role)
    if role_enum is Role.SERVICE_AGENT:
        kwargs.setdefault("kind", "service_agent")
        kwargs.setdefault("scopes", set(EXPECTED_ROLE_MATRIX["service_agent"]))
        kwargs.setdefault("principal_id", "sa-1")
    else:
        kwargs.setdefault("kind", "user")
        kwargs.setdefault("principal_id", f"u-{role}")
    return Principal(tenant_id=tenant_id, role=role_enum, **kwargs)


def _job(**overrides) -> CloudJob:
    base = dict(
        job_id="job-1",
        tenant_id=TENANT,
        project_id="proj-1",
        submitted_by="u-editor",
        idempotency_key="job-key-1",
    )
    base.update(overrides)
    return CloudJob(**base)


def _job_in_state(state: str) -> CloudJob:
    """构造一个处于指定合法状态的 CloudJob（每个状态都满足模型不变量）。"""
    j = _job()
    if state == "queued":
        return j
    if state == "leased":
        return j.transition("leased", lease_owner="worker-1")
    if state == "running":
        return _job_in_state("leased").transition("running")
    if state == "succeeded":
        return _job_in_state("running").transition(
            "succeeded", result_ref=object_prefix(TENANT, "proj-1") + "out/part.step"
        )
    if state == "failed":
        return _job_in_state("running").transition("failed", error_code="EXEC_TIMEOUT")
    if state == "canceled":
        return j.transition("canceled")
    if state == "timed_out":
        return _job_in_state("running").transition("timed_out", error_code="EXEC_TIMEOUT")
    raise AssertionError(state)


def _expected_schema_ok(kind: str, payload: dict) -> None:
    errs = validate_cloud_document(kind, payload)
    assert errs == [], f"{kind} 应通过 Schema，实际错误：{errs}"


def _assert_fields_present(doc: str, fields: list[str]) -> None:
    missing = [f for f in fields if f not in doc]
    assert not missing, f"蓝图文档缺少关键词：{missing}"


# =========================================================================== #
# 1) RBAC 角色矩阵
# =========================================================================== #
@pytest.mark.parametrize("role", ROLES)
def test_role_matrix_exact_matches_frozen_expectation(role: str):
    actual = {p.value for p in ROLE_PERMISSIONS[Role(role)]}
    assert actual == EXPECTED_ROLE_MATRIX[role]


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("perm", PERMISSIONS)
def test_authorize_grants_exactly_role_matrix(role: str, perm: str):
    principal = _principal(role)
    decision = authorize(principal, perm, TENANT)
    expected = perm in EXPECTED_ROLE_MATRIX[role]
    assert decision.allowed is expected, f"{role} × {perm}: {decision}"
    if expected:
        assert decision.code == AUTH_ALLOWED
        assert decision.http_status == 200
        assert decision.matched_rule == "allow:role_matrix"
    else:
        # service_agent 的作用域即其基础权限集，作用域外动作在角色判断前就被 SCOPE_DENIED
        expected_denied = AUTH_SCOPE_DENIED if role == "service_agent" else AUTH_ROLE_DENIED
        assert decision.code == expected_denied
        assert decision.http_status == 403


def test_authorize_accepts_permission_enum_and_string_equivalently():
    p = _principal("editor")
    d_enum = authorize(p, Permission.PROJECT_WRITE, TENANT, resource_project_id="proj-1")
    d_str = authorize(p, "project:write", TENANT, resource_project_id="proj-1")
    assert d_enum == d_str
    assert d_enum.allowed and d_enum.code == AUTH_ALLOWED


def test_permission_matrix_helper_and_project_scoped_set():
    matrix = permission_matrix()
    assert set(matrix) == set(ROLES)
    assert matrix == {role: sorted(perms) for role, perms in EXPECTED_ROLE_MATRIX.items()}
    # 项目级动作集合与独立期望一致
    assert PROJECT_SCOPED_PERMISSIONS == {
        "project:read",
        "project:write",
        "project:delete",
        "job:submit",
        "job:read",
        "job:cancel",
        "artifact:read",
        "artifact:export",
    }
    # 每个项目级动作都是合法权限
    assert PROJECT_SCOPED_PERMISSIONS <= set(PERMISSIONS)


def test_role_specific_red_lines():
    owner = _principal("owner")
    admin = _principal("admin")
    editor = _principal("editor")
    viewer = _principal("viewer")
    agent = _principal("service_agent")

    # owner 独占：租户管理、计费管理
    for perm in ("tenant:manage", "billing:manage"):
        assert authorize(owner, perm, TENANT).allowed
        assert authorize(admin, perm, TENANT).code == AUTH_ROLE_DENIED
        assert authorize(editor, perm, TENANT).code == AUTH_ROLE_DENIED
        assert authorize(viewer, perm, TENANT).code == AUTH_ROLE_DENIED
        assert authorize(agent, perm, TENANT).code in (AUTH_ROLE_DENIED, AUTH_SCOPE_DENIED)

    # admin 能管成员 / Key / 审计 / 项目删除，但不能管租户与计费写
    for perm in ("member:invite", "member:manage", "project:delete", "apikey:manage", "audit:read", "billing:read"):
        assert authorize(admin, perm, TENANT).allowed, perm
    assert authorize(admin, "billing:manage", TENANT).code == AUTH_ROLE_DENIED

    # editor 不能删项目 / 管成员 / 看审计
    for perm in ("project:delete", "member:manage", "audit:read", "billing:read", "apikey:manage"):
        assert authorize(editor, perm, TENANT).code == AUTH_ROLE_DENIED, perm

    # viewer 只读：不能提交任务 / 导出 / 写
    for perm in ("job:submit", "artifact:export", "project:write", "project:create", "job:cancel"):
        assert authorize(viewer, perm, TENANT).code == AUTH_ROLE_DENIED, perm

    # service_agent 拿不到任何管理类权限（作用域外先被 SCOPE_DENIED，作用域内则 ROLE_DENIED）
    for perm in ("tenant:manage", "member:invite", "member:manage", "apikey:manage", "audit:read", "billing:read", "project:write", "project:delete"):
        d_agent = authorize(agent, perm, TENANT)
        assert d_agent.allowed is False, perm
        assert d_agent.code in (AUTH_ROLE_DENIED, AUTH_SCOPE_DENIED), perm
    # 即便把全部权限都塞进 scopes，角色矩阵仍拦下管理类动作（ROLE_DENIED）
    wide_agent = _principal("service_agent", scopes=set(PERMISSIONS))
    assert authorize(wide_agent, "job:submit", TENANT, resource_project_id="proj-1").allowed
    assert authorize(wide_agent, "member:manage", TENANT).code == AUTH_ROLE_DENIED
    assert authorize(wide_agent, "billing:manage", TENANT).code == AUTH_ROLE_DENIED


# =========================================================================== #
# 2) 跨租户严格拒绝（fail-closed）
# =========================================================================== #
@pytest.mark.parametrize("role", ROLES)
def test_cross_tenant_denied_for_every_role_including_owner(role: str):
    p = _principal(role)
    d = authorize(p, "project:read", OTHER_TENANT, resource_project_id="proj-1")
    assert d.allowed is False
    assert d.code == AUTH_CROSS_TENANT_DENIED
    assert d.http_status == 403
    assert d.matched_rule == "deny:cross_tenant"
    assert "跨租户" in d.reason


def test_cross_tenant_check_precedes_role_and_scope_checks():
    # owner 请求 tenant:manage 到别的租户 → 仍是 CROSS_TENANT_DENIED（不是 ALLOWED / ROLE_DENIED）
    owner = _principal("owner")
    d = authorize(owner, "tenant:manage", OTHER_TENANT)
    assert d.code == AUTH_CROSS_TENANT_DENIED
    # 吊销主体跨租户：跨租户先拒绝（第 4 步先于第 5 步吊销检查）
    revoked = _principal("owner", revoked=True)
    assert authorize(revoked, "tenant:read", OTHER_TENANT).code == AUTH_CROSS_TENANT_DENIED
    # service_agent 作用域外 + 跨租户 → 仍是 CROSS_TENANT_DENIED
    agent = _principal("service_agent", scopes={"job:submit"})
    assert authorize(agent, "billing:manage", OTHER_TENANT).code == AUTH_CROSS_TENANT_DENIED


def test_cross_tenant_with_weird_tenant_ids_fail_closed():
    p = _principal("owner")
    for bad in ("", None, "Tenant-B", "tenant-b/../tenant-a", "tenant.b", " tenant-b", "x" * 64):
        d = authorize(p, "tenant:read", bad)  # type: ignore[arg-type]
        assert d.allowed is False
        assert d.code in (AUTH_RESOURCE_TENANT_REQUIRED, AUTH_INVALID_RESOURCE), (bad, d)


def test_assert_same_tenant_and_job_tenant_access_raise_cross_tenant():
    assert_same_tenant(TENANT, TENANT)
    with pytest.raises(CrossTenantAccessError) as exc:
        assert_same_tenant(TENANT, OTHER_TENANT)
    assert exc.value.code == "CROSS_TENANT_DENIED"
    with pytest.raises(CrossTenantAccessError):
        _job().assert_tenant_access(OTHER_TENANT)
    # 同租户同项目通过；同租户不同项目拒绝
    _job().assert_project_access(TENANT, "proj-1")
    with pytest.raises(InvariantViolation) as exc2:
        _job().assert_project_access(TENANT, "proj-2")
    assert exc2.value.code == "PROJECT_ACCESS_DENIED"


# =========================================================================== #
# 3) fail-closed 负例：未知动作 / 非法主体 / 吊销 / 作用域 / 项目 ACL
# =========================================================================== #
def test_unknown_action_and_invalid_principal_are_denied():
    p = _principal("owner")
    for bad_action in ("project:destroy", "", "PROJECT:READ", "role:escalate", None):
        d = authorize(p, bad_action, TENANT)  # type: ignore[arg-type]
        assert d.allowed is False
        assert d.code == AUTH_UNKNOWN_ACTION
    for bad_principal in (None, {"tenant_id": TENANT, "role": "owner"}, "owner", 42):
        d = authorize(bad_principal, "project:read", TENANT)  # type: ignore[arg-type]
        assert d.allowed is False
        assert d.code == AUTH_INVALID_PRINCIPAL
        assert d.http_status == 403


def test_empty_or_malformed_resource_tenant_denied():
    p = _principal("owner")
    assert authorize(p, "tenant:read", "").code == AUTH_RESOURCE_TENANT_REQUIRED
    assert authorize(p, "tenant:read", "BAD_ID").code == AUTH_INVALID_RESOURCE
    assert authorize(p, "tenant:read", "../etc").code == AUTH_INVALID_RESOURCE


def test_revoked_principal_denied_even_for_owner():
    for role in ROLES:
        p = _principal(role, revoked=True)
        d = authorize(p, "tenant:read", TENANT)
        assert d.allowed is False
        assert d.code == AUTH_PRINCIPAL_REVOKED
        assert d.http_status == 403


def test_api_key_scopes_intersect_role_permissions():
    # service_agent 基础角色有 job:read，但作用域只有 job:submit → job:read 被 SCOPE_DENIED
    agent = _principal("service_agent", scopes={"job:submit"})
    assert authorize(agent, "job:submit", TENANT, resource_project_id="proj-1").allowed
    d = authorize(agent, "job:read", TENANT, resource_project_id="proj-1")
    assert d.allowed is False and d.code == AUTH_SCOPE_DENIED
    # 空 scopes → 什么都不能做（而不是回落成角色权限）
    empty = _principal("service_agent", scopes=set())
    assert authorize(empty, "job:submit", TENANT, resource_project_id="proj-1").code == AUTH_SCOPE_DENIED
    # admin 用户带收窄作用域：scopes 之外即使角色授予也拒
    admin = _principal("admin", scopes={"project:read", "job:submit"})
    assert authorize(admin, "project:read", TENANT, resource_project_id="proj-1").allowed
    assert authorize(admin, "project:write", TENANT, resource_project_id="proj-1").code == AUTH_SCOPE_DENIED
    assert authorize(admin, "member:manage", TENANT).code == AUTH_SCOPE_DENIED


def test_project_level_acl_allow_deny_and_required():
    editor = _principal("editor", project_ids={"proj-1", "proj-9"})
    # 白名单内项目 → 允许
    assert authorize(editor, "project:write", TENANT, resource_project_id="proj-1").allowed
    assert authorize(editor, "job:submit", TENANT, resource_project_id="proj-9").allowed
    # 白名单外项目 → 拒绝
    d = authorize(editor, "project:write", TENANT, resource_project_id="proj-2")
    assert d.allowed is False and d.code == AUTH_PROJECT_ACL_DENIED
    # 项目级动作但没给项目 id → 拒绝（不能「默认所有项目」）
    d2 = authorize(editor, "project:write", TENANT)
    assert d2.allowed is False and d2.code == AUTH_PROJECT_ID_REQUIRED
    # 租户级动作不受「必须给项目 id」限制
    assert authorize(editor, "tenant:read", TENANT).allowed
    # 但若带了不在白名单的项目 id，即便租户级动作也 fail-closed 拒绝
    assert authorize(editor, "tenant:read", TENANT, resource_project_id="proj-2").code == AUTH_PROJECT_ACL_DENIED
    # 空 ACL 集合 → 没有任何项目权限
    nobody = _principal("editor", project_ids=set())
    assert authorize(nobody, "project:read", TENANT, resource_project_id="proj-1").code == AUTH_PROJECT_ACL_DENIED
    assert authorize(nobody, "project:read", TENANT).code == AUTH_PROJECT_ID_REQUIRED
    # 无项目 ACL（None）的 editor 可在租户内项目自由操作
    editor_all = _principal("editor")
    assert authorize(editor_all, "project:write", TENANT, resource_project_id="proj-1").allowed
    assert authorize(editor_all, "project:write", TENANT).allowed


def test_invalid_resource_project_id_rejected():
    editor = _principal("editor")
    for bad in ("../proj-1", "Proj-1", "proj/1", "proj.1", "p" * 64, ""):
        d = authorize(editor, "project:read", TENANT, resource_project_id=bad)
        assert d.allowed is False, bad
        assert d.code == AUTH_INVALID_RESOURCE, (bad, d)


def test_auth_decision_invariants_and_schema_roundtrip():
    p = _principal("viewer")
    allow = authorize(p, "project:read", TENANT, resource_project_id="proj-1")
    deny = authorize(p, "project:write", TENANT, resource_project_id="proj-1")
    assert allow.http_status == 200 and deny.http_status == 403
    assert allow.to_dict()["allowed"] is True
    assert deny.to_dict()["code"] == AUTH_ROLE_DENIED
    assert deny.to_dict()["resource_project_id"] == "proj-1"
    _expected_schema_ok("auth_decision", allow.to_dict())
    _expected_schema_ok("auth_decision", deny.to_dict())
    # 非法组合的 AuthDecision 构造即拒绝
    with pytest.raises(ValueError):
        AuthDecision(
            allowed=True,
            code=AUTH_ROLE_DENIED,
            reason="x",
            principal_id="u-viewer",
            tenant_id=TENANT,
            action="project:write",
            resource_tenant_id=TENANT,
            role="viewer",
        )
    with pytest.raises(ValueError):
        AuthDecision(
            allowed=True,
            code="MADE_UP",
            reason="x",
            principal_id="u-viewer",
            tenant_id=TENANT,
            action="project:read",
            resource_tenant_id=TENANT,
            role="viewer",
        )
    assert set(AUTH_CODES) == {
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
    }


# =========================================================================== #
# 4) 数据模型强不变量
# =========================================================================== #
def test_tenant_invariants_and_schema():
    t = Tenant(tenant_id="tenant-a", name="Acme", plan_tier="pro", status="active", created_at="2027-01-01T00:00:00Z")
    assert t.assert_active() is t
    _expected_schema_ok("tenant", t.to_dict())
    for bad_id in ("", "Tenant-A", "tenant/a", "../tenant", "tenant.a", "a" * 64, None):
        with pytest.raises(InvariantViolation):
            Tenant(tenant_id=bad_id, name="x")  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation):
        Tenant(tenant_id="tenant-a", name="   ")
    with pytest.raises(InvariantViolation):
        Tenant(tenant_id="tenant-a", name="x", plan_tier="gold")
    with pytest.raises(InvariantViolation):
        Tenant(tenant_id="tenant-a", name="x", status="deleted").assert_active()
    assert Tenant(tenant_id="t1", name="x").plan_tier == "free"


def test_principal_invariants_and_schema():
    for role in ROLES:
        p = _principal(role)
        _expected_schema_ok("principal", p.to_dict())
    # service_agent 必须带 scopes
    with pytest.raises(InvariantViolation) as exc:
        Principal(principal_id="sa-1", tenant_id=TENANT, role="service_agent", kind="service_agent")
    assert exc.value.code == "SCOPES_REQUIRED"
    # role 与 kind 必须一致
    with pytest.raises(InvariantViolation) as exc2:
        Principal(principal_id="sa-1", tenant_id=TENANT, role="service_agent", kind="user", scopes={"job:read"})
    assert exc2.value.code == "ROLE_KIND_MISMATCH"
    with pytest.raises(InvariantViolation) as exc3:
        Principal(principal_id="u-1", tenant_id=TENANT, role="viewer", kind="service_agent", scopes={"job:read"})
    assert exc3.value.code == "ROLE_KIND_MISMATCH"
    # 非法 scope / 空 tenant_id / 非法 project id / 非法 role
    with pytest.raises(InvariantViolation):
        Principal(principal_id="u-1", tenant_id=TENANT, role="viewer", scopes={"project:hack"})
    with pytest.raises(InvariantViolation):
        Principal(principal_id="u-1", tenant_id="", role="viewer")
    with pytest.raises(InvariantViolation):
        Principal(principal_id="u-1", tenant_id=TENANT, role="viewer", project_ids={"../p"})
    with pytest.raises(InvariantViolation):
        Principal(principal_id="u-1", tenant_id=TENANT, role="root")
    with pytest.raises(InvariantViolation):
        Principal(principal_id="u-1", tenant_id=TENANT, role="viewer", scopes="project:read")  # 单个字符串不算集合
    # restricted principal / scoped principal 的 to_dict 仍过 Schema
    restricted = _principal("editor", project_ids={"proj-1"}, scopes={"project:read", "project:write"}, api_key_id="key-1")
    _expected_schema_ok("principal", restricted.to_dict())


def test_api_key_scopes_revocation_and_schema():
    key = ApiKey(
        key_id="key-1",
        tenant_id=TENANT,
        principal_id="sa-1",
        scopes={"job:submit", "job:read"},
        key_prefix="ais_ab12",
        created_at="2027-01-01T00:00:00Z",
    )
    assert key.assert_usable() is key
    _expected_schema_ok("api_key", key.to_dict())
    # 转成 Principal 后受 scopes 约束
    principal = key.to_principal()
    assert principal.role is Role.SERVICE_AGENT and principal.kind == "service_agent"
    assert principal.scopes == frozenset({"job:submit", "job:read"})
    assert authorize(principal, "job:submit", TENANT, resource_project_id="proj-1").allowed
    assert authorize(principal, "artifact:read", TENANT, resource_project_id="proj-1").code == AUTH_SCOPE_DENIED
    # 吊销：revoked + revoked_at，立刻不可用
    revoked = key.revoke("2027-01-02T00:00:00Z")
    assert revoked.revoked is True and revoked.revoked_at == "2027-01-02T00:00:00Z"
    assert revoked.revoke() == revoked  # 幂等
    with pytest.raises(InvariantViolation) as exc:
        revoked.assert_usable()
    assert exc.value.code == "API_KEY_REVOKED"
    with pytest.raises(InvariantViolation):
        revoked.to_principal()
    _expected_schema_ok("api_key", revoked.to_dict())
    # 模型层不变量：revoked 必须带 revoked_at；未吊销不得带 revoked_at；前缀格式
    with pytest.raises(InvariantViolation):
        ApiKey(key_id="key-2", tenant_id=TENANT, principal_id="sa-1", scopes={"job:read"}, revoked=True)
    with pytest.raises(InvariantViolation):
        ApiKey(key_id="key-2", tenant_id=TENANT, principal_id="sa-1", scopes={"job:read"}, revoked=False, revoked_at="2027-01-02T00:00:00Z")
    with pytest.raises(InvariantViolation):
        ApiKey(key_id="key-2", tenant_id=TENANT, principal_id="sa-1", scopes={"job:read"}, key_prefix="sk_live_123")
    with pytest.raises(InvariantViolation):
        ApiKey(key_id="key-2", tenant_id=TENANT, principal_id="sa-1", scopes={"project:nuke"})


def test_quota_plan_invariants_and_draft_tiers():
    assert set(DRAFT_PLANS) == set(PLAN_TIERS) == {"free", "pro", "team", "enterprise"}
    for tier, plan in DRAFT_PLANS.items():
        assert plan.tier == tier
        assert set(plan.limits) == set(QUOTA_DIMENSIONS)
        assert all(v > 0 for v in plan.limits.values())
        _expected_schema_ok("quota_plan", plan.to_dict())
    # 四档逐维度单调不减
    for dim in QUOTA_DIMENSIONS:
        values = [DRAFT_PLANS[t].limit_for(dim) for t in PLAN_TIERS]
        assert values == sorted(values), (dim, values)
        assert values[0] < values[-1]
    # with_limits 返回新对象、不改原对象
    base = DRAFT_PLANS["free"]
    custom = base.with_limits(model_tokens=1000)
    assert custom.limit_for("model_tokens") == 1000
    assert base.limit_for("model_tokens") == 50_000
    assert custom is not base
    with pytest.raises(InvariantViolation):
        base.with_limits(unknown_dim=1)  # type: ignore[call-arg]
    # 缺维度 / 未知维度 / 非正上限 / 非法档位
    partial = {k: v for k, v in base.limits.items() if k != DIM_EXPORTS}
    with pytest.raises(InvariantViolation) as exc:
        QuotaPlan(tier="free", limits=partial)
    assert exc.value.code == "INCOMPLETE_PLAN"
    with pytest.raises(InvariantViolation):
        QuotaPlan(tier="free", limits={**base.limits, "gpu_hours": 1})
    with pytest.raises(InvariantViolation):
        QuotaPlan(tier="free", limits={**base.limits, DIM_EXPORTS: 0})
    with pytest.raises(InvariantViolation):
        QuotaPlan(tier="free", limits={**base.limits, DIM_EXPORTS: float("inf")})
    with pytest.raises(InvariantViolation):
        QuotaPlan(tier="gold", limits=base.limits)


def test_quota_ledger_entry_invariants():
    good = QuotaLedgerEntry(
        entry_id="e1",
        tenant_id=TENANT,
        plan_tier="free",
        dimension=DIM_MODEL_TOKENS,
        amount=100,
        used_before=0,
        used_after=100,
        outcome="reserved",
        code=QUOTA_OK,
        idempotency_key="k1",
    )
    _expected_schema_ok("quota_ledger_entry", good.to_dict())
    # 负余额一律拒绝
    with pytest.raises(InvariantViolation) as exc:
        QuotaLedgerEntry(
            entry_id="e1",
            tenant_id=TENANT,
            plan_tier="free",
            dimension=DIM_MODEL_TOKENS,
            amount=100,
            used_before=-1,
            used_after=99,
            outcome="reserved",
            code=QUOTA_OK,
            idempotency_key="k1",
        )
    assert exc.value.code == "NEGATIVE_BALANCE"
    # reserved 必须 used_after == used_before + amount
    with pytest.raises(InvariantViolation):
        QuotaLedgerEntry(
            entry_id="e1", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
            amount=100, used_before=10, used_after=20, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
        )
    # rejected 必须 used_after == used_before 且 code=QUOTA_EXCEEDED
    with pytest.raises(InvariantViolation):
        QuotaLedgerEntry(
            entry_id="e1", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
            amount=100, used_before=10, used_after=10, outcome="rejected", code=QUOTA_OK, idempotency_key="k1",
        )
    with pytest.raises(InvariantViolation):
        QuotaLedgerEntry(
            entry_id="e1", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
            amount=0, used_before=0, used_after=0, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
        )
    with pytest.raises(InvariantViolation):
        QuotaLedgerEntry(
            entry_id="", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
            amount=1, used_before=0, used_after=1, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
        )


def test_usage_state_rejects_negative_cross_tenant_and_duplicate_keys():
    with pytest.raises(InvariantViolation) as exc:
        UsageState(tenant_id=TENANT, used={DIM_MODEL_TOKENS: -5})
    assert exc.value.code == "NEGATIVE_BALANCE"
    with pytest.raises(InvariantViolation):
        UsageState(tenant_id=TENANT, used={"gpu_hours": 1})
    with pytest.raises(InvariantViolation):
        UsageState(tenant_id="", used={})
    # 跨租户账本条目不能塞进别的租户的用量状态
    foreign_entry = QuotaLedgerEntry(
        entry_id="e1", tenant_id=OTHER_TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
        amount=1, used_before=0, used_after=1, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
    )
    with pytest.raises(CrossTenantAccessError):
        UsageState(tenant_id=TENANT, ledger=(foreign_entry,))
    # 同一幂等键重复记账 → 拒绝（防重扣）
    same = QuotaLedgerEntry(
        entry_id="e1", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
        amount=1, used_before=0, used_after=1, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
    )
    dup = QuotaLedgerEntry(
        entry_id="e2", tenant_id=TENANT, plan_tier="free", dimension=DIM_MODEL_TOKENS,
        amount=1, used_before=1, used_after=2, outcome="reserved", code=QUOTA_OK, idempotency_key="k1",
    )
    with pytest.raises(InvariantViolation) as exc3:
        UsageState(tenant_id=TENANT, ledger=(same, dup))
    assert exc3.value.code == "DUPLICATE_IDEMPOTENCY_KEY"
    assert UsageState(tenant_id=TENANT).used_for(DIM_MODEL_TOKENS) == 0.0


# =========================================================================== #
# 5) CloudJob 状态机
# =========================================================================== #
def test_allowed_job_transitions_table_matches_frozen_expectation():
    actual = {status.value: {t.value for t in targets} for status, targets in ALLOWED_JOB_TRANSITIONS.items()}
    assert actual == EXPECTED_TRANSITIONS
    assert set(actual) == set(JOB_STATUSES) == {
        "queued", "leased", "running", "succeeded", "failed", "canceled", "timed_out"
    }
    assert {s.value for s in TERMINAL_JOB_STATUSES} == {"succeeded", "failed", "canceled", "timed_out"}
    for terminal in TERMINAL_JOB_STATUSES:
        assert ALLOWED_JOB_TRANSITIONS[terminal] == frozenset()


def test_all_legal_transitions_succeed_and_carry_invariants():
    prefix = object_prefix(TENANT, "proj-1")
    # queued -> leased
    j = _job()
    leased = j.transition(CloudJobStatus.LEASED, lease_owner="worker-1")
    assert leased.status is CloudJobStatus.LEASED and leased.attempts == 1 and leased.lease_owner == "worker-1"
    # queued -> canceled
    c = j.transition("canceled")
    assert c.status is CloudJobStatus.CANCELED
    # queued -> timed_out
    t = j.transition("timed_out", error_code="QUEUE_TTL_EXCEEDED")
    assert t.status is CloudJobStatus.TIMED_OUT and t.error_code == "QUEUE_TTL_EXCEEDED"
    # leased -> running
    running = leased.transition("running")
    assert running.status is CloudJobStatus.RUNNING and running.lease_owner == "worker-1" and running.attempts == 1
    # leased -> queued（租约过期回收）
    requeued = leased.transition("queued")
    assert requeued.status is CloudJobStatus.QUEUED and requeued.lease_owner is None and requeued.attempts == 1
    # leased -> canceled / timed_out
    assert leased.transition("canceled").status is CloudJobStatus.CANCELED
    assert leased.transition("canceled").lease_owner is None
    assert leased.transition("timed_out", error_code="LEASE_TTL_EXCEEDED").error_code == "LEASE_TTL_EXCEEDED"
    # running -> succeeded
    ok = running.transition("succeeded", result_ref=prefix + "out/part.step")
    assert ok.status is CloudJobStatus.SUCCEEDED and ok.result_ref == prefix + "out/part.step" and ok.error_code is None
    # running -> failed / canceled / timed_out
    failed = running.transition("failed", error_code="EXEC_TIMEOUT")
    assert failed.status is CloudJobStatus.FAILED and failed.error_code == "EXEC_TIMEOUT"
    canceled = running.transition("canceled")
    assert canceled.status is CloudJobStatus.CANCELED and canceled.lease_owner is None
    timed_out = running.transition("timed_out", error_code="WALL_CLOCK_LIMIT")
    assert timed_out.status is CloudJobStatus.TIMED_OUT and timed_out.error_code == "WALL_CLOCK_LIMIT"
    # 原对象不可变
    assert j.status is CloudJobStatus.QUEUED and j.attempts == 0
    # 全部状态 to_dict 过 Schema
    for state in JOB_STATUSES:
        _expected_schema_ok("cloud_job", _job_in_state(state).to_dict())


@pytest.mark.parametrize("from_state", JOB_STATUSES)
@pytest.mark.parametrize("to_state", JOB_STATUSES)
def test_exhaustive_transition_matrix_only_allows_table(from_state: str, to_state: str):
    job = _job_in_state(from_state)
    allowed = to_state in EXPECTED_TRANSITIONS[from_state] and from_state != to_state
    assert job.can_transition(to_state) is bool(allowed)
    kwargs = dict(
        lease_owner="worker-2",
        error_code="EXEC_TIMEOUT",
        result_ref=object_prefix(TENANT, "proj-1") + "out/x.step",
    )
    if to_state == "succeeded":
        kwargs.pop("error_code")  # 成功不得带 error_code
    if allowed:
        new_job = job.transition(to_state, **kwargs)
        assert new_job.status is CloudJobStatus(to_state)
    else:
        with pytest.raises(InvalidJobTransition) as exc:
            job.transition(to_state, **kwargs)
        assert exc.value.code == "INVALID_JOB_TRANSITION"
        assert "非法任务状态转换" in exc.value.message


def test_terminal_states_cannot_transition_to_anything():
    for terminal in ("succeeded", "failed", "canceled", "timed_out"):
        job = _job_in_state(terminal)
        assert job.status.value == terminal
        for target in JOB_STATUSES:
            assert job.can_transition(target) is False
            with pytest.raises(InvalidJobTransition):
                job.transition(target, lease_owner="w", error_code="E", result_ref=None)


def test_transition_payload_invariants():
    j = _job()
    with pytest.raises(InvariantViolation) as exc:
        j.transition("leased")  # 缺 lease_owner
    assert exc.value.code == "LEASE_OWNER_REQUIRED"
    with pytest.raises(InvariantViolation):
        j.transition("leased", lease_owner="../worker")
    running = j.transition("leased", lease_owner="worker-1").transition("running")
    with pytest.raises(InvariantViolation) as exc2:
        running.transition("failed")  # 缺 error_code
    assert exc2.value.code == "ERROR_CODE_REQUIRED"
    with pytest.raises(InvariantViolation) as exc3:
        running.transition("timed_out")  # 缺 error_code
    assert exc3.value.code == "ERROR_CODE_REQUIRED"
    with pytest.raises(InvariantViolation) as exc4:
        running.transition("succeeded", error_code="SOMETHING")  # 成功不得带 error_code
    assert exc4.value.code == "SUCCESS_WITH_ERROR_CODE"
    with pytest.raises(InvariantViolation):
        running.transition("failed", error_code="lowercase bad code")
    # 非法状态名
    with pytest.raises(InvariantViolation) as exc5:
        j.transition("paused")
    assert exc5.value.code == "INVALID_JOB_STATUS"


def test_max_attempts_enforced_on_lease_and_construction():
    j = _job(max_attempts=2)
    first = j.transition("leased", lease_owner="w1")
    assert first.attempts == 1
    requeued = first.transition("queued")
    second = requeued.transition("leased", lease_owner="w2")
    assert second.attempts == 2
    requeued2 = second.transition("queued")
    with pytest.raises(InvariantViolation) as exc:
        requeued2.transition("leased", lease_owner="w3")
    assert exc.value.code == "MAX_ATTEMPTS_EXCEEDED"
    with pytest.raises(InvariantViolation) as exc2:
        _job(attempts=4, max_attempts=3)
    assert exc2.value.code == "MAX_ATTEMPTS_EXCEEDED"
    with pytest.raises(InvariantViolation):
        _job(max_attempts=0)
    with pytest.raises(InvariantViolation):
        _job(attempts=-1)


def test_job_result_ref_must_stay_inside_tenant_project_prefix():
    prefix = object_prefix(TENANT, "proj-1")
    assert prefix == "tenants/tenant-a/projects/proj-1/"
    with pytest.raises(InvariantViolation) as exc:
        _job(result_ref="tenants/tenant-b/projects/proj-1/out/part.step")
    assert exc.value.code == "RESULT_REF_OUTSIDE_TENANT_PREFIX"
    with pytest.raises(InvariantViolation):
        _job(result_ref="tenants/tenant-a/projects/proj-2/out/part.step")
    with pytest.raises(InvariantViolation):
        _job(result_ref=prefix)  # 只有前缀没有对象名不算
    with pytest.raises(InvariantViolation):
        _job(result_ref="s3://bucket/tenants/tenant-a/projects/proj-1/x")
    # 构造不变量：leased / running 必带 lease_owner；failed / timed_out 必带 error_code；succeeded 不得带 error_code
    with pytest.raises(InvariantViolation):
        _job(status="leased")
    with pytest.raises(InvariantViolation):
        _job(status="running")
    with pytest.raises(InvariantViolation):
        _job(status="failed")
    with pytest.raises(InvariantViolation):
        _job(status="timed_out")
    with pytest.raises(InvariantViolation):
        _job(status="succeeded", error_code="OOPS")
    with pytest.raises(InvariantViolation):
        _job(idempotency_key="")
    with pytest.raises(InvariantViolation):
        _job(idempotency_key="bad\nkey")
    with pytest.raises(InvariantViolation):
        _job(tenant_id="")


# =========================================================================== #
# 6) 配额与计费（幂等 / 80% 软告警 / 100% 429 / 不扣负）
# =========================================================================== #
def _plan(limit: float = 1000) -> QuotaPlan:
    return DRAFT_PLANS["free"].with_limits(model_tokens=limit)


def test_quota_reserve_ok_and_state_apply():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT)
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 400), "req-1")
    assert d.allowed is True and d.code == QUOTA_OK and d.http_status == 200
    assert d.used_before == 0 and d.used_after == 400 and d.limit == 1000
    assert d.remaining == 600 and d.utilization == pytest.approx(0.4)
    assert d.soft_warning is False and d.warning_code is None
    assert d.hard_limit_reached is False and d.overage_billing is False and d.replayed is False
    assert d.ledger_entry is not None and d.ledger_entry.outcome == "reserved"
    assert d.ledger_entry.code == QUOTA_OK and d.ledger_entry.used_after == 400
    assert d.to_error_envelope() is None
    _expected_schema_ok("quota_decision", d.to_dict())
    _expected_schema_ok("quota_ledger_entry", d.ledger_entry.to_dict())

    state2 = state.apply(d)
    assert state2.used_for(DIM_MODEL_TOKENS) == 400
    assert len(state2.ledger) == 1
    assert state.used_for(DIM_MODEL_TOKENS) == 0  # 原状态不可变
    assert state2 is not state


def test_soft_warning_at_80_percent():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT, used={DIM_MODEL_TOKENS: 300})
    # 300 + 499 = 799 → 79.9%：不告警
    d0 = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 499), "r-0")
    assert d0.allowed and d0.soft_warning is False and d0.warning_code is None
    # 300 + 500 = 800 → 恰好 80%：软告警但放行
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 500), "r-1")
    assert d.allowed is True and d.code == QUOTA_OK and d.http_status == 200
    assert d.used_after == 800 and d.utilization == pytest.approx(0.8)
    assert d.soft_warning is True and d.warning_code == QUOTA_SOFT_WARNING_CODE
    assert d.hard_limit_reached is False
    assert "软告警" in d.message
    _expected_schema_ok("quota_decision", d.to_dict())
    # 从 0 直接到 900 也一样告警
    d2 = check_and_reserve_quota(plan, UsageState(tenant_id=TENANT), {"dimension": DIM_MODEL_TOKENS, "amount": 900}, "r-2")
    assert d2.allowed and d2.soft_warning is True


def test_hard_limit_reached_exactly_then_429():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT, used={DIM_MODEL_TOKENS: 800})
    # 800 + 200 = 1000（恰好 100%）：放行，标记 hard_limit_reached
    d_full = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 200), "fill")
    assert d_full.allowed is True and d_full.used_after == 1000
    assert d_full.soft_warning is True and d_full.hard_limit_reached is True
    assert d_full.remaining == 0
    state2 = state.apply(d_full)
    assert state2.used_for(DIM_MODEL_TOKENS) == 1000
    # 已 100%：任何正请求 → 429 QUOTA_EXCEEDED，余额不变
    d_over = check_and_reserve_quota(plan, state2, QuotaRequest(DIM_MODEL_TOKENS, 1), "after-full")
    assert d_over.allowed is False and d_over.code == QUOTA_EXCEEDED and d_over.http_status == 429
    assert d_over.used_before == 1000 and d_over.used_after == 1000 and d_over.remaining == 0
    assert d_over.hard_limit_reached is True and d_over.overage_billing is False
    assert d_over.ledger_entry is not None and d_over.ledger_entry.outcome == "rejected"
    assert d_over.ledger_entry.used_after == d_over.ledger_entry.used_before == 1000
    env = d_over.to_error_envelope()
    assert env is not None
    assert env["error"]["code"] == QUOTA_EXCEEDED and env["error"]["http_status"] == 429
    assert env["error"]["remaining"] == 0 and env["error"]["limit"] == 1000
    _expected_schema_ok("quota_error_envelope", env)
    _expected_schema_ok("quota_decision", d_over.to_dict())
    _expected_schema_ok("quota_ledger_entry", d_over.ledger_entry.to_dict())
    # 应用被拒决策：余额不变，账本追加 rejected 条目
    state3 = state2.apply(d_over)
    assert state3.used_for(DIM_MODEL_TOKENS) == 1000
    assert len(state3.ledger) == 2
    assert state3.ledger[-1].outcome == "rejected"


def test_over_limit_rejected_without_deducting():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT, used={DIM_MODEL_TOKENS: 800})
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 201), "over")
    assert d.allowed is False and d.code == QUOTA_EXCEEDED and d.http_status == 429
    assert d.used_before == 800 and d.used_after == 800
    assert d.remaining == 200 and d.utilization == pytest.approx(0.8)
    assert d.message and "严格拒绝" in d.message
    state2 = state.apply(d)
    assert state2.used_for(DIM_MODEL_TOKENS) == 800  # 未扣
    # 之后正常额度内请求仍可成功
    d2 = check_and_reserve_quota(plan, state2, QuotaRequest(DIM_MODEL_TOKENS, 200), "exact-rest")
    assert d2.allowed is True and d2.used_after == 1000


def test_idempotent_replay_does_not_double_charge():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT)
    first = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 100), "same-key")
    assert first.code == QUOTA_OK
    state1 = state.apply(first)
    assert state1.used_for(DIM_MODEL_TOKENS) == 100 and len(state1.ledger) == 1
    # 原样重放：不新扣、不新增账本，返回同一结果余额
    replay = check_and_reserve_quota(plan, state1, QuotaRequest(DIM_MODEL_TOKENS, 100), "same-key")
    assert replay.allowed is True and replay.code == QUOTA_IDEMPOTENCY_REPLAY
    assert replay.http_status == 200 and replay.replayed is True
    assert replay.used_before == 0 and replay.used_after == 100
    assert replay.ledger_entry is first.ledger_entry
    state2 = state1.apply(replay)
    assert state2.used_for(DIM_MODEL_TOKENS) == 100
    assert len(state2.ledger) == 1
    # 再重放一次仍一样
    replay2 = check_and_reserve_quota(plan, state2, QuotaRequest(DIM_MODEL_TOKENS, 100), "same-key")
    assert replay2.code == QUOTA_IDEMPOTENCY_REPLAY and replay2.used_after == 100
    _expected_schema_ok("quota_decision", replay.to_dict())
    # 换新 key 才真正扣
    nxt = check_and_reserve_quota(plan, state2, QuotaRequest(DIM_MODEL_TOKENS, 100), "new-key")
    assert nxt.code == QUOTA_OK and nxt.used_after == 200
    state3 = state2.apply(nxt)
    assert state3.used_for(DIM_MODEL_TOKENS) == 200 and len(state3.ledger) == 2
    # 重放不应被当成「再扣 100」而触发 429
    big_plan = _plan(150)
    s = UsageState(tenant_id=TENANT)
    a = check_and_reserve_quota(big_plan, s, QuotaRequest(DIM_MODEL_TOKENS, 150), "fill-once")
    s = s.apply(a)
    b = check_and_reserve_quota(big_plan, s, QuotaRequest(DIM_MODEL_TOKENS, 150), "fill-once")
    assert b.allowed is True and b.code == QUOTA_IDEMPOTENCY_REPLAY and b.used_after == 150


def test_idempotency_conflict_same_key_different_request():
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT)
    first = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 100), "key-x")
    state1 = state.apply(first)
    # 同 key 不同金额 → 409 IDEMPOTENCY_CONFLICT，不扣
    c1 = check_and_reserve_quota(plan, state1, QuotaRequest(DIM_MODEL_TOKENS, 150), "key-x")
    assert c1.allowed is False and c1.code == QUOTA_IDEMPOTENCY_CONFLICT and c1.http_status == 409
    assert c1.ledger_entry is None and c1.replayed is True
    assert c1.used_before == 100 and c1.used_after == 100
    env = c1.to_error_envelope()
    assert env is not None and env["error"]["code"] == QUOTA_IDEMPOTENCY_CONFLICT
    _expected_schema_ok("quota_error_envelope", env)
    _expected_schema_ok("quota_decision", c1.to_dict())
    assert state1.apply(c1) == state1  # 状态不变
    # 同 key 不同维度 → 409
    c2 = check_and_reserve_quota(plan, state1, QuotaRequest(DIM_EXPORTS, 1), "key-x")
    assert c2.code == QUOTA_IDEMPOTENCY_CONFLICT and c2.http_status == 409


def test_rejected_decision_is_replayed_idempotently_and_does_not_poison_other_keys():
    plan = _plan(100)
    state = UsageState(tenant_id=TENANT)
    rej = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 200), "too-big")
    assert rej.allowed is False and rej.code == QUOTA_EXCEEDED
    state1 = state.apply(rej)
    assert state1.used_for(DIM_MODEL_TOKENS) == 0
    assert len(state1.ledger) == 1 and state1.ledger[0].outcome == "rejected"
    # 同一 key 重放：维持拒绝、不新增账本
    rej2 = check_and_reserve_quota(plan, state1, QuotaRequest(DIM_MODEL_TOKENS, 200), "too-big")
    assert rej2.allowed is False and rej2.code == QUOTA_EXCEEDED and rej2.http_status == 429
    assert rej2.replayed is True and rej2.ledger_entry is rej.ledger_entry
    assert state1.apply(rej2) == state1
    # 其他 key 仍可正常预留
    ok = check_and_reserve_quota(plan, state1, QuotaRequest(DIM_MODEL_TOKENS, 50), "fine")
    assert ok.allowed is True and ok.used_after == 50


def test_never_negative_balance_and_overage_billing_forbidden():
    with pytest.raises(InvariantViolation) as exc:
        QuotaRequest(DIM_MODEL_TOKENS, -1)
    assert exc.value.code in ("NEGATIVE_BALANCE", "INVALID_NUMBER")
    with pytest.raises(InvariantViolation):
        QuotaRequest(DIM_MODEL_TOKENS, 0)
    with pytest.raises(InvariantViolation):
        QuotaRequest(DIM_MODEL_TOKENS, float("nan"))
    with pytest.raises(InvariantViolation):
        QuotaRequest(DIM_MODEL_TOKENS, float("inf"))
    with pytest.raises(InvariantViolation) as exc2:
        QuotaRequest("gpu_hours", 1)
    assert exc2.value.code == "UNKNOWN_DIMENSION"
    # 纯用量映射里的负值同样拒绝
    with pytest.raises(InvariantViolation) as exc3:
        check_and_reserve_quota(_plan(100), {DIM_MODEL_TOKENS: -1}, QuotaRequest(DIM_MODEL_TOKENS, 1), "k", tenant_id=TENANT)
    assert exc3.value.code == "NEGATIVE_BALANCE"
    # QuotaDecision 不允许把 overage_billing 置 True
    plan = _plan(100)
    d = check_and_reserve_quota(plan, UsageState(tenant_id=TENANT), QuotaRequest(DIM_MODEL_TOKENS, 10), "k-ok")
    with pytest.raises(InvariantViolation) as exc4:
        type(d)(**{**d.__dict__, "overage_billing": True})
    assert exc4.value.code == "OVERAGE_BILLING_FORBIDDEN"
    assert d.overage_billing is False
    # 被拒请求永不产生负余额
    over = check_and_reserve_quota(plan, UsageState(tenant_id=TENANT, used={DIM_MODEL_TOKENS: 90}), QuotaRequest(DIM_MODEL_TOKENS, 50), "k-over")
    assert over.allowed is False and over.used_after >= 0 and over.remaining >= 0


def test_float_noise_tolerance_at_exact_limit():
    plan = DRAFT_PLANS["free"].with_limits(storage_gb_month=0.3)
    state = UsageState(tenant_id=TENANT, used={DIM_STORAGE_GB_MONTH: 0.1})
    # 0.1 + 0.2 在 IEEE-754 下是 0.30000000000000004，不应被误判超限
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_STORAGE_GB_MONTH, 0.2), "float-1")
    assert d.allowed is True and d.used_after == pytest.approx(0.3)
    assert d.utilization == pytest.approx(1.0)
    assert d.hard_limit_reached is True
    # 再多 0.01 必拒
    state2 = state.apply(d)
    d2 = check_and_reserve_quota(plan, state2, QuotaRequest(DIM_STORAGE_GB_MONTH, 0.01), "float-2")
    assert d2.allowed is False and d2.code == QUOTA_EXCEEDED
    _expected_schema_ok("quota_decision", d.to_dict())


def test_concurrent_jobs_and_exports_dimensions():
    plan = DRAFT_PLANS["free"]  # concurrent_jobs=1, exports=20
    state = UsageState(tenant_id=TENANT)
    first = check_and_reserve_quota(plan, state, QuotaRequest(DIM_CONCURRENT_JOBS, 1), "c-1")
    assert first.allowed and first.used_after == 1 and first.hard_limit_reached
    state = state.apply(first)
    second = check_and_reserve_quota(plan, state, QuotaRequest(DIM_CONCURRENT_JOBS, 1), "c-2")
    assert second.allowed is False and second.code == QUOTA_EXCEEDED and second.dimension == DIM_CONCURRENT_JOBS
    # exports：20 次到顶，第 21 次 429
    state_ex = UsageState(tenant_id=TENANT)
    for i in range(20):
        dec = check_and_reserve_quota(plan, state_ex, QuotaRequest(DIM_EXPORTS, 1), f"ex-{i}")
        assert dec.allowed is True, i
        state_ex = state_ex.apply(dec)
    assert state_ex.used_for(DIM_EXPORTS) == 20
    dec_over = check_and_reserve_quota(plan, state_ex, QuotaRequest(DIM_EXPORTS, 1), "ex-20")
    assert dec_over.allowed is False and dec_over.http_status == 429
    # 独立维度互不影响：model_tokens 仍为 0
    assert state_ex.used_for(DIM_MODEL_TOKENS) == 0
    # 软告警：exports 16/20 = 80%
    d80 = check_and_reserve_quota(plan, UsageState(tenant_id=TENANT, used={DIM_EXPORTS: 15}), QuotaRequest(DIM_EXPORTS, 1), "ex-80")
    assert d80.allowed and d80.soft_warning and d80.warning_code == QUOTA_SOFT_WARNING_CODE


def test_metering_accepts_mapping_and_numeric_request_forms():
    plan = _plan(100)
    # 请求映射键名必须是 dimension/amount
    with pytest.raises(InvariantViolation) as exc:
        check_and_reserve_quota(plan, {DIM_MODEL_TOKENS: 10}, {DIM_MODEL_TOKENS: 5}, "k1", tenant_id=TENANT)
    assert exc.value.code == "INVALID_REQUEST"
    d = check_and_reserve_quota(
        plan, {DIM_MODEL_TOKENS: 10}, {"dimension": DIM_MODEL_TOKENS, "amount": 5}, "k1", tenant_id=TENANT
    )
    assert d.allowed and d.used_after == 15
    d_num = check_and_reserve_quota(plan, {DIM_MODEL_TOKENS: 10}, 5, "k2", tenant_id=TENANT, dimension=DIM_MODEL_TOKENS)
    assert d_num.allowed and d_num.used_after == 15
    # 纯映射不给 tenant_id → 拒绝（fail-closed）
    with pytest.raises(InvariantViolation) as exc2:
        check_and_reserve_quota(plan, {DIM_MODEL_TOKENS: 10}, {"dimension": DIM_MODEL_TOKENS, "amount": 5}, "k3")
    assert exc2.value.code == "TENANT_ID_REQUIRED"
    # 数值请求不给 dimension → 拒绝
    with pytest.raises(InvariantViolation) as exc3:
        check_and_reserve_quota(plan, UsageState(tenant_id=TENANT), 5, "k4")
    assert exc3.value.code == "DIMENSION_REQUIRED"
    # dimension 与 QuotaRequest 不一致 → 拒绝
    with pytest.raises(InvariantViolation) as exc4:
        check_and_reserve_quota(
            plan, UsageState(tenant_id=TENANT), QuotaRequest(DIM_MODEL_TOKENS, 5), "k5", dimension=DIM_EXPORTS
        )
    assert exc4.value.code == "DIMENSION_MISMATCH"
    # 非法 requested 形状
    with pytest.raises(InvariantViolation):
        check_and_reserve_quota(plan, UsageState(tenant_id=TENANT), "5", "k6")  # type: ignore[arg-type]
    with pytest.raises(InvariantViolation):
        check_and_reserve_quota("not-a-plan", UsageState(tenant_id=TENANT), QuotaRequest(DIM_MODEL_TOKENS, 1), "k7")  # type: ignore[arg-type]


def test_metering_cross_tenant_and_bad_idempotency_key():
    plan = _plan(100)
    state = UsageState(tenant_id=TENANT)
    with pytest.raises(CrossTenantAccessError):
        check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 1), "k1", tenant_id=OTHER_TENANT)
    # decision 跨租户 apply 被拒
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 1), "k1")
    with pytest.raises(CrossTenantAccessError):
        UsageState(tenant_id=OTHER_TENANT).apply(d)
    for bad_key in ("", "bad\nkey", "x" * 129, None, 123):
        with pytest.raises(InvariantViolation) as exc:
            check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 1), bad_key)  # type: ignore[arg-type]
        assert exc.value.code == "INVALID_IDEMPOTENCY_KEY"
    # 未知维度用量
    with pytest.raises(InvariantViolation) as exc2:
        check_and_reserve_quota(plan, {DIM_MODEL_TOKENS: 0, "gpu": 1}, QuotaRequest(DIM_MODEL_TOKENS, 1), "k", tenant_id=TENANT)  # type: ignore[dict-item]
    assert exc2.value.code == "UNKNOWN_DIMENSION"


# =========================================================================== #
# 7) 审计日志
# =========================================================================== #
def test_audit_event_contract_and_schema():
    ev = AuditEvent.new(
        tenant_id=TENANT,
        actor_principal_id="u-editor",
        action="project:write",
        resource_type="project",
        resource_id="proj-1",
        decision="allow",
        reason_code=AUTH_ALLOWED,
        occurred_at="2027-01-01T09:00:00Z",
        request_id="req-1",
    )
    payload = ev.to_dict()
    _expected_schema_ok("audit_event", payload)
    # 携带全部必填审计要素：谁 / 何时 / 何租户 / 何资源 / 决定
    for key in ("actor_principal_id", "occurred_at", "tenant_id", "resource_type", "resource_id", "decision", "reason_code"):
        assert key in payload and payload[key]
    assert set(AUDIT_DECISIONS) == {"allow", "deny"}
    assert "project" in AUDIT_RESOURCE_TYPES and "job" in AUDIT_RESOURCE_TYPES and "auth" in AUDIT_RESOURCE_TYPES
    with pytest.raises(InvariantViolation):
        AuditEvent.new(
            tenant_id=TENANT, actor_principal_id="u1", action="bad action", resource_type="project",
            resource_id="proj-1", decision="allow", reason_code="OK",
        )
    with pytest.raises(InvariantViolation):
        AuditEvent.new(
            tenant_id=TENANT, actor_principal_id="u1", action="project:write", resource_type="galaxy",
            resource_id="proj-1", decision="allow", reason_code="OK",
        )
    with pytest.raises(InvariantViolation):
        AuditEvent.new(
            tenant_id=TENANT, actor_principal_id="u1", action="project:write", resource_type="project",
            resource_id="proj-1", decision="maybe", reason_code="OK",
        )
    # 拒绝审计（跨租户）
    deny_ev = AuditEvent.new(
        tenant_id=TENANT, actor_principal_id="u-owner", action="auth:deny", resource_type="auth",
        resource_id="tenant-b", decision="deny", reason_code=AUTH_CROSS_TENANT_DENIED, occurred_at="2027-01-01T09:00:01Z",
    )
    _expected_schema_ok("audit_event", deny_ev.to_dict())


# =========================================================================== #
# 8) 契约 JSON Schema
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


def test_cloud_contract_schema_structure_and_closed_objects():
    path = cloud_contract_schema_path()
    assert path == REPO_ROOT / "docs" / "schema" / "cloud_contract.v1.schema.json"
    assert path.exists()
    schema = load_cloud_contract_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1"
    assert schema["type"] == "object" and schema["additionalProperties"] is False
    assert set(schema["required"]) == {"schema_version", "kind", "payload"}
    assert schema["properties"]["schema_version"]["const"] == CLOUD_CONTRACT_VERSION
    assert set(schema["properties"]["kind"]["enum"]) == set(CONTRACT_KINDS)
    assert set(CONTRACT_KINDS.values()) <= set(schema["$defs"])
    assert set(schema["$defs"]) - set(CONTRACT_KINDS.values()) == {"Id", "IdempotencyKey", "Timestamp"}
    # 全层级对象闭合：凡是 type=object 的节点必须 additionalProperties: false
    # （例外：信封的 payload 是占位对象，由 allOf 的 if/then 绑定到各自闭合的 $defs）
    for node_path, node in _walk_schema_nodes(schema):
        if node_path == "$.properties.payload":
            continue
        if isinstance(node, dict) and node.get("type") == "object":
            assert node.get("additionalProperties") is False, f"{node_path} 未闭合 additionalProperties:false"
    object_defs = [k for k, v in schema["$defs"].items() if v.get("type") == "object"]
    assert len(object_defs) == 10
    for name in object_defs:
        assert schema["$defs"][name]["additionalProperties"] is False, name
    # 10 个 kind 都有对应的 if/then 绑定
    bound = set()
    for sub in schema["allOf"]:
        bound.add(sub["if"]["properties"]["kind"]["const"])
    assert bound == set(CONTRACT_KINDS)


def test_cloud_contract_schema_positive_and_negative_samples():
    schema = load_cloud_contract_schema()
    # 正例：全部模型 to_dict + 信封
    _expected_schema_ok("tenant", Tenant(tenant_id="t-1", name="T", plan_tier="team").to_dict())
    _expected_schema_ok("principal", _principal("service_agent").to_dict())
    _expected_schema_ok("api_key", ApiKey(key_id="k-1", tenant_id="t-1", principal_id="sa-1", scopes={"job:submit"}).to_dict())
    _expected_schema_ok("quota_plan", DRAFT_PLANS["enterprise"].to_dict())
    _expected_schema_ok("cloud_job", _job_in_state("succeeded").to_dict())
    _expected_schema_ok("audit_event", AuditEvent.new(
        tenant_id="t-1", actor_principal_id="u-1", action="job:submit", resource_type="job",
        resource_id="job-1", decision="allow", reason_code=AUTH_ALLOWED, occurred_at="2027-01-01T00:00:00Z",
    ).to_dict())

    # 负例：信封层
    base = {"schema_version": CLOUD_CONTRACT_VERSION, "kind": "tenant", "payload": Tenant(tenant_id="t-1", name="T").to_dict()}
    from ais.spec.schema import lightweight_validate

    assert lightweight_validate(base, schema, schema, "$") == []
    assert lightweight_validate({**base, "schema_version": "cloud-contract.v2"}, schema, schema, "$")
    assert lightweight_validate({**base, "kind": "unknown_kind"}, schema, schema, "$")
    assert lightweight_validate({**base, "extra": 1}, schema, schema, "$")
    assert lightweight_validate({"schema_version": CLOUD_CONTRACT_VERSION, "kind": "tenant"}, schema, schema, "$")
    # kind 与 payload 不匹配 → 被 then 分支拦
    mismatch = {"schema_version": CLOUD_CONTRACT_VERSION, "kind": "cloud_job", "payload": base["payload"]}
    assert lightweight_validate(mismatch, schema, schema, "$")

    # 负例：各 $def
    bad_jobs = [
        {**_job().to_dict(), "tenant_id": "BAD TENANT"},
        {**_job().to_dict(), "status": "paused"},
        {**_job().to_dict(), "status": "failed"},  # if/then 要求 error_code
        {**_job().to_dict(), "status": "leased"},  # if/then 要求 lease_owner
        {**_job().to_dict(), "result_ref": "s3://bucket/tenants/tenant-a/projects/proj-1/x.step"},
        {**_job().to_dict(), "unknown_field": 1},
        {**_job().to_dict(), "attempts": -1},
        {**_job().to_dict(), "idempotency_key": "bad\nkey"},
    ]
    for bad in bad_jobs:
        assert validate_cloud_document("cloud_job", bad), bad
    assert validate_cloud_document("tenant", {"tenant_id": "BIG", "name": "x", "plan_tier": "free", "status": "active"})
    assert validate_cloud_document("tenant", {"tenant_id": "t1", "name": "", "plan_tier": "free", "status": "active"})
    assert validate_cloud_document("principal", {
        "principal_id": "sa-1", "tenant_id": "t1", "role": "service_agent", "kind": "service_agent", "revoked": False
    })  # 缺 scopes
    assert validate_cloud_document("api_key", {
        "key_id": "k1", "tenant_id": "t1", "principal_id": "sa-1", "scopes": ["job:read"], "revoked": True, "key_prefix": "ais_"
    })  # revoked 缺 revoked_at
    assert validate_cloud_document("quota_ledger_entry", {
        "entry_id": "e1", "tenant_id": "t1", "plan_tier": "free", "dimension": "model_tokens",
        "amount": 10, "used_before": 0, "used_after": -1, "outcome": "reserved", "code": "OK", "idempotency_key": "k",
    })
    assert validate_cloud_document("quota_decision", {
        **check_and_reserve_quota(_plan(100), UsageState(tenant_id="t1"), QuotaRequest("model_tokens", 1), "k").to_dict(),
        "overage_billing": True,
    })


# =========================================================================== #
# 9) 蓝图文档存在性与关键章节 / 关键词 / 诚实声明
# =========================================================================== #
def test_blueprint_doc_exists_and_has_all_six_sections_in_order():
    assert DOC_PATH.exists()
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert len(doc) > 12_000
    headings = [
        "## 1. 多用户 / 租户隔离（Tenant Isolation）",
        "## 2. 账号与权限（Auth & RBAC）",
        "## 3. 配额与计费口径（Quota & Metering）",
        "## 4. 任务队列与存储（Queue & Storage）",
        "## 5. 部署拓扑与成本估算（Deployment Topology & Cost Estimate）",
        "## 6. 威胁模型与迁移路径（Threat Model & Migration Path）",
    ]
    positions = [doc.find(h) for h in headings]
    assert all(p >= 0 for p in positions), positions
    assert positions == sorted(positions)


@pytest.mark.parametrize(
    "group,keywords",
    [
        ("§1 租户隔离", ["行级隔离", "tenant_id", "RLS", "tenants/{tenant_id}/projects/{project_id}/","前缀隔离", "per-job", "无状态 worker", "cgroup", "seccomp", "AppContainer", "Firecracker", "microVM", "逻辑隔离", "强隔离", "付费企业档"]),
        ("§2 账号权限", ["OIDC", "SSO", "短效 JWT", "HttpOnly", "SameSite", "owner", "admin", "editor", "viewer", "service_agent", "项目级 ACL", "API Key", "作用域", "吊销", "审计日志", "CROSS_TENANT_DENIED", "fail-closed"]),
        ("§3 配额计费", ["sandbox_cpu_seconds", "model_tokens", "storage_gb_month", "concurrent_jobs", "exports", "Free", "Pro", "Team", "Enterprise", "幂等", "80%", "软告警", "100%", "429", "QUOTA_EXCEEDED", "超额扣费", "负余额"]),
        ("§4 队列存储", ["queued", "leased", "running", "succeeded", "failed", "canceled", "timed_out", "ALLOWED_JOB_TRANSITIONS", "Redis", "Postgres", "SQS", "死信队列", "DLQ", "幂等键", "生命周期", "SSE-S3", "SSE-KMS", "KMS", "RLS"]),
        ("§5 部署成本", ["Compose", "10 人", "ECS", "K8s", "100–1,000 人", "多 AZ", "参考配置", "公开价格区间", "参考估算，不含真实采购", "未签约未采购"]),
        ("§6 威胁迁移", ["STRIDE", "跨租户越权", "STEP 炸弹", "提示词注入", "API Key 泄露", "Local Agent 劫持", "GPL", "双写", "零停机", "契约兼容", "回滚", "4 步"]),
    ],
)
def test_blueprint_doc_contains_required_keywords(group: str, keywords: list[str]):
    doc = DOC_PATH.read_text(encoding="utf-8")
    _assert_fields_present(doc, keywords)


def test_blueprint_doc_cost_disclaimer_repeated_and_no_deploy_commands():
    doc = DOC_PATH.read_text(encoding="utf-8")
    disclaimer = "公开参考估算，未签约未采购，实际以签约账单为准"
    assert doc.count(disclaimer) >= 3
    assert "参考估算，不含真实采购" in doc
    assert "未签约未采购" in doc
    # 「不做真上云」声明
    for phrase in ("只做蓝图，绝不真上云", "零外部服务", "零域名", "零付款", "零真实密钥"):
        assert phrase in doc, phrase
    # 不得包含任何可执行部署命令（本棒红线）
    for forbidden in (
        "docker push",
        "kubectl apply",
        "terraform apply",
        "git push",
        "aws ecs",
        "gcloud ",
        "az vm ",
        "curl -X POST",
    ):
        assert forbidden not in doc, forbidden
    # 文档不得要求 / 声称已产生费用或已采购
    assert "已采购" not in doc and "已付款" not in doc


def test_blueprint_doc_matches_code_constants():
    doc = DOC_PATH.read_text(encoding="utf-8")
    # 角色、权限、维度、状态、决策码、档位都在文档出现
    _assert_fields_present(doc, list(ROLES))
    _assert_fields_present(doc, list(PERMISSIONS))
    _assert_fields_present(doc, list(QUOTA_DIMENSIONS))
    _assert_fields_present(doc, list(JOB_STATUSES))
    _assert_fields_present(
        doc,
        [
            AUTH_ALLOWED, AUTH_CROSS_TENANT_DENIED, AUTH_PRINCIPAL_REVOKED, AUTH_SCOPE_DENIED,
            AUTH_ROLE_DENIED, AUTH_PROJECT_ACL_DENIED, AUTH_PROJECT_ID_REQUIRED, AUTH_UNKNOWN_ACTION,
            AUTH_INVALID_PRINCIPAL, AUTH_RESOURCE_TENANT_REQUIRED, AUTH_INVALID_RESOURCE,
            QUOTA_OK, QUOTA_EXCEEDED, QUOTA_IDEMPOTENCY_REPLAY, QUOTA_IDEMPOTENCY_CONFLICT,
            QUOTA_SOFT_WARNING_CODE,
        ],
    )
    # 四档配额数字与 DRAFT_PLANS 对齐（抽查 token / 并发）
    for tier in PLAN_TIERS:
        plan = DRAFT_PLANS[tier]
        assert f"{int(plan.limit_for(DIM_MODEL_TOKENS)):,}" in doc, tier
        assert f"{int(plan.limit_for(DIM_CONCURRENT_JOBS)):,}" in doc, tier
    assert "2,000,000" in doc and "50,000" in doc
    # 关键契约常量
    assert ID_PATTERN.replace("^", "").replace("$", "") in doc or "^[a-z0-9][a-z0-9_-]{0,62}$" in doc
    assert "cloud-contract.v1" in doc


# =========================================================================== #
# 10) 纯 stdlib / 零网络 / 不改 server.py 默认行为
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


def test_cloud_package_has_no_network_db_or_runtime_wiring():
    py_files = sorted(CLOUD_PKG.glob("*.py"))
    # 第一棒 4 个模块必须在；第二棒增补 ledger.py 与 queue_contract.py；第三棒增补 observability.py 与 service_contract.py（纯 stdlib）
    assert {"__init__.py", "models.py", "rbac.py", "metering.py"} <= {p.name for p in py_files}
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
        assert "ais.server" not in src
        assert "docker " not in src and "kubectl" not in src
    # 不新增依赖：pyproject 未出现云端相关包
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    for dep in ("boto3", "psycopg", "sqlalchemy", "redis", "kubernetes"):
        assert dep not in pyproject
    # 服务器默认行为未改：ais/server.py 不 import ais.cloud、没有 cloud 路由
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "ais.cloud" not in server_src
    assert "ais/cloud" not in server_src
    assert "/api/cloud" not in server_src and "/api/v3" not in server_src


def test_cloud_operations_make_zero_socket_calls(monkeypatch):
    def _boom(*args, **kwargs):  # pragma: no cover - 被调用即失败
        raise AssertionError("云端契约代码不应创建任何 socket")

    monkeypatch.setattr(socket, "socket", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(socket, "getaddrinfo", _boom)

    owner = _principal("owner")
    assert authorize(owner, "project:write", TENANT, resource_project_id="proj-1").allowed
    assert authorize(owner, "project:write", OTHER_TENANT).code == AUTH_CROSS_TENANT_DENIED
    plan = _plan(1000)
    state = UsageState(tenant_id=TENANT)
    d = check_and_reserve_quota(plan, state, QuotaRequest(DIM_MODEL_TOKENS, 800), "net-1")
    state = state.apply(d)
    assert d.soft_warning
    job = _job().transition("leased", lease_owner="worker-1").transition("running").transition(
        "succeeded", result_ref=object_prefix(TENANT, "proj-1") + "out/part.step"
    )
    assert validate_cloud_document("cloud_job", job.to_dict()) == []
    assert validate_cloud_document("quota_decision", d.to_dict()) == []
    assert load_cloud_contract_schema()["$id"] == "urn:ai-design-studio:schema:cloud-contract:v1"
