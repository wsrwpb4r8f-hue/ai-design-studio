# AI Design Studio — 系统架构（ARCHITECTURE）

> **状态**：第一阶段（Phase 0）设计文档，2026-12-30（同日按用户追加的 3 条硬要求修订；同日第二轮评审意见收口——`PartSpec v1.0` 正式 JSON Schema + 语义校验层 + 定版合格线/防刷分/held-out 轮换 + Spike 补强，见 §3.1、§6.2、§5.6）。
> **重要约定**：Phase 1 MVP **只做一个 Agent**；多 Agent（10 角色）仅作为 Phase 3+ 演进设计写在本文件 §7，不在 Phase 1 实现。**每次开工先读 `docs/PROGRESS.md`。**
> **用户追加的 3 条硬要求（必须焊入实现，不得缩水）**：① **Spec-First**——每次生成先产出结构化 `PartSpec`（§3.1，正式 Schema `docs/schema/part_spec.v1.schema.json` + 语义校验层 §3.1.2），参数面板完全由 `PartSpec` 动态生成，改参 = 改 `PartSpec` + 确定性重算、不调 LLM；② **硬编码 5 项自检清单**（C1–C5，§6.2；C5 近似最小壁厚只报 warning、不作合格门）+ 最多 **3 次**自动修复（逐轮留痕）+ **一次通过率 / 修复后通过率**分报（定版合格线：公开集 一次 ≥8/10、修复后 ≤3 次 ≥9/10；held-out 同口径；原始计数、每件只跑一轮、不挑最好）+ **10 个未公开 held-out 零件**隔离与轮换 + **改参测试单独计分**；③ **沙箱 4 要素**（§5.0）+ **人工审批红线**（§13）+ **云端/本地双大脑**（§6.1，API Key 仅存本地，日志脱敏写入测试断言）。

---

## 1. 设计目标与原则

1. **一条闭环优先**：Phase 1 只交付 `文字描述 → 追问尺寸 → 结构化 PartSpec → build123d 建模 → 5 项自检 → 3D 预览 → 改参数 → 导出 STEP/STL`。
2. **Spec-First（结构化设计规格先行）**：**每次生成先产出结构化 `PartSpec`**——零件类型、几何参数（每项自带 `unit: "mm" | "deg"`，不写死 mm）、独立 `constraints` 段（`min_wall` 等工程约束）、全结构化 `features`（`params` 为键值对象、`positions` 为 `oneOf` 枚举对象）、AI 假设的默认值与 `open_questions`，并逐项标注 `source`（`user` 用户给出 / `ai_default` AI 假设）、`confirmed`（是否已确认）与 `criticality`（`critical` / `secondary`）。**结构层（JSON Schema Draft 2020-12）与语义校验层（§3.1.2）双通过才准生成代码**：`critical` 的 `ai_default` 未确认必须进 `open_questions` 并阻断代码生成；用户确认后转 `confirmed: true` / `source: "user"`。**前端参数面板完全由 `PartSpec` 动态生成**；改参数 = 修改 `PartSpec` 并由确定性脚本重新生成，**不调用 LLM、不走 LLM 乱猜**。
3. **可验证（硬编码自检 5 项）**：任何「成功」都必须来自真实几何测量与文件校验，而不是 LLM 自述。自检清单**写死 5 项必查**（C1 实体封闭有效、C2 体积与包围盒、C3 关键尺寸实测偏差 ≤0.01 mm、C4 孔位与孔径实测、C5 最小壁厚，§6.2）；其中 **C5 的硬门禁只覆盖「PartSpec 声明的壁厚」的精确测量**，任意形状最小壁厚的射线采样近似**只报 `warning`（带 `approximate: true`），不能当合格门**。不合格硬项自动修复**最多 3 次**并逐轮留痕（warning 不触发修复）；验收必须分别报告**一次通过率（first-pass rate）**与**修复后通过率（post-repair rate）**，**同时给出原始计数**（如 `8/10`，不只给百分比）；定版合格线：公开集 10 件 一次 ≥8/10、修复后 ≤3 次 ≥9/10，held-out 10 件同口径；**防刷分**：固定模型/温度/提示词版本，每件只跑一轮计分、不挑最好；另设 **10 个未公开 held-out 零件**（私有位置、公开仓只放 SHA-256 清单与评测脚本、开发期禁看、公布一轮后轮换）与**单独计分的改参测试**（0 次 LLM 确定性重算且自检仍过）；报告必须含真实通过率与原始失败。
4. **代码即 CAD（Code-as-CAD）**：模型 = 可读、可 diff、可版本化的 build123d Python 脚本 + 参数表；STEP 是产物，不是唯一真相。
5. **沙箱先行（4 要素，缺一不可）**：AI 生成的代码永远只在受控沙箱进程中执行——① **隔离方式**（Linux vs Windows，§5.0）；② **默认断网**；③ **仅允许写入当前任务临时目录**；④ **资源上限**（内存 / CPU / 单文件大小 / 墙钟，另加 NPROC/NOFILE）。
6. **许可证干净**：主仓 Apache-2.0；不复制 GPL/AGPL/非商用许可代码与权重；LGPL 的 OCCT 仅以独立 wheel 动态链接并保留声明。
7. **引擎可替换**：所有 CAD 操作经由统一 `CADEngineAdapter` 接口，Phase 1 只实现 `Build123dAdapter`。
8. **双大脑、Key 仅本地、默认零遥测**：模型接入层同时支持**云端 OpenAI-compatible 接口**与**本地模型（Ollama / 本地 OpenAI-compatible server）**两种大脑（§6.1）；API Key 仅存本地（`.env` 或系统凭据库），**绝不进仓库、不进日志、不进沙箱环境变量**；不主动上报。
9. **人工审批红线**：**发布 GitHub、安装软件、产生费用、删除文件必须先经用户明确批准**（§13 `ApprovalGate`），系统不得自动执行、不得默认放行。
10. **诚实分级**：明确区分 A 类视觉网格模型 / B 类可编辑参数化 CAD / C 类工程制造级模型（§8），产品只对 B 类作承诺。

---

## 2. 系统总览

```
┌──────────────────────────────────────────────────────────────────────────────┐
│ 浏览器 UI（静态 HTML + vendored three.js，无需 Node 构建）                    │
│  · 对话/追问面板   · PartSpec 参数滑杆（改参=确定性重算，不调 LLM）             │
│  · 3D 预览（STL 轨道相机）  · STEP/STL 导出按钮  · 自检报告卡片                 │
└───────────────────────────────▲──────────────────────────────────────────────┘
                                │ HTTP/JSON（localhost）
┌───────────────────────────────┴──────────────────────────────────────────────┐
│ FastAPI 后端（Python 3.12）                                                   │
│  ┌─────────────────────────────────────────────────────────────────────────┐ │
│  │ Orchestrator（Phase 1：Single Agent 状态机）                              │ │
│  │  Clarify → PartSpec → Generate → Execute(sandbox) → SelfCheck(C1–C5)    │ │
│  │  → [Repair ≤3] → Preview → (EditParams=改PartSpec, 无LLM) → Export       │ │
│  │  · ApprovalGate：发布/安装/费用/删除 → 必须用户批准 → AWAITING_APPROVAL    │ │
│  └───────┬───────────────────────────────┬─────────────────────────────────┘ │
│          │ LLM Client（双大脑：云端 OpenAI-compatible ⇄ 本地 Ollama /        │
│          │ 本地 OpenAI-compatible server；Key 仅存本地 .env/系统凭据）        │
│          ▼                               ▼                                   │
│  ┌───────────────┐            ┌──────────────────────────────────────────┐   │
│  │ Prompt/Parser │            │ Sandbox Runner（子进程 + rlimit +        │   │
│  │ (JSON 严格)   │            │ audit hook + 进程组强杀）                 │   │
│  └───────────────┘            └──────────────┬───────────────────────────┘   │
│                                              ▼                               │
│                     ┌────────────────────────────────────────────┐           │
│                     │ CADEngineAdapter（Phase 1: Build123dAdapter）│           │
│                     │  build / measure / export / validate /     │           │
│                     │  param_schema / render_preview             │           │
│                     └───────────────┬────────────────────────────┘           │
│                                     ▼                                        │
│                        build123d 0.15 + nanocct 8（OCCT 8）                  │
│                                     ▼                                        │
│                            trimesh（网格校验） / ezdxf（DXF，可选）            │
└──────────────────────────────────────────────────────────────────────────────┘
                                     │
                                     ▼
        存储（本地文件 + SQLite）：data/projects/{project_id}/
          ├── project.json            （元数据、当前版本）
          ├── spec.json               （PartSpec：参数表）
          ├── versions/v{n}/script.py （build123d 脚本，含 PARAMS）
          ├── versions/v{n}/part.step / part.stl / dxf（可选）
          ├── versions/v{n}/measure.json / check.json
          └── versions/v{n}/preview.png（可选）
```

**职责边界**
- LLM 只输出两种结构化文本：① 澄清问题 / PartSpec JSON；② build123d 脚本。**LLM 永远拿不到 shell、文件系统或网络**。
- **Spec-First**：每次 `Generate` 之前必须先有通过**结构层（JSON Schema v1.0）+ 语义校验层（§3.1.2）双校验且 `blocks_codegen == false`** 的 `PartSpec`（§3.1）；参数面板由 `PartSpec` 动态生成；改参只改 `PartSpec` + 确定性重算。
- 所有代码执行都经由 `SandboxRunner`；沙箱进程只能看到自己的任务临时目录（§5.0 四要素）。
- 测量、校验（C1–C5）、导出全部由确定性 Python 代码完成（不经 LLM）。
- **审批红线**：`ApprovalGate`（§13）是唯一能触发「发布 GitHub / 安装软件 / 产生费用 / 删除文件」的入口；未获用户批准前停在 `AWAITING_APPROVAL`，不执行任何副作用。

---

## 3. 领域模型与 Phase 1 数据契约

