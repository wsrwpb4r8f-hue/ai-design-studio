# Phase 1 公开 10 件真实 LLM 基准（m3-v2）—— MegaSeek `deepseek-v4.1-flash` 实跑记录与 m3-v1 对照

> 实跑时间：**2026-12-31 10:05–10:12（Asia/Shanghai，UTC 02:05–02:12）**
> 运行器：`eval/run_benchmark.py` 的官方函数（`load_suite` / `run_llm_suite` / `run_param_edit_suite` / `build_run_metadata`），**未改动评分与判定逻辑**
> 代码版本：分支 `feat/phase1-m5-prep-10parts`，HEAD `289d628`（工作区干净，未 commit、未 push）
> 机器可读原始报告：`/workspace/downloads/megaseek-benchmark-m3-v2-2026-12-31.json`
> 对照组（m3-v1，历史）：`docs/PHASE1_BENCHMARK_MEGASEK.md` + `/workspace/downloads/megaseek-benchmark-2026-12-30.json` —— **本次未改动任何历史报告/历史 JSON**
> 机密处理：API Key 来自一次性 `secret_once` 卡片（`MEGASEEK_API_KEY`），仅以环境变量注入内存（`AIS_LLM_API_KEY`），全程未打印、未 echo、未写入任何文件/日志/报告；收尾已执行 `vault delete-secret MEGASEEK_API_KEY` 并复核 vault **0 个 named secret**；删除前对 `/workspace/downloads`、`/workspace/ai-design-studio`、`/workspace/.scratch/megaseek-m3v2` 共 **1665** 个文件做密钥值扫描 → **0 命中**；删除后对新报告/JSON/scratch 的 152 个文件按 `msk-[A-Za-z0-9_-]{8,}` 形态复核 → **0 命中**。

---

## 0. 本次相对 m3-v1 只改了「口径内的两处修复」（其余完全一致）

| 项 | m3-v1（2026-12-30） | m3-v2（本次 2026-12-31） |
|---|---|---|
| Prompt 模板 | `PROMPT_VERSION=m3-v1` | `PROMPT_VERSION=m3-v2`（`CLARIFY_AND_SPEC_PROMPT` 新增 R1/R2/R3 三条带正反例硬规则 + 同轴堆叠约定；其余 3 个模板哈希不变） |
| `ais/checks/assertions.py` | `expected_bbox` 对同轴多段圆柱取 `max(单段高)`；multi-box 取 `max` | `c8e5808`：同轴 `cylinder/tube` 轴向**堆叠求和**；`d881098`：multi-box / box_array 包络启发式收紧并显式记录 `assumptions` |
| Prompt 模板哈希 | `CLARIFY_AND_SPEC_PROMPT d9691ecb…` | `CLARIFY_AND_SPEC_PROMPT 65e9e67b…`（其余 3 个与 v1 相同） |
| Prompt 锁 | — | `scripts/audit_m3_v2_prompts.py --verify-lock` → `ok=true`、`mismatches=[]`、lock `docs/schema/prompt_lock.m3_v2.json`（`lock_sha256 8f8ce280…`） |
| 其余口径 | Base URL、模型、temperature=0.0、max_output_tokens=16384、每件 1 轮、MAX_REPAIR=3、MAX_LLM_CALLS=8、tolerance 0.01 mm、User-Agent、prompt_version=`m5-v1` | **完全相同**（未改） |

---

## 1. 本次配置（与昨晚严格同口径）

