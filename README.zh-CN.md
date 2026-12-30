# AI Design Studio（中文说明）

**开源、本地优先的 AI CAD 工作台：文字描述零件 → 追问尺寸 → 生成可编辑的参数化模型（build123d）→ 自检 → 3D 预览 → 改参数 → 导出 STEP / STL。**

> **当前状态：Phase 1 M0 + M1 已在本地分支 `feat/phase1-m0-m1` 落地（pytest 145 项全绿）—— PartSpec v1.0 结构+语义双校验、ApprovalGate、Build123dAdapter（B-rep 回读 STEP 测量）、硬编码 C1–C5 自检（C5-approx 仅 warning）、Linux 沙箱后端、双大脑 LLM 契约层，以及 3 个手写参考件（P01–P03，管线确定性回归，**不是** LLM 基准分）上的 0-LLM 改参重算。**
> Windows AppContainer/Job Object 仅骨架（待 CI Windows runner）；M2–M5（单 Agent 状态机、Web UI、公开 10 件 LLM 基准）待继续。`main` 仍停在 Phase 0 基线；**未推送 GitHub**。详见 `docs/PROGRESS.md`。

[English README](./README.md)

---

## 为什么做这个项目

商业 AI-CAD 产品（Zoo Design Studio / Zookeeper、Adam / CADAM、Fusion Assistant、Onshape、Siemens Designcenter Copilot）证明了大方向，但它们要么闭源订阅，要么（开源方案里）基于 OpenSCAD（**不能导出 STEP**）或 GPL 许可（Apache-2.0 项目不能复用）。

本项目把第一步收得很窄：

- **代码即 CAD**：每个模型 = 可读、可版本化的 `build123d` Python 脚本 + 参数表（`PARAMS`）。
- **真相来自几何测量，不是 LLM 的自述**：尺寸从导出的 STEP（OCCT B-rep）回读测量，与标注值比对，**容差 0.01 mm**。
- **PartSpec v1.0 双层校验**：正式 JSON Schema（Draft 2020-12）+ 语义校验层（唯一性、引用完整性、几何约束、`critical` 未确认阻断）。
- **AI 生成的代码只在沙箱中运行**：子进程 + `resource` 资源限制（CPU / 内存 / 文件大小 / 进程数）+ 墙钟超时并强杀进程组 + Python 审计钩子（禁 socket、禁越界写）+ 输出校验。
- **Phase 1 只做单 Agent** 一条闭环；多 Agent（10 角色）只作为 Phase 3+ 演进设计；图片输入与动画放 Phase 2+。
- **主仓 Apache-2.0**，许可证边界干净（不复制 GPL/AGPL 代码，不捆绑非商用模型权重）。

---

## 本仓库内容（Phase 0 交付物）

| 文件 | 内容 |
|---|---|
| [`docs/RESEARCH.md`](./docs/RESEARCH.md) | 调研报告：**必查 6 仓库（`earthtojake/text-to-cad`、`Adam-CAD/CADAM`、`pzfreo/build123d-mcp`、`jdilla1277/agentcad`、`NejcDvorsek/sw-mcp`、`pakupaku5260/cad-mcp`）单列深查对比表 + 复用/二次开发/从零做裁决**、开源全景、许可证红线、商业产品对比、网格→CAD 现实与 A/B/C 分级、成本与 MVP 边界、参考链接、未核实清单 |
| [`docs/ARCHITECTURE.md`](./docs/ARCHITECTURE.md) | 总体架构、统一 `CADEngineAdapter` 接口、Phase 1 单 Agent 状态机、多 Agent 10 角色演进（Phase 3+）、沙箱设计（Linux vs Windows）、Local Agent（Windows 连接器）安全边界、技术栈选型与理由、目录规划 |
| [`docs/ROADMAP.md`](./docs/ROADMAP.md) | Phase 1–5 路线；Phase 1 里程碑 M0–M5、**10 个固定测试零件**、验收标准 A1–A5 |
| [`docs/PROGRESS.md`](./docs/PROGRESS.md) | 进度真相：已完成 / 未完成 / 已知问题 / 下一步（**每次开工先读**） |
| [`docs/EVIDENCE.md`](./docs/EVIDENCE.md) | 沙盒实测原始记录（环境、build123d STEP/STL 实测、沙箱极限测试、FreeCAD 探测）、仓库元数据快照、许可证原文摘录 |
| [`docs/schema/part_spec.v1.schema.json`](./docs/schema/part_spec.v1.schema.json) | **`PartSpec v1.0` 正式 JSON Schema**（Draft 2020-12；全层级 `additionalProperties: false`；每参数 `unit: mm | deg`；独立 `constraints` 段；全结构化 `features`/`positions`；`source`/`confirmed`/`criticality` 门禁） |
| [`docs/schema/examples/mounting_plate.v1.json`](./docs/schema/examples/mounting_plate.v1.json) · [`docs/schema/validate.py`](./docs/schema/validate.py) | 可通过 Schema 校验的正例；结构层 + 语义层校验脚本（含正/负例自测） |
| `LICENSE` | Apache License 2.0 |
| `.env.example` | 配置模板（LLM 供应商、服务端口、沙箱阈值） |

