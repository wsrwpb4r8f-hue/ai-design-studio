# 选项 B 收官总览 v2（OPTION B CLOSEOUT）

> **编写日期**：2027-01-02（Asia/Shanghai）
> **基线**：`main @ dca70c8`（B 第七棒）；本文件所在分支 `docs/option-b-closeout-v2` 基于 B 第八棒提交 `a706e2f`（已合入 `main`，CI run `53247453738` 3/3 success）
> **性质**：文档 + 只读终审 + 单测 mock 路径脱敏（`tests/unit/test_drawing_cjk_font_probe.py` 仅改 2 行 Linux mock `HOME` 用户名为通用 `/home/testuser`，无行为变化）—— `ais/*.py`、`ais/web/*`、`scripts/*` 与 11 个受保护文件 + `ais/server.py` 相对 `a706e2f` 均 0 字节。
> **口径**：只写仓库与 GitHub Actions 里实际发生过的事实；每个 commit SHA、CI run ID 都用 `git log` / `gh run view` 核对过。测试数分「本地实测（全量 `pytest`）」与「GitHub Actions `ubuntu-latest` job」两种口径分列、不混算；`skipped` 差异原因见 §3.2。

---

## 0. 一页结论

- **Phase 1 → 5 主线**已全部交付并合入 `origin/main`，收官文档基线 `a6153b2`（CI run `53147601875`，3/3 success）。主线总表见 `docs/PHASE1_TO_5_CLOSEOUT.md`。
- **选项 B 八棒（B1–B8）**全部完成并合入 `origin/main`（现 `origin/main = a706e2f`）：**B1–B8 每次合入 `main` 后的主干 CI 均 3/3 全绿**；**B8 (`a706e2f`) 已合入 `main`**（CI run `53247453738` 3/3 success：`ubuntu-latest 1,728 passed, 37 skipped, 0 failed` / `FreeCAD A3 10/10` / `Windows 27 passed, 1 skipped` + `10/10` + `20/20`）。
- **B 期新增单测 337 项**（B1 6 + B2 20 + B3 72 + B4 44 + B5 52 + B6 34 + B7 100 + B8 9）；**本地全量 pytest（`a706e2f`，收集 1765 项）：1760 passed, 5 skipped, 0 failed**（5 skipped 均为既有 `test_windows_sandbox.py` 的 Windows runner-only 项）。
- **B1–B8 每次合入 `main` 后的 CI run 均为 3/3 success**（ubuntu pytest + FreeCAD A3 + Windows job，run ID 见 §2/§3）；自 `a6153b2` 起至 `a706e2f` 共 **9 次 `main` run 全 3/3 success**。
- **尚未落地、仍需真机或用户拍板的事**（§4 完整表）：Windows 真机装机验收、SolidWorks/AutoCAD 真机 COM 桥接、真 FEA 求解器、真实商业报价、Blender 真机渲染、真上云与域名/费用/账号、GitHub 公开↔私有切换。

---

## 1. Phase 1 → 5 主线收官（基线 `a6153b2`）

| 阶段 | 主题 | 收官状态 | 证据 |
|---|---|---|---|
| **Phase 1** | MVP 底座（PartSpec v1.0 Schema + 语义校验 + build123d/OCCT 沙箱 + C1–C5 硬门禁 + 审批红线 + 双大脑 LLM + 单 Agent ≤3 次修复）+ 公开 10 件 + 改参 20 组 + `m3-v2 → m3-v3 → m3-v4` prompt 锁与 CI 三 job | 已合入 `main` | `docs/PHASE1_TO_5_CLOSEOUT.md` §1；CI 14 次主干 run 全 3/3 success（截至 `66af9b7`） |
| **Phase 2** | 图纸夹具 + L1/L2/L3 评分器 + 图纸→PartSpec + 离线 Web UI v2 + 4 张 `ready=false` 互动澄清→真 3D + Live VLM 通道（默认开、请求默认 replay、fail-closed 503/403）+ 工程顾问（9 材料 + FDM/CNC 检查）+ 多方案拓扑对比与版本回退 | 已合入 `main` | 同上 |
| **Phase 3** | 真 Windows 沙箱后端（`python -I -B` + Win32 Job Object + `sys.addaudithook`）+ 装配干涉检查（B-rep，`CONTACT_TOLERANCE_MM = 0.05`）+ 二维工程图 SVG + BOM（JSON/CSV）+ Web UI 6 页签 + 无头 Chromium E2E | 已合入 `main` | 同上 |
| **Phase 4** | SolidWorks / AutoCAD Local Agent 桥接框架（诚实探测 + dry-run 计划 + COM 骨架 + fail-closed API）+ Web UI ⑦ CAD 桥接 + dry-run 脚本包 `.zip` | 已合入 `main` | 同上；`/api/v2/bridge/execute` 默认 403 `BRIDGE_DISABLED` |
| **Phase 5** | 多用户云端纯契约（`ais/cloud/` 8 模块纯 stdlib：蓝图 + 账本 + 队列 + 可观测 + 端到端参考编排）+ 三份字节冻结 `cloud_contract` Schema + 冻结清单 + 16 项上云前置（全部「未执行 / 待用户批准」） | 已合入 `main`，**未真上云** | 同上；`ais/server.py` 未接线 |
| **收官文档** | `docs/PHASE1_TO_5_CLOSEOUT.md`（一页结论 + 分棒总表 + 主干 CI 快照 + 诚实边界 + A/B/C/D 选项 + 复现命令） | 已合入 `main`（`a6153b2`） | CI run `53147601875`：3/3 success；ubuntu `1393 passed, 35 skipped`（与 `66af9b7` 相同，纯文档） |

