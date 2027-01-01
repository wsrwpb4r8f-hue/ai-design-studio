# Phase 5 云端契约冻结清单（Contract Freeze — v1 / v1.1 / v1.2）

> **分支**：`feat/phase5-cloud-freeze`（基线 `72a9a53`，即 `feat/phase5-cloud-e2e-obs` 第三棒收口；只做本地提交，**未 push、未合 `main`**）
> **性质**：纯本地、纯契约、**不真上云** —— 零外部服务、零域名、零付款、零真实密钥、零网络、零数据库。
> **冻结对象**：`docs/schema/cloud_contract.v1.schema.json`、`docs/schema/cloud_contract.v1_1.schema.json`、`docs/schema/cloud_contract.v1_2.schema.json`，以及 `ais/cloud/` 全部 8 个模块的对外契约（类、常量、枚举、映射、状态机、错误码、不变量）。
> **口径**：只列事实、不吹牛；本文所有枚举 / 错误码 / HTTP 映射均由 `tests/unit/test_phase5_conformance_and_freeze.py` 从代码与 Schema 实际提取并逐项对账。尚未发生的事一律标注「未执行 / 待用户批准」。

---

## 0. 冻结指纹与不可触碰边界

| Schema 文件 | `schema_version` const | `$id` | SHA-256（字节级冻结） |
|---|---|---|---|
| `docs/schema/cloud_contract.v1.schema.json` | `cloud-contract.v1` | `urn:ai-design-studio:schema:cloud-contract:v1` | `f1c8442d22497c9427daea669f5c71330a27270ca88304291e462f6b9f00022f` |
| `docs/schema/cloud_contract.v1_1.schema.json` | `cloud-contract.v1.1` | `urn:ai-design-studio:schema:cloud-contract:v1.1` | `0e3dd49dc0a4834fa2e9925d8827b35b6a5799d0399efaed0fa87666f71183b6` |
| `docs/schema/cloud_contract.v1_2.schema.json` | `cloud-contract.v1.2` | `urn:ai-design-studio:schema:cloud-contract:v1.2` | `76f43d0756bbe3cef2d6dd92abdcbdf5f0214f11cee1e358b1b8b6b40d201228` |

**本棒 0 字节改动清单**（`git diff 72a9a53..HEAD` 核对）：

- 6 个红线文件：`ais/llm/prompts.py`、`ais/checks/assertions.py`、`docs/schema/prompt_lock.m3_v2.json`、`docs/schema/prompt_lock.m3_v3.json`、`docs/schema/prompt_lock.m3_v4.json`、`.github/workflows/ci.yml`
- `ais/server.py`（零接线；不引用 `ais.cloud`）
- 已有三份 Schema：`cloud_contract.v1.schema.json`、`cloud_contract.v1_1.schema.json`、`cloud_contract.v1_2.schema.json`
- `pyproject.toml`（未新增任何依赖）
- `ais/cloud/` 除 `observability.py` 两处**不改变对外契约**的最小加固外，其余 7 个模块零改动：
  1. `_normalize_details` 对 `details` **键位置**也做明文密钥扫描（防 `ais_...` 形态密钥藏进合法键名），且非法键异常**不回显键原文**；
  2. `AuditSink.verify_invariants` 增补 `_by_id` 索引一致性校验（`AUDIT_INDEX_MISMATCH` / `AUDIT_ORPHAN_INDEX` / `AUDIT_INDEX_COUNT_MISMATCH`），使截断 `_events` 尾部可被检出。
  两处均由本棒 fuzz 测试发现并关闭，不改变任何既有成功路径行为与任何 Schema 字节。

---

## 1. v1 / v1.1 / v1.2 兼容矩阵

### 1.1 版本总览

| 版本 | Schema 文件 | `kind` 数 | `kind` 集合 | 相对上一版新增 | 对旧版 Schema 的改动 |
|---|---|---|---|---|---|
| **v1**（第一棒） | `cloud_contract.v1.schema.json` | 10 | `tenant`、`principal`、`api_key`、`quota_plan`、`quota_ledger_entry`、`cloud_job`、`auth_decision`、`quota_decision`、`quota_error_envelope`、`audit_event` | 基线（10 个对象：`Tenant` / `Principal` / `ApiKey` / `QuotaPlan` / `QuotaLedgerEntry` / `CloudJob` / `AuthDecision` / `QuotaDecision` / `QuotaErrorEnvelope` / `AuditEvent`） | — |
| **v1.1**（第二棒） | `cloud_contract.v1_1.schema.json` | 5 | `ledger_entry`、`queue_policy`、`dead_letter_entry`、`cancel_transition`、`idempotency_record` | 5 个新对象：`LedgerEntry`（四类流水 + SHA-256 哈希链）、`QueuePolicy`（重试/退避/租约/幂等 TTL/DLQ 策略）、`DeadLetterEntry` + `DlqAuditRecord`、`CancelTransition`（七态取消语义）、`IdempotencyRecord`（幂等键代次） | v1 文件 **0 字节**；kind 集合与 v1 互不重叠 |
| **v1.2**（第三棒） | `cloud_contract.v1_2.schema.json` | 4 | `trace_context`、`metric_sample`、`observability_audit_event`、`service_call_result` | 4 个新对象：`TraceContext`（W3C traceparent）、`MetricSample`（12 个 `ais_cloud_*` 指标）、`ObservabilityAuditEvent`（append-only 审计哈希链）、`ServiceCallResult`（端到端编排统一结果） | v1 与 v1.1 文件 **0 字节**；kind 集合与 v1 / v1.1 互不重叠 |

代码侧 `kind → $defs` 对应常量（与 Schema 逐项相等）：

- `CONTRACT_KINDS`（10）：`tenant`→`Tenant`、`principal`→`Principal`、`api_key`→`ApiKey`、`quota_plan`→`QuotaPlan`、`quota_ledger_entry`→`QuotaLedgerEntry`、`cloud_job`→`CloudJob`、`auth_decision`→`AuthDecision`、`quota_decision`→`QuotaDecision`、`quota_error_envelope`→`QuotaErrorEnvelope`、`audit_event`→`AuditEvent`
- `CONTRACT_V1_1_KINDS`（5）：`ledger_entry`→`LedgerEntry`、`queue_policy`→`QueuePolicy`、`dead_letter_entry`→`DeadLetterEntry`、`cancel_transition`→`CancelTransition`、`idempotency_record`→`IdempotencyRecord`
- `CONTRACT_V1_2_KINDS`（4）：`trace_context`→`TraceContext`、`metric_sample`→`MetricSample`、`observability_audit_event`→`ObservabilityAuditEvent`、`service_call_result`→`ServiceCallResult`

### 1.2 各版本关键字段与条件约束（以 Schema 为准）

- **v1 信封**：必填 `schema_version`（const）、`kind`（enum）、`payload`；顶层与所有 `$defs` 对象 `additionalProperties: false`。关键约束：
  - `Principal`：`service_agent` 角色 ⇔ `kind=service_agent`，且 `service_agent` 必填 `scopes`；`project_ids` 缺省 = 租户内全项目，空数组 = 无任何项目权限（fail-closed）。
  - `ApiKey`：`revoked=true` 时必填 `revoked_at`；`key_prefix` 模式 `^ais_[a-z0-9]{0,8}$`（只存不可逆前缀，不含明文密钥）。
  - `QuotaLedgerEntry`：`outcome=reserved` ⇒ `code=OK`；`outcome=rejected` ⇒ `code=QUOTA_EXCEEDED`；`used_after ≥ 0`、`amount > 0`。
  - `CloudJob`：七态 `status`；`leased`/`running` 必填 `lease_owner`；`failed`/`timed_out` 必填 `error_code`；`result_ref` 必须位于 `tenants/{tenant_id}/projects/{project_id}/` 前缀下。
  - `QuotaDecision`：`overage_billing` 恒 `false`；`warning_code` 恒 `QUOTA_SOFT_WARNING_80`；`utilization ∈ [0,1]`。
  - `QuotaErrorEnvelope`：只含拒绝码 `QUOTA_EXCEEDED`（429）/ `IDEMPOTENCY_CONFLICT`（409）。
  - `AuditEvent`：`action` 模式 `^[a-z][a-z0-9_]*:[a-z][a-z0-9_]*$`；`decision ∈ {allow, deny}`。
