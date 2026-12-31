# Phase 1 公开 10 件真实 LLM 基准 —— MegaSeek `deepseek-v4.1-flash` 实跑记录

> 实跑时间：**2026-12-30 22:39–22:56（Asia/Shanghai，UTC 14:39–14:56）**
> 运行器：`eval/run_benchmark.py` 的官方函数（`load_suite` / `run_llm_suite` / `run_param_edit_suite` / `build_run_metadata`），**未改动评分与判定逻辑**
> 机器可读原始报告：`/workspace/downloads/megaseek-benchmark-2026-12-30.json`
> 机密处理：API Key 来自一次性 `secret_once` 卡片（`MEGASEEK_API_KEY`），全程未打印/未写入任何文件/未入仓；扫描 1399 个生成文件 **0 命中**；跑完已执行 `vault delete-secret MEGASEEK_API_KEY` 并确认擦除（vault 0 named secrets）。

---

## 1. 定版口径与本次配置

| 项 | 值 |
|---|---|
| Suite | `public`，`P01`–`P10`（`tests/parts/prompts.json`，`prompt_version=m5-v1`，模板版本 `m3-v1`） |
| Base URL | `https://api.megaseek.dev/v1`（OpenAI Chat Completions 兼容） |
| Model | `deepseek-v4.1-flash`（免费线） |
| Temperature | `0.0`（`temperature_fixed_zero=true`） |
| 轮次 | 每件恰好 1 轮（不挑最好、不重跑） |
| 修复上限 | `MAX_REPAIR_ROUNDS=3`、`MAX_LLM_CALLS=8`、`MAX_CLARIFY_QUESTIONS=3` |
| 最大输出 | `AIS_LLM_MAX_OUTPUT_TOKENS=16384`（**见 §5：首轮探针 2048 被隐藏推理 token 吃光，属配置不兼容，已作废并整体重跑一次**） |
| 超时 | `AIS_LLM_TIMEOUT_SECONDS=180` |
| User-Agent | `Mozilla/5.0 (compatible; AIDesignStudio/0.1)`（防网关 403；`ais/llm/client.py` 新增最小改动，本地未推 GitHub） |
| 沙箱/引擎 | Linux 沙箱 + `build123d 0.15.0` + `nanocct 8.0.2.2`（与本仓库其它测试一致） |
| 执行方式 | shell 单命令上限 300 s → 同一配置、同一 `settings`、同一 prompt、同一 work dir 下按件顺序调用官方 `run_llm_suite({pid: part})`，**每件只跑一次**，逐件落盘后合并为官方格式报告（详见报告 `metadata.execution_note`） |

---

## 2. 真实原始计数（不造假、不补分）

| 指标 | 原始计数 | 定版合格线 | 是否达线 |
|---|---|---|---|
| **`first_pass`（一次通过，repair_rounds==0）** | **`0/10`**（0.0%） | ≥ 8/10 | ❌ |
| **`post_repair`（修复后 ≤3 次通过，含一次通过）** | **`1/10`**（10.0%） | ≥ 9/10 | ❌ |
| **`param_edits`（0-LLM 改参，单独计分）** | **`20/20 passed`**（`llm_calls=0`，`tolerance 0.01 mm`） | — | ✅ 全过 |

- LLM 调用合计：**13 次**；`json_repair_attempts` 合计：**0**；clarify 轮次合计：**0**。
- 10 件累计耗时：**336.93 s**（纯 LLM 轮）；改参套 0-LLM 耗时 **108.12 s**。
- 两项合格线判定：`first_pass_meets_bar=false`、`post_repair_meets_bar=false`。

---

## 3. 逐件明细（真实原始记录）

