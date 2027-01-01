# Phase 5 云端蓝图 — 多用户云端化架构设计与契约草案

> **状态**：Phase 5 第一棒 · **纯蓝图 + 纯契约草案**（分支 `feat/phase5-cloud-blueprint`，基线 `main @ 9be14a0`）。
> **只做蓝图，绝不真上云**：本文档与配套代码 **零外部服务、零域名、零付款、零真实密钥、零部署命令**；不 push、不合 `main`，等审阅。
> **成本口径（全文适用）**：文中出现的所有金额均为 **「公开参考估算，未签约未采购，实际以签约账单为准」**，属 **参考估算，不含真实采购**；不是任何云厂商报价单，也不是对用户的采购建议，未经用户批准不发生任何费用。
> **配套交付**：
> - 纯契约 / 数据模型模块：`ais/cloud/models.py`、`ais/cloud/rbac.py`、`ais/cloud/metering.py`、`ais/cloud/__init__.py`（纯 stdlib / dataclass / 确定性校验，**不启任何外部连接**，**不改 `ais/server.py` 默认行为**）。
> - 纯契约 JSON Schema：`docs/schema/cloud_contract.v1.schema.json`（Draft 2020-12 风格，`additionalProperties: false` 全闭合）。
> - 单测：`tests/unit/test_phase5_cloud_blueprint.py`（零外部网络调用；覆盖 RBAC 角色矩阵、跨租户严格拒绝、状态机合法/非法转换、配额幂等扣减/软告警/硬限流、文档章节与 Schema 合法性）。
> - **6 个红线文件 0 字节改动**：`ais/llm/prompts.py`、`ais/checks/assertions.py`、`docs/schema/prompt_lock.m3_v2.json`、`docs/schema/prompt_lock.m3_v3.json`、`docs/schema/prompt_lock.m3_v4.json`、`.github/workflows/ci.yml`。

---

## 0. 现状基线与设计原则

### 0.1 单机本地版现状（`9be14a0`）

- **单机 FastAPI + 本地文件存储**：`ais/server.py` → `create_app()`，项目数据落在 `data/projects/{project_id}/`（`project.json` / `spec.json` / `versions/v{n}/...`）；无账号、无租户、无计费。
- **确定性建模链**：`PartSpec（Draft 2020-12 结构校验 + 语义校验层）→ build123d 0.15.0 建模 → C1–C5 硬门禁自检 → STEP/STL/DXF/SVG/GLB`；改参 0 次 LLM。
- **沙箱**：`ais/sandbox/` —— Linux subprocess + rlimit + audit hook + 独立 workdir + 默认断网；Windows 侧有 AppContainer + Job Object 的 CI-only spike（`scripts/spike_windows_appcontainer.py`）；`docker/Dockerfile.sandbox` 提供非 root + `--network=none --read-only` 参考镜像。
- **双大脑**：云端 OpenAI-compatible 与本地模型同一接口；Key 仅存本地、日志脱敏；`ApprovalGate` 管四类红线（发布 GitHub / 安装软件 / 产生费用 / 删除文件）。
- **Phase 4 Local Agent 桥接**：`ais/bridge/`（仅 127.0.0.1 绑定、token 校验、dry-run 永远 `executed=false`）。
- **结论**：Phase 5 的云端化是**在本地版之上加一层可选的多用户托管能力**，不是重写；本地优先（local-first）与自托管继续保留。

### 0.2 六条设计原则

1. **默认本地优先、云端可选**：不开云端就是现在的 `9be14a0`；云端能力全部走增量契约（`cloud-contract.v1`），老 API `/api`、`/api/v2` 保持兼容。
2. **fail-closed（严格默认拒绝）**：授权、配额、状态机、对象前缀，凡不能确认的一律拒绝并给出稳定大写机器码（如 `CROSS_TENANT_DENIED`、`QUOTA_EXCEEDED`、`INVALID_JOB_TRANSITION`）。
3. **诚实可用性**：不把「逻辑隔离」吹成「强隔离」；不把「草案数字」写成「已签约价格」；模型 / 任务失败必须带 `error_code`，绝不伪造成功。
4. **三平面隔离**：控制面（账号 / RBAC / 配额 / 审计）、数据面（Postgres 行级隔离 + 对象存储前缀隔离）、计算面（per-job 无状态沙箱容器 / microVM）。
5. **零超额扣费**：配额 80% 软告警、100% 硬限流 `429 QUOTA_EXCEEDED`；`overage_billing` 在契约里永远 `false`；负余额在模型层直接抛错。
6. **许可证干净**：主仓 Apache-2.0；托管组件与依赖继续跑 `scripts/license_scan.py`（0 个 GPL/AGPL 强传染）；GPL 组件只允许独立进程外挂，绝不进主依赖闭包。

### 0.3 本棒交付与「不做」

| 做（本棒） | 不做（本棒红线） |
|---|---|
| 架构蓝图（本文件六章） | 任何云账号 / 域名 / DNS / 证书 / 付款 / 真实密钥 |
| 纯契约数据模型 `ais/cloud/`（stdlib / dataclass） | 任何外部网络调用、数据库连接、对象存储连接 |
| Draft 2020-12 契约 Schema + 确定性单测 | 修改 `ais/server.py` 默认行为 / 挂新路由 |
| 成本公开参考估算（带免责声明） | Dockerfile 推送、云部署 / 基础设施变更命令（本棒不提供任何可执行部署命令） |
| 6 个红线文件 0 字节改动 | 改 Prompt / 断言 / 锁文件 / CI workflow |

---

## 1. 多用户 / 租户隔离（Tenant Isolation）

> 目标：**任何租户的请求在任何一层都不能读到、改到、猜到另一租户的数据**。核心边界是 `tenant_id`（安全标识符正则 `^[a-z0-9][a-z0-9_-]{0,62}$`，不含 `/`、`.`、空白，从源头杜绝前缀穿越，定义在 `ais/cloud/models.py::ID_PATTERN`）。

### 1.1 三平面隔离总览

| 平面 | 载体 | 隔离手段 | 对应契约 / 代码 |
|---|---|---|---|
| 控制面 | API 进程、授权层 | 短效 JWT + RBAC + 项目级 ACL + 作用域 | `ais/cloud/rbac.py::authorize` |
| 数据面-元数据 | Postgres | 每表 `tenant_id NOT NULL` + **RLS 行级隔离** + 应用层 `SET LOCAL` 双保险 | 本文 §1.2、§4.5 |
| 数据面-对象 | S3 兼容对象存储 | **前缀隔离** `tenants/{tenant_id}/projects/{project_id}/` + STS 临时凭证前缀条件 | `models.py::object_prefix`、`CloudJob.result_ref` 校验 |
| 计算面 | 无状态 worker | **per-job 一次性沙箱容器**（cgroup v2 + seccomp + 断网 + 只读根） | 本文 §1.4、现有 `ais/sandbox/` |
| 计量面 | 配额账本 | 账本条目带 `tenant_id`，跨租户记账 / 重放直接 `CROSS_TENANT_DENIED` | `models.py::UsageState`、`metering.py` |
| 审计面 | 审计日志 | 每条 `AuditEvent` 必带 `tenant_id` + `actor_principal_id` + `resource_id` | `models.py::AuditEvent` |

### 1.2 元数据行级隔离：Postgres RLS + `tenant_id`

**硬规则**：