**主线基线测试计数（`a6153b2`）**：本地全量 **1423 passed, 5 skipped, 0 failed**（收集 1428 项）；CI run `53147601875` ubuntu **1393 passed, 35 skipped**。之后选项 B 八棒在此基础上累计新增 337 项单测。

---

## 2. 选项 B 八棒交付矩阵

| 棒 | 主题 | 分支 | Commit | 合入状态 | 核心能力（已落地可运行部分） | 新增单测 | 本地全量 pytest（当时基线） | 主干 CI（run ID · 结论 · ubuntu 计数） |
|---|---|---|---|---|---|---|---|---|
| **B1** | A3 工程图排版 polish | `feat/polish-a3-drawing-layout` | `efca194` | 已合入 `main` | `ais/assembly/drawing_svg.py`：自动比例改用 ISO/GB 标准序列（5:1 … 1:20），按「视图 + 标签 + 尺寸线/箭头/文字」真实 ink 矩形选最大可放下标准比例（零重叠、零越界、距图框/标题栏 6 mm、可用标题栏旁 L 形区域）；视图间距与尺寸偏置固定图面 mm；等轴测多候选自动择位；小尺寸箭头自适应；180×56 五栏标题栏 + 长名称缩字号。P01/P02 `1:1→3:2`、P03 `1:2→1:1`；尺寸标注值零丢失零错误 | 6 | 1429 passed, 5 skipped（收集 1434） | `53152136602` · 3/3 success · `1399 passed, 35 skipped` |
| **B2** | GLB（glTF 2.0 Binary）导出 | `feat/polish-glb-export` | `b73f0d2` | 已合入 `main` | `ais/export/glb.py`（纯 stdlib 写入器）+ `ais/api_export.py`：真实 STEP（build123d `tessellate`，默认 0.05 mm / 0.15 rad）与真实 STL（trimesh）→ 规范 `.glb`（12 字节头、JSON/BIN chunk 4 字节对齐、POSITION 精确 float32 min/max、索引去重、UNSIGNED_SHORT/INT）；默认 `unit_scale=0.001`（mm→m）、`up_axis` Z/Y（det=+1）；6 个 PBR 材质预设；`POST /api/v2/export/glb`（`step_path`/`stl_path`/`project_id+version`/`fixture=P01..P10`，路径与白名单校验，`?meta=1` 摘要，`X-AIS-GLB-*` 头）；坏输入结构化 `GlbExportError`，绝不输出假几何 | 20 | 1443 passed, 5 skipped（收集 1448） | `53155128266` · 3/3 success · `1419 passed, 35 skipped` |
| **B3** | 10 个参数化模板 + 工程规则知识库 | `feat/polish-templates-kb` | `5029e26` | 已合入 `main` | `ais/templates/`：**10 个**参数化零件模板（`shaft_stepped` 阶梯轴 / `bushing_flanged` 带法兰衬套 / `spacer_standoff` 六角隔离柱 / `u_bracket` U 型支架 / `enclosure_box` 带盖盒体 / `ribbed_gusset_plate` 带加强筋安装板 / `pulley_grooved` V 槽带轮 / `t_slot_block` T 型槽滑块 / `heatsink_fin_base` 散热片底座 / `bearing_housing_pillow` 轴承座枕座），每个带参数表（边界/单位/默认值）、跨参数约束、工艺标签，build123d 真建模 + 解析公式对账（偏差超限结构化报错 `GEOMETRY_ANALYTIC_MISMATCH`），可导出 STEP/STL；`ais/engineering/knowledge_base.py`：**34 条**工程规则（FDM 10 / CNC 9 / 钣金 8 / 装配与配合 7；info 15 / warn 15 / critical 4；其中 26 条可机检）；`GET /api/v2/templates`、`GET /api/v2/templates/{id}`、`GET /api/v2/knowledge-base/rules`、`POST /api/v2/knowledge-base/check` | 72 | 1521 passed, 5 skipped（收集 1526） | `53159129040` · 3/3 success · `1491 passed, 35 skipped` |
| **B4** | 动画 / 渲染 / Blender 导出框架 | `feat/polish-render-blender` | `6b3db15` | 已合入 `main` | `ais/render/`：`scene.py`（Pydantic 严格场景契约：相机/灯光/渲染设置/资产/场景 + `make_studio_scene` 三点布光棚拍、`make_turntable_scene` 转台预设）；`animation.py`（关键帧 + 4 种缓动 + `turntable_animation` / `exploded_view_animation` / `camera_orbit_animation`，确定性采样、首尾闭环）；`probe.py`（只读 Blender 探测，最低 4.2；本机实测 `available=false, reasons=["blender_not_found"]`）；`blender_export.py`（可 `ast.parse` 的 bpy 脚本 + 字节确定性 dry-run 工程包 zip，含场景清单/SHA-256/资产）；`ais/api_render.py`：`GET /api/v2/render/status`、`POST /api/v2/render/plan`（dry-run）、`POST /api/v2/render/export-bundle`（`X-AIS-Render-Executed: false`）、`POST /api/v2/render/execute`（默认 403 `RENDER_DISABLED`；无 Blender 503；mock 有 Blender 仍 501 `RENDER_EXECUTION_NOT_IMPLEMENTED`，永不 `executed=true`） | 44 | 1565 passed, 5 skipped（收集 1570） | `53163884418` · 3/3 success · `1535 passed, 35 skipped` |
| **B5** | 工程顾问 3 项 unavailable 补齐 | `feat/polish-advisor-gaps` | `7f6a324` | 已合入 `main` | ① `interference_check`：`/api/v2/engineering/analyze` 支持 `mating_parts`（白名单产物或受控路径），真实联动 `ais.assembly.interference`（AABB 预筛 + OCCT B-rep），返回干涉/接触/间隙计数与穿透深度、重叠体积；缺配对件/STL-only/坏 STEP 诚实 `unavailable` + 机器可读 `reason`；② `cost_estimate`：`ais/engineering/cost_estimator.py` 纯 stdlib FDM/CNC 参数化参考估算（min/mid/max + 分项 breakdown + 公式），强制 `is_estimate=true`、`is_price_quote=false`、免责声明「公开经验参考估算，非实时商业报价」；批量 `quantity` 摊薄一次性费用；③ `fea_stress`：`ais/engineering/stress.py` 只读探测 ccx/Elmer/GetDP（本机实测 `fea_solver_not_installed`），显式 `load_case` 时用经典闭式公式（悬臂梁/简支梁/单轴拉压）算名义应力、挠度、安全系数，标 `status="analytical_estimate"`，不输出假网格/假云图；端点 `POST /api/v2/engineering/cost-estimate`、`POST /api/v2/engineering/analytical-stress`、`GET /api/v2/engineering/fea-status` | 52 | 1617 passed, 5 skipped（收集 1622） | `53238695940` · 3/3 success · `1587 passed, 35 skipped` |
| **B6** | 多方案对比深化 | `feat/polish-variant-compare-deep` | `7ebb207` | 已合入 `main` | `ais/engineering/variant_compare_deep.py`：同零件多方案并排 + 统一指标口径（体积/表面积/包围盒/质量/工艺/DFM/成本/解析应力/干涉，13 项计分指标）；诚实覆盖率（如 `7/13`、权重归一化）与 `common_score`（可用集合不一致时只用共同指标公平排名，`unavailable` 不当 0 分）；帕累托前沿（`is_pareto_optimal` / `dominated_by`）+ `delta_vs_baseline` + 可解释推荐 + JSON/Markdown 导出；硬校验不同 `quantity`/`process`/单位拒绝混排；`POST /api/v2/variants/compare-matrix`（旧 `/compare`、`/{id}/edit`、`/rollback`、`GET /{id}` 契约不变） | 34 | 1651 passed, 5 skipped（收集 1656） | `53242383153` · 3/3 success · `1621 passed, 35 skipped` |
| **B7** | 1D/RSS 公差尺寸链栈 + 3 件装配体端到端串联 | `feat/polish-assembly-tolerance` | `dca70c8` | 已合入 `main` | `ais/assembly/tolerance.py`：`ToleranceDimension`（非对称公差、sign、normal/uniform/custom、cpk，非法输入结构化 `ToleranceInputError`）；`analyze_tolerance_stack` 输出 Worst-Case 区间 + RSS 区间（含偏心偏移 `eccentric_offset_mm`）、贡献度（合计 100%）、目标判定、`estimated_out_of_spec_ppm`（独立正态假设的统计参考）；ISO 286 常用孔轴配合表 **15 条**（H7/g6、H7/h6、H7/k6、H7/p6、H8/f7 × 3 个直径段，`source_note` 标注离线整理未联网复核）；`ais/assembly/demo_pipeline.py`：一条命令串联 3 件同轴装配（轴承座 `bearing_housing_pillow` Ø20.02 + 法兰衬套 `bushing_flanged` Ø20.00/Ø12.00 + 阶梯轴 `shaft_stepped` Ø11.98）→ 真 STEP → 干涉（0 interference / 2 contact / 1 clear）→ BOM（3 行 complete，总重 740.6622 g）→ 2 条公差链（均 WC 失败、RSS 通过；PPM 1413.91 / 793.94）→ 棚拍 + 爆炸图轨迹 + 确定性 Blender dry-run 包（55,590 B）→ 3 个真实 GLB（合计 189,688 B）；端点 `POST /api/v2/assembly/tolerance-stack`、`GET /api/v2/assembly/iso-fits` | 100 | 1751 passed, 5 skipped（收集 1756） | `53244408974` · 3/3 success · `1720 passed, 36 skipped` |
| **B8** | Web UI 全挂载 B2–B7 新后端（⑧–⑪ 四个新 tab）+ 真无头 Chromium E2E | `feat/polish-b8-webui-e2e` | `a706e2f` | 已合入 `main` | 保留原 7 个 tab 零回归，新增 4 个 tab：⑧ 模板与知识库（10 模板 + 34 规则与 severity 过滤）、⑨ 工程估算与对比（FDM/CNC 成本参考估算、`fea_solver_not_installed` 横幅 + 一阶解析应力、`compare-matrix` 帕累托徽章与 `honesty_note`）、⑩ 公差与配合（15 条 ISO 配合 + 可增删行的尺寸链栈求解 WC/RSS/贡献度/PPM）、⑪ 渲染 / Blender & GLB（`blender_not_found` 红色横幅 + 执行按钮永久 `disabled` + dry-run 计划 / 工程包 `.zip` / GLB 下载）；总计 **11 个 tab**。新增 `scripts/verify_b8_webui_e2e.py`（真无头 Chromium）：**210/210 checks OK**、0 console/page/失败请求、0 外部请求、390px 移动宽 11 个 tab 横向溢出 0 px，5 张截图 + `e2e-report.json` 存 `downloads/b8-webui-e2e/`；新增 `tests/unit/test_b8_webui_panels.py` 9 项；全量 pytest **1760 passed, 5 skipped, 0 failed**（收集 1765） | 9 | 1760 passed, 5 skipped（收集 1765） | `53247453738` · 3/3 success · `1728 passed, 37 skipped`；FreeCAD A3 `10/10`；Windows `27 passed, 1 skipped` + `10/10` + `20/20` |