- **v1.1 新增对象**：
  - `LedgerEntry`：必填 `entry_id`、`tenant_id`、`kind`（`reserve`/`settle`/`release`/`reverse`）、`dimension`、`amount`、`balance_delta`、`timestamp`、`idempotency_key`、`sequence ≥ 1`、`reason`、`entry_hash`（64 位小写十六进制）；`settle`/`release`/`reverse` 必填 `related_entry_id`；`reverse` 的 `reason` 非空；可选 `prev_entry_id`。
  - `QueuePolicy`：必填 `max_attempts ≥ 1`、`base_delay_s ≥ 0`、`backoff_factor ≥ 1`、`max_delay_s ≥ 0`、`jitter_ratio ∈ [0,1]`、`lease_ttl_s > 0`、`idempotency_ttl_s > 0`、`dlq_retention_days ≥ 1`、`non_retryable_errors`（最多 64 项、去重、每项为 `ErrorCode` 模式）。
  - `DeadLetterEntry`：必填 13 字段（含 `source_reason ∈ {MAX_ATTEMPTS_EXCEEDED, NON_RETRYABLE_ERROR}`、`status ∈ {pending, requeued, discarded}`、`audit_trail` 至少 1 条）；`status=requeued` 必填 `requeued_job_id` + `resolved_at`；`status=discarded` 必填 `discard_reason` + `resolved_at`。
  - `CancelTransition`：`from_status`/`to_status` ∈ 七态；`outcome ∈ {canceled, cancel_requested, conflict}`；`outcome=canceled ⇒ to_status=canceled`；`outcome=cancel_requested ⇒ cancel_requested=true`；`outcome=conflict` 必填 `conflict_code`。
  - `IdempotencyRecord`：必填 `tenant_id`、`idempotency_key`、`fingerprint`（64 位小写 SHA-256）、`job_id`、`created_at`、`expires_at`、`generation ≥ 1`。
- **v1.2 新增对象**：
  - `TraceContext`：`trace_id`（32 位小写十六进制）、`span_id` / 可选 `parent_span_id`（16 位小写十六进制）、`tenant_id`、`request_id`、`flags`（2 位小写十六进制）、`version` const `00`、`traceparent` 匹配 `^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$`。
  - `MetricSample`：`name` 必须是 12 个 `ais_cloud_*` 指标之一；`kind ∈ {counter, gauge, histogram}`；`unit ∈ {1, s, ratio, units}`；`labels` 值模式 `^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`；语义层另禁高基数标签。
  - `ObservabilityAuditEvent`：必填 15 字段；`action` 模式与 v1 一致；`decision ∈ {allow, deny}`；`resource_type ∈ v1 的 9 类`；`details` 值字符串 `maxLength 256`；`entry_hash` 64 位小写十六进制。
  - `ServiceCallResult`：`ok`、`code`（11 个服务结果码）、`http_status`（`[200, 400, 403, 404, 409, 429]`）、`operation`（8 个操作名）、`tenant_id`、`trace_id`、`span_id`、`reason_code`、`message ≤ 1024`、`replayed`、`audit_event_ids`；可选 `job_id`、`job_status`（七态）、`reserve_entry_id`/`settle_entry_id`/`release_entry_id`/`reverse_entry_id`/`dlq_id`、`queue_code`、`ledger_code`、`cancel_outcome`、`retry_delay_s ≥ 0`。

### 1.3 向后兼容规则

1. **版本文件独立且字节冻结**：每份 Schema 自带 `schema_version` const 与完整 `$defs`；三个版本互不共享文件。旧版文件一旦冻结，字节（SHA-256 见 §0）永不修改；任何演进必须新建版本文件。
2. **只做增量新增**：新版本只新增 `kind` 与新对象（v1.1 的 5 个、v1.2 的 4 个），不替换、不改名、不重定义旧对象；三个版本的 `kind` 集合两两不交。
3. **严格校验、fail-closed**：代码层 `contract_envelope` / `contract_v1_1_envelope` / `contract_v1_2_envelope` 对未知 `kind` 一律抛 `UNKNOWN_CONTRACT_KIND`；Schema 层 `additionalProperties: false` 全层级闭合，未知字段一律拒绝；非法样本返回非空错误列表，绝不静默放行。
4. **跨版本不混用**：`v1` 文档只在 `v1` Schema 下校验；`v1.1` / `v1.2` 文档同理。消费者按信封 `schema_version` / `kind` 路由到对应版本校验器；对未知新 `kind` 必须拒绝而非猜测兼容。
5. **枚举只增不改语义**：`role`、`permission`、`plan_tier`、`status`、`dimension`、`decision`、`resource_type`、`ledger kind`、`cancel outcome`、`metric name/kind/unit`、`service code/operation` 等枚举值不得删除、重命名或改变业务含义；新增值只能进新版本文件。

### 1.4 破坏性变更禁止条款

以下任一变更均属**破坏性变更，禁止直接改已冻结的 v1 / v1.1 / v1.2 文件**；确需变更时必须新建版本文件（如 `v1.3`），保留旧文件字节不动，并经评审确认兼容矩阵与迁移说明后再实施：

- 删除、重命名、改类型、改语义任何已有字段、必填项、`const`、`pattern`、`minimum`/`maximum`、`minLength`/`maxLength`、`uniqueItems`、`allOf` 条件；
- 删除、重命名或改义任何枚举值（含角色、权限、七态、五维度、四档套餐、九类资源、四类账本流水、三类取消结果、12 指标名、3 指标类型、4 单位、8 服务操作、11 服务码、11 授权码、4 配额决策码、2 配额错误码）；
- 修改或放宽 `additionalProperties: false`（不得把闭合对象改为开放）；
- 修改 `schema_version` const 或 `$id`；
- 修改已冻结的 `http_status` 语义映射（如 `OK`→200、`CROSS_TENANT_DENIED`→403、`QUOTA_EXCEEDED`→429、`ENTRY_NOT_FOUND`→404、`ALREADY_RELEASED`→200 等）；
- 修改 `overage_billing` 恒 `false` 或 `warning_code` 恒 `QUOTA_SOFT_WARNING_80` 的口径；
- 在旧版本 `kind` 集合里增删 kind，或把新版本 kind 塞回旧版本枚举。

### 1.5 历史差异（如实记录，不硬编）

1. **`Id` 长度约束随版本收紧/放宽不一致**：v1 / v1.1 的 `Id` 带 `minLength: 1` + `maxLength: 63` + `pattern`；v1.2 的 `Id` 只有 `pattern`（`pattern` 自身已限 63 字符）。语义等价，字面写法不同。
2. **`Timestamp` 校验强度不同**：v1 / v1.1 的 `Timestamp` 只有 `minLength: 10`；v1.2 是严格正则 `^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$`。代码侧：`models._check_iso_text` 只查长度 ≥ 10（v1 对象口径）；`ledger._TS_RE` 与 `observability._TS_RE` 用与 v1.2 相同的严格正则。**未改动**旧版 Schema 以保持字节冻结。
3. **结果码枚举覆盖面不同**：v1 枚举了 `AuthDecision.code`、`QuotaDecision.code`、`QuotaErrorEnvelope.error.code`、`QuotaLedgerEntry.code`；v1.1 **不枚举**任何结果码，仅以 `ErrorCode` 模式（`^[A-Za-z][A-Za-z0-9_.:-]{0,63}$`）约束形状；v1.2 只枚举 `ServiceCallResult.code`。因此账本 / 队列 / 可观测错误码属「代码细分内部码」，靠代码常量与本冻结目录对齐。
4. **两套账本对象并存**：v1 的 `QuotaLedgerEntry`（每笔预留/拒绝留痕：`outcome ∈ {reserved, rejected}`、`code ∈ {OK, QUOTA_EXCEEDED}`）是计量纯函数 `check_and_reserve_quota()` 的输出；v1.1 的 `LedgerEntry`（四类流水 `reserve`/`settle`/`release`/`reverse` + `sequence`/`prev_entry_id`/`entry_hash` 哈希链）是 `QuotaLedger` 账本实现。二者是增量并存，v1.1 不修改 v1 对象。
5. **`DlqAuditRecord.action` 无导出常量**：Schema 枚举为 `["enqueued", "requeued", "discarded"]`，代码 `queue_contract.py` 中以字面量校验（无模块级常量），行为与 Schema 一致，已在一致性测试中逐值验证。
6. **`non_retryable_errors` 非枚举**：`QueuePolicy.non_retryable_errors` 在 Schema 中只约束为 `ErrorCode` 模式数组（最多 64 项、去重）；默认 10 个不可重试错误码只存在于代码常量 `DEFAULT_NON_RETRYABLE_ERROR_CODES`。
7. **`QuotaDecision.http_status` 枚举去重后对齐**：代码 `QUOTA_HTTP_STATUS` 有 4 个键（`OK` 与 `IDEMPOTENCY_REPLAY` 都是 200），Schema 枚举是去重集合 `[200, 409, 429]`；测试以值域集合对账。
8. **`ErrorCode` 在 v1.2 无 `minLength`/`maxLength`**：仅靠 `pattern` 限长（最长 64 字符）；v1.1 也无长度字段，仅 `pattern`。两端模式字符串相同。

