# AI Design Studio — Phase 2 技术选型与路线图调研（PHASE2_RESEARCH）

> **状态**：Phase 2 技术选型调研文档（只读调研 + 落盘文档），2026-12-30 完成。**未改** `ais/` 现有源码、**未改** `m3-v1`/`m5-v1` Prompt 或 Schema、**未推 GitHub**、**未发 Pachat 消息**、**未删任何文件**。
> **调研方式**：GitHub REST API、PyPI JSON、Hugging Face API、npm registry、官方文档页面（2026-12-30 抓取）+ 本沙盒实测（`build123d 0.15.0` / `nanocct 8.0.2.2` / `ezdxf 1.4.5` / `trimesh 5.2.6` / `pygltflib 1.16.5` / `matplotlib 3.11.2` / `ffmpeg 9.0.2`）。
> **标注约定**：`已核实` = 上述来源直接抓取或本沙盒实测；`未实测` = 仅读官方文档 / 元数据，未在本沙盒运行；`未核实` = 仅二手摘要或推断。价格均按抓取日期 2026-12-30，单位 USD / 1M tokens。
> **探针落盘**：本沙盒实测脚本与产物在 `/workspace/.scratch/phase2-probe/`（仓库外，不污染主仓）。

---

## 0. 结论摘要（TL;DR）

1. **模块 1（图片 → CAD）推荐：路线 A（多模态 VLM → `PartSpec v2` → `build123d` 参数化）作为唯一主线；路线 B（开源 Image-to-3D 权重）只作可选外挂，且默认只允许 MIT 的 `TripoSR`（约 6 GB VRAM）。**
   - 工程可编辑性：路线 A 的产物是 `PartSpec` + 可改参 `build123d` 脚本 → STEP（B 类可编辑参数化），可直接复用现有 Spec-First 门禁、C1–C5 硬门禁与 0-LLM 改参；路线 B 只产出无特征历史的三角网格（A 类），不能参数化、不能改尺寸，无法满足「可编辑参数化 CAD」承诺。
   - 显存/成本：本沙盒无 GPU；按公开资料，8 GB 显存可跑本地 VLM 路线 A（Qwen3.5-4B / Qwen3.5-9B 低量化 / Qwen3-VL-8B / Gemma 4 E4B，第三方数据，**未实测**）；路线 B 只有 `TripoSR` 约 6 GB 能进 8 GB（官方 README），`TRELLIS` ≥16 GB、`TRELLIS.2` ≥24 GB、`Hunyuan3D-2.1` 10–29 GB、`SAM 3D Objects` ≥32 GB 全部超出 8 GB。
   - 云端 VLM 单件成本（按「5k 输入 + 3k 输出 token」假设估算，**未实测 token 数**）：DeepSeek V4.1 Flash（`deepseek-flash`，已支持视觉）低谷约 `$0.0026/件`；Gemini 3.8 Flash 约 `$0.015/件`；Claude Sonnet 5.6 / GPT-6.2 Sol / Gemini 3.1 Pro 约 `$0.04–0.05/件`；Claude Opus 5.6 约 `$0.08/件`；GPT-6.3 Astra 约 `$0.16/件`。
   - 重要发现：**DeepSeek V4.1 Flash 已原生支持图片输入**（官方文档 `Vision ✓`，单图 ≤1024 token，低谷 `$0.15/$0.60` 每 1M）；但 Phase 1 基准用的 **MegaSeek 代理文档只写 `content` 为字符串、仅列出 `deepseek-v4.1-flash` 一个模型，未见图片块说明** → 走 MegaSeek 不能假设可传图，需改用 DeepSeek 官方 API 或 Gemini/OpenAI/Claude/本地 VLM（**未实测**）。
2. **模块 2（2D 工程图）推荐：build123d 0.15.0 原生 `drawing_view` + `section` + `Drafting/ExtensionLine` + `TechnicalDrawing` + `ExportSVG` / `ExportDXF`（Apache-2.0，0 新依赖）做 DXF/SVG；PDF/PNG 用 `ezdxf.addons.drawing` 的 matplotlib 后端（`ezdxf` MIT + `matplotlib` 许可，BSD 兼容，已在沙盒实测 279 KB PDF）；FreeCAD TechDraw（LGPL-2.1+）只作 CI 外部可选对账，不进主依赖；DWG 明确不做（只做 DXF，不引 GPL-3.0 的 LibreDWG）。**
   - 本沙盒实测（P01 安装板）：`drawing_view` 出前/顶/右/等轴测四视图（可见/隐藏线分离），`ExtensionLine` 自动量出 `100`、`8`，`TechnicalDrawing` A4 图框标题栏，`ExportSVG` 80,042 B、`ExportDXF` 384,648 B（DXF 2013 AC1027，`$INSUNITS=4` 毫米，5 个图层，1,058 LINE / 198 SPLINE / 12 ARC / 4 CIRCLE / 11 ELLIPSE），全流程 1.51 s；`ezdxf` 读回 → matplotlib 后端出 PDF 279,144 B / PNG 56,073 B。
   - 关键局限（实测确认）：① DXF 里尺寸标注是「炸开的几何图元」（无 `DIMENSION`/`TEXT` 实体），文字转轮廓 path（SVG 0 个 `<text>`）——可读可打印但**不可在 CAD 里二次编辑**；② 视图比例必须 1:1 才能让自动标注读数正确，缩放件需按规格值另注；③ 剖面需 `section()` 后再 `drawing_view` 投到 XY 面；④ build123d 0.15 无 `Hatch` 剖面线、无自动排版（第一角/第三角需自研布局器；中国 GB/T 常用第一角、build123d 教程示例是第三角）；⑤ TechDraw 的 DXF 导出是无头可用（`TechDraw.writeDXFPage`，R12/R14，局限多），PDF/SVG 需 GUI 进程（`TechDrawGui.exportPageAsPdf/Svg`），FreeCAD 26.3 GUI 还没有「Export Page as PDF」菜单（27.1 才加）。
3. **模块 3（装配体与动画）推荐：`Compound(children=[...])` + `build123d.joints`（`RigidJoint`/`RevoluteJoint`/`LinearJoint`/`CylindricalJoint`/`BallJoint`）做装配与关节；`export_gltf` 原生出 GLB（节点按 `label` 命名，实测由 `pygltflib` 解析确认）；前端用 vendored Three.js（MIT，npm 0.188.0，`GLTFLoader` + `AnimationMixer`/`KeyframeTrack`，不依赖 CDN）；动画/演示片用「`drawing_view` 逐帧 SVG → `ffmpeg`（系统外部进程）→ GIF/MP4」在沙盒已实测跑通（12 帧 → GIF 9,181 B / MP4 8,635 B，h264 480×216）。**
   - **重要 API 变化（实测）**：`build123d 0.15.0` 顶层**没有 `Assembly` 类**；官方 0.15 文档把装配体定义为「`Compound` with children」；`project_to_viewport` 已弃用为 `drawing_view`。
   - **实测坑**：`RevoluteJoint.attach(..., angle=...)` 移动子件后，父 `Compound` 的复合体**不会自动重建**（逐帧 `drawing_view` 结果 md5 完全相同）；每帧重新 `Compound(children=[...])` 后才出帧（md5 68bbe3 / 8c493a / 303cb5 各异）。`export_gltf` 不带动画（`animations=0`），关键帧需前端 Three.js 生成或 `pygltflib`（MIT）回填。
   - 爆炸视图 build123d 无内置 API，需自算偏移向量（写进 `assembly.json`，前端按节点平移；或服务端重定位后逐帧导出）。
4. **许可证红线结论**：新增默认依赖只允许 MIT / Apache-2.0 / BSD 类；`GPL/AGPL`（LibreDWG、OpenSCAD、Blender、CADAM、PyMuPDF）不进主依赖；`LGPL`（FreeCAD TechDraw、ffmpeg 的 GPL 构建、svglib/CairoSVG 的 LGPL-3.0）只可作独立外部进程或**不引**；模型权重里 `TRELLIS.2-4B` 虽 MIT 但其辅助模型 `RMBG-2.0`（CC BY-NC / gated）与 `DINOv3`（Meta 自定义许可，gated）使整条管线**不能当纯 MIT 分发**；`Hunyuan3D-2.1`（腾讯社区许可，欧盟/英国/韩国除外 + 100 万 MAU 门槛）与 `SAM 3D Objects`（SAM License，HF 人工审批门控，≥32 GB）**不进默认分发**；`CAD-Coder` 仓库代码 Apache-2.0 但 HF 权重 `CADCODER/CAD-Coder` **无 license 标签**（缺口，`gudo7208/CAD-Coder` 为 apache-2.0）。
5. **MVP 切分**：**2a 图片 → PartSpec v2 → build123d（5 样例 ≥3 成功）** → **2b 2D 工程图（DXF+SVG 必做，PDF/PNG 选做，10 公开件全覆盖）** → **2c 装配 + 爆炸/关节动画 + GLB/GIF/MP4（2–5 件单级装配 MVP）**。每个子阶段独立可交、独立验收，不互相阻塞（详见 §6）。

---

## 1. 复用边界：Phase 1 现状与本轮不变量

**Phase 1 本地事实（本工作区核实）**：当前分支 `feat/phase1-m5-prep-10parts @ 8f576e4`；本地 `main` 停在 `235f2e2`（Phase 0 定版）；**无 remote**，未推送。全量 `pytest -q` → **222 passed**；公开 10 件确定性回归 10/10、改参 20/20（0-LLM）；MegaSeek `deepseek-v4.1-flash` 真实基准 `first_pass 0/10`、`post_repair 1/10`（P05，2 轮修复）。详见 `docs/PROGRESS.md`。

> **口径差异提示**：brief 背景写「`main @ f51f585` CI 3/3 全绿（FreeCAD 26.3 A3 10/10 零差、Windows AppContainer 11/11）」；本工作区 `git log main` 只有到 `235f2e2`，`git show-ref` 也没有 `f51f585`，且无 remote。本轮未去 GitHub 拉取，按「本地仓库事实」记录此差异，不当作已核实。

**Phase 2 不可打破的复用约束（本文件所有方案默认遵守）**：

| 不变量 | Phase 2 如何复用 / 扩展 |
|---|---|
| **Spec-First**：`PartSpec` 先过结构（JSON Schema Draft 2020-12）+ 语义（S1–S12）双校验才准生成代码；`critical` 的 `ai_default` 未确认阻塞 | 图片路线输出 **`PartSpec v2`**（v1 不变、向后兼容）；`image_estimate` 视同 `ai_default` 处理，关键尺寸未确认必须进 `open_questions` 阻塞 |
| **硬编码 C1–C5**（不可关闭；C3/C4/C5 ≤0.01 mm；C5 近似只报 warning） | 原样复用；C2/C3 比对对象仍是 spec 里的名义值（即便它来自图片估算），**不为图片输入放宽 0.01 mm** |
| **≤3 次修复 / `repair_log.json` / `MAX_LLM_CALLS=8`** | 图片链路只在入口多一步「图 → Spec」，修复循环/状态机不变 |
| **沙箱 4 要素** + **ApprovalGate 四类红线**（发 GitHub / 装软件 / 花钱 / 删文件） | 仍适用：下载 three.js、装新依赖（matplotlib/pygltflib 等）、云端 VLM 花钱都走审批；新代码在沙箱外只做数据处理 |
| **双大脑 `LLMClient`**（OpenAI-compatible，Key 只存本地，日志脱敏，`json_repair_attempts` 计数） | 图片输入只需让 `messages` 支持 content parts（`image_url` base64）；日志不得落图片 base64 |
| **许可证扫描 `scripts/license_scan.py`** | 新依赖/权重进 `THIRD_PARTY_NOTICES.md` 台账；主依赖闭包 0 个 GPL/AGPL 强传染 |
| **0-LLM 改参** | 图片 → Spec → build123d 之后，改参/重算链路完全复用 |