### 3.1 PartSpec（强制的结构化设计规格，Spec-First）— Schema **v1.0 定版**

> **硬约束**：每次生成**先**产出结构化 `PartSpec`（不得跳过、不得只靠对话文字直接写脚本）；`PartSpec` 是唯一参数真相（`versions/v{n}/spec.json`）。
> **正式契约（2026-12-30 第二轮评审收口）**：
> - Schema：`docs/schema/part_spec.v1.schema.json`（**JSON Schema Draft 2020-12，真 Schema 不是示例**；全层级 `additionalProperties: false`、完整 `required` 与 `enum` / `const`）；
> - 正例：`docs/schema/examples/mounting_plate.v1.json`；
> - 校验脚本：`docs/schema/validate.py`（结构层 + 语义层 + 正/负例自测；本沙盒未装 `jsonschema`，脚本内置覆盖本 schema 所用 2020-12 关键字的轻量校验器，装环境后自动改用官方 `Draft202012Validator`）。
> **两层校验**：① **结构层**（§3.1.1，JSON Schema）；② **语义层**（§3.1.2，JSON Schema 查不了的跨字段/几何/门禁规则）。两层都通过才准进入代码生成；任一失败都不得进入 `GENERATED`。

```json
{
  "schema_version": "1.0",
  "part_type": "mounting_plate",
  "title": "带孔安装板",
  "summary": "100×60×8 mm 安装板，四角 4×Ø6 通孔（孔中心距两边 10 mm），四角 R5 圆角",
  "parameters": [
    {"name": "length",     "value": 100, "unit": "mm", "min": 10, "max": 500, "description": "板长 X",           "source": "user", "confirmed": true, "criticality": "critical"},
    {"name": "width",      "value": 60,  "unit": "mm", "min": 10, "max": 500, "description": "板宽 Y",           "source": "user", "confirmed": true, "criticality": "critical"},
    {"name": "thickness",  "value": 8,   "unit": "mm", "min": 1,  "max": 100, "description": "板厚 Z",           "source": "user", "confirmed": true, "criticality": "critical"},
    {"name": "hole_d",     "value": 6,   "unit": "mm", "min": 1,  "max": 20,  "description": "四角通孔直径",     "source": "user", "confirmed": true, "criticality": "critical"},
    {"name": "hole_inset", "value": 10,  "unit": "mm", "min": 0,  "max": 50,  "description": "孔中心距相邻两边", "source": "user", "confirmed": true, "criticality": "critical"},
    {"name": "corner_r",   "value": 5,   "unit": "mm", "min": 0,  "max": 20,  "description": "四角圆角半径",     "source": "user", "confirmed": true, "criticality": "secondary"}
  ],
  "constraints": [
    {"id": "min_wall", "kind": "min_wall", "value": 1.0, "unit": "mm", "source": "ai_default", "confirmed": false}
  ],
  "features": [
    {"id": "F1", "type": "box", "params": {"length": {"param": "length"}, "width": {"param": "width"}, "height": {"param": "thickness"}}},
    {"id": "F2", "type": "through_hole", "params": {"diameter": {"param": "hole_d"}}, "positions": {"kind": "corners", "inset_param": "hole_inset"}},
    {"id": "F3", "type": "corner_fillet", "params": {"radius": {"param": "corner_r"}}}
  ],
  "assumptions": [
    {"id": "A1", "text": "未注公差按名义尺寸建模", "source": "ai_default", "affects": ["length", "width", "thickness"]},
    {"id": "A2", "text": "未指定最小壁厚要求，采用默认 min_wall=1.0 mm（次要默认约束，留痕不阻塞）", "source": "ai_default", "affects": ["min_wall"]}
  ],
  "open_questions": []
}
```

**字段口径（与 Schema v1.0 一一对应）**
- **顶层必填**：`schema_version`（固定 `"1.0"`）、`part_type`（枚举：`mounting_plate` / `bracket` / `flange` / `enclosure` / `shaft` / `disk` / `bushing` / `bridge_block` / `heat_sink` / `counterbored_plate` / `custom`）、`title`、`summary`、`parameters`、`constraints`、`features`、`assumptions`、`open_questions`；**不接受任何额外顶层字段**（旧字段 `units: "mm"` 已删除，单位改为每个参数自带）。
- **`parameters` 只放几何参数**：每项必含 `name`、`value`、`unit`（`"mm" | "deg"`，**绝不写死 mm**）、`min`、`max`、`description`、`source`（`"user" | "ai_default"`）、`confirmed`（boolean）、`criticality`（`"critical" | "secondary"`）。工程约束（`min_wall` 等）**不得**放进 `parameters`。
- **`constraints` 独立成段**：每项必含 `id`、`kind`（枚举 `min_wall | max_aspect_ratio | clearance`）、`value`、`unit`（`min_wall`/`clearance` 固定 `mm`，`max_aspect_ratio` 固定 `ratio`，由 Schema `if/then` 绑定）、`source`、`confirmed`。
- **`features` 全结构化**（生成代码时**不需要 LLM 再猜任何字符串约定**）：
  - `params` **不是字符串列表**，而是**键值对象**：键是特征槽位名（如 `box` 的 `length/width/height`、`through_hole` 的 `diameter`），值是 `ValueRef`：`{"param": "<参数名>"}` 引用参数，或 `{"literal": <数值>}` 字面量；每个特征类型的槽位固定、对象闭合（`additionalProperties: false`）。
  - `positions` **不是** `"corners@hole_inset"` 这类自由字符串，而是 `oneOf` 结构化枚举对象：`{"kind": "corners", "inset_param": "hole_inset"}`、`{"kind": "polar_array", "count": 6, "pcd_param": "bolt_pcd", "start_angle_param": "start_angle"}`、`{"kind": "explicit_xy", "points": [{"x": {"literal": 25}, "y": {"literal": 25}}]}`、`{"kind": "linear_array", "axis": "y", "count": 5, "pitch_param": "fin_pitch", "centered": true}`。
  - 特征类型枚举（Schema `oneOf`）：`box`、`cylinder`、`tube`、`through_hole`、`counterbored_hole`、`through_slot`、`corner_fillet`、`box_array`；可选 `axis: "x" | "y" | "z"`（缺省 `z`）。
- **`assumptions`**：`id`（`A1…`）、`text`、`source`、`affects[]`（引用的参数名 / 约束 id / 特征 id）。
- **`open_questions`**：`id`（`Q1…`）、`target_kind`（`parameter | constraint | assumption`）、`target_id`、`question`、`blocking`（boolean）、`status`（`open | resolved`）、可选 `answer`。
- **`ai_default` 分级与门禁（硬规则）**：
  - `criticality: "critical"` 的关键尺寸若 `source: "ai_default"` 且 `confirmed: false` → **必须**同步在 `open_questions` 写一条 `target_kind: "parameter"`、`target_id: <name>`、`blocking: true`、`status: "open"` 的问题，且语义校验器置 `blocks_codegen = true`，**阻塞进入代码生成**（状态机不得进 `GENERATED`）；缺这条问题 → 语义错误 `MISSING_OPEN_QUESTION`；
  - 用户确认后：该参数转 `source: "user"` + `confirmed: true`，问题 `status: "resolved"`（可带 `answer`），解除阻塞；
  - `criticality: "secondary"` 的 `ai_default` 可直接采用默认值，但必须留痕（写入 `assumptions.affects` 并输出 `AI_DEFAULT_USED` 记录），不阻塞。
- **参数面板动态生成**：前端滑杆/输入框**完全**由 `PartSpec.parameters` 渲染（`name/unit/min/max/value/description/source/confirmed/criticality`）；**不得**在前端硬编码任何零件参数。面板提交 = 写回 `PartSpec`（`ParameterEdit`）→ 语义校验 → 确定性重跑脚本 `build(params)` → 重新执行 C1–C5 自检，**全程不调用 LLM**。
- **改参约束**：只允许在 `min..max` 内且不破坏几何约束（§3.1.2 S5–S8）的编辑；越界由语义校验拒绝并提示。
- **追问规则**：仅当缺失「会影响几何的关键尺寸」时才追问；一次最多 3 个问题；每个问题带建议默认值；用户不答则采用默认并写入 `assumptions`（`source: "ai_default"`），若该尺寸为 `critical` 则同时写入 `open_questions`（`blocking: true`）并保持代码生成阻塞，直到用户确认。
- **单位**：每个参数自带 `unit`（长度 `mm`、角度 `deg`）；约束单位 `mm | deg | ratio`。

#### 3.1.1 结构层：JSON Schema（能查的）

`docs/schema/part_spec.v1.schema.json`（Draft 2020-12）强制：
1. 全层级 `additionalProperties: false`（含顶层、每个参数/约束/特征/假设/问题、每个特征的 `params` 槽位对象、每个位置/坐标/ValueRef 对象）；
2. 完整 `required` 与 `enum`/`const`（`part_type`、`unit`、`source`、`criticality`、`kind`、`status`、`target_kind`、特征 `type`、位置 `kind`、`axis` 等）；
3. 字段类型、字符串长度与正则（参数名 `^[a-z][a-z0-9_]{0,31}$`、特征 id `^F[0-9]{1,3}$`、假设 id `^A[0-9]{1,3}$`、问题 id `^Q[0-9]{1,3}$`）、数组 `minItems`/`uniqueItems`；
4. `features` 用 `oneOf` 按 `type` 分派到 8 种闭合特征对象；`positions` 用 `oneOf` 分派到 4 种闭合位置对象；`ValueRef` 用 `oneOf`（`param` 或 `literal`），**拒绝裸字符串/裸数字**；
5. 约束的单位与种类绑定（`if/then`：`min_wall`→`mm` 且 >0，`clearance`→`mm` 且 ≥0，`max_aspect_ratio`→`ratio` 且 >0）。

**JSON Schema 查不了**（属于跨字段/跨对象/几何语义）的规则全部落在 §3.1.2 语义校验层。

#### 3.1.2 语义校验层（JSON Schema 查不了、必须由语义校验器查的规则）