---

## 2. 错误码目录与代码 / Schema 三方一致性表

> **三方** = ① 代码常量（`ais/cloud/` 实际值）② Schema 枚举 / 模式（`cloud_contract.{v1,v1_1,v1_2}.schema.json`）③ 本冻结文档目录。
> 判定口径：**三方一致** = 代码常量集合与 Schema 枚举逐项相等且本目录逐项收录；**代码细分内部码** = Schema 未枚举（仅 `ErrorCode` 模式约束形状），代码层有固定常量/字面量，本目录逐项收录并注明形状匹配。

### 2.1 结果码 / 协议码（带 HTTP 映射）

| 层级 / 模块 | 代码常量 | 数量 | 代码集合（完整） | HTTP 映射（code→status） | Schema 落点与对账 | 三方判定 |
|---|---|---|---|---|---|---|
| RBAC 授权（`rbac.py`） | `AUTH_CODES` | 11 | `ALLOWED`、`CROSS_TENANT_DENIED`、`PRINCIPAL_REVOKED`、`SCOPE_DENIED`、`ROLE_DENIED`、`PROJECT_ACL_DENIED`、`PROJECT_ID_REQUIRED`、`UNKNOWN_ACTION`、`INVALID_PRINCIPAL`、`RESOURCE_TENANT_REQUIRED`、`INVALID_RESOURCE` | `ALLOWED`→200；其余 10 码→403（`AuthDecision.http_status` 属性） | v1 `$defs.AuthDecision.properties.code.enum` 逐项相等；`http_status.enum` = `[200, 403]` 等于代码值域 | **三方一致** |
| 配额决策（`metering.py`） | `QUOTA_CODES` | 4 | `OK`、`QUOTA_EXCEEDED`、`IDEMPOTENCY_REPLAY`、`IDEMPOTENCY_CONFLICT` | `OK`→200；`IDEMPOTENCY_REPLAY`→200；`QUOTA_EXCEEDED`→429；`IDEMPOTENCY_CONFLICT`→409 | v1 `$defs.QuotaDecision.properties.code.enum` 逐项相等；`http_status.enum` = `[200, 409, 429]` 等于 `QUOTA_HTTP_STATUS` 值域 | **三方一致** |
| 配额错误信封（`metering.py`） | `QuotaErrorEnvelope.error.code` | 2 | `QUOTA_EXCEEDED`、`IDEMPOTENCY_CONFLICT` | `QUOTA_EXCEEDED`→429；`IDEMPOTENCY_CONFLICT`→409 | v1 `$defs.QuotaErrorEnvelope.properties.error.properties.code.enum` 逐项相等；`http_status.enum` = `[409, 429]` | **三方一致** |
| v1 配额账本条目（`models.py`） | `QuotaLedgerEntry.code` | 2 | `OK`、`QUOTA_EXCEEDED` | 不适用（条目内 `outcome` 决定：`reserved`/`rejected`） | v1 `$defs.QuotaLedgerEntry.properties.code.enum` 逐项相等，且 `allOf` 条件与 `outcome` 对应 | **三方一致** |
| 配额账本（`ledger.py`） | `LEDGER_CODES` | 9 | `OK`、`IDEMPOTENCY_REPLAY`、`IDEMPOTENCY_CONFLICT`、`QUOTA_EXCEEDED`、`OVERDRAFT_NOT_ALLOWED`、`ENTRY_NOT_FOUND`、`INVALID_LEDGER_STATE`、`ALREADY_RELEASED`、`ALREADY_REVERSED` | `OK`→200；`IDEMPOTENCY_REPLAY`→200；`ALREADY_RELEASED`→200；`IDEMPOTENCY_CONFLICT`→409；`OVERDRAFT_NOT_ALLOWED`→409；`INVALID_LEDGER_STATE`→409；`ALREADY_REVERSED`→409；`ENTRY_NOT_FOUND`→404；`QUOTA_EXCEEDED`→429 | v1.1 **无结果码枚举**；9 码全部匹配 v1.1 `$defs.ErrorCode.pattern`（`^[A-Za-z][A-Za-z0-9_.:-]{0,63}$`） | **代码细分内部码**（Schema 仅形状约束） |
| 队列结果（`queue_contract.py`） | `QUEUE_RESULT_CODES` | 26 | `SUBMITTED`、`SUBMITTED_AFTER_EXPIRY`、`IDEMPOTENCY_REPLAY`、`IDEMPOTENCY_CONFLICT`、`JOB_ALREADY_EXISTS`、`JOB_NOT_FOUND`、`INVALID_QUEUE_STATE`、`NOT_YET_DUE`、`MAX_ATTEMPTS_EXCEEDED`、`LEASE_OWNER_MISMATCH`、`LEASE_EXPIRED`、`LEASED`、`STARTED`、`COMPLETED`、`RETRY_SCHEDULED`、`DEAD_LETTERED`、`TIMED_OUT`、`CANCELED`、`CANCEL_REQUESTED`、`CANCEL_REQUESTED_CONFLICT`、`CANCEL_NOT_REQUESTED`、`CANCEL_CONFLICT`、`DLQ_NOT_FOUND`、`DLQ_ALREADY_RESOLVED`、`DLQ_REQUEUED`、`DLQ_DISCARDED` | `SUBMITTED`→201；`SUBMITTED_AFTER_EXPIRY`→201；`IDEMPOTENCY_REPLAY`→200；`IDEMPOTENCY_CONFLICT`→409；`JOB_ALREADY_EXISTS`→409；`JOB_NOT_FOUND`→404；`INVALID_QUEUE_STATE`→409；`NOT_YET_DUE`→409；`MAX_ATTEMPTS_EXCEEDED`→409；`LEASE_OWNER_MISMATCH`→409；`LEASE_EXPIRED`→409；`LEASED`→200；`STARTED`→200；`COMPLETED`→200；`RETRY_SCHEDULED`→200；`DEAD_LETTERED`→200；`TIMED_OUT`→200；`CANCELED`→200；`CANCEL_REQUESTED`→202；`CANCEL_REQUESTED_CONFLICT`→409；`CANCEL_NOT_REQUESTED`→409；`CANCEL_CONFLICT`→409；`DLQ_NOT_FOUND`→404；`DLQ_ALREADY_RESOLVED`→409；`DLQ_REQUEUED`→200；`DLQ_DISCARDED`→200 | v1.1 **无结果码枚举**；26 码全部匹配 `ErrorCode.pattern` | **代码细分内部码**（Schema 仅形状约束） |
| 服务编排结果（`service_contract.py`） | `SERVICE_CODES` | 11 | `OK`、`CROSS_TENANT_DENIED`、`PERMISSION_DENIED`、`QUOTA_EXCEEDED`、`IDEMPOTENCY_CONFLICT`、`NOT_FOUND`、`STATE_CONFLICT`、`ALREADY_REVERSED`、`REASON_REQUIRED`、`INVALID_ARGUMENT`、`LEDGER_REJECTED` | `OK`→200；`CROSS_TENANT_DENIED`→403；`PERMISSION_DENIED`→403；`QUOTA_EXCEEDED`→429；`IDEMPOTENCY_CONFLICT`→409；`NOT_FOUND`→404；`STATE_CONFLICT`→409；`ALREADY_REVERSED`→409；`REASON_REQUIRED`→400；`INVALID_ARGUMENT`→400；`LEDGER_REJECTED`→409 | v1.2 `$defs.ServiceCallResult.properties.code.enum` 逐项相等；`http_status.enum` = `[200, 400, 403, 404, 409, 429]` 等于 `SERVICE_HTTP_STATUS` 值域 | **三方一致** |
| 可观测错误码（`observability.py`） | `OBS_ERROR_CODES` | 20 | `INVALID_TRACE_CONTEXT`、`INVALID_AUDIT_EVENT`、`INVALID_AUDIT_ACTION`、`INVALID_AUDIT_DECISION`、`INVALID_REASON_CODE`、`INVALID_RESOURCE_TYPE`、`INVALID_TIMESTAMP`、`INVALID_DETAILS`、`SECRET_FIELD_REJECTED`、`PLAINTEXT_SECRET_REJECTED`、`ENTRY_HASH_MISMATCH`、`INVALID_EVENT_HASH`、`DUPLICATE_EVENT_ID`、`UNKNOWN_METRIC`、`METRIC_KIND_MISMATCH`、`METRIC_INVALID_VALUE`、`METRIC_INVALID_LABEL`、`METRIC_LABEL_NOT_ALLOWED`、`METRIC_HIGH_CARDINALITY_LABEL`、`INVALID_METRIC_DEFINITION` | 不适用（本地异常 `InvariantViolation.code`） | v1.1 / v1.2 **无枚举**；全部匹配 `ErrorCode.pattern` | **代码细分内部码**（Schema 仅形状约束） |
| Trace 错误码（`observability.py`） | `TRACE_ERROR_CODES` | 9 | `CROSS_TENANT_DENIED`、`INVALID_TRACE_ID`、`INVALID_SPAN_ID`、`INVALID_PARENT_SPAN_ID`、`INVALID_TRACE_FLAGS`、`INVALID_TRACE_VERSION`、`INVALID_TRACEPARENT`、`TRACE_MISMATCH`、`TRACE_PARENT_SPAN_MISMATCH` | 不适用（本地异常码；`CROSS_TENANT_DENIED` 同时是授权/服务码） | v1.2 **无枚举**；全部匹配 `ErrorCode.pattern` | **代码细分内部码**（与授权/服务码共享 `CROSS_TENANT_DENIED`） |

