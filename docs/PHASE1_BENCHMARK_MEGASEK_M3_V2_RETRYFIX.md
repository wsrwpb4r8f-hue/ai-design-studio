# Phase 1 公开 10 件真实 LLM 基准（m3-v2 + `5f05a40` 重试/回填修复）—— MegaSeek `deepseek-v4.1-flash` 实跑记录与三轮对照

> 实跑时间：**2026-12-31 10:35:40–10:44:46（Asia/Shanghai，UTC 02:35:40–02:44:46）**；改参套 0-LLM 子套先于 10:35:34 完成
> 运行器：`eval/run_benchmark.py` 的官方函数（`load_suite` / `run_llm_suite` / `build_run_metadata`），**未改动评分与判定逻辑**
> 代码版本：分支 `feat/phase1-m5-prep-10parts`，开跑时 HEAD `98ca742`（含 `5f05a40` 及 `a1c23e4`；未 commit、未 push）。备注：运行期间 10:40:50 另一并行任务在同一分支提交了 `45cc27b`（仅动 `ais/api_v2_contract.py` / `docs/WEB_UI_V2_API_CONTRACT.md` / `pyproject.toml` / 相关测试），`git diff 98ca742 45cc27b -- ais/pipeline ais/checks ais/llm eval tests/parts scripts docs/schema` 为空——基准相关代码与 `98ca742` 完全一致，本次结果不受影响。
> 机器可读原始报告：`/workspace/downloads/megaseek-benchmark-m3-v2-retryfix-2026-12-31.json`
> 对照组（历史，均未改动）：m3-v1 → `docs/PHASE1_BENCHMARK_MEGASEK.md` + `/workspace/downloads/megaseek-benchmark-2026-12-30.json`；m3-v2 → `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2.md` + `/workspace/downloads/megaseek-benchmark-m3-v2-2026-12-31.json`
> 机密处理：API Key 从保险箱已保存的 named secret `MEGASEEK_API_KEY` 按名注入环境变量 `AIS_LLM_API_KEY`（仅内存），全程未打印、未 echo、未写入任何文件/日志/报告；**按用户要求保留 `MEGASEEK_API_KEY`，本次未执行任何 `vault delete-secret`**；收尾对 `/workspace/downloads`、`/workspace/ai-design-studio`、`/workspace/.scratch/megaseek-m3v2-retryfix` 全量扫描密钥值 → **0 命中**。

---

## 0. 本次相对 m3-v2 只多了一个代码修复 `5f05a40`（Prompt 与口径零改动）

| 项 | m3-v2（上一轮 2026-12-31 10:05） | **m3-v2 + `5f05a40`（本次）** |
|---|---|---|
| 代码 | HEAD `289d628` | HEAD `98ca742`（`5f05a40`：CodeGen 缺 `script` 字段纳入 `_call_json` 有界重试；`run_llm_suite` 异常分支回填 `llm_calls`；新增 `contract_repair_attempts` 计数） |
| Prompt 模板 | `m3-v2`，`CLARIFY_AND_SPEC_PROMPT 65e9e67b…` | **完全相同**（4 个模板哈希与 m3-v2 一字不差：CLARIFY `65e9e67b…`、GENERATE_SCRIPT `c590453c…`、REPAIR `75ea6366…`、CHEATSHEET `d66488e9…`） |
| Prompt 锁 | `verify-lock ok=true` | `scripts/audit_m3_v2_prompts.py --verify-lock` → **`ok=true`、`mismatches=[]`**、lock `8f8ce280…`（`lock_id=m3-v2-prompt-lock`） |
| 断言/口径 | `c8e5808` + `d881098` | 不变 |
| 其余口径 | Base URL、模型、temperature=0.0、max_output_tokens=16384、timeout=180、User-Agent、每件 1 轮、`MAX_REPAIR=3`、`MAX_LLM_CALLS=8`、tolerance 0.01 mm、`prompt_version=m5-v1` | **完全相同**（未改） |