1. 所有业务表第一列 `tenant_id text NOT NULL`，并以 `tenant_id` 作为复合主键 / 唯一键前缀（如 `PRIMARY KEY (tenant_id, project_id)`、`UNIQUE (tenant_id, idempotency_key)`）。
2. 每张表 **启用并强制** 行级安全：`ALTER TABLE ... ENABLE ROW LEVEL SECURITY; ALTER TABLE ... FORCE ROW LEVEL SECURITY;`（`FORCE` 让表 owner 也受策略约束，防「应用连的是 owner 账号」绕过）。
3. 策略用会话变量 `app.tenant_id`（每个事务 `SET LOCAL app.tenant_id = '<tenant_id>'`）；**`USING` 管读、`WITH CHECK` 管写**，两者都写，缺一不可。
4. 应用连接**不得**用 `SUPERUSER` / `BYPASSRLS` 角色；迁移用独立 owner 角色，应用用受限角色。
5. **连接池注意**：PgBouncer 事务池化下，`SET LOCAL` 必须与业务语句在**同一事务**里；禁止会话级 `SET` 残留串租户（这是最常见的跨租户泄漏源）。连接归还前可加 `DISCARD ALL` 兜底。
6. 应用层双保险：所有查询仍显式 `WHERE tenant_id = $1`；仓储层从授权后的 `Principal.tenant_id` 取，**绝不从请求体 / query 参数取 `tenant_id`**。
7. **测试门禁**：每个表准备两个租户的种子数据，用租户 A 的会话查 / 改 / 删租户 B 的行，断言 0 行 / 报错。

```sql
-- 示意：项目表（节选；完整表设计概要见 §4.5）
CREATE TABLE projects (
  tenant_id   text NOT NULL CHECK (tenant_id ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
  project_id  text NOT NULL CHECK (project_id ~ '^[a-z0-9][a-z0-9_-]{0,62}$'),
  name        text NOT NULL,
  created_by  text NOT NULL,
  PRIMARY KEY (tenant_id, project_id)
);
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects FORCE ROW LEVEL SECURITY;
CREATE POLICY tenant_isolation ON projects
  USING (tenant_id = current_setting('app.tenant_id', true))
  WITH CHECK (tenant_id = current_setting('app.tenant_id', true));

-- 每个事务开头（与业务语句同事务）：
-- SET LOCAL app.tenant_id = 'tenant-a';
```

### 1.3 对象存储前缀隔离

- **强制布局**：`s3://<bucket>/tenants/{tenant_id}/projects/{project_id}/...`（`ais/cloud/models.py::object_prefix(tenant_id, project_id)` 是唯一生成器）。
  - 版本产物：`tenants/{tid}/projects/{pid}/versions/v{n}/part.step|part.stl|check.json|preview.png`
  - 导出包：`tenants/{tid}/projects/{pid}/exports/{export_id}.zip`
  - 临时沙箱输入 / 输出：`tenants/{tid}/projects/{pid}/jobs/{job_id}/in/`、`.../out/`
- **契约级校验**：`CloudJob.result_ref` 若非空必须以上述前缀开头，否则直接抛 `RESULT_REF_OUTSIDE_TENANT_PREFIX`（`ais/cloud/models.py`）。这把「对象归属」写进了数据类型，不靠口头约定。
- **凭证层收口**：服务端按请求签发 **STS 临时凭证**，IAM 策略带条件 `s3:prefix = "tenants/${tenant_id}/*"`（或 `aws:PrincipalTag/tenant_id` 等于路径第二段）；永不给应用长期通读整个桶的密钥。
- **下载**：只发**短 TTL（如 60–300 秒）预签名 URL**，一个 URL 绑定一个对象键；预签名前先经 `authorize(principal, "artifact:read", tenant_id, resource_project_id=project_id)`。
- **防穿越**：对象键不接受客户端直接拼接；`tenant_id` / `project_id` 必须过 `ID_PATTERN`；拒绝 `..`、以 `/` 开头、含 `%2f` 的键。
- **服务端加密**：默认 `SSE-S3`（AES-256）；企业档 `SSE-KMS` + 每租户独立 CMK（见 §5 与 §6）。
- **版本与生命周期**：开启 bucket versioning（误删可回滚）；临时区 `jobs/` 7 天过期；未引用版本 30 天清理（详见 §4.4）。

### 1.4 计算面：CAD 沙箱 per-job 隔离

**运行模型**：无状态 worker 从队列领取任务 → 为**每个 job 起一次性隔离环境** → 注入只读输入 → 执行 build123d 脚本 → 收集 `/out` 产物 → 销毁环境。worker 本身不保存 job 状态（状态在 Postgres），可任意水平扩缩、随时被抢占。

| 隔离层 | 基线档（Free / Pro / Team） | 强隔离档（Enterprise，建议付费档） |
|---|---|---|
| 执行环境 | 每 job 一个一次性 OCI 容器（containerd / gVisor 可选） | 每 job 一台 **Firecracker microVM**（或 Kata Containers / gVisor 独立 sandbox） |
| 内核边界 | 共享宿主内核；user namespace + `--cap-drop=ALL` + `no-new-privileges` + seccomp 白名单 | 独立 guest 内核，硬件虚拟化（KVM）边界 |
| 网络 | `--network=none`（默认断网，无静默放行开关） | 同上 + 无任何网卡 |
| 文件系统 | 根只读 `--read-only`；仅 `/out`（tmpfs/卷）可写；输入只读挂载 | 同上，块设备直通最小化 |
| 资源上限 | **cgroup v2**：CPU quota、内存 hard limit、pids、`RLIMIT_FSIZE` | 同上（microVM 侧再加 vCPU / 内存配额） |
| 墙钟 | 45–90 s 硬超时，超时杀整个 cgroup | 同上 |
| Windows 路径 | AppContainer + Job Object（沿用 Phase 1/2 CI spike 结论） | 独立 Windows VM（仅合同约定时） |

**建议默认上限（与本地 `SandboxConfig` 对齐，云端可略放宽但必须显式配置）**：

| 项 | 本地现状（`ais/sandbox`） | 云端基线档建议 | 说明 |
|---|---|---|---|
| CPU 时间 | `RLIMIT_CPU` 30 s | cgroup `cpu.max` 折合 30–60 s；计费按 cgroup `cpu.stat` 实测 `usage_usec` | 计费维度 `sandbox_cpu_seconds` |
| 内存 | `RLIMIT_AS` 2048 MB | cgroup `memory.max` 2 GB（OOM 即杀，码 `EXEC_MEMORY_LIMIT`） | 防内存炸弹 |
| 单文件写入 | `RLIMIT_FSIZE` 64 MB | `/out` 配额 64–256 MB | 防磁盘塞满 |
| 墙钟 | 45 s | 45–90 s | 超时 `EXEC_TIMEOUT` / 任务 `timed_out` |
| 进程数 | `RLIMIT_NPROC` 64 | cgroup `pids.max` 64 | 防 fork 炸弹 |
| 网络 | audit hook 拦截 socket / DNS / 回环 | 无网卡 + seccomp 禁 `socket` | 默认断网 |
| 环境变量 | 清空，不传 Key | 清空；只注入任务级只读输入路径 | 沙箱内永远看不到 API Key |

**容器侧加固清单**：`--read-only`、`--network=none`、`--cap-drop=ALL`、`--security-opt no-new-privileges`、非 root uid、seccomp 默认档 + 仅允许建模所需 syscall、`/tmp` tmpfs `noexec,nosuid`、`--pids-limit`、cgroup v2 限额、任务结束即 `SIGKILL` 整个 cgroup 并删除容器与匿名卷。

**衔接现有实现**：Phase 1 的沙箱四要素（隔离方式 / 默认断网 / 只写任务目录 / 资源上限）与 L0 静态检查（导入白名单、禁 dunder、脚本 ≤ 8 KB）、L5 输出校验（STEP 头/大小/回读、STL 水密、只认 workdir 白名单文件）在云端**原样复用**；云端只把「进程级隔离」升级为「容器 / microVM 级隔离」，并新增：沙箱镜像以 digest 固定、以非 root 运行、镜像构建走独立 CI（本棒不构建、不推送）。

### 1.5 逻辑隔离 vs 强隔离（明确区分，不做过度承诺）