**当前 `PartSpec v1.0` 结构（只读核对，本轮不动它）**：`schema_version="1.0"`；顶层 `part_type/title/summary/parameters/constraints/features/assumptions/open_questions`；`Parameter.source ∈ {user, ai_default}`、`confirmed`、`criticality ∈ {critical, secondary}`；`Constraint.kind ∈ {min_wall, max_aspect_ratio, clearance}`；`features` 为 8 种闭合特征 `oneOf`（box / cylinder / tube / through_hole / counterbored_hole / through_slot / corner_fillet / box_array）；`part_type` 11 个枚举（含 `custom`）；`OpenQuestion.target_kind ∈ {parameter, constraint, assumption}`。

---

## 2. 模块 1：图片输入 / 图生 CAD

### 2.1 两条路线对比矩阵

| 维度 | 路线 A：多模态 VLM → `PartSpec v2` → `build123d` | 路线 B：开源 Image-to-3D 权重 → 网格 |
|---|---|---|
| 输入 | 带尺寸标注的 2D 工程图、单张产品图、多视图照片（2–6 张） | 单图（TripoSR/TRELLIS/TRELLIS.2/SAM 3D）或照片 |
| 输出 | 结构化 `PartSpec v2` JSON → 可改参 `build123d` 脚本 → STEP/STL（**B 类：可编辑参数化**） | 三角网格（STL/GLB/OBJ，带 PBR 贴图；**A 类：不可参数化**） |
| 工程可编辑性 | ✅ 参数面板可滑杆改参、0-LLM 确定性重算、C1–C5 逐项硬门禁 | ❌ 无特征历史、无尺寸标注、无参数；改尺寸只能重生成或逆向（不可靠） |
| 尺寸来源 | 图纸标注/文字 OCR + 参照物比例校准；无标注时「估算 + 明确标注」并进 `open_questions` | 视觉比例估算，绝对尺寸无参照即不可得 |
| 复用 Phase 1 | ✅ 完全复用 Spec-First、语义校验、C1–C5、修复循环、审批、改参 | ❌ 只能当「参考图/预览」，另一条弱管线 |
| 8 GB 显存本地可行性 | ✅ 可：Qwen3.5-4B（≈5.15 GB）、Qwen3.5-9B 低量化（≈5.97–6.6 GB 紧）、Qwen3-VL-8B（≈6.2–6.6 GB）、Gemma 4 E4B（≈6.1 GB）——第三方数据，**未实测** | 仅 `TripoSR`（≈6 GB，官方 README）能进 8 GB；其余 ≥10–32 GB |
| 云端 API 成本（单件，估算） | 约 `$0.0026`（DeepSeek V4.1 Flash 低谷）～ `$0.16`（GPT-6.3 Astra） | Tripo/Meshy 等订阅制 $20/月档（Phase 0 已核实，按 credits）；或云 GPU 租用 |
| 许可证合规 | 云端只走 API（不涉权重）；本地 VLM 权重 Apache-2.0（Qwen3.5 / Qwen3-VL / Gemma 4） | `TripoSR`/`TRELLIS`/`TRELLIS.2` MIT；Hunyuan3D-2.1 腾讯社区许可（地域+MAU）；SAM 3D Objects SAM License（gated）；TRELLIS.2 依赖有非商用件（见 §2.4） |
| 与现有 C1–C5 契合 | ✅ C1–C5 原样硬门禁；估算值进 spec 名义值受同样 0.01 mm 检查 | 只能用网格检查（水密/体积/bbox），无 B-rep 精确尺寸比对 |
| 结论 | **主线（2a）** | **可选外挂（非默认分发包）**；MIT 的 TripoSR 可作「预览网格」插件，TRELLIS 仅在 ≥16 GB GPU 且解决辅助模型许可后再议 |

### 2.2 路线 A：多模态 VLM 候选（2026-12-30 核实）

#### A. 云端 API（价格已核实，抓取于 2026-12-30）

| 模型（API ID） | 图片输入 | 结构化/JSON 输出 | 上下文 | 输入 $/1M | 输出 $/1M | 备注 |
|---|---|---|---|---|---|---|
| **DeepSeek V4.1 Flash**（`deepseek-flash`，即 DeepSeek-V4.1-Flash-1214） | ✅ `Vision ✓` | `Json Output ✓` | 1M | 低谷 `$0.15`（缓存未命中）/ 峰值 `$0.30`；缓存命中低谷 `$0.003` / 峰值 `$0.006` | 低谷 `$0.60` / 峰值 `$1.20` | 图片自动缩放到约 1300×1300 内，**单图上限 1024 tokens**；`detail: low` 缩到 512×512；旧的 `deepseek-v4-flash-vision-exp` 已退役并路由到 Flash 计费。**最便宜，与 Phase 1 同一模型家族** |
| **Gemini 3.8 Flash**（`gemini-3.8-flash`） | ✅（文本/图片/视频） | 支持（见 3 Flash 卡片：Structured outputs Supported） | — | `$0.75`（2026-12-31 前）→ `$1.50`（2027-01-01 起） | `$3.75` → `$7.50` | 页面每日价格以官网为准 |
| **Gemini 3.1 Flash-Lite**（`gemini-3.1-flash-lite`） | ✅ | — | — | `$0.25`（文本/图片/视频） | 未抓取（**未核实**） | 低价批量抽取候选 |
| **Gemini 3 Flash Preview**（`gemini-3-flash-preview`） | ✅（文本/图像/视频/音频/PDF） | Structured outputs Supported | 1,048,576 输入 / 65,536 输出 | `$0.50`（有免费档） | `$3.00` | 免费档可用（用于试跑低成本） |
| **Gemini 3.1 Pro Preview**（`gemini-3.1-pro-preview`） | ✅（多模态） | — | ≤200k 价 | `$2.00`（≤200k）/ `$4.00`（>200k） | `$12.00` / `$18.00`（含思考 token） | 无免费档 |
| **Claude Sonnet 5.6**（`claude-sonnet-5-6`） | ✅（text and images） | JSON/结构化输出支持（见 4.5 对比页；5.x 页面写支持 tool use） | 1M | `$2.00` | `$10.00` | 2026-12-21 发布 |
| **Claude Opus 5.6**（`claude-opus-5-6`） | ✅ | 同上 | 1M | `$4.00` | `$20.00` | 2026-12-21 发布；vision-heavy 工作流定位 |
| **Claude Fable 5.2**（`claude-fable-5-2`） | ✅ | 同上 | 1M | `$8.00` | `$40.00` | 高端推理 |
| **GPT-6.3 Astra**（`gpt-6.3-astra`） | ✅（文本/图片/音频输入） | ✅ | 1,050,000 | `$8.00`（≤272k）/ `$16.00`（长上下文） | `$40.00` / `$60.00` | 当前旗舰（2026-12-11） |
| **GPT-6.2 Sol**（`gpt-6.2-sol`） | ✅（同系多模态） | ✅ | — | `$2.00` | `$10.00` | 更便宜的 GPT-6 档 |
| **GPT-6.1 Terra**（`gpt-6.1-terra`） | —（未单独核实） | ✅ | — | `$1.00` | `$5.00` | 低价档 |
| **GPT-6 Luna**（`gpt-6-luna`） | — | — | — | `$0.10` | `$0.50` | 最便宜档（视觉能力**未核实**） |
| **GPT-5.2**（`gpt-5.2`，旧旗舰） | ✅ 图片输入 | ✅ Structured output | 约 272k–400k（两处口径不一致，**未核实**） | `$1.75` | `$14.00` | 上一代；旧型号对比用 |
| **MegaSeek**（`deepseek-v4.1-flash`） | ❌ 文档未见图片块（`content` 写 string） | — | 200K | 免费档 100M tokens/天 | 免费 | **不能假设可传图**；如需图 + DeepSeek 模型请改用 DeepSeek 官方 API（需 Key，走花钱审批） |

> 口径说明：「结构化输出」列以官方模型卡/定价页标注为准；Claude/Gemini 的 JSON schema 严格模式细节**未在本轮实测**。

#### B. 本地开源 VLM（8 GB 显存档位；权重许可已核实，显存为第三方数据、**未实测**）

| 模型 | 权重许可（HF 标签已核实） | 参数量 / 量化体积（第三方测算） | 8 GB 结论 | 备注 |
|---|---|---|---|---|
| **Qwen3.5-4B**（`Qwen/Qwen3.5-4B`） | **Apache-2.0** | Q8_0 约 4.48 GB + 视觉投影 0.67 GB ≈ 5.15 GB | ✅ 舒适 | 2026 主流开放家族，全尺寸原生读图/视频；Ollama `qwen3.5` |
| **Qwen3.5-9B**（`Qwen/Qwen3.5-9B`） | **Apache-2.0** | UD-Q3_K_XL 5.05+0.92≈5.97 GB；Q4_K_M 5.68+0.92≈6.60 GB | ⚠️ 紧（Q3 舒适 / Q4 紧） | 第三方称 8 GB 卡首选；Ollama `qwen3.5:9b`（约 6.6 GB 下载） |
| **Qwen3-VL-8B-Instruct** | **Apache-2.0** | Ollama 约 6.2–6.6 GB | ⚠️ 紧 | 2025 代专用 VL；`qwen3-vl:8b-instruct` 才是不带 thinking 的 Instruct 版 |
| **Qwen3-VL-4B-Instruct** | **Apache-2.0** | Q4 约 3.3 GB | ✅ 舒适 | 轻量备选 |
| **Gemma 4 E4B**（`google/gemma-4-E4B-it`） | **Apache-2.0** | QAT 约 6.1 GB（Ollama） | ✅ 舒适 | Gemma 4 全系多模态（E 系还带音频） |
| **Gemma 4 12B** | Apache-2.0 | QAT 约 7.2 GB（Ollama） | ⚠️ 很紧 | 12 GB 卡更合适 |
| **GLM-4.6V-Flash** | MIT（第三方表） | Q4_K_M 约 6.3 GB | ⚠️ 紧 | 第三方表来源，**未复核 HF 标签** |
| **MiniCPM-V 4.6**（1.3B） | Apache-2.0（第三方表） | Q4 约 0.8 GB | ✅ 很轻松 | 端侧/手机级 |
| **Ministral 3 8B** | Apache-2.0（第三方表） | Q4 约 5.5 GB | ✅ | Mistral 系 |

> 关键限制（第三方评测，**未实测**）：Qwen3-VL-8B-Instruct 模型卡被评「未记录 JSON 结构化输出」，走本地 VLM 时仍靠现有 `json_extract` 严格 JSON + 计数修复兜底。

#### C. 单件成本估算（**估算**：假设 1 件 = 1–3 张图 + ~2k 系统/提示文字输入 + ~1k/张图 token（按 DeepSeek 上限 1024/图）+ ~3k 输出（PartSpec JSON + build123d 脚本）→ 合计约 5k 输入 + 3k 输出/件）