| 件 | 通过 | outcome / state | 修复轮 | LLM calls | json_repair | clarify 轮/问 | 耗时 (s) | 失败原因（原文摘要） |
|---|---|---|---|---:|---:|---:|---:|---|
| P01 安装板 100×60×8 四角 Ø6@10 R5 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 12.50 | `$.constraints[0].id: does not match pattern '^[a-z][a-z0-9_]{0,31}$'`（模型写 `C1`） |
| P02 L 形支架 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 36.61 | 5 条：`constraints[0..2].id` 同 P01（`C1`/`C2`/`C3`）+ `features[0]`/`features[1]` `oneOf matched 0`（`box` 特征多写了 `"axis":"z"`） |
| P03 圆形法兰 Ø120×12 中心 Ø40 + 6×Ø10@PCD90 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 24.77 | 语义 `UNRESOLVED_VALUE`：`explicit_xy positions require a box base feature`（圆柱法兰的中心孔用了 `explicit_xy`） |
| P04 顶部开口外壳 120×80×40 壁厚 3 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 20.57 | `constraints[0].id` 模式不符（`C1`） |
| P05 阶梯轴 总长 100（Ø20×60 + 2×Ø12×20） | ✅ | `post_repair` / `PREVIEW_READY` | **2** | 4 | 0 | 0 / 0 | 97.82 | 见 §4.2（v1 语法/执行崩溃 → v2 C2 失败 → v3 通过；**带口径注记**） |
| P06 圆盘 Ø80×10 中心 Ø20 + 4×Ø8@PCD60 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 27.01 | `constraints[0].id` 模式不符（`C1`） |
| P07 带法兰轴套 Ø30×40 + Ø45×6 法兰 + Ø18 通孔 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 24.28 | `constraints[0].id` 模式不符（`C1`） |
| P08 桥接块 80×40×20 + 20×20 通槽 + 4×Ø6 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 22.84 | `constraints[0].id` 模式不符（`C1`） |
| P09 散热底座 60×60×5 + 5 片 60×2×20 鳍片 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 46.68 | 4 条：`constraints[0..1].id` 模式不符 + `features[0]`/`features[1]` `oneOf matched 0`（`box` 与 `box_array` 特征多写了 `"axis":"z"`） |
| P10 带沉孔连接板 100×50×10 + 2×Ø6.6 + Ø11 深 4 沉孔 | ❌ | `spec_invalid` / `SPEC_INVALID` | 0 | 1 | 0 | 0 / 0 | 23.85 | `constraints[0].id` 模式不符（`C1`） |

> 注：`spec_invalid` 的 9 件均在 **Spec-First 门禁**被拦下（`blocks_codegen` 之前的结构/语义校验），因此 `llm_calls=1`、`repair_rounds=0`、未进入 CodeGen / 沙箱 / C1–C5，`checks={}` 属正常。

---

## 4. 失败根因分析（如实归类）

### 4.1 9/10 挂在 Spec-First 门禁（同一类根因：**Prompt 规则摘要 与 JSON Schema 的约束 id / 特征字段不完全对齐**）

| 根因 | 涉及件 | 说明 |
|---|---|---|
| `constraints[].id` 写成 `C1`/`C2`/`C3`，不满足 `^[a-z][a-z0-9_]{0,31}$` | P01、P02、P04、P06、P07、P08、P09、P10（8 件） | `PART_SPEC_RULES` 只写明了 `parameters[].name` 的正则、`features[].id` 为 `F1…`、`assumptions[].id` 为 `A1…`、`open_questions[].id` 为 `Q1…`，**没有写 `constraints[].id` 的命名规则**；模型按工程习惯写 `C1`，被严格的 Schema 判 `SCHEMA_INVALID`。 |
| `box` / `box_array` 特征多写 `"axis": "z"` → `oneOf matched 0` | P02、P09（2 件，叠加在上一条上） | 两个特征对象带了不属该分支的 `axis` 字段；Schema 的 8 个特征分支是闭合的（`additionalProperties: false`），`axis` 只在 `cylinder`/`tube`/`through_hole` 等分支允许。`PART_SPEC_RULES` 里写的是「可选 axis」，未限定「仅限哪些特征」。 |
| 圆柱基体上的中心孔用 `explicit_xy` | P03（1 件） | 语义校验器 S 规则要求 `explicit_xy` 必须配 `box` 基体；法兰/圆盘类圆柱件应该用 `polar_array` 或不写 positions。Prompt 规则摘要未强调这一点。 |

