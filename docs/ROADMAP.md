# AI Design Studio — 路线图（ROADMAP）

> **状态**：第一阶段（Phase 0）规划文档，2026-12-30（同日按用户追加的 3 条硬要求修订；同日第二轮评审意见收口：`PartSpec v1.0` 正式 JSON Schema + 语义校验层、定版合格线/防刷分/held-out 隔离与轮换、Spike 补强）。
> **约定**：**每次开工先读 `docs/PROGRESS.md`**；Phase 1 **只做单 Agent**；图片输入与动画推迟到 Phase 2+；本阶段（Phase 0）**不写 MVP 业务代码、不推送 GitHub**。

---

## 0. 总览

| 阶段 | 主题 | 范围 | 出口标准（Gate） |
|---|---|---|---|
| **Phase 1** | **单 Agent 最小闭环 MVP** | 文字描述 → 追问尺寸 → **结构化 PartSpec 先行（JSON Schema v1.0 + 语义校验层）** → build123d 建模 → **硬编码 5 项自检（≤3 次修复；C5 近似只报 warning）** → 3D 预览 → 改参数（改 PartSpec，无 LLM） → 导出 STEP/STL | 公开 10 件与 held-out 10 件**分别报告一次通过率与修复后通过率（原始计数）**：一次 ≥8/10、修复后（≤3 次）≥9/10；标注尺寸误差 **≤0.01 mm**；改参测试（0 次 LLM 确定性重算）**单独计分**通过；STEP 经 FreeCAD 对账**三项全过**（包围盒 ≤0.01 mm、体积 ≤0.1%、实体数严格相等）；审批门禁与双大脑可用；新用户按 README 可独立安装运行 |
| Phase 2 | 图片输入 + 渲染/动画 | 图片→PartSpec（或 A 类网格，仅 MIT 权重）；Blender 外挂渲染/转台 GIF；DXF 导出完善 | 图片→可编辑参数化（B 类）在 5 个样例上 ≥3 成功；动画走独立进程 |
| Phase 3 | 多 Agent + 工程能力 | 按 `ARCHITECTURE.md` §7 逐步启用 10 角色；装配草图→多零件；工程图 PDF；制造性检查/FEA（可选） | 多 Agent 权限/超时/防死循环经压力测试；单请求成本与时延不劣于 Phase 1 的 2 倍 |
| Phase 4 | Local Agent（Windows 本地连接器） | SolidWorks COM / FreeCAD / Blender 本机执行；Job Object 沙箱；用户授权与审计 | 配对/吊销/审计/默认禁脚本全部通过安全评审 |
| Phase 5 | 云端/协作/插件/生态 | 可选云服务、多用户、MCP 对外、插件市场、公开基准 | 社区可用 + 隐私合规 |

---

## 1. Phase 1 MVP 范围（严格收敛）

### 1.1 ✅ 做（In Scope）

- **单一闭环**：`文字描述 → 追问尺寸 → PartSpec（结构化规格） → build123d 建模 → 5 项自检 → 3D 预览 → 改参数 → 导出 STEP/STL`
- **Spec-First（硬要求）**：每次生成**先**产出结构化 `PartSpec`（正式 Schema：`docs/schema/part_spec.v1.schema.json`，JSON Schema **Draft 2020-12**，全层级 `additionalProperties: false`）——`parameters` 只放几何参数且每项自带 `unit: mm | deg`、独立 `constraints` 段（`min_wall` 等）、全结构化 `features`（`params` 为键值对象、`positions` 为 `oneOf` 枚举对象）、`assumptions`、`open_questions`；逐项标 `source: user | ai_default`、`confirmed`、`criticality: critical | secondary`；**结构层 + 语义校验层（`ARCHITECTURE.md` §3.1.2）双通过才准生成代码**，`critical` 的 `ai_default` 未确认必须进 `open_questions` 并阻塞代码生成；**前端参数面板完全由 PartSpec 动态生成**；改参数 = 修改 PartSpec 并确定性重算，**不去 LLM 乱猜（0 次 LLM 调用）**（`ARCHITECTURE.md` §3.1）。
- **单 Agent**：一个状态机 + LLM 调用点（澄清/PartSpec、代码生成、修复）；**最多 3 次修复**（`MAX_REPAIR=3`），逐轮记录失败原因、错误码、`traceback_excerpt` 与修复前后对比（`repair_log.json`）。
- **引擎**：`build123d 0.15.0 + nanocct 8.0.2.2`（本沙盒已实测，见 `EVIDENCE.md` §3）。
- **自检（硬编码 5 项必查）**：C1 实体封闭有效（closed/manifold/valid）、C2 体积与包围盒、C3 关键尺寸实测偏差 ≤0.01 mm、C4 孔位与孔径实测、C5 最小壁厚（**只有 PartSpec 声明壁厚的精确测量进硬自检/合格门**；任意形状射线采样近似只报 `warning`，带 `approximate: true`，不能当合格门）（`ARCHITECTURE.md` §6.2）。
- **验收口径（定版）**：**一次通过率（first-pass rate）**与**修复后通过率（post-repair rate）**必须分别报告，并给出**原始计数**（如 `8/10`，不只给百分比）；公开 10 件（一次 ≥8/10、修复后 ≤3 次 ≥9/10）+ **未公开 held-out 10 件（同口径）**；**防刷分**：固定模型/温度/提示词版本，每件只跑一轮计分、不挑最好；**改参测试单独计分**（§3、§3.5–3.6）。
- **沙箱（4 要素）**：① 隔离方式（Linux vs Windows）、② 默认断网、③ 仅允许写入当前任务临时目录、④ 资源上限（内存/CPU/文件/墙钟）+ 审计钩子 + 输出校验（`ARCHITECTURE.md` §5.0/§5）；**Windows AppContainer Spike 只在 CI Windows runner 上验，绝不动宝宝电脑**（§5.6）。
- **双大脑**：云端 OpenAI-compatible 与本地模型（Ollama / 本地 OpenAI-compatible server）同一接口可切换；**API Key 仅存本地**（`.env` / 系统凭据），绝不进仓库；日志中 Key 与请求头必须脱敏并写入测试断言；契约层 JSON 修复次数显式计数（`ARCHITECTURE.md` §6.1）。
- **人工审批红线**：**发布 GitHub、安装软件、产生费用、删除文件必须先经用户批准**（`ApprovalGate`，`ARCHITECTURE.md` §13）。
- **预览**：浏览器 three.js 加载 STL（本地静态文件，无 Node 构建）。
- **改参数**：滑杆改参 → 写回 `PartSpec` → 语义校验 → 确定性重跑脚本 → 重新执行 C1–C5 硬门禁检查（**不调 LLM**，0 次 LLM 调用）。
- **导出**：STEP（主交付）、STL（预览/打印）；DXF 可选。
- **界面**：CLI（`ais doctor / new / build / param / export / bench`）+ 本地 Web（FastAPI + 静态 UI）。
- **测试**：单元测试（引擎适配器、沙箱、解析器、断言 C1–C5、审批门禁）+ **公开 10 零件基准** + **未公开 10 件盲测** + **改参测试**（真实 LLM，不得 mock）。

