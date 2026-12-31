# Phase 1 公开 10 件真实 LLM 基准（`m3-v3`，HEAD `15acfbc`）—— MegaSeek `deepseek-v4.1-flash` 实跑记录与五轮对照

> 实跑时间：**2026-12-31 16:29:49–16:40:22（Asia/Shanghai，UTC 08:29:49–08:40:22，约 10 分 33 秒）**；改参 0-LLM 子套先于此完成（`16:27:42–16:29:40`，112.2 s）
> 运行器：`eval/run_benchmark.py` 的官方函数（`load_suite` / `run_llm_suite` / `build_run_metadata`），**未改动评分与判定逻辑**；另加一个**纯观测用 sidecar 日志**（LLM client transport 包装 + `_call_json` 契约记录钩子 + CodeGen 预检钩子，只写日志、不改行为、不改任何仓库文件）
> 代码版本：分支 `feat/phase1-m5-prep-10parts`，开跑时 **HEAD `15acfbcfff49637765f5114a323bf6baa6da2aab`**（含 Wave 1 `a4d1dd0` + Wave 2 `m3-v3` `15acfbc`），`git status --porcelain` 为空；未 commit、未 push
> 机器可读原始报告：`/workspace/downloads/megaseek-benchmark-m3-v3-2026-12-31.json`（SHA-256 `1f731d6f3d79eb696e6da3150345b0ef2d587626debd3ed40bcc09d473d8ad23`）
> 历史对照组（4 轮，均**未改写**，哈希核对见 §8）：m3-v1 → `docs/PHASE1_BENCHMARK_MEGASEK.md`；m3-v2 → `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2.md`；m3-v2+`5f05a40` → `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2_RETRYFIX.md`；8d6fbcb 回归 → `/workspace/downloads/megaseek-benchmark-8d6fbcb-2026-12-31.json`（无 docs 报告）
> 机密处理：API Key 从保险箱已保存的 named secret `MEGASEEK_API_KEY` 按名注入 `AIS_LLM_API_KEY`（`msk-` 前缀，仅内存），全程未打印、未 echo、未写入任何文件/日志/报告；**按 brief 保留 `MEGASEEK_API_KEY`，未执行任何 `vault delete-secret`**；收尾 `vault secrets` 仍为 `state=ready`，密钥值扫描 **0 命中**。

---

## 0. 本轮口径说明（先读：① 方案 D 与 ② 方案 C 两项必须写明的差异）

1. **方案 D（`a4d1dd0`）修复了校验器的确定性 bug，因此本轮分数与修前「不完全同口径」**（不是同一把尺子下的严格对比）：
   - `ais/checks/analytic.py::analytic_volume()`：以前对 `box` 基体上的 `through_hole` / `counterbored_hole` / `through_slot` 一律按 `height`（Z 高）扣体积，忽略特征 `axis`；现在按**特征自身轴向**的贯穿长度扣（`axis=x→length`、`y→width`、`z→height`；`cylinder/tube` 的跨轴切割返回 `None` 交回 STEP-vs-model 合理性检查）。
   - `ais/spec/semantic.py`：`explicit_xy` 坐标检查以前 `axis=y` 只改 W、`axis=x` 未处理；现在按 **垂直于特征轴的平面**取界：`axis=z→(x,y)` 范围 `(L,W)`、`axis=y→(x,z)` 范围 `(L, Z_extent)`、`axis=x→(y,z)` 范围 `(W, Z_extent)`，其中 `Z_extent = 最高 box 的 height`（多 box 如 L 形支架竖板比底板高）。
   - 影响：含 X/Y 向侧孔或 `explicit_xy` 侧孔的规格（如 P02、S3 合成件）在修前会被错误扣体积/错判坐标界；本轮是**修复后**口径，与 m3-v1/m3-v2/8d6fbcb 四轮历史分数**不能当作纯 Prompt 变量对照**。