| 模型 | 输入成本 | 输出成本 | 合计/件 | 备注 |
|---|---:|---:|---:|---|
| DeepSeek V4.1 Flash（低谷） | $0.00075 | $0.0018 | **≈ $0.0026** | 3 图 ≈ 6k 输入 → $0.003；便宜到可忽略 |
| DeepSeek V4.1 Flash（峰值） | $0.0015 | $0.0036 | ≈ $0.0051 | 峰时段为 UTC 周一至周五 01–04、06–10 点 |
| Gemini 3.1 Flash-Lite | $0.00125 | 未核实 | — | 只看输入价 |
| Gemini 3.8 Flash（2026-12-31 前） | $0.00375 | $0.01125 | ≈ $0.015 | 2027-01-01 起翻倍 ≈ $0.03 |
| Gemini 3.1 Pro Preview | $0.01 | $0.036 | ≈ $0.046 | |
| Claude Sonnet 5.6 | $0.01 | $0.03 | ≈ $0.04 | |
| Claude Opus 5.6 | $0.02 | $0.06 | ≈ $0.08 | |
| GPT-6.2 Sol | $0.01 | $0.03 | ≈ $0.04 | |
| GPT-6.3 Astra | $0.04 | $0.12 | ≈ $0.16 | |
| 本地 Qwen3.5-9B（自有 8 GB GPU） | — | — | $0 硬件边际成本 | 时间成本：CPU/GPU 推理未测 |

> 注：以上为「一次成功、无修复」的粗算；Phase 1 真实基准里 9/10 挂在 Spec 门禁，图片 + 结构化输出的 `json_repair_attempts` 与重试会放大输入 token，但单价低，量级不变。**真实 token 数需 2a 实测校准（当前未实测）**。

### 2.3 路线 A 集成设计（不改 Phase 1 现有代码，只列设计）

**数据流（复用现有状态机）**：

```
上传图片（1–6 张：工程图 / 照片 / 多视图）
  → 本地预处理：格式校验（PNG/JPEG/WebP）、可选缩放、sha256、存 project/inputs/
  → IMAGE_TO_SPEC prompt（VLM，JSON Schema 约束）
  → PartSpec v2（含 evidence + 每个参数的 confidence / estimated）
  → 结构校验 + 语义校验（S1–S12 + v2 新规则）
  → [关键估算参数未确认 → open_questions 阻塞] → 用户逐项确认（≤3 问）
  → SPEC_READY → （原有）CodeGen LLM → 沙箱 build123d → STEP/STL
  → 测量 → C1–C5 硬门禁（≤0.01 mm，对 spec 名义值） → PREVIEW_READY
  → 改参 0-LLM 重算（原样复用）
```

**需要的改动点（2a 实现时）**：

| 文件/模块 | 改动（提案） | 是否触碰现有行为 |
|---|---|---|
| `docs/schema/part_spec.v2.schema.json` | **新增** v2（v1 原封不动，继续作为回归基准）；v2 只做加法：`evidence` 顶层块、`source` 增加 `image_estimate`、参数级 `confidence/estimated/estimate_note`；`schema_version` 递增 | 否（v1 不改） |
| `ais/spec/` | 加载 v2；语义校验加 v2 规则（S13–S16，见下） | 否（v1 走原路径） |
| `ais/llm/client.py` | `chat(messages: list[dict[str, Any]])`：支持 OpenAI 风格 content 数组（`{"type":"image_url","image_url":{"url":"data:image/png;base64,..."}}`）；日志只记图片 sha256 + 字节数，**绝不记 base64** | 兼容（旧字符串 content 不变） |
| `ais/llm/prompts.py` | 新 Prompt `IMAGE_TO_SPEC_PROMPT`（新版本号，例如 `p2a-v1`；**不动 `m3-v1`/`m5-v1`**）：要求只输出 `PartSpec v2` JSON、逐参数标 `estimated`/`confidence`、无法判断的进 `open_questions`、多图按 `view`（front/top/right/iso/dimensioned_photo）引用、禁止编造精确小数 | 否 |
| `ais/pipeline/agent.py` | 新增入口方法 `ingest_images(project_id, image_paths)` → 调 VLM → 校验 → 落盘 `spec.json` + `evidence.json`；后续复用现有 `confirm/generate/repair` 流程；新增状态 `INGESTING` 或复用 `CLARIFYING` | 否（新方法） |
| `ais/storage/project_store.py` | 保存 `inputs/`（仅白名单文件）与 `evidence.json`；不新增 delete 方法 | 否 |
| `ais/web/` | 上传图片 → 缩略图 → 「估算参数」徽标（`image_estimate` / confidence）→ 逐项确认 | 否（新增 UI 区） |
| `ais/cli.py` | `ais from-image <project> --images a.png,b.jpg [--note "外径 40mm"]` | 否（新子命令） |

**`PartSpec v2` 字段提案（只增不改）**：

| 位置 | 新增字段 | 说明 |
|---|---|---|
| 顶层 | `evidence` | `{ "modality": "image", "images": [{"id","sha256","width","height","view"}], "vlm": {"provider","model","prompt_version","temperature"}, "scale_reference": {"kind": "dimension_callout"\|"known_parameter"\|"none", "param": "...", "pixels": 123.4, "mm": 40.0} }` |
| `Parameter` / `Constraint` | `source` 枚举加 `"image_estimate"`；新增可选 `confidence`（high/medium/low）、`estimated`（bool）、`estimate_note`（string） | `estimated=true` 的参数在 UI 显著标注；`critical` 且 `estimated=true` 且 `confirmed=false` → 必须进 `open_questions(blocking=true)` 阻塞 |
| `assumptions` | `source` 加 `"image_estimate"` | 说明「看不清/被遮挡」的假设 |
| `open_questions` | `target_kind` 不变；新增 `reason: "unreadable" \| "ambiguous" \| "occluded" \| "no_scale"` | 用于追问与审计 |

**新增语义规则（v2，建议编号接在 S1–S12 后）**：
- **S13**：`schema_version=="2.0"` 时 `evidence` 必填；`source=="image_estimate"` 的参数必须有 `confidence`。
- **S14**：任何 `critical` + `image_estimate` + `confirmed==false` 必须存在对应 `open_questions(blocking=true, status=open)`（与 v1 对 `ai_default` 一致）。
- **S15**：`scale_reference.kind=="none"` 时，所有绝对长度参数必须 `estimated=true` 且 `confidence != "high"`（禁止把无标尺照片说成高置信精确尺寸）。
- **S16**：`estimated=true` 的数值不得参与 `min/max` 之外的「精确公差」声明（v2 暂不引入公差字段，保持简单）。

**复用 Spec-First + C1–C5 的具体方式**：
- C1（封闭有效）/ C2（bbox/体积）/ C3（关键尺寸）/ C4（孔）/ C5（声明壁厚）**完全不变**，比对的是 spec 名义值——哪怕该名义值来自图片估算；**网关确定性不受影响**。
- 图片输入的「现实误差」由 **spec 标注 + 用户确认** 承担，不由放宽 0.01 mm 承担（否则破坏 Phase 1 定版口径）。
- 无标尺单图：VLM 只能给「比例关系」与「相对尺寸」，`scale_reference.kind=none` → 追问（如「给一个已知尺寸：总长/孔径/板厚？」）→ 用户答 → 按比例换算绝对值（VLM 或确定性换算），再进入 C1–C5。
- 多视图照片：要求标 `view`；VLM 合并同一参数的多视图证据，冲突时进 `open_questions`（reason=`ambiguous`）。
- 读图失败/超 PartSpec 特征集：必须返回 `unsupported_features` / `open_questions` 并停止，**不得硬编不存在的特征**（沿用 Phase 1「绝不静默放宽断言」原则）。

**现有 `LLMClient` 兼容性核对（已核实源码）**：`chat(messages: list[dict[str, str]])` 的 content 目前按字符串处理（`ais/llm/client.py` 约 213–230 行），仅需把类型放宽为 `list[dict[str, Any]]` 即可传 content 数组；`generate_json` 的严格 JSON 修复与 `json_repair_attempts` 计数原样复用。

### 2.4 路线 B：开源 Image-to-3D 权重许可与硬件核查（2026-12-30，HF API 标签已核实）

| 模型（HF / GitHub） | 代码许可 | 权重许可（HF 标签） | 显存要求（官方 README/卡） | 地域 / MAU / 其他限制 | 结论 |
|---|---|---|---|---|---|
| **TripoSR**（`stabilityai/TripoSR`；GitHub `VAST-AI-Research/TripoSR`，7,864★，pushed 2026-06-04） | MIT | `license:mit` | 默认单图约 **6 GB VRAM**（官方 README） | 无地域限制；无门控 | ✅ **唯一可进默认/可选插件（MIT、6 GB）**；网格较粗，只作 A 类预览 |
| **TRELLIS**（`microsoft/TRELLIS-image-large`，14,242★ 为该系仓库） | MIT | `license:mit` | NVIDIA GPU **≥16 GB**，仅 Linux 实测 | 部分子模块自有许可 | ⚠️ 仅 ≥16 GB 环境可选（非 8 GB） |
| **TRELLIS.2-4B**（`microsoft/TRELLIS.2-4B`，14,242★，pushed 2026-07-10） | MIT | `license:mit` | NVIDIA **≥24 GB**，Linux；低显存档需约 16 GB 系统内存 | ⚠️ 管线拉取 **DINOv3**（`license:other`，gated manual）与 **RMBG-2.0**（`license:other`，gated auto，第三方称 CC BY-NC 4.0）；`nvdiffrast`/`nvdiffrec` 各自许可 | ❌ 默认不进（显存 + 辅助模型许可不清）；若要用须逐项审依赖 |
| **Hunyuan3D-2.1**（`tencent/Hunyuan3D-2.1`，4,983★） | 无标准 LICENSE（API NOASSERTION） | `license:other`（腾讯 Hunyuan 3D 2.1 Community License） | 形状 10 GB / 纹理 21 GB / 全流程 29 GB（README，Phase 0 已核实） | **不含欧盟、英国、韩国**；发布日 MAU >100 万须另向腾讯申请；不得用输出改进其他 AI 模型；2.5/3.0/3.1 **无公开权重**（仅平台/云 API） | ❌ 不进默认分发；与 Apache-2.0 主仓不兼容（非 OSI + 地域限制） |
| **SAM 3D Objects**（`facebookresearch/sam-3d-objects`，8,001★，pushed 2026-06-02） | NOASSERTION | `license:other`（SAM License，2025-11-19 版）；**HF gated manual**（需人工审批） | NVIDIA **≥32 GB VRAM**、Linux 64-bit（官方 setup.md）；开发者称 V100 32 GB 起 | 全球可用但制裁辖区拒绝；含 ITAR/军事/武器等禁止用途；全文未逐条法务审 | ❌ 默认不进（许可 + 32 GB + 门控） |
| **CAD-Recode**（`filaPro/cad-recode`） | 无 LICENSE 文件 | CC-BY-NC-4.0（Phase 0 已核实） | — | 禁止商用 | ❌ 不进产品 |
| **Text2CAD**（`SadilKhan/Text2CAD`） | 自定义 + CC 徽章 | CC BY-NC-SA 4.0 | — | 非商用 | ❌ |
| **CAD-Coder**（图像→CadQuery VLM；`anniedoris/CAD-Coder` 225★，pushed 2025-07-17；论文 DOI 10.1115/1.4071305，JMD 2026-03） | **Apache-2.0**（GitHub API 已核实） | `CADCODER/CAD-Coder` HF **无 license 标签（缺口）**；另一模型 `gudo7208/CAD-Coder` 为 `apache-2.0` | 学术原型（LLaVA 微调） | 仓库 Apache-2.0；权重许可缺口需先补清 | ⚠️ 学术参考；不进默认（权重许可缺口）；其「图→代码」评测口径（VSR、IoU）可借鉴 |
| **Img2CAD**（`qq456cvb/Img2CAD`，48★，pushed 2026-10-05；arXiv:2408.01437，SIGGRAPH Asia 2025） | **MIT**（GitHub API 已核实） | 未见发布权重 | 研究代码 | 学术原型 | 参考（研究），不进默认 |