| 维度 | 逻辑隔离（共享资源 + 强制策略） | 强隔离（物理/虚拟化边界 + 专属资源） |
|---|---|---|
| 典型手段 | 单库 + RLS + 对象前缀 + 一次性容器 + 共享节点池 | 独立数据库实例（或独立 schema+实例）/ 独立桶与每租户 KMS 密钥 / 独立节点池 / 每 job Firecracker microVM / 私有网络 |
| 抗「代码 bug 导致越权」 | 靠 RLS + 应用双保险；**应用拿了 owner 连接或逻辑漏洞时边界会破** | 跨租户根本到不了同一实例 / 同一密钥 / 同一内核 |
| 抗「内核 / 容器逃逸」 | 共享内核，逃逸可波及同节点其他租户 | microVM / 独立节点把爆炸半径限制在单租户 |
| 抗「资源噪声邻居」 | cgroup 限额能挡住大部分，但共享 CPU / IO 仍有竞争 | 专属节点池 / 配额预留，性能可写进 SLA |
| 适用档位 | **Free / Pro / Team** | **Enterprise（建议付费企业档）**；合规客户可要求专属实例 |
| 诚实口径 | **不宣称是硬多租户安全边界**；文档写清共享内核与共享数据库前提 | 才是可以写进合同 / SLA 的隔离承诺 |

> **口径**：本蓝图把「逻辑隔离」作为所有档位的默认基线（必须做对：RLS + 前缀 + per-job 容器），把「强隔离」作为 **Enterprise 付费档** 的升级项（独立实例 / 每租户 KMS / 节点池 / Firecracker microVM）。**不默认承诺强隔离；不把逻辑隔离写成强隔离。**

---

## 2. 账号与权限（Auth & RBAC）

### 2.1 身份与登录：OIDC / SSO + 短效 JWT + HttpOnly Cookie

- **主登录**：OIDC Authorization Code + PKCE（兼容 Google / Microsoft / GitHub / 企业 IdP 的 OIDC / SAML→OIDC 桥）。**不自建密码库**（减少凭据泄露面）；如确需本地账号，仅支持邮箱一次性链接（magic link）或 passkey。
- **SSO**：Team / Enterprise 可配置自己的 OIDC IdP（企业 SSO），按域名 / 邀请绑定租户；SCIM 同步成员（Enterprise 可选）。
- **会话**：
  - **访问令牌 JWT**：RS256/EdDSA，**短效 10–15 分钟**，claims 含 `sub`（principal_id）、`tid`（tenant_id）、`role`、`jti`、`iat`、`exp`、`aud`、`iss`；服务端按 `kid` 轮换签名密钥。
  - **刷新令牌**：旋转式（refresh token rotation）+ 复用检测，存服务端哈希；有效期 7–30 天；登出 / 改密 / 吊销立即失效。
  - **令牌存放**：**HttpOnly + Secure + SameSite=Lax（或 Strict）Cookie**，路径限定 `/api`；**绝不进 localStorage / sessionStorage**；前端不持有 refresh token。
  - **CSRF**：Cookie 模式下用双提交 CSRF token 或 `Origin`/`Sec-Fetch-Site` 校验；状态变更接口只收 `POST/PATCH/DELETE`。
  - **CORS**：默认同源；跨源白名单精确匹配，不带通配符 + credentials。
- **浏览器之外的调用**：CLI / CI / 自动化用 **API Key**（§2.4）或 OAuth device code；API Key 只走 `Authorization: Bearer`，不放 URL query。

### 2.2 角色矩阵（`ais/cloud/models.py::ROLE_PERMISSIONS` 为唯一真相）

角色五档：`owner` / `admin` / `editor` / `viewer` / `service_agent`；权限 17 项（与 `Permission` 枚举一一对应，单测逐格断言下表）。

| 权限（`Permission`） | owner | admin | editor | viewer | service_agent |
|---|:---:|:---:|:---:|:---:|:---:|
| `tenant:read` | ✅ | ✅ | ✅ | ✅ | ❌ |
| `tenant:manage`（改租户名 / 删除租户 / 转移所有权） | ✅ | ❌ | ❌ | ❌ | ❌ |
| `member:invite` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `member:manage`（改角色 / 移除成员） | ✅ | ✅ | ❌ | ❌ | ❌ |
| `project:create` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `project:read` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `project:write` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `project:delete` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `job:submit` | ✅ | ✅ | ✅ | ❌ | ✅ |
| `job:read` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `job:cancel` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `artifact:read` | ✅ | ✅ | ✅ | ✅ | ✅ |
| `artifact:export` | ✅ | ✅ | ✅ | ❌ | ❌ |
| `apikey:manage` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `audit:read` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `billing:read` | ✅ | ✅ | ❌ | ❌ | ❌ |
| `billing:manage` | ✅ | ❌ | ❌ | ❌ | ❌ |

- **owner 唯一**：每租户恰有 1 个（或至少 1 个且转移所有权只能 owner 执行）；删除租户 / 转移所有权 / 管理计费只归 owner。
- **admin** = 除 `tenant:manage`、`billing:manage` 外的全部：日常管理成员、删项目、管 API Key、看审计与账单（只读）。
- **editor**：建项目、改 PartSpec / 改参、提交 / 取消任务、读 / 导出产物；不能管理成员 / Key / 账单 / 审计。
- **viewer**：只读（项目、任务、产物）；不能提交任务、不能导出。
- **service_agent**：机器身份（自动化 / CI / 外部 Agent）；基础权限仅 `project:read`、`job:submit`、`job:read`、`artifact:read`，并且**必须**由 API Key 的 `scopes` 进一步收窄（模型层强制 `SCOPES_REQUIRED`），**永远拿不到成员 / 计费 / Key 管理权限**。

### 2.3 项目级 ACL

- `Principal.project_ids`：
  - `None`（缺省）→ 租户内全项目有效（通常 owner / admin / 租户级 service_agent）；
  - 非 `None`（含空集）→ **白名单**：只有列出的 `project_id` 可访问；空集 = 无任何项目权限。
- 项目级动作（`PROJECT_SCOPED_PERMISSIONS`：`project:read`、`project:write`、`project:delete`、`job:submit`、`job:read`、`job:cancel`、`artifact:read`、`artifact:export`）带 ACL 的主体**必须**提供 `resource_project_id`；没给 → `PROJECT_ID_REQUIRED`，给了但不在白名单 → `PROJECT_ACL_DENIED`（均拒绝）。租户级动作（`tenant:read`、`member:*`、`apikey:manage`、`audit:read`、`billing:*`）不受项目 ACL 限制，但若带了 `resource_project_id` 且不在白名单，同样拒绝（fail-closed）。
- `authorize()` 的签名与返回：`authorize(principal, action, resource_tenant_id, *, resource_project_id=None) -> AuthDecision`（`ais/cloud/rbac.py`）。`AuthDecision` 含 `allowed`、`code`、`reason`、`matched_rule`、`http_status`（允许 200 / 拒绝 403）。

### 2.4 API Key：作用域与吊销

- **格式**：`ais_<8 位前缀>_<高熵随机体>`；数据库只存**不可逆哈希**（如 SHA-256 / Argon2id，按 key_id 查）；明文只在创建时显示一次；模型 `ApiKey` 只保存 `key_prefix`（如 `ais_ab12`）与元数据，**绝不含明文**。
- **作用域**：`scopes: list[Permission]`，是角色权限的**子集交集**：`authorize()` 在角色判断之前先查 `SCOPE_DENIED`（作用域不含即拒）。例如给 CI 的 Key 只给 `["job:submit", "job:read"]`，即使拥有者是 admin 也只能做这两件事。
- **吊销**：`revoked=true` + `revoked_at` 必填（模型层 `REVOKED_AT_REQUIRED`）；吊销即刻生效（授权层第一步之后即 `PRINCIPAL_REVOKED`）；可选 `expires_at` 到期自动失效；支持轮换（新 Key 生效、旧 Key 宽限 24 小时后吊销）。
- **审计与告警**：记录 `last_used_at` / 来源 IP 段；异常（从未用过的 Key 突然高频、跨地域）告警；日志与报错**永不打印完整 Key**（沿用现有 Key 脱敏断言口径）。
- **与 `ApiKey.to_principal()`**：把 `ApiKey` 转成带 `scopes`、`revoked`、`api_key_id` 的 `Principal`（`service_agent` 角色），交由同一个 `authorize()` 判定。

### 2.5 `authorize()` 决策顺序（fail-closed，11 步）