**B 期合计新增单测**：6 + 20 + 72 + 44 + 52 + 34 + 100 + 9 = **337 项**。

> 注：B8 只改了 `ais/web/index.html`、`ais/web/phase_panels.js`、`ais/web/styles.css`、`docs/PROGRESS.md`、`scripts/verify_b8_webui_e2e.py`、`scripts/verify_phase4_webui_e2e.py`、`tests/unit/test_b8_webui_panels.py`、`tests/unit/test_phase4_bridge_bundle_and_webui.py`（8 文件，+2628/−3）；零新依赖、零 CDN、零外部字体、零外部请求。

---

## 3. 主干 CI 快照（GitHub Actions）

### 3.1 收官基线 → B8（每次推 `main` 跑 3 个 job）

| main 提交 | 主题 | CI run | 结论 | ubuntu-latest pytest |
|---|---|---|---|---|
| `a6153b2` | Phase 1→5 收官总览文档 | `53147601875` | success 3/3 | 1393 passed, 35 skipped |
| `efca194` | B1 A3 排版 polish | `53152136602` | success 3/3 | 1399 passed, 35 skipped |
| `b73f0d2` | B2 GLB 导出 | `53155128266` | success 3/3 | 1419 passed, 35 skipped |
| `5029e26` | B3 10 模板 + 34 规则 | `53159129040` | success 3/3 | 1491 passed, 35 skipped |
| `6b3db15` | B4 动画/渲染/Blender 框架 | `53163884418` | success 3/3 | 1535 passed, 35 skipped |
| `7f6a324` | B5 工程顾问 3 项补齐 | `53238695940` | success 3/3 | 1587 passed, 35 skipped |
| `7ebb207` | B6 多方案对比深化 | `53242383153` | success 3/3 | 1621 passed, 35 skipped |
| `dca70c8` | B7 公差尺寸链 + 3 件装配体串联 | `53244408974` | success 3/3 | 1720 passed, 36 skipped |
| `a706e2f` | B8 Web UI 全挂载 ⑧–⑪ + 真无头 Chromium E2E | `53247453738` | success 3/3 | 1728 passed, 37 skipped |

