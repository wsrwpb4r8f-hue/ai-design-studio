# Phase 1 → 5 主线收官总览（CLOSEOUT）

> **编写日期**：2027-01-01（Asia/Shanghai）
> **基线**：`main @ 66af9b7`（= `feat/phase5-cloud-freeze`，Phase 5 第四棒；2027-01-01 21:41 CST 快进合入 `origin/main`）
> **性质**：纯文档收口 —— 不改任何代码、不改 `ais/server.py`、不改 6 个红线文件、不改三份 `cloud_contract` Schema、不改 `pyproject.toml`。
> **口径**：只写仓库与 CI 里实际发生过的事实；每个 SHA 都经 `git log` 核对；测试数分「本地实测」与「GitHub Actions 实测（`ubuntu-latest` job）」两种口径，不混算（两者 `skipped` 不同，原因见 §1.3）。
> **归档说明**：本表按 Pachat `#494` 的主线口径把各棒归入 Phase 1 → 5；仓库早期提交信息里出现的「Phase 2 / Phase 2.5」等是当时 `docs/ROADMAP.md` 的里程碑编号，与本表阶段不是一对一，表内一律以真实 commit 主题为准。

---

## 0. 一页结论

- **主线五阶段（Phase 1 → 5）已全部交付并合入 `origin/main`**，当前 `origin/main = 66af9b7`（本地 `main` 分支指针停在 `9be14a0`，见 §1.3 备注）。
- **本地全量验证**：`1423 passed, 5 skipped, 0 failed`（收集 1428 项；5 skipped 均为 `test_windows_sandbox.py` 的 Windows runner-only 项）。
- **GitHub Actions CI**：每次向 `main` 推送都跑 3 个 job —— ① `pytest + PartSpec schema + license scan (ubuntu-latest)`、② `FreeCAD A3 reconciliation (pinned 26.3 AppImage, offscreen)`、③ `Windows AppContainer + Job Object spike / 真 Windows 建模 (windows-latest)`；Phase 1 到 Phase 5 第四棒共 **14 次主干 CI run 全部 3/3 success**（原始计数见 §1.2）。最新 `66af9b7` 的 CI run `53146501852`：**1393 passed, 35 skipped**（+12 = 第四棒新增单测），FreeCAD 10 passed，Windows 27 passed / 1 skipped、`WIN_PUBLIC_10_RAW_COUNT` 10/10、22 passed、改参 4 passed；本地全量 1423 passed / 5 skipped。
- **尚未真上云**：没有域名、线上服务器、Postgres/Redis/对象存储、多用户登录和真实计费。Phase 5 交付的是**纯 stdlib 内存参考契约库** `ais/cloud/`（8 模块）+ 三份字节冻结 Schema + 蓝图与冻结清单 + 279 项 Phase 5 单测（195 + 35 + 37 + 12）。

---

## 1. Phase 1 → 5 各棒交付总表

### 1.1 分棒总表