2. **方案 C（`a4d1dd0`）接线微调**：CodeGen 预检**仅挂 `lint_build123d_015` 的 3 条纯 AST 规则**（`B123D015_EMPTY_SKETCH_FIRST_SUBTRACT`、`B123D015_SKETCH_SUBTRACT_NO_BASE`、`B123D015_BUILDPART_CLEAN_KWARG`），由 `SingleAgentOrchestrator._extract_and_preflight_script()` 在 CodeGen 契约校验处调用；**`static_check_script` 仍留在沙箱原位（未前移到 CodeGen 预检）**。预检不通过会抛 `AgentLLMContractError` 走 `_call_json` 有界契约重试（计入 `contract_repair_attempts`）。**本轮 10 件实际 0 次命中 `lint_build123d_015` 预检重试（预检拒绝 0 次）**，见 §3。
3. **B1（`a4d1dd0`）澄清一致性**：指向已 `source=user + confirmed=true` 参数的 blocking open question 降级为 warning、不再阻塞 CodeGen（未确认的 critical `ai_default` 仍阻塞）。
4. **B2（`a4d1dd0`）运行器作答器**：`eval/run_benchmark.py` 归一化 token 唯一匹配（≥2 共享 token、`suggested_value` 严格相等、唯一候选），每个命中留痕 `{original_parameter, matched_parameter, shared_tokens, overlap_count, value}`。**本轮 10 件 clarify 轮次均为 0（LLM 未追问），B2 作答器一次也没被触发 → `b2_fuzzy_answer_hits = 0`，完整明细列表为空 `[]`**。
5. **Wave 2（`15acfbc`）`m3-v3` Prompt**：`PROMPT_VERSION="m3-v3"`；`BUILD123D_CHEATSHEET` 按 build123d 0.15.0 实测改写（空草图 `Mode.SUBTRACT` 抛 `RuntimeError: Nothing to subtract from`、不相交静默忽略、两种安全挖孔模板、`Cylinder` 默认三轴居中、`BuildPart(clean=False)` 会 `TypeError`）；新锁 `docs/schema/prompt_lock.m3_v3.json`（`lock_id=m3-v3-prompt-lock`，规范化 SHA-256 `f28b6dd32f18795c98fe43ca4a66a909757eea6294b8064763e8f9b5b335bf94`）；历史 `docs/schema/prompt_lock.m3_v2.json` 未动（SHA-256 仍 `8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b`）。

---

## 1. 本次配置（与 brief 严格一致）

| 项 | 值 |
|---|---|
| Suite | `public`，`P01`–`P10`（`tests/parts/prompts.json`，`prompt_version=m5-v1`，模板 `m3-v3`） |
| Base URL | `https://api.megaseek.dev/v1`（OpenAI Chat Completions 兼容） |
| Model | `deepseek-v4.1-flash`（免费线） |
| Temperature | `0.0`（`temperature_fixed_zero=true`） |
| 最大输出 | `AIS_LLM_MAX_OUTPUT_TOKENS=16384` |
| 超时 | `AIS_LLM_TIMEOUT_SECONDS=180` |
| 传输重试 | `AIS_LLM_MAX_RETRIES=2`（`1 + 2 = 3` 次尝试上限） |
| User-Agent | **`ai-design-studio-bench/1.0`**（自定义、非 Python 默认 UA；sidecar 逐请求核对 `ua_matches=true` 23/23） |
| 轮次 / 修复 / 预算 | 每件恰好 1 轮；`max_repair=3`、`max_llm_calls=8`、`max_clarify_questions=3` |
| 容差 | `tolerance_mm=0.01` |
| 沙箱/引擎 | Linux 沙箱 + `build123d 0.15.0` + `nanocct 8.0.2.2` |
| 冒烟探针 | 开跑前 1 条最小请求：**HTTP 200**、`finish_reason=stop`、`content="ok"`、10.07 s、`has_key_in_body=false` |
| 执行方式 | **单件前台**（每件一个独立前台进程，无 `setsid/nohup` 后台进程，无中断/无重跑），逐件经官方 `run_llm_suite({pid: part})` + 同一 `settings`/prompt/端点/work dir/观测 sidecar 日志落盘后合并总 JSON |
| 改参套（0-LLM） | `eval/run_benchmark.py --suite public --skip-llm`，单独计分，不混入 LLM 通过率 |

