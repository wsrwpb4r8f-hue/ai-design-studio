# AI Design Studio — 进度（PROGRESS）

> ⚠️ **约定：每次开工先读 `docs/PROGRESS.md`。**
> 本文件是项目的唯一进度真相：**已完成 / 未完成 / 已知问题 / 下一步**。每次工作结束前更新，并写明日期与依据。

---

## 当前状态（2026-12-30 晚）

- **阶段**：Phase 0（调研 / 架构 / 路线 / `PartSpec v1.0` Schema）已完成并评审收口；**Phase 1 M0（仓库地基 + 合规台账 + ApprovalGate）、M1（核心确定性底座）、M3（单 Agent 闭环状态机 + ≤3 次修复 + `repair_log.json` + 中文结构化 Prompt）与 M4（FastAPI 后端 + 动态 PartSpec 参数面板 + 离线 Web 3D 预览 + `ais serve/param/export`）已完成真实代码 + 自动化测试**，在本地分支 **`feat/phase1-m3-m4`** 上提交（`main` 仍停在 Phase 0 定版 `235f2e2`；`feat/phase1-m0-m1` 停在 `49c403f`；**未推送 GitHub**）。
- **Phase 1 M5 准备（2026-12-30 晚，分支 `feat/phase1-m5-prep-10parts`，未推送）**：公开 10 件确定性回归 **10/10 passed（0 LLM calls，非 LLM 基准分）**；改参测试套 **20/20 passed（10 件×2 组，0 LLM calls，C1–C5 硬门禁 ≤0.01 mm，单独计分）**；新增 `eval/run_benchmark.py` held-out 评测器骨架（`--suite public|heldout`、`--heldout-dir` 仅外部私有目录、SHA-256 清单校验、固定模型/温度/prompt 版本记录、每件 1 轮、原始计数两率 + 改参通过率）、`docker/Dockerfile.sandbox` + `docker/README.md`（非 root + `--network=none --read-only`）、`scripts/spike_windows_appcontainer.py`（`JOBOBJECT_EXTENDED_LIMIT_INFORMATION` class 9 / 外层墙钟 / venv 硬链接 ACL 检测 / DNS·localhost·起子进程负向测试；非 Windows 诚实跳过并标「CI Windows runner 专用」）、`scripts/freecad_open_check.FCMacro` + `scripts/freecad_a3_check.py`（A3 三项对账）、`scripts/license_scan.py`（PASS：主依赖闭包 0 个 GPL/AGPL 强传染；8/8 直接依赖与 `THIRD_PARTY_NOTICES.md` 台账一致）、`.github/workflows/ci.yml`（`yaml.safe_load` 0 错误；pytest/schema/license_scan + FreeCAD 26.3 锁版 AppImage 免 FUSE `--appimage-extract` + `QT_QPA_PLATFORM=offscreen` + `actions/cache@v4` 对账 job + Windows AppContainer spike job）。**真实 LLM 基准（需 Key）与 held-out 私有题面（评审方准备）仍未跑，不伪造任何 LLM 基准分。**
- **真实测试结果（2026-12-30，本沙盒）**：`pytest -q` → **173 passed, 0 failed（103.85 s；首次全量 106.77 s）**（原 M0/M1 145 项 + M3 13 项 + M4 11 项 + CLI 4 项；Python 3.12.16 / build123d 0.15.0 / nanocct 8.0.2.2 / trimesh 5.2.6 / pytest 9.2.0）；`docs/schema/validate.py` 自测仍全部通过；前端 `app.js` / `viewer.js` 经 `/workspace/.tools/node22/bin/node --check` 语法校验通过；实时 `uvicorn` 冒烟（127.0.0.1）`/api/health`、`/`、`/static/*`、`/api/projects`、`/api/approvals` 均 200。
- **重要口径（不伪造基准分）**：M3 全部状态机测试使用 **MockLLM（`AIS_LLM_PROVIDER=mock` 脚本化 transport）**，属于**管线测试，不是真实 LLM 基准分**；真实 LLM 冒烟（云端 Key 或本地 Ollama）与公开 10 件基准仍属 M5、待用户配 Key。Web UI 已做 HTTP 静态资源 + `node --check` + 实时服务冒烟，但**本沙盒无浏览器，未做真实浏览器像素级目视验收**。
- **硬要求落盘**：① **Spec-First**（`PartSpec` 先行、正式 JSON Schema Draft 2020-12 + 语义校验层 S1–S12，已落 `ais/spec/`，`schema_errors` + `semantic_validate` + `apply_parameter_edits` 越界/干涉拦截 + `confirm_parameter` 解锁）；② **硬编码 5 项自检 C1–C5**（`ais/checks/assertions.py`，C1 只用 `is_valid` + `shell.is_manifold` + `volume > 0` + STL watertight，**绝不调用 `is_closed`**；C5 声明壁厚精确测量进硬门禁，**C5-approx 射线采样只报 `warning` 且 `approximate: true`、非合格门**）；③ **沙箱 4 要素**（Linux `subprocess + start_new_session + -I` + `rlimit` + `sys.addaudithook` + 清空环境变量；Windows AppContainer + Job Object 仅骨架并诚实标「待 CI Windows runner 验证」）+ **ApprovalGate 四类红线** + **双大脑 `LLMClient`**（严格 JSON 修复计数 `json_repair_attempts`、日志/请求头脱敏断言）；④ **单 Agent 闭环**（`MAX_REPAIR=3`、`MAX_LLM_CALLS=8`，3 轮后仍失败 → `NEEDS_HUMAN` 且保留上一可用版本，绝不静默重试/放宽断言）。
- **代码**：`ais/`（`spec/ engines/ checks/ sandbox/ approval/ llm/ pipeline/ storage/ web/` + `server.py` + `config.py` + `cli.py`）、`tests/`（unit + 3 个参考零件 + 夹具）、`pyproject.toml`、`THIRD_PARTY_NOTICES.md`。
- **Git**：本地仓库（`main` 停在 `235f2e2`；开发分支 `feat/phase1-m3-m4` 由 `feat/phase1-m0-m1` 派生；无 remote，**未推送 GitHub**）。
- **下一步权限**：M5 待继续（公开 10 件真实 LLM 基准 + 私有 held-out 10 件盲测 + 改参测试计分 + `docs/PHASE1_BENCHMARK.md` + README 干净 venv 安装验证）；M2 余项（Windows AppContainer CI-only Spike、内核级断网档位）；真实 LLM 冒烟需用户配云端 Key 或本地 Ollama；涉及发 GitHub、装软件（含 `jsonschema`/FreeCAD/three.js 下载）、费用、删文件的动作仍先经宝宝批准。

---

## 已完成（Done）

### 2026-12-30 晚 · Phase 1 M5 准备：公开 10 件确定性回归 + 改参测试 + held-out 评测器骨架 + 内核沙箱/FreeCAD CI 脚本 + 许可证扫描（分支 `feat/phase1-m5-prep-10parts`，未推送）

**原始计数（全部实测）**：
- 公开 10 件确定性回归：**10/10 passed**（P01–P10；0 LLM calls；每件沙箱构建 → STEP/STL L5 校验 → B-rep 回读 → C1–C5 硬门禁全过，C3/C4/C5 误差 ≤0.01 mm；`is_closed` 零引用）。**明确：这是手写参考脚本的确定性管线回归，不是真实 LLM 基准分。**
- 改参测试（单独计分）：**20/20 passed**（10 件 × 2 组 = 20 组；0 LLM calls，`LLMClient.chat/generate_json` 被 monkeypatch 禁止调用仍全绿；改参先过结构 + S1–S12 语义校验再进沙箱；C1–C5 ≤0.01 mm）。
- 全量 `pytest -q`：**222 passed, 0 failed（253.75 s；原 173 项 + 新增 49 项：公开 10 件 22 + 改参 4 + 评测器/CI·许可证/FreeCAD 23）**；`docs/schema/validate.py` 全部通过；`yaml.safe_load(.github/workflows/ci.yml)` 零错误；`python scripts/license_scan.py` → **PASS**（GPL/AGPL 强传染 0 个；直接依赖台账覆盖 8/8；主依赖闭包 72 组件）。
- `eval/run_benchmark.py --suite public --dry-run` 退出 0（记录 model/temperature=0.0/prompt_version=m5-v1/10 个 prompt SHA-256）；`--suite public --skip-llm` → param_edits **20/20 passed (llm_calls=0)**，llm_suite skipped。