---

## 已核实的关键事实（2026-12-30）

- **Phase 1 首选 CAD 引擎：`build123d 0.15.0` + `nanocct 8.0.2.2`（OCCT 8 的 Python 绑定，Apache-2.0；OCCT 本身 LGPL-2.1 + Open CASCADE exception）。**
  本沙盒实测（Python 3.12.16、4 核、4 GB 内存）：建 60×40×12 板（Ø16 中心孔、R4 圆角、20×10×6 凸台带 Ø6 孔）→ **1 个实体，体积 27,252.8 mm³** → `export_step` 0.08 s（**62,572 字节**，`ISO-10303-21;` 合法）→ `export_stl` 0.01 s（**40,184 字节**，trimesh：802 面、水密、体积 27,255.35）→ STEP 回读体积 27,252.80；全流程 3.81 s（详见 `docs/EVIDENCE.md` §3）。
- **沙箱实测**：`RLIMIT_AS` → `MemoryError`；`RLIMIT_CPU` → 2.0 s 被 SIGXCPU 杀；墙钟超时强杀；`RLIMIT_FSIZE` → `Errno 27`；**仅 rlimit 不拦网络**（实测可连 1.1.1.1:80）→ Python `sys.addaudithook` 可拦 socket 与越界写，且 build123d 在其下正常导出（5.0 s）。本沙盒无 `unshare` / Docker / bwrap / libseccomp（见 EVIDENCE §4）。
- **FreeCAD 无头打开 STEP 校验在本沙盒受阻**（AppImage 767 MB > 512 MiB 单文件硬上限；micromamba 安装 conda-forge `freecad 26.3` 事务阶段崩溃；无 apt/root）→ 在 `PROGRESS.md` 与 `ROADMAP.md` §3.4 标为**待真实主机/CI 实测**。
- **许可证红线**：OpenSCAD（GPL-2.0）、Blender（GPL）、LibreDWG（GPL-3.0）、CADAM（GPL-3.0）、blender-mcp（GPL-3.0）不可链接进 Apache-2.0 主仓；DWG 需 ODA 会员（首年 $3,000 起）或 GPL 的 LibreDWG → 本项目**只做 DXF**；Hunyuan3D（地域不含欧盟/英国/韩国）、SAM 3D（自定义 SAM License）、CAD-Recode（权重 CC-BY-NC-4.0）、Text2CAD（CC BY-NC-SA 4.0）→ **不捆绑任何 3D 生成权重**；如 Phase 2 要玩，仅考虑 MIT/Apache-2.0 权重（TripoSR、TRELLIS、InstantMesh，且作为可选插件）。

---

## Phase 1 MVP（计划中，尚未实现）

一条闭环、一个 Agent：

```
文字描述 → 追问尺寸（≤3 问）→ PartSpec JSON
→ build123d 脚本（LLM）→ 沙箱执行 → 几何自检（0.01 mm）
→ 3D 预览（three.js）→ 改参数（确定性重算，不调 LLM）→ 导出 STEP / STL
```

验收标准（定版，写入 `docs/ROADMAP.md` §3 与 `docs/PROGRESS.md`）：

1. **公开 10 个固定测试零件：一次通过 ≥8/10、修复后（≤3 次修复）≥9/10**；**held-out 10 件同口径**；报告同时给出**原始计数**（如 `8/10`），固定模型/温度/提示词版本、**每件只跑一轮**不挑最好；
2. **标注尺寸与模型实测误差 ≤ 0.01 mm**；
3. **STEP 能被 FreeCAD 对账三项全过**（包围盒差异 ≤0.01 mm、体积 ≤0.1%、实体数严格相等；待真实环境实测——本沙盒受阻）；
4. **新用户按 README 能独立安装运行**；
5. **改参测试单独计分**：改 PartSpec 后 0 次 LLM 确定性重算且自检仍过；
6. **报告真实通过率，不得写死结果**。

---

## 工作约定

- **每次开工先读 [`docs/PROGRESS.md`](./docs/PROGRESS.md)**，收工前更新（已完成 / 未完成 / 已知问题 / 下一步）。
- Phase 0 第二轮评审已收口（`PartSpec v1.0` Schema + 语义校验 + 定版合格线/防刷分/held-out 轮换 + Spike 补强已落盘）；向用户报备后启动 Phase 1 M0/M1。
- 自主任务**不推送 GitHub**，仓库保持在本地；安装软件、产生费用、删除文件、发布 GitHub 四类红线均需用户明确批准。
- 守住许可证边界：不复制 GPL/AGPL 代码、不捆绑非商用权重、不做 DWG。

---

## 许可证

[Apache-2.0](./LICENSE) © 2026 AI Design Studio contributors。

第三方声明：实现阶段将通过 `nanocct` / `OCP` 独立 wheel 动态链接 Open CASCADE Technology（LGPL-2.1 + Open CASCADE exception），并在 `THIRD_PARTY_NOTICES.md` 中按要求注明。