| 阶段 | 棒 · 主题 | 分支 | Commit | 核心交付 | 已验证测试（新增单测 / 本地全量；主干 CI 见 §1.2） |
|---|---|---|---|---|---|
| **Phase 1** | MVP 底座（核心建模 + 公开 10 件 + 改参 + 安全与合规） | `feat/phase1-m5-prep-10parts`（早期本地分支，已压成单一根提交并入 `main`） | `611175a` | 105 文件 / +19941 行：`PartSpec v1.0` Draft 2020-12 Schema + 语义校验 S1–S12、`build123d 0.15.0 + nanocct 8.0.2.2` 适配层、C1–C5 硬门禁（C2 包围盒各轴 ≤0.01 mm、C3 关键尺寸 ≤0.01 mm、C4 孔数/孔径/孔心 ≤0.01 mm、C5 声明壁厚精确测量 ≤0.01 mm 进硬门禁，C5-approx 近似壁厚只报 warning）、Linux 沙箱（`subprocess + rlimit + -I + sys.addaudithook`，清空环境）、`ApprovalGate` 四类红线、双大脑 `LLMClient`、单 Agent 状态机（`MAX_REPAIR=3`、`MAX_LLM_CALLS=8`、`repair_log.json`）、FastAPI + three.js 离线预览 + 动态 PartSpec 参数面板、CLI（`ais doctor/serve/param/export`）、公开 10 件 `tests/parts/P01–P10` + 20 组改参、`eval/run_benchmark.py`、`scripts/license_scan.py` / `freecad_a3_check.py` / `spike_windows_appcontainer.py`、`docker/Dockerfile.sandbox`、Apache-2.0 + `THIRD_PARTY_NOTICES.md` | commit 信息记 **222 tests**；后续主干 CI 首次全绿见 §1.2 `0134ff0` 行 |
| **Phase 1** | 公开 10 件真实 LLM 基准迭代（m3-v2 → m3-v3）+ 可靠性修复 | `main`（直推） | `eccbe71`、`296e10e`、`6cd4701`、`a1eef87`、`8d6fbcb`、`bcd4b4b`、`a0f1daf`、`c5b131c`、`8dc7e42`、`06b8a3b` | 真实 LLM 基准（MegaSeek `deepseek-v4.1-flash`，每轮唯一 1 轮）从 `m3-v1` 0/10 走到 `m3-v3` 一次 9/10、修复后 10/10、改参 20/20；HTTP 重试层、`SPEC_INVALID` 有界修复、轴感知校验、build123d 静态 lint、S1–S3 合成套件、Gemini 503/429 fallback、three.js 0.188.0 离线 vendored、prompt SHA-256 锁（`docs/schema/prompt_lock.m3_v2.json` / `m3_v3.json`） | 本地全量 553 → 939；CI `52972162040` @ `0134ff0`：922 passed / 5 skipped |
| **Phase 1** | m3-v4：`explicit_xy` 全局 z 硬口径 + Z 包络对齐 | `feat/m3-v4-explicit-xy-origin` | `b1c1ed6`、`749394c`（+ `64debbe` 文档） | `ais/spec/semantic.py` 新增 `box_z_envelope()`（多 box 无 `total_*` 时按 `MULTI_BOX_Z_STACKED` 求和，与 `assertions.py` 对齐）；`PROMPT_VERSION="m3-v4"`、`PART_SPEC_RULES` / `GENERATE_SCRIPT_PROMPT` 写明 explicit_xy 第二分量一律全局 z；新锁 `docs/schema/prompt_lock.m3_v4.json`（SHA-256 `94518a28…3d067`，v2/v3 旧锁零改动）；`scripts/audit_m3_v4_prompts.py` | 本地 **939 passed**；CI `52981228722` @ `64debbe`：934 passed / 5 skipped；FreeCAD 10/10；Windows ok=true |
| **Phase 1** | CI 三 job 与 Windows AppContainer spike 脚本 | `main`（`ci.yml` 由宝宝在 GitHub 网页创建，代码里未再改） | `0d5e474` → `f51f585`（8 个 CI/脚本提交） | `.github/workflows/ci.yml` 三 job：ubuntu pytest + schema + license_scan、FreeCAD 26.3 锁版 AppImage A3 对账、windows-latest AppContainer + Job Object spike（DNS / localhost v4/v6 / 起子进程 / 20 s 外层墙钟负例） | 所有主干 CI 3/3（§1.2）；windows spike 负例全按预期拦下（`f51f585` 收口） |
| **Phase 2** | 图纸夹具 + L1/L2/L3 评分器 + 图纸→PartSpec + 离线 Web UI v2 + 4 张 `ready=false` 互动澄清→真 3D | `feat/phase1-m5-prep-10parts` | `836debe`、`80d4f4b`、`edfa512`、`0134ff0` | 公开 10 张工程图夹具 + 67 条真值；L1（识图）/ L2（PartSpec v2 门禁 + `safe_gate`）/ L3（端到端真建模）分开计分；`ais/pipeline/drawing_intake.py` + `drawing_to_spec.py` 通用映射；离线 Web UI v2 诚实链路演示页；`ais/pipeline/clarification_session.py`：18 条 `open_questions` → 18 个控件，逐条对应、绝不预填默认，全部答完才建模，来源标 `user_clarification` | 新增 `test_clarification_loop.py` 35 项；本地 **927 passed**；Playwright 25/25；CI `52972162040`：922 passed / 5 skipped |
| **Phase 2** | 图纸 intake + API + VLM prompt v2-v3/v2-v4 + 单轮合并修复 + 语义门禁 | `feat/vlm-drawing-pipeline-wiring`（`2a1e177` → `6476673`）→ `main`（`b91dbfb`、`8f1a2a5`） | `2a1e177`、`98e8ac7`、`6476673`、`b91dbfb`、`8f1a2a5` | 零 LLM 图纸摄入适配器（`POST /api/v2/sessions` / `/{id}/clarify` / `downgrade`，`POST /api/v2/drawing` 端点 + replay 测试）；`vlm-part-spec-v2-v3` prompt + Gemini `responseSchema`；S15 confirmation 与 `safe_gate` 拆分；1 轮错误反馈修复；`vlm-part-spec-v2-v4` R-V5 + `check_vlm_semantics` 语义门禁 + 单预算合并修复 | `test_drawing_intake_pipeline.py` 17 项等；CI `52989580432` @ `2a1e177`：935 passed / 30 skipped |
| **Phase 2** | Live VLM 通道 + 默认 Gemini 工厂 + fail-closed 503/403 | `main`（直推） | `d7c00d4`、`b0ae959` | 可注入 `LiveVLMAdapter`（审计、脱敏、fail-closed）并接入 `drawing_intake`；`create_app()` 默认 `enable_live_vlm=True`（请求默认模式仍是 `replay`，零外呼）；**无视觉 Key → 503 `LIVE_VLM_NOT_CONFIGURED`**；**`AIS_ENABLE_LIVE_VLM=0/false/off` → 403 `LIVE_VLM_NOT_AUTHORIZED`**（硬 kill switch）；`GeminiVLMProvider` 默认工厂，Key 只走 `x-goog-api-key` 头、不进日志/审计/返回值/仓库；`vlm-part-spec-v2-v4` 10 图回归（仓外夹具记录）：首轮直通 5/10、1 轮合并修复后 5/10、blocking 0/10 | 新增 `test_vlm_live_adapter.py` 10 项 + `test_live_vlm_enabled.py` 7 项；本地 **1046 passed, 0 skipped**；CI `53081399709`（含下一条 `2f2a1ac`）：1039 passed / 35 skipped |
| **Phase 2** | Module E 工程设计顾问 | `feat/phase2-engineering-advisor` | `8b2c2cd` | `ais/engineering/`：9 种材料库（`aluminum_6061_t6`、`steel_304`、`steel_q235`、`brass_c360`、`titanium_gr5`、`pla`、`petg`、`abs`、`nylon_pa12`）、真实 B-rep/trimesh 计算 + FDM/CNC 可制造性检查、`/api/v2/engineering`；`fea_stress` / `interference_check`（单件模式）/ `cost_estimate` 诚实标 `unavailable` | 新增 `test_engineering_advisor.py` 13 项；本地全量 1084 passed / 5 skipped；CI `53099846544`（与下条同 run）：1061 passed / 35 skipped |
| **Phase 2** | 多方案拓扑对比 + 透明打分 + 参数版本栈与一键回退 | `feat/phase2-multi-variant-compare` | `62e6b90` | `ais/engineering/variants.py` + `variant_workspace.py` + `/api/v2/variants`：3 个真拓扑变体（`baseline_solid` / `lightweight_pocket` / `stiffened_boss`）+ 2 个工作区变体（`3+2`）；4 种目标权重（`balanced` / `lightweight` / `cnc_friendly` / `print_friendly`）；透明打分（`unavailable` 项排除后归一化，锚点常量与 `SCORING_RUBRIC` 明示为可调假设）；参数版本栈 `rollback()` 一键回退到上一通过版本（只移动 `current_version_id` 指针，历史版本与 STEP/STL 全保留；无通过版本 409 `NO_PASSING_VERSION`） | 新增 `test_multi_variant_compare.py` 7 项；CI `53099846544` @ `62e6b90`：1061 passed / 35 skipped；FreeCAD 10 passed；Windows 27 passed / 1 skipped、`WIN_PUBLIC_10_RAW_COUNT` 10/10、`test_public_10_parts.py` 22 passed、改参 4 passed |
| **Phase 3** | 真 Windows 沙箱后端 + 平台分发 | `main`（直推） | `2f2a1ac` | `ais/sandbox/windows.py`：每任务独立子进程 `python -I -B runner.py` + Win32 **Job Object（class 9 `JobObjectExtendedLimitInformation`**：`KILL_ON_JOB_CLOSE` / 进程内存 / 活动进程 / 作业时间上限；超时 `TerminateJobObject`）+ `sys.addaudithook`（S2 断网、S3 只写任务目录）+ 清空环境；`sandbox_mode="subprocess-jobobject+audit-hook"`，诚实标注「审计钩子是纵深防御、不是内核边界」；Linux/Windows 平台分发 | `test_windows_sandbox.py` 28 项（23 portable + 5 win32-only）；CI `53081399709` @ `2f2a1ac`：1039 passed / 35 skipped |
| **Phase 3** | 真 Windows 建模 CI | `main`（`ci.yml` 网页提交） | `2f4869d`（Update ci.yml）+ `c420aee`（修 win32 skip） | windows-latest job 安装锁定版 `build123d==0.15.0` / `nanocct==8.0.2.2` + `pip install -e ".[dev]"`，真跑 `test_windows_sandbox.py`、公开 10 件逐件报告、确定性回归与 20 组改参；`c420aee` 跳过 native win32 上不适用的 POSIX-only 契约探针 | CI `53091477966` @ `c420aee`：ubuntu 1039 passed / 35 skipped；FreeCAD 10 passed；**Windows：`test_windows_sandbox.py` 27 passed / 1 skipped、`WIN_PUBLIC_10_RAW_COUNT` 10/10、`test_public_10_parts.py` 22 passed、改参 4 passed** |
| **Phase 3** | 装配体干涉检查 + 二维工程图 SVG + BOM | `feat/phase3-assembly-drawing-bom` | `2108cd9` | `ais/assembly/interference.py`：真实 B-rep 最小距离（OCCT BRepExtrema），接触容差 `CONTACT_TOLERANCE_MM = 0.05 mm`（≤0.05 → `contact`，>0.05 → `clear`，穿透 → `interference` 带穿透深度与重叠体积）；缺 STEP 零件对诚实 `unavailable`；`ais/assembly/drawing_svg.py`：OCCT HLRBRep 三视图 + 尺寸 + 标题栏内联 SVG（A3 420×297 mm、可切第一角/第三角）；`ais/assembly/bom.py`：JSON / CSV（UTF-8 BOM），缺材料质量留空不编 0，`total_mass_known_g` 与包络区间分开报；`ais/api_phase3.py` | 新增 `test_phase3_assembly_drawing_bom.py` 15 项；本地全量 1106 passed / 5 skipped；CI `53104147553`：1076 passed / 35 skipped |
| **Phase 3** | Web UI 全挂载（6 页签）+ 无头 Chromium E2E + v3 统一成品包口径 | `feat/phase3-webui-wiring` | `717ac90` | `ais/web/phase_panels.js` 挂载五个面板（`advisor` / `compare` / `interference` / `drawing-svg` / `bom`，加 `workbench` 共 **6 个页签**）；`scripts/verify_phase3_webui_e2e.py` 无头 Chromium 真浏览器验收（真实 OCCT SVG、BOM JSON/CSV、干涉 contact/interference 口径）；**v3 统一成品包**：基于 `717ac90` 打出的 105 文件可运行包（Linux 冒烟全过：6 页签 / live 选项 / contract / 503·403 / replay 全链 STEP·STL 落盘 / 材料库 / SVG / BOM / 干涉；Windows 个人电脑双击未执行） | 新增 `test_phase3_webui_panels.py` 8 项；本地全量 1084 passed / 5 skipped；CI `53110242626`：1084 passed / 35 skipped；Windows 27 passed / 1 skipped、10/10、4 passed |
| **Phase 4** | SolidWorks / AutoCAD Local Agent 桥接框架 | `feat/phase4-cad-bridge` | `cace0b3` | `ais/bridge/`：`protocol.py`（错误码 + Draft 2020-12 风格 schema + 路径穿越/注入校验）、`probe.py`（本机平台 / pywin32 / comtypes / 注册表 ProgID 诚实探测，非 Windows 零崩溃 `available=false`）、`solidworks.py` / `autocad.py`（延迟 COM 封装 + dry-run VBA/Python/`.scr` 脚本草案，标「需本机真机验证」）、`agent_server.py`（只绑 `127.0.0.1`、配对 token `hmac.compare_digest`、路径/参数白名单、默认不启动）；`ais/api_bridge.py`：`/api/v2/bridge/status|plan|execute` —— `execute` 默认 **403 `BRIDGE_DISABLED`**，`batch_script` 恒 **403 `SCRIPT_EXECUTION_DISABLED`**，无假成功 | 新增 `test_phase4_cad_bridge.py` 20 项；本地全量 1134 passed / 5 skipped；CI `53114476019`：1104 passed / 35 skipped；Windows 27 passed / 1 skipped、10/10、22 passed、4 passed |
| **Phase 4** | Web UI ⑦ CAD 桥接 + dry-run 脚本包一键导出 `.zip` | `feat/phase4-webui-bridge` | `9be14a0` | 新增第 **7 个页签** `bridge`（诚实探测横幅 + 禁用执行按钮 + dry-run 计划 + VBA / `.scr` 预览）；`/api/v2/bridge/export-bundle` 导出 dry-run 脚本包 zip（SolidWorks / AutoCAD 各一份，zip 内占位符净化）；`scripts/verify_phase4_webui_e2e.py`；页签总数断言改为 `>=6` 以兼容后续扩展 | 新增 `test_phase4_bridge_bundle_and_webui.py` 10 项；本地全量 1114 passed / 5 skipped；CI `53118608722`：1114 passed / 35 skipped |
| **Phase 5** | 第一棒：多用户云端架构蓝图 + 纯契约草案 | `feat/phase5-cloud-blueprint` | `3e0113f` | `docs/PHASE5_CLOUD_BLUEPRINT.md`（六章：租户隔离 / RBAC / 配额计费 / 队列存储 / 部署拓扑与成本估算 / STRIDE）；`ais/cloud/` 4 模块（`models` / `rbac` / `metering` / `__init__`）；`docs/schema/cloud_contract.v1.schema.json`（10 kind，`additionalProperties:false` 全闭合） | 新增 195 项单测；本地 1339 passed / 5 skipped；CI `53122622024`：1309 passed / 35 skipped |
| **Phase 5** | 第二棒：配额「预占→结算→冲正」账本 + 队列深化契约 | `feat/phase5-ledger-queue` | `d152b6c` | `ais/cloud/ledger.py`（不可变四类流水 + `sequence`/`prev_entry_id`/`entry_hash` SHA-256 哈希链 + `RLock` 线程安全 `QuotaLedger`；多退少补、默认禁隐式透支、幂等重放/409 冲突、80% 软告警、429 硬拒不扣负、防二次冲正）；`ais/cloud/queue_contract.py`（指数退避+抖动、`IdempotencyStore` TTL 代次、DLQ `inspect/requeue/discard`、七态取消语义、租约回收）；`docs/schema/cloud_contract.v1_1.schema.json`（+5 kind；v1 零改动） | 新增 35 项单测；本地 1374 passed / 5 skipped；CI `53136599184`：1344 passed / 35 skipped |
| **Phase 5** | 第三棒：端到端内存集成契约 + 审计与可观测契约 | `feat/phase5-cloud-e2e-obs` | `72a9a53` | `ais/cloud/observability.py`（W3C `TraceContext` 跨租户防污染、12 个 `ais_cloud_*` 指标 + 高基数标签硬拒、append-only 哈希链 `AuditSink` + 明文密钥拒收不回显）；`ais/cloud/service_contract.py`（`CloudServiceContract`：RBAC + 账本 + 队列 + trace + 审计 + 指标全链路串通，`CROSS_TENANT_DENIED` 零副作用，冲正仅 `owner/admin` 且必填原因）；`docs/schema/cloud_contract.v1_2.schema.json`（+4 kind；v1/v1.1 零改动） | 新增 37 项单测；本地 1411 passed / 5 skipped；CI `53142053998`：1381 passed / 35 skipped |
| **Phase 5** | 第四棒收口：契约冻结清单 + 一致性/属性测试 + 上云前置清单 | `feat/phase5-cloud-freeze` | `66af9b7` | `docs/PHASE5_CONTRACT_FREEZE.md`（三版兼容矩阵 + 三份 Schema SHA-256 字节冻结指纹 + 破坏性变更禁止条款 + 错误码代码↔Schema↔文档三方一致性表 + 103 个模块内部异常码 + 12 条不变量 + **16 项上云前置全部「未执行 / 待用户批准」**）；`tests/unit/test_phase5_conformance_and_freeze.py`：540 组 Schema 畸形 fuzz、11 类伪造密钥 ≥200 次拒收 0 回显、180 次跨租户调用 100% 403 零副作用、账本/审计哈希链篡改 100% 检出；`ais/cloud/observability.py` 两处不改对外契约的最小加固（details 键位置密钥扫描、`AuditSink` 索引一致性校验） | 新增 12 项单测；本地 **1423 passed, 5 skipped, 0 failed**（收集 1428）；CI run `53146501852`：1393 passed / 35 skipped；FreeCAD 10 passed；Windows 27 passed / 1 skipped、10/10、22 passed、4 passed |