- 3 个 job 分别为：① `pytest + PartSpec schema + license scan (ubuntu-latest)`、② `FreeCAD A3 reconciliation (pinned 26.3 AppImage, offscreen)`、③ `Windows AppContainer + Job Object spike / 真 Windows 建模 (windows-latest)`，上表 **9 次 run 全部 3/3 success**。
- **B8 (`a706e2f`)**：已合入 `main`，CI run `53247453738` 3/3 success —— ubuntu-latest **1,728 passed, 37 skipped, 0 failed**；FreeCAD A3 **10/10**；Windows job **27 passed, 1 skipped** + 公开 10 件 **10/10** + 改参 **20/20**。
- 更早的 Phase 1 → Phase 5 第四棒 14 次主干 run 全 3/3 success 的明细见 `docs/PHASE1_TO_5_CLOSEOUT.md` §1.2。

### 3.2 口径备注

1. **本地 vs CI skipped**：本地 5 个 skipped 均为 `test_windows_sandbox.py` 的 Windows runner-only 项；CI ubuntu job 为 35/36/37 skipped（B8 为 37），多出的 ~30 项来自 CI 环境缺少公开图纸夹具 / persisted fixture predictions JSON 时的自动 skip。两边 `passed` 数不能直接相减比较。
2. **本地 `main` 指针**：各棒以 `git push origin <sha>:refs/heads/main` 快进 `origin/main`，本地 `main` 分支指针未切换更新；以 `origin/main` 为准（现为 `a706e2f`）。
3. **测试计数来源**：本地全量数以各棒 `docs/PROGRESS.md` 记录的当时全量 pytest 为准；CI 数取自各 run 的 ubuntu job 实测日志汇总行。