> 结论：这不是端点/网络/账号问题，也不是「模型不会建模」——9 件全部是**规格 JSON 的契约细节**踩在本仓库 Prompt 摘要未写明的 Schema 约束上。按**定版口径不临时改 Prompt/Schema**（改了 prompt 版本哈希就变、不再是可比的基准），如实记为 0/10。若要提升下一次分数，方向是修 Prompt 摘要（写明 `constraints[].id` 正则、`axis` 允许的特征类型、圆柱件孔位规则），但那是下一轮 prompt 版本（如 `m3-v2`）的事，**不能回头补记到本次成绩**。

### 4.2 P05（唯一 `post_repair` 通过）的修复过程与**口径注记**

- **v1**：沙箱执行崩溃 `EXEC_CRASH`：`NameError: name 'Align' is not defined`（模型脚本没写 `from build123d import *`）→ 修复 1。
- **v2**（第 1 轮修复后）：构建成功，但 C2 硬门禁失败：`expected bbox [20.0, 20.0, 60.0]` vs `actual [20.0, 20.0, 100.0]`（体积 23,373.45 mm³，STEP 回读与建模对象一致 7.8e-15）。
- **v3**（第 2 轮修复后）：按 C2 的期望把两段 Ø12 嵌入 60 mm 包络（中段高 60−2×20=20），实测 bbox `[20, 20, 60]`、体积 10,807.08 mm³；`C1 pass / C2 pass / C3 pass / C4 pass / C5 not_applicable / C5-approx warning`，`outcome=post_repair`、`repair_rounds=2`、`llm_calls=4`、`json_repair_attempts=0`。
- **⚠️ 口径注记**：模型自己生成的 PartSpec 写了 3 个同轴圆柱特征（高 20 / 60 / 20，`total_length=100`），而 `ais/checks/assertions.py::expected_bbox` 对多段圆柱取 `H = max(单段高)` → 期望 `60`。所以 **v2 的 100 mm 才是题面要求的阶梯轴**，v3 的 60 mm 反而是为了迎合校验器被「修短」的。按运行器口径 P05 记为 `post_repair` 通过，但**它不是「生成了题面要求零件」**；这是校验器 `expected_bbox` 启发式 + 模型自造 Spec 共同造成的假阳性风险，已如实记录，供评审方决定是否收紧（例如：C2/C3 应拿参考 PartSpec 而非模型自造 Spec 比对，或 `expected_bbox` 对同轴堆叠圆柱求和）。

### 4.3 其它观察

- **`json_repair_attempts` 全部为 0**：模型输出都是纯 JSON（无围栏、无尾逗号），严格解析一次通过；9 件失败都不是 JSON 解析失败，而是**解析成功但 Schema/语义校验拒绝**。
- **模型是推理模型**：`completion_tokens_details.reasoning_tokens` 计入 `max_tokens`；P02 的 clarify 调用在 `max_tokens=8192` 下用了 4,318 completion tokens（其中 reasoning 2,485），耗时约 39 s。
- **10 RPM 限流未触发**；**每日 100M token 配额**用掉约 0.06%（履约期内未见 429）。

---

## 5. 两次配置说明（如实披露，未挑选结果）