### 1.2 ❌ 不做（Out of Scope，Phase 2+）

- 图片输入 / 多模态（Phase 2）
- 动画 / 视频 / 复杂渲染（Phase 2，Blender 独立进程）
- 多 Agent 编排（Phase 3；Phase 1 只保留设计）
- 装配体、工程图 PDF、FEA、制造性检查（Phase 3+）
- 3D 生成模型（TripoSR/TRELLIS 等，Phase 2 可选；Phase 1 不引入任何权重）
- Windows 本地连接器 / SolidWorks（Phase 4）
- DWG（不做；仅 DXF）
- 云端账号、多用户、协作、计费（Phase 5）
- 任何未经用户批准的发布 GitHub / 安装软件 / 产生费用 / 删除文件动作（**永久红线**，不因阶段放宽）

---

## 2. Phase 1 里程碑与可交付物

> 每个里程碑都必须有可运行的验证命令与测试；**未通过测试不得进入下一里程碑**。

### M0 — 仓库骨架与配置（预计 0.5 天）

- `pyproject.toml`（Python ≥3.12；`build123d==0.15.*`、`nanocct==8.0.*`、`trimesh`、`fastapi`、`uvicorn`、`pydantic`、`pytest`）
- `ais/config.py` 读取 `.env`（阈值、LLM 双大脑 `cloud|local` 配置、数据目录、预算）
- `ais/spec/`：载入 `docs/schema/part_spec.v1.schema.json`（Draft 2020-12）做结构校验 + 语义校验层（`ARCHITECTURE.md` §3.1.2 S1–S12），输入 `PartSpec` → `SemanticIssue[]` + `blocks_codegen`；仓库自带正例 `docs/schema/examples/mounting_plate.v1.json` 与校验脚本 `docs/schema/validate.py` 作为回归基准
- `ais/agent/approval.py`：`ApprovalGate` 红线清单注册（发布 GitHub / 安装软件 / 产生费用 / 删除文件），默认拒绝；审计目录 `data/audit/approvals.jsonl`
- `ais doctor`：打印环境、引擎版本、双大脑模式（cloud/local/mock；不打印 Key，只显示是否已配置）、**沙箱 4 要素与阈值**、**审批红线清单**；缺依赖时给出可执行修复命令
- `THIRD_PARTY_NOTICES.md`（OCCT 声明等）
- **验收**：干净 venv 安装后 `ais doctor` 退出码 0，输出含「双大脑 / 沙箱 4 要素 / 审批红线」；`pytest -q` 通过；**`docs/schema/part_spec.v1.schema.json` 可被 jsonschema（Draft202012Validator）正常加载，正例过结构+语义双层，错误样例（缺 `confirmed`/`unit` 非法/`params` 字符串列表/自由字符串 `positions`/critical 未确认无 `open_question`/孔越界/孔重叠/圆角过大）全部被拦**。

### M1 — CAD Engine Adapter（`Build123dAdapter`）（预计 1 天）

- `engines/base.py`：`CADEngineAdapter` 协议 + 错误码（`ARCHITECTURE.md` §4）
- `engines/build123d_adapter.py`：`build/measure/export/validate/param_schema/render_preview(stub)`
- 测量：包围盒、体积、面积、实体数、圆柱/孔检测（半径、轴向、中心、沉孔）、有效性；供 C1–C5 使用的原始数据（含 `checks/wall_thickness.py`：**声明壁厚精确测量 → `severity: gate`**；任意形状射线采样近似 → **`status: warning`、`severity: warning`、`approximate: true`** 与方法名）
- **验收（单元测试，不依赖 LLM）**：
  - 用内置示例脚本导出 STEP + STL，回读 STEP 体积与建模体积差 < 1e-6 相对误差；
  - STL 水密（trimesh `is_watertight`）、面数 > 0；
  - 错误脚本（语法错、空几何、超时）返回对应错误码；
  - **C1–C5 断言单测**：每项至少 1 个 PASS 与 1 个硬项 FAIL 样例（如孔位偏差 >0.01 mm 触发 C3 失败；**声明壁厚**不足触发 C5 硬项失败）；**近似壁厚不足只产出 `warning`（`approximate: true`）且不得导致不通过/触发修复**。

### M2 — Sandbox Runner（`sandbox/gateway.py` + `runner.py`）（预计 1.5–2 天）

- **沙箱 4 要素全部落地（缺一不可，`ARCHITECTURE.md` §5.0）**：
  1. **隔离方式（Linux vs Windows）**：Linux `subprocess.Popen(start_new_session=True, preexec_fn=set_rlimits)` + `-I` 隔离模式 + 独立 workdir；Windows 分支 `CREATE_NEW_PROCESS_GROUP` + **Job Object**（本阶段 CI/Linux 验证，Windows 分支标「待实测」）；生产可升级 Docker `--network=none` / netns / bwrap。
  2. **默认断网**：audit hook 拦 socket 族（`AIS_SANDBOX_NETWORK=deny` 默认，无静默放行开关）。
  3. **仅允许写入当前任务临时目录**：每次执行 `tempfile.mkdtemp()` 专属任务 workdir（cwd/HOME/TMPDIR），`open` 写白名单只允许该目录内与输出文件；库/项目/用户目录只读或不可见；结束清理。
  4. **资源上限**：`RLIMIT_CPU` 30 s、`RLIMIT_AS` 2048 MB、`RLIMIT_FSIZE` 64 MB、墙钟 45 s（超时 `killpg(SIGKILL)`），另 NOFILE 128、NPROC 64；Windows Job Object 对应内存/时间/活动进程上限。