补充：`QuotaErrorEnvelope` 是 `QuotaDecision` 拒绝结果的 HTTP 信封（仅 409/429 两个拒绝码），不是独立第四套码；`QuotaLedgerEntry.code` 是 `QUOTA_CODES` 的 2 元子集。

### 2.2 原因码 / 状态枚举（与 Schema 枚举对齐）

| 代码常量（模块） | 值（数量） | Schema 落点 | 判定 |
|---|---|---|---|
| `PLAN_TIERS`（models） | `free`、`pro`、`team`、`enterprise`（4） | v1 `Tenant.plan_tier`、`QuotaPlan.tier`、`QuotaLedgerEntry.plan_tier` | 一致 |
| `TENANT_STATUSES`（models） | `active`、`suspended`、`deleted`（3） | v1 `Tenant.status` | 一致 |
| `ROLES`（models） | `owner`、`admin`、`editor`、`viewer`、`service_agent`（5） | v1 `Principal.role` | 一致 |
| `PRINCIPAL_KINDS`（models） | `user`、`service_agent`（2） | v1 `Principal.kind`（`allOf` 约束 role ⇔ kind `service_agent`） | 一致 |
| `PERMISSIONS`（models） | 17 项：`tenant:read`、`tenant:manage`、`member:invite`、`member:manage`、`project:create`、`project:read`、`project:write`、`project:delete`、`job:submit`、`job:read`、`job:cancel`、`artifact:read`、`artifact:export`、`apikey:manage`、`audit:read`、`billing:read`、`billing:manage` | v1 `Principal.scopes.items`、`ApiKey.scopes.items` | 一致 |
| `QUOTA_DIMENSIONS`（models） | `sandbox_cpu_seconds`、`model_tokens`、`storage_gb_month`、`concurrent_jobs`、`exports`（5） | v1 `QuotaLedgerEntry.dimension` / `QuotaDecision.dimension` / `QuotaErrorEnvelope.error.dimension`；v1.1 `LedgerEntry.dimension` | 一致 |
| `JOB_STATUSES`（models） / `QUEUE_STATUSES`（queue） | `queued`、`leased`、`running`、`succeeded`、`failed`、`canceled`、`timed_out`（7） | v1 `CloudJob.status`；v1.1 `CancelTransition.from_status` / `to_status`；v1.2 `ServiceCallResult.job_status` | 一致 |
| `TERMINAL_JOB_STATUSES` / `TERMINAL_QUEUE_STATUSES` | `succeeded`、`failed`、`canceled`、`timed_out`（4） | 无独立 Schema 字段；与 `ALLOWED_JOB_TRANSITIONS` 中出边为空的终态集合一致 | 代码内不变量 |
| `AUDIT_RESOURCE_TYPES`（models / observability） | `tenant`、`project`、`job`、`artifact`、`member`、`api_key`、`billing`、`quota`、`auth`（9） | v1 `AuditEvent.resource_type`；v1.2 `ObservabilityAuditEvent.resource_type` | 一致 |
| `AUDIT_DECISIONS` / `OBSERVABILITY_DECISIONS` | `allow`、`deny`（2） | v1 `AuditEvent.decision`；v1.2 `ObservabilityAuditEvent.decision` | 一致 |
| `LEDGER_ENTRY_KINDS`（ledger） | `reserve`、`settle`、`release`、`reverse`（4） | v1.1 `LedgerEntry.kind` | 一致 |
| `DLQ_SOURCE_REASONS`（queue） | `MAX_ATTEMPTS_EXCEEDED`、`NON_RETRYABLE_ERROR`（2） | v1.1 `DeadLetterEntry.source_reason` | 一致 |
| `DLQ_STATUSES`（queue） | `pending`、`requeued`、`discarded`（3） | v1.1 `DeadLetterEntry.status` | 一致 |
| `CANCEL_OUTCOMES`（queue） | `canceled`、`cancel_requested`、`conflict`（3） | v1.1 `CancelTransition.outcome`；v1.2 `ServiceCallResult.cancel_outcome` | 一致 |
| `METRICS_CATALOG` 指标名（observability） | 12 个：`ais_cloud_service_requests_total`、`ais_cloud_auth_decisions_total`、`ais_cloud_quota_operations_total`、`ais_cloud_jobs_submitted_total`、`ais_cloud_jobs_completed_total`、`ais_cloud_jobs_dead_lettered_total`、`ais_cloud_queue_cancel_total`、`ais_cloud_job_execution_seconds`、`ais_cloud_quota_used_units`、`ais_cloud_quota_utilization_ratio`、`ais_cloud_audit_events_total`、`ais_cloud_ledger_invariant_violations` | v1.2 `MetricSample.name.enum` 逐项相等 | 一致 |
| `METRIC_KINDS`（observability） | `counter`、`gauge`、`histogram`（3） | v1.2 `MetricSample.kind.enum`；每个目录定义的 `kind` 均在枚举内 | 一致 |
| `METRIC_UNITS`（observability） | `1`、`s`、`ratio`、`units`（4） | v1.2 `MetricSample.unit.enum`；每个目录定义的 `unit` 均在枚举内 | 一致 |
| `METRIC_ALLOWED_LABEL_KEYS` / `FORBIDDEN_LABEL_KEYS`（observability） | 允许 9 项（`action`、`code`、`decision`、`dimension`、`operation`、`outcome`、`role`、`source_reason`、`tenant_id`）；禁用 27 项（含 `user_id`、`job_id`、`request_id`、`trace_id`、`raw_prompt` 等） | v1.2 `MetricSample.labels` 只约束值的模式；标签键白名单与高基数禁令在语义层（`InMemoryMetricsSink`）执行 | 语义层不变量 |
| `SERVICE_CALL_OPERATIONS`（service） | `submit_job`、`lease_job`、`start_job`、`complete_job`、`fail_job`、`cancel_job`、`confirm_cancel_job`、`reverse_settlement`（8） | v1.2 `ServiceCallResult.operation.enum` 逐项相等 | 一致 |
| `TRACE_VERSION`（observability） | `00` | v1.2 `TraceContext.version.const`；`traceparent` 模式只接受 `00` | 一致 |
| `QUOTA_SOFT_WARNING_CODE`（metering） | `QUOTA_SOFT_WARNING_80` | v1 `QuotaDecision.warning_code.const` | 一致 |
| `ServiceCallResult.reason_code` 原因码：`SERVICE_REASON_REQUIRED`、`SERVICE_REASON_TRACE_TENANT_MISMATCH`、`SERVICE_REASON_TENANT_NOT_REGISTERED`、`SERVICE_REASON_MISSING_RESERVATION` | `REASON_REQUIRED`、`TRACE_TENANT_MISMATCH`、`TENANT_NOT_REGISTERED`、`MISSING_RESERVATION`（4） | v1.2 `ServiceCallResult.reason_code` 仅 `ErrorCode` 模式，**不枚举**；`SERVICE_REASON_REQUIRED` 与 `SERVICE_CODES` 的 `REASON_REQUIRED` 同名 | 代码细分内部码 |
| `DEFAULT_NON_RETRYABLE_ERROR_CODES`（queue） | 10 项：`CANCELED`、`CROSS_TENANT_DENIED`、`FORBIDDEN`、`INVALID_REQUEST`、`POISON_MESSAGE`、`QUOTA_EXCEEDED`、`SCHEMA_INVALID`、`SPEC_INVALID`、`UNAUTHORIZED`、`VALIDATION_ERROR` | v1.1 `QueuePolicy.non_retryable_errors` 仅约束为 `ErrorCode` 模式数组（无枚举） | 代码细分内部码 |
| `QUEUE_STATUSES` / `JOB_STATUSES` 七态状态机 `ALLOWED_JOB_TRANSITIONS` | `queued→{leased,canceled,timed_out}`；`leased→{running,queued,canceled,timed_out}`；`running→{succeeded,failed,canceled,timed_out}`；终态无出边 | v1 `CloudJob.description` 写明同一转移表；Schema 枚举七态与代码键集合一致 | 代码唯一真相（Schema 文档对齐） |