- [x] **公开 10 件基准件 P01–P10**：保留 P01–P03；新增 P04（矩形开口外壳，声明壁厚 3 mm → C5 硬门禁实测 3.000）、P05（阶梯轴，沿 X，总长 100 = Ø20×60 + 2×Ø12×20，C2 sanity）、P06（带四孔圆盘 Ø80×10 + Ø20 中心孔 + 4×Ø8@PCD60）、P07（法兰轴套 Ø30×40 + Ø45×6 法兰 + Ø18 通孔，C2 sanity）、P08（带槽桥接块 80×40×20 + 20×20 方形通槽 + 4×Ø6，解析体积 53,738.1）、P09（散热底座 60×60×5 + 5 片 60×2×20 鳍片，解析体积 30,000）、P10（带沉孔连接板 100×50×10 + 2×Ø6.6 通孔 + Ø11 深 4 沉孔）。全部走完整沙箱 → `build123d 0.15.0` → STEP/STL → 回读 B-rep → C1–C5；`tests/parts/prompts.json`（`m5-v1` 公开提示语）与 `tests/parts/README.md` 同步。
- [x] **核心断言的最小扩展（不降低原有严格度）**：`ais/checks/assertions.py` 的 `expected_bbox` 现按 `cylinder/tube` 的 axis 与多段外径、以及 `box_array` 叠放计算包络（支持 P05 轴沿 X、P07 法兰最大外径、P09 底板+鳍片总高）；`check_c3` 的圆柱特征直径与“实测凸台直径中最接近名义值者”比对（多台阶轴/法兰轴套可测，单凸台行为不变）；P05/P07/P04 无解析体积时走 C2 STEP-vs-model sanity（≤1e-6）。P01–P03 与既有 173 项测试行为不变。
- [x] **改参测试套 `eval/param_edits.py` + `tests/unit/test_param_edit_suite.py` + `tests/parts/param_edits.json`**：每件 ≥2 组（共 20 组，覆盖孔径/长度/厚度/直径/壁厚/沉孔/槽/鳍片），CLI `python eval/param_edits.py` 独立输出原始计数 `PARAM_EDIT_SUITE: 20/20 passed`；pytest 打印 `PARAM_EDIT_TEST: 20/20 passed` 并断言 `raw_count == "20/20 passed"`、`llm_calls == 0`、每组 `max_delta_mm <= 0.01`。
- [x] **Held-out 评测运行器骨架 `eval/run_benchmark.py`（不含任何私有 held-out 题面）**：`--suite public|heldout`、`--heldout-dir`（必须在仓库外私有目录，否则 `HELDOUT_DIR_NOT_PRIVATE`）、`--manifest`（默认 `tests/heldout/manifest.sha256`，空清单拒绝 `HELDOUT_MANIFEST_EMPTY`）、逐文件 SHA-256 校验（缺文件/篡改/路径逃逸均拒绝）、`load_suite` 拒绝未被 manifest 覆盖的 part 文件；固定模型 / `temperature=0.0`（否则 `TEMPERATURE_NOT_FIXED`）/ `mock` provider 拒绝（`MOCK_PROVIDER_REFUSED`）/ `prompt_version` + prompt SHA-256 + 模板哈希记录；每件仅 1 轮不挑最好；分别输出 first-pass 原始计数、post-repair（≤3 次）原始计数、改参通过率原始计数（`--skip-llm` 只跑 0-LLM 改参计分）；`--dry-run` 不执行、不伪造任何分数。`tests/heldout/README.md` 只写隔离/冻结/轮换规则，`tests/heldout/manifest.sha256` 为无条目模板（评审方准备私有 10 件后填充）。
- [x] **内核级沙箱与 FreeCAD CI**：`docker/Dockerfile.sandbox`（`USER 10001:10001` 非 root + 固定引擎依赖 + `ENTRYPOINT python -I -B /app/ais/sandbox/runner.py`）+ `docker/README.md` 参考命令（`--network=none --read-only --user 10001:10001 --cap-drop=ALL --no-new-privileges --memory --cpus --pids-limit --ulimit`）；`scripts/spike_windows_appcontainer.py`（严格 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION` class 9 / `TerminateJobObject` 外层墙钟 / venv 硬链接检测 `detect_venv_hardlinks`（nlink>1 先报再决定 ACL，RX only）/ DNS·localhost v4/v6·起子进程负向测试；非 Windows 诚实退出 status=skipped 并标「CI Windows runner 专用」；Windows 非 CI 拒绝运行）；`scripts/freecad_open_check.FCMacro` + `scripts/freecad_a3_check.py`（A3 三项：bbox 每轴 ≤0.01 mm、体积相对差 ≤0.1%、实体数严格相等 + valid）；`.github/workflows/ci.yml`（pytest + `docs/schema/validate.py` + `scripts/license_scan.py` job；FreeCAD 26.3 官方 AppImage 锁 SHA-256 `e2028091b1e4168ce75f62f49e9a6694932f7865911a712efed1368ee96c39b2` + 免 FUSE `--appimage-extract` + `QT_QPA_PLATFORM=offscreen` + `actions/cache@v4` 对账 job；Windows `windows-latest` AppContainer spike job；`permissions: contents: read`，无推送/部署）。本沙盒无 Docker/FreeCAD/Windows，未实际执行这些 CI 步骤（诚实标「待 CI 回填」）。
- [x] **许可证扫描与 SBOM `scripts/license_scan.py`**：解析 `pyproject.toml` 直接依赖 + `importlib.metadata` 依赖闭包（72 组件），校验 ① 主依赖闭包零 GPL/AGPL 强传染（LGPL 仅允许带 OCCT Exception / 外部进程说明）；② `THIRD_PARTY_NOTICES.md` §2 运行依赖台账与直接依赖一致（8/8），§1 出处台账全部宽松许可；输出 SBOM JSON（`--json`）与原始计数摘要；`LICENSE_SCAN: PASS`。`THIRD_PARTY_NOTICES.md` 新增 §2.2 记录 M5-prep CI pin 与无新依赖。
- [x] **测试**：`tests/unit/test_public_10_parts.py`（10 件回归 + 规格/提示语/脚本参数覆盖 + `is_closed` AST 断言 + 改参静态校验）、`tests/unit/test_param_edit_suite.py`（20/20）、`tests/unit/test_eval_runner.py`（manifest 隔离/篡改/缺失/逃逸、mock/温度/Key 拒绝、无 Key 泄漏、raw count）、`tests/unit/test_ci_and_scripts.py`（CI YAML、Dockerfile、spike、FreeCAD A3、license_scan 正负例）。

### 2026-12-30 · Phase 1 M3 + M4 真实代码与自动化测试（分支 `feat/phase1-m3-m4`，未推送）

**真实测试数**：`pytest -q` → **173 passed, 0 failed（103.85 s；首次全量 106.77 s）**（原 145 + M3 新增 13 + M4 新增 11 + CLI 新增 4）；`docs/schema/validate.py` 自测全部通过；`node --check` 对 `ais/web/app.js` / `viewer.js` 通过；`uvicorn` 实时冒烟（127.0.0.1）200。
**口径**：M3/M4 的 LLM 响应全部来自 **MockLLM 脚本化 transport**（`AIS_LLM_PROVIDER=mock`），属**管线测试，不是真实 LLM 基准分**；几何 / 沙箱 / STEP/STL / B-rep 测量 / C1–C5 是真实 build123d 0.15.0 执行。

- [x] **M3-1 单 Agent 闭环编排器 `ais/pipeline/agent.py`（`SingleAgentOrchestrator`）**：状态机 `IDLE → CLARIFYING → SPEC_READY → GENERATED → EXECUTED → CHECKED → PREVIEW_READY`（+ `REPAIRING → GENERATED` 循环、`NEEDS_HUMAN`、`SPEC_INVALID`、`AWAITING_APPROVAL` 枚举），逐次转换写入 `state_history`（`from/to/reason/ts`）并落盘 `project.json → agent`。
  - **Spec-First 门禁**：Clarify/Spec 返回的 `spec` 必须过 `validate_spec()`（结构层 + S1–S12）且 `blocks_codegen=false`，否则停在 `CLARIFYING`（≤3 问，带 `suggested_value/unit`；`critical ai_default` 未确认自动从 `open_questions` 推导追问）或 `SPEC_INVALID`，**绝不调用 CodeGen LLM**；用户 `confirm()` 后 `confirm_parameter` 转 `source=user, confirmed=true` 并 `resolved` 问题，解锁 `SPEC_READY` 继续生成。
  - **修复循环**：`MAX_REPAIR=3`、`MAX_LLM_CALLS=8`（每请求；`_count_llm_call` 超限抛 `LLMBudgetExceeded`，`code=LLM_BUDGET_EXCEEDED`）；每轮只传硬门禁失败项 `failed[]`（warning 不传）+ ≤20 行 `traceback_excerpt`（去 nanobind 噪音、脱敏 `sk-`/`Authorization`/`api_key` 样式串）；第 3 轮修复后仍不通过 → `NEEDS_HUMAN`（断言 `repair_rounds==3`、不再调用 LLM、保留上一可用版本，不静默重试/不放宽断言）。
  - **JSON 契约层**：每个调用点严格 JSON 解析失败/传输失败重试 1 次（连续 2 次 → `LLM_CONTRACT_ERROR`），每次调用都记 `contract_records`（`json_repair_attempts`、`parse_ok`、`repairs_applied`、脱敏头），汇总 `json_repair_attempts` 进结果与 `version_meta.json`。
  - **`repair_log.json`（`versions/v{n}/repair_log.json`）**：每轮记录 `round`、`failed[]`、`failure_reason`、`error_code`、`traceback_excerpt`、`script_sha256_before/after`、`measurement_before/after`（bbox/volume/holes）、`passed_after`、`fix_summary`，并带 `rounds[]` 完整历史（最终失败版本保留 3 轮全记录）。
  - **0-LLM 改参 `edit_params(project_id, edits)`**：基于 `current_version` 的 spec/script → `recompute_with_edits`（越界/干涉 `SpecEditError` 在进沙箱前抛出）→ 沙箱重跑 → C1–C5 → 新版本（`outcome=param_edit`、`source=param_edit`、`llm_calls=0`、`edits_applied`）；失败不改 `current_version/last_good_version`。
- [x] **M3-2 中文结构化 Prompt `ais/llm/prompts.py`**：`CLARIFY_AND_SPEC_PROMPT`（内嵌 PartSpec v1.0 规则摘要：强制 `source: user|ai_default`、`criticality: critical|secondary`、`open_questions` 门禁、追问 ≤3 带建议值）、`GENERATE_SCRIPT_PROMPT`（build123d 0.15.0 小抄 + 顶部 `PARAMS` + `def build(params):` + 禁止 `export_step/open/os/is_closed`/dunder/8 KB）、`REPAIR_PROMPT`（只传 `failed[]` + ≤20 行 `traceback_excerpt`）；`PROMPT_VERSION="m3-v1"`、`prompt_hashes()` 固定版本哈希；`traceback_excerpt()`/`sanitize_failed()` 过滤 warning 与敏感串。
- [x] **M3-3 项目历史与归档 `ais/storage/project_store.py` 扩展**：`create_project/list_projects/update_project/write_spec/read_spec/next_version(基于 latest_version)`；`save_version(..., repair_log, version_meta, advance_current)` 完整落盘 `project.json`、根 `spec.json`、`versions/v{n}/{spec.json, script.py, part.step, part.stl, measure.json, check.json, repair_log.json, version_meta.json}`；失败尝试也保留（`advance_current=False`，`current_version/last_good_version` 指向最后可用版本）；`list_version_meta`、`version_view`（单版本只读回退查看）、白名单 `artifact_path`（边界校验）。仍**无 delete 方法**（删除只能过 ApprovalGate）。
- [x] **M3-4 M3 测试 `tests/unit/test_agent_orchestrator.py`（13 项，MockLLM 管线测试）**：缺关键尺寸 → `CLARIFYING`（≤3 问；5 问输入被截断为 3）→ `confirm` → `first_pass`、`repair_rounds=0`、CodeGen 在确认前零调用、全产物落盘；首轮故意产错（**语法错 `SYNTAX_ERROR` / 尺寸超差 `C2`（厚度 16 vs 8）/ 孔径错 `C4`（Ø12 vs Ø6）**）→ 第 2 轮修复通过（`post_repair`、`repair_rounds=1`、`repair_log.json` 留痕、测量 before/after 对比、状态机完整路径断言）；连续 4 轮失败（先有好版本 v1 再失败）→ 精准 `NEEDS_HUMAN`（`repair_rounds==3`、`llm_calls==5`、v1 仍为 current/last_good、三版本 repair_log 3 轮齐全）；LLM 调用超 `MAX_LLM_CALLS=8` → `LLMBudgetExceeded(code=LLM_BUDGET_EXCEEDED)` 且恰好 8 次调用；JSON 围栏修复 `json_repair_attempts==1`（`strip_code_fence`）+ 云端 Key 不进日志/结果/合约记录/磁盘任何文件；Prompt 契约 / 20 行 traceback 截断 / 脱敏 / 只传 gate 失败项断言。
- [x] **M4-1 FastAPI 服务 `ais/server.py`（默认仅 `127.0.0.1`，零硬编码 Key）**：`create_app(settings/client/sandbox_config 可注入)`；路由：`GET /api/health`（版本、引擎 build123d 0.15.0、沙箱 4 要素、双大脑 `mode/provider/base_url/model/key_configured`，**无 api_key 字段**）、`GET/POST /api/projects`、`GET /api/projects/{id}`、`GET /api/projects/{id}/versions`、`GET /api/projects/{id}/versions/{v}`（回退查看）、`POST /api/projects/{id}/generate`、`POST /api/projects/{id}/confirm`、`POST /api/projects/{id}/params`（0-LLM；非法值/越界/干涉 400，`detail.code=INVALID_PARAMETER_EDIT` + `error_codes`，**进沙箱前拒绝**）、`GET /api/projects/{id}/versions/{v}/artifacts/{kind}`（白名单：`step/stl/measure/check/repair_log/spec/script/meta`；`{kind:path}` + 白名单 + 版本目录边界校验，路径穿越 400/404/422）、`GET /api/approvals`（只读读 `data/audit/approvals.jsonl` 输出仍 pending 的红线请求，不写任何文件）；`/` 与 `/static/*` 托管 `ais/web/` 静态资源。
- [x] **M4-2 极简中文 Web 工作台 `ais/web/`（零 Node 构建、零外部 CDN/字体、断网可用）**：
  - 三栏深色 CAD 工作台 `index.html` + `styles.css` + `app.js` + `viewer.js`；左栏项目列表 / 版本历史（点击回退查看）/ STEP·STL 下载与 measure/check/repair_log/spec 下载；中栏 3D 预览；右栏文字设计输入、追问确认区（≤3 问带建议值输入框 → `/confirm`）、**完全由 `PartSpec.parameters` 动态渲染**的参数面板（滑杆+数字输入，`user`/`ai_default`、`critical`/`secondary`、未确认徽标；改参提交 `/params` 0-LLM）、C1–C5 自检表（`gate/warning` 徽标，`C5-approx` 明标 `warning` + `approximate: true` + 说明「只报 warning、非合格门」）、`repair_log.json` 折叠面板（逐轮失败项/原因/错误码/sha before→after/测量对比/traceback/原始 JSON）。
  - **3D 预览**：`viewer.js` 自研零依赖离线渲染器——二进制/ASCII STL 解析、原生 WebGL 平面着色（双方向光+边缘光）、地面网格、XYZ 三色坐标轴、拖拽旋转/滚轮缩放/双击重置/自动适配包围盒/线框切换，WebGL 不可用时 Canvas 2D 软渲染兜底。**未引入任何外网 CDN**；`ais/web/vendor/README.md` 写清 three.js vendored 挂点（`window.AIS_USE_THREE_RENDERER`，未下载 three.js，未捆绑代码）。
- [x] **M4-3 CLI 补全 `ais/cli.py`**：新增 `ais serve [--host 127.0.0.1 --port 8000 --data-dir]`（默认只绑 loopback，非 loopback 打警告）、`ais param <project> name=value ...`（0-LLM，输出 JSON 摘要，非法改参 exit 2）、`ais export <project> [--version N] [--format step,stl] [--out DIR]`（复制并用 `Build123dAdapter.validate` 做 L5 校验：STEP 头/回读实体有效、STL 水密/绕向一致/体积>0）；`ais doctor` 保持兼容。
- [x] **M4-4 M4 测试 `tests/unit/test_server_api.py`（11 项）+ `tests/unit/test_cli_m3m4.py`（4 项）**：`TestClient` 端到端覆盖全部路由——health 不泄 Key、项目 CRUD/400/404/409/422、`generate → CLARIFYING → confirm → PREVIEW_READY(first_pass)`、`/params` 0-LLM（`hole_d 6→8` 实测 Ø8.00、`length 100→120` 实测 bbox X=120.00；`transport.calls` 计数不变）、非法改参 400 且不产生新版本目录、STEP/STL/measure/check/repair_log/spec/meta/script 下载内容校验、路径穿越 400/404/422、预算超限 429 `LLM_BUDGET_EXCEEDED`、NEEDS_HUMAN 失败版本无 STL → 404、无 Key 报 `LLM_CONFIG_ERROR` 且不触网、`/api/approvals` 只读只列 pending；静态 UI 检查（无 `http(s)://`/CDN、`spec.parameters.forEach` 动态渲染、无硬编码零件字段）；`node --check` 校验 `app.js`/`viewer.js` 语法；CLI `serve` 默认 127.0.0.1、`param` 0-LLM 与非法改参 exit 2、`export` L5 通过与错误码。
- [x] **文档/台账**：`THIRD_PARTY_NOTICES.md` §2.1 记录 M4 前端为原创代码、未捆绑任何第三方 JS / three.js；`docs/PROGRESS.md` 本记录。

### 2026-12-30 · Phase 1 M0 + M1 真实代码与自动化测试（分支 `feat/phase1-m0-m1`）

**真实测试数**：`pytest -q` → **145 passed, 0 failed（51.13 s）**（`tests/unit/` 9 个文件；`docs/schema/validate.py` 自测同步复跑通过）。

- [x] **M0-1 包结构与工程地基**：`pyproject.toml`（Python ≥3.12、build123d 0.15.*/nanocct 8.0.*/trimesh 5.2/fastapi/pydantic/pytest、入口脚本 `ais = ais.cli:main`）；`ais/` 按 `docs/ARCHITECTURE.md` §11 建 `spec/ engines/ checks/ sandbox/ approval/ llm/ pipeline/ storage/` + `config.py`（`.env` 读取、阈值、双大脑配置、审计路径）+ `cli.py`（`ais doctor` 打印引擎/双大脑是否已配 Key（不打印 Key）/沙箱 4 要素/四类审批红线，退出码 0）。
- [x] **M0-2 移植出处台账**：`THIRD_PARTY_NOTICES.md` 逐项记录 `jdilla1277/agentcad`（Apache-2.0）、`pzfreo/build123d-mcp`（Apache-2.0）、`earthtojake/text-to-cad`（MIT）的源仓、许可、借鉴范围（工作流契约 / 工具切分与圆柱面孔识别 / Code-as-CAD 校验思路）与我们的改动；明确声明 **M0/M1 未复制原文代码，仅移植设计契约与几何算法思路**（若后续移植须在文件头保留原版权声明）；并列出 OCCT（LGPL-2.1 + exception）、nanocct、build123d、trimesh、numpy、scipy、ezdxf、fastapi/uvicorn/pydantic、pytest 许可。
- [x] **M0-3 人工审批红线 `ApprovalGate`**：`ais/approval/gate.py` 覆盖 `publish_github` / `install_software` / `spend_money` / `delete_file`；`request/guard` 一律 `pending` 且**不产生任何副作用**；`approve/reject` 后只有 `execute` 才运行处理器；每次 request/decision/blocked/executed 均追加写 `data/audit/approvals.jsonl`（含 `payload_sha256`、决定人、决定来源）；未知动作默认拒绝（`UnknownActionError`）。测试：四类动作逐个验证 pending 无副作用、拒绝/未批执行被拒并审计、批准后仅执行一次、审计 JSONL 可读。
- [x] **M0-4 存储底座**：`ais/storage/project_store.py`（目录 + JSON，版本目录 `versions/v{n}/`，保留旧版本，**无 delete 方法** → 删除只能走审批红线）。
- [x] **M1-1 `ais/spec/`**：`schema.py`（载入 `docs/schema/part_spec.v1.schema.json`，有 `jsonschema` 时用官方 `Draft202012Validator`，本沙盒无该库则用内置轻量 2020-12 子集校验器并如实标注）；`semantic.py`（S1–S12 全部规则，输出 `SemanticIssue[] + blocks_codegen`）；`editing.py`（`validate_spec` / `ensure_codegen_ready` / `confirm_parameter` 把 `critical ai_default` 转 `source=user, confirmed=true` 并置问题 `resolved` 解锁 / `apply_parameter_edits` 写回 `PartSpec` 并校验越界 `VALUE_OUT_OF_RANGE` 与几何干涉 `HOLE_OUT_OF_BOUNDS`/`HOLE_OVERLAP`/`FILLET_TOO_LARGE`）。测试：结构正/负例 15 条、S1–S12 每条正负例、确认流转、改参越界/干涉在启动沙箱前拦截。
- [x] **M1-2 `ais/engines/build123d_adapter.py`（`Build123dAdapter`）**：精确针对 `build123d 0.15.0 + nanocct 8.0.2.2`；**实体有效性/封闭性只用 `solid.is_valid` + `shell.is_manifold` + `solid.volume > 0`**（源码 AST 测试断言 `is_closed` 零引用）；`build` 走沙箱并导出 `ISO-10303-21;` STEP 与水密 STL；`measure(step_path)` 回读 STEP：实体数/有效性/流形/体积/面积/包围盒、**圆柱面合并**（`ais/engines/cylinders.py` 按归一化 `(kind, diameter, axis_dir, axis_point)` 合并 OCCT 拆开的半圆面，法向·径向点积 `<0` 判孔、`>0` 判凸台；真实几何用例：两半缺口块 fuse 后 2 个半圆柱面合并成 1 个 Ø6 孔，coverage=1.000；沉孔由同轴两级圆柱自动组装 Ø11 深 4）；声明壁厚精确测量（轴向对齐平面/径向面，供 C5 硬门禁）；`validate` STEP/STL/DXF；`param_schema` 静态解析 `PARAMS`（不执行代码）；`render_preview` 返回 False。
- [x] **M1-3 `ais/checks/` 硬编码 C1–C5**（`assertions.py` + `wall_thickness.py` + `analytic.py`）：
  - **C1**（gate）`is_valid` + `is_manifold` + `volume>0` + STL `is_watertight` + `is_winding_consistent` + 面数>0 + 实体数=1；**不调用 `is_closed`**。
  - **C2**（gate）包围盒三向 ≤0.01 mm；体积有解析式时 ≤0.5%，否则 STEP 回读 vs 建模对象 ≤1e-6（sanity）。
  - **C3**（gate）关键尺寸 B-rep 实测（包围盒三向、圆角半径、管/圆柱外径）偏差 **≤0.01 mm**（严格 `<=`）。
  - **C4**（gate）孔数量/孔径/孔位/轴线（含沉孔径与深度），合并半圆面后比对，偏差 **≤0.01 mm**。
  - **C5**（gate）**声明壁厚**（`wall_thickness` 参数）在 B-rep 上精确测量 ≤0.01 mm；未声明 → `not_applicable`（不阻塞）。
  - **C5-approx**（**warning only**，`severity: warning`、`approximate: true`、`method: "raycast-sampling@0.5mm"`）纯 NumPy 射线-三角相交近似最小壁厚（沙盒无 `rtree`，trimesh 自带 ray 模块不可用，已如实注明局限）；**即使 < `min_wall` 约束也只报 warning、不作合格门、不触发修复、不计入通过率**（测试：min_wall=20 的外壳仍全硬门禁通过）。
