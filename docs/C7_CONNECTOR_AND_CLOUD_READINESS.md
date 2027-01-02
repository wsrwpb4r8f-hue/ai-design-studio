# C7：本地连接器 + 云端任务真链路收官与上云就绪清单（Connector & Cloud Readiness）

> **分支**：`feat/c7-connector-and-cloud-pipeline`（基线已更新为 `origin/main @ 736a26e900a3e7dc05efa231515a4b863ab61721`（原基线 `6412999`），经神里绫华 `#614` 正式批准 rebase 后非 force 快进合入 `main`）
> **性质**：纯 stdlib（+ 仓内既有 FastAPI / build123d 测试期使用）、**仅内存 + `127.0.0.1` 回环**；零真实云服务、零域名、零付款、零真实密钥、零个人路径；**不改** `ais/server.py`、11 个受保护文件与三份冻结 Schema（`cloud_contract.v1 / v1_1 / v1_2.schema.json`）。
> **口径**：只写已实测的事实；没做的事一律标「未执行 / 待用户批准」，**不画饼**。

---

## 0. 一页结论（今天真跑通 vs 还没做）

| 层面 | 今天状态 | 证据 |
|---|---|---|
| **本地连接器 ↔ 云端调度器协议闭环** | ✅ **已真跑通（内存 + 127.0.0.1 回环）** | `ais/cloud/connector_runtime.py`：`CloudJobDispatcher` + `LocalConnectorRuntime`；单测 `tests/unit/test_c7_connector_cloud_runtime.py` |
| **真回环 HTTP（`127.0.0.1` 随机端口）** | ✅ **已真跑通** | 轻量 stdlib `LoopbackConnectorServer`（`127.0.0.1:0`）+ `LoopbackHttpTransport`；另有 FastAPI `TestClient` 路由工厂 `ais/api_connector.py`（不挂 `ais/server.py`） |
| **请求签名 / 防重放 / 时间戳 / 租户隔离 / 令牌轮换吊销** | ✅ **已真跑通并全部拦截** | HMAC-SHA256 + nonce 一次性消费 + ±300 s 漂移窗口 + 连接器租户绑定 + `key-N` 宽限期轮换 / 吊销 |
| **任务全链路（预占 → 领单 → 执行 → 心跳进度 → 结果 SHA-256 → 结算）** | ✅ **已真跑通** | 复用 Phase 5 `CloudServiceContract` / `QuotaLedger` / `QueueContract` / `AuditSink`；账本不变量 `verify_invariants() == ()`、审计哈希链 `verify() == ()` |
| **故障与取消（心跳续租、租约超时回收重排、退避、DLQ 自动释放、取消传播、冲正）** | ✅ **已真跑通** | 租约过期 `reap_expired_leases()` → `RETRY_SCHEDULED` / `DEAD_LETTERED`；running 任务取消 → 连接器心跳收到 `cancel_requested` → `cancel-confirm` → 释放预占 |
| **真实建模执行（本机小件）** | ✅ **已真跑通（`build123d` 长方体 + STEP）** | 执行来源 `execution_source="build123d_deterministic_part"`；另注入任务标 `injected_task`，绝不冒充 CAD 真机 |
| **真实云服务器 / 域名 / TLS / 数据库 / 对象存储 / 队列** | ❌ **未执行**（需买服务器、绑域名、给账号；见 §2） | 本模块全是进程内内存状态，进程退出即清空 |
| **真实 SolidWorks / AutoCAD COM 桥接** | ❌ **未执行**（需在已装 CAD 的 Windows 真机；见 §2） | `LocalConnectorRuntime.status()` 恒 `real_cloud_connected=false`、`real_cad_connected=false` |
| **真实生产 KMS / OIDC 账号 / 计费支付 / 安全渗透测试** | ❌ **未执行**（见 §2，对应 `PHASE5_CONTRACT_FREEZE` §4 的 16 项前置） | 零真实密钥、零付款；计划档位仍是 `DRAFT_PLANS` 草案 |

> **诚实边界（写在最前）**：本次 C7 是「可本地真实端到端跑通的**闭环原型**」——协议、签名、队列、配额、审计、故障回收全部是真的在跑；**但它不是生产云，也没有连上真实云或真实 CAD**。`LocalConnectorRuntime` 默认 `enabled=false`，禁用时零请求；即使启用，状态里 `real_cloud_connected` 与 `real_cad_connected` 也永远是 `false`。

---

## 1. 今天已真跑通验证的闭环（C7 交付）