语义校验器（Phase 1 落 `ais/spec/semantic.py`，参考实现见 `docs/schema/validate.py` 的 `semantic_validate`）在结构校验通过后运行；输出 `{errors[], warnings[], blocks_codegen}`。任一 `error` → `SPEC_INVALID`，不得进 `GENERATED`；`blocks_codegen=true` → 停在追问/确认，不得调用代码生成 LLM。

| # | 语义规则 | 说明 / 判据 | 失败码 |
|---|---|---|---|
| **S1** | **id 唯一** | `parameters[].name`、`features[].id`、`constraints[].id`、`assumptions[].id`、`open_questions[].id` 各自在集合内唯一 | `DUPLICATE_ID` |
| **S2** | **引用真实存在** | `features[].params` 里的每个 `{"param": ...}`、`positions` 的 `inset_param`/`pcd_param`/`start_angle_param`/`pitch_param`、`explicit_xy.points[].x/y` 的 `param` 必须指向已存在的 `parameters[].name`；`assumptions[].affects[]` 必须指向已存在的参数名/约束 id/特征 id；`open_questions.target_id` 必须存在于对应的 `target_kind` 集合 | `DANGLING_REF` |
| **S3** | **单位一致** | 长度类槽位（`inset_param`、`pcd_param`、`pitch_param`、box/cylinder/tube/孔/槽的尺寸槽）引用的参数必须 `unit: "mm"`；角度槽位（`start_angle_param`）必须 `unit: "deg"` | `UNIT_MISMATCH` |
| **S4** | **数值在 `min..max` 内** | 每个参数 `min < max` 且 `min ≤ value ≤ max`；约束值合法（`min_wall > 0`、`clearance ≥ 0`、`max_aspect_ratio > 0`） | `VALUE_OUT_OF_RANGE` / `BAD_RANGE` |
| **S5** | **孔径 < 基体宽** | `through_hole` / `counterbored_hole` 的有效直径（沉孔取 `max(通孔, 沉孔径)`）必须 `< min(length, width)`；`counterbore_diameter > diameter` | `HOLE_TOO_LARGE` |
| **S6** | **孔不越界** | `corners`：`inset ≥ hole_d/2` 且 **`2 * hole_inset + hole_d ≤ min(length, width)`**；`polar_array`：`pcd + hole_d ≤ 外径`（管类还要 `pcd − hole_d ≥ 中心孔直径`）；`explicit_xy`：每个孔中心到四边距离 `≥ hole_d/2` | `HOLE_OUT_OF_BOUNDS` |
| **S7** | **圆角不超半宽/半厚** | `corner_fillet`（竖直角）：`corner_r ≤ 0.5 * min(length, width)`；任何跨板厚方向的圆角：`r ≤ 0.5 * thickness`。圆角大于 0 时还必须为数值可解析 | `FILLET_TOO_LARGE` |
| **S8** | **无重叠孔** | 同一基体上任意两孔（含沉孔按沉孔径）中心距 `≥ (d_i + d_j)/2`；`polar_array` 相邻孔弦长 `pcd * sin(π / count) ≥ hole_d` | `HOLE_OVERLAP` |
| **S9** | **数值可解析** | 所有 `ValueRef` 均能解析为数值（引用的参数存在；字面量是数值）；`corners`/`explicit_xy` 需要 `box` 基体，`polar_array` 需要 `cylinder`/`tube` 或 `box` 基体 | `UNRESOLVED_VALUE` |
| **S10** | **critical 未确认阻断** | `source: "ai_default"` 且 `criticality: "critical"` 且 `confirmed: false` 的参数：必须存在对应 `open_question`（`target_kind: "parameter"`、`target_id: <name>`、`blocking: true`、`status: "open"`）→ 有则 `blocks_codegen = true`（**阻塞进入代码生成**）；缺则报错 | `MISSING_OPEN_QUESTION` / `BLOCKED_UNCONFIRMED_CRITICAL` |
| **S11** | **`confirmed` / `source` 口径** | `source: "user"` ⇒ `confirmed: true`；用户确认后的默认值必须转 `source: "user"` 且 `confirmed: true`（`ai_default` + `confirmed: true` 视为口径不一致）；`open_question.status: "resolved"` 时目标参数必须已 `confirmed: true` | `CONFIRMATION_INCONSISTENT` |
| **S12** | **次要默认留痕** | `criticality: "secondary"` 且 `source: "ai_default"` 且 `confirmed: false` 的参数/约束可直接用默认值，但必须写入 `assumptions.affects` 并输出 `AI_DEFAULT_USED` 记录（warning，不阻塞） | （warning，不阻塞） |

> 语义校验层**同样不可被提示词/配置关闭**；几何类规则（S5–S8）逐条对应「生成代码前就能发现的规格矛盾」，校验失败时把 `errors[].code` 与说明回传给 Clarify/Spec 调用或直接呈现给用户，而**不是**丢给 CodeGen 去猜。

### 3.2 其他实体

| 实体 | 说明 |
|---|---|
| `Project` | `project_id`、标题、创建时间、当前版本号、状态 |
| `ConversationTurn` | 用户消息 / 助手追问 / 助手回复 / 系统事件（含 model、耗时、token） |
| `ScriptVersion` | `version`、`script.py`（顶部含 `PARAMS = {...}` 与 `def build(params): ...`）、由哪个 LLM 生成（provider/model/local 或 cloud）、sha256、修复轮次、来源（`first_pass` / `repaired`） |
| `Artifact` | 类型（step/stl/dxf/png/json）、路径、大小、sha256 |
| `MeasurementReport` | 包围盒（X/Y/Z 尺寸）、体积、面积、实体数、孔列表（直径/轴线/位置/沉孔深度）、圆柱面、圆角、最小壁厚及方法；全部由 build123d/OCCT 读取 `part.step` 回算 |
| `CheckResult` | 每项断言：`id`（C1–C5）、`expected`、`actual`、`tolerance`、`status`（`pass` / `fail` / `warning` / `not_applicable`）、`severity`（`gate` 硬门禁 / `warning` 仅告警）、`method`（测量方法）、`approximate`（仅近似项为 true）、`message` |
| `RepairRound` | 轮次 `round`（1..3）、失败检查项 `failed[]`、失败原因、错误码、`traceback_excerpt`（≤20 行）、修复前后脚本 sha256、修复前后关键测量值对比、`passed_after` |
| `ParameterEdit` | 参数名、旧值、新值 → 写回 PartSpec → 语义校验 → 确定性重跑（不调 LLM） |
| `SemanticIssue` | 语义校验输出：`code`（S1–S12 对应错误码）、`path`、`message`、`severity`（`error` / `warning`）、`blocks_codegen` |
| `LlmContractRecord` | 契约层调用记录：`json_repair_attempts`（JSON 修复次数，显式计数、不得隐藏）、`parse_ok`、`redacted_headers`（仅脱敏后的头名，不记录值） |
| `ApprovalRequest` | 红线动作 `action`（`publish_github` / `install_software` / `spend_money` / `delete_file`）、载荷、原因、状态（`pending` / `approved` / `rejected`）、决定时间与决定人 |

### 3.3 Phase 1 闭环状态机

```
IDLE
  └─(用户输入文字)→ CLARIFYING ──(缺关键尺寸且无默认)→ 输出追问(≤3)，等用户回答
                       │
                       └─(信息足够/用户已回答/采用默认)→ SPEC_READY
SPEC_READY ─(PartSpec 结构层 + 语义层双通过，且 blocks_codegen = false)→ GENERATED
           （未通过校验 / 无 PartSpec / critical ai_default 未确认（blocks_codegen = true）→ 不得进入 GENERATED，停在 SPEC_INVALID / CLARIFYING）
GENERATED ─(沙箱执行)→ EXECUTED ─(测量+硬编码 5 项自检 C1–C5)→ CHECKED
CHECKED ──(全部硬门禁项通过；warning 不阻塞)→ PREVIEW_READY
CHECKED ──(硬门禁项不通过且修复轮次<3)→ REPAIRING → GENERATED (循环；每轮写 repair_log；warning 不触发修复)
CHECKED ──(硬门禁项不通过且修复轮次=3)→ NEEDS_HUMAN（报告失败项与 3 轮完整记录，保留最后可用版本）
PREVIEW_READY ─(用户改参)→ PARAM_EDIT（写回 PartSpec）→ EXECUTED（确定性重跑，无 LLM）
PREVIEW_READY ─(用户导出)→ EXPORTING → DONE（STEP/STL 已写入并校验）
任意动作 ─(命中审批红线：发布/安装/费用/删除)→ AWAITING_APPROVAL ─(用户批准)→ 继续；─(拒绝/未批)→ 取消并记录
```

**关键约束**
- **Spec-First 门禁**：`SPEC_READY` 之前不得调用代码生成 LLM；`PartSpec` 必须通过**结构层（`docs/schema/part_spec.v1.schema.json`，Draft 2020-12）+ 语义校验层（§3.1.2，S1–S12）**双校验，且 `blocks_codegen == false`（不存在未确认的 `critical` 级 `ai_default`）。
- 每个请求最多 `MAX_REPAIR = 3` 次修复（**覆盖旧值 2**）；总 LLM 调用上限 `MAX_LLM_CALLS = 8`（规格 1 + 代码生成 1 + 修复 3 + 严格 JSON 解析/瞬时错误重试余量 3）。
- **每轮修复必须留痕**：写入 `versions/v{n}/repair_log.json`（`round`、`failed[]`、失败原因、`error_code`、`traceback_excerpt`、修复前后脚本 sha256 与测量值对比、`passed_after`）；3 轮后仍失败不得静默重试、不得放宽断言。
- **两率口径**：一次通过（first-pass）= 首次生成脚本即通过全部硬门禁检查（`severity: gate`）且修复轮次 0；修复后通过（post-repair）= 修复轮次 ≤3 内通过全部硬门禁检查（含一次通过）；C5 的 `warning` 项不计入。
- 参数改动**不调用 LLM**（写回 `PartSpec` 后确定性重算，借鉴 CADAM 的「确定性滑杆更新」思路，`docs/RESEARCH.md` §2.3）。
- 任何阶段失败都保留上一成功版本，不覆盖。
- 命中审批红线的动作一律进入 `AWAITING_APPROVAL`（§13），未获用户批准不得执行。