**路线 B 的工程局限（已核实/公开论文自述）**：网格无特征历史、无尺寸；CAD-Recode 作者自述复杂形状能力有限且输出非真值特征树；TRELLIS.2 作者也提示原始网格可能有小孔/拓扑不连续（需补洞后处理）。→ 无论是产品承诺（B 类可编辑参数化）还是 C1–C5 精确测量（0.01 mm）都接不上；**只能作为「参考图预览 / 展示渲染」的可选外挂**。

### 2.5 2a 推荐与验收标准

**推荐**：路线 A（VLM → PartSpec v2 → build123d）。默认云端走 **DeepSeek V4.1 Flash 官方 API**（最便宜、视觉已启用、与 Phase 1 模型家族一致；需用户给 Key 并走花钱审批）或 **Gemini 3.8 Flash**（免费档可试跑）；本地 8 GB 走 **Qwen3.5-4B**（稳妥）/ **Qwen3.5-9B 低量化**（紧）；不要把 MegaSeek 代理当作图片通道。**不引入任何 3D 生成权重到默认包**；TripoSR 作为可选插件留到 2c 之后（且下载/装软件需审批）。

**5 个样例（对应 `ROADMAP.md` §4「图片→B 类在 5 个样例 ≥3 成功」）**：

| # | 样例 | 考察点 |
|---|---|---|
| I01 | 带尺寸标注的 2D 工程图（三视图，含 `Ø`、`R`、线性尺寸） | OCR + 结构还原 + 与参考 PartSpec 对齐 |
| I02 | 单张无标注的等轴测产品图 | 比例关系 + `estimated`/`confidence` 标注 + 追问（`no_scale`） |
| I03 | 2–3 张多视图照片（前/顶/侧） | 多视图合并、冲突进 `open_questions` |
| I04 | 带已知参考尺寸的照片（如标尺/币/标注尺寸线） | `scale_reference` 校准 → 绝对尺寸换算 |
| I05 | 超出 PartSpec v2 特征集/描述不清的图 | 必须诚实返回 `unsupported_features`/阻塞，不得硬编 |

**验收标准（2a）**：
1. 5 样例中 **≥3/5** 完成「图片 → PartSpec v2 → 用户确认 → build123d → 沙箱 → C1–C5 硬门禁全过（≤0.01 mm）」，且人工对照参考件主要特征一致（记录逐样例原始计数、VLM 调用数、`json_repair_attempts`、token 成本、耗时）。
2. 关键 `image_estimate` 未确认时，**0 次 CodeGen 调用**（测试断言）；确认后解锁。
3. 图片 base64 不进入日志/异常/磁盘 JSON/`LlmContractRecord`（测试断言）；vault/Key 规则不变。
4. 结构 + 语义 v2 校验正负例各 ≥1（S13–S16 每条 1 正 1 反）；v1 既有 Schema/校验 0 回归（原 222 项测试全绿）。
5. 许可证扫描通过：2a 默认 **0 新依赖**（仅改 `LLMClient`/新 Prompt/新 schema）。
6. 纯确定性测试（MockLLM，脚本化多模态响应）覆盖全链路；**真实 VLM 结果不得伪造**，没有 Key 就如实标「待跑」。

### 2.6 风险与边界

| 风险 | 说明 | 缓解 |
|---|---|---|
| 无标尺/透视照片的绝对尺寸不可得 | 单图无法知道「多少毫米」 | `scale_reference` 校准 + 追问已知尺寸 + 全程标 `estimated`，不承诺工程精度 |
| 图纸投影标准（GB/T 第一角 vs ASME 第三角） | 中国机械图常用第一角投影；VLM 可能按第三角理解视图位置 | Prompt 明确要求判断并向用户确认投影法；PartSpec v2 `evidence` 记 `projection` 字段（建议） |
| OCR 小数/公差误读（Ø6.6、±0.1） | 误读直接进 C1–C5 名义值 | 要求 `confidence`；低置信/被遮挡 → `open_questions`；用户逐项确认 |
| PartSpec v1 特征覆盖不足 | 8 种特征（box/cylinder/tube/hole/沉孔/槽/圆角/box_array）无法表达壳体抽壳、旋转体、阵列之外的形状 | v2 特征只按需扩展，但 2a 初期以上述 8 种 + `custom` 为限，超集诚实拒绝（I05） |
| 幻觉 | VLM 编造尺寸/孔数 | `estimated`/`confidence` 必填 + 无标尺禁止 `high`（S15）+ 用户确认门 + C1–C5 兜底（至少保证 spec 与几何一致） |
| 隐私 | 照片可能含敏感内容；云端传输 | 双大脑：可选本地 VLM；云端调用走用户自己的 Key，日志不落 base64，项目目录仅存用户主动上传的图 |
| 本地 VLM 结构化输出弱 | Qwen3-VL-8B-Instruct 无文档化 JSON 输出 | 复用 `json_extract` 严格解析 + `json_repair_attempts` 计数；必要时 `generate_json` 重试 1 次（已有机制） |

---

## 3. 模块 2：2D 工程图导出（三视图、剖面、尺寸标注、DXF / SVG / PDF）

### 3.1 build123d 0.15.0 原生能力实测（本沙盒，全部已核实）

**版本事实**：`build123d 0.15.0`（Apache-2.0；PyPI 2026-12-30 抓取；GitHub release 2026-12-18「v1.0 前最后一版」，API 将沿用至 v1.0；换内核为 `nanocct` 8；路由 `project_to_viewport` → `drawing_view` 已弃用警告）。`ocpsvg 0.8.0`（Apache-2.0，GitHub `snoyer/ocpsvg` 已核实）随 build123d 安装；`ezdxf 1.4.5`（MIT，PyPI README/classifier 已核实）随 build123d 安装。

| 能力 | 0.15.0 API（实测） | 实测结果（P01 安装板 100×60×8，4×Ø6，R5） | 结论 |
|---|---|---|---|
| 投影视图（含隐藏线消除） | `shape.drawing_view(viewpoint, up=..., look_at=..., focus=None) -> DrawingViewOutput(visible, hidden)` | 前视 6 可见 / 4 隐藏；顶视 12 / 0；右视 30 宽 bbox 正确；等轴测 23 / 21 | ✅ 可用；`project_to_viewport` 仅作弃用兼容 |
| 剖切 | `section(part, section_by=Plane.YZ)` → `Sketch`（面+边） | 面积 480.0、4 边；**原样导出会警告非 XY 平面**；再 `drawing_view` 沿法向投影后 bbox (60, 8, 0)，无警告 | ✅ 需「section → drawing_view 投 XY」两步 |
| 尺寸标注（自动读数） | `Drafting(font_size, decimal_precision, display_units, arrow_length, extension_gap, line_width...)` + `ExtensionLine([p1,p2], offset, draft)` / `DimensionLine(path, draft, label=..., tolerance=...)` | `ExtensionLine` 自动量出 `100` 与 `8`（`label_str`）；`DimensionLine` 支持自定义 `label`（可写 `Ø6`/`4×Ø6`）与 `tolerance` | ✅ 可用；无自动引线/直径符号逻辑，需自研标注规则 |
| 图框 / 标题栏 | `TechnicalDrawing(designed_by, design_date, page_size=PageSize.A4, title, sub_title, drawing_number, sheet_number, drawing_scale, nominal_text_size, line_width)` | A4 图框 bbox 287×196.92 mm；标题栏文字渲染正常 | ✅ 可用（仅图框+标题栏；视图排版要自研） |
| SVG 导出 | `ExportSVG(unit=Unit.MM, scale, margin, ...)` + `add_layer(..., line_color, line_type, line_weight)` + `add_shape(shape, layer)` | 80,042 B；分 5 层（Sheet/Visible/Hidden/Section/Dim）；**0 个 `<text>`（全部转 path）**，174 个 `<path>` | ✅ 可用；文字不可搜索/编辑 |
| DXF 导出 | `ExportDXF(version="AC1027", unit=Unit.MM, line_weight=...)` + `add_layer` + `add_shape` | 384,648 B；`ezdxf.readfile` 读回：版本 `AC1027`、`$INSUNITS=4`（毫米）、5 层；实体：1,058 LINE / 198 SPLINE / 12 ARC / 4 CIRCLE / 11 ELLIPSE（**无 DIMENSION/TEXT/MTEXT**） | ✅ 可用；标注为炸开图元 |
| 3D 导出（对照） | `export_step` / `export_stl` / `export_gltf(binary=True|False)` / `export_obj` / `export_brep` | 见 §4；`dir(build123d)` 无 `export_3mf` | — |
| 耗时（P01 全套） | 建模 + 4 视图 + 2 标注 + 图框 + SVG + DXF | **1.51 s**（含 import build123d 之后的单进程内计时） | ✅ 快 |

**DXF → PDF/PNG/SVG 实测**：`ezdxf.addons.drawing`（`RenderContext` + `Frontend` + `MatplotlibBackend`）读回同一 DXF → `fig.savefig("...pdf")` **279,144 B**、PNG **56,073 B**（150 dpi）；`SVGBackend.get_string(Page(...))` → SVG 304,417 B；耗时 **1.11 s**。环境有 `matplotlib 3.11.2`（系统预装，**非** `pyproject.toml` 声明依赖；Matplotlib License，PSF 风格 BSD 兼容）。渲染有个无害警告：`Fontconfig error: Cannot load default config file`（本沙盒无 fontconfig 配置），但中文/英文标题栏文字实际正常绘出（见 `/workspace/.scratch/phase2-probe/probe_drawing_from_dxf.png`）。

**技术要点（实测踩到的）**：
- `section()` 的边在剖切平面（如 YZ）里，直接丢给 `ExportDXF/ExportSVG` 会报 `Exporting non-planar shape to 2D format`；用 `sec.drawing_view(法向视点, look_at=中心)` 投到 XY 后再导出即可（也拿到 visible/hidden）。
- 比例：`ExtensionLine` 量的是**图纸上的几何长度**。视图 1:1 时读数=真实尺寸；若视图缩放，读数会变成缩放后的尺寸（教程明确要求按真实尺寸画视图）。大件/小件缩放要么按 `PartSpec` 名义值自定义 `label`，要么在视图变换外记录 `drawing_scale` 并换算——建议 MVP 先只支持能放进 A4/A3 的 1:1 视图，超出的按 1:2 / 2:1 缩放并**用 spec 值 label**。
- 剖面线（hatch）：0.15.0 无 `Hatch` 类；剖面区域需自研（如用 `Face.transform`/布尔裁 45° 直线得到剖面线几何），或 MVP 先只画剖面轮廓不填充（明确标注）。
- 文字字体：`TechnicalDrawing`/`Text` 走 `Compound.make_text`（字形轮廓）；SVG 转 path 后不依赖目标字体，DXF 同理。