- [x] **M1-4 `ais/sandbox/` OS 隔离底座**：
  - Linux `subprocess.Popen(start_new_session=True)` + `python -I -B` + `preexec_fn` `rlimit`（AS/CPU/FSIZE/NOFILE/NPROC，CPU 硬上限 = 软上限+5 保证 SIGXCPU 先到）+ 父进程墙钟超时 `os.killpg(SIGKILL)` + 独立 `tempfile.mkdtemp()` 任务 workdir（cwd/HOME/TMPDIR/TEMP）+ **清空环境变量**（固定 allow-list，API Key 绝不下传；断言子进程 env 无 KEY/TOKEN/SECRET）。
  - 子进程 `runner.py`：`sys.addaudithook` 拦 socket/DNS 全部 audit 事件（`EXEC_NETWORK_BLOCKED`，含 localhost 回环）、subprocess/exec/fork（`EXEC_SUBPROCESS_BLOCKED`）、workdir 之外写与允许根之外读（`EXEC_FS_BLOCKED`）；受限 builtins（无 open/eval/exec/getattr；`import socket` 仅放行以便 audit hook 以 `EXEC_NETWORK_BLOCKED` 拒绝一切实际网络操作；`open` 仅保留 workdir 内受限替代）；导入白名单；**L0 静态检查**（AST：禁 `os/subprocess/ctypes...`、禁 dunder、禁 `open/eval/exec/getattr/__import__`、禁 build123d 导出 API 由 runner 在工作目录内自行导出、脚本 ≤8 KB、必须含 `PARAMS` 与 `build(params)`）。
  - 测试：联网/`socket.create_connection` → `EXEC_NETWORK_BLOCKED`；DNS `getaddrinfo` → `EXEC_NETWORK_BLOCKED`；`127.0.0.1` 回环 → `EXEC_NETWORK_BLOCKED`；`import os; os.system` / `import subprocess` → `IMPORT_BLOCKED`（不启动子进程）；workdir 外写/读（runner 直测）→ `EXEC_FS_BLOCKED` 且文件未被写入；workdir 内写允许；`while True` → `EXEC_CPU_LIMIT`（~2 s）；`time.sleep(999)` → `EXEC_TIMEOUT`（~2.5 s 进程组强杀）；分配 2 GB → `EXEC_MEMORY_LIMIT`；`fsize` rlimit 经 `preexec_fn` 生效（5 MB 写入被限到 ≤1 MB）；正常 P01 构建成功导出 STEP/STL 且 workdir 已清理；子进程环境无 Key。
  - Windows：`ais/sandbox/windows.py` 为 `AppContainer + Job Object` **骨架**，注释写明 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION` class 9、内存/作业时间/活动进程=1、墙钟由父进程外部 `TerminateJobObject`、venv 在用户目录时给包 SID 授「只读+执行」ACL、TEMP/缓存重定向到 workdir、DNS/localhost/起子进程三项负向测试；`describe()` 与错误信息**诚实标注「待 CI Windows runner spike 验证」**，`run()` 抛 `WindowsSandboxPendingError` 不执行任何代码。
- [x] **M1-5 `ais/llm/` 双大脑契约底座（零伪造基准分）**：`LLMClient`（cloud/local 同走 OpenAI-compatible `/chat/completions`；local 默认 `http://127.0.0.1:11434/v1` 且 Key 可空；mock 仅单测）；`json_extract.py` 严格 JSON + 确定性修复（去代码围栏、截取首个平衡 JSON、去尾逗号、Python 字面量、单引号）并**显式计数 `json_repair_attempts`**；`redact.py` 日志过滤器 + 请求头只记 `name → sha256:<8位>`；测试断言：围栏 JSON 计 1 次、围栏+尾逗号计 2 次、解析失败记录 `parse_ok=false`；日志/异常/契约记录中**不出现 API Key 明文与 Authorization 头值**，但出现头名与哈希前缀；`LLMConfig.safe_dict()` 无 Key。
- [x] **M1-6 0-LLM 改参重算闭环**（`ais/pipeline/parametric.py`）：`run_part`（spec 双校验+`blocks_codegen` 门禁 → 沙箱构建 → STEP/STL L5 校验 → B-rep 测量 → C1–C5）与 `recompute_with_edits`（写回 PartSpec → 语义校验越界/干涉 → 确定性重跑，全程 0 次 LLM 调用，测试 monkeypatch `LLMClient` 断言未被调用）。
- [x] **M1 验收——3 个真实基准件走通完整闭环（明确声明：管线确定性回归测试，不是 LLM 基准分）**：`tests/parts/P01.json`（= 官方正例）、`P02.json`、`P03.json` + 手写参考脚本 `tests/parts/scripts/P01.py/P02.py/P03.py`（`tests/parts/README.md` 说明用途）。结果：P01/P02/P03 全部 `passed=True`，C1–C4 全过且最大偏差 ≤0.01 mm，C5 `not_applicable`、C5-approx 仅 warning；P01 4×Ø6+R5 四圆角、P02 4×Ø5（z 轴 2 + y 轴 2）、P03 Ø40 中心孔+6×Ø10@PCD90（合并后 7 孔）全部被 B-rep 回读识别；改参 0-LLM 重算：P01 `hole_d 6→8`（实测 Ø8.00）、`length 100→120`（bbox X=120.00）；P02 `hole_d 5→6`；P03 `bolt_pcd 90→96`（中心距轴 48.00）、`thickness 12→16`（bbox Z=16.00）全部硬门禁通过；外壳夹具（P04 类）验证 **C5 声明壁厚** `wall_thickness=3` 实测 3.000 通过、规格写 4 而模型 3 时 C5 硬门禁失败；`wall_thickness` 无声明时不阻塞；非法改参（`hole_inset=30`、`hole_d=999`）与未确认 `critical ai_default` 均在**启动沙箱前**被拦截。