- 子进程：受限 builtins + 导入白名单；清空环境变量（**不传 API Key**）。
- 输出校验（L5）：STEP 头/大小/回读；STL 水密；`result.json` schema；只认 workdir 内白名单文件。
- **验收（单元测试，必须全部通过）**：
  - `while True: pass` → `EXEC_CPU_LIMIT`（≤CPU 阈值+1s）
  - `time.sleep(999)` → `EXEC_TIMEOUT`（wall 阈值内强杀，进程组无残留）
  - 分配 2 GB → `EXEC_MEMORY_LIMIT`
  - 写 100 MB → `EXEC_FSIZE_LIMIT`
  - `socket.create_connection(...)` → `EXEC_NETWORK_BLOCKED`（默认断网）
  - **DNS 解析**（`socket.getaddrinfo("example.com", 80)` / `nslookup`）→ 被拒（`EXEC_NETWORK_BLOCKED`）
  - **localhost 回环**（连 `127.0.0.1` / `::1` 任意端口）→ 被拒（`EXEC_NETWORK_BLOCKED`）
  - **起子进程**（`subprocess.Popen` / `os.system` / `multiprocessing`）→ 被拒（L0/L3a）
  - 写当前任务 workdir 外路径（含另一个任务的 workdir）→ 被拒
  - 子进程环境变量中**无 API Key**（断言）
  - `import os; os.system('id')` → 被拒（L0/L3a）
  - 正常 build123d 脚本 → 成功导出 STEP/STL，结束后 workdir 已清理
- **Windows AppContainer Spike（CI-only，绝不动宝宝电脑）**：只在 CI 的 **Windows runner** 上验证 AppContainer 档位（装软件/跑 spike 不在用户电脑上做，安装软件属审批红线）；必须验证：venv 在用户目录时给 AppContainer **包 SID 授只读+执行 ACL**、`TEMP`/缓存**重定向到 workdir**、上述 **DNS / localhost / 起子进程** 三项负向测试；未在 CI 跑通前 Windows 分支一律标「待实测」。
- **已知沙盒受限**：本沙盒 `unshare`/Docker/seccomp 不可用 → 仅 L1/L2/L3a/L4a/L5 生效，测试报告如实写明（`sandbox_mode=subprocess-rlimit+audit-hook`）。

### M3 — 单 Agent 闭环（`agent/orchestrator.py`、`llm.py`、`approval.py`、`prompts/`）（预计 2.5–3.5 天）

- LLM 客户端（**双大脑**）：云端 OpenAI-compatible（`AIS_LLM_MODE=cloud`）+ 本地模型（`AIS_LLM_MODE=local`，Ollama / 本地 OpenAI-compatible server）；`mock` 仅单元测试；**API Key 仅存本地**（`.env` / 系统凭据），不入库不入日志不传沙箱
- 状态机：`CLARIFYING → SPEC_READY → GENERATED → EXECUTED → CHECKED → PREVIEW_READY`（含 `REPAIRING` **≤3**、`NEEDS_HUMAN`、`AWAITING_APPROVAL`）
- **PartSpec 强约束（Spec-First）**：**结构层（JSON Schema v1.0）+ 语义层（§3.1.2 S1–S12）双校验**，未过校验或 `blocks_codegen == true`（critical 的 ai_default 未确认）不得进入代码生成；追问 ≤3 问；默认值写入 assumptions；critical 默认值写进 open_questions 并阻塞，用户确认后转 `confirmed: true` / `source: user`；secondary 默认值留痕（`AI_DEFAULT_USED`）不阻塞
- 脚本约定：`PARAMS = {...}` + `def build(params)`；L0 静态检查（白名单导入、禁 dunder、长度上限 8 KB）
- **自检 5 项硬编码**：`checks/assertions.py` 产出 C1–C5 `CheckResult[]`（不可配置关闭，`severity: gate | warning`）；只对硬项 fail 触发修复，修复循环 ≤3 轮，逐轮写 `repair_log.json`（失败原因、错误码、traceback_excerpt、修复前后对比）；C5 近似厚度只报 warning
- **LLM 冒烟（Ollama + 云端）**：契约层做 **JSON 修复兜底**（去围栏/截取首个 JSON/尾逗号等），**修复次数显式计数（`json_repair_attempts`）不得隐藏**；日志中 **API Key 与请求头（Authorization/Cookie/x-api-key 等）必须脱敏并写入测试断言**
- **ApprovalGate**：红线动作（发布 GitHub / 安装软件 / 产生费用 / 删除文件）未获用户批准一律停在 `AWAITING_APPROVAL`，批准后执行并写审计日志
- **验收**：
  - mock 模式下状态机全路径单测通过（含 **3 次修复后失败 → `NEEDS_HUMAN`**；每轮 `repair_log` 字段齐全；warning 不触发修复；critical 未确认 → 不得调用 CodeGen）；
  - 语义校验单测：S1–S12 每条至少 1 正 1 反（含 critical 未确认阻断、用户确认后解锁）；
  - 审批红线单测：四类动作在 `pending` 状态**不产生任何副作用**，批准后才执行并落 `approvals.jsonl`；
  - LLM 冒烟单测：故意返回带围栏/尾逗号的 JSON → 修复成功且 `json_repair_attempts` 显式加 1；日志捕获断言不含 API Key 明文与 Authorization 头值；
  - 真实 LLM（云端或本地任一）能完成 1 个简单零件（如 P01）全流程，产物含 `spec.json`（带 source/confirmed/criticality）/`script.py`/`part.step`/`part.stl`/`check.json`（C1–C5 带 severity）/`repair_log.json`。

### M4 — 参数编辑 + 导出 + Web 预览（预计 1–2 天）

- `ais param <project> name=value` 与 Web 滑杆：**参数面板完全由 `PartSpec.parameters` 动态渲染（禁止硬编码零件字段）**，显示 `source: user|ai_default` 标识；改参 → 写回 PartSpec → 重跑沙箱 → 重新执行 C1–C5 → 新版本目录（保留旧版本）
- `ais export <project> --format step,stl` → 校验并写出
- 静态 UI：对话/追问、**PartSpec 动态参数滑杆**、three.js STL 预览（轨道/缩放）、自检卡片（C1–C5 逐项）、导出按钮
- `tests/param_edit_test.py` 骨架（供 M5）；**改参测试单独计分**（不计入两率，见 §3.6）
- **验收**：
  - 面板渲染字段与 `PartSpec.parameters` 一一对应（自动化断言，无多无少）；
  - 改 P01 的 `hole_d` 6→8 后，实测孔径 = 8.00（±0.01），再改 `length` 100→120 后包围盒 = 120.00（±0.01），且**均未发生 LLM 调用**（日志断言 0 次）；
  - 浏览器可打开预览；导出文件通过 L5 校验。