### 1.1 协议与代码位置

| 文件 | 作用 |
|---|---|
| `ais/cloud/connector_runtime.py` | 纯 stdlib：`ConnectorRegistry`（租户绑定 / 能力 / 令牌轮换与吊销）、`NonceStore`、HMAC-SHA256 签名与校验、`CloudJobDispatcher`（云端调度器）、`LocalConnectorRuntime`（连接器端，默认禁用）、`ExecutionContext`、`InjectedTaskExecutor` / `deterministic_echo_task`；回环 HTTP 在 `ais/connector_loopback.py`（仅 `127.0.0.1`），`Build123dBoxExecutor` 在 `ais/connector_executors.py` |
| `ais/connector_loopback.py` | 纯 stdlib 回环服务端 `LoopbackConnectorServer`（`127.0.0.1:0`）与 `LoopbackHttpTransport`（强制 `127.0.0.1`）；拆在 `ais/cloud` 外以保持 Phase 5 冻结的 `ais/cloud` 零 http/socket/urllib 导入边界 |
| `ais/connector_executors.py` | 真实 `build123d` 确定性小件执行器 `Build123dBoxExecutor`（延迟导入仓内既有 build123d + STEP 导出，执行来源 `build123d_deterministic_part`；拆在 `ais/cloud` 外保持 Phase 5「纯 stdlib、不导入建模引擎」边界） |
| `ais/api_connector.py` | 独立 FastAPI router 工厂 `build_connector_router()` + 演示 app `create_connector_app()`（`MOUNTED_IN_SERVER=False`，**未改 `ais/server.py`**；属连接器 / 云端任务核心 + 路由层完工，**不算 UI 已可用**） |
| `tests/unit/test_c7_connector_cloud_runtime.py` | 全场景单测：正常闭环 / 安全拦截 / 租约回收 / DLQ / 取消传播 / 幂等 / 结算 / 冲正 / API 全路由 / 零外呼 / 受保护文件 0 字节 |
| `docs/C7_CONNECTOR_AND_CLOUD_READINESS.md` | 本文档 |

### 1.2 请求签名（HMAC-SHA256）与校验顺序

签名头（全部必填，缺失 401 `AUTH_HEADERS_MISSING`）：

`X-AIS-Connector-Id`、`X-AIS-Tenant-Id`、`X-AIS-Key-Id`、`X-AIS-Timestamp`、`X-AIS-Nonce`、`X-AIS-Signature`

规范化签名串（换行注入即拒）：

```
METHOD\nPATH\nCONNECTOR_ID\nTENANT_ID\nKEY_ID\nTIMESTAMP\nNONCE\nSHA256(body)
```

校验顺序：头齐全 → 凭据解析（未知连接器 / 吊销 / 未知 key / 吊销 key / 轮换过期）→ 请求头租户与连接器绑定租户一致（否则 403）→ 时间戳漂移 ≤ ±300 s（越界 401）→ HMAC-SHA256 恒时比较（不符 401）→ nonce 一次性消费（重放 409；只在签名通过后消费，未认证请求无法污染 nonce 表）。

### 1.3 实测表（与单测一一对应）