### 3.2 选型对比矩阵

| 选项 | 版本 / 许可（已核实） | 三视图+隐藏线 | 剖面 | 尺寸标注 | DXF | SVG | PDF | 无头/CI | 结论 |
|---|---|---|---|---|---|---|---|---|---|
| **build123d 原生 `drawing_view` + `section` + Drafting + TechnicalDrawing + ExportDXF/ExportSVG** | 0.15.0 / **Apache-2.0** | ✅（实测） | ✅（两步法实测） | ⚠️ 线性/角度可用（`ExtensionLine`/`DimensionLine`），直径/引线/自动布局需自研 | ✅（AC1027，mm，图层；标注炸开为图元） | ✅（分层；文字转 path） | ❌ 无原生 PDF（转 DXF→ezdxf matplotlib 或另写） | ✅ 纯 Python，已实测 | ✅ **主路径** |
| **ezdxf**（读回/校验 + `addons.drawing` 转 PDF/PNG/SVG；可手写 `DIMENSION` 实体） | 1.4.5 / **MIT**（已核实 PyPI；注意不要装它的 `pymupdf` 可选 extra——PyMuPDF 是 **AGPL-3.0/商业**） | 不投影（只读写 2D DXF） | 不投影 | ✅ 可建真正可编辑 `DIMENSION` 实体（需自研；PyMuPDF/svg 后端之外可选） | ✅ 读写 | ✅（drawing add-on） | ✅（matplotlib 后端，已实测 279 KB） | ✅ | ✅ **DXF 读回校验 + PDF/PNG 转换**（MIT） |
| **FreeCAD TechDraw**（外部可选，CI-only） | FreeCAD 26.3（2026-12-03 发布）/ **LGPL-2.1+**（GitHub API 已核实） | ✅（专业） | ✅（专业） | ✅（专业尺寸/公差/中心线/符号；26.3 有 ISO 细线、剖面线、屏幕模式等改进） | ⚠️ `TechDraw.writeDXFPage` 无头可用，但限制多：仅 R12/R14、不支持缩放、仅 mm、径向/直径尺寸仅在弧内才正确导出、标题栏不导出 | ✅ 需 GUI 进程（`TechDrawGui.exportPageAsSvg`） | ⚠️ 需 GUI 进程（`TechDrawGui.exportPageAsPdf`）；**26.3 GUI 无「Export Page as PDF」菜单（27.1 才加）** | ⚠️ DXF 可无头；SVG/PDF 需 GUI | ⚠️ 只作 CI 外部参考/对账，不作主路径（大、需 GUI、LGPL 外部进程） |
| `svglib` / `CairoSVG`（SVG→PDF） | svglib 2.6.1 / CairoSVG 2.9.1，**LGPL-3.0-or-later**（PyPI 已核实） | — | — | — | — | — | 转换器 | ✅ | ❌ 不进主依赖（LGPL-3.0 不兼容策略；且无必要） |
| `PyMuPDF`（fitz） | 2.3 / **AGPL-3.0 或商业**（PyPI 已核实） | — | — | — | — | — | 转换器 | ✅ | ❌ **严禁**进主依赖（AGPL）；本沙盒系统预装但代码不得 import |
| `reportlab` | 5.2.0 / **BSD 类**（PyPI 已核实） | — | — | — | — | — | ✅ 原生矢量 PDF 生成 | ✅ | 🔸 备选：若要求「纯矢量 PDF」且不用 matplotlib，可后续直接写 reportlab 地面线框图 |
| `LibreDWG` | GPL-3.0（Phase 0 已核实） | — | — | — | DWG | — | — | — | ❌ **严禁**（GPL-3.0）→ DWG 不做 |

**DWG 政策（重申）**：只做 DXF（`ezdxf` MIT），不做 DWG。`LibreDWG` GPL-3.0 禁止；ODA 会员 Commercial 首年 $3,000 且限 100 份分发/不许 SaaS（Phase 0 已核实）→ 除非用户另行决定购买 ODA，否则永久不做。

### 3.3 推荐的 2D 工程图管线（2b）

```
PartSpec（参数/特征/约束） + 已通过 C1–C5 的 part（B-rep）
  → ais/engines/drawing.py（新模块，纯 CPU、无新依赖）
     ├─ 视图规划：按 part bbox 与图幅（A4/A3 横向）选视图比例（1:1 → 1:2 → 2:1）
     ├─ 投影：drawing_view 取 front/top/right/iso（第三角布局）或第一角布局（GB/T，默认配置项）
     ├─ 隐藏线：独立 Hidden 层（ISO_DOT/虚线）
     ├─ 剖面（按 PartSpec/参数触发，如 P04 壳体、P07 轴套）：section → drawing_view → Section 层
     ├─ 尺寸：从 spec 自动映射（length/width/thickness/hole_d/inset/fillet_r/stepped…）
     │        → ExtensionLine（量几何）+ DimensionLine(label="Ø6"/"4×Ø6"/"R5")
     ├─ 图框/标题栏：TechnicalDrawing（title=spec.title, drawing_number, 比例, 单位）
     └─ 输出：
         drawing.svg（ExportSVG；分层 Sheet/Visible/Hidden/Section/Dim）
         drawing.dxf（ExportDXF AC1027/Unit.MM；同分层）
         drawing.pdf / drawing.png（可选：ezdxf.addons.drawing + matplotlib 后端；新增 optional extra `drawing=[matplotlib]`）
  → 落盘 versions/v{n}/drawing.{svg,dxf[,pdf,png]}，白名单 kind 增加 drawing_svg/dxf/pdf
  → CLI `ais drawing <project> --format svg,dxf,pdf --standard first --out DIR`
```

**建议分层/样式**：`Sheet`（图框/标题栏/标注文字轮廓，填充黑，0.1 mm）；`Visible`（0.35 mm 连续）；`Hidden`（灰，`LineType.ISO_DOT`，0.18 mm）；`Section`（细线 + 剖面线）；`Dim`（0.15 mm）；`Center`（中心线，点划线——自研）。

**验收标准（2b）**：
1. 公开 10 件（P01–P10）**10/10** 生成 `drawing.svg` + `drawing.dxf`（+ 可行时 `drawing.pdf`），均非空；`ezdxf.readfile` 校验 `AC1027`、`$INSUNITS=4`、图层齐全。
2. 几何一致性：从导出的 `Visible` 层几何量前视/顶视/右视 bbox，与 part bbox 偏差 **≤0.01 mm**（1:1 视图）；剖面类件（P04/P07/P10 等）`Section` 层边/面积非空。
3. 标注一致性：从 `ExtensionLine.label_str` / `DimensionLine.label_str` 取到的标注字符串与 `PartSpec` 名义值一致（每件至少 2 个线性尺寸 + 至少 1 个孔径/孔数标注）；**标注读数是几何量出来的，不是写死字符串**（除缩放视图按 spec 值覆盖的情形，须记录 `scale`）。
4. 投影法：`--standard first`（第一角，GB/T）与 `--standard third`（第三角）两种布局单测均通过（视图位置互换、不重叠）；默认按用户偏好（建议默认 `first`，文档写明）。
5. PDF 路径：`drawing.pdf` 页数=1、文件大小 > 20 KB、可被 `read_file` 打开查看（非空白）；matplotlib 为 **optional extra**，未装时给出清晰错误信息而不崩主流程。
6. `scripts/license_scan.py` PASS：主依赖闭包仍 0 GPL/AGPL；如引入 `matplotlib`（optional）记入 `THIRD_PARTY_NOTICES.md` 且不依赖 PyMuPDF。
7. 既有 222 项测试 0 回归。

**非目标**：DWG；GD&T/形位公差；可编辑 `DIMENSION` 实体（记作已知局限，Phase 3 可选用 ezdxf 原生 DIMENSION 或 FreeCAD TechDraw）；多张图纸自动分页；剖切平面任意斜切（MVP 只支持主轴平面 X/Y/Z 的剖切）。

---

## 4. 模块 3：装配体与动画（爆炸视图、关节运动、关键帧演示 / GIF·MP4·glTF）

### 4.1 build123d 0.15.0 装配 / 关节能力（已实测）

| 事实 | 实测依据 |
|---|---|
| **0.15.0 顶层无 `Assembly` 类** | `import build123d as bd; hasattr(bd, "Assembly") == False`；0.15 文档《Assemblies》：「In build123d an assembly is a `Compound` with children」；《Hinged box》：「`Compound` given `children` is an assembly」 |
| 装配体 = `Compound(label=..., children=[...])`；子件有 `label/parent/children/location/global_location/leaves`；`do_children_intersect()` 做碰撞检查 | 实测 `Compound(label="hinged assembly", children=[base, arm])` → `children=['base','arm']`、`solids=2`；内核依赖 `anytree`（build123d 依赖，Apache-2.0） |
| 关节类型（`build123d.joints`） | `RigidJoint` / `RevoluteJoint` / `LinearJoint` / `CylindricalJoint` / `BallJoint`；构造可 `RigidJoint("name", to_part=part, joint_location=Location(...))`（实测）；也可在 `BuildPart` 内直接声明（文档《Hinged box》） |
| `RevoluteJoint.attach(other_joint, angle=...)` 改姿态 | 实测 `hinge_base.attach(arm.joints["pivot_arm"], angle=45)` → 子件 `location=(14.3934, 10.6066, 3)`；0° 时 `(25, 15, 3)` |
| **坑：`Compound` 不随子件移动自动重建** | 实测：同一个 `Compound` 反复 `attach(angle=0/45/90)` 后 `drawing_view` 输出 md5 完全相同（f4d29f…）；每帧重建 `Compound(children=[base, arm])` 后 md5 各不相同（68bbe3 / 8c493a / 303cb5）。build123d PR #1540 描述也同样提到「Attaching a plain Solid child still doesn't rebuild the compound at all」的部分限制 → 2c 代码必须「改姿态后重建 Compound」 |
| `export_gltf(assembly, path, binary=True)` | 实测 GLB 8,168 B / glTF 6,485 B；`pygltflib` 解析：节点 `[('hinged assembly', children=[1,2]), ('base', mesh 0), ('arm', mesh 1)]`，meshes=`['base','arm']`，scenes 根节点 0，**animations=0**；`export_step(assembly)` 32,537 B |
| 0.15.0 `export_gltf` 方位 | Release notes：`export_gltf` now writes a shape that has a location where it is（`Pos(0,0,10) * Box` 在 glTF +Y 上 10）；OCCT +Z-up → glTF +Y-up 映射在 exporter docstring 中 |
| 无内置爆炸/关键帧 API | `grep -rn "explode\|keyframe\|animation" build123d/*.py` 只命中 `export_gltf` docstring 的「animations」字样 → 爆炸偏移与关键帧必须自研 |
| 无 `export_3mf` | `dir(build123d)` 只有 `export_step/export_stl/export_gltf/export_obj/export_brep`（+`Lib3MF` 符号） |

**装配体/关节文档参考**（0.15.0 已核实）：`Assemblies` / `Joints` / `Hinged box` 教程（见 §8 URL）。关节 `attach` 语义：「self 不动，other 移到 self」。

### 4.2 导出格式与可选库