### M5 — 公开 10 件基准 + 未公开 10 件盲测 + 改参测试 + 文档 + 独立安装验证（预计 1.5–2.5 天）

- `tests/parts/P01.json … P10.json`（公开 10 件，见 §3 表）
- `tests/bench_phase1.py`：真实 LLM（云端或本地）**固定模型/温度/提示词版本（记录 prompt 版本哈希）**，逐零件跑「PartSpec → 首次生成 → C1–C5 自检 → ≤3 次修复」；**每件只跑一轮计分、不挑最好**；**分别统计 first-pass rate 与 post-repair rate 并同时输出原始计数（如 `8/10`）**、每件修复轮次分布（0/1/2/3）与失败原因/traceback、`json_repair_attempts`、实测值、耗时、模型名与版本；生成 `docs/PHASE1_BENCHMARK.md`（公开集 / 未公开集 / 改参测试分节）
- `tests/param_edit_test.py`：改参测试（每件 ≥2 组，0 次 LLM 调用，见 §3.6）**单独计分**
- **未公开 held-out 10 件盲测**：按 §3.5 隔离与轮换规则，由评测运行器在公开集与代码冻结后一次性运行（内容在私有位置；公开仓只放 **SHA-256 清单 + 评测脚本**；开发期禁看）
- `tests/freecad_open_check.py` + `scripts/freecad_open_check.FCMacro`：调用 FreeCAD 打开每个 STEP
- `README.md` / `README.zh-CN.md` 安装运行章节实测一遍（干净 venv）
- **验收**：见 §3（A1–A8）。

### M6 — 打包与发布准备（可选，Phase 1 末尾）

- 版本号 `v0.1.0`；`CHANGELOG.md`；GitHub Actions（lint + unit tests + benchmark 可手动触发）
- **不推送 GitHub**（由主代理/用户决定）。

### Phase 1 Spike 补强清单（第二轮评审收口）

| # | 项 | 硬要求 | 写入位置 |
|---|---|---|---|
| S-1 | **AppContainer Spike** | **只在 CI Windows runner 上验，绝不动宝宝电脑**（装软件属审批红线）；venv 在用户目录需给包 SID 授「只读+执行」ACL；TEMP/缓存重定向至 workdir；负向测试补齐 **DNS、localhost、起子进程** 三项（不只 `socket.connect`） | `ARCHITECTURE.md` §5.6、本文件 M2 |
| S-2 | **C5 最小壁厚** | 射线采样近似**只报 `warning`（带 `approximate: true`）**，**不能**当合格门；只有声明壁厚可精确测量的才进硬自检（0.01 mm） | `ARCHITECTURE.md` §6.2、本文件 §3.2 |
| S-3 | **FreeCAD A3 对账** | 包围盒差异 **≤0.01 mm**、体积 **≤0.1%**、实体数**严格相等**，**三项全过才算 A3 过** | 本文件 §3.4、`ARCHITECTURE.md` §4.1 |
| S-4 | **LLM 冒烟** | 契约层做 JSON 修复兜底，**修复次数显式计数、不得隐藏**（`json_repair_attempts`）；日志中 **API Key 与请求头必须脱敏**，并写入测试断言 | `ARCHITECTURE.md` §6.1、本文件 M3 |

---

## 3. Phase 1 MVP 验收标准（硬指标）

> 以下验收项来自用户追加要求，逐条写入本文件与 `docs/PROGRESS.md`；**报告真实通过率，不得为了通过测试而写死结果**。**一次通过率（first-pass rate）与修复后通过率（post-repair rate）必须分别报告，不得合并或只报其一，且必须同时给出原始计数（如 `8/10`）不只给百分比**；自检 5 项（C1–C5）硬编码不可关闭（只有 `severity: gate` 硬项决定合格，C5 近似只报 warning）；修复上限 **3 次**。
>
> **定版合格线（第二轮评审收口，不再标「暂定」）**：公开集 10 件：一次通过 **≥8/10**、修复后（≤3 次）**≥9/10**；held-out 10 件：一次 **≥8/10**、修复后 **≥9/10**。
> **防刷分**：固定模型/温度/提示词版本；**每件只跑一轮计分**，不挑最好；报告同时给出原始计数；冻结后不得再改提示词/断言/代码补救。
> **改参测试单独计分**：0 次 LLM 确定性重算且自检仍过，结果单独列节，不计入两率。