| 场景 | 结果 / 状态码 | 关键断言 |
|---|---|---|
| 合法签名提交任务 → 连接器轮询领单 → 执行（`injected_task`）→ 进度/心跳 → 回传结果与 SHA-256 → 云端验签结算 | `200 OK` 全链路 | 预占 1.0 → 实际 0.5（多退少补）；账本分录 `reserve → settle`；审计链 `verify() == ()` |
| 连接器默认状态 | `enabled=false`，`403 CONNECTOR_DISABLED` | `real_cloud_connected=false`、`real_cad_connected=false`、`loopback_only=true`；禁用时**零传输调用** |
| 真实 `build123d` 小件（20×10×5 mm 长方体 + STEP） | `200 JOB_COMPLETED` | `is_valid=true`、体积 1000 mm³、包围盒 20/10/5 mm、STEP 字节与 SHA-256；`execution_source=build123d_deterministic_part` |
| 真 TCP 回环 `127.0.0.1` 随机端口 | `200 JOB_COMPLETED` | 记录到的 socket 连接目标全部是 `127.0.0.1:<随机端口>`；`LoopbackHttpTransport(host≠127.0.0.1)` 403 |
| 篡改签名 / 篡改 body / 篡改租户头 | `401 SIGNATURE_INVALID`（租户头 401/403） | 任务仍 `queued`，零租约；审计写 deny |
| 缺签名头 / 非法时间戳 / 非法 nonce / 未知连接器 / 未知 key | `401` | 分别 `AUTH_HEADERS_MISSING` / `INVALID_TIMESTAMP` / `INVALID_NONCE` / `UNKNOWN_CONNECTOR` / `UNKNOWN_KEY` |
| 重放 nonce（相同签名重发） | `409 NONCE_REPLAYED` | nonce 窗口 600 s；未认证请求不占用 nonce；按连接器隔离 |
| 过期 / 未来时间戳 | `401 TIMESTAMP_OUT_OF_WINDOW` | 边界：±300 s 接受、±301 s 拒绝 |
| 跨租户领单（头租户不符 / body 指定他租户 / 指定他租户 job_id） | `403 CROSS_TENANT_DENIED` | 目标租户任务仍 `queued`、零扣减；目标租户自己的连接器可正常领单 |
| 跨租户心跳 / 完成 / 失败 / 取消确认 | `403 CROSS_TENANT_DENIED` | 原租户任务不受影响 |
| 吊销令牌 / 吊销连接器 | `401 TOKEN_REVOKED` / `401 CONNECTOR_REVOKED` | 轮换宽限期内旧 key 200，宽限期满 `401 TOKEN_EXPIRED`；连接器带外交接新 key 后继续跑通 |
| 心跳续租 | `200 HEARTBEAT_OK`，回传 `cancel_requested` | 续租后跨过原 TTL 不被回收；进度 0–100 越界 `422 INVALID_REQUEST` |
| 租约超时未心跳 | 心跳 `409 LEASE_EXPIRED`；回收 `RETRY_SCHEDULED` | 退避未到期领不到；到期后第二个连接器领单成功并结算 |
| 租约超时且尝试耗尽 | 回收 `DEAD_LETTERED` | DLQ 条目 `MAX_ATTEMPTS_EXCEEDED`；预占全额释放（used=0） |
| 可重试失败 | `RETRY_SCHEDULED`（退避 2.0 s） | 预占保留；重试耗尽 → `DEAD_LETTERED` 并释放 |
| 不可重试失败 `POISON_MESSAGE` | 立即 `DEAD_LETTERED` | 预占立即释放；`source_reason=NON_RETRYABLE_ERROR` |
| 取消 queued 任务 | `200 cancel_outcome=canceled` | 立即释放预占（used=0） |
| 取消 running 任务 | `cancel_requested` → 连接器心跳收到中止信号 → `confirm-cancel` | 连接器 `outcome=canceled`；预占释放；取消迁移历史记 `canceled`；`viewer` 取消被 403 `PERMISSION_DENIED` |
| 幂等提交 | 同键同参 `200 replayed=true` 同 job_id | 只预占一次；同键异参 `409 IDEMPOTENCY_CONFLICT` |
| 幂等完成回执 | 同结果摘要 `200 replayed=true` | 不同摘要 `409 IDEMPOTENCY_CONFLICT`；账本不重复结算 |
| 结果 SHA-256 不一致 | `422 RESULT_HASH_MISMATCH` | 任务保持 `running`、账本零变化；修正后 `200` 结算成功 |
| 缺 `execution_source` | `422 MISSING_EXECUTION_SOURCE` | 不结算 |
| 完成实耗超预占 | `4xx`（`LEDGER_REJECTED` 口径） | 任务保持 `running`、预占不变；改回合法实际值后 `200` 成功 |
| 配额超限提交 | `429 QUOTA_EXCEEDED` | 零入队、零新增预占 |
| 冲正 | owner `200`，editor `403 PERMISSION_DENIED` | 余额回到 0；二次冲正 `409 ALREADY_REVERSED` |
| 能力路由 | 仅 `echo` 能力的连接器不会领到 `build123d_box` 任务 | 同租户另一连接器心跳/完成别人租约 → `409 LEASE_OWNER_MISMATCH` |
| API 路由全表 | 17 条路由（status / audit/verify / connectors / rotate / revoke / jobs / claim / heartbeat / progress / complete / fail / cancel-confirm / cancel / reverse / reap / job 查询） | `TestClient` 全部 200/401/403/404/409/422 实测 |

### 1.3.1 本棒验证结果（实测）