| 项 | 值 |
|---|---|
| Suite | `public`，`P01`–`P10`（`tests/parts/prompts.json`，`prompt_version=m5-v1`，模板 **`m3-v2`**） |
| Base URL | `https://api.megaseek.dev/v1`（OpenAI Chat Completions 兼容） |
| Model | `deepseek-v4.1-flash`（免费线） |
| Temperature | `0.0`（`temperature_fixed_zero=true`） |
| 最大输出 | **`AIS_LLM_MAX_OUTPUT_TOKENS=16384`**（与昨晚最终轮一致；推理模型 hidden reasoning token 计入 max_tokens） |
| 超时 | `AIS_LLM_TIMEOUT_SECONDS=180` |
| User-Agent | `Mozilla/5.0 (compatible; AIDesignStudio/0.1)` |
| 轮次 / 修复 | 每件恰好 1 轮；`MAX_REPAIR_ROUNDS=3`、`MAX_LLM_CALLS=8`、`MAX_CLARIFY_QUESTIONS=3` |
| 沙箱/引擎 | Linux 沙箱 + `build123d 0.15.0` + `nanocct 8.0.2.2` |
| 冒烟探针 | 实跑前 1 条最小请求：**HTTP 200**、`finish_reason=stop`、`content="ok"`（非空）、6.16 s |
| 执行方式 | shell 单命令上限 300 s → 同一 `settings`/prompt/端点/work dir，经官方 `run_llm_suite({pid: part})` 按件顺序逐件调用，每件只跑一次，逐件落盘后合并为官方格式报告（`metadata.execution_note`） |
| 改参套（0-LLM） | `eval/run_benchmark.py --suite public --skip-llm`，单独计分，不混入 LLM 通过率 |

---

## 2. 真实原始计数（不造假、不补分）

| 指标 | m3-v1（昨晚） | **m3-v2（本次）** | 定版合格线 | 是否达线 |
|---|---|---|---|---|
| **`first_pass`（一次通过，repair_rounds==0）** | `0/10`（0.0%） | **`6/10`（60.0%）** | ≥ 8/10 | ❌ |
| **`post_repair`（修复后 ≤3 次通过，含一次通过）** | `1/10`（10.0%，且为 P05 旧假阳性） | **`7/10`（70.0%）** | ≥ 9/10 | ❌ |
| **`param_edits`（0-LLM 改参，单独计分）** | `20/20 passed` | **`20/20 passed`**（`llm_calls=0`，tolerance 0.01 mm，69.57 s） | — | ✅ 全过 |

- **LLM 调用**：record 字段合计 **16 次**（P01/03/04/08/09/10 各 2 次 + P06 4 次）；另有 P02/P05/P07 三件在 `run_llm_suite` 异常分支里 `llm_calls` 记为 0（详见 §4.1），其实际各发生 2 次调用（1 次 clarify/spec 成功 + 1 次 codegen 契约失败）→ **实际调用合计 22 次**。
- `json_repair_attempts` 合计：**0**；clarify 轮次合计：**0**（10 件均未追问）。
- 10 件累计耗时：**351.18 s**（纯 LLM 轮，逐件 `duration_s` 之和）；改参套 0-LLM 耗时 **69.57 s**。
- 两项合格线判定：`first_pass_meets_bar=false`、`post_repair_meets_bar=false`。
- 对比结论：`first_pass 0/10 → 6/10`、`post_repair 1/10（含假阳性）→ 7/10`，**Spec-First 门禁的 9 件 `spec_invalid` 全部消失（0 件）**；新暴露的失败全部发生在 **CodeGen 输出契约**（3 件）。

---

## 3. 逐件对照表（m3-v1 → m3-v2，真实原始记录）