### 1.2 主干 CI 快照（GitHub Actions，`main` 每次推送 3 个 job）

| main 提交 | CI run | 结论 | ubuntu-latest pytest | FreeCAD A3 | windows-latest |
|---|---|---|---|---|---|
| `0134ff0` | `52972162040` | success 3/3 | 922 passed, 5 skipped | 10/10 | ok=true（11/11 checks） |
| `64debbe` | `52981228722` | success 3/3 | 934 passed, 5 skipped | 10/10 | ok=true |
| `2a1e177` | `52989580432` | success 3/3 | 935 passed, 30 skipped | — | 全部检查 ok=true（14 处） |
| `2f2a1ac` | `53081399709` | success 3/3 | 1039 passed, 35 skipped | — | — |
| `c420aee` | `53091477966` | success 3/3 | 1039 passed, 35 skipped | 10 passed | 27 passed, 1 skipped；`WIN_PUBLIC_10_RAW_COUNT` 10/10；`test_public_10_parts.py` 22 passed；改参 4 passed |
| `62e6b90` | `53099846544` | success 3/3 | 1061 passed, 35 skipped | 10 passed | 27 passed, 1 skipped；10/10；22 passed；4 passed |
| `2108cd9` | `53104147553` | success 3/3 | 1076 passed, 35 skipped | — | — |
| `717ac90` | `53110242626` | success 3/3 | 1084 passed, 35 skipped | — | 27 passed, 1 skipped；10/10；4 passed |
| `cace0b3` | `53114476019` | success 3/3 | 1104 passed, 35 skipped | — | 27 passed, 1 skipped；10/10；22 passed；4 passed |
| `9be14a0` | `53118608722` | success 3/3 | 1114 passed, 35 skipped | — | — |
| `3e0113f` | `53122622024` | success 3/3 | 1309 passed, 35 skipped | — | — |
| `d152b6c` | `53136599184` | success 3/3 | 1344 passed, 35 skipped | — | — |
| `72a9a53` | `53142053998` | success 3/3 | 1381 passed, 35 skipped | — | — |
| `66af9b7` | `53146501852` | success 3/3 | 1393 passed, 35 skipped | 10 passed | 27 passed, 1 skipped；10/10；22 passed；4 passed |