- 新增单测 `tests/unit/test_c7_connector_cloud_runtime.py`：**44 passed**（约 4 s；1 条既有 Starlette deprecation warning）。
- `--collect-only` 精确总数：**1,998**（基线 `736a26e` 的 1,954 + C7 44）。
- 全量 pytest（aisvenv Python 3.12.16，拆 10 批互不重叠、覆盖全部 81 个测试文件，程序化校验零遗漏零重复）：**1,993 passed, 5 skipped, 0 failed**；各批 passed/skipped：200 / 200 / 195+5 / 199 / 200 / 200 / 199 / 199 / 201 / 200；5 skipped 均为既有 `test_windows_sandbox.py` Windows runner-only。
- `docs/schema/validate.py` 全部通过 rc=0；`scripts/license_scan.py --quiet` rc=0；`scripts/audit_m3_v4_prompts.py --verify-lock` ok=true。
- 受保护边界：11 个受保护文件（含三份冻结 Schema）相对 `736a26e` 严格 **0 字节**；`ais/server.py` C7 自身相对 `736a26e` **0 字节**（相对原基线 `6412999` 仅 C5 已在 `main` 的 +3 行挂载；C7 守卫测试按 `#606`/`#608`/`#609` 同口径同步为「11 受保护仍 0 字节、`server.py` 单列 `deleted == 0 and added <= 3`」）。
- **既有 Phase 5 守护测试的最小同步**（4 份）：`test_phase5_cloud_blueprint.py` / `test_phase5_ledger_and_queue.py` / `test_phase5_e2e_and_observability.py` / `test_phase5_conformance_and_freeze.py` 只把 `connector_runtime.py` 加入 `ais/cloud` 允许模块集合、把纯 stdlib `hmac` 加入导入白名单；禁用导入 token 扫描、Schema 指纹冻结、零 server 接线断言全部保持原样。回环 HTTP 与 `build123d` 执行器分别拆到 `ais/connector_loopback.py` / `ais/connector_executors.py`，就是为了让 `ais/cloud` 包继续不导入 http/socket/urllib/建模引擎。

### 1.4 账本与审计不变量

- `CloudJobDispatcher.verify()`：既有 `CloudServiceContract.verify_invariants()`（各租户账本哈希链、余额非负、预占 / 结算 / 释放配对、队列 / 预占一致性）+ 审计哈希链（`AuditSink.verify_invariants()`，等价 `verify_audit_chain()`）。
- 正常闭环、租约回收、DLQ、取消、冲正、幂等重放全流程断言 `verify() == ()`。
- 审计中**不写密钥明文**（单测断言序列化后的全部审计事件不含测试密钥或其 hex）；轮换 API 返回的临时 `secret_hex` 只在 `127.0.0.1` 回环演示响应中标注 `ephemeral_loopback_only=true`。

### 1.5 已知限制（照实写）

1. **纯内存**：所有租户 / 队列 / 账本 / 审计 / nonce / 凭据都在进程内，进程退出即清空；没有数据库、Redis、对象存储、TLS、反向代理。
2. **只回环**：`LoopbackHttpTransport` / `LoopbackConnectorServer` 强制 `127.0.0.1`；没有公网云、没有多机、没有跨网络重试。
3. **单一调度进程**：没有多副本调度器选主 / 分布式锁；`heartbeat` 续租因冻结的 `QueueContract` 无公开续租方法，只在 `queue._lock` 下用 `dataclasses.replace` 更新 `lease_expires_at`（不改变既有契约语义）。
4. **哈希链是内存内自证**：能整体改写内存结构并重算全部哈希的攻击者无法被纯内存链发现；生产需锚定外部只追加存储（WORM / 外部审计）。
5. **执行器范围**：`injected_task` 是确定性注入任务；`build123d_deterministic_part` 是本机 Python 进程内 build123d 小件；**都不是** SolidWorks / AutoCAD 真机 COM，也不代表云端 GPU 渲染。
6. **凭据是临时随机值**：非生产 KMS；`rotate-token` 的回环响应返回临时 `secret_hex` 仅为演示，生产必须走带外安全通道。
7. **审计链写满 `AuditSink` 正常路径**：连接器签名拒绝 / 跨租户 / 领单 / 心跳 / 完成 / 失败 / 回收 / 轮换 / 吊销均写审计；未接入外部 SIEM / 告警。

---

## 2. 必须等装机 / 买服务器 / 绑账号 / 给 Key 的事（精确步骤，不画饼）

以下全部对应 `docs/PHASE5_CONTRACT_FREEZE.md` §4「未来真上云前置条件清单（16 项）」，当前状态均为 **未执行 / 待用户批准**。按建议依赖顺序列出可执行步骤：