### 2.3 模块内部不变量异常码（AST 提取；`InvariantViolation` / `CloudContractError` 机器码）

说明：这些码是**本地契约异常码**，不进入 v1/v1.1/v1.2 的任何枚举；全部匹配 `ErrorCode.pattern`（`^[A-Za-z][A-Za-z0-9_.:-]{0,63}$`）。共 103 个唯一码（含与结果码/授权码重叠者，如 `CROSS_TENANT_DENIED`、`MAX_ATTEMPTS_EXCEEDED`、`TENANT_NOT_REGISTERED`）。

| 模块 | 数量 | 内部异常码（完整） |
|---|---|---|
| `ais/cloud/__init__.py` | 0 | 仅 re-export，无内部异常码 |
| `ais/cloud/models.py` | 41 | `API_KEY_REVOKED`、`CONTRACT_SCHEMA_MISSING`、`CROSS_TENANT_DENIED`、`DUPLICATE_IDEMPOTENCY_KEY`、`ERROR_CODE_REQUIRED`、`INCOMPLETE_PLAN`、`INCONSISTENT_LEDGER_ENTRY`、`INCONSISTENT_REVOCATION`、`INVALID_ATTEMPTS`、`INVALID_AUDIT_ACTION`、`INVALID_AUDIT_DECISION`、`INVALID_ERROR_CODE`、`INVALID_IDEMPOTENCY_KEY`、`INVALID_IDENTIFIER`、`INVALID_JOB_TRANSITION`、`INVALID_KEY_PREFIX`、`INVALID_LEDGER_OUTCOME`、`INVALID_PLAN`、`INVALID_PLAN_LIMIT`、`INVALID_PLAN_TIER`、`INVALID_PRINCIPAL_KIND`、`INVALID_REASON_CODE`、`INVALID_RESOURCE_TYPE`、`INVALID_REVOKED_FLAG`、`INVALID_SCOPE`、`INVALID_TENANT_ID`、`INVALID_TENANT_STATUS`、`INVALID_TIMESTAMP`、`INVALID_USAGE`、`LEASE_OWNER_REQUIRED`、`MAX_ATTEMPTS_EXCEEDED`、`NEGATIVE_BALANCE`、`PROJECT_ACCESS_DENIED`、`RESULT_REF_OUTSIDE_TENANT_PREFIX`、`REVOKED_AT_REQUIRED`、`ROLE_KIND_MISMATCH`、`SCOPES_REQUIRED`、`SUCCESS_WITH_ERROR_CODE`、`TENANT_NOT_ACTIVE`、`UNKNOWN_CONTRACT_KIND`、`UNKNOWN_DIMENSION` |
| `ais/cloud/rbac.py` | 0 | （无） |
| `ais/cloud/metering.py` | 12 | `CROSS_TENANT_DENIED`、`DIMENSION_MISMATCH`、`DIMENSION_REQUIRED`、`INCONSISTENT_DECISION`、`INVALID_DECISION`、`INVALID_PLAN`、`INVALID_REQUEST`、`INVALID_TENANT_ID`、`INVALID_USAGE`、`OVERAGE_BILLING_FORBIDDEN`、`TENANT_ID_REQUIRED`、`UNKNOWN_DIMENSION` |
| `ais/cloud/ledger.py` | 23 | `BALANCE_EXCEEDS_LIMIT`、`CONTRACT_SCHEMA_MISSING`、`CROSS_TENANT_DENIED`、`ENTRY_HASH_MISMATCH`、`INVALID_CLOCK`、`INVALID_ENTRY_HASH`、`INVALID_LEDGER_AMOUNT`、`INVALID_LEDGER_ENTRY`、`INVALID_LEDGER_KIND`、`INVALID_LEDGER_RESULT`、`INVALID_NUMBER`、`INVALID_PLAN`、`INVALID_SEQUENCE`、`INVALID_SETTLE_FLAG`、`INVALID_TENANT_ID`、`INVALID_TEXT`、`INVALID_TIMESTAMP`、`NEGATIVE_BALANCE`、`OVERAGE_BILLING_FORBIDDEN`、`REASON_REQUIRED`、`RELATED_ENTRY_REQUIRED`、`UNKNOWN_CONTRACT_KIND`、`UNKNOWN_DIMENSION` |
| `ais/cloud/queue_contract.py` | 32 | `AUDIT_TRAIL_REQUIRED`、`CANCEL_ACTOR_REQUIRED`、`CROSS_TENANT_DENIED`、`ERROR_CODE_REQUIRED`、`INVALID_BOOLEAN`、`INVALID_CANCEL_OUTCOME`、`INVALID_CANCEL_TRANSITION`、`INVALID_CLOCK`、`INVALID_DLQ_ATTEMPTS`、`INVALID_DLQ_AUDIT`、`INVALID_DLQ_SOURCE`、`INVALID_DLQ_STATE`、`INVALID_DLQ_STATUS`、`INVALID_ERROR_CODE`、`INVALID_FINGERPRINT`、`INVALID_IDEMPOTENCY_DECISION`、`INVALID_IDEMPOTENCY_PARAMS`、`INVALID_IDEMPOTENCY_RECORD`、`INVALID_IDEMPOTENCY_TTL`、`INVALID_INTEGER`、`INVALID_JOB_STATUS`、`INVALID_LEDGER`、`INVALID_QUEUE_JOB`、`INVALID_QUEUE_POLICY`、`INVALID_QUEUE_RESULT`、`INVALID_RNG_SAMPLE`、`INVALID_TENANT_ID`、`INVALID_TEXT`、`INVALID_TIMESTAMP`、`LEASE_OWNER_REQUIRED`、`MAX_ATTEMPTS_EXCEEDED`、`REASON_REQUIRED` |
| `ais/cloud/observability.py` | 25 | `CONTRACT_SCHEMA_MISSING`、`DUPLICATE_EVENT_ID`、`ENTRY_HASH_MISMATCH`、`INVALID_AUDIT_ACTION`、`INVALID_AUDIT_DECISION`、`INVALID_AUDIT_EVENT`、`INVALID_CLOCK`、`INVALID_DETAILS`、`INVALID_EVENT_HASH`、`INVALID_IDENTIFIER`、`INVALID_METRIC_DEFINITION`、`INVALID_REASON_CODE`、`INVALID_RESOURCE_TYPE`、`INVALID_TENANT_ID`、`INVALID_TIMESTAMP`、`INVALID_TRACE_CONTEXT`、`METRIC_HIGH_CARDINALITY_LABEL`、`METRIC_INVALID_LABEL`、`METRIC_INVALID_VALUE`、`METRIC_KIND_MISMATCH`、`METRIC_LABEL_NOT_ALLOWED`、`PLAINTEXT_SECRET_REJECTED`、`SECRET_FIELD_REJECTED`、`UNKNOWN_CONTRACT_KIND`、`UNKNOWN_METRIC` |
| `ais/cloud/service_contract.py` | 10 | `INCONSISTENT_IDEMPOTENCY_GENERATION`、`INVALID_CLOCK`、`INVALID_OBSERVABILITY`、`INVALID_PLAN`、`INVALID_QUEUE_POLICY`、`INVALID_SERVICE_RESULT`、`INVALID_TENANT_ID`、`INVALID_TRACE_CONTEXT`、`TENANT_ALREADY_REGISTERED`、`TENANT_NOT_REGISTERED` |

### 2.4 三方一致性核对结论