---

## 4. 诚实边界总表

### 4.1 ✅ 已落地可运行（真实计算 / 真实产物）

| 能力 | 证据 / 入口 |
|---|---|
| build123d 0.15 + OCCT 真建模、C1–C5 硬门禁、STEP/STL 导出 | Phase 1 主线；`ais doctor` / `ais serve` |
| A3 工程图 SVG（三视图 + 尺寸 + 标题栏，标准比例防重叠） | B1；`POST /api/v2/drawing/svg`、tab ⑤ |
| GLB（glTF 2.0 Binary）真 STEP/STL 导出 | B2；`POST /api/v2/export/glb`、tab ⑪ |
| 10 个参数化模板真建模 + STEP/STL；34 条工程规则（26 条可机检） | B3；`/api/v2/templates*`、`/api/v2/knowledge-base/*`、tab ⑧ |
| 场景/动画数学与确定性 Blender 导出包（bpy 脚本可 `ast.parse`） | B4；`/api/v2/render/plan`、`/export-bundle`、tab ⑪ |
| 真实 B-rep 干涉检查联动（`mating_parts`） | B5；`POST /api/v2/engineering/analyze` |
| 多方案对比矩阵（统一口径、覆盖率、`common_score`、帕累托前沿） | B6；`POST /api/v2/variants/compare-matrix`、tab ⑨ |
| 1D/RSS 公差尺寸链栈 + ISO 286 配合表查询 | B7；`POST /api/v2/assembly/tolerance-stack`、`GET /api/v2/assembly/iso-fits`、tab ⑩ |
| 3 件装配体端到端串联（STEP → 干涉 → BOM → 公差 → 爆炸图轨迹/Blender 包 → GLB） | B7；`python -m ais.assembly.demo_pipeline` |
| Web UI 11 个 tab + 无头 Chromium E2E（真浏览器断言 DOM 计算值） | B8；`scripts/verify_b8_webui_e2e.py` |
| 装配干涉（`CONTACT_TOLERANCE_MM = 0.05`）、BOM（JSON/CSV）、CAD 桥接 dry-run 计划/脚本包 | Phase 3/4 |
| 云端纯契约库 `ais/cloud/` 8 模块（纯 stdlib 内存参考实现） | Phase 5；未接 `ais/server.py` |

### 4.2 🟡 dry-run / 参考估算（有明确标注，不能当真实结果）

| 项 | 实际性质 | 强制标注 / 行为 |
|---|---|---|
| 成本估算（FDM/CNC） | 参数化参考模型估算，**不是**实时商业报价 | `is_estimate=true`、`is_price_quote=false`、`basis="parametric_reference_model"`、免责声明「公开经验参考估算，非实时商业报价，实际价格以加工厂核价为准」；tab ⑨ 常驻提示 |
| 解析应力 | 材料力学一阶闭式公式参考，**未执行 3D 有限元网格求解** | `status="analytical_estimate"`、`solver="analytical_beam_theory"`，不输出假网格/假云图 |
| Blender 渲染 | dry-run 工程包（场景清单 + bpy 脚本 + 资产），**未在真机 Blender 运行** | `dry_run=true, executed=false, has_rendered_output=false`，`X-AIS-Render-Executed: false`；`/render/execute` 默认 403，无 Blender 503，mock 仍 501 |
| SolidWorks / AutoCAD 桥接 | 只有探测 + dry-run VBA/Python/`.scr` 脚本草案与 `.zip` 导出 | `/api/v2/bridge/execute` 默认 403 `BRIDGE_DISABLED`；无成功路径 |
| ISO 286 配合表 | 公开常用参考值，离线整理**未联网复核** | 每条带 `source_note`；未知配合 404 `UNKNOWN_FIT`、越界直径 422 `DIAMETER_OUT_OF_RANGE` |
| 公差 PPM | 基于独立正态假设的统计参考估算 | 响应显式标注假设与来源；WC/RSS 为纯数学计算 |
| FEA 求解器探测 | 只读 `shutil.which` 探测（ccx/Elmer/GetDP） | 本机 `available=false, reasons=["fea_solver_not_installed"]`，`fea_executed=false` |
| 工程规则知识库 | 工程经验参考值（离线整理，未联网复核） | 每条带 `source_note`（以加工厂能力与标准原文为准） |

### 4.3 ⛔ 未完成 / 仍需真机或用户拍板