### 2026-12-30 · 第二轮评审收口：`PartSpec v1.0` 正式 Schema + 语义校验 + 评审门禁定版

- [x] **1. 正式 JSON Schema（不是示例 JSON）**：新建 `docs/schema/part_spec.v1.schema.json`（JSON Schema **Draft 2020-12**）：
  - 全层级 `additionalProperties: false`、完整 `required` 与 `enum`/`const`/`pattern`；`features` 用 `oneOf` 分派 8 种闭合特征对象（box/cylinder/tube/through_hole/counterbored_hole/through_slot/corner_fillet/box_array）；
  - `parameters` 只放几何参数，每项含 `name/value/unit/min/max/description/source/confirmed/criticality`，**`unit: "mm" | "deg"`（不写死 mm）**；
  - 独立的 `constraints` 段（`id/kind/value/unit/source/confirmed`，`kind: min_wall | max_aspect_ratio | clearance`，单位由 `if/then` 绑定）；
  - `features.params` 为**键值对象（ValueRef：`{"param": ...}` 或 `{"literal": ...}`）**，不再是字符串列表；`positions` 为结构化 `oneOf`（`corners` / `polar_array` / `explicit_xy` / `linear_array`），不再是 `"corners@hole_inset"` 自由字符串；
  - `ai_default` 分级与门禁：`critical` 的 `ai_default` 未确认必须进 `open_questions`（`blocking: true, status: open`）并阻塞代码生成，用户确认后转 `confirmed: true` / `source: user`；`secondary` 可直接用默认但需留痕；
  - 正例 `docs/schema/examples/mounting_plate.v1.json` + 校验脚本 `docs/schema/validate.py`（结构层 + 语义层 + 27 项正/负例自测；本沙盒未安装 `jsonschema`，脚本内置轻量 2020-12 子集校验器并如实标明，有官方库时自动切换）。