- **三方完全一致（代码常量 = Schema 枚举 = 本目录）**：`AUTH_CODES`（11，含 `http_status` 值域 `[200,403]`）、`QUOTA_CODES`（4，含 `http_status` 值域 `[200,409,429]`）、`QuotaErrorEnvelope` 拒绝码（2，含 `[409,429]`）、`QuotaLedgerEntry.code`（2）、`SERVICE_CODES`（11，含 `http_status` 值域 `[200,400,403,404,409,429]`）、`DLQ_SOURCE_REASONS`（2）、`CANCEL_OUTCOMES`（3）、`PLAN_TIERS`、`TENANT_STATUSES`、`ROLES`、`PRINCIPAL_KINDS`、`PERMISSIONS`（17）、`QUOTA_DIMENSIONS`（5）、`JOB_STATUSES`（7）、`AUDIT_RESOURCE_TYPES`（9）、`AUDIT_DECISIONS`（2）、`LEDGER_ENTRY_KINDS`（4）、`DLQ_STATUSES`（3）、`METRICS_CATALOG`（12 名）/`METRIC_KINDS`（3）/`METRIC_UNITS`（4）、`SERVICE_CALL_OPERATIONS`（8）、`TRACE_VERSION`（`00`）、`QUOTA_SOFT_WARNING_CODE`（`QUOTA_SOFT_WARNING_80`）。
- **代码细分内部码（Schema 不枚举、仅 `ErrorCode` 模式约束形状）**：`LEDGER_CODES`（9）、`QUEUE_RESULT_CODES`（26）、`OBS_ERROR_CODES`（20）、`TRACE_ERROR_CODES`（9）、4 个 `SERVICE_REASON_*`、`DEFAULT_NON_RETRYABLE_ERROR_CODES`（10）、以及 §2.3 的模块内部异常码。
- **HTTP 映射**：`LEDGER_HTTP_STATUS` 与 `QUEUE_RESULT_HTTP` 只存在于代码层（v1.1 无结果对象 kind，Schema 无对应 `http_status` 字段），键集合分别与码集合完全相等且 `OK`→200、其余 4xx；`QUOTA_HTTP_STATUS`、`SERVICE_HTTP_STATUS` 与 Schema 枚举值域集合逐值相等；`AuthDecision.http_status` 按 `ALLOWED`→200、其余→403 派生，与 v1 枚举 `[200, 403]` 一致。
- **如实保留的差异**：见 §1.5（`Timestamp` 松紧、`Id` 长度约束写法、结果码枚举覆盖面、两套账本对象并存、无导出常量的 `DlqAuditRecord.action` 等），不为凑「完全一致」而改动冻结文件。

---

## 3. 模块清单与不变量总览

### 3.1 `ais/cloud/` 8 个模块

| 模块 | 职责 | 依赖（顶层 import；延迟 import 另注） | 核心公开符号 | 核心不变量 |
|---|---|---|---|---|
| `__init__.py` | 包入口：聚合导出 v1 / v1.1 / v1.2 全部符号（`__all__` 去重） | `__future__`、`ais`（本包） | 全部公开符号 re-export | 导出名唯一、全部可 `hasattr` 访问；不引入任何外部依赖 |
| `models.py` | 租户 / 主体 / API Key / 配额套餐 / v1 账本条目 / 七态任务 / 审计事件 / v1 Schema 校验辅助 | `dataclasses`、`datetime`、`enum`、`json`、`math`、`pathlib`、`re`、`typing`、`uuid`；延迟：`ais.spec.schema.lightweight_validate`（本地纯函数） | `Tenant`、`Principal`、`ApiKey`、`Role`、`Permission`、`ROLE_PERMISSIONS`、`QuotaPlan`、`DRAFT_PLANS`、`QuotaLedgerEntry`、`UsageState`、`CloudJobStatus`、`CloudJob`、`ALLOWED_JOB_TRANSITIONS`、`AuditEvent`、`load_cloud_contract_schema`、`validate_cloud_document` | 安全 ID 正则防前缀穿越；跨租户 `CrossTenantAccessError`；余额不为负；`result_ref` 必须本租户本项目前缀；`overage_billing` 恒 `false`；`service_agent` 必带 scopes 且 role ⇔ kind；七态状态机只允许表内转移 |
| `rbac.py` | 纯函数 RBAC + 项目级 ACL + API Key 作用域 + 吊销（11 步 fail-closed 决策） | `dataclasses`、`re`、`typing`、`ais`（models） | `authorize()`、`AuthDecision`、`AUTH_CODES`、`permission_matrix()`、`PROJECT_SCOPED_PERMISSIONS` | 默认拒绝；跨租户在角色判断前立即 `CROSS_TENANT_DENIED`；吊销 `PRINCIPAL_REVOKED`；scope/role/project ACL 逐层拒绝；`http_status` 200/403 |
| `metering.py` | 纯函数配额决策：幂等防重扣、80% 软告警、100% 硬拒 429、不超额、不扣负 | `dataclasses`、`typing`、`uuid`、`ais`（models） | `check_and_reserve_quota()`、`QuotaRequest`、`QuotaDecision`、`QUOTA_CODES`、`QUOTA_HTTP_STATUS`、`EPS` | 同键同参重放 `IDEMPOTENCY_REPLAY`、同键异参 409 `IDEMPOTENCY_CONFLICT`；`used+requested>limit` 即 429 且余额不变；`overage_billing` 恒 `false`；负余额拒绝 |
| `ledger.py` | 配额「预占→结算→冲正」不可变分录 + 哈希链 + 线程安全内存账本 + v1.1 Schema 校验辅助 | `dataclasses`、`datetime`、`hashlib`、`json`、`math`、`pathlib`、`re`、`threading`、`typing`、`uuid`、`ais`（models/metering）；延迟：`ais.spec.schema.lightweight_validate` | `LedgerEntry`、`LedgerResult`、`QuotaLedger`（`reserve`/`settle`/`release`/`reverse`/`verify_invariants`）、`LEDGER_CODES`、`LEDGER_HTTP_STATUS`、`LEDGER_ENTRY_KINDS`、`load_cloud_contract_v1_1_schema`、`validate_cloud_v1_1_document` | 只追加不可变；`reserve=+amount`、`settle=实际-预占`（多退少补，默认禁隐式透支）、`release=-预占`（仅未结算、幂等）、`reverse=-settle`（仅已结算、一次、理由必填）；`sequence` 连续 + `prev_entry_id` 链 + `entry_hash` SHA-256；无负余额、无孤立/重复关联；流水重放余额 == 汇总余额；`RLock` 线程安全 |
| `queue_contract.py` | 队列深化契约：重试退避 + 抖动、幂等 TTL、DLQ、七态取消语义、内存参考队列（可注入账本释放预占） | `dataclasses`、`datetime`、`hashlib`、`json`、`math`、`re`、`threading`、`time`、`typing`、`uuid`、`ais`（models/ledger/metering） | `QueuePolicy`、`compute_retry_delay_s`、`is_retryable_error`、`IdempotencyStore`、`DeadLetterEntry`、`DlqAuditRecord`、`CancelTransition`、`QueueJob`、`QueueResult`、`QueueContract`、`QUEUE_RESULT_CODES`、`QUEUE_RESULT_HTTP`、`CANCEL_OUTCOMES`、`DLQ_SOURCE_REASONS` | 退避封顶 `max_delay_s`；同键同参重放 / 异参 409 / 过期新 generation 保留历史；超 `max_attempts` 或不可重试错误自动进 DLQ 并释放预占；取消七态语义（queued 立即 canceled + 释放；leased/running 合作式 `cancel_requested`；终态冲突 409）；租约到期回收 |
| `observability.py` | Trace 上下文（W3C）、指标目录 + 内存 sink、结构化审计 append-only 哈希链 + 脱敏拒收、可观测汇总 + v1.2 Schema 校验辅助 | `dataclasses`、`datetime`、`hashlib`、`json`、`math`、`pathlib`、`re`、`secrets`、`threading`、`typing`、`uuid`、`ais`（models）；延迟：`ais.spec.schema.lightweight_validate` | `TraceContext`、`TraceParent`、`parse_traceparent`、`is_valid_traceparent`、`assert_trace_continuation`、`MetricDefinition`、`METRICS_CATALOG`、`MetricSample`、`InMemoryMetricsSink`、`ObservabilityAuditEvent`、`AuditSink`、`ObservabilityBundle`、`SECRET_PATTERNS`、`detect_plaintext_secret`、`assert_no_plaintext_secret`、`OBS_ERROR_CODES`、`TRACE_ERROR_CODES` | traceparent 仅 version `00`、小写十六进制、非全零；trace 绑租户，跨租户 `CROSS_TENANT_DENIED`；指标名 `ais_cloud_*`、标签白名单、高基数标签硬拒、数值有限且按类型校验；审计哈希链 + 连续序号 + prev 链 + 索引一致；details 扁平 ≤16 项、键小写蛇形、值 ≤256、无控制字符、键与值都拒收明文密钥且**不回显**；拒收零落盘 |
| `service_contract.py` | 端到端内存参考编排器：租户隔离 + RBAC + 配账本 + 队列 + 可观测 + 统一 `ServiceCallResult` | `dataclasses`、`datetime`、`hashlib`、`re`、`threading`、`time`、`typing`、`ais`（全部前序模块） | `CloudServiceContract`（`register_tenant`、`submit_job`、`lease_job`、`start_job`、`complete_job`、`fail_job`、`cancel_job`、`confirm_cancel_job`、`reverse_settlement`、`verify_invariants`）、`ServiceCallResult`、`SERVICE_CODES`、`SERVICE_HTTP_STATUS`、`SERVICE_CALL_OPERATIONS`、`REVERSAL_ROLES`、`REVERSAL_PERMISSIONS`、`AUDIT_*` | 每次调用必产审计 + 指标 + trace_id 透传；跨租户一律 `CROSS_TENANT_DENIED`(403) 且零扣减/零入队/目标租户零污染（拒绝审计写攻击者租户）；trace 租户不匹配 `TRACE_TENANT_MISMATCH` 且不写入被污染 trace；主链路 reserve→submit→lease→start→complete→settle；失败/取消释放；冲正仅 owner/admin + 必填原因 + 防二次；`verify_invariants()==()` |