「—」= 本次汇总只收录了该 run 的结论（success）与 ubuntu 计数，未逐项抄录该 job 计数。各棒同时有同 SHA 的分支推送 run（如 `feat/phase5-cloud-freeze`），同为 success。

### 1.3 口径备注

1. **本地 vs CI 的 skipped 差异**：本地 5 个 skipped 全部是 `test_windows_sandbox.py` 的 Windows runner-only 项；CI ubuntu job 是 35 skipped，多出的 30 项来自 CI 环境里「公开图纸夹具 / persisted fixture predictions JSON」不在仓内而自动 skip（CI 日志原因：`public drawing fixtures not available`、`persisted fixture predictions JSON not present`）。两边的 `passed` 数不能直接相减比较，本表分列两种口径。
2. **本地 `main` 分支指针**：各棒推送采用 `git push origin <sha>:refs/heads/main` 直接快进 `origin/main`（`9be14a0 → 3e0113f → d152b6c → 72a9a53 → 66af9b7`），未切换/更新本地 `main`（仍停 `9be14a0`）；新克隆即得 `66af9b7`。
3. **早期本地历史**：更细的早期提交（`da7e2fb`、`49c403f`、`415aa7f`、`e9e718d`、`9008f3c`、`289d628` 等）只留在早期本地仓（`remotes/local/target = b7fa505`），从未推 GitHub；GitHub 主干从压缩后的根提交 `611175a` 起算。
4. **第四棒合入时间**：`docs/PHASE5_CONTRACT_FREEZE.md` 正文写于第四棒本地提交当时（当时未 push、`origin/main = 72a9a53`）；`66af9b7` 已于 2027-01-01 21:41 CST 快进并入 `origin/main`（`git reflog` 与 Actions run `53146501852` 的 `headSha=66af9b7 / headBranch=main` 可证），该 run 已 3/3 success（ubuntu 1393 passed / 35 skipped）。

