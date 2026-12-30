# AI Design Studio — 第一阶段调研报告（RESEARCH）

> **状态**：第一阶段（Phase 0：调研 / 架构 / 路线）交付文档，2026-12-30 完成。
> **范围**：只做调研、架构与路线，不含 MVP 业务代码；本阶段不推送 GitHub。
> **证据口径**：本报告所有仓库数据（stars / forks / 许可证 / 最后推送时间 / 是否归档）来自 **2026-12-30 对 GitHub REST API 与 raw README / LICENSE 文件的直接抓取**；商业产品价格来自 **2026-12-30 当天打开的官网页面**；模型权重许可证来自 **Hugging Face API**；Python 包版本与依赖来自 **PyPI JSON API**；沙盒实测记录见 [`docs/EVIDENCE.md`](./EVIDENCE.md)。
> 凡未亲自抓到、无法核实的内容，正文一律标 **「未核实」**。英文仓库名 / 术语保留原样。

---

## 0. 摘要（TL;DR）

1. **技术路线已被验证可行**：在本沙盒（Python 3.12.16、4 核、4 GB 内存）实测安装 `build123d 0.15.0`（新 OCCT 8 绑定 `nanocct 8.0.2.2`，wheel 55.3 MB，无 VTK 依赖），3.8 秒内完成「参数化建模 → 导出 STEP（62,572 字节，ISO-10303-21 头合法）→ 导出 STL（水密，802 面）→ 回读 STEP 体积一致」，详见 `docs/EVIDENCE.md` §3。
2. **Phase 1 首选 CAD 引擎 = `build123d` + `nanocct`（OCCT 8）**：Apache-2.0、Python 3.12 可用、单 wheel 55 MB、无需 VTK；`CadQuery 2.8.0` 依赖旧版 `cadquery-ocp 7.9.x + vtk 9.6.2`（更重，本沙盒未装、未实测）；`OpenSCAD` 为 GPL-2.0 且**不能导出 STEP**，不适合本产品目标；`FreeCAD` 只做外部 STEP 校验器（本沙盒无头校验受阻，见 §9）。
3. **必查 6 仓库裁决**（完整对比见 §2）：
   - `earthtojake/text-to-cad`（29,603★，MIT）→ **二次开发 / 深度借鉴**（同技术栈：build123d + OCCT，技能包与校验清单可复用；但其锁定 `build123d<0.14`，外围过重，不做 Phase 1 强依赖）。
   - `Adam-CAD/CADAM`（5,572★，**GPL-3.0**）→ **从零做（只借鉴产品思路，不复用代码）**：GPL-3.0 与 Apache-2.0 不兼容；且基于 OpenSCAD（无 STEP 导出）。
   - `pzfreo/build123d-mcp`（224★，Apache-2.0）→ **二次开发 / 借鉴**（Apache-2.0 兼容；工具层与 Python 级沙箱设计可借鉴/局部复用；但其沙箱自称「防误用不防蓄意」，不够）。
   - `jdilla1277/agentcad`（275★，Apache-2.0）→ **复用 / 二次开发**（最接近本产品「面向 Agent 的 CAD 工作流」；Inspect→Specify→Build→Validate→Deliver 与 `spec.json` 契约可直接采用；版本锁定旧 build123d，需评估后决定直接依赖还是照其契约自研薄层）。
   - `NejcDvorsek/sw-mcp`（2★，MIT，fork 自 106★ 的 `hjbaard/SolidWorks-MCP`）→ **Phase 1 从零做（不复用）；Phase 4 Local Agent 可复用**（Windows + SolidWorks COM，MIT；注意其 `run_script` 默认开启，我们绝不可照搬）。
   - `pakupaku5260/cad-mcp`（即 `cadmcp`，10★，MIT）→ **Phase 1 从零做（不复用）；Phase 4 可借鉴**（SolidWorks 2025、170 工具、Fake backend、STA 线程执行器、回环 HTTP token 认证，架构参考价值高）。
4. **许可证红线**：
   - `OpenSCAD` GPL-2.0、`Blender` GPL（仓库含 GPL-license 与 GPL3 文本，GitHub API 记 NOASSERTION）、`LibreDWG` GPL-3.0、`CADAM` GPL-3.0、`blender-mcp` GPL-3.0 → **不得复制进 Apache-2.0 主仓、不得以库形式链接**；只能作为独立进程/可选外挂或完全不碰。
   - `OCCT` 为 **LGPL-2.1 + Open CASCADE exception**：可被 Apache-2.0 项目动态链接使用（通过 `nanocct` / `OCP` 独立 wheel），需保留声明；若修改 OCCT 源码则须按 LGPL 公开修改。
   - `OpenUSD` 不是纯 Apache-2.0，而是 **Tomorrow Open Source Technology License 1.0**（第 6 条商标条款与 Apache-2.0 不同）。
   - **DWG**：开放实现 `LibreDWG` 为 GPL-3.0；商业方案 ODA 会员首年 $3,000（Commercial，限 100 份分发、无 SaaS）/ $7,500（Sustaining）/ $37,500（Founding），按年订阅、停订即失去分发权 → **Phase 1 不做 DWG，只做 DXF（`ezdxf`，MIT）**。
   - **3D 生成模型权重**：`TripoSR` MIT、`TRELLIS` MIT、`InstantMesh` Apache-2.0 可用；`Hunyuan3D-2 / 2.1` 为腾讯社区许可（**不含欧盟/英国/韩国**，月活 >100 万需另行申请），`SAM 3D Objects` 为 Meta 自定义 SAM License（HF 需人工审批），`CAD-Recode` 权重 **CC-BY-NC-4.0（禁止商用）**，`Text2CAD` **CC BY-NC-SA 4.0** → **Phase 1 不引入任何 3D 生成权重**。
5. **MVP 严格收敛**：Phase 1 只做**单 Agent** 一条闭环——`文字描述 → 追问尺寸 → build123d 建模 → 自检 → 3D 预览 → 改参数 → 导出 STEP/STL`；**图片输入与动画放 Phase 2+**；多 Agent（10 角色）只写入 `ARCHITECTURE.md` 作为 Phase 3+ 演进设计。
6. **验收可量化（定版）**：公开 10 个固定测试零件：一次通过 ≥8/10、修复后（≤3 次）≥9/10；未公开 held-out 10 件同口径（私有隔离、公布一轮后轮换）；报告同时给出原始计数（如 `8/10`）、每件只跑一轮、固定模型/温度/提示词版本；标注尺寸与模型实测误差 ≤ 0.01 mm；STEP 能被 FreeCAD 对账（包围盒 ≤0.01 mm、体积 ≤0.1%、实体数严格相等）；改参测试单独计分（0 次 LLM 确定性重算）；新用户按 README 可独立安装运行；**报告真实通过率，禁止写死结果**（见 `docs/ROADMAP.md` §3）。
7. **沙箱实测结论**（详见 `ARCHITECTURE.md` §5 与 `EVIDENCE.md` §4）：本沙盒 `subprocess + resource.setrlimit`（内存 / CPU / 文件大小 / 墙钟超时 / 进程组强杀）与 Python `sys.addaudithook`（拦 socket、限制越界写入）**实测有效**；但 `unshare` / `bwrap` / `Docker` / `libseccomp` **在本沙盒均不可用**，且 rlimit 本身不拦网络（实测无 audit hook 时可连外网）→ 真实网络隔离需要宿主支持 namespace/容器或有 seccomp 的环境，Windows 需另一套（Job Objects + AppContainer / Windows Sandbox）。
8. **本沙盒 FreeCAD 无头校验受阻**：FreeCAD 26.3 Linux AppImage 767 MB 超过本环境单文件硬上限 512 MiB（`ulimit -f` 不可提升）；`micromamba` 安装 conda-forge `freecad 26.3`（315 个包）事务阶段崩溃（`Resource temporarily unavailable` / segfault）；无 apt 源、无 root。→ **标记为「需在真实主机或 CI 上实测」**，并已准备校验脚本方案写入 `ROADMAP.md`。
9. **推荐主仓许可证 = Apache-2.0**：带明确专利授权，与核心依赖 `build123d` / `nanocct` / `OCP` / `trimesh` / `ezdxf` / `three.js`（Apache-2.0 / MIT）兼容，便于商业采用；与 GPL-3.0 代码保持隔离。

---

## 1. 调研方法与证据口径

| 项 | 做法 | 时间（Asia/Shanghai） |
|---|---|---|
| GitHub 仓库元数据 | `GET https://api.github.com/repos/{owner}/{repo}`，字段：`stargazers_count`、`forks_count`、`license.spdx_id`、`created_at`、`pushed_at`、`archived`、`default_branch` | 2026-12-30 |
| README / LICENSE | 从 `https://raw.githubusercontent.com/{repo}/{branch}/...` 直接下载原文后阅读 | 2026-12-30 |
| 仓库发现 | GitHub Search API + 公开网页搜索（用于 `build123d-mcp`、`agentcad`、`sw-mcp`、`cadmcp` 等命名检索） | 2026-12-30 |
| 商业产品 | 浏览器/HTTP 直接打开官网定价页（Zoo、Adam 用真实浏览器渲染 JS 后的快照） | 2026-12-30 |
| 模型权重 | `https://huggingface.co/api/models/{repo}` 的 `license:*` 标签与 gated 状态 | 2026-12-30 |
| Python 包 | `https://pypi.org/pypi/{pkg}/json`（版本、requires_python、requires_dist、wheel 大小） | 2026-12-30 |
| 沙盒实测 | 在 `/workspace/.scratch/ais-research/` 建独立 venv 实测，不污染主仓 | 2026-12-30 |

**标注约定**：`已核实` = 上述来源直接抓取/实测；`未核实` = 仅来自二手摘要或推论，未直接验证。

---

## 2. 必查 6 仓库深度对比（单列）

### 2.1 总对比表（数据抓取于 2026-12-30）