### 3.2 纯 stdlib 边界（已测试）

- 全部 8 个模块的 import 根仅限 stdlib 集合（`__future__`、`dataclasses`、`datetime`、`enum`、`hashlib`、`json`、`math`、`pathlib`、`re`、`secrets`、`threading`、`time`、`typing`、`uuid`）与本包 `ais`；唯一的跨包延迟导入是本地纯函数 `ais.spec.schema.lightweight_validate`。
- 零网络（socket / requests / httpx / urllib / http.client 全部不出现；测试 monkeypatch `socket.socket` / `create_connection` / `getaddrinfo` 为爆炸函数后全流程仍通过）；零数据库 / 队列 / 对象存储 / 云 SDK；零 `os.environ` 凭据读取；零 `subprocess`；零外部可观测 SDK（opentelemetry / prometheus_client / statsd / datadog / sentry）。
- **零 `ais/server.py` 接线**：8 个模块不引用 `ais.server`；`ais/server.py` 不出现 `ais.cloud` / `ais/cloud` / `cloud_contract` / `observability` / `service_contract` / `/api/cloud` / `/api/v3`；`pyproject.toml` 未新增任何云/DB/队列/可观测/校验依赖。

### 3.3 核心不变量清单（INV）

- **INV-01 租户隔离**：所有 ID 匹配 `^[a-z0-9][a-z0-9_-]{0,62}$`（无 `/`、`.`、空白、控制字符）；对象前缀固定 `tenants/{tenant_id}/projects/{project_id}/`；`assert_same_tenant` 不同即抛 `CrossTenantAccessError("CROSS_TENANT_DENIED")`。
- **INV-02 默认拒绝**：未知动作 / 非 Principal / 空租户 / 已吊销 / 越作用域 / 角色不授予 / ACL 不含 / 缺项目 id 全部拒绝，绝不异常式放行。
- **INV-03 跨租户即刻拒**：`authorize()` 第 4 步在任何角色/作用域判断前返回 `CROSS_TENANT_DENIED`；服务层映射为 `CROSS_TENANT_DENIED`(403)，零副作用。
- **INV-04 配额口径**：`overage_billing` 永远 `false`；利用率 ≥ 80% 软告警 `QUOTA_SOFT_WARNING_80`；≥ 100%（越限）硬拒 `429 QUOTA_EXCEEDED` 且不扣减；不允许负余额；幂等键同键同参重放、同键异参 409；浮点容差 `EPS=1e-9` 仅吸浮点噪声。
- **INV-05 账本不可变哈希链**：分录只追加不修改不删除；`reserve`/`settle`/`release`/`reverse` 金额与 `balance_delta` 关系固定；同一预占至多 settle 一次或 release 一次且互斥；同一结算至多 reverse 一次；`sequence` 从 1 连续、`prev_entry_id` 链、`entry_hash` 覆盖全部字段；`verify_invariants()` 重放流水余额 == 汇总余额且不为负/不越上限。
- **INV-06 队列幂等与 DLQ**：退避 `min(base * factor^(attempt-1), max_delay)` 再抖动且最终不超 `max_delay`；幂等键 TTL 过期换代并保留历史；`max_attempts` 耗尽或不可重试错误自动入 DLQ 并释放预占；DLQ 重放新 job + 新幂等键并保留来源原因，丢弃必须带原因。
- **INV-07 取消语义七态**：`queued` 立即 `canceled` 并释放；`leased`/`running` 先置 `cancel_requested=true` 待 worker `confirm_cancel` 后取消并释放；终态取消返 409 `CANCEL_CONFLICT`，不释放。
- **INV-08 Trace 防污染**：traceparent 严格 W3C（version `00`、32/16 位小写十六进制、非全零、flags 2 位）；`child()` 继承租户与 trace_id；跨租户续接 / 租户不匹配一律 `CROSS_TENANT_DENIED`。
- **INV-09 指标契约**：指标名 `^ais_cloud_[a-z][a-z0-9_]{0,52}$`；类型 / 单位白名单；标签键必须在指标目录 `allowed_labels` 内且不在高基数黑名单；值有限、counter/histogram ≥ 0、ratio ∈ [0,1]。
- **INV-10 审计脱敏**：append-only 哈希链（序号连续、prev 链、hash、事件 id 唯一、索引一致）；`details` 扁平 ≤16 项、键 `^[a-z][a-z0-9_]{0,31}$`、值 ≤256 字符无控制字符；键与值均扫描明文密钥（10 类模式 + 18 个凭据字段名）并拒收，异常信息与已存记录**0 回显**；拒绝零落盘。
- **INV-11 端到端编排**：`ServiceCallResult` 必须 `code ∈ SERVICE_CODES` 且 `http_status == SERVICE_HTTP_STATUS[code]`、`ok ⇔ code=OK`、`operation ∈ SERVICE_CALL_OPERATIONS`、`job_status ∈ JOB_STATUSES`、`cancel_outcome ∈ CANCEL_OUTCOMES`；每次调用产生审计与指标，`trace_id` 全链路一致；冲正仅 `REVERSAL_ROLES={owner, admin}` 且具 `audit:read` + `billing:read`、必填原因、防二次冲正；`CloudServiceContract.verify_invariants()` 复核账本 + 队列预占一致性 + 审计/指标。
- **INV-12 契约冻结**：三份 Schema 字节级 SHA-256 冻结（§0）；任何新能力只通过新版本文件增量新增；本棒与后续棒不得越权真上云、不得写入任何真实密钥 / 域名 / 付款信息。

---

## 4. 未来真上云前置条件清单（只列不执行）

> **遵守事项**：以下全部事项**未执行**，且必须由宝宝**亲手批准 / 提供**后才能启动。本棒及前三棒均未申请任何域名、未注册或登录任何云账号、未绑定任何付款方式、未生成或写入任何真实密钥、未执行任何部署命令、未连接任何外部服务。所有配额数字（`DRAFT_PLANS`）与成本估算均为草案，不是商业报价或承诺（成本口径见 `docs/PHASE5_CLOUD_BLUEPRINT.md` §5）。

| # | 事项 | 需要宝宝亲手批准 / 提供的内容 | 状态 |
|---|---|---|---|
| 1 | 域名与 DNS | 选定根域名与子域名规划、DNS 服务商与账号、解析记录 / TTL / （可选）DNSSEC/DANE；授权由谁改 DNS | **未执行 / 待用户批准** |
| 2 | 云厂商账号与项目 | 云厂商选择、主账号或组织/项目、部署 Region / 可用区、IAM 最小权限边界与谁持有管理员 | **未执行 / 待用户批准** |
| 3 | 预算、付款与账单告警 | 月度硬预算上限、付款方式（绑卡 / 企业对公）、预算告警阈值与通知渠道、停机保护（budget cap） | **未执行 / 待用户批准** |
| 4 | TLS 证书与私钥托管 | 证书签发方式（ACME 自动续期 / 云托管证书 / 企业证书）、私钥存放位置与访问权限、续期失败告警 | **未执行 / 待用户批准** |
| 5 | 密钥与 KMS | KMS/Vault 选型、API Key 哈希盐/pepper 的存放与轮换、JWT/session 签名密钥生成与轮换、环境变量/密文注入方式 | **未执行 / 待用户批准** |
| 6 | 结构化元数据存储 | 真实 Postgres 选型与版本、托管或自建、行级安全 RLS 策略、迁移工具与版本化、备份策略、连接池与最小权限账号 | **未执行 / 待用户批准** |
| 7 | 队列与缓存存储 | 真实 Redis / SQS / Postgres 队列选型、持久化与 ACK 语义、幂等键 TTL 存储、DLQ 保留期与归档 | **未执行 / 待用户批准** |
| 8 | 对象存储 | S3 兼容对象存储选型、Bucket 策略与禁止公共读、服务端加密（KMS）、前缀与生命周期、版本化/对象锁（WORM）、配额与清理 | **未执行 / 待用户批准** |
| 9 | 外部 LLM / VLM API | 使用哪家 API 与模型、真实 API Key 的存放（仅密文/密钥管理）、调用配额与速率上限、成本告警与熔断、数据是否出境/留存 | **未执行 / 待用户批准** |
| 10 | 计算沙箱与宿主 | 容器 / microVM / 托管 Runner 选型、节点规格与自动扩缩、CPU/内存/磁盘配额、网络隔离与 egress 白名单、镜像与供应链签名 | **未执行 / 待用户批准** |
| 11 | 身份认证与成员体系 | OIDC/SSO 身份提供方、登录方式、短效 JWT + HttpOnly Cookie 策略、初始 owner 账号、成员邀请方式、API Key 发放与吊销流程 | **未执行 / 待用户批准** |
| 12 | 合规、隐私与数据治理 | 隐私政策与条款、个人数据范围与最小化、日志/审计留存期、删除权与数据导出、数据处理协议（DPA）、数据驻留区域、未成年人合规评估 | **未执行 / 待用户批准** |
| 13 | 备份与灾备 | RPO/RTO 目标、数据库 PITR、对象存储跨区复制、队列重放策略、定期恢复演练与责任人 | **未执行 / 待用户批准** |
| 14 | 监控、告警与运维值班 | 指标后端（Prometheus 等，需新依赖审批）、日志留存与脱敏、SLO、告警阈值与通知渠道、值班与事件响应流程 | **未执行 / 待用户批准** |
| 15 | 上线、迁移与回滚 | `ais/server.py` 接线评审与 ApprovalGate 四类红线签字、从单机本地版迁移（双写/契约兼容/回滚）步骤、灰度与回滚开关 | **未执行 / 待用户批准** |
| 16 | 安全审计与渗透测试 | 独立渗透测试范围与授权书、跨租户越权/密钥泄漏/沙箱逃逸测试计划、漏洞响应与披露流程 | **未执行 / 待用户批准** |