| # | 验收项 | 合格线 | 验证方法 |
|---|---|---|---|
| **A1** | **公开 10 个固定测试零件：一次通过率与修复后通过率分别达标** | **定版**：一次通过（first-pass，首次生成脚本即通过全部硬门禁检查且修复轮次 = 0 的件数）**≥8/10**；修复后通过（post-repair，修复轮次 ≤3 内通过硬门禁的件数，含一次通过）**≥9/10**；两率分列并给出**原始计数**；**固定模型/温度/提示词版本，每件只跑一轮计分，不挑最好** | `tests/bench_phase1.py` 真实 LLM 跑；无 mock；每个零件记录 `first_pass`、`repair_rounds(0–3)`、失败原因/traceback、`json_repair_attempts`、总调用数、耗时、模型名与版本、prompt 版本哈希 |
| **A2** | **标注尺寸与模型实测误差 ≤ 0.01 mm** | 全部标注线性尺寸、孔径、孔位、圆角半径、沉孔深/径（C3/C4 硬门禁） | `measure` 回读 STEP：包围盒三向尺寸、孔径、孔距/中心坐标；`abs(measured - nominal) <= 0.01` |
| **A3** | **STEP 文件能被 FreeCAD 正常对账（三项全过）** | 每个导出 STEP 经 `freecadcmd` 打开后**三项全过才算 A3 过**：① 包围盒差异 **≤0.01 mm**（每个方向）；② 体积相对差异 **≤0.1%**；③ 实体数与 build123d 回读**严格相等**（另要求 `valid == True`、`solids ≥ 1`） | `tests/freecad_open_check.py`（调 `scripts/freecad_open_check.FCMacro`）；**本沙盒受阻，标「待实测」**（见 §3.4） |
| **A4** | **新用户按 README 能独立安装运行** | 干净 venv（Python 3.12）按 README 命令：`pip install -e .` → `cp .env.example .env` → `ais doctor` → `ais build "..."` 成功 | 在新目录/新 venv 逐条照抄 README 执行并记录；截图或日志存档 |
| **A5** | **报告真实通过率（两率分开 + 原始计数 + 防刷分）** | `docs/PHASE1_BENCHMARK.md` 必须分列 first-pass rate 与 post-repair rate **及原始计数（如 `8/10`）**、每件修复轮次分布（0/1/2/3）与失败原因/堆栈、`json_repair_attempts`、实测尺寸、固定模型名与版本、temperature、提示词版本哈希、日期；FAIL 项保留原始错误；公开集与未公开集分表；**每件只跑一轮，不得挑最好** | 基准脚本直接生成；FAIL 项保留原始错误 |
| **A6** | **未公开 held-out 10 件盲测（防过拟合）** | **定版**：内容在私有位置（不进公开仓）；公开仓只提交 **SHA-256 清单 + 评测脚本**；仅评测运行器可读、开发期禁看；冻结后一次性盲测；同样分报 first-pass 与 post-repair 及原始计数；**定版合格线同公开集：一次 ≥8/10、修复后 ≥9/10**；**一轮公布结果后即轮换新件**，旧件可公开 | 评测运行器在隔离环境跑同一 harness，只交结果（§3.5） |
| **A7** | **改参测试（parametric edit test）— 单独计分** | 对通过验收的公开 10 件，每件 ≥2 组有效改参（覆盖孔径、长度/高度/厚度、壁厚类），改 PartSpec → 语义校验 → 确定性重算（**0 次 LLM 调用**）→ C1–C5 硬门禁全过且 ≤0.01 mm；目标 10/10；**结果单独计分，不计入两率** | `tests/param_edit_test.py`（§3.6），断言 LLM 调用数 = 0 |
| **A8** | **沙箱 4 要素 + 审批红线 + 双大脑** | 4 要素有单测证据（隔离方式/默认断网/仅写任务临时目录/资源上限；负向测试含 **DNS、localhost、起子进程**）；发布 GitHub/安装软件/产生费用/删除文件四类动作未获批准不执行且有审计日志；**AppContainer Spike 只在 CI Windows runner**；云端与本地大脑均可配置调用（至少一种真实跑通，另一种有接口单测）；**日志脱敏写入测试断言**；仓库内无任何 Key | 单测 + `ais doctor` + `audit/approvals.jsonl` + `git grep` 密钥扫描 |

### 3.1 公开 10 个固定测试零件（`tests/parts/*.json`）

> 单位 mm；「标注尺寸」= PartSpec 里明确给出的名义尺寸（A2 只检查这些）；所有零件均要求：**实体数 = 1**、`is_valid` 为真、脚本含全部参数（可滑杆编辑）。每个零件的文字提示（prompt）用同一条中文自然语言描述（下表「提示语」列），基准测试**只给提示语**，不给 JSON。

| 编号 | 名称 | 提示语（发给 LLM 的文字） | 标注尺寸 / 特征 | 验收测量项（容差 0.01 mm） | 体积解析式（作 sanity，容差 0.5%） |
|---|---|---|---|---|---|
| **P01** | 带孔安装板 | 「做一块 100×60×8 mm 的安装板，四角各一个 Ø6 mm 通孔，孔中心距两边都是 10 mm，四个竖直角做 R5 圆角。」 | 100×60×8；4×Ø6（中心 (10,10)(90,10)(10,50)(90,50)）；R5 | bbox 100/60/8；孔数 4、孔径 6；孔中心距两边 10（±0.01）；实体 1 | `100*60*8 - 4*π*9*8 - (4-π)*25*8` = 48000 − 904.78 − 171.89 ≈ 46,923.3 |
| **P02** | L 形支架 | 「做 L 形支架：底板 80×50×8 mm；在 50 mm 宽的那条边立一块 80×8×52 mm 的竖板（总高 60 mm）。底板上有 2 个 Ø5 mm 通孔，位置在 x=20 和 x=60、y=25；竖板上 2 个 Ø5 mm 通孔，高度 z=35，x=20 和 x=60。」 | 80×50×60；底板厚 8；竖板厚 8；4×Ø5 | bbox 80/50/60；孔数 4、孔径 5；实体 1 | 粗略：`80*50*8 + 80*8*52 - 4*π*2.5²*8`（仅 sanity） |
| **P03** | 圆形法兰 | 「做圆形法兰：外径 Ø120 mm，厚 12 mm；中心 Ø40 mm 通孔；6 个 Ø10 mm 螺栓孔均匀分布在 Ø90 mm 的分度圆上，第一个在 0° 方向。」 | Ø120×12；中心 Ø40；6×Ø10 on PCD Ø90 | bbox 120/120/12；中心孔 40；孔数 6、孔径 10、中心距轴 45；实体 1 | `π*(60²-20²)*12 - 6*π*5²*12` = 120,637.2 − 5,654.9 ≈ 114,982.3 |
| **P04** | 矩形开口外壳 | 「做顶部开口的长方体外壳：外形 120×80×40 mm，壁厚 3 mm（底面也厚 3 mm），底部有 4 个 Ø4 mm 通孔，位置在四角距两边各 10 mm 处。」 | 120×80×40；壁厚 3；4×Ø4（(10,10)(110,10)(10,70)(110,70)） | bbox 120/80/40；孔数 4、孔径 4；实体 1 | `120*80*40 - 114*74*37 - 4*π*4*3` = 384,000 − 312,132 − 150.8 ≈ 71,717.2 |
| **P05** | 阶梯轴 | 「做一根阶梯轴，总长 100 mm：中间一段 Ø20 mm、长 60 mm，两端各一段 Ø12 mm、长 20 mm，同轴。」 | 长 100；Ø20×60；2×Ø12×20 | bbox 100/20/20；实体 1；无孔 | `π*10²*60 + 2*π*6²*20` = 18,849.6 + 4,523.9 ≈ 23,373.5 |
| **P06** | 带四孔圆盘 | 「做圆盘：外径 Ø80 mm，厚 10 mm；中心 Ø20 mm 通孔；4 个 Ø8 mm 通孔均匀分布在 Ø60 mm 分度圆上（0°、90°、180°、270°）。」 | Ø80×10；中心 Ø20；4×Ø8 on PCD Ø60 | bbox 80/80/10；中心孔 20；孔数 4、孔径 8、中心距轴 30；实体 1 | `π*(40²-10²)*10 - 4*π*4²*10` = 47,123.9 − 2,010.6 ≈ 45,113.3 |
| **P07** | 法兰轴套 | 「做带法兰的轴套：管身外径 Ø30 mm、长 40 mm（从底面算总长 40）；一端有法兰，法兰外径 Ø45 mm、厚 6 mm；中心通孔 Ø18 mm 贯穿整个零件。」 | Ø30×40 管身；法兰 Ø45×6；通孔 Ø18 | bbox 45/45/40；孔数 1（Ø18 通孔）；实体 1 | `(π*22.5² - π*9²)*6 + (π*15² - π*9²)*34` = 8,009.5 + 15,388.1 ≈ 23,397.6 |
| **P08** | 带槽桥接块 | 「做桥接块：外形 80×40×20 mm；正中间有一个 20×20 mm 的方形通槽（上下贯穿）；另有 4 个 Ø6 mm 通孔，位置在 (10,10)、(70,10)、(10,30)、(70,30)。」 | 80×40×20；槽 20×20 贯穿；4×Ø6 | bbox 80/40/20；孔数 4、孔径 6；实体 1；槽存在（体积校验） | `80*40*20 - 20*20*20 - 4*π*9*20` = 64,000 − 8,000 − 2,261.9 ≈ 53,738.1 |
| **P09** | 散热底座 | 「做散热底座：底板 60×60×5 mm；底板上表面有 5 片散热鳍片，每片 60 mm（沿 x）×2 mm（沿 y）×20 mm（高），沿 y 方向均匀分布，间距相等，最外侧两片的外侧面与底板边缘留 5 mm。」 | 60×60×5 底板；5 片 60×2×20 鳍片，y 中心 = −20,−10,0,10,20 | bbox 60/60/25；实体 1 | `60*60*5 + 5*(60*2*20)` = 18,000 + 12,000 = 30,000 |
| **P10** | 带沉孔连接板 | 「做连接板：100×50×10 mm；2 个 Ø6.6 mm 通孔，位置在 (25,25) 和 (75,25)；每个孔在上表面有 Ø11 mm、深 4 mm 的沉孔。」 | 100×50×10；2×Ø6.6；2×Ø11 沉孔深 4 | bbox 100/50/10；通孔 2×6.6；沉孔 2×11、深 4；实体 1 | `100*50*10 - 2*(π*3.3²*6 + π*5.5²*4)` = 50,000 − 2*(205.3 + 380.1) = 50,000 − 1,170.8 ≈ 48,829.2 |