`5f05a40` 的行为要点（本次实跑实际触发过）：
- `_call_json(..., validate=...)` 对「JSON 合法但缺非空字符串 `script`」的 CodeGen/修复回复做**有界重试**（最多 `JSON_CALL_MAX_ATTEMPTS=2` 次尝试，每次尝试都先过 `_count_llm_call()`，不会突破 `MAX_LLM_CALLS=8`）；重试时把被拒回复（截断并清洗疑似密钥）和契约错误原因回填给模型要求重出严格 JSON。
- 触发重试时 `contract_repair_attempts += 1`（仅真正发起重试才计），并在 `version_meta.json` / `repair_log.json` / 记录中落盘。
- `run_llm_suite` 的异常分支现在会把在途请求已花掉的 `llm_calls` 回填进 record（上一轮 P02/P05/P07 记 0 的问题不再出现）。

---

## 1. 本次配置（与前两轮严格同口径）

| 项 | 值 |
|---|---|
| Suite | `public`，`P01`–`P10`（`tests/parts/prompts.json`，`prompt_version=m5-v1`，模板 `m3-v2`） |
| Base URL | `https://api.megaseek.dev/v1`（OpenAI Chat Completions 兼容） |
| Model | `deepseek-v4.1-flash`（免费线） |
| Temperature | `0.0`（`temperature_fixed_zero=true`） |
| 最大输出 | `AIS_LLM_MAX_OUTPUT_TOKENS=16384` |
| 超时 | `AIS_LLM_TIMEOUT_SECONDS=180` |
| User-Agent | `Mozilla/5.0 (compatible; AIDesignStudio/0.1)` |
| 轮次 / 修复 | 每件恰好 1 轮；`MAX_REPAIR_ROUNDS=3`、`MAX_LLM_CALLS=8`、`MAX_CLARIFY_QUESTIONS=3` |
| 沙箱/引擎 | Linux 沙箱 + `build123d 0.15.0` + `nanocct 8.0.2.2` |
| 冒烟探针 | 实跑前 1 条最小请求：**HTTP 200**、`finish_reason=stop`、`content="ok"`（非空）、4.54 s |
| 执行方式 | shell 单命令上限 300 s → 同一 `settings`/prompt/端点/work dir，经官方 `run_llm_suite({pid: part})` 按件顺序逐件调用，每件只跑一次，逐件落盘后合并为官方格式报告（`metadata.execution_note`） |
| 改参套（0-LLM） | `eval/run_benchmark.py --suite public --skip-llm`，单独计分，不混入 LLM 通过率 |

---

## 2. 真实原始计数（不造假、不补分）

| 指标 | m3-v1 | m3-v2 | **m3-v2 + `5f05a40`（本次）** | 定版合格线 | 是否达线 |
|---|---|---|---|---|---|
| **`first_pass`（一次通过，repair_rounds==0）** | `0/10`（0.0%） | `6/10`（60.0%） | **`9/10`（90.0%）** | ≥ 8/10 | ✅ **达线** |
| **`post_repair`（修复后 ≤3 次通过，含一次通过）** | `1/10`（10.0%，旧假阳性） | `7/10`（70.0%） | **`9/10`（90.0%）** | ≥ 9/10 | ✅ **达线** |
| **`param_edits`（0-LLM 改参，单独计分）** | `20/20` | `20/20` | **`20/20`**（`llm_calls=0`，tolerance 0.01 mm，67.63 s） | — | ✅ 全过 |