**依赖顺序（建议，不执行）**：1/2/3 → 4/5 → 6/7/8/10 → 11 → 9 → 14 → 13 → 12 → 16 → 15。

---

## 5. 本棒收口验证与复现

### 5.1 新增测试 `tests/unit/test_phase5_conformance_and_freeze.py`

| 测试函数 | 覆盖 |
|---|---|
| `test_v1_schema_code_enum_conformance` | v1 全部枚举、kind/$defs/allOf 映射、角色权限矩阵、七态状态机转移表、HTTP 值域 |
| `test_v1_1_schema_code_enum_conformance` | v1.1 kind / 流水四类 / 维度 / DLQ 来源与状态 / 取消七态与三结果 / `DlqAuditRecord.action` 运行时一致 / ErrorCode 模式覆盖账本与队列码 |
| `test_v1_2_schema_code_enum_conformance` | v1.2 kind / 12 指标名·类型·单位·标签白名单 / 审计枚举 / 服务码·HTTP·操作·状态·取消结果 / trace 版本与全部模式 |
| `test_http_status_maps_total_and_consistent` | 账本/队列/配额/服务 HTTP 映射键=码集合、OK=200 其余 4xx、全部码匹配 ErrorCode 模式 |
| `test_error_catalog_code_schema_freeze_doc_triple_consistency` | 冻结文档含全部协议码/原因码/AST 提取的模块内部异常码（代码 ↔ Schema ↔ 文档三方一致）；文档必需章节与 Schema SHA-256；无本机绝对路径 |
| `test_schema_fuzz_malformed_inputs_never_crash_and_rejected` | 3 套校验器 × 180 组 = 540 组确定性畸形输入（缺必填、未知字段、深嵌套至 1200 层、超长串至 5000 字符、NaN/Inf、错类型、Unicode/控制字符）；永不抛未捕获异常、非法样本 100% 拒绝、同 seed 可复现；未知 kind 结构化 `UNKNOWN_CONTRACT_KIND` |
| `test_secret_rejection_fuzz_no_echo_in_message_or_stored_records` | 11 类伪造密钥（10 种密钥模式 + 18 个凭据字段名）× 6 轮 × 前后缀/URL/JSON/Unicode 包装 × 扁平/嵌套 dict/嵌套 list/键位置 4 种落点；全部拒收、异常与记录 0 回显哨兵、零落盘；定点覆盖 `ais_` 形态 details 键 |
| `test_cross_tenant_isolation_property_matrix_zero_side_effects` | 3 租户有序对 × 5 角色 × 3 动作 × 2 trace 变体 = 180 次跨租户服务调用全部 `CROSS_TENANT_DENIED`(403)、零扣减/零入队/目标审计零污染；`authorize()` 510 组跨租户全拒；跨租户 trace 续接/租户断言 6 对全拒；全局 `verify_invariants()==()` |
| `test_ledger_hash_chain_tamper_always_detected` | `QuotaLedger` 6 条合法流水（四类齐全）：6 条 × 13 字段 = 78 组穷举字段篡改 + 首/尾/全部删除（含同时删索引）= 12 组 + 5 组相邻交换与整体反转 + 180 组随机字段篡改 + 40 组随机删除，`verify_invariants()` 100% 检出，恢复后仍 `==()` |
| `test_audit_sink_hash_chain_tamper_always_detected` | `AuditSink` 6 条合法审计链：6 × 16 字段 = 96 组穷举字段篡改 + 全位置删除 6 组（尾部截断靠 `_by_id` 索引计数检出）+ 5 组相邻交换与反转 + 180 组随机篡改 + 40 组随机删除，100% 检出，恢复后 `==()` |
| `test_freeze_schema_fingerprints_stdlib_boundary_and_no_server_wiring` | 三份 Schema SHA-256 字节冻结；8 模块 AST import 白名单与禁用 token；`ais/server.py` 零接线；`pyproject.toml` 未增云/DB/可观测依赖；冻结文档与 PROGRESS 第四棒记录无本机绝对路径 |
| `test_cloud_import_does_not_open_sockets` | monkeypatch 三个 socket 入口为爆炸函数后，服务、账本、审计全流程通过 |

### 5.2 验证命令（本地、不推送）

```
python3 -m pytest tests/unit/test_phase5_conformance_and_freeze.py -q
python3 docs/schema/validate.py
python3 scripts/license_scan.py --quiet
python3 scripts/audit_m3_v4_prompts.py --verify-lock
git diff 72a9a53..HEAD --stat -- ais/server.py ais/llm/prompts.py ais/checks/assertions.py \
  docs/schema/prompt_lock.m3_v2.json docs/schema/prompt_lock.m3_v3.json docs/schema/prompt_lock.m3_v4.json \
  .github/workflows/ci.yml docs/schema/cloud_contract.v1.schema.json \
  docs/schema/cloud_contract.v1_1.schema.json docs/schema/cloud_contract.v1_2.schema.json pyproject.toml
```

**验证结果（原始真实计数）**：

- 新增测试 `tests/unit/test_phase5_conformance_and_freeze.py`：**12 passed, 0 failed**（0.74–0.9 s）。
- 全量 pytest（venv Python 3.12.16，拆 8 批互不重叠）：**1423 passed, 5 skipped, 0 failed**（收集 **1428** 项 = 基线 1416 + 新增 12；各批 195 + 176 + 175 + 178 + 176 +（171 passed, 5 skipped）+ 175 + 177；5 skipped 均为既有 `test_windows_sandbox.py` 的 Windows runner-only 项）。
- `docs/schema/validate.py`：rc=0，自测「全部通过」。
- `scripts/license_scan.py --quiet`：rc=0。
- `scripts/audit_m3_v4_prompts.py --verify-lock`：rc=0，`ok=true`、`mismatches=[]`。
- `git diff 72a9a53..HEAD`：6 个红线文件、`ais/server.py`、v1 / v1.1 / v1.2 Schema、`pyproject.toml` 均 **0 字节**。

---

## 6. 诚实局限（不做过度承诺）

- 本包仍是**内存参考契约实现**：没有真实数据库、队列、对象存储、TLS、KMS、OIDC、外部 LLM/VLM 接入，也没有 `ais/server.py` 接线；上云前 §4 的 16 项一项都未执行。
- `AuditSink` / `QuotaLedger` 的哈希链在**内存内**自证一致；若攻击者能同时改写条目列表、索引与汇总状态并重算全部哈希，纯内存哈希链无法发现一致性重写。真正上云后需把链头/序号锚定到外部只追加存储（WORM / 外部审计）才能防尾部截断与全量重写。
- v1 / v1.1 的 `Timestamp` 仅长度校验、v1.2 才严格正则；为保持旧 Schema 字节冻结，本棒未回改旧版（详见 §1.5）。
- 所有 fuzz 测试是**确定性 seed 的伪随机覆盖**，不是覆盖率证明；真实漏洞仍需独立安全审计（§4 第 16 项，待用户批准）。