---

## 4. 统一 CAD Engine Adapter 接口

```python
# ais/engines/base.py（设计稿，Phase 1 再实现）
from typing import Protocol, Literal

class CADEngineAdapter(Protocol):
    name: str                     # "build123d" | "cadquery" | "openscad" | "freecad" | ...
    version: str                  # 如 "0.15.0"
    capabilities: dict            # {"step": True, "stl": True, "dxf": True, "3mf": False, "render_png": False, ...}

    def build(self, script: str, params: dict, workdir: str) -> "BuildResult":
        """在沙箱 workdir 内执行脚本（脚本必须定义 PARAMS 与 build(params)->shape），
        由适配器导出 request 的格式并返回度量。不得在宿主进程执行 LLM 代码。"""

    def measure(self, step_path: str) -> "MeasurementReport":
        """回读 STEP，返回包围盒/体积/面积/实体数/孔表/圆柱面/圆角等。"""

    def export(self, step_path: str, formats: list[str], workdir: str) -> dict[str, "Artifact"]:
        """由已校验的 STEP 派生 STL/DXF/GLB 等（STL 由适配器重新细分，或直接导出）。"""

    def validate(self, artifact_path: str, kind: Literal["step","stl","dxf"]) -> "ValidationReport":
        """STEP: ISO-10303-21 头 + OCCT 回读实体数>0；STL: trimesh 水密/面数/体积>0；DXF: ezdxf 读取实体数。"""

    def param_schema(self, script: str) -> list["ParamSpec"]:
        """静态解析脚本顶部的 PARAMS 定义 → 参数表（不执行代码）。"""

    def render_preview(self, stl_path: str, out_png: str) -> bool:
        """可选：无头渲染 PNG；不可用时返回 False（Phase 1 预览由浏览器 three.js 完成）。"""
```

### 4.1 Phase 1 适配器

| 适配器 | 状态 | 说明 |
|---|---|---|
| `Build123dAdapter` | **Phase 1 唯一必需** | `build123d 0.15.0` + `nanocct 8.0.2.2`；本沙盒实测 STEP/STL 导出与回读通过（`EVIDENCE.md` §3） |
| `CadQueryAdapter` | 预留（未实测） | `cadquery 2.8.0`；依赖 `vtk 9.6.2`，体积大；如引入需单独 wheel |
| `OpenSCADAdapter` | Phase 2 预留 | GPL-2.0 → 仅独立可执行；无 STEP（只能 STL）；不推荐 |
| `FreeCADAdapter` | 仅校验器 | `freecadcmd` 无头打开 STEP 做最终验收（本沙盒受阻，见 `EVIDENCE.md` §5）；**A3 对账硬标准见下** |

**FreeCAD A3 对账硬标准（三项全过才算 A3 过）**：① 包围盒差异 **≤0.01 mm**（每个方向）；② 体积差异 **≤0.1%**（相对误差）；③ 实体数**严格相等**（FreeCAD 与 build123d 回读一致）。任一项不满足即 A3 不过，不得只报「能打开」。

### 4.2 错误分类（统一错误码）

`ENGINE_UNAVAILABLE` · `SYNTAX_ERROR` · `IMPORT_BLOCKED`（沙箱拒绝的导入/调用） · `EXEC_TIMEOUT`（墙钟） · `EXEC_CPU_LIMIT`（SIGXCPU） · `EXEC_MEMORY_LIMIT`（MemoryError） · `EXEC_FSIZE_LIMIT` · `EXEC_NETWORK_BLOCKED` · `EXEC_CRASH`（非零退出/信号） · `GEOMETRY_EMPTY` · `GEOMETRY_INVALID`（非实体/无效拓扑） · `DIMENSION_MISMATCH` · `EXPORT_FAILED` · `LLM_ERROR` · `LLM_BUDGET_EXCEEDED`。
错误对象：`{code, stage, message, hint, traceback_excerpt(≤20 行), retryable}`。修复提示只回传 `traceback_excerpt`，不回传整段环境信息。

---

## 5. 沙箱执行设计（AI 生成代码的安全边界）

### 5.0 沙箱四要素（硬要求，缺一不可）

| # | 要素 | 要求 | Linux | Windows |
|---|---|---|---|---|
| **S1** | **隔离方式** | 每次执行独立子进程/作业，不共享宿主进程内存与环境；**Linux 与 Windows 各写清楚** | `subprocess.Popen(start_new_session=True, preexec_fn=setrlimits)` + `-I` 隔离模式 + 独立 workdir；生产可升级 `unshare(CLONE_NEWNET)` / bwrap / Landlock / Docker `--network=none` | `CREATE_NEW_PROCESS_GROUP` + **Job Object**（内存/时间/活动进程=1）+ 受限令牌；推荐 AppContainer 或独立低权限本地账户 |
| **S2** | **默认断网** | 任何外联默认拒绝：socket / connect / DNS 全拦，无「静默放行」开关；LLM 脚本无法更改 | `sys.addaudithook` 拦 socket 族 + 生产 netns / seccomp；`AIS_SANDBOX_NETWORK=deny` 为默认 | audit hook 拦 socket 族；升级档：AppContainer 清空网络能力 / Windows Firewall 出站规则 / WSL2 容器 |
| **S3** | **仅允许写入当前任务临时目录** | 每次执行 `tempfile.mkdtemp()` 专属任务 workdir；写操作仅允许该目录内白名单文件名；库目录、项目目录、用户目录只读或不可见；结束清理 | cwd/HOME/TMPDIR=workdir + audit hook `open` 写白名单 +（升级）只读 bind / Landlock | cwd/HOME/TMPDIR=workdir + audit hook +（升级）受限令牌 / AppContainer 只挂 workdir |
| **S4** | **资源上限（内存/CPU/文件/墙钟）** | 四类硬上限，超限即杀并回收进程组 | `RLIMIT_AS` 2 GB、`RLIMIT_CPU` 30 s、`RLIMIT_FSIZE` 64 MB、父进程墙钟 45 s → `os.killpg(SIGKILL)`；另 NOFILE 128、NPROC 64 | Job Object：`JOB_OBJECT_LIMIT_PROCESS_MEMORY` 2 GB、`JOB_OBJECT_LIMIT_JOB_TIME` 30 s、活动进程 1；父进程墙钟 45 s → `TerminateJobObject`；文件大小用审计钩子限额 + 写出后校验 |

> 上述 4 要素在每次 `ais doctor` 与自检报告中必须可见（`sandbox_mode` 与阈值）；未能启用的内核级隔离只能标「防误用」并明示剩余风险（§5.4–5.5）。

### 5.1 威胁模型

LLM 生成的 `script.py`（以及它触发的任何间接代码）视为**不可信输入**，需防范：

| 威胁 | 例子 | 防护层 |
|---|---|---|
| 无限循环 / 死循环 | `while True: pass` | CPU rlimit + 墙钟超时 + 进程组强杀 |
| 内存炸弹 | `x = bytearray(10**10)` | `RLIMIT_AS` |
| 磁盘写满 | 写 10 GB 文件 | `RLIMIT_FSIZE` + 独立临时目录 + 配额 + 清理 |
| 读写宿主文件 | 读 `~/.ssh/id_rsa`、改项目文件 | 独立 workdir + 审计钩子白名单写；Linux 加强：bwrap/landlock/AppContainer |
| 外联网络 | 上传数据 / 下载载荷 | **默认拒绝**：优先 netns/seccomp；不可用时审计钩子拦 socket；无隔离时明示「仅防误用」 |
| fork 炸弹 | `os.fork()` 循环 | `RLIMIT_NPROC` + 进程组强杀 + 容器 pids limit |
| 执行外部命令 | `subprocess` / `os.system` | 审计钩子拦 `subprocess.Popen` / `os.exec*`；允许导入白名单不含 os/subprocess |
| 逃逸宿主进程 | 破坏后端进程 | 子进程隔离 + 超时强杀 + 最小环境变量 |
| 输出污染 | 输出假 STEP/巨型文件 | 输出白名单校验（扩展名/大小/文件头/可回读） |

### 5.2 分层防护（Phase 1 实现 = L1+L2+L3a+L4a+L5）