1. **端点/鉴权探针**：卡片里录入的 43 位一次性值直接当 Bearer 用时返回 `401 Invalid API key.`；按 MegaSeek 官方文档（keys 以 `msk-` 开头）在内存里补上 `msk-` 前缀后 `GET /v1/models` 与 `POST /v1/chat/completions` 均 **HTTP 200**（模型 `deepseek-v4.1-flash`，usage 正常，响应 `{"ok": true, "msg": "hello"}`）。前缀拼接只在内存 env 变量里完成，未写盘。
2. **首轮探针（`AIS_LLM_MAX_OUTPUT_TOKENS=2048`，客户端默认值）**：只跑了 P01–P05 → P01 `SPEC_INVALID`（同 §4.1），**P02–P05 全部 `LLM_CONTRACT_ERROR`**（`llm_json parse_ok=false`：空内容 / 字符串未闭合）。根因诊断（P02 clarify 原始响应）：`finish_reason=length`、`completion_tokens=2048`、`reasoning_tokens=2051`、`content_len=0`——**隐藏推理吃光了 2048 的输出预算**，与模型能力无关。该轮**整体作废**（不是基准分），报告 `metadata.prior_config_probe` 留痕。
3. **最终轮（`AIS_LLM_MAX_OUTPUT_TOKENS=16384`，唯一改动）**：重新完整跑 `P01`–`P10` 各恰好 1 次，其余口径（模型、端点、temperature=0.0、prompt 版本与哈希、每件 1 轮、≤3 次修复、`MAX_LLM_CALLS=8`）全部不变。上文 §2/§3 的数字全部来自这一轮。
4. **改参测试（0-LLM）**：`eval/run_benchmark.py --suite public --skip-llm` → `param_edits 20/20 passed`（10 件 × 2 组，`llm_calls=0`，C1–C5 误差 ≤0.01 mm），与 LLM 轮独立计分。

### 复现命令（Key 只从环境变量读，不落盘）

```bash
cd /workspace/ai-design-studio
export AIS_LLM_MODE=cloud AIS_LLM_PROVIDER=openai-compatible
export AIS_LLM_BASE_URL=https://api.megaseek.dev/v1 AIS_LLM_MODEL=deepseek-v4.1-flash
export AIS_LLM_TEMPERATURE=0.0 AIS_LLM_MAX_OUTPUT_TOKENS=16384 AIS_LLM_TIMEOUT_SECONDS=180
export AIS_LLM_USER_AGENT="Mozilla/5.0 (compatible; AIDesignStudio/0.1)"
export AIS_LLM_API_KEY="msk-$MEGASEEK_API_KEY"   # 一次性 secret_once 卡片值缺 msk- 前缀，需在内存补上
# 改参 0-LLM：
.venv/bin/python eval/run_benchmark.py --suite public --skip-llm --out /tmp/param.json
# 全量（无 300 s 限制的环境可一次跑完）：
.venv/bin/python eval/run_benchmark.py --suite public --out /tmp/megaseek-benchmark.json
```

---

## 6. 落盘产物

| 路径 | 内容 |
|---|---|
| `/workspace/downloads/megaseek-benchmark-2026-12-30.json` | 官方 runner 格式的完整原始报告（metadata + param_edits + llm_suite 两率 + 10 条 part_records + `prior_config_probe` 留痕） |
| `docs/PHASE1_BENCHMARK_MEGASEK.md` | 本文件 |
| `/workspace/.scratch/megaseek/chunks_final/part_P01..P10.json` | 每件官方 `run_llm_suite` 原始返回（逐件落盘，未重跑） |
| `/workspace/.scratch/megaseek/param_edits_only.json` | 官方 `--skip-llm` 改参报告原文 |
| `/workspace/.scratch/megaseek/work_final/` | 每件项目产物（`spec.json`、`versions/v*/`、`repair_log.json`、`measure.json`、`check.json`、STEP/STL） |

### 本地代码改动（未推送 GitHub）

- `ais/llm/client.py`：`LLMConfig.user_agent`（默认 `Mozilla/5.0 (compatible; AIDesignStudio/0.1)`，可用 `AIS_LLM_USER_AGENT` 覆盖），`_headers()` 固定发送 `User-Agent`，`safe_dict()` 带出 `user_agent`。**仅此 1 个文件**；`tests/unit/test_llm_contract.py` 15 passed 验证通过。