| # | 事项 | 当前状态 | 精确步骤（需用户批准 / 提供） |
|---|---|---|---|
| 1 | 云主机 / 运行环境 | 未执行 | 用户选云厂商与区域 → 购买 1 台 Linux 主机（建议 ≥2 vCPU / 4 GB）→ 配置 SSH 密钥登录、非 root 运维账号 |
| 2 | 域名 + DNS + TLS | 未执行 | 用户购买或提供域名 → 解析 A 记录 → 用 Let's Encrypt / 云证书签 TLS → Nginx/Caddy 反代只开 443（80 仅跳转） |
| 3 | 数据库（PostgreSQL） | 未执行 | 装 PostgreSQL（或托管实例）→ 建库与最小权限账号 → 把内存租户 / 队列 / 账本 / 审计表迁移为持久化表（含只追加审计表） |
| 4 | 对象存储 | 未执行 | 选 S3 兼容或云对象存储 → 建私有桶 → 按 `tenants/{tenant_id}/projects/{project_id}/` 前缀存 STEP/STL/GLB/结果（复用 `object_prefix()` 规则） |
| 5 | 消息队列 / 缓存 | 未执行 | 装 Redis 或云 MQ → 队列 / 租约 / nonce / 幂等键落共享存储 → 多 worker 竞争租约需原子操作 |
| 6 | KMS / 密钥管理 | 未执行 | 用户给云 KMS 权限 → 连接器 HMAC 密钥改存 KMS 并在内存中短时解密 → 禁止进库 / 进日志 / 进响应 |
| 7 | 账号 / OIDC 登录 | 未执行 | 选 OIDC 提供方（或自建）→ 配置回调域名与客户端 → 绑定 `Principal` / `Role` / 租户注册流程 |
| 8 | 计费 / 支付 | 未执行 | 用户拍板定价与支付渠道 → 接支付 SDK → 用量从 `QuotaLedger` 聚合出账；当前 `DRAFT_PLANS` 只是草案数字，**不是报价** |
| 9 | 配额 / 限流上生产 | 未执行 | 把 `QuotaLedger` 迁到数据库事务 → 预占 → 结算 / 释放 / 冲正按租户加锁 → 接告警（80% 软告警 / 100% 硬拒） |
| 10 | 可观测 / 告警 | 未执行 | 接指标后端（Prometheus / 云监控）→ 12 个 `ais_cloud_*` 指标落地 → 日志脱敏 → 告警规则（DLQ、租约回收、401/409 激增） |
| 11 | 审计外部锚定 | 未执行 | 审计表只追加（WORM / 对象锁）→ 定时把链头写外部不可改写存储 → 定期校验 `verify()` |
| 12 | 真 CAD 桥接（SolidWorks / AutoCAD） | 未执行 | 用户 Windows 真机（已装 SolidWorks/AutoCAD）→ 装 pywin32 → 在真实 Windows 上验证 `ais/bridge/*` COM 骨架 → 连接器把任务分派到本机 bridge agent（需用户批准装机/驱动 CAD） |
| 13 | Windows 成品包装机 | 未执行 | 用户选「装机」时才做；此前 v3 成品包用户选「先自己留着，暂不装」 |
| 14 | 真实 VLM 生产 Key 管理 | 未执行 | 现有 `live` VLM 走请求头带 Key；上云后改走 KMS / 环境变量，绝不入库、不入审计 |
| 15 | 备份 / 灾备 | 未执行 | 数据库定时备份 + 对象存储版本化 + 恢复演练记录 |
| 16 | 安全审计与渗透测试 | 未执行 | 独立渗透测试范围与授权书 → 跨租户越权 / 密钥泄漏 / 沙箱逃逸 / 重放与时间漂移测试 → 漏洞响应流程 |

**一句话**：在用户明确批准 #1–#4 并给出服务器 / 域名 / 数据库账号之前，C7 只在本地 `127.0.0.1` 回环与内存中运行，**不会自动连接任何外部地址**。

---

## 3. C1 → C7 总收官清单