| 层 | 内容 | Linux 实现 | Windows 实现 |
|---|---|---|---|
| **L0 静态检查** | 只允许 `build123d`、`math`、`json` 等白名单导入；AST 拒绝 `__import__`/`eval`/`exec`/`open`/`getattr` 可疑调用/dunder 属性；脚本必须含 `PARAMS` 与 `build()` | 宿主进程执行（不运行代码） | 同 |
| **L1 进程隔离** | 每次执行新建子进程：`start_new_session=True`（新进程组/会话）、独立 `tempfile.mkdtemp` 作为 `cwd/HOME/TMPDIR`、清空环境变量（只留 PATH/HOME/TMPDIR，不传 API Key）、`-I`（isolated mode，忽略 `PYTHON*` 与用户 site） | `subprocess.Popen(preexec_fn=...)`；`os.setsid()` | `CREATE_NEW_PROCESS_GROUP` + `subprocess.CREATE_NO_WINDOW`；`pywin32`/`ctypes` 建 **Job Object**（见 §5.4） |
| **L2 资源限制** | `RLIMIT_CPU`（默认 30 s）、`RLIMIT_AS`（默认 2 GB）、`RLIMIT_FSIZE`（默认 64 MB）、`RLIMIT_NOFILE`（默认 128）、`RLIMIT_NPROC`（默认 64）；父进程 `wall timeout`（默认 45 s）到点 `os.killpg(SIGKILL)`；清理临时目录 | `resource.setrlimit` 在 `preexec_fn` 中设置 | Job Object：`JOB_OBJECT_LIMIT_PROCESS_MEMORY`、`JOB_OBJECT_LIMIT_JOB_TIME`、`JOB_OBJECT_LIMIT_ACTIVE_PROCESS=1`、`JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION`；父进程计时 + `TerminateJobObject` |
| **L3a Python 审计钩子** | `sys.addaudithook`：拒绝 `socket.__new__/connect/getaddrinfo/bind/sendto`、`urllib.Request`、`http.client.connect`、`subprocess.Popen`、`os.system`、`os.exec*`；`open` 写模式仅允许 `workdir` 内；读用户目录拒绝（`~/.ssh`、`~/.aws`、store 目录等） | 跨平台 Python 层，防误用（不是内核级边界） | 同 |
| **L3b 内核级网络隔离** | Linux：`unshare(CLONE_NEWNET)`（需 user namespace 或 CAP_SYS_ADMIN/root）或 Docker `--network=none`、nsjail；seccomp-bpf 过滤 `socket` 族系统调用 | 取决于宿主（本沙盒不可用：`unprivileged_userns_clone=0`、无 Docker、无 libseccomp） | Windows：无 netns 等价物 → 用 Windows Firewall 出站规则（需管理员）、AppContainer 能力为空、或 Docker Desktop / WSL2 容器；否则只能 L3a + 明示局限 |
| **L4a 文件系统最小权限** | 子进程 cwd=workdir；API Key 等秘密不传环境；输出只认 workdir 内白名单文件名 | 同 | 同 |
| **L4b 内核级文件隔离** | Linux：bubblewrap（`--unshare-all --ro-bind /usr /usr ...`）或 Landlock LSM；容器内只挂载 workdir | 宿主支持时启用 | Windows：AppContainer（网络能力关闭）+ 受限令牌 / 低完整性级别；或专用低权限本地账户 |
| **L5 输出校验** | STEP：文件头 `ISO-10303-21;`、大小上限、OCCT 回读实体数>0；STL：trimesh 水密、面数上限、体积>0；DXF：ezdxf 读取；sha256 记录 | 宿主进程 | 同 |

### 5.3 本沙盒实测（2026-12-30，详见 `EVIDENCE.md` §4）

| 项 | 结果 |
|---|---|
| `subprocess + resource.setrlimit`（RLIMIT_AS 512 MB / RLIMIT_CPU 2 s / RLIMIT_FSIZE 4 MB / wall 3 s） | ✅ 全部生效：`MemoryError`；SIGXCPU（rc=-24，2.0 s）；`File too large`；wall 超时被杀 |
| rlimit 是否拦网络 | ❌ 不拦：无 audit hook 时 `socket.create_connection(('1.1.1.1', 80))` **连接成功** |
| Python `sys.addaudithook`（L3a） | ✅ 拦截 `socket.getaddrinfo`（PermissionError）、拦截 workdir 外写文件；同时 build123d 在钩子下正常建模并导出 STEP/STL（5.0 s） |
| Linux namespace / 容器 | ❌ 本沙盒 `unshare -rn` → `Operation not permitted`；无 `bwrap`/`docker`/`podman`/`nsjail`/`firejail`；`libseccomp` 不存在；`/sys/kernel/security/lsm` 为空 |
| 单文件上限 | 本沙盒 `ulimit -f` 硬上限 512 MiB（不可提升）→ 影响 FreeCAD AppImage 下载（见 `RESEARCH.md` §9） |

### 5.4 Linux vs Windows vs macOS（真实环境差异）

| 维度 | Linux（推荐部署/CI） | Windows（用户桌面 + Local Agent） | macOS（未实测） |
|---|---|---|---|
| 进程级 CPU/内存/文件限制 | `resource.setrlimit`（rlimit） | **无 rlimit** → Job Objects（`AssignProcessToJobObject` + `SetInformationJobObject`） | `setrlimit` 部分可用（**未实测**） |
| 进程树强杀 | `start_new_session` + `os.killpg(SIGKILL)` | `CREATE_NEW_PROCESS_GROUP` + `TerminateJobObject` / `taskkill /T /F /PID` | `os.setsid` + `killpg` |
| 网络隔离 | `CLONE_NEWNET`（需特权/userns）或容器 `--network=none`、seccomp | 无 netns；Windows Firewall 出站规则（需管理员）、AppContainer 无网络能力、Windows Sandbox / WSL2 容器 | `sandbox-exec`（已被 Apple 标记弃用，仍可用；**未核实**） |
| 文件系统隔离 | bwrap / Landlock / 容器挂载 | AppContainer + 受限令牌 / 低完整性；或 Windows Sandbox | seatbelt / 容器 |
| Python 审计钩子 | 可用（防误用） | 可用（防误用） | 可用 |
| 建议 Phase 1 默认 | `subprocess+rlimit+audit hook`（无特权也可靠的部分）；生产建议 Docker `--network=none --read-only --memory=1g --cpus=1 --pids-limit=64` | 桌面单用户期：`subprocess + Job Object + audit hook`，并在 UI 明示；Local Agent 场景强烈建议再把「执行」放进独立受限账户或 Windows Sandbox | 同 Linux 策略 + 文档标注未实测 |

> **Windows AppContainer 档位**：只在 **CI 的 Windows runner** 上做 Spike 验证（绝不在宝宝电脑上装软件/跑 spike）；venv ACL、TEMP 重定向、DNS/localhost/起子进程负向测试等硬要求见 §5.6。

### 5.5 推荐的 Phase 1 沙箱实现（可落地细节）

- 入口：`ais/sandbox/runner.py`，由宿主以 `python -I runner.py --script <workdir>/script.py --params <workdir>/params.json --out <workdir>/result.json` 启动，`cwd=workdir`。
- `runner.py` 在 `exec` 用户脚本**之前**安装 `sys.addaudithook`；限制 `builtins`（移除 `open`、`eval`、`exec`、`compile`、`__import__` 换成白名单版、`getattr` 限制 dunder）；提供 `open` 的受限替代只写 workdir。
- 用户脚本约定：`PARAMS = {"length": 100.0, ...}` 与 `def build(p: dict) -> Shape`；执行后 runner 取 `build(params)` 结果，调用 `export_step`/`export_stl` 写入 workdir，并写 `result.json`（体积、包围盒、错误码）。
- 宿主读取 `result.json` + 产物文件，再做 L5 校验；若子进程超时，向进程组发 `SIGKILL` 并回收；`finally` 删除 workdir（除非需要保留的产物已复制到项目目录）。
- 默认阈值（`.env.example`）：CPU 30 s、墙钟 45 s、内存 2048 MB、单文件 64 MB、NOFILE 128、NPROC 64、输出文件白名单 `part.step part.stl part.dxf result.json`。
- **诚实声明**：当宿主不支持下述任一内核级隔离时，L3a（audit hook）可被 `ctypes` 等绕过，只能算「防误用」；文档与 UI 必须写明当前启用的隔离级别（`sandbox_mode`）与剩余风险。

### 5.6 Windows AppContainer Spike 规则（**CI-only，绝不动宝宝电脑**）

- **只在 CI 的 Windows runner 上验证 AppContainer 档位**；**绝不在宝宝电脑上装软件/跑 spike**（安装软件属审批红线 §13；真机 spike 须等他单独点头，Phase 1 不依赖）。
- **venv 在用户目录下的坑**：AppContainer 默认读不到用户目录里的 venv/解释器 → 必须给 AppContainer 的**包 SID（package SID）授「只读 + 执行」ACL**（解释器目录、DLL、site-packages），不授写权限。
- **TEMP/缓存重定向**：子进程的 `TEMP`/`TMP`/`LOCALAPPDATA`/pip 缓存等全部重定向到本次任务 `workdir`（并可写），不得指向真实用户目录。
- **负向测试必须补齐三项（不只 `socket.connect`）**：① **DNS 解析**（`socket.getaddrinfo("example.com", 80)` / `nslookup`）→ 被拒；② **localhost 回环**（连 `127.0.0.1` 与 `::1` 的任意端口）→ 被拒；③ **起子进程**（`subprocess.Popen` / `os.system` / `multiprocessing`）→ 被拒。三项全部写进 M2 单测报告，缺一项不得声称 Windows 沙箱档位验收。
- 未在 CI Windows runner 上跑通前，Windows 分支在文档与 `ais doctor` 中一律标「待实测」，Phase 1 默认仍用 `subprocess + Job Object + audit hook`（并在 UI 明示隔离级别）。

---

## 6. Phase 1：单 Agent 设计（只做这个）

### 6.1 组成

- **State Machine + 3 类 LLM 调用点**（不是自主 Agent 循环）：
  1. **Clarify/Spec 调用**：输入用户文字 + 规则（长度 `mm`/角度 `deg` 逐参数标单位、缺省策略、`critical`/`secondary` 分级、最多 3 问 + 这些规则与 `docs/schema/part_spec.v1.schema.json` 结构摘要），输出严格 JSON：`{"need_clarification": bool, "questions": [...], "spec": PartSpec | null}`；`spec` 必须通过 **JSON Schema（v1.0）+ 语义校验层（§3.1.2）**，`critical` 的 `ai_default` 未确认必须写进 `open_questions` 并阻塞。
  2. **CodeGen 调用**：输入 `PartSpec` JSON + build123d API 速查（小型 cheat-sheet，非联网）+ 1–2 个示例；输出严格 JSON：`{"script": "..."} `（或带 `explanation`）。**没有通过双校验且 `blocks_codegen == false` 的 `PartSpec` 不得调用此步**（Spec-First 门禁）。
  3. **Repair 调用**（**≤3 次**）：输入 `PartSpec` + 当前脚本 + `execution_error.traceback_excerpt` + **失败硬门禁检查项**列表（C1–C5 的 `CheckResult`，`status == "fail"`；warning 不传入）→ 输出新脚本。