| 件 | 题面 | m3-v1（结果 / 修复轮 / LLM calls / 耗时 s） | **m3-v2（结果 / 修复轮 / LLM calls / 耗时 s）** | m3-v2 C1–C5 | m3-v2 失败主因 |
|---|---|---|---|---|---|
| P01 安装板 100×60×8 四角 Ø6@10 R5 | | ❌ `spec_invalid`（R1 `constraints[0].id=C1`）/ 0 / 1 / 12.50 | ✅ **first_pass** / 0 / 2 / 24.23 | C1–C4 pass，C5 n/a | — |
| P02 L 形支架 | | ❌ `spec_invalid`（R1+R2）/ 0 / 1 / 36.61 | ❌ `LLM_CONTRACT_ERROR` / 0 / 2（记录 0）/ 42.74 | —（未进入沙箱） | **other**：CodeGen JSON 合法但缺非空 `script` 字段（Spec 已通过、state=`SPEC_READY`） |
| P03 圆形法兰 Ø120×12 中心 Ø40 + 6×Ø10@PCD90 | | ❌ `spec_invalid`（R3 `explicit_xy` 圆柱孔）/ 0 / 1 / 24.77 | ✅ **first_pass** / 0 / 2 / 20.68 | C1–C4 pass，C5 n/a | — |
| P04 顶部开口外壳 120×80×40 壁厚 3 | | ❌ `spec_invalid`（R1）/ 0 / 1 / 20.57 | ✅ **first_pass** / 0 / 2 / 44.56 | C1–C4 pass，**C5 pass**（壁 3.0 mm 平面实测 3.0000） | —（C2/C3 带 `MULTI_BOX_ARRAY_COPLANAR` 包络假设记录，已入 check message，不抬分） |
| P05 阶梯轴 总长 100（Ø20×60 + 2×Ø12×20） | | ✅ `post_repair`（旧 `expected_bbox` 假阳性风险）/ 2 / 4 / 97.82 | ❌ `LLM_CONTRACT_ERROR` / 0 / 2（记录 0）/ 26.32 | —（未进入沙箱） | **other**：同 P02（CodeGen 缺 `script`） |
| P06 圆盘 Ø80×10 中心 Ø20 + 4×Ø8@PCD60 | | ❌ `spec_invalid`（R1）/ 0 / 1 / 27.01 | ✅ **post_repair** / **2** / 4 / 64.59 | C1–C4 pass，C5 n/a | 见 §4.2（v1 `EXEC_CRASH` → v2 C2 体积偏差 4.57% → v3 通过） |
| P07 带法兰轴套 Ø30×40 + Ø45×6 法兰 + Ø18 通孔 | | ❌ `spec_invalid`（R1）/ 0 / 1 / 24.28 | ❌ `LLM_CONTRACT_ERROR` / 0 / 2（记录 0）/ 22.83 | —（未进入沙箱） | **other**：同 P02（CodeGen 缺 `script`） |
| P08 桥接块 80×40×20 + 20×20 通槽 + 4×Ø6 | | ❌ `spec_invalid`（R1）/ 0 / 1 / 22.84 | ✅ **first_pass** / 0 / 2 / 36.12 | C1–C4 pass，C5 n/a | — |
| P09 散热底座 60×60×5 + 5 片 60×2×20 鳍片 | | ❌ `spec_invalid`（R1+R2）/ 0 / 1 / 46.68 | ✅ **first_pass** / 0 / 2 / 38.77 | C1–C4 pass，C5 n/a | — |
| P10 带沉孔连接板 100×50×10 + 2×Ø6.6 + Ø11 深 4 沉孔 | | ❌ `spec_invalid`（R1）/ 0 / 1 / 23.85 | ✅ **first_pass** / 0 / 2 / 30.34 | C1–C4 pass，C5 n/a | — |

> 注 1：m3-v2 的 7 件通过全部为官方运行器 C1–C5 硬门禁判定 `passed=true`，`outcome ∈ {first_pass, post_repair}`，`state=PREVIEW_READY`，生成物（spec/script/STEP/STL/measure/check）落在 `/workspace/.scratch/megaseek-m3v2/work/projects/projects/<Pxx>/`。
> 注 2：`C5 not_applicable` 的 6 件是 PartSpec 未声明 `wall_thickness` 参数（校验器口径如此）；近似最小壁厚 `C5-approx` 为 warning（仅报告，不设门禁），各件近似值：P01 7.02 / P03 9.96 / P06 5.96 / P08 7.01 / P09 2.00 / P10 6.00 mm，均 ≥ 各自 `min_wall` 约束。
> 注 3：`spec.json` 与参考件 `tests/parts/Pxx.json` 的关键尺寸、特征类型、孔位/孔数一致（P01 100×60×8 + corners Ø6 inset10 + R5；P03 tube Ø120/Ø40 + 6×Ø10 polar PCD90；P04 底 3 + 壁 3 高 37 开口箱 + 4×Ø4；P06 tube Ø80/Ø20 + 4×Ø8 PCD60；P08 80×40×20 + 20×20 槽 + 4×Ø6；P09 底 5 + 5 鳍片 2×20 间距 12；P10 100×50×10 + 2×Ø6.6 + Ø11×4 沉孔），P05 阶梯轴本次未进入几何阶段。