---

## 2. 真实原始计数（不造假、不补分）

| 指标 | m3-v1 | m3-v2 | m3-v2+`5f05a40` | 8d6fbcb 回归 | **m3-v3 @ `15acfbc`（本次）** | 定版合格线 | 是否达线 |
|---|---|---|---|---|---|---|---|
| **`first_pass`（一次通过，repair_rounds==0）** | 0/10 | 6/10 | 9/10 | 8/10 | **`9/10`（90.0%）** | ≥ 8/10 | ✅ **达线** |
| **`post_repair`（修复后 ≤3 次通过，含一次通过）** | 1/10（旧假阳性） | 7/10 | 9/10 | 9/10 | **`10/10`（100.0%）** | ≥ 9/10 | ✅ **达线** |
| **`param_edits`（0-LLM 改参，单独计分）** | 20/20 | 20/20 | 20/20 | 20/20 | **`20/20`（`llm_calls=0`，0.01 mm，112.2 s）** | — | ✅ 全过 |

- **LLM 调用**：record `llm_calls` 合计 **23 次**；sidecar 实际 HTTP **23 次**；22 条契约记录 `transport_attempts` 求和 **23** —— **三路严格相等 23 = 23 = 23**（逐件核对见 §3）。
- **`first_pass_meets_bar=true`、`post_repair_meets_bar=true`** → 两条合格线都达到。
- 10 件累计耗时（逐件 `duration_s` 之和）：**546.38 s**；墙钟 16:29:49–16:40:22 约 10 分 33 秒；改参套 0-LLM 耗时 112.2 s。
- 无失败件（`failed_parts=[]`）。

---

## 3. `llm_calls` 严格对账与逐请求观测分布（record vs 实际 HTTP vs sidecar）

### 3.1 总账

| 对账口径 | 计数 |
|---|---:|
| record `llm_calls` 合计 | **23** |
| 实际 wire HTTP（sidecar `kind=http` 行） | **23** |
| 契约记录 `transport_attempts` 求和（= 每次 `generate_json` 内的 HTTP 尝试数） | **23** |
| 契约记录条数（每次 attempt 一条，含失败 attempt） | 23 |
| 逐件 sidecar `http_requests_this_process` 与 record 相等 | 10/10 件相等 |

| HTTP 状态分布 | 次数 |
|---|---:|
| `200` | **23**（无 4xx/5xx/超时/网络错误） |

| `finish_reason` 分布 | 次数 |
|---|---:|
| `stop` | **22** |
| `tool_calls` | **1**（仅 P06 codegen attempt 1，见 §5.2） |

| `has_tool_calls` 分布 | 次数 | | `parse_ok` 分布 | 次数 | | `contract_ok` 分布 | 次数 |
|---|---:|---|---|---:|---|---|---:|
| `false` | 22 | | `true` | 22 | | `true` | 22 |
| `true` | 1 | | `false` | 1 | | `false` | 1 |

### 3.2 重试/修复计数器（逐件来自 `version_meta.json`，并与 record 对齐）

| 计数器 | 合计 | 逐件 |
|---|---:|---|
| `transport_retry_attempts` | **0** | 10 件全 0（无瞬时失败，`AIS_LLM_MAX_RETRIES=2` 未被触发） |
| `spec_repair_attempts` | **0** | 10 件全 0（无 clarify/spec 校验失败） |
| `contract_repair_attempts` | **1** | 仅 **P06** = 1（CodeGen 第 1 次回复 `finish_reason=tool_calls` / `has_tool_calls=true` / `content=null` → `LLM_CONTRACT_ERROR` → 有界契约重试 → 第 2 次合法 → 仍 `first_pass`） |
| `json_repair_attempts` | **0** | 10 件全 0 |
| `repair_rounds_total` | **2** | 仅 **P02** = 2（round 1 `EXEC_CRASH`；round 2 `C4`；v3 通过） |
| `clarify_rounds_total` / `clarify_questions_total` | **0 / 0** | 10 件均未追问 |
| **`preflight_lint_build123d_015_rejects_total`** | **0** | **本轮未命中 `build123d_015_lint` 预检重试（预检钩子 0 次拒绝；22 条契约记录全部 `parse_ok=true & contract_ok=true` 除 P06 的 `parse_ok=false` 空内容）** |