| 步 | 检查 | 失败码（`AuthDecision.code`） |
|---|---|---|
| 1 | 动作是 `Permission` 枚举？ | `UNKNOWN_ACTION` |
| 2 | 主体是 `Principal`？ | `INVALID_PRINCIPAL` |
| 3 | `resource_tenant_id` 非空且符合 `ID_PATTERN`？ | `RESOURCE_TENANT_REQUIRED` / `INVALID_RESOURCE` |
| 4 | `resource_tenant_id == principal.tenant_id`？ | **`CROSS_TENANT_DENIED`（立即，无例外，先于角色）** |
| 5 | 主体未吊销？ | `PRINCIPAL_REVOKED` |
| 6 | 若带 `scopes`，动作在其中？ | `SCOPE_DENIED` |
| 7 | 角色矩阵授予该动作？ | `ROLE_DENIED` |
| 8 | `resource_project_id` 形状合法？ | `INVALID_RESOURCE` |
| 9 | 若带项目 ACL，项目在白名单？ | `PROJECT_ACL_DENIED` |
| 10 | 带项目 ACL 执行项目级动作时必须给项目 id？ | `PROJECT_ID_REQUIRED` |
| 11 | 全部通过 | `ALLOWED`（`http_status=200`） |

> 跨租户在对外 HTTP 层可用 **404** 掩蔽资源存在性（避免枚举其他租户 id），但**契约决策码固定为 `CROSS_TENANT_DENIED`** 并写审计。

### 2.6 审计日志（谁 / 何时 / 何租户 / 何资源）

- **契约**：`AuditEvent`（`ais/cloud/models.py`）字段：`event_id`、`tenant_id`、`actor_principal_id`、`action`（`resource:verb`，如 `project:write`、`auth:deny`）、`resource_type`、`resource_id`、`decision`（`allow` / `deny`）、`reason_code`、`occurred_at`、`request_id`。
- **必记事件**：登录 / 登出 / 令牌刷新失败；成员邀请 / 改角色 / 移除；API Key 创建 / 吊销 / 作用域变更；项目创建 / 删除；PartSpec 保存；任务提交 / 取消 / 终态；产物下载 / 导出；配额拒绝（`QUOTA_EXCEEDED`）；跨租户拒绝（`CROSS_TENANT_DENIED`）；计费 / 配额变更；管理后台操作。
- **落盘**：Postgres `audit_events`（append-only，应用角色只 `INSERT`/`SELECT`，无 `UPDATE`/`DELETE`）；每日归档到对象存储（WORM / Object Lock 可选），保留 **热 90 天 + 冷 1 年**（Enterprise 可延至 3–7 年）；可加哈希链（`prev_hash`）做防篡改。
- **查询**：租户内 `audit:read` 可查自己租户；平台运维访问客户审计需双人审批 + 留痕。

---

## 3. 配额与计费口径（Quota & Metering）

### 3.1 计费维度（5 个，与 `QUOTA_DIMENSIONS` 一致）

| 维度（键名） | 单位 | 计量来源 | 说明 |
|---|---|---|---|
| 建模沙箱 CPU 秒 `sandbox_cpu_seconds` | CPU·秒 | 容器 cgroup v2 `cpu.stat` 的 `usage_usec` 实测，任务结束结算 | 不是墙钟；多核按核数×时间累加 |
| VLM/LLM token `model_tokens` | token | 模型服务返回的 `usage.prompt_tokens + completion_tokens`（VLM 图像 token 按厂商口径计入） | 只统计平台代付 / 平台 Key 的调用；用户自带 Key（BYOK）不计 |
| 存储 `storage_gb_month` | GB·月 | 每日对象存储清单（inventory）用量，按日终 GB 快照累加 ÷ 当月天数 | 只算产物与历史版本；`jobs/` 临时区不计 |
| 并发任务数 `concurrent_jobs` | 个（瞬时并发） | 队列 / worker 准入控制（租户级信号量），提交时校验 | 是 gauge，不是累计量；执行中与排队中可按合同约定口径 |
| 导出 PDF/SVG 次数 `exports` | 次 | 每次导出 PDF / SVG（以及可选 STEP/STL 打包导出）记 1 次 | 站内预览与改参重算不计 |

> 计量原则：**以实测账单类来源为准**（cgroup 实测、模型 usage、对象清单）；不得以「预估」代替最终账单；预占与结算的差价多退少补（见 §3.4）。

### 3.2 四档套餐草案（`DRAFT_PLANS`，非商业报价）

| 维度 | Free | Pro | Team | Enterprise |
|---|---:|---:|---:|---:|
| 沙箱 CPU 秒 / 月 | 600 | 20,000 | 200,000 | 2,000,000 |
| 模型 token / 月 | 50,000 | 2,000,000 | 20,000,000 | 200,000,000 |
| 存储 GB·月 | 0.5 | 20 | 200 | 2,000 |
| 并发任务数 | 1 | 3 | 10 | 50 |
| 导出次数 / 月 | 20 | 500 | 5,000 | 100,000 |
| 隔离档位 | 逻辑隔离 | 逻辑隔离 | 逻辑隔离 + 项目级 ACL / 审计导出 | **强隔离**（独立实例 / 每租户 KMS / 节点池 / microVM） |
| SLA | 不承诺 | 99.5%（草案） | 99.5%（草案） | 99.9%（草案，可谈） |

> 上述数字与 `ais/cloud/models.py::DRAFT_PLANS` 完全一致，属**草案样例**；Enterprise 上限以合同谈判为准，可逐租户覆写（`QuotaPlan.with_limits`）。价格不在代码里硬编码；**所有成本为公开参考估算，未签约未采购，实际以签约账单为准**。

### 3.3 幂等扣减、软告警 80%、硬限流 100%

核心纯函数：`check_and_reserve_quota(plan, current_usage, requested, idempotency_key)`（`ais/cloud/metering.py`）→ `QuotaDecision`。

| 情形 | `allowed` | `code` | `http_status` | 账本 / 余额 |
|---|---|---|---|---|
| `used + requested ≤ limit` | `true` | `OK` | 200 | 新增 `reserved` 条目，`used_after = used_before + amount` |
| 预留后利用率 ≥ 80% | `true` | `OK` | 200 | 同上；`soft_warning=true`、`warning_code=QUOTA_SOFT_WARNING_80` |
| `used + requested > limit` | `false` | `QUOTA_EXCEEDED` | **429** | 新增 `rejected` 条目，`used_after = used_before`（余额不变） |
| 同一 `idempotency_key` 重放（同维度同金额，原成功） | `true` | `IDEMPOTENCY_REPLAY` | 200 | **不新增条目、不重复扣减**，返回原 `used_after` |
| 同一 `idempotency_key` 重放（原已拒绝） | `false` | `QUOTA_EXCEEDED` | 429 | 不新增条目，维持原拒绝 |
| 同一 `idempotency_key` 不同维度 / 金额 | `false` | `IDEMPOTENCY_CONFLICT` | **409** | 不扣减，不写账本 |

- **幂等实现**：账本以 `UNIQUE (tenant_id, idempotency_key)` 为数据库约束；纯函数版把账本放在 `UsageState.ledger`，命中既有条目即重放。重放是「**查旧结果**」，不是「再扣一次」。
- **软告警**：利用率 ≥ 80% → 响应头（如 `X-Quota-Warning: QUOTA_SOFT_WARNING_80`）+ 响应体 `soft_warning=true` + 站内 / 邮件通知（70% 可选提前提醒）；**不拦截请求**。
- **硬限流**：估算会越过上限 → 不预留、不执行，返回 **HTTP 429**：
  ```json
  {"error": {"code": "QUOTA_EXCEEDED", "http_status": 429, "message": "...", "tenant_id": "t1",
             "dimension": "model_tokens", "requested": 300, "remaining": 200, "limit": 1000,
             "idempotency_key": "req-2"}}
  ```
  附 `Retry-After`（到下一个计量周期或配额提升）；`QuotaDecision.to_error_envelope()` 生成该信封（Schema `$defs/QuotaErrorEnvelope`）。