---

## 4. 失败原因分类（本次 10 件）

### 4.1 主归因计数：**R1 = 0，R2 = 0，R3 = 0，other = 3**（通过 7 件：6 一次通过 + 1 修复后通过）

| 类别 | 件数 | 涉及件 | 说明 |
|---|---:|---|---|
| R1（`constraints[].id` 正则） | 0 | — | m3-v2 规则生效：**0 件**再出现 `C1/C2` 大写编号被 Schema 拒 |
| R2（`axis` 只允许在特定特征分支） | 0 | — | **0 件** |
| R3（圆柱/圆盘基体孔的 `tube` + `polar_array`） | 0 | — | **0 件**（P03/P06 一次通过/修复通过） |
| **other：CodeGen 输出契约失败（`LLM_CONTRACT_ERROR`）** | **3** | P02、P05、P07 | 官方运行器记录 `error_code=LLM_CONTRACT_ERROR`，`error_message="LLM response JSON must contain a non-empty string field 'script'"`。三件的 clarify/spec 调用均**成功**（`spec.json` 已写出、项目 state=`SPEC_READY`），随后 CodeGen 调用的响应是**合法 JSON 但缺少非空字符串 `script` 字段**，被 `ais/pipeline/agent.py::_extract_script` 抛出 `AgentLLMContractError`，`run_llm_suite` 捕获异常后该件直接记失败（0 修复轮）。 |
| max_output_tokens 截断 | 0 | — | 本次 16384 预算下无空内容/截断（与昨晚 2048 探针的 `LLM_CONTRACT_ERROR` 不同类）。 |

> 说明 1：三件 `LLM_CONTRACT_ERROR` 的 record 里 `llm_calls=0` 是运行器异常分支未回填 orchestrator 计数所致（`run_llm_suite` 只在正常返回 `res` 时更新 `llm_calls`）；按项目状态推断每件实际 2 次调用，已在 JSON `metadata.record_llm_calls_note` 留痕。报告不改写官方 record 字段，如实保留 0 与原错误信息。
> 说明 2：`_call_json` 的重试只覆盖「JSON 解析失败 / `LLMJsonContractError`」；`_extract_script` 的字段缺失**不在重试循环内**，所以一次不合规的 CodeGen 响应就直接终止该件。这是后续可以讨论的健壮性点（本次**未改代码**，保持口径不变）。
> 说明 3：三件不是端点/额度/鉴权问题：同一进程会话内其它 6 件 CodeGen 正常；冒烟 HTTP 200；无 429；`json_repair_attempts=0`。

### 4.2 P06（唯一 `post_repair` 通过）的修复过程（来自 `versions/*/version_meta.json` 与 `repair_log.json`）

- **v1**：沙箱执行崩溃 `EXEC_CRASH: RuntimeError: Nothing to subtract from` —— 首版脚本在空 `BuildSketch` 里用 `Mode.SUBTRACT` 画圆（`build_common.py:723`）。→ 修复轮 1。
- **v2**（第 1 轮修复后）：构建成功、`C1 pass`，但 **C2 失败**：`volume mismatch: measured=47174.1553` vs `analytic=45113.2705`，`rel_error=4.57% > 0.5%` 容差（bbox `[80,80,10]` 正确）。→ 修复轮 2。
- **v3**（第 2 轮修复后）：`C1/C2/C3/C4 pass`、`C5 not_applicable`、`C5-approx warning`（5.96 mm），bbox `[80.0, 80.0, 10.0]`、体积 `45113.2705`（与解析值 rel_error 3.9e-14）、5 个孔（Ø20 中心 + 4×Ø8 @ PCD60）全对；`outcome=post_repair`、`repair_rounds=2`、`llm_calls=4`（spec 1 + codegen 1 + 修复 2）、`json_repair_attempts=0`。

### 4.3 与昨晚 m3-v1 的差异解读（如实）