| 项 | 当前状态 | 证据 | 要往前走需要什么 |
|---|---|---|---|
| **Windows 真机装机验收** | **未执行** | Windows 真建模证据仅来自 GitHub Actions `windows-latest` runner；v3 统一成品包已构建并在 Linux 冒烟全过（105 文件），`START_WINDOWS.bat` 只做静态审阅；宝宝拍板先留着暂不装 | 用户拍板允许在 Windows 电脑装机（装依赖需联网）+ 本地 `.env` 配视觉 Key；后续可按最新 `main` 打 v4 包 |
| **SolidWorks / AutoCAD 真机 COM 桥接** | **未接通** | `/api/v2/bridge/execute` 默认 403 `BRIDGE_DISABLED`；`batch_script` 恒 403 `SCRIPT_EXECUTION_DISABLED`；`/bridge/plan` 只做文件存在性 + 文件头签名检查（`geometry_verified=false`） | 用户 Windows 电脑安装 `pywin32` + 点头开启桥接实验开关；逐项替换脚本占位符真机联调 |
| **真 FEA 求解器** | **未安装 / 未执行** | `GET /api/v2/engineering/fea-status` → `available=false, reasons=["fea_solver_not_installed"]`；顾问 `fea_stress` 仅一阶解析公式 | 安装 ccx / ElmerSolver / GetDP 等求解器并接入网格求解（需用户批准装依赖）；当前仅解析参考 |
| **真实商业报价** | **未接入** | 成本估算恒标 `is_estimate=true` / `is_price_quote=false` + 免责声明；无任何供应商/工厂报价接口 | 接入真实报价源（工厂/供应商 API 或人工核价），并明确数据与商业条款 |
| **Blender 真机渲染** | **未执行** | `GET /api/v2/render/status` → `available=false, reasons=["blender_not_found"]`；`/render/execute` 永久 fail-closed；无任何渲染图像/视频产物 | 安装 Blender ≥ 4.2 + 用户批准开启执行开关 `AIS_RENDER_EXECUTION_ENABLED=1`；当前仅 dry-run 工程包 |
| **真上云与域名/费用/账号** | **未执行** | `ais/cloud/` 为纯 stdlib 内存参考契约（8 模块），未接 `ais/server.py`；无域名、线上服务器、Postgres/Redis/对象存储、多用户登录、真实计费；`docs/PHASE5_CONTRACT_FREEZE.md` 16 项上云前置全部「未执行 / 待用户批准」 | 用户逐项批准/提供 16 项前置（域名/DNS、云账号与 Region、预算与付款、TLS/KMS、数据库/队列/对象存储、LLM/VLM Key、沙箱宿主、SSO、合规、备份、监控、接线评审、渗透测试等） |
| **GitHub 公开↔私有切换** | **未执行（用户决定保留现状）** | 仓库当前为 Public（`defaultBranchRef = main`）；2027-01-01 结论：云端 Phase 1→5 收完前先保持公开（保免费 CI 额度），是否切 Private 由用户拍板 | 用户拍板切换时点与范围（切 Private 后 Actions 免费额度、公开可复现性都会变化） |
| Windows 沙箱档位 | 非 AppContainer | Windows 后端是 `python -I -B` + Win32 Job Object class 9 + `sys.addaudithook`（Python 层纵深防御，不是内核边界）；AppContainer 仅是 CI spike 脚本 | 如需内核级隔离需另立项接入 AppContainer |
| 图纸 VLM 准确率 | 有限 | `vlm-part-spec-v2-v4` 10 图回归：首轮直通 5/10、1 轮合并修复后 5/10、blocking 0/10；4 张 `ready=false` 需用户逐条澄清才能建模 | 真实 VLM 能力提升 / 更多夹具与人工复核 |
| **B8 推合** | **已合入** | `a706e2f` 已非 force 快进推合 `main`，CI run `53247453738` 3/3 success（ubuntu `1,728 passed, 37 skipped`；FreeCAD A3 `10/10`；Windows `27 passed, 1 skipped` + `10/10` + `20/20`） | 无需进一步动作（神里绫华 `#559` 批准后由小唐12 推合） |

---

## 5. 快速体验指南

### 5.1 环境

- Python 3.12（实测 3.12.16），依赖见 `pyproject.toml`；本仓已装 `build123d 0.15.0`、`nanocct 8.0.2.2`、`trimesh`、`fastapi`、`pydantic`、`pytest` 等（完整清单见 `pyproject.toml` 与 `THIRD_PARTY_NOTICES.md`）。
- 服务默认只绑 `127.0.0.1`，零 CDN / 零外部字体 / 零外部请求，可完全离线体验（Live VLM 默认 `replay` 零外呼）。

### 5.2 关键 CLI 命令