- **绝不默认超额扣费**：`QuotaDecision.overage_billing` 恒为 `false`（模型层禁止置 `true`，抛 `OVERAGE_BILLING_FORBIDDEN`）；不存在「先用后付」「自动超额」「静默升档」。超额使用只能来自 Enterprise **单独签约明确开启**的 overage 条款，且必须在合同与账单里显式出现，默认关闭。
- **不允许负余额**：`used_before`、`used_after`、`remaining` 在模型层强制 ≥ 0；负值抛 `InvariantViolation("NEGATIVE_BALANCE")`；拒绝的请求不改变余额。浮点噪声仅用 `EPS = 1e-9` 吸收（`0.1 + 0.2` 类），不放松上限。
- **并发任务数**：作为 gauge 在任务提交时先做准入（`concurrent_jobs` 不在队列里当累计量扣）；占满时同样 429 `QUOTA_EXCEEDED`（`dimension="concurrent_jobs"`），任务进入终态释放并发槽（可选排队机制，排队不占并发槽，按合同口径）。

### 3.4 预占 → 结算（下一棒实现建议）

1. **提交时**：按请求估算（`requested`）预占（`reserved` 条目）；估算值可来自历史均值或请求上限（如 `max_tokens`、`cpu_seconds` 上限）。
2. **完成时**：用实测值结算（cgroup 实测 CPU 秒、模型 usage token）；多退少补：多退写 `reserved` 负数冲正条目（或 `settled` 条目调整），少补写差额条目；始终保留 `idempotency_key` 与任务 `job_id` 关联。
3. **本棒范围**：纯契约已实现「检查并预占」（`check_and_reserve_quota`），结算 / 冲正条目类型留待下一棒（需新增 `settled` / `refund` outcome，Schema 版本升至 v1.1 或 v2，向后兼容只加字段）。

---

## 4. 任务队列与存储（Queue & Storage）

### 4.1 异步建模任务状态机

**七态**（`CloudJobStatus`，值即小写字符串）：`queued`、`leased`、`running`、`succeeded`、`failed`、`canceled`、`timed_out`。
**终态**（不可再转换）：`succeeded`、`failed`、`canceled`、`timed_out`。

```
                 ┌──────────┐
   submit ──────▶│  queued  │──────────┬──────────────┐
                 └────┬─────┘          │              │
                      │ lease          │ cancel       │ ttl 超时
                      ▼                ▼              ▼
                 ┌──────────┐     ┌──────────┐  ┌──────────┐
      租约过期 ───│  leased  │────▶│ canceled │  │ timed_out│
      (回队)      └────┬─────┘     └──────────┘  └──────────┘
        ▲              │ start            ▲            ▲
        │              ▼                  │            │
        │         ┌──────────┐  ──────────┘            │
        └─────────│ running  │─────────────────────────┘
        (leased→queued 不经过 running)
                   │    │
          success  │    │ fail / timeout / cancel
                   ▼    ▼
             ┌─────────┐  ┌────────┐  ┌────────┐  ┌──────────┐
             │succeeded│  │ failed │  │canceled│  │ timed_out│
             └─────────┘  └────────┘  └────────┘  └──────────┘
```

**合法转换表**（`ALLOWED_JOB_TRANSITIONS`，唯一真相；表外一律抛 `InvalidJobTransition("INVALID_JOB_TRANSITION")`）：

| 当前 \ 目标 | queued | leased | running | succeeded | failed | canceled | timed_out |
|---|:---:|:---:|:---:|:---:|:---:|:---:|:---:|
| **queued** | — | ✅ | ❌ | ❌ | ❌ | ✅ | ✅ |
| **leased** | ✅（租约过期回队） | — | ✅ | ❌ | ❌ | ✅ | ✅ |
| **running** | ❌ | ❌ | — | ✅ | ✅ | ✅ | ✅ |
| **succeeded** | ❌ | ❌ | ❌ | — | ❌ | ❌ | ❌ |
| **failed** | ❌ | ❌ | ❌ | ❌ | — | ❌ | ❌ |
| **canceled** | ❌ | ❌ | ❌ | ❌ | ❌ | — | ❌ |
| **timed_out** | ❌ | ❌ | ❌ | ❌ | ❌ | ❌ | — |

**转换附带不变量**（`CloudJob.transition()` 强制执行）：

- `queued -> leased`：必须给 `lease_owner`（worker id，安全标识符）；`attempts` 加 1，超过 `max_attempts` 抛 `MAX_ATTEMPTS_EXCEEDED`（不得无限重试）。
- `leased -> running`：必须有 `lease_owner`；`leased -> queued`（租约过期回收）清空租约、保留 attempts。
- `running -> succeeded`：不得带 `error_code`；`result_ref` 若给出必须位于本租户本项目前缀（`RESULT_REF_OUTSIDE_TENANT_PREFIX`）。
- 进入 `failed` / `timed_out`：必须给 `error_code`（诚实失败原因，如 `EXEC_TIMEOUT`、`EXEC_MEMORY_LIMIT`、`C1_INVALID_SOLID`、`LLM_BUDGET_EXCEEDED`）；缺 `error_code` 抛 `ERROR_CODE_REQUIRED`。
- 进入 `canceled`：清空租约。
- `CloudJob.assert_tenant_access(tenant_id)` / `assert_project_access(tenant_id, project_id)`：跨租户抛 `CrossTenantAccessError("CROSS_TENANT_DENIED")`。

### 4.2 队列选型对比

| 方案 | 延迟 | 运维复杂度 | 一次语义 | 租约 / 可见性超时 | DLQ | 成本（公开参考估算） | 适用阶段 |
|---|---|---|---|---|---|---|---|
| **Postgres `SELECT … FOR UPDATE SKIP LOCKED`** | 低（毫秒–十毫秒级） | **最低**（复用现有 Postgres） | at-least-once（配幂等键 → 效果一次） | `leased_until` 列 + 定期回收过期租约 | `attempts >= max_attempts` 置 failed / 移入 `jobs_dlq` 表 | ¥0 额外（随数据库） | **MVP / 单机 Compose / 小团队 ≤ 100 人**（推荐起点） |
| **Redis Streams + consumer group** | 极低（亚毫秒–毫秒） | 中（多一个有状态组件、AOF 持久化） | at-least-once（`XACK` + `XPENDING` 认领） | `XAUTOCLAIM` 认领超时消息 | 死信写另一 Stream | 小（托管 Redis 见 §5） | 中等并发 / 需要更低出队延迟 |
| **云托管 SQS（或同类托管队列）** | 低（几十毫秒–百毫秒） | 低（无服务器运维） | at-least-once（SQS FIFO 可选） | visibility timeout + redrive policy | 原生 DLQ | 按请求计费，量级很小（公开估算：百万请求 < 几元） | 云上托管 100–1,000 人；与云厂商绑定 |
| Kafka 等流平台 | 中 | 高 | at-least-once | 分区租约 | 需自建 | 高 | 本阶段**不选**（过度设计） |

**推荐路径**：Compose 单机与 MVP 用 **Postgres SKIP LOCKED**（少一个组件、事务与业务表同库、租约可见）；增长到多 worker 高吞吐再切 **Redis Streams**；上托管云且愿意绑定厂商时用 **SQS + DLQ**。三种方案都只换「出队实现」，`CloudJob` 契约与幂等键不变。

### 4.3 死信队列（DLQ）与幂等键

- **幂等键**：
  - 任务提交幂等：`(tenant_id, idempotency_key)` 唯一 → 同一键重复提交返回同一 `CloudJob`（不新建、不重复扣配额）。
  - 配额幂等：见 §3.3（`IDEMPOTENCY_REPLAY` / `IDEMPOTENCY_CONFLICT`）。
  - 下游副作用（写对象、发通知）同样带幂等键。