| 能力 | 选型 | 许可（已核实） | 实测/说明 |
|---|---|---|---|
| 装配体 STEP | `build123d.export_step` | Apache-2.0（build123d）+ OCCT LGPL-2.1+exception（经 nanocct） | 实测 32,537 B（2 件装配） |
| 装配体 glTF/GLB（节点层级+名称） | `build123d.export_gltf(binary=True)` | 同上 | 实测节点名=`label`；不带动画 |
| 回填 glTF 动画（可选） | `pygltflib 1.16.5` | **MIT**（PyPI 已核实） | 沙盒已装（系统环境）；可写 animations/materials；**未实测写动画** |
| 网格加载/导出/检查（备选） | `trimesh 5.2.6` | **MIT** | 已在主依赖；GLB 导出能力有，但不是主路径 |
| 前端 3D 与动画 | **Three.js 0.188.0**（npm latest，2026-12-21；MIT） | **MIT**（npm/GitHub 已核实） | `GLTFLoader` 读 glTF（含 `animations`）、`AnimationMixer` + `KeyframeTrack` 做关键帧、`OrbitControls`；**零 CDN、本地 vendored、无 Node 构建**（ES module + importmap）。挂点已在 `ais/web/vendor/README.md`（`window.AIS_USE_THREE_RENDERER`），当前默认仍是自研原生 WebGL 渲染器 |
| 演示片/GIF | **ffmpeg** 系统外部进程 | ffmpeg 9.0.2 本沙盒构建为 **GPL**（`--enable-gpl`，含 librsvg 解码 + libx264/libvpx/gif） | **实测**：12 帧 SVG（build123d `drawing_view` 关节 90° 扫掠）→ `ffmpeg -framerate 4 -i frame_%02d.svg ...` → **GIF 9,181 B**；**MP4 8,635 B**（h264，480×216，12 帧，yuv420p，注意高度须偶数 `scale=480:-2`）。许可：ffmpeg 是独立可执行文件、**不链接进主仓、不进 Python 依赖、不随仓库分发**；若未来 Docker 镜像打包 ffmpeg 须按 GPL 处理（建议保持外部可选/用户自装） |
| Blender 外挂（非 2c） | `blender --background` 独立进程 | GPL（外部进程） | Phase 0 已核实；沙盒未装；2c 不依赖 |

### 4.3 三件事的实现方案

1. **爆炸视图（2c-1）**：
   - 数据：`assembly.json`（新）——`parts[{label, part_spec/project, instance, placement}]`、`joints[{type,label,axis,range,mates}]`、`explode[{part, vector}]`。
   - 算法：MVP 取「从装配中心指向子件中心的单位向量 × 爆炸系数」或由 spec 显式给定方向（如沿 Z）；子件位移 = `vector * t`（`t∈[0,1]` 滑杆或动画曲线）。
   - 实现：服务端可生成 `exploded.glb`（重定位后重建 `Compound` 再 `export_gltf`）；前端按 `assembly.json` 对 glTF 节点做位移（Three.js 按节点名查找）。
2. **关节运动 / 关键帧（2c-2）**：
   - 关键帧语义：`[{t, joint, value}]`（Revolute=angle deg；Linear=position mm；Cylindrical=angle+position）。
   - 2D 演示（已实测）：对每个 `t` 用 `joint.attach(..., angle=...)` → **重建 `Compound`** → `drawing_view`（等轴测）→ `ExportSVG` 帧 → ffmpeg GIF/MP4。这条不用浏览器/GPU，纯 CPU 可跑（12 帧 + 编码耗时很小）。
   - 3D 交互：前端 Three.js 用 `AnimationMixer` + `QuaternionKeyframeTrack`（关节节点）或滑杆直接改节点 quaternion；或服务端用 `pygltflib` 把关键帧写进 GLB `animations` 再 `GLTFLoader` 播放（**未实测**）。
3. **转台/演示（2c-3，可选）**：
   - 2D 转台：`drawing_view` 绕 Z 每帧换视点 → SVG → ffmpeg（同上，已实测路径）。
   - 3D 着色转台：MVP 不做（需 WebGL 截图或 Blender 外挂）；Phase 2 后段或 3 阶段再评估 Blender（GPL 外部进程）/ 浏览器录制。

### 4.4 选型对比矩阵（装配与动画）

| 选项 | 许可 | 装配/约束 | 爆炸 | 关键帧动画 | GLB 导出 | 演示片 | 结论 |
|---|---|---|---|---|---|---|---|
| **build123d `Compound(children)` + Joints + `export_gltf`** | Apache-2.0 | ✅ 5 类关节（实测） | ❌ 自算偏移 | ❌ 无内置（自研关键帧） | ✅（实测，节点名=label，无动画） | ❌ | ✅ **服务端主路径** |
| **Three.js 0.188.0（vendored）** | MIT | 不建模（显示） | ✅ 节点位移 | ✅ `AnimationMixer`/`KeyframeTrack` | 读 GLB（GLTFLoader） | 浏览器内交互；导出视频需录屏/截图（未做） | ✅ **前端主路径**（下载 vendored 需审批） |
| **ffmpeg（系统外部）** | GPL 构建（外部进程）；另有 LGPL 构建 | — | — | — | — | ✅ GIF/MP4（已实测） | ✅ **2D 演示片编码**；不进主依赖/不分发二进制 |
| `pygltflib` | MIT | — | — | ✅ 可写 glTF animations | ✅ 读写/校验 | — | 🔸 可选（写动画/校验 GLB） |
| `trimesh` | MIT | — | — | ❌ | ✅ GLB | — | 🔸 已在主依赖，备用网格工具 |
| Blender（`--background`） | GPL（外部进程） | — | 可做 | 可做 | ✅ | ✅ 渲染/转台 | ⏸ 2c 不用；后续可选外挂 |

### 4.5 2c 里程碑与验收标准（详见 §6）

推荐把 **2c 再切两个小步**（避免大而全）：
- **2c-1 装配 + GLB（只读展示 + 爆炸滑杆）**：`assembly.json` + `assembly.step` + `assembly.glb` + 前端（原生渲染器或 Three.js 加载 GLB）+ 碰撞检查（`do_children_intersect`）+ 单测。
- **2c-2 关节动画 + 2D 演示片（GIF/MP4）**：关键帧 JSON + 逐帧 `drawing_view` SVG + ffmpeg 编码 + 前端滑块/播放（Three.js AnimationMixer 可选）。

**验收标准**：
- 2–5 件单级装配（至少含 1 个 RevoluteJoint 或 LinearJoint）可构建、可导出 `assembly.step` + `assembly.glb`；GLB 解析（`pygltflib`）节点数/名称与装配子件一致；`do_children_intersect()` 报告无碰撞（或给出碰撞体积）。
- 爆炸：`explode` 系数 0→1 时子件节点位移正确（单测节点 transform / 浏览器手动验收）；**不要求**浏览器自动化（本沙盒无浏览器，如实标「待用户本机验收」）。
- 动画：≥12 帧关键帧 → GIF 与 MP4 均生成且可被 `ffprobe` 读出（h264/yuv420p，偶数尺寸）；ffmpeg 缺失时清晰报错并保留 SVG 帧。
- 0 新增 GPL/AGPL 进主依赖；three.js（若 vendor）MIT 记入 `THIRD_PARTY_NOTICES.md` 且零 CDN；`license_scan.py` PASS。
- 既有 222 项测试 0 回归。

---

## 5. 许可证红线核查（汇总，2026-12-30）

### 5.1 允许直接进主依赖（宽松许可，已核实）

| 组件 | 许可 | 用途 / 证据 |
|---|---|---|
| `build123d 0.15.0` | Apache-2.0 | 已有；GitHub API / PyPI |
| `nanocct 8.0.2.2` | Apache-2.0（绑定）+ OCCT LGPL-2.1+exception | 已有；metadata 表达式已列 |
| `ocpsvg 0.8.0` | Apache-2.0 | build123d 依赖（GitHub `snoyer/ocpsvg`） |
| `ocp_gordon 0.4.0` | Apache-2.0 | build123d 依赖（metadata） |
| `anytree` | Apache-2.0（build123d 依赖，metadata 列出；许可以发行文件为准，**未单查**） | 装配树 |
| `ezdxf 1.4.5` | MIT | 已有（随 build123d）；PyPI README + classifier |
| `trimesh 5.2.6` | MIT | 已有 |
| `pygltflib 1.16.5` | MIT | 可选（2c） |
| `three.js 0.188.0` | MIT | 前端 vendored（需审批下载） |
| `matplotlib 3.11.2` | Matplotlib License（PSF 风格，BSD 兼容） | 2b 可选（PDF/PNG） |
| `reportlab 5.2.0` | BSD 类 | 2b 备选（PDF） |
| `Pillow 13.0.0` | MIT-CMU（HPND） | 已有沙盒；图片预处理可选 |
| `imageio 2.39.0` | BSD-2-Clause | 可选；非必需 |
| `Qwen3.5` / `Qwen3-VL` / `Gemma 4` 权重 | Apache-2.0 | 本地 VLM（HF 标签已核实；**未跑**） |
| `TripoSR` | MIT（代码+权重） | 可选外挂（HF `license:mit`） |
| `TRELLIS` / `TRELLIS.2-4B` 本体 | MIT | 但 TRELLIS.2 辅助模型有非宽松许可（见 5.3） |
| `Img2CAD` | MIT（GitHub API） | 仅研究参考 |

### 5.2 只能作独立外部进程 / 或需声明（不复制源码、不链接）

| 组件 | 许可 | 处理 |
|---|---|---|
| OCCT（经 `nanocct` 轮子） | LGPL-2.1 + OCCT exception | 已在 `THIRD_PARTY_NOTICES.md` 声明；不改 OCCT 源码 |
| **FreeCAD 26.3 / TechDraw** | **LGPL-2.1+**（GitHub API） | 仅 CI/外部可选对账（独立进程）；不复制源码；不分发修改版 |
| **ffmpeg（本沙盒 GPL 构建）** | GPL（`--enable-gpl`） | **仅系统外部/可选进程**；不进 Python 依赖、不进仓库、不随 wheel 分发；将来如进 Docker 需按 GPL 审视（建议用户自装或独立层） |
| Blender（未来） | GPL | 仅 `--background` 独立进程，不链接 |

### 5.3 禁止进入主依赖 / 权重不进默认分发（红线）

| 组件 | 许可（已核实） | 原因 |
|---|---|---|
| **PyMuPDF**（`pymupdf 2.3`） | **AGPL-3.0 或商业** | 强传染 AGPL；`ezdxf` 的 drawing pymupdf 后端是可选 extra，**必须避开**（本沙盒系统虽预装，代码不得 import） |
| `svglib 2.6.1` / `CairoSVG 2.9.1` | **LGPL-3.0-or-later** | LGPL-3.0 与 Apache-2.0 策略不符；无必要（有 matplotlib 后端） |
| **LibreDWG** | GPL-3.0 | DWG 不支持 |
| OpenSCAD | GPL-2.0 | 不用 |
| Blender | GPL | 仅外部进程（上述） |
| CADAM | GPL-3.0 | 不复制 |
| **Hunyuan3D-2.1** | 腾讯社区许可：**不含欧盟/英国/韩国**；>100 万 MAU 须申请；不得用输出改进其他 AI；3.0/3.1 无公开权重 | 非 OSI + 地域限制 → 不进默认分发 |
| **SAM 3D Objects** | SAM License（自定义，gated manual，含 ITAR/军事等禁止条款） | 不进默认；需法务审 |
| **TRELLIS.2 辅助依赖**：`RMBG-2.0`（`license:other`，gated auto；第三方称 CC BY-NC）、`DINOv3`（`license:other`，gated manual） | 非商用 / 自定义 + 门控 | 使 TRELLIS.2 整条管线**不能按纯 MIT 打包**；不进默认 |
| **CAD-Recode** 权重 | CC-BY-NC-4.0 | 禁止商用 |
| **Text2CAD** | CC BY-NC-SA 4.0 | 禁止商用 |
| **CAD-Coder**（`CADCODER/CAD-Coder`） | HF **无 license 标签**（仓库代码 Apache-2.0） | 权重许可缺口 → 不进默认；如需用先补授权确认（另一份 `gudo7208/CAD-Coder` 为 apache-2.0，但为另一套原型） |
| 一次性 Key / 云端调用 | — | 继续遵守：Key 只进本地 `.env`/vault、调用花费用户审批、日志脱敏；图片 base64 不落日志 |