- **LLM 调用**：record `llm_calls` 合计 **24 次**（P01–P06、P08–P10 各 2 次 = 18；P07 6 次）；本次 10 件全部走正常返回路径（无异常分支），逐版本 `version_meta.json` 的 `llm_calls` 增量与 record 完全对得上（P07：v1=2 → v2=4 → v3=5 → v4=6），**record 总计 24 = 实际调用总计 24，完全一致**。
- **`contract_repair_attempts` 合计：1**（仅 P07 的修复轮 1：修复请求第一次回复缺 `script` 字段，触发 1 次契约重试，第 2 次成功，`llm_calls` 2→4；该件其后仍因 C4 失败，见 §4）。
- **`json_repair_attempts` 合计：0**；clarify 轮次合计 **0**（10 件均未追问）。
- 10 件累计耗时：**491.76 s**（纯 LLM 轮，逐件 `duration_s` 之和；墙钟 10:35:40–10:44:46 约 9 分 06 秒）；改参套 0-LLM 耗时 **67.63 s**。
- 两项合格线判定：`first_pass_meets_bar=true`、`post_repair_meets_bar=true` → **两条线都达到**。

---

## 3. 逐件三轮对照表（m3-v1 → m3-v2 → m3-v2 + `5f05a40`，真实原始记录）

| 件 | 题面 | m3-v1（结果 / 修复轮 / 调用 / 耗时 s） | m3-v2（结果 / 修复轮 / 调用 / 耗时 s） | **m3-v2+`5f05a40`（结果 / 修复轮 / 调用 / 耗时 s）** | 本次 C1–C5 | 本次失败主因 |
|---|---|---|---|---|---|---|
| P01 | 安装板 100×60×8 四角 Ø6@10 R5 | ❌ `spec_invalid`（R1）/ 0 / 1 / 12.50 | ✅ first_pass / 0 / 2 / 24.23 | ✅ **first_pass** / 0 / 2 / 26.71 | C1–C4 pass，C5 n/a | — |
| P02 | L 形支架 | ❌ `spec_invalid`（R1+R2）/ 0 / 1 / 36.61 | ❌ `LLM_CONTRACT_ERROR`（缺 `script`）/ 0 / 2（记录 0）/ 42.74 | ✅ **first_pass** / 0 / 2 / 45.24 | C1–C5 全 pass（C5 pass；C2/C3 带 `MULTI_BOX_Z_STACKED` 保守包络假设记录） | — |
| P03 | 圆形法兰 Ø120×12 中心 Ø40 + 6×Ø10@PCD90 | ❌ `spec_invalid`（R3）/ 0 / 1 / 24.77 | ✅ first_pass / 0 / 2 / 20.68 | ✅ **first_pass** / 0 / 2 / 35.83 | C1–C4 pass，C5 n/a | — |
| P04 | 顶部开口外壳 120×80×40 壁厚 3 | ❌ `spec_invalid`（R1）/ 0 / 1 / 20.57 | ✅ first_pass / 0 / 2 / 44.56 | ✅ **first_pass** / 0 / 2 / 42.63 | C1–C5 全 pass（C5 pass；C2/C3 带 `MULTI_BOX_ARRAY_COPLANAR` 包络假设记录） | — |
| P05 | 阶梯轴 总长 100（Ø20×60 + 2×Ø12×20） | ✅ post_repair（旧 `expected_bbox` 假阳性风险）/ 2 / 4 / 97.82 | ❌ `LLM_CONTRACT_ERROR`（缺 `script`）/ 0 / 2（记录 0）/ 26.32 | ✅ **first_pass** / 0 / 2 / 29.84 | C1–C4 pass，C5 n/a；**bbox 实测 [20, 20, 100]、体积 23373.449（解析值一致）**，新口径下无假阳性 | — |
| P06 | 圆盘 Ø80×10 中心 Ø20 + 4×Ø8@PCD60 | ❌ `spec_invalid`（R1）/ 0 / 1 / 27.01 | ✅ post_repair / 2 / 4 / 64.59 | ✅ **first_pass** / 0 / 2 / 43.93 | C1–C4 pass，C5 n/a；bbox [80,80,10]、体积 45113.2705（rel_error 3.9e-14）、5 孔全对 | — |
| P07 | 带法兰轴套 Ø30×40 + Ø45×6 法兰 + Ø18 通孔 | ❌ `spec_invalid`（R1）/ 0 / 1 / 24.28 | ❌ `LLM_CONTRACT_ERROR`（缺 `script`）/ 0 / 2（记录 0）/ 22.83 | ❌ **needs_human**（`CHECK_FAILED`）/ 3 / 6（含契约重试 +1）/ 160.69 | C1/C2/C3 pass，**C4 fail**，C5 n/a | **other：C4 对同轴双 `tube` 特征重复计「孔」**（详见 §4.1） |
| P08 | 桥接块 80×40×20 + 20×20 通槽 + 4×Ø6 | ❌ `spec_invalid`（R1）/ 0 / 1 / 22.84 | ✅ first_pass / 0 / 2 / 36.12 | ✅ **first_pass** / 0 / 2 / 35.11 | C1–C4 pass，C5 n/a | — |
| P09 | 散热底座 60×60×5 + 5 片 60×2×20 鳍片 | ❌ `spec_invalid`（R1+R2）/ 0 / 1 / 46.68 | ✅ first_pass / 0 / 2 / 38.77 | ✅ **first_pass** / 0 / 2 / 41.87 | C1–C4 pass，C5 n/a | — |
| P10 | 带沉孔连接板 100×50×10 + 2×Ø6.6 + Ø11 深 4 沉孔 | ❌ `spec_invalid`（R1）/ 0 / 1 / 23.85 | ✅ first_pass / 0 / 2 / 30.34 | ✅ **first_pass** / 0 / 2 / 29.91 | C1–C4 pass，C5 n/a | — |