- [x] **2. 语义校验层规范**：`docs/ARCHITECTURE.md` §3.1.2 列出 JSON Schema 查不了的规则 S1–S12：id 唯一、引用存在、单位一致、数值在 `min..max` 内、`hole_d < width`、`2*hole_inset + hole_d <= min(length,width)`、圆角不超半宽/半厚、无重叠孔、孔不越界、**critical 未确认阻断**、confirmed/source 口径、次要默认留痕。
- [x] **3. 定版合格线与防过拟合规则**（`docs/ROADMAP.md` §3/§3.1/§3.5/§3.6 + `docs/ARCHITECTURE.md` §6.2）：公开集 10 件（一次 ≥8/10、修复后 ≤3 次 ≥9/10）；held-out 10 件同口径；**防刷分**（固定模型/温度/提示词版本，每件只跑一轮计分，不挑最好，报告给**原始计数**）；**held-out 隔离与轮换**（内容放私有位置，公开仓只放 SHA-256 清单 + 评测脚本，仅评测运行器可读、开发期禁看，一轮公布后即轮换，旧件可公开）；**改参测试单独计分**（0 次 LLM 确定性重算且自检仍过）。
- [x] **4. Spike 补强**（`docs/ROADMAP.md` §2「Spike 补强清单」/M2/M3 + `docs/ARCHITECTURE.md` §5.6/§6.2/§6.1/§4.1）：
  - **AppContainer Spike 只在 CI 的 Windows runner 上验，绝不动宝宝电脑**；venv 在用户目录需给包 SID 授「只读+执行」ACL；TEMP/缓存重定向到 workdir；负向测试补齐 **DNS、localhost、起子进程**三项；
  - **C5 最小壁厚**：射线采样近似**只报 warning（带 `approximate: true`）**，不作合格门；只有声明壁厚精确测量（0.01 mm）进硬自检；
  - **FreeCAD A3 对账**：包围盒差异 ≤0.01 mm、体积 ≤0.1%、实体数严格相等，**三项全过才算 A3 过**；
  - **LLM 冒烟**：契约层 JSON 修复兜底，修复次数显式计数（`json_repair_attempts`）不得隐藏；日志中 API Key 与请求头必须脱敏并写入测试断言。
- [x] **5. 旧值清零**：`.env.example` 中 `AIS_MAX_REPAIR_ATTEMPTS=2 → 3`（同时 `AIS_MAX_LLM_CALLS=6 → 8` 对齐 `ARCHITECTURE.md`）；`docs/RESEARCH.md` 与 `README.zh-CN.md`（及英文 `README.md`）的「≤2 次修复 / 至少 8 个一次生成成功」旧口径已同步为「≤3 次修复 / 一次 ≥8/10、修复后 ≥9/10 / 原始计数」；新增 `docs/schema/` 三个文件；提交本地 commit（**未推送 GitHub**）。
- [x] **评审收口**：神里绫华（林华）第二轮评审意见（Pachat「跑」群 `#65`）全部落地，**Phase 0 评审已收口**。

### 2026-12-30 · 用户追加 3 条硬要求落盘（文档层）

- [x] **硬要求 1 — Spec-First（结构化设计规格先行）**：
  - `ARCHITECTURE.md` §3.1 强化 `PartSpec`：必含 `part_type`、全部尺寸参数、单位固定 `mm`、`features` 特征清单、`assumptions`（AI 假设默认值）；每个参数/假设必带 `source: "user" | "ai_default"`。
  - §3.3 Spec-First 门禁：无通过 schema 校验的 PartSpec 不得进入代码生成。
  - 前端参数面板**完全由 PartSpec 动态生成**；改参数 = 修改 PartSpec + 确定性重算（**0 次 LLM 调用**）。
- [x] **硬要求 2 — 硬编码自检清单 + 防过拟合验收**：
  - `ARCHITECTURE.md` §6.2 写死 **5 项必查**：C1 实体封闭有效（closed/manifold/valid）、C2 体积与包围盒、C3 关键尺寸实测偏差 ≤0.01 mm、C4 孔位与孔径实测、C5 最小壁厚（声明壁厚精确测 + 任意形状射线采样近似，标 `approximate: true` 并写明局限，不虚构精确解）。
  - 修复上限由 2 改为 **3 次**（`MAX_REPAIR=3`，`MAX_LLM_CALLS` 6→8）；逐轮记录失败原因、错误码、`traceback_excerpt`、修复前后脚本 sha256 与测量对比（`repair_log.json`）。
  - 验收分别报告 **一次通过率（first-pass rate）** 与 **修复后通过率（post-repair rate）**（`ROADMAP.md` §3 A1/A5）。
  - 另备 **10 个未公开 held-out 零件**（隔离存放规范与盲测规则见 `ROADMAP.md` §3.5；**题面不入公开仓、不提前泄题**）+ **改参测试**（§3.6，A7）。
- [x] **硬要求 3 — 沙箱、审批门禁与双大脑**：
  - 沙箱 4 要素（`ARCHITECTURE.md` §5.0，`ROADMAP.md` M2）：① 隔离方式（Linux vs Windows）、② 默认断网、③ 仅允许写入当前任务临时目录、④ 资源上限（内存/CPU/文件/墙钟）。
  - 人工审批红线（`ARCHITECTURE.md` §13 `ApprovalGate`）：**发布 GitHub、安装软件、产生费用、删除文件必须先经用户批准**，未批不执行，审计落 `data/audit/approvals.jsonl`。
  - 双大脑（`ARCHITECTURE.md` §6.1）：云端 OpenAI-compatible + 本地模型（Ollama / 本地 OpenAI-compatible server）同一 `LLMClient` 契约；**API Key 仅存本地**（`.env` / 系统凭据），绝不进仓库/日志/沙箱环境。
- [x] 更新 `docs/ARCHITECTURE.md`、`docs/ROADMAP.md`、`docs/PROGRESS.md` 并创建新本地 commit（**未推送 GitHub**）。
- [x] ~~**仍等神里绫华（林华）评审对齐**~~ → 第二轮评审已收口（`#65`，2026-12-30），3 条硬要求与定版合格线全部对齐落盘（见上方「第二轮评审收口」）。