| 棒 | 主题 | 分支 | 基线 | commit | 状态 | 核心交付 / 证据 |
|---|---|---|---|---|---|---|
| **C1** | 多模态输入补齐（PDF 工程图 / 多视图 / 手绘草图 / 语音只读契约） | `feat/c1-multimodal-input` | `3e54299` | `78ec220` | ✅ 已合入 `main` | `ais/intake/*`、`ais/api_multimodal.py`、`docs/C1_VOICE_INPUT_EVAL.md`、`tests/unit/test_c1_multimodal_intake.py` 55 项 |
| **C2** | 文件格式补齐（OBJ / 3MF / IGES / DXF 真导出 + DWG 诚实不可用） | `feat/c2-export-formats` | `3e54299` | `c768c66` | ✅ 已合入 `main` | `ais/export/*`、`ais/api_export_formats.py`、`tests/unit/test_c2_export_formats.py` 25 项 |
| **C3** | 专业四栏工作台 + ZH/EN 切换 + 浏览器语音按钮 + C1 入口 | `feat/c3-pro-ui-i18n` | `78ec220` | `d0aaee4` + `beacaef` | ✅ 已合入 `main` | `ais/web/i18n.js`、`scripts/verify_c3_pro_ui_e2e.py`、`tests/unit/test_c3_pro_ui_i18n.py` |
| **C4** | 图片转 3D 网格 + 网格转 CAD 调研与可行性实测 | `feat/c4-img2mesh-feasibility` | `beacaef` | `74086ca` + `6412999` | ✅ 已合入 `main` | `ais/reverse/mesh_to_cad.py`、`ais/api_reverse.py`、`docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md`、`tests/unit/test_c4_mesh_to_cad.py` 30 项 |
| **C5** | 多引擎（OpenSCAD / CadQuery 真实链路 + 诚实边界）+ Blender 真执行链路 | `feat/c5-multi-engine-blender-exec` | `6412999` | `7c87927` | ✅ 已合入 `main` | `ais/engines/*`、`ais/render/executor.py`、`tests/unit/test_c5_multi_engine_and_blender_exec.py`（含 `ais/server.py` +3 行挂载 `/api/v2/engines/*`） |
| **C6** | 项目 / 版本工作台（分支 / 对比 / 安全回退 + 持久化存储） | `feat/c6-project-version-workbench` | `736a26e`（rebase 前 `74086ca`） | `736a26e` | ✅ 已合入 `main` | `ais/projects/workbench.py`、`ais/api_projects.py`、`tests/unit/test_c6_project_version_workbench.py` |
| **C7** | **本地连接器 + 云端任务真链路收官棒**（本棒） | `feat/c7-connector-and-cloud-pipeline` | `736a26e`（rebase 前 `6412999`） | 见本分支 HEAD | ✅ 已合入 `main`（经 `#614` 批准 rebase 后非 force 快进） | `ais/cloud/connector_runtime.py`、`ais/api_connector.py`、`tests/unit/test_c7_connector_cloud_runtime.py`、本文档 |

**收官口径**：
- C1–C6 已在 `origin/main @ 736a26e` 上；C7 经神里绫华 `#614` 正式批准 rebase 到 `736a26e` 后非 force 快进合入 `main`，C1 → C7 全部上主线。
- C7 **未改** `ais/server.py`（`MOUNTED_IN_SERVER=False`，仅属连接器 / 云端任务核心 + 路由层完工，**不算 UI 已可用**）；C5 已在 `ais/server.py` 只新增 3 行挂载 `/api/v2/engines/*`，C6 / C7 未触碰 `ais/server.py`；后续若统一挂载 `build_connector_router()`，需要单独一棒做全端 E2E 与 `ais/server.py` 增量评审。
- C7 未触碰 11 个受保护文件（含三份冻结 Schema），零新依赖（`pyproject.toml` 0 字节改动）。

---

## 4. 复现命令（仓内相对路径）

```bash
# 1) C7 新增单测
python -m pytest tests/unit/test_c7_connector_cloud_runtime.py -q

# 2) 校验器（全部在仓根运行）
python docs/schema/validate.py
python scripts/license_scan.py --quiet
python scripts/audit_m3_v4_prompts.py --verify-lock

# 3) 全量收集 + 全量 pytest（按仓库惯例拆批防超时，程序化校验无遗漏无重复）
python -m pytest --collect-only -q
```

---

## 5. 留给审阅 / 下一步

1. 后续「挂载棒」再决定是否把 `build_connector_router()` 以最小增量挂进 `ais/server.py` 并做全端 E2E（本轮按 brief 不改，`MOUNTED_IN_SERVER=False`，不算 UI 已可用）。
2. 盯 `main` 上 CI 3/3（ubuntu-latest / FreeCAD A3 / Windows）。
3. 真上云前仍需用户逐项批准 §2 的前置 16 项（买服务器 / 域名 / 数据库 / KMS / OIDC / 支付 / 渗透测试）；用户未批准前不执行任何外部连接或付费。