```bash
# 1) 一条命令跑通 B7 全链路：3 件装配体 → STEP → 干涉 → BOM → 公差链 → Blender dry-run 包 → GLB
python -m ais.assembly.demo_pipeline --output-dir ./demo_out
#    产出：housing_pillow / flange_bushing / stepped_shaft 的 .step 与 .glb、bom.json / bom.csv、
#          b7_assembly_blender_bundle.zip（dry-run）、report.json（all_passed=true）

# 2) 启动本地后端 + Web UI（11 个 tab），浏览器打开 http://127.0.0.1:8000/
ais serve --host 127.0.0.1 --port 8000
#    等价：python -m ais.cli serve --port 8000
#    API 文档：http://127.0.0.1:8000/api/docs

# 3) 环境自检（引擎 / 双大脑 / 沙箱四要素 / 审批红线）
ais doctor

# 4) 真实无头 Chromium E2E 验收（B8 面板 + 原有 7 tab）
python scripts/verify_b8_webui_e2e.py --out-dir downloads/b8-webui-e2e
#    输出 210/210 checks、0 console/page/失败/外部请求、5 张截图与 e2e-report.json

# 5) 受文档影响的定向测试
python -m pytest tests/unit/test_phase5_conformance_and_freeze.py \
                 tests/unit/test_checks_box_envelope.py \
                 tests/unit/test_b8_webui_panels.py -q
```

### 5.3 Web UI 11 个 tab（`ais serve`）

| # | 页签名称 | `data-tab` | 主要能力 | 来源 |
|---|---|---|---|---|
| ① | 建模工作台 | `workbench` | 项目/生成/确认/改参/版本与检查表 | Phase 1 |
| ② | 工程顾问 | `advisor` | 材料、几何分析、干涉（可带 `mating_parts`）、成本参考估算、解析应力 | Phase 2 + B5 |
| ③ | 多方案对比 | `compare` | 变体对比、打分、回退 | Phase 2 |
| ④ | 装配干涉检查 | `interference` | B-rep 干涉 / 接触 / 间隙 | Phase 3 |
| ⑤ | 二维工程图 SVG | `drawing-svg` | A3 三视图 + 尺寸 + 标题栏（B1 排版） | Phase 3 + B1 |
| ⑥ | BOM 物料清单 | `bom` | JSON / CSV 导出 | Phase 3 |
| ⑦ | CAD 桥接 | `bridge` | 诚实探测 + dry-run 计划 + 脚本包 `.zip`（执行按钮禁用） | Phase 4 |
| ⑧ | 模板与知识库 | `templates` | 10 个模板 + 34 条规则（FDM/CNC/钣金/装配过滤） | B3 + B8 |
| ⑨ | 工程估算与对比 | `estimate` | FDM/CNC 参考成本、`fea_solver_not_installed` + 一阶解析应力、`compare-matrix` 帕累托 | B5/B6 + B8 |
| ⑩ | 公差与配合 | `tolerance` | 15 条 ISO 286 配合 + 尺寸链栈（WC/RSS/贡献度/PPM） | B7 + B8 |
| ⑪ | 渲染 / Blender & GLB | `render` | Blender 不可用横幅（执行按钮永久禁用）、dry-run 计划/工程包、GLB 导出 | B2/B4 + B8 |

---

## 6. 主要 API 路由清单（已挂载 `/api/v2/*`，共 33 条）

> 以下为 `ais.server.create_app()` 实际挂载（OpenAPI 可查，`GET /api/docs`）。`ais/api_v2_contract.py` 的 `/api/v2/contract` 与 `/api/v2/sessions*` 属于独立契约草案应用 `create_v2_contract_app()`，**未挂载**到 `ais/server.py`。

| 分组 | 方法与路径 | 说明 |
|---|---|---|
| 图纸 intake | `GET /api/v2/drawing/contract` | 图纸 intake 契约说明 |
| | `POST /api/v2/drawing/extract` | 从图纸提取（replay/mock 默认零外呼） |
| | `POST /api/v2/drawing/clarify` | 澄清问答 |
| | `GET /api/v2/drawing/sessions/{session_id}` | 会话状态 |
| 工程顾问 | `GET /api/v2/engineering/materials` | 9 种材料库 |
| | `GET /api/v2/engineering/fea-status` | FEA 求解器诚实探测 |
| | `POST /api/v2/engineering/analyze` | 几何/DFM 分析（可带 `mating_parts`、`load_case` 等） |
| | `POST /api/v2/engineering/cost-estimate` | FDM/CNC 参数化参考成本估算 |
| | `POST /api/v2/engineering/analytical-stress` | 一阶解析应力参考 |
| 多方案对比 | `GET /api/v2/variants/families` | 可对比变体族 |
| | `POST /api/v2/variants/compare` | 旧版对比（契约不变） |
| | `POST /api/v2/variants/compare-matrix` | 深化对比矩阵（B6） |
| | `POST /api/v2/variants/{workspace_id}/edit` | 变体改参 |
| | `POST /api/v2/variants/{workspace_id}/rollback` | 一键回退 |
| | `GET /api/v2/variants/{workspace_id}` | 工作区状态 |
| 装配 / 工程图 / BOM | `POST /api/v2/assembly/interference` | B-rep 干涉检查 |
| | `POST /api/v2/assembly/bom` | BOM（JSON/CSV） |
| | `POST /api/v2/assembly/tolerance-stack` | 1D/RSS 公差尺寸链（B7） |
| | `GET /api/v2/assembly/iso-fits` | ISO 286 配合表查询（B7） |
| | `POST /api/v2/drawing/svg` | A3 工程图 SVG（B1 排版） |
| CAD 桥接 | `GET /api/v2/bridge/status` | 诚实探测 |
| | `POST /api/v2/bridge/plan` | dry-run 计划 |
| | `POST /api/v2/bridge/export-bundle` | dry-run 脚本包 `.zip` |
| | `POST /api/v2/bridge/execute` | 默认 403 `BRIDGE_DISABLED` |
| 导出 | `POST /api/v2/export/glb` | STEP/STL → GLB（B2） |
| 模板与知识库 | `GET /api/v2/templates` | 10 个参数化模板列表（B3） |
| | `GET /api/v2/templates/{template_id}` | 模板参数 schema / 约束 / 默认值试算 |
| | `GET /api/v2/knowledge-base/rules` | 34 条规则（类别/severity/关键词过滤） |
| | `POST /api/v2/knowledge-base/check` | 指标机检 |
| 渲染 / Blender | `GET /api/v2/render/status` | Blender 诚实探测 |
| | `POST /api/v2/render/plan` | dry-run 场景计划与脚本预览 |
| | `POST /api/v2/render/export-bundle` | 确定性 dry-run 工程包 `.zip` |
| | `POST /api/v2/render/execute` | 默认 403 `RENDER_DISABLED`（fail-closed） |