**基准规则（含防刷分）**
- 每个零件一次运行只给「提示语」；不得把预期 JSON/坐标喂给 LLM（追问回答由测试夹具按 PartSpec 回答：若 LLM 追问，直接回答其提出问题的对应值，且记录「追问次数」；追问不破坏 first-pass 判定，但修复调用会破坏）。
- **first-pass 成功（一次通过）**：首次生成脚本即通过该零件全部硬门禁检查（无修复调用）。
- **post-repair 成功（修复后通过）**：在 ≤3 次修复内通过全部硬门禁检查；两率必须分别统计并报告；每件记录修复轮次 0–3、每轮失败检查项与 traceback。
- **防刷分（定版）**：**固定模型/温度/提示词版本**（记录模型名与版本、temperature、prompt 版本哈希）；**每件只跑一轮计分**，不跑多轮取最好；**报告必须同时给出原始计数（如 `8/10`）**，不只给百分比。
- **防过拟合**：公开集调参期间不得接触未公开 held-out 集（§3.5）；提示词/断言/示例的修改不得针对未公开集。
- 若某零件因提示语歧义失败，允许**只改提示语**再跑（须在 `PHASE1_BENCHMARK.md` 记录改动与原因；不得改断言或写死脚本；冻结后不得再改）。
- 基准环境：固定模型名与版本（云端或本地大脑均须写明）、temperature=0（若支持）、记录日期与耗时。

### 3.2 尺寸测量的实现（如何保证 0.01 mm）与 5 项自检映射

- 测量对象：回读 `part.step`（不是内存对象）→ 保证测的是“导出的 STEP”本身。
- 包围盒：`import_step(step).bounding_box()` 取 `size.X/Y/Z`（OCCT 精确 B-rep 包围盒）→ **C2**。
- 孔/圆柱：遍历面（`faces().filter_by(GeomType.CYLINDER)`），取半径 ×2 得直径；按轴线方向分组，沿轴向的圆柱视为通孔/沉孔候选；中心取轴线与端面交点 → **C4**。
- 断言：`abs(measured - nominal) <= 0.01`（严格 `<=`，R4/R5 圆角半径同样按 0.01 检查）→ **C3/C4**；**C1** 用 `is_valid()`、实体数/闭合 Solid、STL `is_watertight`；`is_winding_consistent`。
- 体积只作 sanity（0.5% 容差），因为圆角/沉孔解析式易出错；**不作为 A2 的 0.01 mm 判据** → **C2**。
- **C5 最小壁厚**：① **硬门禁（`severity: gate`）只覆盖 PartSpec 声明壁厚**（如壳壁 3 mm、底板厚）：用 C3 同法回读 STEP 直接实测（精确，0.01 mm，`|Δ| ≤ 0.01 mm`）；未声明壁厚则 C5 硬项 `not_applicable`。② **任意形状最小壁厚**用「表面采样 + 沿内法线射线/距离场」近似（默认步长 0.5 mm）→ **只报 `warning`（`status: warning`、`severity: warning`、`approximate: true` 与方法名），不能当合格门、不触发修复、不计入通过率、不得声称精确/工程级**；精确最小壁厚（滚动球/中轴/偏置求交）列为 Phase 3+（`ARCHITECTURE.md` §6.2 写了局限）。
- 5 项自检（C1–C5）硬编码在 `checks/assertions.py`，**不可被配置/提示词关闭**，阈值（0.01 mm 等）不可被 LLM 修改。

### 3.3 安装验证（A4）

在全新目录与全新 venv 中逐条执行 README 命令（Linux；Python 3.12）：
```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e .            # 或 pip install .
cp .env.example .env        # 填入 LLM Key（或默认 mock 模式仅做冒烟）
ais doctor
ais build "做一块 100×60×8 mm 的安装板，四角各一个 Ø6 mm 通孔，孔中心距两边都是 10 mm，四个竖直角做 R5 圆角。"
```
**注意**：本沙盒 `/tmp` 仅 128 MB、`ulimit -f` 512 MiB；README 需提示「若默认 TMPDIR 分区较小，先设置 `TMPDIR` 到大分区」（本环境已实测踩坑）。