> 注 1：本次 9 件通过均为官方运行器 C1–C5 硬门禁 `passed=true`、`outcome=first_pass`、`state=PREVIEW_READY`，生成物落在 `/workspace/.scratch/megaseek-m3v2-retryfix/work/projects/projects/<Pxx>/`。
> 注 2：`C5 not_applicable` 的 7 件（P01/P03/P05/P06/P07/P08/P09/P10 中除 P02/P04 外）是 PartSpec 未声明 `wall_thickness` 参数；`C5-approx` 为 warning（仅报告、不设门禁），近似最小壁厚分别为 P01 7.02 / P03 9.96 / P05 11.98 / P06 5.96 / P07 5.99 / P08 7.01 / P09 2.00 / P10 6.00 mm，均 ≥ 各自 `min_wall` 约束（P05 未声明 min_wall）。
> 注 3：P02、P04 声明了 `wall_thickness`，本次 **C5 门禁 pass**（P02 近似 8.0 mm ≥ 1.5；P04 3.0 mm ≥ 3.0）。

---

## 4. 失败原因分类（本次 10 件）

### 4.1 主归因计数：**R1 = 0，R2 = 0，R3 = 0，other = 1**（通过 9 件，全部为一次通过）

| 类别 | 件数 | 涉及件 | 说明 |
|---|---:|---|---|
| R1（`constraints[].id` 正则） | 0 | — | — |
| R2（`axis` 只允许在特定特征分支） | 0 | — | — |
| R3（圆柱/圆盘基体孔的 `tube` + `polar_array`） | 0 | — | — |
| **other：C4 同轴双 tube 重复计孔（规格建模 ↔ 断言口径不一致）** | **1** | **P07** | 见下 |
| CodeGen 输出契约失败（`LLM_CONTRACT_ERROR`） | **0** | — | 上一轮 P02/P05/P07 三件此因，本次 0 件（P02/P05 一次通过；P07 在修复轮触发 1 次契约重试并成功拿到脚本） |
| max_output_tokens 截断 | 0 | — | 无空内容/截断 |