- **确定性工具（无 LLM）**：`SandboxRunner`、`Build123dAdapter.measure/validate/export`、**PartSpec 语义校验器（§3.1.2）**、`ParamSchema` 解析、参数编辑重算（写回 `PartSpec`）、`ApprovalGate`、文件存储、修复日志。
- **LLM 接入层（双大脑）**：统一 `LLMClient` 契约（`chat()` / `generate_json()`），两种大脑可配置切换：
  - **云端大脑**：任意 **OpenAI-compatible** `/chat/completions`（OpenAI / DeepSeek / Qwen 等），需 Key；配置 `AIS_LLM_MODE=cloud`、`AIS_LLM_BASE_URL`、`AIS_LLM_MODEL`、`AIS_LLM_API_KEY`。
  - **本地大脑**：**本地模型**（如 **Ollama** `http://127.0.0.1:11434/v1`、vLLM、LM Studio、llama.cpp server 等 **OpenAI-compatible local server**），通常无需 Key，数据不出本机；配置 `AIS_LLM_MODE=local`、`AIS_LLM_BASE_URL=http://127.0.0.1:11434/v1`、`AIS_LLM_MODEL`（Key 可空）。
  - `AIS_LLM_PROVIDER=mock` 仅用于无 Key 的单元测试（**10 零件公开基准与 held-out 盲测不得用 mock**）。
  - **API Key 仅存本地**：只放 `.env`（已 `.gitignore`）或系统凭据库（Windows Credential Manager / macOS Keychain / Linux Secret Service）；**绝不写入仓库、日志、`spec.json`、`check.json`、错误对象或沙箱子进程环境**；UI 只显示掩码后 4 位。
- **输出解析与契约层 JSON 修复兜底**：只接受严格 JSON（违背时先走**契约层本地确定性修复**：剥离代码围栏、截取首个平衡 JSON 对象、去尾逗号/单引号等；**每次修复必须显式计数**，写入 `LlmContractRecord.json_repair_attempts` 与基准报告，**不得隐藏**）；修复后仍解析失败 → 计一次调用错误，连续 2 次→失败。剥离代码围栏；脚本长度上限（如 8 KB）；拒绝含禁用调用（L0 静态检查）。
- **LLM 冒烟（Ollama 与云端）**：Ollama 与云端供应商的「结构化输出 / JSON mode」能力不一致 → 冒烟必须覆盖两边，契约层靠上述修复兜底并对**修复次数显式计数**；日志中 **API Key 与请求头（`Authorization`、`Cookie`、`x-api-key` 等）必须脱敏**（只记录头名与 `sha256` 前 8 位，不落值），并**写入测试断言**（抓取的日志/异常/审计输出中不得出现 Key 明文或头值）。

### 6.2 自检（Self-check）— 硬编码 5 项必查清单

清单**写死在代码里**（`ais/checks/assertions.py`，每项产出 `CheckResult`），不依赖 LLM 自由发挥，**不得被提示词/配置关闭**。每项状态 `pass | fail | warning | not_applicable`、并带 `severity: gate | warning`：**只有 `severity = gate` 的硬项才决定合格/进入修复**；`warning` 项只报告（`approximate: true`），不判 fail、不阻塞、不触发修复。

| # | 必查项 | 检查内容 | 方法（Phase 1） | 合格判据 |
|---|---|---|---|---|
| **C1** | **实体封闭有效（closed / manifold / valid）** | 拓扑有效、闭合实体、无开放壳/自交；导出网格水密 | 回读 `part.step`：OCCT `BRepCheck`（build123d `is_valid()`）、实体数 = 1（除非 PartSpec 声明多体）、闭合 Solid 且体积 > 0；STL：trimesh `is_watertight`、`is_winding_consistent`（API 细节在 M1 实测确认） | 全部为真且实体数符合 PartSpec |
| **C2** | **体积与包围盒** | 包围盒 X/Y/Z 与名义尺寸一致；体积与解析式/交叉测量一致 | 回读 STEP 取 `bounding_box().size`；体积取回读 STEP 的 OCCT `volume`；简单件与解析式比对，复杂件比对 STEP 回读体积 vs 建模对象体积 | 包围盒每维 `\|Δ\| ≤ 0.01 mm`；体积：有解析式时 ≤0.5%，无解析式时相对误差 <1e-6 并标 `sanity` |
| **C3** | **关键尺寸实测偏差（≤0.01 mm）** | PartSpec 标注的全部关键线性尺寸（长宽高、凸台、槽宽、圆角半径、沉孔深等） | 回读 STEP 的 B-rep 精确测量，逐项与名义值比对 | `\|measured − nominal\| ≤ 0.01 mm`（严格 `≤`） |
| **C4** | **孔位与孔径实测** | 孔数量、每个孔直径、轴线方向、孔中心坐标（含沉孔直径/深度） | OCCT 圆柱面枚举（`faces().filter_by(GeomType.CYLINDER)`）：直径 = 2×半径；按轴线方向分组；中心 = 轴线与端面/参考面交点；沉孔按台阶圆柱识别 | 数量一致；孔径与孔位 `\|Δ\| ≤ 0.01 mm` |
| **C5** | **最小壁厚检查（硬项只限声明壁厚；近似只报 warning）** | ① PartSpec **声明的壁厚**（如外壳壁厚 3 mm、底板厚，须是显式参数/显式声明）；② 任意形状最小壁厚（参考估算，仅供提示） | ① 声明壁厚：用 C3 同法回读 STEP B-rep 精确测量（0.01 mm）→ **`severity: gate`**；② 任意形状最小壁厚用**表面采样 + 沿内法线射线/距离场**近似（采样步长 0.5 mm）→ **`status: warning`、`severity: warning`、`approximate: true`、`method: "raycast-sampling@0.5mm"`** | ① **硬门禁**：声明壁厚 `\|Δ\| ≤ 0.01 mm`（严格 `≤`）；若 PartSpec 未声明任何壁厚 → C5 硬项 `not_applicable`（不阻塞）；② 近似最小壁厚 < 约束 `min_wall` **只报 warning**，**不能当合格门**、不计入通过率 |

**C5 局限（写明不装懂）**：射线采样近似可能漏掉小于采样步长的局部薄壁，也非解析下界；精确最小壁厚（滚动球 / 中轴 / 偏置求交）列入 Phase 3+ 工程校验项（§8 C 类，需人工复核）。报告与 UI 必须显示 `approximate: true` 与方法名；**C5 近似项只报 warning，不作合格门、不触发修复、不阻断交付、不作 C 类工程签核**。只有 PartSpec 声明壁厚的精确测量（0.01 mm）才进硬自检。

**修复策略（硬编码）**
- 任一**硬门禁项（`severity: gate`）**为 `fail` → 自动进入修复，**最多 3 轮**（`MAX_REPAIR = 3`，覆盖旧值 2）；`warning` 不触发修复。每轮只把失败硬项、错误码、`traceback_excerpt`（≤20 行）回传给 Repair 调用，产出新脚本。
- 每轮必须写入 `versions/v{n}/repair_log.json`：`round`、`failed[]`（检查项 id + 期望/实测）、`error_code`、`traceback_excerpt`、修复前后脚本 `sha256`、修复前后关键测量值对比、`passed_after`。
- 3 轮后仍失败 → `NEEDS_HUMAN`，保留最后可用版本（如有）并给出 3 轮完整记录；**不得静默重试或放宽断言**；断言阈值（0.01 mm 等）不可由 LLM 或提示词修改。

**验收口径（两率必须分报 + 原始计数 + 防刷分）**
- **一次通过率（first-pass rate）** = 首次生成脚本即通过全部硬门禁检查（修复轮次 = 0）的零件数 / 总零件数。
- **修复后通过率（post-repair rate）** = 修复轮次 ≤3 内通过全部硬门禁检查的零件数 / 总零件数（含一次通过）。
- **定版合格线**：公开集 10 件（一次 ≥8/10、修复后 ≤3 次 ≥9/10）；held-out 10 件（一次 ≥8/10、修复后 ≥9/10）。
- **原始计数**：报告必须同时给出原始计数（如 `8/10`、`9/10`），不只给百分比（样本小，百分比会骗人）；同时报告每件修复轮次分布（0/1/2/3）与失败原因。
- **防刷分**：固定模型/温度/提示词版本；**每件只跑一轮计分**，不挑最好的一轮；冻结后不得再改提示词/断言补救。

**防过拟合与改参测试（摘要；完整规则见 `ROADMAP.md` §3.5–3.6）**
- 公开 10 个固定零件之外，另备 **10 个未公开 held-out 零件**：内容放**私有位置**（不进公开仓），公开仓只提交 **SHA-256 清单 + 评测脚本**；仅评测运行器可读，开发期禁看；**一轮结果公布后即轮换新件**，旧件可公开；**不提前泄题**。
- **改参测试（parametric edit test，单独计分）**：对通过验收的零件改 1–2 个 PartSpec 参数（如 `hole_d` 6→8、`length` 100→120、壳壁 3→4），**0 次 LLM 确定性重算**且 C1–C5 硬项仍全部通过（≤0.01 mm）。

## 7. 多 Agent 演进设计（Phase 3+，**Phase 1 不启用**）

> 背景：用户/林华希望有一个「10 角色」的多 Agent 体系。为避免 Phase 1 过度工程，这里**只做设计契约**；Phase 1 用单 Agent（§6）即可完成闭环。

### 7.1 10 个角色