- **重试与租约**：worker 领取任务 → `leased`（带 `lease_owner` + `leased_until`）→ `running`；worker 崩溃 / 心跳超时 → `leased_until` 过期 → 回收器把任务从 `leased` 退回 `queued`（`leased -> queued`），`attempts` 不重置。
- **DLQ 触发**：`attempts >= max_attempts`（默认 3）仍未成功；或消息体无法解析（毒丸）；或任务不可重试错误（如 `SPEC_INVALID`）。进 DLQ 时任务置 `failed` 并写 `error_code`（如 `MAX_ATTEMPTS_EXCEEDED` / `POISON_MESSAGE`），附最后一条错误摘要与 traceback 摘录；保留 14 天，支持运维按租户筛选后「人工重放」（重放生成新 job + 新幂等键，旧 job 留痕）。
- **告警**：DLQ 长度 > 0 即告警；单租户失败率突增告警。

### 4.4 S3 兼容对象存储：前缀、生命周期、加密

- **布局**：`tenants/{tenant_id}/projects/{project_id}/versions/v{n}/...`、`.../exports/...`、`.../jobs/{job_id}/in/` 与 `.../jobs/{job_id}/out/`（与 §1.3 一致）。
- **加密**：
  - 传输 TLS 1.2+；静态默认 **SSE-S3**（AES-256，服务端托管密钥）。
  - Enterprise：**SSE-KMS** + 每租户独立 KMS 密钥（CMK）→ 可按租户吊销 / 轮换 / 审计密钥使用；可选 BYOK。
  - 客户端加密（可选，企业敏感件）：导出包可加密码或信封加密，密钥由租户侧保管。
- **生命周期（草案）**：

| 前缀 / 对象 | 保存期 | 迁移 / 过期策略 |
|---|---|---|
| `jobs/{job_id}/in/` 与 `out/`（临时沙箱区） | 7 天 | 自动删除（产物已搬运到 `versions/` 或 `exports/`） |
| `versions/v{n}` 当前版本 | 直到项目删除 | 标准存储 |
| `versions/v{n}` 历史版本 | 90 天后可转低频 / 归档 | 可配置；保留最近 20 版 |
| `exports/` | 30 天 | 自动清理（可再生） |
| `audit-archive/` | 1 年（热 90 天） | 归档 + Object Lock（可选） |
| 非当前版本（versioning） | 30 天 | 删除标记后清理 |
| 项目删除 | 立即软删 + **30 天冷静期**后可硬删 | 冷静期内可恢复；硬删写审计 |

- **访问**：全部经预签名 URL（60–300 s TTL）或 STS 临时凭证；桶本身禁公共访问（Block Public Access）；跨域（CORS）只允许平台域名。

### 4.5 元数据 Postgres 表设计概要

> 所有表都带 `tenant_id text NOT NULL` + RLS（§1.2）；主键 / 唯一键以 `tenant_id` 为前缀。下面是概要，不是迁移脚本。

| 表 | 关键列 | 约束 / 说明 |
|---|---|---|
| `tenants` | `tenant_id PK`, `name`, `plan_tier`, `status`, `created_at` | 唯一名字（可空）；`status ∈ active/suspended/deleted` |
| `principals` | `(tenant_id, principal_id) PK`, `role`, `kind`, `revoked`, `oidc_subject`, `email` | 唯一 `(tenant_id, oidc_subject)`；`role` 枚举同 `Role` |
| `project_acl` | `(tenant_id, principal_id, project_id) PK` | 无行 + `principal.project_ids is NULL` 表示全项目；有行表示白名单 |
| `api_keys` | `(tenant_id, key_id) PK`, `principal_id`, `key_hash`, `key_prefix`, `scopes text[]`, `revoked`, `revoked_at`, `created_at`, `last_used_at` | 只存 `key_hash`；`revoked=true` 时 `revoked_at NOT NULL` |
| `projects` | `(tenant_id, project_id) PK`, `name`, `spec_revision`, `created_by`, `created_at` | `created_by` → `principals` |
| `jobs` | `(tenant_id, job_id) PK`, `project_id`, `submitted_by`, `idempotency_key`, `status`, `attempts`, `max_attempts`, `lease_owner`, `leased_until`, `error_code`, `result_ref`, `created_at`, `updated_at` | **`UNIQUE (tenant_id, idempotency_key)`**；`status` 7 态；`attempts ≤ max_attempts`；状态转换由应用层 `CloudJob.transition` 校验 + `jobs_events` 留痕 |
| `jobs_events` | `(tenant_id, event_id) PK`, `job_id`, `from_status`, `to_status`, `at`, `detail jsonb` | append-only；状态机审计 |
| `jobs_dlq` | `(tenant_id, job_id) PK`, `error_code`, `last_error`, `enqueued_at` | 死信；保留 14 天 |
| `quota_ledger` | `(tenant_id, entry_id) PK`, `plan_tier`, `dimension`, `amount`, `used_before`, `used_after`, `outcome`, `code`, `idempotency_key`, `created_at` | **`UNIQUE (tenant_id, idempotency_key)`**；`CHECK (used_before >= 0 AND used_after >= 0)`；`CHECK (amount > 0)` |
| `artifacts` | `(tenant_id, artifact_id) PK`, `project_id`, `job_id`, `object_key`, `sha256`, `size_bytes`, `mime`, `created_at` | **`CHECK (object_key LIKE 'tenants/' || tenant_id || '/projects/' || project_id || '/%')`** — 把前缀隔离写进数据库约束 |
| `audit_events` | `(tenant_id, event_id) PK`, `actor_principal_id`, `action`, `resource_type`, `resource_id`, `decision`, `reason_code`, `occurred_at`, `request_id`, `prev_hash` | append-only（应用角色无 UPDATE/DELETE） |

---

## 5. 部署拓扑与成本估算（Deployment Topology & Cost Estimate）

> ⚠️ **全章金额均为「公开参考估算，未签约未采购，实际以签约账单为准」**；按 2026 年前后公开目录价量级做的**参考估算，不含真实采购**、不含税费 / 带宽超额 / 人力 / 等保合规等费用。本棒**未采购、未注册、未部署任何资源**。

### 5.1 阶段 A — 单机 Compose（开发 / 小团队 ≤ 10 人）

| 组件 | 配置（参考） | 说明 |
|---|---|---|
| 反向代理 + TLS | Caddy / Nginx，Let's Encrypt 免费证书 | 自动续期；HTTP→HTTPS |
| `api` | FastAPI（uvicorn）2 workers | 仅容器内网暴露，经反代对外 |
| `worker` | 1–2 个无状态 worker + 沙箱运行器 | 与 api 同机或同网段，任务用 Postgres 队列 |
| Postgres | 单实例 16.x，数据卷 + 每日 `pg_dump` 备份到本地 / 对象存储 | 全表 RLS |
| 对象存储 | MinIO 单节点（S3 兼容） | 前缀布局同 §1.3 |
| Redis（可选） | 单实例 | 发票 / 限流 / 可选队列 |
| 宿主机 | 4 vCPU / 8 GB / 80–100 GB SSD 云主机（或家用小主机自托管） | 沙箱并发很小 |

**月度参考估算**：云主机 ¥150–400 + 备份 / 快照 ¥20–80 + 域名（约 ¥50–80 / 年折算 ¥5–10 / 月）；**合计约 ¥175–500 / 月**（自托管家用机近乎只有电费；不含人力）。公开参考估算，未签约未采购，实际以签约账单为准。

**局限（诚实）**：单点故障，无 SLA；数据库与对象存储同机，不抗宿主机宕机；适合内部 / 小团队试用，不建议直接对外收付费客户。

### 5.2 阶段 B — 云上托管 ECS / K8s（中小团队 100–1,000 人）