### 3.3 逐件三路对账 + 观测计数器

| 件 | record `llm_calls` | sidecar HTTP | `transport_attempts` 和 | `version_meta` `llm_calls` 序列 | `transport_retry` | `spec_repair` | `contract_repair` | `json_repair` | `repair_rounds` |
|---|---:|---:|---:|---|---:|---:|---:|---:|---:|
| P01 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P02 | 4 | 4 | 4 | [2, 3, 4] | 0 | 0 | 0 | 0 | 2 |
| P03 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P04 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P05 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P06 | 3 | 3 | 3 | [3] | 0 | 0 | 1 | 0 | 0 |
| P07 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P08 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P09 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| P10 | 2 | 2 | 2 | [2] | 0 | 0 | 0 | 0 | 0 |
| **合计** | **23** | **23** | **23** | — | **0** | **0** | **1** | **0** | **2** |

- **`b2_fuzzy_answer_hits` = 0**（10 件全 0）；**完整明细列表 = `[]`**（无 `part/original_parameter/matched_parameter/shared_tokens/overlap_count/value` 条目，因为本轮无澄清问答，B2 作答器未被调用）。
- **中断 attempt：无**（`interrupted_attempts: []`；10 件均在 300 s 内自然跑完，最长 P02 178.33 s，独立落盘，无后台进程、无被杀/重跑）。

---

## 4. 逐件表（P01–P10，真实原始记录）

| 件 | 题面 | 结果 | `outcome` | `repair_rounds` | `error_code` | 耗时 s | `llm_calls` | C1–C5（本次最终版本） | bbox（mm） | 体积（mm³） |
|---|---|---|---|---:|---|---:|---:|---|---|---:|
| P01 | 安装板 100×60×8 四角 Ø6@10 R5 | ✅ 通过 | `first_pass` | 0 | — | 39.89 | 2 | C1–C4 pass，C5 n/a（C5-approx warning 7.02） | [100, 60, 8] | 46923.5398 |
| P02 | L 形支架 底板 80×50×8 + 竖板 80×8×52（总高 60）+ 4×Ø5 | ✅ 通过 | `post_repair` | 2 | —（v1 `EXEC_CRASH` → v2 `CHECK_FAILED/C4` → v3 pass） | 178.33 | 4 | C1–C5 全 pass（C2/C3 带 `MULTI_BOX_Z_STACKED` 保守包络假设） | [80, 50, 60] | 64651.6815 |
| P03 | 圆形法兰 Ø120×12 中心 Ø40 + 6×Ø10@PCD90 | ✅ 通过 | `first_pass` | 0 | — | 37.26 | 2 | C1–C4 pass，C5 n/a | [120, 120, 12] | 114982.2911 |
| P04 | 顶部开口外壳 120×80×40 壁厚 3 底 4×Ø4 | ✅ 通过 | `first_pass` | 0 | — | 43.55 | 2 | C1–C5 全 pass（C5 pass） | [120, 80, 40] | 71717.2036 |
| P05 | 阶梯轴 总长 100（Ø20×60 + 2×Ø12×20，沿 X） | ✅ 通过 | `first_pass` | 0 | — | 51.58 | 2 | C1–C4 pass，C5 n/a（C3 带 `CYL_COAXIAL_Z_STACKED` X 轴堆叠 100 mm 假设） | [100, 20, 20] | 23373.4493 |
| P06 | 圆盘 Ø80×10 中心 Ø20 + 4×Ø8@PCD60 | ✅ 通过 | `first_pass` | 0 | — | 38.64 | 3 | C1–C4 pass，C5 n/a（含 1 次契约重试，见 §5.2） | [80, 80, 10] | 45113.2705 |
| P07 | 带法兰轴套 Ø30×40 + Ø45×6 法兰 + Ø18 通孔 | ✅ 通过 | `first_pass` | 0 | — | 42.81 | 2 | C1–C4 pass，C5 n/a | [45, 45, 40] | 23397.0113 |
| P08 | 桥接块 80×40×20 + 20×20 通槽 + 4×Ø6 | ✅ 通过 | `first_pass` | 0 | — | 32.11 | 2 | C1–C4 pass，C5 n/a | [80, 40, 20] | 53738.0533 |
| P09 | 散热底座 60×60×5 + 5 片 60×2×20 鳍片 | ✅ 通过 | `first_pass` | 0 | — | 35.17 | 2 | C1–C4 pass，C5 n/a | [60, 60, 25] | 30000.0 |
| P10 | 带沉孔连接板 100×50×10 + 2×Ø6.6 + Ø11 深 4 沉孔 | ✅ 通过 | `first_pass` | 0 | — | 47.04 | 2 | C1–C4 pass，C5 n/a | [100, 50, 10] | 48829.1912 |