---

## 2. 现在能直接用什么（已验证能力）

- **本地 Web UI 7 个页签**（`ais serve`，默认只绑 `127.0.0.1`）：`workbench`（建模闭环 / 版本）、`advisor`（工程顾问）、`compare`（多方案对比）、`interference`（装配干涉）、`drawing-svg`（二维工程图 SVG）、`bom`（BOM）、`bridge`（CAD 桥接）。
- **真实 B-rep 建模与导出**：`build123d 0.15.0 + nanocct 8.0.2.2`（OCCT），每版本导出 `STEP / STL`，C1–C5 硬门禁（C2–C5 尺寸/孔位/壁厚偏差 ≤0.01 mm，C1 实体封闭有效 + STL watertight）；公开 10 件确定性回归 10/10（0 次 LLM 调用，非 LLM 基准分）、20 组改参 20/20（同样 0 次 LLM 调用）。
- **参数修改与一键回退**：改参走 `/api/projects/{pid}/params`（改 PartSpec → 重跑沙箱 → 重跑 C1–C5 → 新版本，0 次 LLM）；版本栈 `rollback()` 回到上一通过版本。
- **Engineering Advisor**：9 种材料、真实 B-rep/trimesh 计算 + FDM/CNC 可制造性检查（`/api/v2/engineering`）。
- **多方案拓扑对比 + 透明打分**：3 个真拓扑变体 + 2 个工作区变体、4 种目标权重、`unavailable` 排除归一化、每项锚点在 `SCORING_RUBRIC` 写明为显式假设（`/api/v2/variants`）。
- **装配体干涉检查**：`0.05 mm` 接触容差（`CONTACT_TOLERANCE_MM`）；基准件平移 `+40.03 mm` 报 `min_clearance_mm = 0.03`（**未钳零**，不是 0 也不是 0.05）；平移 `+95 mm` 报 `interference`（穿透深度 5.0 mm、重叠体积约 2245.67 mm³）；缺 STEP 零件对诚实 `unavailable`。
- **自动二维工程图 SVG**：OCCT `HLRBRep` 三视图 + 尺寸 + 标题栏（A3 420×297 mm、可切第一角/第三角，visible/hidden 轮廓线、真实 `path` + 文本）。
- **BOM**：JSON 与 CSV（UTF-8 BOM 开头）；缺材料质量单元格留空不编 0；`total_mass_known_g` 与包络区间分开报。
- **SolidWorks / AutoCAD dry-run 脚本包导出**：计划 + VBA/Python/`.scr` 草案 + 一键导出 `.zip`（zip 内占位符已净化）。
- **Live VLM 通道**：默认开启（`enable_live_vlm=True`），请求默认 `replay` 模式零外呼；无视觉 Key 严格 **503 `LIVE_VLM_NOT_CONFIGURED`**；`AIS_ENABLE_LIVE_VLM=0/false/off` 一键关回 **403 `LIVE_VLM_NOT_AUTHORIZED`**；Gemini Key 只走 `x-goog-api-key` 头，不进日志/审计/返回值/仓库；带 `VLMAuditRecord` 审计、脱敏、`safe_gate` 与单预算 1 轮合并修复。
- **图纸 intake 与互动澄清**：`/api/v2/sessions`、`/{id}/clarify`、`/downgrade`、`/api/v2/drawing`；4 张 `ready=false` 图纸逐条 `open_questions` → 控件 1:1，全部答完才真 build123d 建模，来源标 `user_clarification`。
- **Windows 沙箱后端**（CI `windows-latest` 已跑通）：`python -I -B` + Win32 Job Object class 9 + `sys.addaudithook` + 清空环境；Windows CI 实测 27 passed / 1 skipped、公开 10 件 10/10、改参 4 passed。
- **Phase 5 冻结纯契约库 `ais/cloud/`**：8 模块纯 stdlib（`__init__`、`models`、`rbac`、`metering`、`ledger`、`queue_contract`、`observability`、`service_contract`），零网络/零 DB/零 `ais/server.py` 接线；三份 Draft 2020-12 冻结 Schema（v1 / v1.1 / v1.2，SHA-256 见 `docs/PHASE5_CONTRACT_FREEZE.md` §0）；12 条不变量 + 279 项单测。