**P07 失败详情（如实保留 fail，不抬分）：**
- Spec（1 次 clarify/spec 调用通过）把带法兰轴套建模为**两个同轴 `tube` 特征**：`F1` 管身（Ø30×40）与 `F2` 法兰（Ø45×6），两者 `inner_diameter` 都引用同一参数 `bore_d=18`。
- **v1（首次 CodeGen，2 次调用，`repair_round=0`）**：脚本几何与尺寸完全正确——bbox `[45, 45, 40]`、体积 `23397.0113`、C1/C2/C3 pass，Ø18 z 轴通孔在 (0,0)。但 `expected_holes()` 对每个 `tube` 特征各生成一条期望孔（`F1:bore`、`F2:bore`，同一 Ø18 同轴），而实测把同轴圆柱面合并成 **1 个** Ø18 孔，且每个实测孔只能匹配一条期望（`used` 去重）→ `missing/mismatched hole F2:bore`，**C4 fail**。
- **修复轮 1 → v2**（`llm_calls` 2→4，`contract_repair_attempts` 0→1）：修复调用第 1 次回复是合法 JSON 但缺非空 `script` → **`5f05a40` 的契约重试实际触发并生效**（补一条 assistant 原回复 + 契约错误说明后重试），第 2 次拿到脚本；脚本改为把通孔拆成法兰段与管身段两段减法。实测仍是合并后的 1 个 Ø18 孔，C4 仍 fail（bbox/体积不变）。
- **修复轮 2 → v3**（`llm_calls` 4→5）：模型猜测用 `BuildPart(clean=False)` 保留分段圆柱面 → 沙箱 `EXEC_CRASH: TypeError: BuildPart.__init__() got an unexpected keyword argument 'clean'`（`build123d 0.15.0` 不支持该参数）。
- **修复轮 3 → v4**（`llm_calls` 5→6）：回到分段减法，构造成功（C1/C2/C3 pass，bbox `[45,45,40]`、体积 `23397.0113`、1 个 Ø18 孔），C4 仍报缺 `F2:bore` → 3 轮修复用尽，`state=NEEDS_HUMAN`、`outcome=needs_human`。
- **归因**：不是模型画错尺寸（几何、体积、孔径、孔位全对），也不是 `LLM_CONTRACT_ERROR`；是 **PartSpec 用两个重叠同轴 `tube` 表达「管身+法兰+一条通孔」时，`ais/checks/assertions.py::expected_holes()` 按特征逐个生成 `:bore` 期望、不按同轴同径去重，而实测孔已合并** 的口径冲突（同类风险：`c8e5808` 解决了同轴堆叠包围盒求和，但期望孔列表未做同轴去重）。这属于后续可以讨论的断言/规格健壮性点，**本次未改评分与断言逻辑**，如实记 P07 失败（0/1）。

### 4.2 上一轮失败件本次表现（重点关注 P02 / P05 / P07 / P06）

| 件 | 上一轮 m3-v2 | 本次 | 变化原因 |
|---|---|---|---|
| **P02** | `LLM_CONTRACT_ERROR`（CodeGen 缺 `script`，record 0 调用） | ✅ **first_pass**，2 调用，`contract_repair_attempts=0` | 本次 CodeGen 首回复即含合法 `script`，未触发重试；几何/体积（64651.68）、bbox `[80,50,60]`、4×Ø5 孔全过，C5 pass |
| **P05** | `LLM_CONTRACT_ERROR`（同上） | ✅ **first_pass**，2 调用，`contract_repair_attempts=0` | 首次回复即合规；同轴堆叠求和口径下 bbox `[20,20,100]`、体积 23373.449 与解析值一致，无假阳性 |
| **P06** | `post_repair`（2 修复轮 / 4 调用） | ✅ **first_pass**，2 调用，0 修复 | 本次首版脚本一次通过（体积 45113.2705，5 孔：中心 Ø20 + 4×Ø8@PCD60 全对） |
| **P07** | `LLM_CONTRACT_ERROR`（CodeGen 缺 `script`） | ❌ `needs_human`（3 修复轮 / 6 调用，含 1 次契约重试） | 契约重试修复已实际生效（修复轮 1 缺 `script` → 重试成功），但暴露 C4 同轴双 tube 重复计孔问题，见 §4.1 |