### 3.4 FreeCAD 打开 STEP 校验（A3，**三项对账硬标准**；当前状态：⚠️ 待实测）

**A3 对账硬标准（三项全过才算 A3 过）**：① 包围盒差异 **≤0.01 mm**（每个方向）；② 体积相对差异 **≤0.1%**；③ 实体数与 build123d 回读**严格相等**（另要求 `valid == True`、`solids ≥ 1`）。任一项不满足即 A3 不过，不得只报「能打开」。

**现状（2026-12-30，沙盒实测）**：无法在本沙盒完成，原因（已核实）：
1. FreeCAD 26.3 Linux AppImage 767.3 MB > 本环境单文件硬上限 512 MiB（`ulimit -f` 为硬限制、不可提升）；
2. 以 `micromamba` 安装 conda-forge `freecad=26.3`（105 MB 包，求解 315 个依赖、下载完成）在事务阶段失败：`Resource temporarily unavailable`；单线程重试 segfault；
3. 环境无 apt 源 / 非 root；无 `unsquashfs` / `7z`。

**待实测方案（Phase 1 M5 在真实主机或 CI 执行）**：
- 脚本 `scripts/freecad_open_check.FCMacro`：
  ```python
  import FreeCAD, Part, sys
  path = sys.argv[-1]  # 由调用方传入
  shape = Part.Shape()
  shape.read(path)
  solids = shape.Solids
  print("FREECAD_CHECK", path, "solids=", len(solids), "volume=", round(shape.Volume, 3), "valid=", shape.isValid())
  ```
- 调用：`freecadcmd scripts/freecad_open_check.FCMacro -- <file.step>`（FreeCAD 26.3 conda/AppImage 独立安装，不入主依赖）。
- 验收：`solids >= 1` 且 `valid == True`；**三项对账全过**：包围盒差异 ≤0.01 mm（每方向）、体积相对差异 ≤0.1%、实体数严格相等。
- **不作为 Phase 1 在本沙盒的阻塞项**；在 `docs/PROGRESS.md` 中保持「未完成/待实测」，直到真实环境结果回填。

### 3.5 未公开防过拟合零件（held-out set，10 件）隔离存放规范与盲测规则

> **目的**：防过拟合——防止提示词、断言、示例只针对公开 10 件调优。**本节只写隔离与盲测规则；题面不写入本仓库，不提前泄题。**

**隔离存放规范（第二轮评审定版）**
- 10 个未公开零件的定义（提示语 + 期望 PartSpec + 断言/验收测量项）内容放**私有位置**（私有仓或本地隔离区，仅评审方与评测运行器持有密钥/访问权）；**不进公开仓**（不得进入 `ai-design-studio/` 工作区、`tests/parts/`、git 历史、CI 日志、示例、提示词或聊天记录）。
- **公开仓只提交 SHA-256 清单和评测脚本**（`tests/heldout/manifest.sha256` + 评测运行器脚本）；`tests/heldout/README.md` 只写规则，**不含任何题面、编号与答案**。
- **仅评测运行器可读**，开发/调参期（M0–M4 及 M5 公开集调试期）执行方**禁看**；未公开集只在公开集与代码**冻结后**由评测运行器一次性运行。
- **轮换**：一轮结果对外公布后**即轮换新件**（下一轮换一套新的 held-out）；**旧件可公开**（解密/移入公开库存档）。
- 评审方负责核对：公开 10 件与未公开 10 件在零件类型、特征组合（孔/槽/圆角/沉孔/壳体/轴类/阵列）、尺寸量级上覆盖相近但不重复；至少含 2 件壳体/壁厚类零件（用于检验 C5 声明壁厚硬项）。

**盲测规则（含防刷分）**
1. **先冻结再测**：冻结提示词模板（记录版本哈希）、断言规则、示例、模型名/版本与配置（temperature=0），记录 commit hash 后才能跑未公开集；冻结后不得再改任何提示词、断言或代码去「补救」未公开集结果。
2. **同一 harness**：使用与公开集完全相同的 `tests/bench_phase1.py` 流程（只给提示语、追问夹具按该件 PartSpec 回答、真实 LLM 不得 mock），仅把输入目录换成私有隔离路径（仅评测运行器可读）。
3. **一次性运行、每件只跑一轮**：每个未公开零件在冻结版本上**只跑一轮计分**，不挑最好；结果**原样**写入 `docs/PHASE1_BENCHMARK.md` 的「未公开集」小节（用脱敏编号 H01–H10，不写题面细节；FAIL 保留原始错误与 traceback）。
4. **分别报告（原始计数）**：公开集与未公开集的 first-pass rate、post-repair rate 必须分表报告并同时给出**原始计数（如 `8/10`）**，不得合并、不得只报其一；两者差距 >20 个百分点时须在报告中标注「过拟合风险」并说明原因。
5. **违规处理**：如发现公开调参期间接触过未公开集，本次 held-out 结果作废，需由评审方轮换一套新的未公开零件重测。

### 3.6 改参测试（parametric edit test）— **单独计分**

- **计分口径**：改参测试**单独计分**，结果单独列节，**不计入 first-pass / post-repair 两率**；计分对象为「改参后 0 次 LLM 确定性重算且自检仍过」的组数（每件 ≥2 组）。
- **对象**：公开 10 件中通过验收的每个零件（未公开集中通过验收的零件同样适用）。
- **做法**：每个零件挑 ≥2 组有效的 PartSpec 参数修改，至少覆盖 2 类：孔径类（如 `hole_d` 6→8）、长度/高度/厚度类（如 `length` 100→120、`thickness` 8→10）、壁厚类（如壳壁 3→4）；新值必须在 `min..max` 内且不破坏语义校验层几何约束（§3.1.2 S5–S8，例如孔不越出板边、无重叠孔）。
- **执行**：修改 `PartSpec` → 语义校验（§3.1.2）→ 滑杆同款确定性路径重新生成（`build(params)`）→ 重新执行 C1–C5 硬门禁 → 写入新版本目录。**全程 0 次 LLM 调用**（日志断言 0 次）。
- **验收**：改参后定义壁厚等硬门禁与全部受影响断言仍通过，关键尺寸/孔径/孔位偏差 ≤0.01 mm；记录每组改参前后实测值对比；目标 10/10 件全部改参通过，实测结果如实写进 `PHASE1_BENCHMARK.md`。
- **通过标准**：`tests/param_edit_test.py` 退出码 0 且无 LLM 调用；任一失败视为 A7 不通过。