---

## 3. 现在还不能做什么（诚实边界与已知限制）

- **隔离档位**：Windows 后端是 `python -I -B + Win32 Job Object class 9 + sys.addaudithook`，**暂非 AppContainer**；AppContainer 只是 CI 里的 spike 脚本，未作为主沙箱后端接入。审计钩子是 Python 层纵深防御，不是内核边界。
- **沙箱导出格式**：沙箱/主链只导出 `STEP / STL`（工程图另出 SVG、BOM 出 JSON/CSV）；**不含 GLB**（GLB 仅 `demos/phase2c_assembly/generate_demo.py` 静态装配演示生成器里有 `export_gltf`，不在主链/沙箱导出路径）。
- **A3 工程图排版**：A3 图幅默认比例偏小、留白较大（已记 polish，未改）。
- **恒 `unavailable` 的顾问项**：`fea_stress`、`interference_check`（顾问单件模式）、`cost_estimate` 恒标 `unavailable`。
- **CAD 实机驱动未接通**：SolidWorks / AutoCAD COM 实机驱动未接通（`/api/v2/bridge/execute` 默认禁用 403；本阶段无成功路径；仅导出 dry-run 脚本包）；`/api/v2/bridge/plan` 只做文件存在性 + 文件头签名检查（`geometry_verified=false`，不解析几何）。
- **尚未真上云**：无域名、无线上服务器、无 Postgres/Redis/对象存储、无多用户登录与真实计费；`ais/cloud/` 是内存参考契约实现、未接 `ais/server.py`；内存哈希链若攻击者同时改写条目列表 + 索引 + 汇总并重算全部哈希则无法自证，真上云需把链头锚定到外部 WORM / 外部审计存储。
- **Windows 个人桌面双击实测尚未执行**：目前 Windows 真建模证据来自 GitHub Actions `windows-latest` runner；v3 统一成品包已构建并在 Linux 冒烟全过，但宝宝拍板 **v3 包先自己留着暂不装**，`START_WINDOWS.bat` 仅做过静态审阅（含 CRLF 校验）。
- **图纸 VLM 准确率边界**：`vlm-part-spec-v2-v4` 10 图回归为**首轮直通 5/10、1 轮合并修复后 5/10、blocking 0/10**（PROGRESS 记录，真实 Gemini 实跑）；L1 67/67、L2 10/10、`safe_gate` 2/2，L3 端到端 6/10 可唯一建模且 6/6 真 build123d 通过；另有 4 张 `ready=false` 需用户逐条澄清才能建模。
- **其他如实保留的差异**：v1 / v1.1 的 `Timestamp` 只做长度校验、v1.2 才严格正则（为保持旧 Schema 字节冻结未回改）；fuzz 为确定性 seed 覆盖，不是覆盖率证明，真实漏洞仍需独立安全审计（`docs/PHASE5_CONTRACT_FREEZE.md` §4 第 16 项）。