> 注 1：10 件最终版本均为 `state=PREVIEW_READY`、`passed=true`，生成物在 `/workspace/.scratch/megaseek-m3v3/work/projects/projects/<Pxx>/`。
> 注 2：未声明 `wall_thickness` 的 8 件（P01/P03/P05/P06/P07/P08/P09/P10）为 `C5 not_applicable` + `C5-approx warning`（仅报告、不设门禁）；P02、P04 的 C5 硬门禁 pass（P02 壁厚 8.0 ≥ 3.0；P04 3.0 ≥ 3.0）。

---

## 5. 失败与修复明细（本轮无失败件；以下为过程记录）

### 5.1 P02（唯一非一次通过件：`post_repair`，2 轮修复）

- **v1（`repair_round=0`，`llm_calls=2`）**：脚本**漏写 `from build123d import *`** → 沙箱 `EXEC_CRASH: NameError: name 'BuildPart' is not defined`（`error_code=EXEC_CRASH`）。
- **v2（`repair_round=1`，`llm_calls=3`）**：补上导入；`build` 成功、C1/C2/C3 pass（bbox [80,50,60]、体积 64651.6815），但 **C4 fail**：竖板 y 向孔期望在角点坐标系 `(20, 27)` / `(60, 27)`，实测在 `(20, 0, 35)` / `(60, 0, 35)`（脚本把 PartSpec 参数 `wall_hole_offset=27` 当作「距竖板底边 z=8 的相对高度」，放在全局 z=35）。
- **v3（`repair_round=2`，`llm_calls=4`）**：模型按 PartSpec `explicit_xy`（角点坐标系全局 `v=z`）改为 `z=27` → C1–C5 全 pass，`outcome=post_repair`。
- **⚠️ 诚实边注（人工复核口径）**：P02 的官方硬门禁是对**模型自己生成的 PartSpec** 判的；该 PartSpec 把「距竖板底边 27 mm」的**相对**高度写进了 schema 定义为**全局角点坐标**的 `explicit_xy`（`axis=y` 的 v 分量=全局 z），参数描述却写「27+8=35」。v2 按用户题面「高度 z=35」建了几何但被 C4 判错，v3 改成 z=27 才过门禁。也就是说：**P02 的 `post_repair` 在官方门禁下成立，但其竖板孔高 z=27 与题面要求的 z=35 差 8 mm**（属「规格坐标系口径 ↔ 题面」歧义，与上一轮 P05 的旧假阳性风险同类性质，如实记录，不抬分也不改判）。这也说明 `explicit_xy`（axis=y/x）的坐标系含义在 m3-v3 prompt 里仍值得写得更明确（留待后续 Prompt/校验器迭代）。