**v1 基础路由（仍在）**：`GET /api/health`、`GET/POST /api/projects`、`GET /api/projects/{pid}`、`GET /api/projects/{pid}/versions`、`GET /api/projects/{pid}/versions/{version}`、`POST /api/projects/{pid}/generate|confirm|params`、`GET /api/projects/{pid}/versions/{version}/artifacts/{kind}`、`GET /api/approvals`。

---

## 7. 复现校验（只读）

```bash
python docs/schema/validate.py                          # PartSpec/cloud_contract 等 Schema 自测 → 全部通过 rc=0
python scripts/license_scan.py --quiet                  # 许可证扫描 → rc=0
python scripts/audit_m3_v4_prompts.py --verify-lock     # prompt 锁核验 → ok=true
python -m pytest tests/unit/test_phase5_conformance_and_freeze.py \
                 tests/unit/test_checks_box_envelope.py \
                 tests/unit/test_b8_webui_panels.py -q  # 受 PROGRESS.md/文档影响的定向测试
```

本轮（B 第九棒）另做全仓只读零泄漏终审：对 `git ls-files` 全部 287 个受跟踪文件按常见云厂商 API Key、Google API Key、GitHub 个人令牌、PEM 私钥块、Slack 令牌等六类密钥模式扫描（扫描模式字面量不写入文档，避免自身触发守卫），命中项全部位于 `tests/unit/` 的测试守卫字面量或文档 URL 文本误报，**零真实密钥/token**；`docs/PROGRESS.md` 历史遗留的本机绝对路径已在本次一并清除；密钥扫描 **30 处命中经逐项核实真实风险 0**。历史路径口径：全仓早期历史证据文档、demo README 与脚本默认夹具路径中的 `/workspace/...` 均属通用容器/沙盒路径（零真实个人主机目录）；`tests/unit/test_drawing_cjk_font_probe.py` 的 mock `HOME` 路径已同步脱敏为 `/home/testuser`。逐项分类见本次收官回报与任务记录。

---

## 8. 本轮（B 第九棒）改动清单

| 文件 | 改动 |
|---|---|
| `docs/OPTION_B_CLOSEOUT.md` | **新增**：本收官总览 v2（Phase 1→5 基线 + B1–B8 矩阵 + CI 快照 + 诚实边界总表 + 快速体验指南 + `/api/v2/*` 路由清单 + 复现校验） |
| `docs/PROGRESS.md` | B1–B7 顶部条目的「本地提交，未推送、未合 `main`」修正为「已合入 `main`（CI 3/3 全绿，run `<id>`）」；同期 Phase 5 第一～四棒与主线收官文档条目同步按真实 CI run 修正；标题日期更新为 2027-01-02；清除全文历史遗留的本机绝对路径（改为「工作区下载目录 / 本地临时目录」等描述，不删历史事实）；B8 条目在 `#559` 收尾中更新为「已合入 `main`（CI 3/3 全绿，run `53247453738`）」 |
| `tests/unit/test_drawing_cjk_font_probe.py` | `#559` 收尾：仅 2 行 mock 路径脱敏（第 288 行 `HOME` 改 `/home/testuser`、第 291 行断言改 `/home/testuser/.fonts`，`/home/someone/...` 保留不动；无行为变化） |

- 零业务代码改动：`git diff a706e2f..HEAD --stat` 仅含 `docs/OPTION_B_CLOSEOUT.md`、`docs/PROGRESS.md` 与 `tests/unit/test_drawing_cjk_font_probe.py`（后者仅 2 行 mock 路径脱敏）。
- 11 个受保护文件（`ais/llm/prompts.py`、`ais/checks/assertions.py`、三份 `prompt_lock.m3_v*.json`、`.github/workflows/ci.yml`、三份 `cloud_contract.v1*.schema.json`、`pyproject.toml`、`ais/assembly/drawing_svg.py`）与 `ais/server.py` 相对 `a706e2f` 均 **0 字节**。