| 组件 | 参考配置 | 公开价格区间（月，参考估算） | 备注 |
|---|---|---|---|
| 负载均衡 + WAF | 托管 ALB / LB + 基础 WAF | ¥50–400 | TLS 终结、基础防护 |
| API 服务 | 2–4 × (2 vCPU / 4 GB) 常驻，自动扩缩 | ¥400–2,000 | 无状态，滚动发布 |
| Worker 节点池 | 2–8 × (4 vCPU / 8 GB)，可用抢占式实例降本 | ¥500–3,000 | 跑沙箱容器，按队列长度扩缩 |
| 托管 Postgres | 2–4 vCPU / 8–16 GB，多 AZ 可选，自动备份 | ¥400–2,000 | RLS + PITR |
| 托管 Redis | 1–2 GB 主从 | ¥150–800 | 限流 / 发票 / 可选队列 |
| 对象存储 + CDN / 流量 | 100 GB–2 TB，含出网流量 | ¥150–1,500 | 生命周期 + SSE |
| 托管 K8s 控制面（若用 K8s） | 每集群 | ¥500–800 | 用 ECS 托管容器可省此项 |
| 可观测性（日志 / 指标 / 告警） | 托管或开源自建 | ¥150–800 | 审计导出另计 |
| 密钥 / 凭证管理 | 托管 KMS / Secrets | ¥20–200 | 含少量 KMS 调用 |
| **合计** | — | **约 ¥2,000–9,000 / 月** | 参考估算，不含真实采购 |

- **架构要点**：API / worker 分离；worker 用抢占式实例 + 队列深度自动扩缩；数据库与对象存储开多 AZ 选项（加钱）；备份 RPO ≤ 15 分钟（WAL 归档）/ RTO ≤ 1 小时（草案）。
- **SLA 口径（草案）**：99.5% 月度可用性；维护窗口提前公告；单 AZ 故障可恢复但有短时中断。

### 5.3 阶段 C — 多 AZ + 强隔离（Enterprise）

| 组件 | 参考配置 | 公开价格区间（月，参考估算） | 备注 |
|---|---|---|---|
| 多 AZ 运行面 | 3 AZ × (API 2 + worker 2) + 跨 AZ 负载均衡 | ¥3,000–12,000 | 单 AZ 故障自动切换 |
| 专属节点池 / 裸金属 | 每租户（或大客户组）预留节点 | ¥2,000–20,000 / 租户 | 噪声邻居隔离；可写进 SLA |
| microVM 运行层（Firecracker / Kata） | 自建或托管沙箱服务，需 nested virt / 裸金属 | ¥1,000–10,000 | 每 job 一台 microVM |
| 独立数据库（按大客户） | 每租户独立实例 / 独立 schema + 独立连接 | ¥800–5,000 / 租户 | 强隔离核心 |
| 每租户 KMS CMK + 独立桶 | KMS 密钥 + 专属前缀 / 桶 | ¥50–500 / 租户 | 可吊销 / 轮换 / 审计 |
| 灾备（异地温备） | 跨区域备份 + 温备环境 | ¥2,000–15,000 | RPO ≤ 5 分钟 / RTO ≤ 15 分钟（草案） |
| WAF / DDoS / 专线 / 私有链接 | 托管防护 + PrivateLink | ¥500–5,000 | 企业网络接入 |
| 审计归档（WORM）+ SIEM | 对象锁 + 日志汇聚 | ¥300–2,000 | 合规留存 1–7 年 |
| **合计** | — | **约 ¥15,000–80,000+ / 月**（随租户数与预留资源线性增长） | 参考估算，不含真实采购 |

- **SLA 口径（草案）**：99.9% 月度可用性写进合同；多 AZ 容灾；安全事件响应时限、审计导出、年度渗透测试（企业客户可要求）。

### 5.4 成本口径声明（重复强调）

- 以上全部数字为 **公开参考估算，未签约未采购，实际以签约账单为准**；不是报价单，不是采购决策，**本棒未发生任何费用**。
- 真实采购（云主机、域名、KMS、SaaS 计费、Firecracker 需要的裸金属等）**必须经用户明确批准**（沿用 `ApprovalGate`「产生费用」红线）。

---

## 6. 威胁模型与迁移路径（Threat Model & Migration Path）

### 6.1 STRIDE 风险表

| # | STRIDE 类别 | 威胁场景 | 影响 | 缓解措施（对应契约 / 代码 / 架构） | 残余风险 |
|---|---|---|---|---|---|
| T1 | **Elevation of Privilege / Spoofing** | **跨租户越权**：改请求里的 `tenant_id` / `project_id` 读别的租户项目或产物 | 数据泄露、篡改 | `authorize()` 跨租户即刻 `CROSS_TENANT_DENIED`（第 4 步，先于角色）；Postgres RLS `USING`+`WITH CHECK` + `FORCE`；对象前缀 + STS 前缀条件 + `CloudJob.result_ref` 前缀校验；`artifacts.object_key` 数据库 CHECK；`AuditEvent` 记录跨租户拒绝 | 共享内核 / 共享 DB 下，应用层逻辑漏洞或误用 owner 连接仍可能破防 → 企业档强隔离（独立实例 / microVM） |
| T2 | **Denial of Service / Tampering** | **恶意 CAD / STEP 炸弹**：超大装配、深度嵌套 STEP、zip bomb、超长拉伸、`while True` 脚本、内存炸弹 | worker 被拖垮、账单暴涨、影响同节点其他租户 | 每 job 一次性容器 / microVM；cgroup v2 限额（CPU / 内存 / pids）+ `RLIMIT_FSIZE` + 45–90 s 墙钟；**输入侧预检**：文件大小上限、STEP 实体数上限、解析超时、ZIP 解压比上限；默认断网；配额 `sandbox_cpu_seconds` 预占 80% 告警 / 100% 429；不设重试爆炸（`max_attempts` ≤ 3） | 新型解析器漏洞需持续更新 build123d / OCCT；零日 0-day 用 microVM 缩小爆炸半径 |
| T3 | **Tampering / Information Disclosure** | **提示词注入**：图纸/注释/用户文本中藏指令，诱导 LLM 产出越权动作、泄露系统提示词或他人数据、绕过校验 | 生成恶意脚本、信息泄露、配额滥用 | LLM 永远拿不到 shell / 文件系统 / 网络；输出必须过 PartSpec 结构 + 语义双校验与 L0 静态检查；**LLM 输出只当数据**，不当指令；多租户上下文不混入同一 prompt；每租户独立调用与配额；审计记录 `prompt_version` 与 token 用量；图片 / 文本输入当不可信数据 | 语义级注入难完全消除 → 保持沙箱 + 人工复核门禁 + 出站零权限 |
| T4 | **Information Disclosure / Spoofing** | **API Key 泄露**（进日志、进仓库、进前端、进 URL、被猜测） | 账号被冒用、配额被盗刷、数据泄露 | 只存哈希、只显示一次、前缀不可逆；`scopes` 最小权限 + 可选到期；吊销即刻生效（`PRINCIPAL_REVOKED`）；日志脱敏断言（沿用现有 Key 脱敏测试口径）；Git 密钥扫描 + 仓库禁真 Key（`.env` 本地）；短 TTL 预签名 URL；`ApiKey.revoked_at` 强迫留痕 | 终端 / CI 环境泄露需用户侧卫生（不落明文、用 secret 管理） |
| T5 | **Spoofing / Tampering** | **Local Agent 劫持**：假 Local Agent 在 `127.0.0.1` 冒充桥接服务、重放 token、路径穿越、注入命令 | 本机任意文件读写 / 命令执行 | 沿用 Phase 4：只绑 `127.0.0.1`、配对 token 校验、默认关闭不自动启动、路径白名单 / 穿越 / 符号链接拒绝、命令参数白名单、dry-run 永远 `executed=false`；云端不直接下发任意脚本给 Local Agent；配对 / 吊销 / 审计；建议抗重放 nonce + 短时 token | 本机提权攻击者可改 agent 进程 → 依赖操作系统权限与代码签名 |
| T6 | **Tampering / Legal（供应链与许可证）** | **供应链依赖 / 许可证 GPL 污染**：恶意包、typosquatting、依赖被投毒；引入 GPL/AGPL 代码进主仓 | 供应链攻击、法律风险 | `scripts/license_scan.py` 0 个 GPL/AGPL 强传染（CI 必跑）+ `THIRD_PARTY_NOTICES.md` 台账 + SBOM 导出；依赖版本锁定（`build123d 0.15.*`、`nanocct 8.0.*`），新增依赖走审批并过许可证扫描；镜像按 digest 固定；最小依赖面（云端不引入重型框架）；本棒 `ais/cloud` 仅用 stdlib | 上游新 CVE 需持续订阅与升级；GPL 工具（如 FreeCAD）只作独立进程外挂，动态链接的 LGPL（OCCT）保留声明 |
| T7 | **Elevation of Privilege** | **配额 / 计费绕过**：伪造幂等键刷量、并发超卖、跨租户复用幂等键、负数金额 | 费用损失、资源被占满 | `check_and_reserve_quota` 纯函数 + `overage_billing=false`；`UsageState` 拒绝跨租户账本；`UNIQUE (tenant_id, idempotency_key)`；`IDEMPOTENCY_CONFLICT` 409；负余额抛 `NEGATIVE_BALANCE`；并发槽准入；soft/hard 限流 | 分布式结算竞态 → 下一棒用数据库原子预占（`INSERT ... ON CONFLICT`）与行锁 |
| T8 | **Information Disclosure / DoS** | **审计与日志滥用**：日志里打 Key、跨租户日志混查、审计被篡改 / 删除 | 二次泄露、追责失效 | 日志脱敏；`AuditEvent` 必带 `tenant_id` 且查询走 RLS；append-only 表 + 归档 Object Lock；跨租户查询 0 行；平台运维访问双人审批 | 运维权限管理仍是人员流程风险 |