---

## 6. Phase 2 分阶段里程碑（2a / 2b / 2c）与验收标准

> 原则：三个子阶段**互相独立、可分别交付**；都建立在 Phase 1 已通过的「Spec-First + C1–C5 + 沙箱 + 审批 + 双大脑」之上；**不把多条线揉进一个大而全的里程碑**。每个子阶段的验收都要有可运行命令与原始计数，禁止伪造结果。

### 6.1 2a — 图片输入 → PartSpec v2 → build123d（主线路线 A）

| 项 | 内容 |
|---|---|
| 范围 | `PartSpec v2` Schema（新增，v1 不动）；`LLMClient` content parts；`IMAGE_TO_SPEC_PROMPT`（新版本）；`ingest_images`；Web 上传/估算徽标/确认；CLI `ais from-image`；5 样例评测 `eval/image_to_spec_5cases.py` |
| 依赖 | 无新 Python 包；云端 VLM Key（用户给，花钱审批）或本地 Ollama VLM（装模型属下载/装软件审批）；**不引 3D 生成权重** |
| 交付物 | `docs/schema/part_spec.v2.schema.json` + 正/负例；`ais/llm/prompts.py` 新 Prompt + 哈希；`ais/pipeline/agent.py` 新入口；`ais/web/` 上传区；`docs/PHASE2_IMAGE_BENCHMARK.md`（原始计数） |
| 验收 | ① 5 样例 **≥3/5** 走通「图片→Spec v2→确认→build123d→沙箱→C1–C5 ≤0.01 mm」并留原始计数；② `critical` `image_estimate` 未确认时 CodeGen 调用 = 0；③ S13–S16 正负例；④ v1 与既有 222 项测试 0 回归；⑤ 日志/磁盘无图片 base64、无 Key 泄漏；⑥ `license_scan.py` PASS（0 新依赖） |
| 不做 | 图像分割/自动裁剪物体；手写草图识别（sketch→constraints）；3D 权重；工程图（2b）与装配（2c） |

### 6.2 2b — 2D 工程图导出（DXF + SVG 必做；PDF/PNG 选做）

| 项 | 内容 |
|---|---|
| 范围 | `ais/engines/drawing.py`：视图规划（1:1 优先，超幅按 1:2/2:1 + spec 值标注）、第一角/第三角切换（默认第一角 GB/T）、`drawing_view` 三视图+等轴测、隐藏线层、`section()` 剖面、自动尺寸（`ExtensionLine`/`DimensionLine` 自定义 label `Ø`/`R`）、`TechnicalDrawing` 标题栏、`ExportSVG`/`ExportDXF`；PDF/PNG 经 `ezdxf.addons.drawing` + matplotlib（optional extra）；CLI `ais drawing`；API 产物 kind；`tests/unit/test_drawing.py` + 10 件回归 |
| 依赖 | build123d 0.15.0 / ezdxf 1.4.5（已有）；**可选** `matplotlib`（新增 optional extra `drawing`，需审批装包；许可兼容） |
| 交付物 | `ais/engines/drawing.py`、`ais/cli.py` `drawing` 子命令、Web 下载按钮、`docs/PHASE2_DRAWING.md`（含 10 件样例图与实测） |
| 验收 | ① 10/10 件出 SVG+DXF（PDF 可行时也出）；② 读回 DXF：`AC1027`、`$INSUNITS=4`、图层齐全、实体数 >0；③ 前/顶/右视图几何 bbox 与 part bbox ≤0.01 mm；④ 标注字符串与 PartSpec 数值一致（每件 ≥2 线性 + ≥1 孔径/孔数）；⑤ 剖面件（P04/P07/P10 等）Section 层非空；⑥ 第一角/第三角布局单测；⑦ PDF 可打开、非空白；⑧ `license_scan.py` PASS；⑨ 既有 222 项 0 回归 |
| 不做 | DWG；GD&T；可编辑 DIMENSION 实体；多页自动分页；FreeCAD TechDraw 主路径（只留 CI 外部可选脚本） |

### 6.3 2c — 装配体与动画（拆 2c-1 / 2c-2 两个小步）

| 项 | 2c-1：装配 + GLB（爆炸滑杆） | 2c-2：关节动画 + 2D 演示片（GIF/MP4） |
|---|---|---|
| 范围 | `assembly.json` 规范（2–5 件单级装配；placement + 5 类关节元数据 + `explode` 向量）；`ais/engines/assembly.py`（`Compound(children)`、Joints、`do_children_intersect`、**改姿态后重建 Compound**）；`export_step` + `export_gltf(binary=True)`；前端加载 GLB（Three.js 或原生）与爆炸滑杆；CLI `ais assembly` | 关键帧 JSON（t/joint/value）；逐帧 `attach`→重建 Compound→`drawing_view`→`ExportSVG`；`ffmpeg` 编码 GIF/MP4（外部可选进程）；Three.js `AnimationMixer` 可选；CLI `ais anim` |
| 依赖 | build123d 0.15.0（已有）；**可选** `three.js 0.188.0`（MIT，需审批下载 vendored，零 CDN）；`pygltflib`（MIT，可选校验） | `ffmpeg`（系统外部进程，GPL 构建只做外部调用）；`pygltflib`（可选写 glTF 动画，**未实测**） |
| 交付物 | `ais/engines/assembly.py`、`assembly.json` 规范、样例装配（2 件铰链 + 1 个 3 件装配）、浏览器验收说明、`docs/PHASE2_ASSEMBLY.md` | 帧生成 + ffmpeg 封装、样例 GIF/MP4（probe 已有 12 帧样例）、`docs/PHASE2_ASSEMBLY.md` 动画节 |
| 验收 | ① 2–5 件装配 STEP+GLB 导出；pygltflib 解析节点名与子件 label 一致、meshes 数=子件数；② `do_children_intersect` 结果记录；③ 爆炸 t=0/1 节点位移与 `assembly.json` 一致（单测；浏览器目视待用户本机）；④ 既有 222 项 0 回归；⑤ `license_scan.py` PASS | ① ≥12 帧动画出 GIF+MP4，`ffprobe` 读 h264/yuv420p/偶数尺寸/帧数；② ffmpeg 缺失时清晰报错且保留帧；③ 帧间 md5 不同（防「Compound 未重建」回归测试）；④ 0 新增 GPL/AGPL 进主依赖 |
| 不做 | 多级子装配、机构自由度求解、干涉体积剖分、Blender 3D 着色转台、实时协同 | 3D 着色视频渲染（需浏览器/GPU/Blender） |

**Phase 2 总出口（对应 `ROADMAP.md` §4）**：图片→B 类 5 样例 ≥3 成功（2a）；2D 工程图 DXF/SVG 10 件 10/10（2b）；装配/动画样例通过（2c）；**许可证审计通过**；所有新旧测试全绿；不伪造任何基准分。

---

## 7. 未核实项清单（诚实标注）

| # | 项 | 状态 | 说明 |
|---|---|---|---|
| 1 | 本沙盒无 GPU | 未实测 | Qwen3.5/Qwen3-VL/Gemma 4 的 8 GB 显存可行性来自第三方测算（digialps 2026-12-25、aliteq 2026-12-30、vdf.ai 2026-10-06），非本机实测 |
| 2 | 云端 VLM 真实看图效果 / token 消耗 | 未实测 | 无 Key；§2.2C 成本为估算（假设 5k 入 + 3k 出）；需 2a 实跑校准 |
| 3 | MegaSeek 是否接受图片 content 块 | 未核实 | 其 docs 只见 `content` string；DeepSeek 官方 API 明确 `Vision ✓`；**若走 MegaSeek 需先实测** |
| 4 | Gemini/OpenAI/Claude 的 JSON Schema 严格结构化输出细节 | 未实测 | 模型卡标注支持，但未调用验证 |
| 5 | Qwen3-VL-8B-Instruct 无文档化 JSON 输出 | 第三方评述 | 来自 anchorterminal 评测文；未实测 |
| 6 | 本地 VLM 经 Ollama OpenAI-compatible 接口的 `image_url` data URL 兼容性 | 未实测 | 需 2a 验证 |
| 7 | TRELLIS.2 的 `RMBG-2.0` 具体许可文本（第三方称 CC BY-NC 4.0） | 部分核实 | HF 标签为 `license:other` + gated auto；未逐条读许可全文；DINOv3 为 `license:other` + gated manual |
| 8 | `anytree` 许可 | 未单查 | build123d 依赖；通常 Apache-2.0，进主依赖前由 `license_scan.py` 核 |
| 9 | GLM-4.6V-Flash、MiniCPM-V 4.6、Ministral 3 许可标签 | 二手 | 来自 vdf.ai 汇总表；未逐个查 HF API |
| 10 | 3D 着色转台（Three.js 录屏/Blender） | 未做 | 2c 不做；仅验证了 2D SVG 帧 → ffmpeg 路线 |
| 11 | `pygltflib` 写 glTF `animations` | 未实测 | 已确认库支持该字段；未写样例验证 |
| 12 | 浏览器内 Three.js 加载 build123d GLB / AnimationMixer | 未实测 | 本沙盒无浏览器；需用户本机目视验收（与 Phase 1 M4 同样口径） |
| 13 | build123d `export_gltf` 生成的 GLB 经 Three.js GLTFLoader 的兼容性 | 未实测 | 已用 pygltflib 解析结构成功（节点/网格/场景） |
| 14 | FreeCAD 26.3 TechDraw 无头导出 PDF/SVG 的当前可行性 | 未实测 | 官方文档/论坛：DXF 无头可用（`writeDXFPage`）；PDF/SVG 经 `TechDrawGui` 需 GUI 进程；26.3 GUI 无 PDF 导出菜单（27.1 新增） |
| 15 | 第一角投影（GB/T 4458.1）在 build123d 无内置布局 | 设计层 | 0.15 教程示例是第三角；第一角需自研布局（视图位置互换） |
| 16 | Phase 1 的 `main @ f51f585` / CI 3/3 状态 | 与本地不一致 | 本地 `main=235f2e2`、无 remote；见 §1 口径差异提示 |
| 17 | 「build123d 0.15 是否会在 v1.0 移除 `project_to_viewport`」 | 文档已述 | Release notes：带 `DeprecationWarning` 的在 v1.0 计划移除 → 新代码只用 `drawing_view` |
| 18 | 本沙盒系统预装的 `pymupdf`/`matplotlib`/`reportlab` 是否被主依赖间接拉起 | 部分核实 | `ezdxf` 依赖列表里 `matplotlib/PyMuPDF/Pillow` 是**可选** extras；主依赖不含（metadata 的 requires 无 extra 标记项为 pyparsing/typing_extensions/numpy/fonttools）。2b/2c 落地时 `license_scan.py` 必须复核闭包 |