| # | 角色 | 职责 | 允许的工具 | 单步超时 | 最大重试 | 输出契约 |
|---:|---|---|---|---:|---:|---|
| 1 | **Clarifier 需求澄清官** | 从用户文字提取几何需求，识别缺失关键尺寸并追问（≤3 问） | 只读：用户消息、PartSpec schema | 20 s | 1 | `{questions[], spec_partial}` |
| 2 | **Spec Architect 规格架构师** | 产出规范化 PartSpec（参数表、特征列表、断言、假设） | 只读 schema、校验器（纯函数） | 20 s | 1 | `PartSpec` JSON |
| 3 | **Parametric Modeler 参数化建模师** | 生成/修改 build123d 脚本（含 PARAMS/build） | 只读 PartSpec、API 速查、静态检查器 | 40 s | 2 | `{script}` |
| 4 | **Geometry Verifier 几何自检员** | 对测量结果与 PartSpec 断言比对，输出失败项 | 只读 `MeasurementReport`、`CheckResult`（不执行代码） | 10 s（确定性为主，可无 LLM） | 0 | `CheckResult[]` |
| 5 | **Repair Engineer 修复工程师** | 依据失败断言 + traceback 修改脚本 | 同 Modeler | 40 s | 3 | `{script, fix_summary}` |
| 6 | **Manufacturing Checker 工程校验员** | 壁厚、孔边距、拔模、可打印性等启发式检查（Phase 3+） | 只读测量 + 规则库 | 30 s | 1 | `{issues[]}` |
| 7 | **Preview & Render Artist 预览渲染师** | 生成四视图/转台/渲染图（Blender 外挂，可选） | 渲染队列（独立进程） | 120 s | 1 | `{images[]}` |
| 8 | **Variant Designer 变体/参数设计师** | 批量改参、对比、族表（family table） | 参数编辑（确定性重算） | 30 s | 1 | `{variants[]}` |
| 9 | **Drawing & Docs Scribe 图纸文档员** | 工程图 PDF（三视图/标注）、变更摘要（Phase 3+） | 只读 STEP/测量，PDF 生成器 | 60 s | 1 | `{pdf_path, notes}` |
| 10 | **Supervisor / Guardian 编排监督员** | 调度、预算/超时/循环检测、升级人工、审计；执行 `ApprovalGate` 红线（发布/安装/费用/删除） | 所有元数据（只读），唯一有权终止任务 | 常驻 | — | 审计日志 + 终止原因 |

### 7.2 编排、权限与防死循环

- **编排形态**：确定性有向状态机（DAG），不是 Agent 自由对话。阶段：`Clarify → Spec → Model → Verify → (Repair loop ≤3) → ManufacturingCheck → Preview → Deliver`。Supervisor 只做规则执行，不做内容生成。
- **权限隔离**：每个角色只能调用白名单工具；**只有 Sandbox Gateway 能执行代码**（任何角色都不能直接拿到 shell/文件系统）；网络默认全禁（除 Supervisor 显式允许的只读文档检索，且 Phase 3 默认关）。
- **超时**：每步 wall-clock 超时（表中列）；整单总预算 `TOTAL_WALL_SECONDS`（默认 180 s）；单次 LLM 调用 token 上限（输入 8k / 输出 2k）。
- **防死循环**：
  1. 每阶段独立 `attempt_budget`（Model 2 次、Repair **3 次**、其余 1 次）；
  2. `MAX_GLOBAL_LLM_CALLS = 12` / 请求；`MAX_TOTAL_STEPS = 20`；
  3. 循环检测：对 `(stage, spec_hash, script_hash)` 做去重；同一状态重复出现 2 次 → 立即终止并上报；
  4. 失败升级：Repair **3 次**仍失败 → 不再重试，返回 `NEEDS_HUMAN` + 失败断言 + 最后一个可运行版本；
  5. 预算超限 → Supervisor 强制 `BUDGET_EXCEEDED` 并保留产物；
  6. 所有决策写审计日志（阶段、角色、输入哈希、输出哈希、耗时、token、结果码）。
- **共享状态**：唯一 `ProjectState`（JSON，带版本号）；角色间不传自由文本，只读写结构化字段；每次状态变更版本 +1，冲突由 Supervisor 拒绝。
- **灰度启用**：Phase 3 先只启用 1–5 + 10（Clarify/Spec/Model/Verify/Repair/Supervisor），其余 4 个作为后续可选模块；启用与否由开关控制，单 Agent 模式与多 Agent 模式共享同一沙箱与适配器。
- **审批红线与双大脑对多 Agent 同样生效**：所有角色共用 `ApprovalGate`（§13），涉及发布/安装/费用/删除的动作一律先 `AWAITING_APPROVAL`；LLM 接入层沿用 §6.1 的云端/本地双大脑。

---

## 8. A / B / C 三类模型分级

| 级别 | 名称 | 产出物 | 可编辑性 | 典型来源 | 本产品承诺 |
|---|---|---|---|---|---|
| **A** | **视觉网格模型**（Visual Mesh） | STL/OBJ/GLB + 贴图；三角网格 | ❌ 不可参数化；只能网格编辑 | 3D 生成模型（TripoSR/TRELLIS/Hunyuan 等）、扫描、雕刻 | 仅作渲染/展示/3D 打印预览；**Phase 2 起可选**（仅 MIT 权重默认）；UI 必须标「A 类·网格」 |
| **B** | **可编辑参数化 CAD**（Parametric CAD） | build123d 脚本 + `PARAMS` + **STEP** + STL | ✅ 改参数滑杆 → 确定性重算；可改脚本；可版本控制 | 本产品 Phase 1 输出 | **Phase 1 的核心承诺**：可编辑、可导出 STEP、可自检尺寸 |
| **C** | **工程制造级模型**（Production-grade） | 全约束草图/特征树、公差与配合、GD&T、工程图、材料/热处理、FEA/制造工艺校验记录 | ✅ 且受控（工程变更流程） | 专业 CAD（SolidWorks/Fusion/NX/Onshape）+ 工程师签核 + 本产品检查工具 | **不自动承诺**；Phase 3+ 提供检查工具（壁厚/孔边距/可打印性/FEA）与图纸，最终由人签核；UI 标「需人工复核」 |

**换算关系**：A → B 只能「近似重建」（`CAD-Recode` 等研究模型，非商用权重、不可靠，见 `RESEARCH.md` §4）；B → C 需要约束/公差/工艺知识 + 人工。我们不做「网格一键变制造级 CAD」的虚假承诺。

---

## 9. Local Agent（Windows 本地连接器）安全边界（Phase 4 设计）

**目的**：在用户自己的 Windows 电脑上驱动已安装的 SolidWorks（COM）/ FreeCAD / Blender（Phase 2+），因为云端沙盒跑不了闭源桌面 CAD。

**信任边界（红线）**
1. **用户显式选择加入**：安装连接器、允用某软件、某次会话都是用户在本机点击确认；默认关闭，不做后台常驻执行。
2. **本机执行、最小暴露**：连接器只监听 `127.0.0.1`（或出站 WSS 主动连服务器），不接受公网入站；每台设备一次性配对码换取设备令牌，令牌存 Windows DPAPI（不落明文、不上传）。
3. **类型化命令而非任意脚本**：云/应用侧只能发白名单内的结构化命令（新建零件、改参数、导出、测量……），**`run_script` 类任意代码执行默认禁用**（对比 sw-mcp 默认开启 `run_script`——我们绝不照搬；参照 cadmcp 的 170 个类型化工具思路）。如用户启用高级脚本模式，需每次显式勾选 + 审计。
4. **文件访问白名单**：只能读写用户指定目录（工程目录）；上传文件必须用户逐个确认或由用户发起；连接器不扫描磁盘。
5. **只读优先 / 破坏性操作二次确认**：保存、覆盖、删除、批量修改零件/装配 → 需要用户在桌面弹窗或手机端确认；保留操作审计日志（本机 + 用户可导出）。
6. **沙箱**：连接器自身调用 CAD 的脚本模式在 **Job Object** 内执行（内存/CPU/活动进程数限制，结束即 `TerminateJobObject`）；禁止网络（连接器进程自身除回环/WSS 外无外联）。
7. **胜负手—可撤销**：每次会话生成可回滚的变更记录（CAD 文件备份），提供「一键断开/吊销设备令牌」；用户可随时停用。
8. **合规**：SolidWorks/AutoCAD 等闭源 API 的使用限制以用户已安装软件的许可为准（用户自己的机器、自己的授权）；连接器不修改/不绕过任何许可机制（**闭源 API 条款未逐条核实，需法务复核**）。

**可复用组件（Phase 4）**：`sw-mcp`（MIT，SolidWorks COM，回测/钣金/工程图）、`cadmcp`（MIT，STA 执行器/OpResult/Fake backend/回环 token 认证）、`hjbaard/SolidWorks-MCP`（MIT）。复用时必须保留其版权声明，并关闭其默认的任意脚本执行。

---

## 10. 技术栈最终选型及理由

| 层 | 选型 | 版本（本沙盒实测/核实） | 许可证 | 理由 | 被否选项 |
|---|---|---|---|---|---|
| 语言 | Python | 3.12.16（环境预装） | PSF | build123d 0.15 要求 ≥3.12；生态完整；本沙盒已有 | Node（本沙盒无 Node → 不做构建链） |
| CAD 内核 | **build123d + nanocct（OCCT 8）** | build123d 0.15.0 / nanocct 8.0.2.2（已装已实测） | Apache-2.0 / OCCT LGPL-2.1+exception | 直接 OCCT 8 绑定、单 wheel 55.3 MB 无 VTK、STEP/STL 实测通过、与 text-to-cad/agentcad/build123d-mcp 同生态、符合任务要求 | CadQuery 2.8（拉 `vtk 9.6.2` 更重，未实测）；OpenSCAD（GPL-2.0、无 STEP）；FreeCAD（LGPL，重型 AppImage 767 MB，本沙盒装不上）；Blender（GPL，渲染/动画用） |
| 网格校验 | trimesh | 5.2.6（已装已实测） | MIT | 水密/体积/面数检查简单可靠 | Open3D（更重，Phase 2 再考虑） |
| DXF（可选） | ezdxf | 1.4.5（已随 build123d 安装） | MIT | DXF 事实开放格式 | LibreDWG（GPL-3.0）；ODA（付费） |
| 后端 API | FastAPI + Uvicorn + Pydantic v2 | 0.170.3 / 0.58.0 / 2.14.4（预装） | MIT / BSD | 异步、类型校验、OpenAPI；已预装 | Flask（已有但异步与校验弱） |
| 前端 | 静态 HTML + **vendored three.js**（MIT） | —（无 Node，直接引本地文件） | MIT | 零构建、离线可用、STL 预览简单；Phase 2 需要时再上 Vite/React（R3F MIT） | React/Vite（本沙盒无 Node） |
| 存储 | SQLite（stdlib）+ 本地文件 | Python 3.12 自带 | PSF | 单用户本地零依赖；目录即项目 | Supabase/Postgres（CADAM 方案；对本地优先过重） |
| LLM（双大脑） | `LLMClient`：云端 **OpenAI-compatible** / 本地 **Ollama 等 OpenAI-compatible local server** | 设计；未指定供应商 | — | 用户可选云端 Key 或本地模型（数据不出机）；无厂商锁定；`mock` 仅用于单测 | 无（不自建模型） |
| 测试 | pytest | 9.2.0（预装） | MIT | 简单；含 10 零件基准 | — |
| 沙箱 | subprocess + rlimit + audit hook（Phase 1）；宿主支持时加 netns/容器 | 实测见 §5 | — | 无需特权即可生效的部分先做；局限如实标注 | `unshare`/bwrap/Docker（本沙盒不可用，但生产环境推荐） |
| FreeCAD 校验 | FreeCAD 26.3 `freecadcmd`（外部工具，不入主依赖） | 未安装（受阻） | LGPL-2.1 | 仅用于「STEP 能被 FreeCAD 打开」的验收 | — |