### 4.3 三轮差异解读（如实）

1. **`5f05a40` 的重试与回填都按设计工作**：P07 修复轮 1 实际触发 1 次 `contract_repair_attempts` 并成功续上脚本（若没有该修复，该轮会直接抛 `LLM_CONTRACT_ERROR` 终止）；所有 10 件 `llm_calls` record 是否与实际一致的问题，本次因无异常分支且逐版本增量核对（P07: 2→4→5→6）**完全相等（24 = 24）**。
2. **成绩达线**：`first_pass 9/10 ≥ 8/10`、`post_repair 9/10 ≥ 9/10`，两条合格线均达到；m3-v2 的 7/10 → 9/10 主要来自 P02/P05 一次通过 + P06 首次通过；P07 从「契约失败」前移到「几何已正确但 C4 重复计孔」。
3. **不挑选、不重跑**：10 件均只跑 1 次、temperature=0.0、同一口径；P07 的 C4 fail 如实保留，未做任何人工修正。

---

## 5. 复现命令（Key 只从保险箱按名注入环境变量，不落盘）

```bash
cd /workspace/ai-design-studio
# 保险箱 named secret MEGASEEK_API_KEY（sites=any）按名读取即注入，值不出现
export AIS_LLM_MODE=cloud AIS_LLM_PROVIDER=openai-compatible
export AIS_LLM_BASE_URL=https://api.megaseek.dev/v1 AIS_LLM_MODEL=deepseek-v4.1-flash
export AIS_LLM_TEMPERATURE=0.0 AIS_LLM_MAX_OUTPUT_TOKENS=16384 AIS_LLM_TIMEOUT_SECONDS=180
export AIS_LLM_USER_AGENT="Mozilla/5.0 (compatible; AIDesignStudio/0.1)"
.venv/bin/python scripts/audit_m3_v2_prompts.py --verify-lock
export AIS_LLM_API_KEY="msk-$MEGASEEK_API_KEY"   # 按名读取；值仅内存注入
# 改参 0-LLM：
.venv/bin/python eval/run_benchmark.py --suite public --skip-llm --out /tmp/param.json
# 全量（无 300 s 限制的环境可一次跑完）：
.venv/bin/python eval/run_benchmark.py --suite public --out /tmp/megaseek-benchmark-m3-v2-retryfix.json
```

---

## 6. 落盘产物

| 路径 | 内容 |
|---|---|
| `/workspace/downloads/megaseek-benchmark-m3-v2-retryfix-2026-12-31.json` | 官方 runner 格式的完整原始报告（metadata + param_edits + llm_suite 两率 + 10 条 part_records） |
| `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2_RETRYFIX.md` | 本文件 |
| `/workspace/.scratch/megaseek-m3v2-retryfix/chunks/part_P01..P10.json` | 每件官方 `run_llm_suite` 原始返回（逐件落盘，未重跑） |
| `/workspace/.scratch/megaseek-m3v2-retryfix/param_edits_only.json` | 官方 `--skip-llm` 改参报告原文 |
| `/workspace/.scratch/megaseek-m3v2-retryfix/work/projects/projects/<Pxx>/` | 每件项目产物（`spec.json`、`versions/v*/`、`repair_log.json`、`measure.json`、`check.json`、STEP/STL） |

### 未改动历史文件（哈希核对）

- `docs/PHASE1_BENCHMARK_MEGASEK.md`：`sha256 12cd58f2…e665ef`，未改。
- `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2.md`：`sha256 fb937375…df3ac9`，未改。
- `/workspace/downloads/megaseek-benchmark-2026-12-30.json`：`sha256 825b694c…b24a113`，未改。
- `/workspace/downloads/megaseek-benchmark-m3-v2-2026-12-31.json`：`sha256 caf4fd95…6b7b1b`，未改。
- 未执行 `git commit` / `git push`；未发送任何 Pachat 消息；未跑 held-out 题；未删除保险箱 `MEGASEEK_API_KEY`。