### 2026-12-30 · Phase 0 调研与文档

- [x] 必查 **6 个仓库**深查（README / LICENSE / 元数据 / 技术栈 / 维护状态 / 裁决）：
  - `earthtojake/text-to-cad`（29,603★，MIT，pushed 2026-12-29）→ 二次开发/借鉴
  - `Adam-CAD/CADAM`（5,572★，**GPL-3.0**）→ 从零做（只借鉴）
  - `pzfreo/build123d-mcp`（224★，Apache-2.0）→ 二次开发/借鉴
  - `jdilla1277/agentcad`（275★，Apache-2.0）→ 复用/二次开发
  - `NejcDvorsek/sw-mcp`（2★，MIT；上游 `hjbaard/SolidWorks-MCP` 106★）→ Phase 1 从零；Phase 4 可复用
  - `pakupaku5260/cad-mcp`（cadmcp，10★，MIT）→ Phase 1 从零；Phase 4 可借鉴
- [x] 其他开源全景调研（Zoo/KittyCAD、blender-mcp、freecad-mcp ×2、Text2CAD、CAD-Coder ×2、CAD-Recode、TripoSR、TRELLIS、Hunyuan3D-2/2.1、SAM 3D Objects、InstantMesh、trimesh、Open3D、Blender、OpenUSD、three.js、R3F、OCCT、FreeCAD、OpenSCAD、CadQuery、OCP、nanocct、LibreDWG、ezdxf 等）——数据抓取于 2026-12-30。
- [x] 官方文档与许可证核实：OCCT LGPL-2.1 + exception、FreeCAD LGPL-2.1、OpenSCAD GPL-2.0、Blender GPL、LibreDWG GPL-3.0、OpenUSD Tomorrow OSTL 1.0、ODA 会员价格与限制、Hunyuan/SAM/CAD-Recode/Text2CAD 权重限制、TripoSR/TRELLIS/InstantMesh 权重许可。
- [x] 商业产品调研（2026-12-30 官网核实）：Zoo（Free/Plus $20/Pro $99/Team $399；PAYG $0.0083/s）、Adam（$0/$40/$200）、Sloyd、Meshy、Tripo、Autodesk Fusion（2027 计划 $0/$680/$1,150/$2,250）、Forma、Onshape（$0/$1,500/$2,500）、Siemens Designcenter（原 NX）Copilot。
- [x] 沙盒环境实测（`/workspace/.scratch/ais-research`，未污染主仓）：
  - 安装 `build123d 0.15.0 + nanocct 8.0.2.2 + trimesh 5.2.6` 成功（注意 `TMPDIR` 需设到 `/workspace`，`/tmp` 仅 128 MB）。
  - 建模 → STEP（62,572 B，ISO-10303-21）→ STL（40,184 B，水密，802 面）→ STEP 回读体积一致；耗时 3.81 s。
  - 沙箱：`subprocess + rlimit` 生效（内存/CPU/文件/墙钟）；**rlimit 不拦网络**；`sys.addaudithook` 可拦 socket 与越界写（且 build123d 在其下正常导出）。
  - 探测：`unshare`/bwrap/Docker/seccomp **不可用**；`ulimit -f` 硬上限 512 MiB。
  - FreeCAD 无头校验 **受阻**（AppImage 767 MB > 512 MiB 上限；micromamba 安装崩溃；无 apt/root）。
- [x] 交付文档：
  - `docs/RESEARCH.md`（调研报告：6 仓库深查对比 + 裁决、开源全景、许可证红线、商业产品、A/B/C 边界、成本与 MVP 边界、路线、参考链接、未核实清单）
  - `docs/ARCHITECTURE.md`（总体架构、CAD Engine Adapter、单 Agent、多 Agent 10 角色演进、A/B/C 分级、沙箱设计、Local Agent 安全边界、技术栈选型、目录规划）
  - `docs/ROADMAP.md`（Phase 1–5；Phase 1 里程碑 M0–M5、10 个固定测试零件、验收标准 A1–A5）
  - `docs/EVIDENCE.md`（沙盒实测原始记录 + 仓库元数据快照）
  - `README.md` / `README.zh-CN.md` / `LICENSE`（Apache-2.0）/ `.gitignore` / `.env.example`
- [x] `git init` + 首个本地 commit（不推送）。

---

## 未完成 / 待办（Not Done）

### 等待用户 / 评审方确认（不阻塞 M0/M1）

- [x] ~~交神里绫华（林华）评审~~ → **第二轮评审已收口（2026-12-30，`#65`）**，意见全部落盘；合格线已定版（公开与 held-out 均：一次通过 ≥8/10、修复后 ≤3 次 ≥9/10）。
- [ ] 确认 Phase 1 技术栈与命名（项目名 `AI Design Studio`、包名 `ais` 为暂定）。
- [ ] 确认 LLM 大脑选择：云端供应商与 API Key，或本地模型（Ollama 等）；用于 M3 冒烟与 M5 的公开 10 件基准（本沙盒无 Key）。
- [ ] 确认仓库最终远地址与 GitHub 推送时机（目前无 remote；推送属审批红线，须用户批准）。
- [ ] 评审方（神里绫华/林华）按 `ROADMAP.md` §3.5 在私有位置准备下一批 held-out 10 件及 SHA-256 清单（开发期禁看）。

### Phase 1 里程碑状态

- [x] **M0 仓库骨架（`pyproject.toml`、`ais doctor`、ApprovalGate 红线清单、`ais/spec/` 结构+语义双校验、`THIRD_PARTY_NOTICES.md`）** — 2026-12-30 完成，145 项 pytest 覆盖
- [x] **M1 `Build123dAdapter`（含 C1–C5 断言；C5 声明壁厚硬门禁 + 近似 warning）＋ Linux 沙箱 + LLM 契约层 + 0-LLM 改参闭环** — 2026-12-30 完成（Windows AppContainer/Job Object 仅骨架，待 CI Windows runner）
- [ ] **M2 `SandboxRunner` 补强**（4 要素已在 M1 落地并单测；余：Windows AppContainer CI-only Spike——venv 包 SID 只读+执行 ACL、TEMP 重定向、DNS/localhost/起子进程三项负向测试；以及（可选）在支持 Docker/netns 的环境加测内核级断网档位 `--network=none`）
- [x] **M3 单 Agent 闭环状态机（`ais/pipeline/agent.py`）+ ≤3 次修复 + `repair_log.json` + 中文结构化 Prompt（`ais/llm/prompts.py`）+ 项目版本归档扩展** — 2026-12-30 完成（分支 `feat/phase1-m3-m4`；13 项 MockLLM 管线测试全绿，**不是真实 LLM 基准**；真实 LLM 冒烟需用户配云端 Key 或本地 Ollama）
- [x] **M4 FastAPI 后端（`ais/server.py`）+ 动态 PartSpec 参数面板 + 离线 Web 3D 预览（`ais/web/`，自研原生 WebGL STL 渲染器，three.js 仅留 vendored 挂点未下载）+ `ais serve/param/export` CLI** — 2026-12-30 完成（11 项 TestClient 端到端 + 4 项 CLI 测试全绿；`node --check` 通过；uvicorn 实时冒烟 200；**本沙盒无浏览器，未做真实浏览器目视验收**）
- [ ] **M5 公开 10 件基准 + 未公开 10 件盲测（隔离）+ 改参测试 + `docs/PHASE1_BENCHMARK.md` + README 独立安装验证**（当前 3 个参考零件只是确定性回归，**不是**基准分）

### 验收标准（必须保持可见；写入本文件与 `ROADMAP.md`）