---

## 8. 全部来源 URL（按抓取日期 2026-12-30）

**build123d（版本、API、文档）**
- https://github.com/build123d/build123d/releases/tag/v0.15.0
- https://github.com/build123d/build123d/releases
- https://github.com/build123d/build123d/discussions/1651
- https://build123d.readthedocs.io/en/stable/how_to/projection/view.html
- https://build123d.readthedocs.io/en/stable/tutorials/bracket_drawing.html
- https://build123d.readthedocs.io/en/stable/how_to/assemblies.html
- https://build123d.readthedocs.io/en/stable/how_to/joints.html
- https://build123d.readthedocs.io/en/stable/tutorials/hinged_box.html
- https://build123d.readthedocs.io/en/latest/reference/import_export.html
- https://github.com/build123d/build123d/pull/1540
- https://pypi.org/project/build123d/0.15.0/
- https://pypi.org/pypi/build123d/json
- https://github.com/build123d/nanocct
- https://github.com/snoyer/ocpsvg

**ezdxf / 2D 转换 / 许可相关**
- https://pypi.org/pypi/ezdxf/json
- https://ezdxf.readthedocs.io/en/stable/addons/drawing.html
- https://pypi.org/pypi/svglib/json
- https://pypi.org/pypi/cairosvg/json
- https://pypi.org/pypi/pymupdf/json
- https://pypi.org/pypi/reportlab/json
- https://pypi.org/pypi/pygltflib/json
- https://pypi.org/pypi/trimesh/json
- https://pypi.org/pypi/pillow/json
- https://pypi.org/pypi/imageio/json

**FreeCAD / TechDraw**
- https://github.com/FreeCAD/FreeCAD
- https://www.freecad.org/releases/26-3/
- https://wiki.freecad.org/Release_notes_26.3
- https://wiki.freecad.org/TechDraw_Workbench
- https://github.com/FreeCAD/FreeCAD-documentation/blob/main/wiki/TechDraw_ExportPageDXF.md
- https://wiki.freecad.org/Headless_FreeCAD
- https://forum.freecad.org/t/export-techdraw-to-svg-dxf-from-command-line/81904
- https://forum.freecad.org/t/techdraw-page-to-pdf-headless-scripting/90122
- https://github.com/savichev/mcp-freecad/blob/main/docs/tools.md
- https://reqrefusion.github.io/FreeCAD-Documentation-html/wiki/TechDrawGui_API.html

**3D 生成权重 / 图像→CAD 研究**
- https://huggingface.co/stabilityai/TripoSR
- https://github.com/VAST-AI-Research/TripoSR
- https://huggingface.co/microsoft/TRELLIS.2-4B
- https://github.com/microsoft/TRELLIS.2
- https://microsoft.github.io/TRELLIS.2/
- https://build.nvidia.com/microsoft/trellis.2/modelcard
- https://cloudgpu.app/guides/how-much-vram-for-trellis-2-and-which-cloud-gpu-to-rent
- https://huggingface.co/microsoft/TRELLIS-image-large
- https://huggingface.co/tencent/Hunyuan3D-2.1
- https://huggingface.co/tencent/Hunyuan3D-2.1/raw/main/LICENSE
- https://huggingface.co/tencent/Hunyuan3D-Omni/blob/main/License.txt
- https://huggingface.co/facebook/sam-3d-objects
- https://huggingface.co/facebook/sam-3d-objects/blob/main/LICENSE
- https://github.com/facebookresearch/sam-3d-objects/blob/main/doc/setup.md
- https://github.com/facebookresearch/sam-3d-objects/issues/6
- https://huggingface.co/briaai/RMBG-2.0
- https://huggingface.co/facebook/dinov3-vitl16-pretrain-lvd1689m
- https://github.com/anniedoris/CAD-Coder
- https://doi.org/10.1115/1.4071305
- https://huggingface.co/CADCODER/CAD-Coder
- https://huggingface.co/gudo7208/CAD-Coder
- https://github.com/qq456cvb/Img2CAD
- https://arxiv.org/abs/2408.01437
- https://arxiv.org/abs/2609.22688 （DIP-CAD）
- https://arxiv.org/abs/2609.34494 （ConCAD）
- https://doi.org/10.1109/tii.2026.3738865 （CAD-VLP）
- https://triposr.org/blog/hunyuan3d-versions
- https://vi3w.in/guides/is-hunyuan-3d-3-1-open-source
- https://www.3dart.it/en/tripo-hunyuan3d-tutorial-08-hunyuan3d-versions-licence/
- https://pipelinemonk.com/tools-reviews/local-image-to-3d-consumer-gpu/
- https://3dlabtools.com/blog/open-source-ai-3d-model-generators

**VLM（云端价格 / 本地权重）**
- https://api-docs.deepseek.com/quick_start/pricing.md
- https://api-docs.deepseek.com/guides/vision/
- https://megaseek.dev/docs
- https://megaseek.dev/pricing
- https://aistudio.google.com/docs/pricing
- https://aistudio.google.com/docs/models/gemini-3-flash-preview
- https://aistudio.google.com/docs/models/gemini-3-pro-image
- https://www.ciopages.com/trackers/ai-api-prices/gemini-3-flash-preview
- https://developers.openai.com/api/docs/pricing
- https://developers.openai.com/api/docs/models/gpt-5.2
- https://developers.openai.com/api/docs/models/gpt-6.3-astra
- https://platform.claude.com/docs/en/about-claude/pricing
- https://platform.claude.com/docs/en/models/opus-5-6/overview
- https://platform.claude.com/docs/en/models/sonnet-5-6/overview
- https://platform.claude.com/docs/en/models/overview
- https://github.com/QwenLM/Qwen3-VL
- https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct
- https://huggingface.co/Qwen/Qwen3-VL-4B-Instruct
- https://huggingface.co/Qwen/Qwen3.5-9B
- https://huggingface.co/Qwen/Qwen3.5-4B
- https://huggingface.co/unsloth/Qwen3.5-9B-GGUF
- https://huggingface.co/google/gemma-4-E4B-it
- https://vdf.ai/blog/best-local-vision-models/
- https://aiunzipped.com/models/best/vision-language
- https://digialps.com/local-vision-models-4gb-8gb-vram/
- https://aliteq.com/how-to-run-a-local-vision-model （标题「How to Run a Local Vision Model, Qwen3.5 9B on 8GB in 1 Ollama Command」）
- https://codersera.com/blog/qwen3-vl-4b-vs-qwen3-vl-8b-benchmarks-vram-guide/
- https://www.anchorterminal.com/tools/qwen3-vl-8b-instruct

**Three.js / 动画 / 视频**
- https://github.com/mrdoob/three.js
- https://www.npmjs.com/package/three
- https://threejs.org/manual/pages/animation-system.html
- https://threejs.org/docs/pages/AnimationMixer
- https://threejs.org/docs/pages/GLTFLoader.html
- https://discoverthreejs.com/book/first-steps/animation-system/

---

## 9. 附录：本沙盒探针实测原始记录（`/workspace/.scratch/phase2-probe/`）

**环境**：Python 3.12.16；`build123d 0.15.0`、`nanocct 8.0.2.2`、`ocpsvg 0.8.0`、`ocp_gordon 0.4.0`、`ezdxf 1.4.5`、`trimesh 5.2.6`、`numpy 2.6.0`、`scipy 1.18.1`；系统侧 `matplotlib 3.11.2`、`pillow 13.0.0`、`pygltflib 1.16.5`、`ffmpeg 9.0.2`（含 librsvg、libx264、libvpx、gif）。

**§2/§3 绘图探针 `probe_drawing.py`（输出摘要，已核实）**
```
bbox Vector: (X=100, Y=60, Z=8) vol 46923.54
section faces: 1 area 480.0 edges 4
front edges visible/hidden: 6 4
top edges visible/hidden: 12 0
iso edges visible/hidden: 23 21
front bbox (-50.0, -4.0, 50.0, 4.0)
top bbox (-50.0, -30.0, 50.0, 30.0)
right bbox (-30.0, -4.0, 30.0, 4.0)
dim labels: 100 / 8
sheet bbox Vector: (X=287, Y=196.917, Z=0)
probe_drawing.svg 80042 bytes | probe_drawing.dxf 384648 bytes
dxf version AC1027 units 4 entities {'LINE': 1058, 'SPLINE': 198, 'ARC': 12, 'CIRCLE': 4, 'ELLIPSE': 11}
dxf layers {'Sheet': 1171, 'Dim': 53, 'Visible': 47, 'Hidden': 8, 'Section': 4}
time 1.51 s
```
警告：`UserWarning: Exporting non-planar shape to 2D format`（`section()` 边未投 XY 时）；`Fontconfig error: Cannot load default config file`（无害）。

**§3 DXF→PDF/PNG/SVG 探针 `probe_pdf.py`（已核实）**
```
pdf 279144 png 56073  (matplotlib 后端；100 dpi PNG / 矢量 PDF)
svg from dxf 304417
time 1.11 s
```
产物：`probe_drawing_from_dxf.pdf`、`probe_drawing_from_dxf.png`、`probe_drawing_from_dxf.svg`。

**§3 剖面探针 `probe_section.py`（已核实）**
```
section bbox before: Vector: (X=0, Y=60, Z=8)   # section(Plane.YZ) 原样在 YZ 平面
view bbox after:     Vector: (X=60, Y=8, Z=0)   # 再 drawing_view(从 +X) → XY 平面，无警告
```

**§4 装配/关节/GLB 探针 `probe_assembly.py`（已核实）**
```
base joints ['pivot_base', 'hinge_base'] arm joints ['pivot_arm', 'mount_arm']
arm at 0: Vector: (X=25, Y=15, Z=3)
arm at 45: Vector: (X=14.3934, Y=10.6066, Z=3) bbox min (0.251263, -3.53553, 1) max (28.5355, 24.7487, 5)
assembly children: ['base', 'arm'] solids: 2
export_gltf glb: True 8168 | gltf: True 6485 | export_step: True 32537
glb nodes: [('hinged assembly', None, [1, 2]), ('base', 0, []), ('arm', 1, [])]
glb meshes: ['base', 'arm'] | scenes: [(None, [0])] | animations: 0
frames(glb): [8140, 8152, 8152, 8152]   # angle 0/30/60/90
time 0.17 s
```

**§4 动画探针 `probe_anim.py` / `probe_anim2.py`（已核实）**
```
# 同一 Compound 反复 attach 后 drawing_view：md5 全同
frame_00.svg = frame_05.svg = frame_11.svg = f4d29f18...   # 未重建 Compound → 不动
# 每帧重建 Compound(children=[base, arm])：md5 各异
['68bbe3', '8c493a', '303cb5']  sizes [2429, 2352, 2215]
ffmpeg: GIF 9181 B (loop) | MP4 8635 B (h264, 480x216, 12 frames, yuv420p)
```
命令：`ffmpeg -framerate 4 -i frame_%02d.svg -vf "scale=480:-1" -loop 0 anim.gif`；`ffmpeg -framerate 4 -i frame_%02d.svg -vf "scale=480:-2,format=yuv420p" -c:v libx264 anim.mp4`（首次 480×217 奇数高度被 libx264 拒绝，改 `-2` 后成功）。

**未安装新包**：以上全部使用沙盒已有环境；未安装任何新 Python 包、未下载权重、未推送 GitHub、未改现有代码。