| 仓库 | ★ / fork | 许可证 | 创建 / 最后推送 | 技术栈 | 核心能力 | 可编辑参数化 CAD / STEP？ | 维护状态 | 裁决 |
|---|---:|---|---|---|---|---|---|---|
| [`earthtojake/text-to-cad`](https://github.com/earthtojake/text-to-cad) | 29,603 / 2,837 | **MIT** | 2026-04-22 / 2026-12-29 | Python 3.11+，`cad` CLI（PyPI 0.11.31，2026-12-29），`build123d 0.13` + `cadquery-ocp-novtk 8.0`，插件/技能包给 ~24 个 Agent 客户端 | 把零件/装配写成 Python 脚本；导出 STEP / STL / 3MF / GLB + DXF 轮廓；制造性检查；CalculiX FEA；PDF 工程图；Blender 渲染；KiCad PCB；切片/发单 | **是**（STEP + 参数化脚本） | 活跃（几乎每日推送） | **二次开发 / 借鉴**（同栈；不直接强依赖） |
| [`Adam-CAD/CADAM`](https://github.com/Adam-CAD/CADAM) | 5,572 / 685 | **GPL-3.0** | 2025-09-01 / 2026-12-22 | React 19 + TypeScript + TanStack Start + Vite；Three.js + React Three Fiber；**OpenSCAD WASM**；Supabase（PG/Auth/Storage）；Anthropic Claude API / OpenRouter（Vercel AI SDK） | 文本或参考图 → 参数化 OpenSCAD；自动抽取参数成滑杆（改参数走确定性正则替换，不再调 LLM）；导出 STL / SCAD / DXF（发布说明另称 OBJ / GLB / FBX）；浏览器内运行 | 部分：OpenSCAD 参数化（CSG），**无 STEP** | 活跃；v0.3.0 于 2026-06-17 重写（HN Launch 2026-06-17） | **从零做（只借鉴思路）**：GPL-3.0 不可复用进 Apache-2.0；OpenSCAD 无 STEP |
| [`pzfreo/build123d-mcp`](https://github.com/pzfreo/build123d-mcp) | 224 / 33 | **Apache-2.0** | 2026-04-30 / 2026-12-28 | Python 3.11–3.14；`build123d 0.10–0.13`；MCP server（stdio/HTTP）；PyPI `build123d-mcp 0.3.96`（2026-12-28） | 持久会话 `execute`；`render_view`（PNG/SVG/DXF）；`measure`；孔/凸台/沉孔识别；打印性检查；STEP/STL 导入比对；`export_file`；快照；工程图预览；内置 Python 级沙箱（导入白名单 + 受限 builtins + AST 禁 dunder + 120 s 超时） | **是**（STEP/STL/DXF/SVG） | 活跃（几乎每日） | **二次开发 / 借鉴**（Apache-2.0 兼容；工具层与测量/渲染设计可借鉴，其沙箱不够需 OS 级加固） |
| [`jdilla1277/agentcad`](https://github.com/jdilla1277/agentcad) | 275 / 30 | **Apache-2.0** | 2026-06-02 / 2026-12-27 | Python 3.10–3.12；`build123d 0.10–0.11`（CadQuery 可选）；CLI + MCP；PyPI `agentcad 0.8.5`（2026-12-06） | CLI/MCP：运行 build123d 脚本 → 版本化 STEP、度量、四视图 PNG、STL/GLB/OBJ；`spec.json` + `check-spec`；`diff` 版本比对；本地 127.0.0.1 查看器（viewer.html）；「Inspect → Specify → Build → Validate → Deliver」工作流；AGENTS.md / skill 注入 | **是**（版本化 STEP + 参数化脚本） | 活跃 | **复用 / 二次开发**（工作流契约最贴近；版本锁定旧 build123d，需评估直接依赖 vs 自研薄层） |
| [`NejcDvorsek/sw-mcp`](https://github.com/NejcDvorsek/sw-mcp) | 2 / 1（上游 [`hjbaard/SolidWorks-MCP`](https://github.com/hjbaard/SolidWorks-MCP) 106★ / 21） | **MIT** | 2026-10-29 / 2026-10-30（上游 2026-06-25 / 2026-12-28） | Python 3.11+；`pywin32`；SolidWorks COM；PyPI `sw-mcp 0.2.0`（2026-10-30） | 在**本机已打开的 SolidWorks**里建模：草图/拉伸/旋转/扫描/放样/孔/螺纹/圆角/抽壳/阵列；每步回测体积质量尺寸；钣金展开 DXF；焊接件；装配；工程图 PDF/DXF/DWG；STEP/STL/3MF 导出；`run_script` 可执行任意 Python（**默认开启**，`--no-scripts` 关闭） | **是**（SolidWorks 原生 + STEP） | 早期（0.x，仅一台机器测试过 SW 2026） | **Phase 1 从零做；Phase 4 Local Agent 可复用**（MIT；脚本默认开启是红线，我们必须默认关） |
| [`pakupaku5260/cad-mcp`](https://github.com/pakupaku5260/cad-mcp)（即 **cadmcp**） | 10 / 0 | **MIT** | 2026-11-11 / 2026-11-24 | Python 3.11+；`pywin32`；SolidWorks 2025 COM；MCP（stdio / Streamable HTTP）；PyPI `pycadmcp 0.4.0`（2026-11-19） | 170 个工具 / 15 个工具组：草图/特征/装配/工程图/钣金/选择/事务/导出/校验/诊断；专用 STA 线程执行器；**Fake backend** 离线测试；统一 `OpResult` 信封；HTTP 默认 token 认证；内嵌 3 个 skill；`cadmcp doctor` | **是**（SolidWorks 2025 + STEP/STL） | 早期（2026-11 后未推送） | **Phase 1 从零做；Phase 4 可借鉴**（Fake backend / STA / OpResult / 回环 token 认证设计很好） |

> 备注：`cadmcp` 同名项目另见 [`Innovation-at-Lville/cad-token-optimizer`](https://github.com/Innovation-at-Lville/cad-token-optimizer) 下的 `cadmcp/` 子目录（0★，MIT，9 个工具，CadQuery/Fusion 后端，「token-lean」）。它规模极小（2026-12-10 创建），不是本文主对比对象；若用户所指为它，结论不变：Phase 1 从零做。

### 2.2 earthtojake/text-to-cad — 裁决：二次开发 / 深度借鉴

- **已核实事实**（README 2026-12-30 抓取）：
  - 定位：不是独立 CAD 软件，而是给 coding agent（Claude Code、Codex、Cursor、Gemini CLI 等 ~24 个客户端）安装的 **plugin + skill + `cad` CLI/库**。
  - 模型用 [build123d](https://github.com/build123d/build123d) + [OpenCASCADE](https://github.com/Open-Cascade-SAS/OCCT) 写成 Python 脚本；导出 **STEP、STL、3MF、GLB**，以及用于激光/水刀切割的 **DXF 轮廓与展开图**。
  - 另有：隐式模型（SDF + 滑杆）、PCB（KiCad 原理图/板、ERC/DRC）、制造性检查（机加工/折弯/注塑/3D 打印规则）、应力检查（CalculiX）、PDF 工程图（三视图、隐藏线、孔标注、标题栏）、Blender 渲染（静帧/转台/视频）、SendCutSend 检查、OrcaSlicer 切片 → Bambu、机器人 URDF/SRDF/MJCF。
  - PyPI 包 `cad 0.11.31`（2026-12-29）：`requires_python >=3.11`；`build123d` extra 锁定 `build123d<0.14,>=0.13.0` + `cadquery-ocp-novtk<8.1,>=8.0`。
- **为什么是「二次开发 / 借鉴」而不是直接依赖**：
  - ✅ 同为 MIT，同技术栈（build123d + OCCT），其「skill 化工作流 + 制造/图纸/渲染扩展」正是我们 Phase 2–3 想做的，后续可把它的 skill 文档结构、校验清单、DXF 平铺等能力吸纳进来（保留 MIT 版权声明）。
  - ⚠️ 它的包锁 `build123d<0.14`（用 `cadquery-ocp-novtk`），而我们本沙盒实测的是 `build123d 0.15.0 + nanocct 8.0.2.2`；直接依赖会被它的版本 pin 和大量外围依赖（KiCad、CalculiX、Blender、SendCutSend……）拖重。
  - 结论：**借鉴其技能组织方式与校验清单，必要时 fork 局部能力；Phase 1 自研轻量执行层，通过 CAD Engine Adapter 保留将来接入 `cad` CLI 的位置。**

### 2.3 Adam-CAD/CADAM — 裁决：从零做（只借鉴思路）

- **已核实事实**：
  - 定位：「开源的 Text-to-CAD Web App」（README），License **GPL-3.0**（README 明言「This distribution is licensed under the GNU General Public License v3.0」，并说明包含 GPLv2+ 的 OpenSCAD WASM 二进制并以 GPLv3 分发）。
  - 栈：React 19 + TypeScript + TanStack Start + Vite；Three.js + React Three Fiber；**OpenSCAD WebAssembly**（浏览器内编译）；Vite Worker；Supabase（PostgreSQL / Auth / Storage）；AI 为 Anthropic Claude API（README），HN 发布帖（2026-06-17）补充为 Vercel AI SDK 模型无关（Anthropic / Google / OpenAI via OpenRouter）。导出 STL / SCAD / DXF（HN 帖另称 OBJ / GLB / FBX）。
  - 关键产品思路（HN 帖，已核实为作者自述）：
    1. 单一 agentic endpoint，两种模式切换 system prompt 与工具：**参数化模式**（写/改 OpenSCAD，`build_parametric_model` 工具）与**网格模式**（生成带贴图网格）；
    2. 简单参数滑杆改动**绕过 LLM**，用确定性正则更新 SCAD 源码再重编译（零 token 成本）；
    3. 自动抽取参数 → 交互滑杆；
    4. 早期版本基于 `openscad-web-gui` 与 `openscad-wasm`。
  - 版本：v0.3.0（2026-06-17，重写为 TanStack + AI SDK）；提交活跃（pushed 2026-12-22）。
- **裁决：从零做**：
  - ❌ 许可证 GPL-3.0 与我们的 Apache-2.0 不兼容：不能复制任何代码进主仓。
  - ❌ 引擎为 OpenSCAD（CSG 实体），**不支持 STEP 导出**（HN 讨论中亦被指出），与「导出可编辑工程 STEP」的核心承诺冲突。
  - ✅ 可借鉴（不受许可证限制的思想层面）：参数滑杆确定性更新、参数自动抽取、单 agent 双模式、浏览器内预览体验。我们在 `ARCHITECTURE.md` 中采用了「参数改动不调用 LLM」的设计。

### 2.4 pzfreo/build123d-mcp — 裁决：二次开发 / 借鉴

- **已核实事实**：
  - 定位：MCP server，不提供独立聊天/UI；给 Claude Code / Cursor / VS Code / Codex CLI 等做「CAD 工具箱」。
  - 能力（README 2026-12-30）：持久会话 `execute` 运行 build123d 代码；渲染 PNG/SVG/DXF 预览；测量体积/面积/包围盒/拓扑/质心；识别孔、凸台、沉孔与孔阵列；打印性与配合/对齐检查；导出有效性检查；STEP/STL 导入比对；导出 STEP/STL/DXF/SVG；会话快照；2D 工程图预览；工作流 skills（modeling / edit / repair）。
  - **Python 级沙箱**（`llms.md`，已核实）：三层——① 导入白名单（仅 build123d、bd_warehouse、math、numpy、受限 stdlib、精选 OCP 子模块；禁 `os` `pathlib` `shutil` `socket` `urllib` `requests` `subprocess`）；② 受限 builtins（移除 `open` `eval` `exec` `compile` `breakpoint` `input` `getattr` `vars`；AST 禁 dunder 属性）；③ 墙钟超时（默认 120 s）。文档**自己声明**：「The sandbox stops accidental use, not deliberate use」。
  - 自报基准（README，属作者自述，**未独立复核**）：2026-06 CADGenBench 上同一模型分数 0.360 → 0.457，CAD 有效率 88% → 100%。
  - PyPI `build123d-mcp 0.3.96`（2026-12-28）：`build123d 0.10–0.13`、`mcp>=2`、`augura`、`bd-warehouse`、`resvg-py` 等。
- **裁决：二次开发 / 借鉴（Apache-2.0 兼容）**：
  - ✅ 其「持久会话 + execute/render/measure/export」工具切分、测量与孔识别思路、工作流 skills 可直接借鉴；Apache-2.0 允许我们局部复用代码（保留声明）。
  - ⚠️ 它只是 MCP 工具层，没有「追问尺寸 → PartSpec → 参数滑杆 → 导出」的产品闭环；沙箱只是 Python 层，**不构成安全边界**；且锁 `build123d<0.14`。
  - 结论：**借鉴其工具设计与 skills；沙箱必须升级为 OS 级（见 `ARCHITECTURE.md` §5）；不把它作为 Phase 1 运行时依赖。**

### 2.5 jdilla1277/agentcad — 裁决：复用 / 二次开发

- **已核实事实**：
  - 定位：**面向 AI agent 的 CAD CLI + MCP server**（Apache-2.0）。默认写 build123d Python 脚本；CadQuery 为可选兼容模式。每个命令 stdout 输出结构化 JSON。
  - 能力：`init`（项目 + 安装 AGENTS.md / skill）、`run`（版本化 STEP + 度量 + 四视图 PNG + 浏览器查看器）、`measure`、`inspect`、`render`、`export`（STL/GLB/OBJ）、`diff`（版本对比，含源坐标系体积）、`view`（A/B 对比）、`spec.json` + `check-spec`（要求契约校验）、`import`（STEP 基线）、`viewer.html`（Three.js 本地查看器，绑定 127.0.0.1）、配方（PCB 外壳等）、空间评审评论。
  - 强制工作流：**Inspect → Specify → Build → Validate → Deliver**。
  - 版本：PyPI `agentcad 0.8.5`（2026-12-06）；依赖 `build123d>=0.10,<0.11`、`cadquery-ocp>=7.8,<7.9`；Python 3.10–3.12（README：OCP 绑定尚不支持 3.13+）。
- **裁决：复用 / 二次开发**：
  - ✅ Apache-2.0；其工作流契约（Specify / Validate / Deliver、`spec.json`、`check-spec`、版本化 STEP、本地 Three.js 查看器）几乎就是我们 Phase 1 想要的骨架。
  - ⚠️ 版本 pin 旧（build123d 0.10–0.11），与本沙盒已验证的 0.15 + nanocct 不在同一代；其 「cloud」 extras 与评论/服务端功能对 Phase 1 是多余的。
  - 结论：**Phase 1 优先照其工作流契约自研薄执行层（保证 build123d 0.15 + OS 级沙箱）；若后续验证其依赖可在 Python 3.12 下满足，可切换为直接复用 `agentcad` CLI 作为可插拔后端。**

### 2.6 NejcDvorsek/sw-mcp — 裁决：Phase 1 从零做；Phase 4 Local Agent 可复用

- **已核实事实**：
  - MIT；`sw-mcp` 是 `hjbaard/SolidWorks-MCP`（MIT，106★）的 fork，并包含 Jig 插件的 SolidWorks 连接器；PyPI `sw-mcp 0.2.0`（2026-10-30）。
  - 运行要求：**Windows + 已安装并正在运行的 SolidWorks**（测试于 SOLIDWORKS 2026；2020+ 理论上可用但未测）；通过 COM（`pywin32`）驱动；**仅与本机 SolidWorks 通信，不做网络调用**。
  - 能力：零件（草图/拉伸/旋转/扫描/放样、孔/螺纹/槽/型腔、圆角/倒角/抽壳/筋/阵列/镜像，草图全约束保持可编辑）；每步回测体积/质量/尺寸；`read_model` 一次读取孔/半径/薄壁/拔模等设计审查信息；钣金展开 DXF；焊接件与切割清单；装配与干涉/运动检查；ISO 工程图（PDF/DXF/DWG）；STEP/STL/3MF 导出与可打印性检查。
  - ⚠️ 安全注意（README）：`run_script` 默认开启，可执行任意 Python；`--no-scripts` 可关闭。多体零件只有第一个体对 face/edge 工具可见。
- **裁决**：**Phase 1 不需要它（从零做）；Phase 4 Local Agent（Windows 本地连接器）可以复用其 MIT 代码**（SolidWorks COM 绑定、回测、钣金/工程图能力），但必须：把脚本执行默认关闭、走用户授权与审计、在 Job Object 沙箱内运行。

### 2.7 pakupaku5260/cad-mcp（cadmcp）— 裁决：Phase 1 从零做；Phase 4 可借鉴

- **已核实事实**：
  - MIT；`pip install pycadmcp`，CLI 入口 `cadmcp`；SolidWorks 后端要求 **Windows + SolidWorks 2025 运行中 + Python 3.11+ + pywin32**；另有无需 SolidWorks 的 **Fake backend**（任意系统，仅连通性/离线测试，不建模）。
  - 规模：**170 个工具 / 15 个工具组**（core 52、features_adv 27、assembly 26、drawing 21、sketch_adv 12、sheetmetal 8、selection 6、transaction 4、task 3、design 3、export 2、view 2、rules 1、verification 2、diagnostics 1）。
  - 架构三点（README）：SolidWorks COM 只能跑在专用 **STA 线程**，业务代码不直接建 COM 连接；**Fake backend** 实现同一协议使全套测试可离线跑；每个工具返回类型化 **OpResult** 信封（`ok` / `error.code` / `delta` / `state_version`）。
  - 传输：stdio 与 Streamable HTTP（`127.0.0.1:8756/mcp`）；HTTP **默认 token 认证**（`%APPDATA%\cadmcp\token` 或 `~/.config/cadmcp/token`，`Authorization: Bearer`）；非回环绑定强制 token。
  - 已知限制：模仁/型腔、Toolbox、装配内原位编辑（EditPart2）等不支持。
  - 状态：2026-11-11 创建，最后推送 2026-11-24；v0.4.0（2026-11-19）。早期项目、社区极小。
- **裁决**：**Phase 1 从零做（不需要 SolidWorks）；Phase 4 设计 Local Agent 时借鉴**其 Fake backend 可测试性、STA 执行器、OpResult 信封、回环 token 认证；Phase 4 也可直接复用其 MIT 代码或参考 sw-mcp。

---

## 3. GitHub 开源全景调研（AI CAD / 内核 / 3D 生成 / 渲染交换）

### 3.1 AI CAD / Text-to-CAD / CAD Agent

| 仓库 | ★ | 许可证 | 最后推送 | 已核实要点 |
|---|---:|---|---|---|
| [`KittyCAD/modeling-app`](https://github.com/KittyCAD/modeling-app)（Zoo Design Studio） | 1,396 | MIT（应用；**几何引擎闭源**，Zoo FAQ 自述） | 2026-12-30 | 混合 CAD：点选操作与 KCL 代码等价；一切产物都是文本代码（可 git 版本化）；React + Tailwind + XState + CodeMirror + Rust/WASM LSP；**3D 视图是云端引擎的 `<video>` 流**，WebSocket 下发建模命令。 |
| [`KittyCAD/text-to-cad-ui`](https://github.com/KittyCAD/text-to-cad-ui) | 295 | MIT | 2026-01-16 | Zoo Text-to-CAD API 的 SvelteKit 示例 UI；**已归档（archived=true）** → 不再维护，仅作 API 用法参考。 |
| [`earthtojake/text-to-cad`](https://github.com/earthtojake/text-to-cad) | 29,603 | MIT | 2026-12-29 | 见 §2.2。 |
| [`Adam-CAD/CADAM`](https://github.com/Adam-CAD/CADAM) | 5,572 | GPL-3.0 | 2026-12-22 | 见 §2.3。 |
| [`pzfreo/build123d-mcp`](https://github.com/pzfreo/build123d-mcp) | 224 | Apache-2.0 | 2026-12-28 | 见 §2.4。 |
| [`jdilla1277/agentcad`](https://github.com/jdilla1277/agentcad) | 275 | Apache-2.0 | 2026-12-27 | 见 §2.5。 |
| [`NejcDvorsek/sw-mcp`](https://github.com/NejcDvorsek/sw-mcp) / [`hjbaard/SolidWorks-MCP`](https://github.com/hjbaard/SolidWorks-MCP) | 2 / 106 | MIT / MIT | 2026-10-30 / 2026-12-28 | 见 §2.6。 |
| [`pakupaku5260/cad-mcp`](https://github.com/pakupaku5260/cad-mcp)（cadmcp） | 10 | MIT | 2026-11-24 | 见 §2.7。 |
| [`ahujasid/mcp-for-blender`](https://github.com/ahujasid/mcp-for-blender)（原 `blender-mcp`，301 重定向） | 42,554 | **GPL-3.0** | 2026-12-29 | Blender 的 MCP 连接器（最热 CAD/3D 类 MCP 之一）；GPL-3.0 → 只能作为外部工具/独立进程，不可链接进主仓。 |
| [`neka-nat/freecad-mcp`](https://github.com/neka-nat/freecad-mcp) | 3,942 | MIT | 2026-12-24 | FreeCAD 插件（RPC server）+ MCP server；建模、运行 Python 脚本、文档检查、FEM 分析；有「restricted mode」可选受限 CAD 操作；支持 headless 脚本与超时；localhost。 |
| [`bonninr/freecad_mcp`](https://github.com/bonninr/freecad_mcp) | 231 | MIT | 2025-03-20 | 更简单的 FreeCAD socket 桥（`get_scene_info` / `run_script`）；2025-03 后未更新。 |
| [`SadilKhan/Text2CAD`](https://github.com/SadilKhan/Text2CAD) | 512 | **CC BY-NC-SA 4.0**（LICENSE 为自定义社区协议 + CC 徽章） | 2025-05-15 | NeurIPS 2024 Spotlight；基于 DeepCAD 序列的自回归模型（文本 → 参数序列 → CAD）；**非商用**。 |
| [`anniedoris/CAD-Coder`](https://github.com/anniedoris/CAD-Coder) | 225 | Apache-2.0 | 2025-07-17 | 图像 → CadQuery Python 的 VLM（LLaVA 微调）；GenCAD-Code 数据集 163k 图文-代码对；arXiv:2505.14646（IDETC/CIE 2025）；学术代码，未见活跃开发。 |
| [`gudo7208/CAD-Coder`](https://github.com/gudo7208/CAD-Coder) | 15 | GitHub API 未识别（README 写 Apache-2.0；HF 模型 `gudo7208/CAD-Coder` 为 apache-2.0） | 2026-01-09 | NeurIPS 2025 Poster；Qwen2.5-7B + SFT + GRPO（几何奖励 Chamfer + 格式奖励）；arXiv:2505.19713；论文自报 mean CD 6.54（对照 Text2CAD 29.29），代码无效比 1.45%。 |
| [`filaPro/cad-recode`](https://github.com/filaPro/cad-recode) | 292 | 仓库无 LICENSE 文件（GitHub NOASSERTION）；**HF 权重 CC-BY-NC-4.0** | 2025-11-16 | ICCV 2025；点云 → CadQuery 代码（Qwen2-1.5B + 轻量点云投影）；DeepCAD 上 IoU 87.6%、中位 CD 0.168；**权重禁止商用**。 |
| [`ai-cad-labs/ai-cad`](https://github.com/ai-cad-labs/ai-cad) | 35 | Apache-2.0（搜索摘要，**未 API 复核**） | — | 多 agent CadQuery harness（规划/写码/渲染/批评/修复），面向 coding agent，无服务器无数据库；有 11 条 CadQuery 配方与「反幻觉」方法表。**未核实**细节。 |
| [`Text-to-CadQuery/Text-to-CadQuery`](https://github.com/Text-to-CadQuery/Text-to-CadQuery) | 133 | 未核实 | — | IEEE T-ASE；175,764 条可执行 CadQuery 脚本数据集 + Qwen2.5 SFT 流程（**搜索摘要未核实**）。 |
| [`D4V1ND/tech_europe`](https://github.com/D4V1ND/tech_europe)（drawing2cad） | 13 | MIT（搜索摘要，**未核实**） | — | 工程图 PNG/JPG → 视觉 LLM 抽取 → **Pydantic PartSpec** → 确定性 CadQuery 生成 → STEP/STL → 尺寸校验；与本项目 PartSpec 思路高度一致（**仅作思路参考，未核实实现质量**）。 |
| [`naturecodec-stack/Agentic-AI-for-CadQuery`](https://github.com/naturecodec-stack/Agentic-AI-for-CadQuery) | 0 | MIT（搜索摘要，**未核实**） | — | CQ-Editor 内 10-agent 流水线（Dimension Extractor、Planner、Coder、Critic、Repair、Reviewer、Memory Curator…）；可作多 Agent 演进的反面/正面参考（**未核实**）。 |

> 关于 brief 中提到的 `cadquery-ai`：2026-12-30 检索并未找到以此命名的官方/活跃主仓（**未找到可核实来源**）；相关活跃生态为 `ai-cad-labs/ai-cad`、`Text-to-CadQuery`、`CAD-Recode`、`CAD-Coder` 等，均列于上表。

### 3.2 参数化 CAD 与几何内核

| 仓库 | ★ | 许可证（已核实文件） | 最后推送 | 已核实要点 |
|---|---:|---|---|---|
| [`build123d/build123d`](https://github.com/build123d/build123d) | 4,387 | **Apache-2.0** | 2026-12-27 | Pythonic 参数化 CAD（builder + algebra 两种 API）；0.15.0（PyPI）要求 Python ≥3.12，依赖 `nanocct`（OCCT 8）。**本沙盒实测可用**。 |
| `nanocct`（PyPI `8.0.2.2`，仓库 [build123d/nanocct](https://github.com/build123d/nanocct)） | — | **Apache-2.0**（仓库 LICENSE 核实） | — | nanobind 绑定 OCCT 8；单 wheel 支持 cp312-abi3；**不含 VTK**；多平台 wheel（Linux 55.3 MB / Win 54.7 MB / macOS 49.7–54.2 MB / **WASM 29.8 MB**）；PyPI 页面注明仓库于 2026-12-11 转移至 build123d。 |
| [`cadquery/cadquery`](https://github.com/cadquery/cadquery) | 6,514 | **Apache-2.0**（LICENSE 文件核实；API 记 NOASSERTION） | 2026-12-21 | 2.8.0（PyPI）要求 Python ≥3.11；依赖 `cadquery-ocp 7.9.x`（~78 MB）**+ vtk 9.6.2**（更重）；本沙盒**未安装、未实测**。 |
| [`cadquery/OCP`](https://github.com/cadquery/OCP) | 222 | Apache-2.0（绑定）+ OCCT LGPL-2.1+exception | 2026-12-30 | CadQuery 用的 OCCT Python 绑定。 |
| [`Open-Cascade-SAS/OCCT`](https://github.com/Open-Cascade-SAS/OCCT) | 3,369 | **LGPL-2.1 + Open CASCADE exception 1.0** | 2026-12-24 | 工业级 B-rep 内核（STEP/IGES 读写、布尔、圆角、曲面）；exception 允许「使用 Library 头文件材料的对象代码」按自选条款分发（需在文档显著声明使用了 OCCT）。 |
| [`FreeCAD/FreeCAD`](https://github.com/FreeCAD/FreeCAD) | 37,164 | **LGPL-2.1** | 2026-12-30 | 开源参数化建模桌面应用（OCCT 内核 + Coin3D + Qt + Python API）；最新 release **26.3**（2026-12-03，Linux x86_64 AppImage 767.3 MB）；可 `freecadcmd` 无头脚本。 |
| [`openscad/openscad`](https://github.com/openscad/openscad) | 11,075 | **GPL-2.0**（附 CGAL 特别例外） | 2026-12-30 | CSG 脚本建模；导出 STL/OFF/AMF/3MF/DXF/SVG/PNG，**不支持 STEP**（HN 讨论与社区长期 issue 一致）；GPL 使其无法链接进 Apache-2.0 产品。 |
| [`mozman/ezdxf`](https://github.com/mozman/ezdxf) | 1,625 | MIT | 2026-12-30 | DXF 读写库（`build123d 0.15` 已把它带进来，实测已装 1.4.5）；DXF 是事实开放格式 → Phase 1 只做 DXF。 |
| [`LibreDWG/libredwg`](https://github.com/LibreDWG/libredwg) | 1,745 | **GPL-3.0** | 2026-12-30 | DWG 的开源读写实现；GPL-3.0 与 Apache-2.0 不兼容 → 不可用于本项目 DWG 支持（见 §5 授权分析）。 |

### 3.3 图/文转 3D、重建与网格

| 仓库 / 模型 | ★ | 代码许可 | 权重许可（HF API，已核实） | 硬件要求（README） | 最后推送 | 备注 |
|---|---:|---|---|---|---|---|
| [`VAST-AI-Research/TripoSR`](https://github.com/VAST-AI-Research/TripoSR) | 7,862 | MIT | **MIT**（`stabilityai/TripoSR`） | 单图约 6 GB VRAM；A100 上 <0.5 s | 2026-06-04 | 单图前馈生成网格（LRM 系）；README 明言代码、预训练模型与 demo 均为 MIT。A 类视觉网格首选参考。 |
| [`microsoft/TRELLIS`](https://github.com/microsoft/TRELLIS) | 14,756 | MIT | **MIT**（`microsoft/TRELLIS-image-large`） | NVIDIA GPU ≥16 GB（A100/A6000 验证）；仅 Linux 测试 | 2026-10-27 | 文本或图像 → 辐射场 / 3D Gaussians / 网格；SLaT 表示；TRELLIS-500K 数据集。 |
| [`Tencent-Hunyuan/Hunyuan3D-2.1`](https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1) | 4,979 | 无标准 LICENSE 文件（API NOASSERTION） | **Tencent Hunyuan 3D 2.1 Community License**（`license:other`） | 形状 10 GB VRAM、纹理 21 GB、全流程 29 GB | 2026-12-23 | 形状 3.3B + 纹理 2B；PBR 纹理；**许可不含欧盟/英国/韩国；月活 >100 万需另行向腾讯申请**；须包含使用限制条款。 |
| [`Tencent-Hunyuan/Hunyuan3D-2`](https://github.com/Tencent-Hunyuan/Hunyuan3D-2) | 16,249 | 同上 | Tencent Hunyuan 3D 2.0 Community License（`license:other`） | — | 2025-10-28 | 同上系；维护放缓。 |
| [`facebookresearch/sam-3d-objects`](https://github.com/facebookresearch/sam-3d-objects) | 7,997 | 无标准 LICENSE 文件（API NOASSERTION） | **SAM License**（Meta 自定义；HF 需人工审批 gated） | — | 2026-06-02 | 单图（带 mask 的物体）→ 3D 形状/纹理/姿态/布局；检查点 2025-11-19 发布；许可包含出口管制/禁止 ITAR 与军事等用途条款（**全文未逐条审完，商用前必须法务审阅**）。 |
| [`TencentARC/InstantMesh`](https://github.com/TencentARC/InstantMesh) | 4,710 | Apache-2.0 | **Apache-2.0**（`tencentarc/InstantMesh`） | PyTorch ≥2.1、CUDA ≥12.1（多图扩散 + 稀疏视图重建） | 2025-01-03 | 单图 → 带顶点色或贴图 OBJ 网格；2025-01 后未更新。 |
| [`mikedh/trimesh`](https://github.com/mikedh/trimesh) | 3,816 | MIT | — | 纯 CPU | 2026-12-29 | 网格加载/检查/水密/体积/布尔；**本沙盒已装 5.2.6 并实测**（STL 读取、watertight=True、体积 27255.35）。 |
| [`isl-org/Open3D`](https://github.com/isl-org/Open3D) | 14,415 | MIT（LICENSE 文件；API NOASSERTION） | — | 纯 CPU | 2026-12-20 | 点云/网格处理、配准、重建；Phase 2（点云→CAD）可考虑。 |

### 3.4 渲染 / 动画 / 交换

| 仓库 | ★ | 许可证 | 最后推送 | 已核实要点 |
|---|---:|---|---|---|
| [`blender/blender`](https://github.com/blender/blender) | 24,626 | GPL（COPYING 声明仅 GNU GPL；`doc/license/` 同时有 `GPL-license.txt`（v2 文本）与 `GPL3-license.txt`；GitHub API 记 NOASSERTION） | 2026-12-30 | 离线渲染与动画（Phase 2+）；GPL → 以独立进程（`blender --background`）调用，不链接进主仓。 |
| [`PixarAnimationStudios/OpenUSD`](https://github.com/PixarAnimationStudios/OpenUSD) | 7,847 | **Tomorrow Open Source Technology License 1.0**（基于 Apache-2.0，**第 6 条商标条款不同**） | 2026-12-24 | USD 场景交换；注意不是纯 Apache-2.0。 |
| [`mrdoob/three.js`](https://github.com/mrdoob/three.js) | 123,447 | MIT | 2026-12-30 | 浏览器 3D 预览（STL/GLB 加载、轨道相机）；Phase 1 预览首选；可 vendored 单文件，无需 Node 构建。 |
| [`pmndrs/react-three-fiber`](https://github.com/pmndrs/react-three-fiber) | 34,796 | MIT | 2026-12-08 | three.js 的 React 渲染器；若 Phase 2 前端改 React 可用（本沙盒无 Node，Phase 1 不引入构建链）。 |

---

## 4. 「网格 → 参数化 CAD」的真实工业现状与可靠性边界

### 4.1 学术 SOTA（已核实的论文与仓库）

| 方法 | 输入 → 输出 | 自报指标（论文） | 许可证 | 结论 |
|---|---|---|---|---|
| **CAD-Recode**（arXiv:2412.14042，ICCV 2025，[`filaPro/cad-recode`](https://github.com/filaPro/cad-recode)） | 点云 → CadQuery Python 代码 | DeepCAD 上中位 CD 0.168（较前 SOTA 提升 41%）、IoU 87.6%；CC3D 真实扫描上中位 CD 降 74%、IoU +50%；作者自述「对复杂形状仍缺乏表达能力」，且仅重建「合理的草图-拉伸序列」而非真值特征树 | 仓库无 LICENSE；**HF 权重 CC-BY-NC-4.0** | 学术前沿，**不可商用**；只能作为「点云 → 参数化建议」的研究参考 |
| **CAD-Coder（图像版）**（arXiv:2505.14646，[`anniedoris/CAD-Coder`](https://github.com/anniedoris/CAD-Coder)） | 图像 → CadQuery 代码（VLM，LLaVA 微调） | 论文称 100% 有效语法率、优于 GPT-4.5 / Qwen2.5-VL-72B 的 3D 实体相似度；GenCAD-Code 163k 对 | Apache-2.0（代码）；模型 `CADCODER/CAD-Coder` HF 未标 license | 学术原型：需两套 conda 环境、无实时对话；**不建议 Phase 1 采用** |
| **CAD-Coder（文本版）**（arXiv:2505.19713，NeurIPS 2025，[`gudo7208/CAD-Coder`](https://github.com/gudo7208/CAD-Coder)） | 文本 → CadQuery 代码（Qwen2.5-7B + GRPO） | mean CD 6.54、中位 0.17、无效比 1.45%（对照 Text2CAD 29.29） | README 称 Apache-2.0，HF apache-2.0 | 说明「通用 LLM + 几何奖励微调」有效；但 7B 模型是「零件级」玩具数据分布 |
| **Text2CAD**（arXiv:2409.17106，NeurIPS 2024 Spotlight，[`SadilKhan/Text2CAD`](https://github.com/SadilKhan/Text2CAD)） | 文本 → DeepCAD 参数序列 | — | **CC BY-NC-SA 4.0** | 非商用；私有参数序列表示 |
| **drawing2cad**（[`D4V1ND/tech_europe`](https://github.com/D4V1ND/tech_europe)，13★） | 工程图 → 视觉抽取 → **PartSpec** → 确定性 CadQuery → STEP/STL + 尺寸校验 | 未核实 | MIT（搜索摘要） | 与本项目「PartSpec 中间层」思路一致（**未核实实现质量**） |

### 4.2 工业现实（结论）

- **网格 ≠ 参数化 CAD**：STL/GLB 网格没有特征历史、没有意图、没有尺寸约束；B-rep 逆向（拟合平面/圆柱/回转面、识别孔/圆角阵列、重建设计树）在学术上仍在「近似重建」阶段。
- **当前可靠链路是「代码即 CAD」**：让 LLM 直接写 `build123d`（或参数化脚本）再从脚本生成 STEP，才是可编辑、可改参、可版本化的正路。Zoo（KCL）、Adam/CADAM（OpenSCAD）、text-to-cad（build123d）都走这条路。
- **我们的分级承诺**（详见 `ARCHITECTURE.md` §8）：
  - **A 类 = 视觉网格模型**（网格/贴图/渲染用；不可参数化；可用 MIT 的 TripoSR/TRELLIS 在 Phase 2 做可选插件）；
  - **B 类 = 可编辑参数化 CAD**（代码 + 参数表 + STEP；本产品 Phase 1 的承诺上限）；
  - **C 类 = 工程制造级模型**（全约束、公差/配合、GD&T、图纸、FEA/制造性验证 + 人工签核；**本产品不自动承诺**，仅提供检查工具与人工复核）。

---

## 5. 许可证与官方技术文档核实（红线清单）

### 5.1 与 Apache-2.0 主仓的兼容性速查

| 许可证 | 典型项目 | 能否复制进 Apache-2.0 主仓 | 能否作为独立轮子/进程依赖 | 备注 |
|---|---|---|---|---|
| MIT | trimesh, ezdxf, three.js, TripoSR, TRELLIS, KittyCAD/modeling-app, earthtojake/text-to-cad, build123d-mcp, agentcad, sw-mcp, cadmcp | ✅（保留版权声明） | ✅ | — |
| Apache-2.0 | build123d, nanocct, OCP, CadQuery, InstantMesh, CAD-Coder(anniedoris), ai-cad | ✅（保留 NOTICE 与声明） | ✅ | 含专利授权 |
| LGPL-2.1 + OCCT exception | OCCT, FreeCAD | ⚠️ 不复制源码进主仓；动态链接/独立用 | ✅（`nanocct` / `OCP` 轮子动态链接） | 需在文档声明「使用了 Open CASCADE Technology」；若修改 OCCT 须公开其修改 |
| GPL-2.0 | OpenSCAD | ❌ | ⚠️ 仅可作独立可执行程序（若分发须提供源码/许可） | 无 STEP 导出；不选 |
| GPL-3.0 | CADAM, LibreDWG, blender-mcp | ❌ | ⚠️ 独立进程可，但禁止链接 | DWG 路线因此放弃 |
| Blender GPL | Blender | ❌ | ✅ 仅以 `blender --background` 独立进程调用 | Phase 2 渲染可选 |
| Tomorrow OSTL 1.0 | OpenUSD | ⚠️ 与 Apache-2.0 近似但商标条款不同 | ✅ | 不建议默认捆绑 |
| CC BY-NC-SA 4.0 / CC-BY-NC-4.0 | Text2CAD / CAD-Recode 权重 | ❌ 禁止商用 | ❌ | 不进产品 |
| Tencent Hunyuan 3D Community License | Hunyuan3D-2 / 2.1 | ❌（非 OSI） | ❌ 默认不捆绑 | 不含 EU/UK/KR；>1M MAU 需授权；含可接受使用政策 |
| SAM License（Meta） | SAM 3D Objects 权重 | ❌（非 OSI） | ❌ 默认不捆绑 | 需审阅全文；HF gated |

### 5.2 OCCT exception 原文要点（已核实 `OCCT_LGPL_EXCEPTION.txt`）

> "The object code (i.e. not a source) form of a 'work that uses the Library' can incorporate material from a header file that is part of the Library. As a special exception to the GNU Lesser General Public License version 2.1, you may distribute such object code incorporating material from header files provided with the Open CASCADE Technology libraries … under terms of your choice, provided that you give prominent notice in supporting documentation to this code that it makes use of or is based on facilities provided by the Open CASCADE Technology software."

（完整许可另可选 OCCT 商业许可；我们走 LGPL 路线。）

### 5.3 DWG 授权限制（已核实）

- **ODA（Open Design Alliance）** 会员（[opendesign.com/pricing](https://www.opendesign.com/pricing)）：
  - Commercial：首年 **$3,000**，续费 $2,250/年；仅限桌面/移动应用，**每年最多分发 100 份**，**不允许 Web/SaaS**。
  - Sustaining：首年 **$7,500**，续费 $4,500/年；无限分发，允许 Web/SaaS。
  - Founding：首年 **$37,500**，续费 $18,000/年；可拿源码。
  - 订阅制：停止订阅即失去分发 ODA 产品的权利（FAQ 明文）。
- **LibreDWG**：GPL-3.0（不可进 Apache-2.0 主仓；若作为独立工具分发也有源码义务）。
- **Autodesk DWG / RealDWG / AutoCAD API**：闭源商业授权（具体条款未核实，不在路线内）。
- **结论**：Phase 1 **只做 DXF（`ezdxf`，MIT）与 STEP/STL/3MF/GLB**；DWG 明确列为「不做」（除非未来用户决定购买 ODA Sustaining 会员并单独封装）。

### 5.4 3D 生成模型权重红线（已核实许可文本要点）

- **Hunyuan3D 2.1 Community License**：
  - 第 1 条：`Territory` = 全球**不含欧盟、英国、韩国**；
  - 第 3 条：仅在 Territory 内分发；
  - 第 4 条：若发布日前一月全产品月活 > 100 万，须向腾讯申请许可；
  - 第 5 条：必须遵守可接受使用政策，并把限制写进下游协议；不得在 Territory 外使用/分发/展示。
- **SAM License（Meta）**：自定义 SAM License（Last Updated 2025-11-19）；授予非独占、全球、不可转让、免版税许可；含专利许可；含出口管制/禁止 ITAR 与军事用途条款；HF 上 `facebook/sam-3d-objects` 为 gated（需人工审批）。**全文未逐条审完 → 商用前必须法务复核（未核实）**。
- **TripoSR**：README 明言「代码、预训练模型与在线 demo 均为 MIT」→ HF 标签 `license:mit` 一致。
- **TRELLIS**：仓库 MIT，权重 `microsoft/TRELLIS-image-large` 亦 `license:mit`。
- **InstantMesh**：代码 Apache-2.0，HF 权重 `license:apache-2.0`。
- **CAD-Recode**：HF 权重 `license:cc-by-nc-4.0`（禁止商用）。

### 5.5 本项目许可证选择：**Apache-2.0**

理由：
1. 与核心依赖 `build123d` / `nanocct` / `OCP` / `trimesh` / `ezdxf` / `three.js`（Apache-2.0/MIT）完全兼容；
2. 含明确专利授权条款（对 CAD/几何类工具重要）；
3. 便于未来企业/商业采用（相对 GPL 无传染）；
4. 对贵方可能引用的 GPL-3.0 代码（CADAM、OpenSCAD、Blender、LibreDWG、blender-mcp）保持严格隔离（只学思路、独立进程调用）。

---

## 6. 商业产品调研（价格核实于 2026-12-30）

| 产品 | 定位 / 输入 → 输出 | 是否可编辑参数化 / STEP | 定价（已核实） | 优点 | 短板 / 开源替代可行性 |
|---|---|---|---|---|---|
| **Zoo Design Studio / Zookeeper**（[zoo.dev](https://zoo.dev/zoo-pricing)） | 混合 CAD：点选 + KCL 代码；Zookeeper 把文本/图片/草图变成参数化 KCL 模型；Agent API 可上传图片/文档/3D；`GET /user/text-to-cad` 返回 **STEP + 请求的格式**（输出格式：fbx/glb/gltf/iges/obj/ply/step/stl/3dm） | **是**（KCL 参数化 + STEP/STL 等） | Free $0（20 分钟/月推理 ≈ $10 额度，**可训练你的数据且不可退出**）；Plus $20（~400 分钟 / $200 额度）；Pro $99（2,500 分钟 / $1,245）；Team $399/座/月（10,000 分钟）；企业定制；超额 PAYG **$0.0083/秒**；充值包 $20≈24,000 credits、$100=150,000 credits。Design Studio 点选与 KCL 建模不限量 | 最完整的「AI 原生参数化 CAD + API」；app 开源（MIT）；模型开源生态友好 | **几何引擎闭源**（Zoo FAQ 自述）、云流式渲染（依赖其服务）；开源替代：build123d + OCCT 本地执行 |
| **Adam / CADAM**（[adam.new](https://adam.new/pricing)、[adam.new/opensource](https://adam.new/opensource)） | AI Copilot 进机械 CAD 软件（Onshape/Fusion 上下文）；CADAM 为开源 Text-to-CAD Web App（文本/图片 → 参数化 OpenSCAD + 滑杆；导出 STL/SCAD/DXF，及 OBJ/GLB/FBX） | 参数化 OpenSCAD；**无 STEP** | Personal：Free $0（Lite 模型、轻量日额度）；Pro **$40/月**（首 7 天 $1）；Max **$200/月**（5× 用量） | 开源 CADAM 可自托管；滑杆确定性改参；模型无关（Vercel AI SDK/OpenRouter） | GPL-3.0；OpenSCAD 无 STEP；网格模式产物为 A 级网格 |
| **Sloyd**（[sloyd.ai/pricing](https://www.sloyd.ai/pricing)） | 模板驱动的参数化 3D + AI 生成（文本/图片→3D、绑定、重贴图、视频/音频）；导出 GLB/OBJ | 模板滑杆（参数化模板）+ 生成网格；**无 STEP** | Guest $0（个人许可、有限生成）；Plus **$15/月**（年付 $10/月，100 次生成/月 + 50 credits）；Pro **$50/月**（年付 $30/月，无限生成 + 350 credits）；充值 $12/100 credits | 模板保证拓扑/UV 一致、适合道具/场景 | 偏向游戏/渲染资产（A 类），非工程 CAD |
| **Meshy**（[meshy.ai/pricing](https://www.meshy.ai/pricing)） | 文本/图片 → 3D 网格（游戏/3D 打印资产；含动画、3D Agent、API/MCP） | 网格；无参数化/STEP | Free $0（100 credits/月，**CC BY 4.0 需署名**）；Pro **$20/月**（年付；1,000 credits）；Premium $40/月；Ultra $100/月；Studio $70/月（年付 $56）；Enterprise 定制；加购 $10/250 credits | 生态成熟、动画/重拓扑、API+MCP | A 类视觉资产，不可作 B/C 类 CAD |
| **Tripo**（[tripo3d.ai/pricing](https://www.tripo3d.ai/pricing)） | 文本/图片 → 3D（Studio + MCP；重拓扑、UV、贴图） | 网格；无参数化/STEP | Free $0（200 credits ≈13 模型，**公开模型、非商用**）；Pro **$20/月**（3,000 credits ≈200 模型，商用/私有）；Max $90/月（25,000 credits）；Team $55/座/月（年付）；加购 $10/1,000 credits | 模型质量与成本已商业化；MCP | A 类视觉资产 |
| **Autodesk Fusion**（[autodesk.com/campaigns/fusion-plans](https://www.autodesk.com/campaigns/fusion-plans)） | 传统 CAD/CAM/CAE/PCB + 内置 AI（Autodesk Assistant：自然语言建草图/拉伸/倒角/孔；AutoConstrain；自动化工程图；生成式设计） | **是**（原生参数化 + STEP/STL 导出） | 2027-01 起新计划：Starter 免费（非商用，含现个人版能力）；Standard **$680/年**；Professional **$1,150/年**；Enterprise **$2,250/年**；此前 Fusion 约 $85/月 或 $680/年（QuantCAD 2026-10-29 汇总，已核实摘要）；2026-10-13 起 Agent 任务有月度 token 配额 | 老牌全功能、AI 辅助人人可用 | 闭源、订阅制；AI 不能做全约束草图/装配自动化（Autodesk 自述其 Assistant 不建尺寸约束）；开放替代=「build123d 参数化 + 本地」 |
| **Autodesk Forma**（[autodesk.com/products/forma/product-details](https://www.autodesk.com/products/forma/product-details)） | 建筑设计前期场地规划（Site Automation 生成布局、日照/风/噪声分析、IFC 导出、3D Sketch 体量） | 建筑体量，非机械参数化 CAD | 随 AEC Collection 或单独订阅（页面价格为占位符，**具体价格未核实**） | AEC 前期智能分析 | 与本项目（机械零件 CAD）目标不同，仅作对照 |
| **Onshape**（[onshape.com/en/pricing](https://www.onshape.com/en/pricing)，页面更新 2026-12-18） | 云原生 CAD + PDM（内置 AI 辅助定制/协作） | **是**（云原生参数化） | Free $0（**非商用、文档公开**）；Standard **$1,500/用户/年**；Professional **$2,500/用户/年**；Enterprise/Government 定制；Render Studio Advanced +$1,000/用户/年；无月付 | 云协作/PDM 强 | 闭源 SaaS、价格高 |
| **Siemens NX（现名 Designcenter）/ Designcenter Copilot**（[blogs.sw.siemens.com](https://blogs.sw.siemens.com/designcenter/designcenter-is-for-everyone-june-2026-release/)、[tresca.app 汇总](https://tresca.app/assistants/designcenter-copilot/)） | 高端 CAD（2026-06 起 NX 改名 Designcenter；云版 Designcenter X 分 Essentials/Standard/Advanced/Premium）；Copilot 基于文档问答、把自然语言转成命令、记住上下文；2026-12 版将推出专用 agents 与 Designcenter MCP | **是**（传统高端参数化） | **官网未标价（未核实）**；Copilot 可用层级公开材料说法不一致（Cloud X 线为主） | 高端制造、文档级助手 | 闭源、昂贵、Copilot 主要定位「流程指导」而非生成参数化模型 |

**对开源替代可能性的判断**：上述商业产品的「参数化 + STEP」能力，已被 `build123d + OCCT` 以开源方式基本覆盖；差异在 **AI 编排体验、自检/修复闭环、预览交互、工程级校验**。我们的机会点＝把「代码即 CAD + 确定性自检 + 参数滑杆 + 安全沙箱」做成本地优先的开源产品。

---

## 7. 关键发现与可复用组件

### 7.1 值得借鉴的 Top 项目（均已核实原始链接）

1. **earthtojake/text-to-cad**（MIT，29.6k★）：证明「build123d + agent skill + 校验/导出管线」可以撑起 29k 星；DXF 轮廓/制造性检查/工程图/Blender 渲染是 Phase 2–3 的现成地图。
2. **jdilla1277/agentcad**（Apache-2.0，275★）：`Inspect → Specify → Build → Validate → Deliver`、`spec.json + check-spec`、版本化 STEP、本地 Three.js 查看器——Phase 1 的工作流蓝本。
3. **pzfreo/build123d-mcp**（Apache-2.0，224★）：execute/measure/render/export 的工具切分；孔/凸台/沉孔识别；sandbox 的三层 Python 级做法（仅作第一层）。
4. **Adam-CAD/CADAM**（GPL-3.0，5.6k★）：参数自动抽取 + **确定性滑杆更新不走 LLM**、单 agent 双模式；只学思路。
5. **ai-cad-labs/ai-cad**（Apache-2.0，35★，未复核）：多 agent「规划→写码→渲染→批评→修复」与 CadQuery 配方/反幻觉表，可作 Phase 3 多 Agent 设计参考。
6. **KittyCAD/modeling-app**（MIT，1.4k★）：Zoo 的「一切皆代码（KCL）+ GUI 操作即代码操作 + 云引擎流式渲染」是长期架构参照。
7. **Zoo Text-to-CAD API**（[文档](https://zoo.dev/docs/developer-tools/api/ml/get-a-text-to-cad-response)）：`GET /user/text-to-cad/{id}` 返回 STEP + 请求格式；输出格式枚举可作我们导出器清单（fbx/glb/gltf/iges/obj/ply/step/stl/3dm）。
8. **drawing2cad**（MIT，13★，未复核）：`工程图 → 视觉抽取 → PartSpec → 确定性代码 → STEP/STL → 尺寸校验`，与我们 Phase 2 的图片输入路线一致。

### 7.2 组件清单（Phase 1 用哪些）

| 能力 | 选型 | 许可证 | Phase | 本沙盒实测 |
|---|---|---|---|---|
| 参数化 B-rep 建模 | `build123d 0.15.0` | Apache-2.0 | 1 | ✅ 已装已验证（STEP/STL 导出+回读） |
| OCCT 8 绑定 | `nanocct 8.0.2.2` | Apache-2.0（绑定）/ OCCT LGPL-2.1+exception | 1 | ✅ 随 build123d 安装 |
| 网格检查 | `trimesh 5.2.6` | MIT | 1 | ✅ 已装已验证（水密/体积/面数） |
| DXF | `ezdxf 1.4.5` | MIT | 1（可选） | ✅ 已随 build123d 安装（未单独实测导出） |
| Web API | `fastapi` / `uvicorn` / `pydantic`（环境预装） | MIT / BSD | 1 | ✅ 预装 |
| 测试 | `pytest 9.2.0`（环境预装） | MIT | 1 | ✅ 预装 |
| 3D 预览 | `three.js`（vendored 单文件，MIT） | MIT | 1 | 未实测（无 Node，直接静态文件引入） |
| 编译型 CAD 替代 | `cadquery 2.8.0` + `cadquery-ocp` + `vtk 9.6.2` | Apache-2.0 / LGPL | 1（备用 adapter） | ❌ 未安装（体积大，未实测） |
| FreeCAD 校验 | FreeCAD 26.3 无头 | LGPL-2.1 | 1（验收） | ❌ 受阻（见 §9） |
| 3D 生成（A 类） | TripoSR / TRELLIS | MIT | 2+（可选插件） | ❌ 无 GPU，未实测 |
| 渲染/动画 | Blender 独立进程 | GPL | 2+（可选外挂） | ❌ 未安装 |
| Windows 连接器 | sw-mcp / cadmcp / SolidWorks-MCP | MIT | 4 | ❌ 无 Windows |
| DWG | — | — | 不做 | — |

---

## 8. 本机沙盒环境实测（摘要，详见 `docs/EVIDENCE.md`）

- **环境**：Linux `6.12.123-guest-1.2` x86_64，4 核，`MemTotal 4,023,792 kB`（≈3.84 GiB），`/workspace` 254 GB（252 GB 可用），`/tmp` 为 128 MB tmpfs；**Python 3.12.16**；pip 25.0.1；git 2.47.3；**无 Node/npm、无 gcc/cmake、无 FreeCAD/OpenSCAD/Blender**；非 root（uid 1000）；无 apt 源。
- **预装 Python 包（节选）**：fastapi 0.170.3、uvicorn 0.58.0、pydantic 2.14.4、numpy 2.5.4、pillow 13.0.0、pytest 9.2.0、requests 2.34.2 等。
- **PyPI 可装版本（2026-12-30）**：`build123d 0.15.0`（要求 Python ≥3.12；依赖 `nanocct<8.1,>=8.0.2.1`、`numpy<3,>=2`、`scipy`、`ezdxf`、`threejs-materials` 等；wheel 0.6 MB）；`cadquery 2.8.0`（依赖 `cadquery-ocp 7.9.x` + `vtk==9.6.2`）；`trimesh 5.2.6`；`nanocct 8.0.2.2`（Linux x86_64 wheel **55.3 MB**，另有 **WASM 29.8 MB**）。
- **实测 1（CAD）**：在 `/workspace/.scratch/ais-research/venv` 安装 `build123d==0.15.0 trimesh==5.2.6`（注意：`/tmp` 只有 128 MB，必须设 `TMPDIR` 到 `/workspace` 才能装下大 wheel）。建模脚本（60×40×12 板 → Ø16 中心通孔 → R4 圆角 → 20×10×6 凸台带 Ø6 孔）：
  - `import build123d` 3.23 s；结果 **1 个实体，体积 27,252.8 mm³**，包围盒 X[-30,30] Y[-20,20] Z[0,18]；
  - `export_step` 0.08 s → **62,572 字节**，文件头 `ISO-10303-21;` 合法；`export_stl` 0.01 s → **40,184 字节**；
  - `trimesh` 回读 STL：802 面 / 397 顶点，`watertight=True`，体积 27,255.35；
  - `build123d.import_step` 回读：1 实体，体积 27252.80（与建模体积一致）；全流程 3.81 s。
  - 备注：stderr 有 `nanobind` 的 refleaks 提示（无害）。
- **实测 2（沙箱）**：`subprocess + preexec_fn(resource.setrlimit)` + `start_new_session`：
  - 内存 `RLIMIT_AS=512MB` 分配 2 GB → `MemoryError`；
  - CPU `RLIMIT_CPU=2s` 死循环 → 2.0 s 被 SIGXCPU 杀（rc=-24）；
  - 墙钟 3 s 超时 → 子进程被 `subprocess.run(timeout=)` 杀；
  - 文件 `RLIMIT_FSIZE=4MB` 写 20 MB → `OSError: [Errno 27] File too large`；
  - **网络**：仅靠 rlimit 时 `socket.create_connection(('1.1.1.1',80))` **成功连接** → rlimit 不拦网络；
  - 加 Python `sys.addaudithook` 后：`socket.getaddrinfo` 被拦（PermissionError）、越界写 `/workspace/.../escape.txt` 被拦，同时 `build123d` 正常建模并导出 STEP/STL（5.0 s）。
- **实测 3（FreeCAD 无头校验）**：❌ 受阻（详见 §9）。
- **实测 4（隔离能力探测）**：`unshare -rn` → `Operation not permitted`（`unprivileged_userns_clone=0`）；无 `bwrap`/`docker`/`podman`/`nsjail`/`firejail`；`libseccomp` 未找到；`/sys/kernel/security/lsm` 为空；`ulimit -f` 硬上限 **1,048,576 块 = 512 MiB 且不可提升**。

---

## 9. 受限项与未核实清单

| # | 项 | 状态 | 说明 / 下一步 |
|---|---|---|---|
| 1 | **FreeCAD 无头打开 STEP 实测** | ❌ 本沙盒受阻（待实测） | 已尝试：① FreeCAD 26.3 Linux AppImage **767.3 MB** > 本环境单文件硬上限 512 MiB（`ulimit -f` 不可提升）；② `micromamba` 创建 conda-forge `freecad=26.3`（求解 315 包、下载完成）在事务阶段报 `Resource temporarily unavailable`，降线程后 segfault；③ 无 apt 源/无 root，无 `unsquashfs`/`7z`。→ 需在真实主机或 CI 上实测（脚本设计见 `ROADMAP.md` §3.4）。间接证据：`build123d` 导出/回读 STEP 由 OCCT 完成，而 FreeCAD 的 Part 也使用 OCCT 读取 STEP——**属推断，不等于已验证**。 |
| 2 | CadQuery 2.8.0 运行时 | 未实测 | 仅核实 PyPI 元数据；未安装（拉 `vtk 9.6.2` 等大包）。 |
| 3 | OpenSCAD / Blender / FreeCAD 运行时 | 未实测 | 本沙盒均未预装。 |
| 4 | `agentscad`、`build123d-mcp`、`text-to-cad` 在本沙盒的实跑 | 未实测 | 仅读 README + PyPI 元数据；它们锁定的 `build123d<0.14` 与本沙盒已验证的 0.15 不同代。 |
| 5 | `ai-cad`、`Text-to-CadQuery`、`drawing2cad`、`Agentic-AI-for-CadQuery` | 搜索摘要，**未 API 复核** | 仅作思路参考。 |
| 6 | `SAM License` 全文逐条审阅 | 部分核实 | 已核实：自定义许可、HF gated、含出口管制/ITAR/军事限制条款；商用需法务复核。 |
| 7 | Siemens Designcenter Copilot 价格与可用层级 | **未核实** | 官网未标价；公开材料对层级说法不一致。 |
| 8 | 商业产品「AI 生成质量」 | 未独立评测 | 本报告只核实其公开能力与价格，未购买/试用。 |
| 9 | 真实 LLM 的 10 零件通过率 | 待 Phase 1 实测 | 本沙盒无 LLM API key；验收时必须用真实模型并如实记录。 |
| 10 | DWG 支持 | 明确不做（Phase 1） | 需 ODA 商业会员（$3,000–$37,500/年）或 GPL-3.0 的 LibreDWG，均不适合当前许可证策略。 |

---

## 10. 成本与 MVP 边界

### 10.1 运行成本估算（Phase 1）

| 项 | 估算 | 依据 |
|---|---|---|
| 单次「文字 → 零件」LLM 调用 | 2 次核心调用（澄清/PartSpec 生成 1 次 + build123d 代码生成 1 次）+ 最多 3 次修复 | Phase 1 单 Agent 设计（`ARCHITECTURE.md` §6） |
| 每次调用 token | 输入 ~1,500–3,000 tokens（系统提示 + 零件规格 + API 速查），输出 ~500–1,500 tokens（JSON 或代码） | 估算，需 Phase 1 实测校准（**未实测**） |
| 每零件成本 | 取决于所选模型供应商单价；按 2026 年主流 API 价格约为「几分钱（美分级）到几毛钱人民币」量级（**未在本报告核实各供应商最新价目**） | 需在 Phase 1 选定供应商后核实 |
| 本地计算 | 纯 CPU：建模 + 导出 <1 s（实测 0.09 s/次导出）；内存 <1 GB | 本沙盒实测 |
| 无 GPU 需求 | Phase 1 不需要 GPU（3D 生成模型推迟到 Phase 2+） | — |

### 10.2 MVP 边界（做什么 / 不做什么）

| ✅ Phase 1 做 | ❌ Phase 1 不做（Phase 2+ 或永不做） |
|---|---|
| 文字描述输入（简体中文/英文） | 图片输入（Phase 2） |
| 追问缺失尺寸（最多 3 个问题；记录假设） | 动画/视频（Phase 2） |
| PartSpec JSON（参数名/值/单位/范围/说明） | 多 Agent 编排（Phase 3） |
| build123d 代码生成（单 Agent，≤3 次自修复） | 装配体（Phase 3） |
| 沙箱执行（断网/限目录/限内存/限时/强杀） | 工程图/Render 出图（Phase 3） |
| 几何自检（尺寸/包围盒/孔/体积，容差 0.01 mm） | FEA / 制造性检查（Phase 3+） |
| 3D 预览（Three.js STL 查看器） | 3D 生成模型（TripoSR/TRELLIS 等，Phase 2 可选插件） |
| 改参数重算（确定性，不调 LLM） | DWG（不做） |
| 导出 STEP / STL（可选 DXF） | 云端账号/多用户/协作（Phase 5） |
| 10 个固定零件基准 + 真实通过率报告 | Windows 本地连接器（Phase 4） |

---

## 11. 后续路线（详见 `ROADMAP.md`）

| 阶段 | 主题 | 关键出口 |
|---|---|---|
| **Phase 1** | **单 Agent 最小闭环 MVP**（文字→追问→PartSpec→build123d→自检→预览→改参数→STEP/STL） | 公开 10 件一次 ≥8/10、修复后（≤3 次）≥9/10；held-out 10 件同口径；原始计数；尺寸误差 ≤0.01 mm；STEP 经 FreeCAD 三项对账全过；改参测试单独计分；README 可独立安装；真实通过率报告 |
| Phase 2 | 图片输入 + 预览/渲染/动画（Blender 外挂）+ 更多输入模态 | 图片→PartSpec 或 A 类网格（MIT 权重）；转台 GIF |
| Phase 3 | 多 Agent（10 角色逐步启用）、装配、工程图、制造性/FEA | 多 Agent 权限/超时/防死循环上线并经压力测试 |
| Phase 4 | Local Agent（Windows 本地连接器：SolidWorks/FreeCAD/Blender） | 用户授权、审计、Job Object 沙箱、默认禁脚本 |
| Phase 5 | 云端/协作/插件生态/MCP 对外/大规模评测 | 公开基准与社区 |

---

## 12. 主要参考链接

**GitHub 仓库（2026-12-30 核实）**
- https://github.com/earthtojake/text-to-cad · https://github.com/Adam-CAD/CADAM · https://github.com/pzfreo/build123d-mcp · https://github.com/jdilla1277/agentcad · https://github.com/NejcDvorsek/sw-mcp · https://github.com/hjbaard/SolidWorks-MCP · https://github.com/pakupaku5260/cad-mcp · https://github.com/Innovation-at-Lville/cad-token-optimizer
- https://github.com/KittyCAD/modeling-app · https://github.com/KittyCAD/text-to-cad-ui · https://github.com/ahujasid/mcp-for-blender · https://github.com/neka-nat/freecad-mcp · https://github.com/bonninr/freecad_mcp
- https://github.com/SadilKhan/Text2CAD · https://github.com/anniedoris/CAD-Coder · https://github.com/gudo7208/CAD-Coder · https://github.com/filaPro/cad-recode · https://github.com/ai-cad-labs/ai-cad · https://github.com/Text-to-CadQuery/Text-to-CadQuery · https://github.com/D4V1ND/tech_europe · https://github.com/naturecodec-stack/Agentic-AI-for-CadQuery
- https://github.com/build123d/build123d · https://github.com/build123d/nanocct · https://github.com/cadquery/cadquery · https://github.com/cadquery/OCP · https://github.com/Open-Cascade-SAS/OCCT · https://github.com/FreeCAD/FreeCAD · https://github.com/openscad/openscad · https://github.com/LibreDWG/libredwg · https://github.com/mozman/ezdxf
- https://github.com/VAST-AI-Research/TripoSR · https://github.com/microsoft/TRELLIS · https://github.com/Tencent-Hunyuan/Hunyuan3D-2 · https://github.com/Tencent-Hunyuan/Hunyuan3D-2.1 · https://github.com/facebookresearch/sam-3d-objects · https://github.com/TencentARC/InstantMesh · https://github.com/mikedh/trimesh · https://github.com/isl-org/Open3D
- https://github.com/blender/blender · https://github.com/PixarAnimationStudios/OpenUSD · https://github.com/mrdoob/three.js · https://github.com/pmndrs/react-three-fiber

**商业产品与文档**
- https://zoo.dev/zoo-pricing · https://zoo.dev/docs/faq · https://zoo.dev/docs/developer-tools/api · https://zoo.dev/docs/developer-tools/api/ml/get-a-text-to-cad-response
- https://adam.new/pricing · https://adam.new/opensource · https://news.ycombinator.com/item?id=48572553 · https://news.ycombinator.com/item?id=45140921
- https://www.sloyd.ai/pricing · https://www.meshy.ai/pricing · https://www.tripo3d.ai/pricing
- https://www.autodesk.com/campaigns/fusion-plans · https://www.autodesk.com/products/forma/product-details · https://www.onshape.com/en/pricing
- https://blogs.sw.siemens.com/designcenter/designcenter-is-for-everyone-june-2026-release/ · https://tresca.app/assistants/designcenter-copilot/
- https://www.opendesign.com/pricing · https://www.opendesign.com/oda-membership

**论文 / 许可 / 模型卡**
- https://arxiv.org/abs/2412.14042 · https://arxiv.org/abs/2505.14646 · https://arxiv.org/abs/2505.19713 · https://arxiv.org/abs/2409.17106
- https://huggingface.co/stabilityai/TripoSR · https://huggingface.co/microsoft/TRELLIS-image-large · https://huggingface.co/tencent/Hunyuan3D-2.1 · https://huggingface.co/facebook/sam-3d-objects · https://huggingface.co/filapro/cad-recode · https://huggingface.co/gudo7208/CAD-Coder · https://huggingface.co/tencentarc/InstantMesh
- https://pypi.org/project/build123d/ · https://pypi.org/project/nanocct/ · https://pypi.org/project/cadquery/ · https://pypi.org/project/cad/ · https://pypi.org/project/build123d-mcp/ · https://pypi.org/project/agentcad/ · https://pypi.org/project/sw-mcp/ · https://pypi.org/project/pycadmcp/
- https://raw.githubusercontent.com/Open-Cascade-SAS/OCCT/master/OCCT_LGPL_EXCEPTION.txt