| # | 标准 | 当前状态 |
|---|---|---|
| A1 | 公开 10 个固定测试零件：**分别报告一次通过率与修复后通过率**；**定版**：一次通过 ≥8/10、修复后（≤3 次）≥9/10；原始计数；每件只跑一轮 | ⬜ 未开始（Phase 1 M5；M1 只做了 3 个手写参考件的确定性回归，**不是** LLM 基准分） |
| A2 | 标注尺寸与模型实测误差 **≤0.01 mm**（C3/C4 硬门禁） | 🟡 **C3/C4 硬门禁与 0.01 mm 比对已在 M1 实现并单测通过**（P01/P02/P03 及改参后实测 ≤0.01 mm）；M3 状态机 / M4 API 与 CLI 的改参重算均已复验 ≤0.01 mm；M5 公开 10 件真实 LLM 基准未跑 |
| A3 | STEP 能被 **FreeCAD** 对账**三项全过**（包围盒 ≤0.01 mm、体积 ≤0.1%、实体数严格相等） | ⚠️ **待实测**（沙盒受阻，见下） |
| A4 | 新用户按 README 能独立安装运行 | ⬜ 未开始（Phase 1 M5；本沙盒未做干净 venv `pip install -e .`，因装包属审批红线） |
| A5 | 报告**真实通过率**（first-pass / post-repair 两率分开 + 原始计数 + 修复轮次与失败原因），不得写死结果 | ⬜ 未开始（Phase 1 M5 写入 `docs/PHASE1_BENCHMARK.md`） |
| A6 | **未公开 held-out 10 件盲测（防过拟合）**：私有位置、公开仓只放 SHA-256 清单+评测脚本、开发期禁看、冻结后一次性跑；**定版合格线同公开集**；一轮公布后轮换 | 🟡 **评测器骨架与隔离规则已落盘**：`eval/run_benchmark.py`（`--suite heldout --heldout-dir <仓库外私有目录>`、SHA-256 清单逐文件校验、mock 拒绝、temperature=0、每件 1 轮、原始计数两率 + 改参通过率）、`tests/heldout/README.md` 规则、`tests/heldout/manifest.sha256` 空模板（空清单被拒绝）；私有 held-out 10 件待评审方准备并填充清单后冻结盲测 |
| A7 | **改参测试（单独计分）**（每件 ≥2 组有效改参，0 次 LLM 调用，硬门禁全过 ≤0.01 mm） | 🟡 **公开 10 件改参测试套已完成**：`tests/parts/param_edits.json`（10 件×2 组=20 组）+ `eval/param_edits.py` + `tests/unit/test_param_edit_suite.py` → **20/20 passed（0 LLM calls，C1–C5 ≤0.01 mm，单独计分）**；正式 `docs/PHASE1_BENCHMARK.md` 汇总待真实 LLM 基准（需 Key）时一并写入 |
| A8 | **沙箱 4 要素 + 审批红线 + 双大脑**（含 Key 不入库、日志脱敏断言、AppContainer CI-only） | 🟡 **Linux 沙箱 4 要素 + ApprovalGate 四类红线 + 双大脑契约层（JSON 修复计数、日志/请求头脱敏断言）已在 M1 单测通过，M3 状态机再次断言 Key 不进日志/结果/磁盘，M4 `/api/health` 与 `/api/approvals` 断言不泄 Key、只读**；Windows AppContainer 仅骨架（待 CI Windows runner）；真实 LLM 调用需配 Key/Ollama（本地 `/api/health` 报 `key_configured=false`） |

---

## 已知问题（Known Issues）

| # | 问题 | 影响 | 现状 / 规避 |
|---|---|---|---|
| 1 | 本沙盒 `/tmp` 仅 128 MB；`pip install build123d` 需 ~100+ MB 临时空间 | 安装失败（`No space left on device`） | 已解决：`TMPDIR=/workspace/.scratch/tmp`；README 将提示 |
| 2 | 本沙盒 `ulimit -f` 硬上限 512 MiB（不可提升） | FreeCAD AppImage（767 MB）无法下载 | A3 待实测；方案见 `ROADMAP.md` §3.4 |
| 3 | 本沙盒 `unshare` 失败（`unprivileged_userns_clone=0`）、无 Docker/bwrap/nsjail/seccomp | 无法做内核级断网/文件隔离 | Phase 1 只用 L1/L2/L3a/L4a/L5（rlimit + audit hook）；文档/UI 明示 `sandbox_mode` 与剩余风险；生产/CI 建议 Docker `--network=none` |
| 4 | rlimit 不拦截网络（实测可连 1.1.1.1:80） | 仅靠 rlimit 不安全 | 已用 `sys.addaudithook` 拦 socket（防误用，非内核级边界） |
| 5 | `micromamba` 安装 conda-forge `freecad 26.3` 在事务阶段报 `Resource temporarily unavailable` / segfault | FreeCAD 校验无法完成 | 放弃本沙盒安装；留在真实主机/CI 上做 |
| 6 | 本沙盒无 Node/npm | 无法构建 React/Vite 前端 | Phase 1 前端用静态 HTML + vendored three.js（MIT），零构建 |
| 7 | `build123d 0.15` 依赖 `nanocct 8`（OCCT 8），而 `agentcad`/`build123d-mcp`/`text-to-cad` 仍锁 `build123d 0.10–0.13` | 不能直接依赖它们的运行时 | Phase 1 自研薄层；只借鉴设计与契约；Adapter 隔离引擎版本 |
| 8 | `build123d` stderr 出现 nanobind refleaks 提示 | 无害噪音 | 日志过滤（匹配 `nanobind` refleaks 行） |
| 9 | DWG 无法在 Apache-2.0 下合法支持 | 用户可能问「能不能打开/导出 DWG」 | 明确不做 DWG；只做 DXF（`ezdxf` MIT）与 STEP/STL |
| 10 | 3D 生成模型（TripoSR/TRELLIS 需 GPU ≥6/16 GB） | 本沙盒 4 GB 内存、无 GPU | 推迟到 Phase 2+，且仅 MIT 权重可选 |
| 11 | 「网格 → 参数化 CAD」不可靠（CAD-Recode 等论文自述复杂形状能力有限，且权重非商用） | 不能承诺一键重建 | 在 `RESEARCH.md` §4 与 `ARCHITECTURE.md` §8 明确 A/B/C 边界 |
| 12 | 商业产品部分信息未独立核实（Siemens Copilot 价格、Forma 价格、SAM License 全文、闭源 API 条款） | 法律/采购判断 | 已在 `RESEARCH.md` §9 标「未核实」 |
| 13 | ~~旧值残留：`.env.example` 仍为 `AIS_MAX_REPAIR_ATTEMPTS=2`，`docs/RESEARCH.md` 与 `README.zh-CN.md` 仍写「≤2 次修复 / 至少 8 个一次生成成功」旧口径~~ | 与修订后的 3 次修复/两率口径不一致 | ✅ **已清零（2026-12-30）**：`.env.example` → `AIS_MAX_REPAIR_ATTEMPTS=3`（并同步 `AIS_MAX_LLM_CALLS=8`）；`docs/RESEARCH.md`、`README.zh-CN.md`、`README.md` 均已改为「≤3 次修复 / 一次 ≥8/10、修复后 ≥9/10 / 原始计数」 |
| 14 | 本沙盒未安装 `jsonschema` 库 | 无法用官方 `Draft202012Validator` 跑 Schema | 本阶段不装软件（审批红线）；`ais/spec/schema.py` 内置覆盖本 schema 所用 2020-12 子集的轻量校验器并如实标明（`validator_backend()` 返回 `builtin-lightweight-2020-12-subset`），有官方库时自动切换；干净 venv 里用官方 `jsonschema` 复验留待 M5/安装验证 |
| 15 | 本沙盒未安装 `rtree` | trimesh 自带 `mesh.ray`（RayMeshIntersector）不可用 | C5-approx 改用 `ais/checks/wall_thickness.py` 的纯 NumPy Möller–Trumbore 射线/三角求交（trimesh 仅用于加载与表面采样）；只作 warning，方法名与局限已写明 |
| 16 | Python `sys.addaudithook` **看不到 OCCT/build123d C++ 层的文件 I/O**（实测 `export_step` 写 workdir 外路径会绕过 audit hook 直接落盘） | 沙箱越界写保护存在缺口 | 已加 **L0 静态检查禁掉脚本里的文件写出 API**（`export_step/export_stl/save/write...`，含 `from build123d import export_step`），导出只由 `runner.py` 在 workdir 内完成；Python 层 open/读/写仍由 audit hook + 受限 `open` 拦截。属「防误用非内核级边界」，生产/CI 仍建议 Docker `--network=none --read-only` 档位（M2 待补） |
| 17 | Windows 后端仅有 AppContainer + Job Object 骨架 | 尚不能在 Windows 上实际隔离执行 | 按 `ARCHITECTURE.md` §5.6 只在 CI Windows runner 做 Spike；`WindowsSandboxBackend.run()` 抛 `WindowsSandboxPendingError`、`describe()` 标「待 CI Windows runner spike 验证」；Phase 1 Linux 沙箱已实测 |
| 18 | 本沙盒测试环境：系统 Python 有 `pytest/fastapi` 无 `build123d`；`.scratch/ais-research/venv` 有 `build123d 0.15.0` 无 `pytest` | 直接任一解释器都无法跑完整测试 | 未装任何新包：创建 gitignored 的 `.venv`（`--system-site-packages`）+ 一个 `.pth` 指向 research venv 的 site-packages；**145 项测试在此环境实测通过**。干净 venv `pip install -e .` 复验留待 A4/M5（需用户批准装包） |