---

## 4. Phase 2 — 图片输入 + 渲染/动画（规划）

**目标**：在 Phase 1 闭环稳定后加入多模态与视觉呈现。
- **图片 → PartSpec（B 类）**：视觉 LLM 抽取尺寸/特征 → PartSpec → 同一 build123d 管线；对无标注图的尺寸采用「估算 + 明确标注为估算」。
- **图片 → A 类网格模型（可选插件）**：仅采用 MIT 权重（TripoSR / TRELLIS）作为可选、不捆绑；Hunyuan3D / SAM 3D / CAD-Recode / Text2CAD 因许可（地域/非商用/自定义）**不入默认分发包**。
- **渲染/动画**：`blender --background` 独立进程（GPL，外挂）；转台 GIF、4 视图（可复用 build123d 导出 SVG/PNG 的方案）；three.js 预览增强（材质/环境光/尺寸标注）。
- **DXF 导出**：`ezdxf`（MIT）；平面轮廓/展开图。
- **出口**：图片→B 类在 5 个样例 ≥3 成功；动画不阻塞主进程；许可证审计通过。

---

## 5. Phase 3 — 多 Agent + 工程能力（规划）

- 按 `ARCHITECTURE.md` §7 逐步启用 10 角色（先 Clarify/Spec/Model/Verify/Repair/Supervisor）。
- 装配体（多零件 + 约束/位置）；工程图 PDF；制造性规则（壁厚/孔边距/拔模/可打印性）；可选 FEA（CalculiX，GPL 外挂或先不纳入）。
- **出口**：多 Agent 权限/超时/防死循环压测（如 100 次随机失败注入无死循环、无预算溢出）；单请求成本 ≤ Phase 1 的 2 倍。

---

## 6. Phase 4 — Local Agent（Windows 本地连接器）（规划）

- 本机连接器（Windows 服务/托盘）：SolidWorks COM（参考/复用 `sw-mcp`、`cadmcp`，MIT，保留声明）、FreeCAD、Blender。
- 安全：默认禁用任意脚本；类型化命令白名单；Job Object 限制；回环/出站 WSS + 设备令牌（DPAPI）；用户逐项授权；操作审计；一键吊销。
- **出口**：安全评审通过；「断开/吊销/审计/无默认脚本执行」有自动化测试或演示证据。

---

## 7. Phase 5 — 云端/协作/生态（规划）

- 可选云端项目同步与协作（默认关闭/自托管优先）；MCP 对外接口；插件体系（引擎适配器、渲染器、检查器）；公开基准（PHASE1_BENCHMARK 持续更新）；社区与文档本地化。

---

## 8. 风险与对策（路线层）

| 风险 | 影响 | 对策 |
|---|---|---|
| LLM 写 build123d 代码错误率高，达不到 8/10 | Phase 1 不达标 | 提供小型 API 速查 + 1–2 示例；严格 JSON；**≤3 次**基于 traceback 的修复（逐轮留痕）；必要时对 10 零件提示语做澄清（记录改动，不改断言） |
| 过拟合公开 10 件（提示词/断言只对公开集有效） | 泛化不足 | **10 件未公开 held-out 隔离存放**、冻结后一次性盲测（§3.5）；调参期不可见；两率分表报告 |
| 最小壁厚近似被误当工程级承诺 | 用户误解风险 | C5 近似项只报 `warning`（`approximate: true`），不作合格门；只有声明壁厚做 0.01 mm 精确比对；C 类需人工复核；Phase 3+ 做精确中轴/滚动球 |
| 钻基准空子（多跑几轮挑最好、只报百分比） | 结果虚高 | 定版防刷分：固定模型/温度/提示词版本；每件只跑一轮计分；必须给原始计数；冻结后不得补救（§3、§3.5） |
| API Key 泄露 / 误触发发布、安装、付费、删除 | 安全与费用损失 | Key 仅存本地（`.env`/系统凭据），不入库不入日志不传沙箱；`ApprovalGate` 四类红线动作必须用户批准并审计（`ARCHITECTURE.md` §13） |
| 云端不可用或用户有隐私顾虑 | 无法使用 LLM | **双大脑**：本地 Ollama / OpenAI-compatible local server 作替代（`ARCHITECTURE.md` §6.1） |
| 尺寸误差 > 0.01 mm（数值/圆整/单位混淆） | A2 失败 | 单位强制 mm；检查脚本参数默认值；用 B-rep 精确测量（非网格）；断言直接定位失败参数 |
| 沙箱隔离不足（本沙盒无 netns/seccomp） | 安全风险 | Phase 1 诚实标注 `sandbox_mode`；沙箱 4 要素逐项可见；审计钩子 + rlimit；生产/CI 用 Docker `--network=none` 加测；文档写明局限 |
| FreeCAD 校验环境缺失 | A3 无法闭环 | 在真实主机/CI 安装 FreeCAD 26.3（conda/AppImage/系统包）后回填；先以 OCCT 回读作过渡证据并明确标注「推断」 |
| build123d 0.15 + nanocct 8 生态较新（其他项目锁 0.10–0.13） | 兼容性 | 固定精确版本；适配器隔离引擎；保留 CadQuery 备用适配器位置 |
| 许可证污染 | 法务风险 | 主仓 Apache-2.0；GPL 只做独立进程；权重只选 MIT/Apache；`THIRD_PARTY_NOTICES.md` |
| 依赖安装体积/临时分区不足 | 安装失败 | README 写明 `TMPDIR` 设置；`pip install` 体积约 100+ MB（nanocct 55 MB + numpy/scipy/ezdxf/threejs-materials 约 90 MB） |

---

## 9. 时间预估（Phase 1，单人/单代理，仅作计划）

| 里程碑 | 预估 |
|---|---|
| M0 骨架 | 0.5 天 |
| M1 引擎适配器（含 C1–C5 断言与壁厚近似） | 1 天 |
| M2 沙箱（4 要素） | 1.5–2 天 |
| M3 单 Agent（Spec-First + 5 项自检 + ≤3 修复 + 审批门禁 + 双大脑） | 2.5–3.5 天 |
| M4 参数编辑/预览/导出（PartSpec 动态面板） | 1–2 天 |
| M5 公开 10 件基准 + 未公开 10 件盲测 + 改参测试 + 文档 + 安装验证 | 1.5–2.5 天 |
| **合计** | **约 8–11.5 个工作日**（不含等待 LLM Key、本地模型环境与 FreeCAD 环境） |