### 6.2 从单机本地版（`9be14a0`）到云端的 4 步渐进迁移

> 每步都要求：**出口门禁（测试 + 监控）通过才进下一步**；**契约兼容（只加字段 / 只加版本，不改已发布语义）**；**任何一步都能回滚**。

| 步骤 | 内容 | 出口门禁 | 回滚策略 |
|---|---|---|---|
| **Step 0（本棒）** | 纯蓝图 + 纯契约：本文档 + `ais/cloud/` 纯模型 + `cloud_contract.v1.schema.json` + 单测；**零运行时改动** | 本棒单测全绿；全量 pytest 0 failed；红线文件 0 字节；Schema 校验通过 | 删分支即可（无外部副作用） |
| **Step 1：存储外置（单租户云就绪）** | 在 `ais/storage` 后加 `AIS_STORAGE` 开关（`local` / `cloud` 两态）：对象存储 + Postgres 适配（`tenant_id` 固定为默认租户），本地文件读写逻辑保留为默认；**双写**：先写本地（真相）+ 写云端；读优先本地，云端回填 | 双写对账任务（每日比对哈希 / 条数）差异为 0；本地模式回归测试全绿；断网时云端写失败不阻塞本地请求（降级队列） | 关 `AIS_STORAGE` 开关回纯本地；云端数据保留不删；本地始终是真相来源 |
| **Step 2：引入账号与多租户** | 接 OIDC 登录、短效 JWT + HttpOnly Cookie；`tenant_id` 回填（老数据归入默认租户）；开启 RLS + `FORCE`；上线 `authorize()`（RBAC + 项目 ACL + API Key）；新增 `/api/v3`（`/api`、`/api/v2` 兼容保留） | 跨租户负向测试（读 / 写 / 对象 / 审计全部 0 行或 `CROSS_TENANT_DENIED`）；RLS 双租户种子测试；老客户端回归全绿 | 灰度按租户开关（默认租户仍走旧路径）；回滚关闭 v3 路由与鉴权中间件（配置开关），老 `/api/v2` 不受影响 |
| **Step 3：异步队列与 worker 拆分** | 上线 `CloudJob` 状态机 + 队列（先 Postgres SKIP LOCKED）；建模 / VLM 长任务异步化（提交返回 202 + job_id，轮询 / SSE 进度）；幂等键 + DLQ；同步路径保留给本地版 | 状态机穷举测试（合法/非法转换）；幂等重放不重扣测试；租约过期回收测试；DLQ 告警联调；端到端确定性回归（0 LLM）全绿 | 配置开关切回同步执行；队列停机时任务留在 `queued` 不丢；`jobs_events` 全程留痕可审计 |
| **Step 4：计量计费与强隔离档** | 上线 `check_and_reserve_quota` + 账本（原子预占）+ 结算 / 冲正；429 / 软告警响应头；Enterprise 强隔离（独立实例 / 每租户 KMS / 节点池 / Firecracker microVM）；SLA 与审计导出 | 配额边界测试（79.9% / 80% / 100% / 超额）；幂等冲突 409；负余额负例；账单对账（实测 CPU 秒 / token 与账本一致）；强隔离渗透测试 | 配额只告警不强制的「影子模式」先行 1 个计量周期（只看不拦）；计费开关可关；强隔离租户可迁回共享池（合同允许时） |

**零停机双写 / 契约兼容 / 回滚细则（Step 1–2）**：

- **写路径**：`旧写 → 双写（本地成功为准） → 新写（本地 + 云端）`；双写失败进补偿队列，后台重试并告警；对账任务按 `project_id + 版本号 + sha256` 比对。
- **读路径**：`本地 → 云端影子读 → 云端主读`，影子读阶段逐字段比对差异率，差异 < 0.1% 才切主读。
- **契约兼容**：`cloud_contract.v1` 已冻结；后续只做**加法**（新可选字段、新 `kind`、新枚举值），不删字段、不改已有字段含义；破坏性变更升 `cloud-contract.v2` 并双版本并存一个过渡期。
- **回滚**：所有新行为都有配置开关（`AIS_CLOUD_*` 开关默认 `off`，本棒不引入任何开关到运行时）；回滚顺序为「关新读 → 关新写 → 保留数据不删 → 本地继续服务」。

---

## 7. 对现有代码的影响与本棒验收

- **改动清单（本棒）**：新增 `ais/cloud/{__init__,models,rbac,metering}.py`、`docs/schema/cloud_contract.v1.schema.json`、`docs/PHASE5_CLOUD_BLUEPRINT.md`、`tests/unit/test_phase5_cloud_blueprint.py`；`docs/PROGRESS.md` 追加一条进度记录。
- **未改动**：`ais/server.py`、现有测试、`pyproject.toml` 依赖、`docker/`、`scripts/`、6 个红线文件（`ais/llm/prompts.py`、`ais/checks/assertions.py`、`docs/schema/prompt_lock.m3_v2.json`、`docs/schema/prompt_lock.m3_v3.json`、`docs/schema/prompt_lock.m3_v4.json`、`.github/workflows/ci.yml`）**0 字节**。
- **验收命令（离线，零外部网络）**：
  - `pytest -q tests/unit/test_phase5_cloud_blueprint.py`
  - 全量 `pytest -q`（0 failed）
  - `python docs/schema/validate.py`（既有 PartSpec 自测全部通过，本棒不动）
  - `python scripts/license_scan.py --quiet`（退出码 0）
  - `python scripts/audit_m3_v4_prompts.py --verify-lock`（`ok=true`）
  - `git diff 9be14a0..HEAD --stat` 核对 6 个红线文件为 0 字节

## 8. 后续棒次建议（不在本棒范围）

1. **结算与冲正**：`QuotaLedgerEntry` 增加 `settled` / `refund` outcome（Schema v1.1 加法），把「预占 → 实测结算」闭环补齐并配原子预占 SQL 原型（仅本地 sqlite / 内存模拟，不连真库）。
2. **队列参考实现**：纯内存 / SQLite 的 Postgres SKIP LOCKED 语义模拟 + 租约回收器，复用 `CloudJob.transition`；单测覆盖并发领取、租约过期、DLQ。
3. **审计哈希链**：`AuditEvent` 链式 `prev_hash` 与导出校验器（本地文件演练）。
4. **容器隔离基线**：在 CI 离线 runner 上验证 `docker run --network=none --read-only …` 沙箱与现有 `ais/sandbox` 的 `SandboxConfig` 对齐（仍不推送镜像、不部署云）。
5. **契约固化为 OpenAPI**：把 `/api/v3` 的 auth / quota / jobs 端点写成 OpenAPI 草案（不挂载到 `ais/server.py`）。