### 5.2 P06（一次通过，但触发了 1 次契约重试）

- clarify_spec：HTTP 200 `finish_reason=stop`，1 次调用通过（spec 合法、无需澄清）。
- **CodeGen attempt 1**：HTTP 200，但 `finish_reason=tool_calls`、`has_tool_calls=true`、`content=null` → 客户端按 F1.1 归类为可重试的 `LLMJsonContractError`（`content_null`）→ `_call_json` 有界契约重试（`contract_repair_attempts=1`，`llm_calls` 2→3）。
- **CodeGen attempt 2**：HTTP 200 `finish_reason=stop`、1390 字符合法 JSON → 预检（`lint_build123d_015` 0 条）通过 → v1 C1–C4 pass → **仍 `first_pass`**（`repair_rounds=0`）。

### 5.3 上一轮失败件本轮表现

| 件 | 上一轮（m3-v2+`5f05a40` / 8d6fbcb） | 本轮 m3-v3 | 说明 |
|---|---|---|---|
| P02 | `first_pass`(retryfix) / `clarifying`(8d6fbcb) | `post_repair`（2 轮） | 本轮 v1 漏 import、v2 C4 坐标系歧义（见 §5.1） |
| P07 | `needs_human`（retryfix，C4 双 tube 重复计孔）/ `first_pass`(8d6fbcb) | `first_pass`（2 调用） | m3-v3 小抄修正后一次通过；历史 C4 同轴去重修复（`7700c87`）也已在 HEAD |
| P06 | `first_pass`(retryfix) / `first_pass`+1 契约重试(8d6fbcb) | `first_pass`+1 契约重试 | 同类 `tool_calls`/空 content 契约重试再次出现且被有界重试救回 |

---

## 6. 复现命令（Key 只从保险箱按名注入环境变量，不落盘）

```bash
cd /workspace/ai-design-studio
export AIS_LLM_MODE=cloud AIS_LLM_PROVIDER=openai-compatible
export AIS_LLM_BASE_URL=https://api.megaseek.dev/v1 AIS_LLM_MODEL=deepseek-v4.1-flash
export AIS_LLM_TEMPERATURE=0.0 AIS_LLM_MAX_OUTPUT_TOKENS=16384 AIS_LLM_TIMEOUT_SECONDS=180
export AIS_LLM_MAX_RETRIES=2 AIS_MAX_REPAIR_ATTEMPTS=3 AIS_MAX_LLM_CALLS=8
export AIS_LLM_USER_AGENT="ai-design-studio-bench/1.0"
.venv/bin/python scripts/audit_m3_v3_prompts.py --verify-lock
export AIS_LLM_API_KEY="msk-$MEGASEEK_API_KEY"   # 按名读取；值仅内存注入
# 改参 0-LLM：
.venv/bin/python eval/run_benchmark.py --suite public --skip-llm --out /tmp/param.json
# 单件前台（300 s shell 上限内逐件落盘，再合并；无后台进程）：
.venv/bin/python /workspace/.scratch/megaseek-m3v3/run_chunk.py P01 /workspace/.scratch/megaseek-m3v3/chunks/part_P01.json /workspace/.scratch/megaseek-m3v3/sidecars/sidecar_P01.jsonl
# 合并总 JSON：
.venv/bin/python /workspace/.scratch/megaseek-m3v3/assemble_report.py
```

---

## 7. 落盘产物 & 哈希