---

## 4. 下一步选项与各自前置条件（等宝宝拍板，只列不执行）

| 选项 | 内容 | 前置条件（需宝宝亲手点头） | 现状 |
|---|---|---|---|
| **A. 本地桌面打包与真机验收** | 基于当前最新 `main`（`66af9b7`）打 v4 包；或用已有 v3 统一成品包（基于 `717ac90`，105 文件）在 Windows 电脑双击实测 | 宝宝点头允许装机（安装依赖需联网）+ 本地 `.env` 配视觉 Key | v3 包已构建并 Linux 冒烟全过；宝宝拍板先留着暂不装 |
| **B. 本地体验打磨（零成本可随时开）** | A3 工程图视图自适应放大、GLB 导出、更多常见零件模板/规则 | 无外部前置；改代码/测试按常规验收入口 | 尚未开工 |
| **C. 真机 SolidWorks / AutoCAD 桥接联调** | 在 Windows 电脑上逐项真机跑 dry-run 脚本（替换 `<SOURCE_PATH>` / `<OUTPUT_PATH>` 占位符、核对 `-PLOT` 提示序列） | 宝宝 Windows 电脑装 `pywin32` + 点头开启桥接实验开关 | 未开始；当前 execute 无成功路径 |
| **D. 真上云部署（Phase 5 落地）** | 按 `docs/PHASE5_CLOUD_BLUEPRINT.md` + `docs/PHASE5_CONTRACT_FREEZE.md` §4 的 **16 项**前置逐项落地（域名/DNS、云账号与 Region、预算与付款、TLS/KMS、Postgres、Redis/SQS、对象存储、外部 LLM/VLM Key 与配额、沙箱宿主、OIDC/SSO、合规隐私、备份灾备、监控值班、`ais/server.py` 接线迁移评审、渗透测试） | 全部 16 项均为「未执行 / 待用户批准」，须宝宝亲手批准 / 提供 | 只列不执行；零域名 / 零云账号 / 零付款 / 零真实密钥 |

---

## 5. 复现命令（本地、只读）

```
python -m pytest -q                 # 全量：本地 1423 passed, 5 skipped, 0 failed（收集 1428）
python docs/schema/validate.py      # 27/27 PASS
python scripts/license_scan.py --quiet
python scripts/audit_m3_v4_prompts.py --verify-lock
ais serve                           # 本地 Web UI（7 页签）
```

- 本文只写文档，不改任何代码；`git diff 66af9b7..HEAD` 仅含 `docs/PHASE1_TO_5_CLOSEOUT.md` 与 `docs/PROGRESS.md` 顶部 1 行。
- 基线 `66af9b7` 之前的 6 个红线文件、`ais/server.py`、三份 `cloud_contract` Schema、`pyproject.toml` 均 0 字节改动。