1. **m3-v2 三条硬规则确实解决了规格门禁**：昨晚 9/10 挂在 `spec_invalid`（R1=8、R2=2 多标签、R3=1），本次 **0 件** `spec_invalid`：8 件的 Spec 一次通过 Schema + 语义双校验，3 件到 CodeGen 才失败。
2. **新瓶颈转到 CodeGen 输出契约**：3 件 `LLM_CONTRACT_ERROR`（合法 JSON 缺 `script`），属于「模型没按 `{"script": ..., "explanation": ...}` 输出」的口径内失败 → 记 `other`，**不归因到 R1/R2/R3**。
3. **昨晚 P05 的旧假阳性已不在本次成绩里**：本地 `ais/checks/assertions.py` 已按 `c8e5808` 改为同轴堆叠求和（20+60+20=100，旧 60 mm 形状会被 C2/C3 拒，见单测 `tests/unit/test_m3_v2_prompt_and_coaxial_bbox.py`）；本次 P05 在 CodeGen 契约处失败，未产出几何，因此本次 `post_repair 7/10` 不包含那一类假阳性。`d881098` 的 multi-box / box_array 包络启发式在 P04 上实际生效并留下了 `MULTI_BOX_ARRAY_COPLANAR` 假设记录（见 `check.json` 的 message）。
4. **仍不达线**：`first_pass 6/10 < 8/10`、`post_repair 7/10 < 9/10`；按定版口径如实记未达线，不挑选、不重跑。

---

## 5. 复现命令（Key 只从环境变量读，不落盘）

```bash
cd /workspace/ai-design-studio
export AIS_LLM_MODE=cloud AIS_LLM_PROVIDER=openai-compatible
export AIS_LLM_BASE_URL=https://api.megaseek.dev/v1 AIS_LLM_MODEL=deepseek-v4.1-flash
export AIS_LLM_TEMPERATURE=0.0 AIS_LLM_MAX_OUTPUT_TOKENS=16384 AIS_LLM_TIMEOUT_SECONDS=180
export AIS_LLM_USER_AGENT="Mozilla/5.0 (compatible; AIDesignStudio/0.1)"
.venv/bin/python scripts/audit_m3_v2_prompts.py --verify-lock
export AIS_LLM_API_KEY="$MEGASEEK_API_KEY"     # 本次录入值已带 msk- 前缀（仅内存注入）
# 改参 0-LLM：
.venv/bin/python eval/run_benchmark.py --suite public --skip-llm --out /tmp/param.json
# 全量（无 300 s 限制的环境可一次跑完）：
.venv/bin/python eval/run_benchmark.py --suite public --out /tmp/megaseek-benchmark-m3-v2.json
```

---

## 6. 落盘产物

| 路径 | 内容 |
|---|---|
| `/workspace/downloads/megaseek-benchmark-m3-v2-2026-12-31.json` | 官方 runner 格式的完整原始报告（metadata + param_edits + llm_suite 两率 + 10 条 part_records + 锁校验/对账留痕） |
| `docs/PHASE1_BENCHMARK_MEGASEK_M3_V2.md` | 本文件 |
| `/workspace/.scratch/megaseek-m3v2/chunks/part_P01..P10.json` | 每件官方 `run_llm_suite` 原始返回（逐件落盘，未重跑） |
| `/workspace/.scratch/megaseek-m3v2/param_edits_only.json` | 官方 `--skip-llm` 改参报告原文 |
| `/workspace/.scratch/megaseek-m3v2/work/projects/projects/<Pxx>/` | 每件项目产物（`spec.json`、`versions/v*/`、`repair_log.json`、`measure.json`、`check.json`、STEP/STL） |

### 未改动历史文件（哈希核对）

- `docs/PHASE1_BENCHMARK_MEGASEK.md`：`sha256 12cd58f2…e665ef`，`git diff HEAD` 无改动。
- `/workspace/downloads/megaseek-benchmark-2026-12-30.json`：`sha256 825b694c…b24a113`，mtime 仍为 `2026-12-30 22:58:07 +0800`。
- 未执行 `git commit` / `git push`；未发送任何 Pachat 消息；未跑 held-out 题。