| 路径 | 内容 |
|---|---|
| `/workspace/downloads/megaseek-benchmark-m3-v3-2026-12-31.json` | 官方 runner 格式完整原始报告（metadata + param_edits + llm_suite + 10 条 part_records + 三路对账 + sidecar 契约记录） |
| `docs/PHASE1_BENCHMARK_MEGASEK_M3_V3.md` | 本文件 |
| `/workspace/.scratch/megaseek-m3v3/chunks/part_P01..P10.json` | 每件官方 `run_llm_suite` 原始返回（逐件落盘，未重跑） |
| `/workspace/.scratch/megaseek-m3v3/sidecars/sidecar_P01..P10.jsonl` | 逐请求 sidecar 日志（HTTP 状态/耗时/`finish_reason`/`has_tool_calls`/usage + 契约记录 + 预检钩子 + version_meta 交叉核对） |
| `/workspace/.scratch/megaseek-m3v3/param_edits_only.json` | 官方 `--skip-llm` 改参报告原文 |
| `/workspace/.scratch/megaseek-m3v3/work/projects/projects/<Pxx>/` | 每件项目产物（`spec.json`、`versions/v*/`、`repair_log.json`、`measure.json`、`check.json`、STEP/STL） |
| `/workspace/.scratch/megaseek-m3v3/{env.sh,smoke.py,run_chunk.py,assemble_report.py}` | 本轮脚本（观测钩子不改评分） |

**新产物 SHA-256：**

- `/workspace/downloads/megaseek-benchmark-m3-v3-2026-12-31.json`：`1f731d6f3d79eb696e6da3150345b0ef2d587626debd3ed40bcc09d473d8ad23`

**历史文件未改动（哈希核对）：**

- `docs/schema/prompt_lock.m3_v2.json`：`8f8ce280d3494957ce47a4675dd6eabf9fd59f339294b8a14bd0b5f6f9f8d19b`（未改）
- `docs/schema/prompt_lock.m3_v3.json`：`f28b6dd32f18795c98fe43ca4a66a909757eea6294b8064763e8f9b5b335bf94`（`--verify-lock` → `ok=true`、`mismatches=[]`）
- `docs/PHASE1_BENCHMARK_MEGASEK.md`：`12cd58f2743d44d935ff867ce5b1687fed8a9bddfa55763ca0448fbad9e665ef`（未改）
- `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2.md`：`fb9373755b818df571a864c0115aa57456c0d2f88b6f8089f6927a34f2df3ac9`（未改）
- `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2_RETRYFIX.md`：`87c1c66133cd456bdd0a8fc9e6abae747e9f5447cdfd07f7439770022fe25c6c`（未改）
- `/workspace/downloads/megaseek-benchmark-2026-12-30.json`：`825b694cdd3b9c7e41fb022c5d3798574a4c586912ef3b63b4dcbfd56b24a113`（未改）
- `/workspace/downloads/megaseek-benchmark-m3-v2-2026-12-31.json`：`caf4fd95ce0c5589810b82fd4684949b89255350631affc72272763afd6b7b1b`（未改）
- `/workspace/downloads/megaseek-benchmark-m3-v2-retryfix-2026-12-31.json`：`a85872bdc3fdcc18226cffc0ca98f08ffc5537b1f939cac03309b9dd9346162d`（未改）
- `/workspace/downloads/megaseek-benchmark-8d6fbcb-2026-12-31.json`：`2af2cbe7da1a44a31d174d1462d3eb9d9ed41eb07299fc39327f3f56b0e6f0a8`（未改）

---

## 8. 纪律确认

- 先核验通过：`git HEAD = 15acfbc…` 且工作区干净；`audit_m3_v3_prompts.py --verify-lock` → `ok=true`、`lock_sha256=f28b6dd3…35bf94`；`prompt_lock.m3_v2.json` 哈希仍 `8f8ce280…8d19b`。
- 未读 `/workspace/.private/`；未复跑任何 held-out；未改写历史 4 轮报告；未执行 `vault delete-secret`（`MEGASEEK_API_KEY` 仍在 `state=ready`）；未 `git commit` / `git push`；未发任何 Pachat 消息。
- 新增文件仅：本报告 `docs/PHASE1_BENCHMARK_MEGASEK_M3_V3.md` + `/workspace/downloads/megaseek-benchmark-m3-v3-2026-12-31.json`（+ gitignored 的 `/workspace/.scratch/megaseek-m3v3/` 运行产物）。
- 密钥值扫描（`/workspace/downloads`、`/workspace/ai-design-studio`、`/workspace/.scratch/megaseek-m3v3`）：**0 命中**。