| 19 | 本沙盒无浏览器 / Playwright | 无法做 Web UI 真实浏览器像素级验收与 WebGL 截图 | 已用 `TestClient` 覆盖全部路由与静态资源、`node --check` 校验 `app.js`/`viewer.js` 语法、单进程 `uvicorn` 实时 HTTP 冒烟（`/api/health` `/` `/static/*` `/api/projects` `/api/approvals` 均 200）；真实浏览器目视验收留待用户本机 `ais serve` 打开 `http://127.0.0.1:8000/` |
| 20 | `three.js` 未 vendored（未下载、未捆绑） | 预览走内置原生 WebGL 渲染器（已可完整离线使用） | 零 CDN；`ais/web/vendor/README.md` 写了 vendored 挂点与接入步骤；是否下载 three.js（属装软件/下载审批红线）待用户决定 |
| 21 | 沙盒环境未安装 `httpx2`（starlette TestClient 仅发 deprecation 警告） | 测试输出有一条 StarletteDeprecationWarning | 不影响结果（173 passed）；不安装新包，留待 M5 干净 venv 验证 |
| 22 | 真实 LLM 冒烟（云端 Key / 本地 Ollama）未做 | M3 状态机只在 MockLLM 下验证（管线测试，非基准分） | 需要用户提供云端 Key（`AIS_LLM_MODE=cloud`）或本地 Ollama（`AIS_LLM_MODE=local`）；不伪造任何基准分 |
| 23 | FreeCAD A3 本沙盒仍未实测（AppImage 732 MB > 512 MiB；无 Docker/Windows） | A3 只在脚本/CI 层就绪 | 已写 `scripts/freecad_open_check.FCMacro` + `scripts/freecad_a3_check.py`（三项对账比较逻辑已单测）+ CI `freecad-a3` job（锁 26.3 官方 AppImage SHA-256、`--appimage-extract`、`QT_QPA_PLATFORM=offscreen`、`actions/cache@v4`）；待 CI 回填真实结果 |
| 24 | `docker/Dockerfile.sandbox` 未在本沙盒 build/run（无 Docker） | 内核级沙箱档位仅结构与命令就绪 | Dockerfile 非 root（`USER 10001:10001`）+ `docker/README.md` 参考命令 `--network=none --read-only`；结构校验单测通过；在具备 Docker 的主机/CI 上 build + run |
| 25 | Windows AppContainer spike 未在真实 Windows runner 执行 | Windows 后端仍为骨架待验证 | `scripts/spike_windows_appcontainer.py` 已含 class 9 Job Object、外层墙钟、venv 硬链接 ACL 检测、DNS/localhost/起子进程负向测试及非 Windows 诚实跳过；只在 CI `windows-latest` 跑（绝不动宝宝电脑）；本沙盒单测覆盖 plan/跳过/硬链接检测 |
| 26 | P09 提示语与 ROADMAP 表格括注不一致 | 参考件中心距取 12 mm（最外侧距边 5 mm），ROADMAP 括注写 y 中心 −20…20（应为笔误） | 以提示语文本推导：5 片 × 2 mm 宽、外边距 5 mm → 间距 12、中心 y=−24,−12,0,12,24；验收指标 bbox 60/60/25 与体积 30,000 两者一致；已记 `tests/parts/README.md` 与 P09.json A2 |
| 27 | 真实 LLM 公开 10 件基准与 held-out 盲测仍未跑（无 Key；私有题面未由评审方准备） | `docs/PHASE1_BENCHMARK.md` 与 A1/A6 真实通过率未产生 | `eval/run_benchmark.py` 已就绪并拒绝 mock/非 0 温度/仓库内 held-out 目录；空 manifest 拒绝；不伪造基准分；等用户配 Key（或本地 Ollama）与评审方填充私有 held-out 清单 |

---

## 下一步（Next，按优先级）

1. **真实 LLM 冒烟（M3 收尾）**：用户配云端 Key 或本地 Ollama 后，用 `ais serve` 或脚本跑 P01 全流程（`spec.json`/`script.py`/`part.step`/`part.stl`/`check.json`/`repair_log.json`），记录 `json_repair_attempts` 与两率原始计数（不伪造）。
2. **M5 基准与文档**：公开 10 件真实 LLM 基准（一次/修复后两率分报 + 原始计数 + 防刷分）、评审方按 §3.5 准备私有 held-out 10 件及 SHA-256 清单（开发期禁看）、`docs/PHASE1_BENCHMARK.md`、README 干净 venv 安装验证（需批准装依赖）。
3. **M2 沙箱补强（余项）**：Windows AppContainer Spike 只在 CI Windows runner 上验（不动宝宝电脑）；在支持 Docker/netns 的环境加测内核级断网档位（`--network=none`）。
4. **真实主机 / CI 的 A3**：安装 FreeCAD 26.3（需批准）跑 STEP 三项对账；用官方 `jsonschema` 复验 `part_spec.v1.schema.json`。
5. **用户本机 Web UI 验收**：`ais serve` 打开 `http://127.0.0.1:8000/` 目视检查 3D 预览/参数面板/自检表（可选）：若需要 three.js 观感更好，再批准下载并 vendored 到 `ais/web/vendor/`。
6. 所有 GitHub 推送、装软件（含 `jsonschema`/`rtree`/FreeCAD/three.js）、产生费用、删文件动作继续走 `ApprovalGate` 获批后再做。

---

## 变更记录（Changelog）

| 日期 | 变更 | 作者 |
|---|---|---|
| 2026-12-30 | **Phase 1 M5 准备（分支 `feat/phase1-m5-prep-10parts`，未推送）**：新增公开 P04–P10（PartSpec + 手写 build123d 0.15 脚本，全 10 件确定性回归 **10/10 passed**，0 LLM，C1–C5 ≤0.01 mm，非 LLM 基准分）+ `prompts.json`；改参测试套 `eval/param_edits.py` + `tests/parts/param_edits.json`（**20/20 passed**，10 件×2 组，0 LLM）+ `tests/unit/test_param_edit_suite.py`；`eval/run_benchmark.py` held-out 评测器骨架与 `tests/heldout/`（规则 + 空 SHA-256 清单模板）；`docker/Dockerfile.sandbox` + `docker/README.md`；`scripts/spike_windows_appcontainer.py`；`scripts/freecad_open_check.FCMacro` + `scripts/freecad_a3_check.py`；`scripts/license_scan.py`（PASS，0 GPL/AGPL，8/8 台账一致）+ SBOM；`.github/workflows/ci.yml`（`yaml.safe_load` 0 错误）；`ais/checks/assertions.py` 最小扩展（axis 感知+box_array 包络+多凸台最接近匹配）；`THIRD_PARTY_NOTICES.md` §2.2；全量 pytest **222 passed, 0 failed（253.75 s；新增 49 项）**；`docs/schema/validate.py` 全过 | 后台构建任务（执行小唐12 的 brief） |
| 2026-12-30 | **Phase 1 M3+M4 真实代码与自动化测试（分支 `feat/phase1-m3-m4`，未推送）**：新增 `ais/pipeline/agent.py`（`SingleAgentOrchestrator` 状态机、`MAX_REPAIR=3`/`MAX_LLM_CALLS=8`、≥3 轮失败 `NEEDS_HUMAN`、`repair_log.json`、0-LLM `edit_params`）、`ais/llm/prompts.py`（3 个中文结构化 Prompt + 脱敏/20 行 traceback）、`ais/server.py`（FastAPI 全部路由，默认 127.0.0.1，白名单产物下载）、`ais/web/`（三栏深色工作台 + 自研离线原生 WebGL STL 预览器 + 动态 PartSpec 参数面板 + C1–C5 表 + repair_log 折叠 + three.js vendored 挂点说明）、`ais/cli.py` 新增 `serve/param/export`、`ais/storage/project_store.py` 扩展、`THIRD_PARTY_NOTICES.md` §2.1；新增 28 项测试（M3 13 + M4 11 + CLI 4）→ `pytest -q` **173 passed, 0 failed（103.85 s；首次全量 106.77 s）**；`docs/schema/validate.py` 全过；`node --check` 通过；uvicorn 实时冒烟 200；MockLLM 仅管线测试（非基准分）；`main`/`feat/phase1-m0-m1` 未动 | 后台构建任务（执行小唐12 的 brief） |
| 2026-12-30 | **Phase 1 M0+M1 真实代码与自动化测试（分支 `feat/phase1-m0-m1`，未推送）**：新增 `pyproject.toml`、`THIRD_PARTY_NOTICES.md`、`ais/`（spec/engines/checks/sandbox/approval/llm/pipeline/storage/config/cli）、`tests/`（145 项 pytest 全绿，51.13 s）；3 个手写参考件 P01/P02/P03 走通「沙箱→build123d→STEP/STL→B-rep 测量→C1–C5→0-LLM 改参重算」；C1 不用 `is_closed`；C5 声明壁厚硬门禁 + C5-approx 仅 warning；Windows 后端仅骨架待 CI；`main` 保持 `235f2e2` 不变 | 后台构建任务（执行小唐12 的 brief） |
| 2026-12-30 | **第二轮评审收口**：新建 `docs/schema/part_spec.v1.schema.json`（Draft 2020-12）+ 正例 + 校验脚本；`ARCHITECTURE.md` 补语义校验层 §3.1.2、C5 warning-only、AppContainer CI-only §5.6、A3 三项对账、LLM 冒烟 JSON 修复计数+脱敏；`ROADMAP.md` 定版合格线/防刷分/原始计数/held-out 隔离与轮换/改参单独计分 + Spike 补强清单；清零 `.env.example`、`RESEARCH.md`、`README.zh-CN.md`、`README.md` 旧值；`PROGRESS.md` 标评审收口、准备报备启动 Phase 1 M0/M1；本地 commit（未推送） | 后台定版任务（执行小唐12 的 brief） |
| 2026-12-30 | 按用户追加的 3 条硬要求修订 `ARCHITECTURE.md` / `ROADMAP.md` / `PROGRESS.md`：Spec-First PartSpec；硬编码 5 项自检（C1–C5）；修复上限 2→3；一次通过率/修复后通过率分报；10 件未公开 held-out 隔离规范 + 改参测试；沙箱 4 要素；`ApprovalGate` 人工审批红线；云端/本地双大脑与 Key 仅存本地；新本地 commit（未推送） | 后台更新任务（执行小唐12 的 brief） |
| 2026-12-30 | 初始化 `docs/PROGRESS.md`：完成 Phase 0 调研/架构/路线/证据，建立本地 git 仓库与首个 commit（未推送） | 后台调研任务（执行小唐12 的 brief + 用户追加要求） |