**主仓许可证：Apache-2.0**（理由见 `RESEARCH.md` §5.5）。

---

## 11. 目录规划（Phase 1 实现时创建；本阶段只建 docs/）

```
ai-design-studio/
├── README.md / README.zh-CN.md
├── LICENSE (Apache-2.0)
├── .gitignore / .env.example
├── pyproject.toml
├── ais/                          # Python 包
│   ├── __init__.py
│   ├── cli.py                    # `ais doctor|new|build|param|export|bench`（Phase 1）
│   ├── config.py                 # .env 读取、默认阈值
│   ├── api/
│   │   ├── app.py                # FastAPI：/projects /chat /spec /build /param /export /viewer
│   │   └── schemas.py            # Pydantic：PartSpec、CheckResult、MeasurementReport
│   ├── agent/
│   │   ├── llm.py                # LLMClient（云端 OpenAI-compatible / 本地 Ollama 等 / Mock）
│   │   ├── approval.py           # ApprovalGate：发布/安装/费用/删除 红线
│   │   ├── orchestrator.py       # Phase 1 单 Agent 状态机
│   │   ├── prompts/              # clarify.md / codegen.md / repair.md / cheatsheet.md
│   │   └── parser.py             # 严格 JSON 解析 + 契约层 JSON 修复兜底（显式计数 json_repair_attempts）+ 日志脱敏
│   ├── engines/
│   │   ├── base.py               # CADEngineAdapter 协议 + 错误码
│   │   └── build123d_adapter.py
│   ├── spec/
│   │   ├── schema.py             # 载入 docs/schema/part_spec.v1.schema.json（Draft 2020-12）做结构校验
│   │   └── semantic.py           # 语义校验层（§3.1.2 S1–S12），输出 SemanticIssue[] + blocks_codegen
│   ├── sandbox/
│   │   ├── runner.py             # 子进程内：audit hook + 受限 builtins + 执行
│   │   └── gateway.py            # 宿主侧：Popen + rlimit/JobObject + 超时 + 产物校验
│   ├── checks/
│   │   ├── measure.py            # 孔/圆柱/包围盒/体积
│   │   ├── wall_thickness.py     # C5 最小壁厚（声明壁厚精确=硬门禁；射线采样近似=warning + approximate）
│   │   └── assertions.py         # PartSpec → CheckResult[]（C1–C5 硬编码，severity: gate|warning）
│   ├── storage/
│   │   └── project_store.py      # 目录 + SQLite
│   └── web/                      # 静态 UI（index.html, app.js, viewer.js, vendor/three.*）
├── tests/
│   ├── unit/                     # adapter / sandbox / parser / assertions / approval
│   ├── parts/                    # 10 个公开固定测试零件定义（P01.json … P10.json）
│   ├── heldout/                  # 仅 README（隔离存放规范与盲测规则）；10 个未公开零件不入公开仓
│   ├── param_edit_test.py        # 改参测试（改 PartSpec → 确定性重跑，0 次 LLM 调用）
│   ├── bench_phase1.py           # 真实 LLM 基准（一次/修复后两率分报 + 修复轮次记录）
│   └── freecad_open_check.py     # 调用 freecadcmd 打开 STEP（需 FreeCAD 环境）
├── scripts/
│   └── freecad_open_check.FCMacro  # 在 FreeCAD 中执行：导入 STEP，输出实体数/体积
└── docs/
    ├── RESEARCH.md / ARCHITECTURE.md / ROADMAP.md / PROGRESS.md / EVIDENCE.md
    ├── schema/
    │   ├── part_spec.v1.schema.json        # PartSpec v1.0 正式 JSON Schema（Draft 2020-12）
    │   ├── validate.py                     # 结构层 + 语义层校验脚本 + 正/负例自测
    │   └── examples/mounting_plate.v1.json # 可通过 Schema 校验的正例
    └── PHASE1_BENCHMARK.md       # Phase 1 实测报告（两率 + 原始计数 + 修复轮次）
```

> 注：本阶段（Phase 0 收口）只新增 `docs/schema/` 三个文件，其余代码目录待 Phase 1 开始后创建。

---

## 12. 安全、隐私与合规清单

- [ ] `.env` 永不入库；日志不打印 API Key 与请求头原值（`Authorization`/`Cookie`/`x-api-key` 等必须**脱敏**，只留头名/哈希前缀）——**写入测试断言**；**API Key 仅存本地**（`.env` 或系统凭据库），不进仓库/日志/沙箱环境变量。
- [ ] **人工审批红线**：发布 GitHub、安装软件、产生费用、删除文件四类动作全部经 `ApprovalGate`（§13）由用户明确批准，写审计日志；未批准不执行；**AppContainer Spike 只在 CI Windows runner 上跑，不动宝宝电脑**。
- [ ] **双大脑**：云端 OpenAI-compatible 与本地模型（Ollama / 本地 OpenAI-compatible server）同一契约、可配置切换；本地模式零外联；**契约层 JSON 修复兜底次数显式计数（`json_repair_attempts`）不得隐藏**。
- [ ] **PartSpec v1.0 双层校验**：JSON Schema（`docs/schema/part_spec.v1.schema.json`，Draft 2020-12，`additionalProperties: false`）+ 语义校验层（§3.1.2 S1–S12）；`critical` 的 `ai_default` 未确认必须进 `open_questions` 并阻塞代码生成。
- [ ] **硬编码自检 5 项（C1–C5）**不可被配置/提示词关闭；**C5 近似最小壁厚只报 warning，不作合格门**；修复 ≤3 轮逐轮留痕；**一次通过率与修复后通过率分报 + 原始计数 + 每件只跑一轮**；未公开 held-out 题面不泄露（公开仓只放 SHA-256 清单与评测脚本，一轮公布后轮换）。
- [ ] 默认零遥测：无统计上报；用户可显式开启（Phase 5）。
- [ ] 上传/生成文件保存在本地 `data/`；删除项目即删文件（用户操作，且命中「删除文件」红线须批准）。
- [ ] 第三方声明：需在 `THIRD_PARTY_NOTICES.md` 注明使用了 Open CASCADE Technology（LGPL-2.1 + exception）、build123d/nanocct/trimesh/ezdxf/three.js 等 MIT/Apache-2.0 项目（Phase 1 实现时补）。
- [ ] 不捆绑任何 GPL/AGPL/非商用权重；对 GPL 工具（Blender/FreeCAD）只以独立进程调用并注明。
- [ ] 沙箱模式（`sandbox_mode`）对用户可见：`subprocess-rlimit+audit-hook`（默认）/ `docker` / `firejail` / `appcontainer` / `jobobject` 等；说明当前剩余风险；沙箱 4 要素（§5.0）在 `ais doctor` 中逐项显示。

---

## 13. 人工审批红线（ApprovalGate）

> **红线动作——必须先经用户明确批准，系统不得自动执行、不得默认放行、不得「先做后说」：**

| 动作 | 例子 | 触发点 |
|---|---|---|
| **发布 GitHub** | `git push`、开 PR、发 Release、写 Issue/评论、推送镜像 | CLI `git`/`gh`、CI、Local Agent |
| **安装软件** | `pip/npm/apt/brew install`、下载安装包、下载模型权重、注册系统服务 | 安装脚本、更新器、Local Agent |
| **产生费用** | 任何付费 API/云资源/存储/服务下单，或超出用户设定预算（如云端大脑调用上限） | LLM 计费调用、云部署、购买 |
| **删除文件** | 删除项目/版本/产物/日志/缓存、覆盖不可恢复文件、清空数据目录 | 存储层、`ais` CLI、UI |

**机制**
- 统一入口 `ais/agent/approval.py`：`ApprovalGate.request(action, payload, reason) -> ApprovalRequest`；命中红线列表的动作一律进入 `AWAITING_APPROVAL`，**不执行**，把确切内容（命令、目标、金额/数量、将被删除的路径清单）呈现给用户；用户点「批准」才执行，点「拒绝/超时未批」→ 取消并记录。
- 审批记录落 `data/audit/approvals.jsonl`（时间、动作、载荷 hash、决定、决定来源），**不可被 LLM 生成代码改写**（沙箱无权限访问）。
- 沙箱内 LLM 生成脚本本身**永远不能**发起这四类动作（断网、禁用 subprocess、只写任务临时目录）；需要这些动作的只能由后端工具/用户操作走 `ApprovalGate`。
- Phase 0/1 当前约束：不推送 GitHub、本阶段不写业务代码；任何安装/费用/删除仍需用户点头。
