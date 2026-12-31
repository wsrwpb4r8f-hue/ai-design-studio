# AI Design Studio — Phase 2 收口对照矩阵与下一阶段方案草案

> 日期：2026-12-31 凌晨（Asia/Shanghai）
> 分支：`feat/phase1-m5-prep-10parts`，HEAD `22509ab`（本地，未推送 GitHub）
> 依据：`docs/PROGRESS.md`、`git log --oneline -n 12`、本轮全量分段 pytest 原始日志（`/workspace/.scratch/pytest_round147_chunk{A,B,C,D,E}.log`）、`docs/schema/validate.py` 日志（`/workspace/.scratch/validate_round147.log`）、E2E 单测 verbose 复跑（`/workspace/.scratch/pytest_round147_e2e_verbose.log`）、`node --test` 直跑输出。
> 口径：**所有计数都是本轮实跑原始输出**；未实测的内容一律标「未实测 / 未接入 / 待拍板」，不写成已实现。

---

## 0. 本轮基线全量回归（原始计数，2026-12-31 凌晨）

**测试文件清单（26 个，`find tests -name 'test_*.py' | sort`，另含非 pytest 的 `tests/node/test_phase2c_app_mock.mjs` 由 `test_phase2c_node_mock.py` 调起）**：

```
tests/integration/test_phase2_e2e_deterministic.py      (7)
tests/unit/test_agent_orchestrator.py                   (13)
tests/unit/test_approval_gate.py                        (10)
tests/unit/test_build123d_adapter.py                    (10)
tests/unit/test_checks.py                               (13)
tests/unit/test_checks_box_envelope.py                  (12)
tests/unit/test_ci_and_scripts.py                       (11)
tests/unit/test_cli_doctor.py                           (2)
tests/unit/test_cli_m3m4.py                             (4)
tests/unit/test_drawing_2d_dxf.py                       (16)
tests/unit/test_drawing_cjk_font_probe.py               (28)
tests/unit/test_eval_runner.py                          (12)
tests/unit/test_llm_contract.py                         (15)
tests/unit/test_m3_v2_prompt_and_coaxial_bbox.py        (9)
tests/unit/test_param_edit_suite.py                     (4)
tests/unit/test_part_spec_v2_schema.py                  (79)
tests/unit/test_phase2c_demo_manifest.py                (15)
tests/unit/test_phase2c_node_mock.py                    (2 + node 子测试 8)
tests/unit/test_pipeline_reference_parts.py             (12)
tests/unit/test_public_10_parts.py                      (22)
tests/unit/test_sandbox.py                              (31)
tests/unit/test_server_api.py                           (11)
tests/unit/test_spec_schema.py                          (20)
tests/unit/test_spec_semantic.py                        (32)
tests/unit/test_v2_clarification_loop.py                (64)
tests/unit/test_v2_to_v1_downgrade.py                   (35)
```

**分段实跑（本沙盒单条 shell 命令上限 300 s；26 个文件拆 5 段、互不重叠、覆盖全部 489 项，计数相加——不是单次 `pytest -q` 进程汇总行）**：

| 段 | 文件数 | 包含文件 | 原始结果 | 耗时 |
|---|---:|---|---|---:|
| A | 11 | agent_orchestrator、approval_gate、checks、checks_box_envelope、ci_and_scripts、cli_doctor、cli_m3m4、eval_runner、llm_contract、spec_schema、spec_semantic | **144 passed, 0 failed, 0 skipped, 0 warnings** | 82.80 s |
| B | 2 | param_edit_suite、pipeline_reference_parts | **16 passed, 0 failed, 0 skipped, 0 warnings** | 108.51 s |
| C | 3 | part_spec_v2_schema、public_10_parts、integration/test_phase2_e2e_deterministic | **108 passed, 0 failed, 0 skipped, 0 warnings** | 49.31 s |
| D | 8 | build123d_adapter、drawing_2d_dxf、drawing_cjk_font_probe、m3_v2_prompt_and_coaxial_bbox、phase2c_demo_manifest、phase2c_node_mock、sandbox、server_api | **122 passed, 0 failed, 0 skipped, 2 warnings** | 51.07 s |
| E | 2 | v2_to_v1_downgrade、v2_clarification_loop | **99 passed, 0 failed, 0 skipped, 0 warnings** | 0.17 s |
| **合计** | **26** | 全部 489 项，无遗漏、无重叠 | **489 passed, 0 failed, 0 skipped, 2 warnings** | **291.86 s** |

- 两个 warning 与历史一致：`test_build123d_adapter.py::test_validate_rejects_bad_artifacts` 的 `trimesh` RuntimeWarning `invalid value encountered in divide`；`test_server_api` 的 `StarletteDeprecationWarning`（`fastapi/testclient.py` `httpx2` 未装，环境既有）。
- 附加复跑（不计入上表合计）：`pytest tests/integration/test_phase2_e2e_deterministic.py -q -s` → **7 passed in 9.69 s**（采集到 7 行 `E2E_STEP_REPORT` 结构化指标，见 §1 2a 行）；`/workspace/.tools/node22/bin/node --test tests/node/test_phase2c_app_mock.mjs` → **8 tests / 8 pass / 0 fail**（Node 22，零 npm 依赖）。
- **`docs/schema/validate.py`**：退出码 **0**，**27 个 `[PASS]`、0 个 `[FAIL]`**，末行「自测结果: 全部通过」。（仍是 `v1` 内置轻量校验器 `builtin-lightweight-2020-12-subset`；v2 不在 `validate.py` 内。）

### 三条硬局限（Phase 2 收口必须写死，不得对外模糊）

1. **真实 VLM / 图生 CAD 识别未接**：`dd2794a`（澄清回路）与 `22509ab`（7 步端到端链）均为**确定性 mock evidence**（手写 `mounting_plate_from_image.v2.json` + 确定性答复字符串），**不是视觉模型实测**；未调用任何真实 VLM / 外部 API；`ais/spec/v2_compat.py`、`ais/spec/v2_clarify.py` 均未接入 `ais/` Pipeline / Server / Web，`docs/schema/validate.py` 仍只验 v1。
2. **真实浏览器 WebGL / GPU 截图渲染未验**：`2d33cb2` 是 **Node 内存 mock `THREE`** 场景图测试（`tests/node/test_phase2c_app_mock.mjs` 加载真实 `demos/phase2c_assembly/app.js`，断言 `node.name` 驱动、限位、重置、零 `mesh.name` 读取），**不渲染像素、不是真实浏览器截图验收**；`22509ab` 的 Step 7 是 **GLB JSON chunk 读回**（`struct` + `json`），同样不是渲染；three.js 仍未 vendored，页面效果 / WebGL 帧率 / 鼠标交互 / `GLTFLoader` 实际加载表现均未实测。
3. **CJK 字体分发策略未定**：**O1 系统探测（仅依赖系统字体，零仓库体积） vs O2 可选下载包 / 随仓 vendor 一份 OFL TTF（8.4–17 MB） vs O3 随仓内置（或运行时子集化/下载）** 三选项**留宝宝拍板**（详见 `docs/PHASE2B_CJK_FONT_RESEARCH.md` §7.2）；本轮未下载、未安装任何字体，`ae44193` 的 `font_probe` 模块**未被 `export_2d.py` 导入**，默认导出行为不变（非 ASCII 标题仍回退 ASCII + warning）；SVG 仍转路径、无 `<text>` 节点。

---

## 1. Phase 2 收口对照矩阵

> 状态图例：✅ 已实测/读回实证；🟡 原型/模块已测但未接运行时或未达真实环境验收；⏳ 未验/待拍板。
> 「原始测试计数」为对应测试文件本轮实际通过数；一个测试文件被多个 commit 迭代时按最终计数并在备注里写增量。

### 2a — 图片输入 → PartSpec v2 → build123d（主线路线 A）

| 模块/子目标 | 对应 commit | 原始测试计数 | 读回/运行证据 | 状态 | 仍缺什么 / 真实局限 |
|---|---|---|---|---|---|
| PartSpec v2.0 Schema 草案 + S13–S16 原型语义校验 | `bd28112` | `tests/unit/test_part_spec_v2_schema.py` **79 passed** | `docs/schema/part_spec.v2.schema.json`（Draft 2020-12，`$id: urn:ai-design-studio:schema:part-spec:v2.0`，1082 行，全对象 `additionalProperties: false`，与 v1 共用 21 个 `$defs` 逐字节一致）+ 正例 `docs/schema/examples/mounting_plate_from_image.v2.json`；正反例 + v1 零回归 + 测试内原型 `v2_semantic_validate()`（S13 需非空 `evidence[]`；S14 `image_estimate` 必须带 `confidence` 0–1 + `evidence_ref` 命中；S15 critical 未确认必须 blocking open_question；S16 `bbox_norm` ∈[0,1] 且 x2>x1、y2>y1） | 🟡 Schema/原型已测 | 仅 Schema 草案 + 测试内原型校验；**v2 未接入 `ais/` 运行时**；`docs/schema/validate.py` 仍只验 v1（27/27 PASS 不含 v2）；无真实图片输入链路 |
| `evidence → v2 → v1` 降级 + 低置信度门禁 | `dbce35d` | `tests/unit/test_v2_to_v1_downgrade.py` **35 passed** | `ais/spec/v2_compat.py`（802 行纯函数原型）：`validate_v2_spec()` + `downgrade_v2_to_v1()` 三状态 `downgraded` / `needs_clarification`（`blocks_codegen=True` + 结构化 `clarification_questions`）/ `invalid_v2`；默认阈值 0.80 可配；正例 `dropped_v2_fields` 33 条 + 6 条「图生估算溯源」assumptions；v1 零回归（未改动 v1 `validate_spec` 通过） | 🟡 mock 原型已测 | 纯函数原型、**未接入 Pipeline/Server**；`image_estimate → source=user, confirmed=true` 是未改动 v1 S11 语义约束下的映射取舍，**不是用户实测**（原 `image_estimate/confidence/evidence_ref/estimate_note/estimated` 全保留在 `dropped_v2_fields` 与 assumptions）；无真实 VLM |
| 澄清回路 mock + 完整审计轨迹 + 含糊答复门禁 | `dd2794a` | `tests/unit/test_v2_clarification_loop.py` **64 passed** | `ais/spec/v2_clarify.py`（880 行）：`parse_user_clarification()`（明确数值「100 mm / 确认 100mm / 就是 100 / 改为 120 mm」或明确确认「confirm / 确认」→ `confirmed`；含糊措辞「差不多 / 大概 / 不确定 / 你看着办 / maybe / ? / 空串 / 多数字冲突 80 或 100 / 单位矛盾 100 cm」→ `ambiguous` + 拒绝原因）、`apply_clarification_reply()`（confirmed 才写回并保留原 image_estimate 溯源 + 追加澄清 assumption + open_question 置 resolved；ambiguous → `ambiguous_blocked` 保持 open+blocking；超 min/max 或非正约束 → `rejected` 不写回；深拷贝不就地改入参）、`run_mock_clarification_session()` 多轮累计 `audit_log`；模块 docstring 与测试首行均声明 **mock 确定性单测、非真实 VLM/NLU** | 🟡 mock 原型已测 | 答复解析是**规则/关键词级确定性原型，不是自然语言理解**；未接入运行时/Web 上传与确认 UI；无真实 VLM / 真实用户交互；含糊答复策略保守（宁可不确认） |
| **7 步端到端确定性链**（v2 → 澄清 → v1 → 建模 → C1–C5 → DXF → GLB） | `22509ab` | `tests/integration/test_phase2_e2e_deterministic.py` **7 passed**（单独 `-q -s` 复跑 9.69 s） | 7 行 `E2E_STEP_REPORT` 实测：**Step1** length `confidence=0.45`/`confirmed=false`/Q1 open blocking → `needs_clarification`、`blocks_codegen=true`、`v1_spec_present=false`；**Step2** 含糊「差不多 100 吧」→ `ambiguous_blocked`、`audit_entries=1`、仍 open+blocking；**Step3**「确认，改为 120 mm」→ `downgraded`、`v1_length=120`、`v1_length_source=user`、未改动 v1 `validate_spec` 0 错误、`dropped_v2_fields_count=34`、两轮 audit `[[1, ambiguous_blocked], [2, confirmed]]`；**Step4** 沙箱 + build123d 0.15.0 真实建模 `llm_calls=0`、STEP 46,260 B、STL 64,684 B、bbox `[120.0, 60.0, 8.0]`、体积 56,523.5398 mm³；**Step5** C1–C4 `pass`、C5 `not_applicable`、C5-approx `warning`、C3 max delta `0.0 mm`、孔数 4；**Step6** DXF 5 个 `DIMENSION` 实测 `[120.0, 60.0, 8.0, 6.0, 10.0]`（含 120.0000）、`HATCH=1`（ANSI31 / 45° / 3.175 mm / 净面积 480.0 mm²）、`TEXT=7` + `MTEXT=1`、DXF 365,353 B；**Step7** GLB 104,736 B、`animations=0`、`node_names=["mounting_plate"]` 唯一、`mesh_count=1` | ✅ 确定性链已实测 | **全程确定性 mock evidence，非真实 VLM**；GLB 仅 JSON chunk 读回（非浏览器/GPU 渲染）；样例产物只写 `/workspace/.scratch/phase2-e2e-chain/`（不入库） |

### 2b — 2D 工程图导出（DXF / SVG / PDF）

| 模块/子目标 | 对应 commit | 原始测试计数 | 读回/运行证据 | 状态 | 仍缺什么 / 真实局限 |
|---|---|---|---|---|---|
| 2D DXF 原型：四视图 + 中 YZ 剖面 + 真实 `DIMENSION`/`TEXT`/`MTEXT` | `9520fb3` | `tests/unit/test_drawing_2d_dxf.py` **16 passed**（`9520fb3` 初版 13 项，`9b70978` 后 16 项） | `ais/drawing/export_2d.py`（1034 行）：build123d 原生投影 front/top/right/iso + 剖面 → A3/A4/A2 横向图框（第一角 GB/T 默认 / 第三角 ASME 可选，1:1）→ `ExportDXF`（AC1027、`$INSUNITS=4` mm）→ ezdxf 补真 `DIMENSION` 层（5 个：length/width/thickness/hole_inset 线性 + hole_diameter 直径，`get_measurement()` 实测误差 0）与 `TEXT`/`MTEXT` 标题栏、视图标注层；P01 第一角样例 `LINE 1057 / SPLINE 164 / ARC 4 / CIRCLE 4 / ELLIPSE 18 / DIMENSION 5 / MTEXT 1 / TEXT 7`，7 个规范图层均有实体 | ✅ 已实测（原型） | 仅 P01 `mounting_plate` 可从 spec 字典建模（其余走 `part=` 传 build123d 实体）；剖面固定中 YZ 平面；SVG 文字转路径、**无 `<text>` 节点**（不可检索/编辑）；样例产物只在 `/workspace/.scratch/phase2b-proto/`（不入库） |
| 真实 `ANSI31` `HATCH` 剖面线 + CJK 字体纯调研 | `9b70978` | 同 `test_drawing_2d_dxf.py` **16 passed**（+3） | 剖面改落真实 `HATCH` 实体（层 `HATCH`、`pattern_name=ANSI31`、`solid_fill=0`、45°、ISO 节距 3.175 mm、`hatch_style=0`、EXTERNAL 边界）；P01 读回 `len(msp.query("HATCH"))==1`、边界 bbox 与 `views["section"]["bbox"]` 一致 `[75.0,-1.73,135.0,6.27]`、净面积 480.0 mm²；孔洞岛 `flags=[0,1]` 与分裂剖面 `flags=[1,1]` 两边界情形均实测；`summarize_dxf()` 增 `hatches` 读回字段、`DrawingResult.hatches`；`docs/PHASE2B_CJK_FONT_RESEARCH.md`（257 行）：推荐 OFL TTF（首选 Noto Sans SC 17.0 MiB，备选 Source Han Sans CN 8.4 MB），排除 SHX（`gbcbig.shx` Autodesk 版权不可再分发、`hztxt.shx` 授权未核实、ezdxf 不支持 bigfont）、排除 LFF（GPL v2+） | ✅ HATCH 已实测 / CJK 仅调研 | CJK 分发策略 O1/O2/O3 **未定**；本轮未下载/安装字体、未改字体行为（非 ASCII 标题仍回退 ASCII + warning）；FreeCAD/LibreCAD/Autodesk Viewer 打开本仓库 DXF 的中文表现未实测 |
| O1 系统 CJK 字体探测 + 标题栏中文 `TEXT` 样式绑定读回 | `ae44193` | `tests/unit/test_drawing_cjk_font_probe.py` **28 passed** | `ais/drawing/font_probe.py`（527 行，纯只读、不下载不安装）：`probe_system_cjk_font()` 跨平台固定候选顺序（OFL 在前、OS 原生在后；`existing_files=` 注入时纯函数不触文件系统；候选显式排除 `.shx`）；`apply_title_block_cjk_style()` 注册/更新 ezdxf 文本样式（找到 CJK 字体 → `AIS_CJK`，否则 `AIS_ASCII_FALLBACK` + 字体 `txt`）、`dxf.font` 只写字体文件名（DXF 不能嵌入 TTF）、写中文标题 `TEXT` 并绑定样式；仅接受 AC1027+（旧版拒绝而不是静默写 `\U+XXXX`）；无字体时回退 ASCII 占位 `[CJK UNAVAILABLE - ASCII FALLBACK]` + 明确 warning；ezdxf 读回断言样式名、`font` 文件名、中文 UTF-8 原文、层 `TITLE_BLOCK`；`test_local_real_probe_smoke` 对沙盒真实系统字体做只读冒烟 | 🟡 O1 模块 + 样式读回已测（未接入默认导出路径） | **`font_probe` 未被 `export_2d.py` 导入**，默认 `export_drawing` 行为不变；分发策略 O1/O2/O3 待宝宝拍板；任何字体均未下载/安装；非 ASCII 默认导出仍回退 ASCII + warning；沙盒真实字体（Noto Sans CJK KR / wqy-zenhei）只用于等价验证，其许可未逐字核对 |
| DXF 在端到端链中读回 | `22509ab` | 7 passed 中 Step 6 | 见 §1 2a 端到端行（DIMENSION 5、HATCH 1 ANSI31 480 mm²、TEXT 7 + MTEXT 1） | ✅ | 同 2b 局限（无 CJK 嵌入、SVG 无 `<text>`） |

### 2c — 装配体与动画（静态 GLB + Three.js 节点驱动）

| 模块/子目标 | 对应 commit | 原始测试计数 | 读回/运行证据 | 状态 | 仍缺什么 / 真实局限 |
|---|---|---|---|---|---|
| 10/30/50 件装配重建 + GLB 导出压测 | `30c0207` | **无独立 pytest 测试文件**（一次性压测脚本 `scripts/bench_assembly_rebuild.py` 1048 行 + `docs/PHASE2C_ASSEMBLY_BENCH.md` 192 行；原始结果 `/workspace/.scratch/phase2c-bench/results.json`） | 真 build123d 0.15.0 装配（`RevoluteJoint`/`LinearJoint`，12 帧扫掠，姿态 md5 与 bbox 均变化）；单帧「姿态更新 + 父 `Compound` 重建」中位 0.445 / 1.51 / 2.62 ms；`export_gltf(binary=True)` 中位 71.2 / 199.9 / 310.4 ms（不复用）vs 30.4 / 44.4 / 54.8 ms（`copy.copy` 复用 `TopoDS_TShape`；GLB 0.51→0.18 / 1.44→0.19 / 2.38→0.21 MiB，小 2.88×/7.48×/11.3×）；瓶颈 99.2%–99.4% 在 `export_gltf`；`animations=0` 但每节点自带 `translation + rotation`，末帧实测四元数 `[0,0,0.3827,0.9239]` = +45.000° | ✅ 压测已实测（脚本，非 CI 回归项） | 仅测 build123d 服务端；Three.js 客户端帧率/每帧 JS 开销为**估算**未实测；`pygltflib` 未安装未使用 |
| 静态 GLB + Three.js `node.name` pivot 演示页 + manifest 测试 | `62ab3dd` | `tests/unit/test_phase2c_demo_manifest.py` **15 passed** | `demos/phase2c_assembly/{generate_demo.py, demo.glb (184,880 B), assembly.json, app.js, index.html, README.md}`：底板 `base` + 两摆臂 `arm_a`/`arm_b`（`RevoluteJoint` 绕 +Z ±90°）+ 滑块 `slider_a`（`LinearJoint` 沿 +Z 0–60 mm）；运动件局部原点 = 关节 pivot（`pivot_delta_mm` 全 0.0）；GLB `animations=[]` 静态一次导出；`node.name` 唯一（`assembly/base/arm_a/arm_b/slider_a`）而两张复用摆臂的 `mesh.name` 都被覆盖成 `arm_b`（实证必须按 `node.name` 绑定）；`app.js` 只 `scene.getObjectByName(spec.name)`、无 `mesh.name` 引用；`index.html` 零 CDN 本地 importmap 指向 `./vendor/three/`（未 vendored，缺失时页面顶部中文提示）；`node --check app.js` exit=0 | ✅ 产物清单/源码读回已测 | **无真实浏览器/GPU 截图，不说已视觉验证**：页面效果、WebGL 帧率、鼠标交互、`GLTFLoader` 实际加载未实测；three.js 未 vendored；演示几何仅 Box/Cylinder 基本体（无倒角/样条/NURBS） |
| Node 侧 mock `THREE` 场景图测试（守护 `node.name` 绑定） | `2d33cb2` | `tests/unit/test_phase2c_node_mock.py` **2 passed**；其内部 `node --test tests/node/test_phase2c_app_mock.mjs` → **8 tests / 8 pass / 0 fail**（Node 22，零 npm/three.js 下载，`node:` 内置模块 + ESM resolve hook） | 加载**真实** `demos/phase2c_assembly/app.js` + 内存 mock `THREE`/`GLTFLoader` + 最小 DOM，驱动 joint/explode 滑杆与 reset：revolute 按 `node.name` 写 `node.quaternion = restQuat * R(axis, angle)`（arm_a / arm_b 独立、base 不动）；`node.position` 得线性行程（mm→m）+ explode 偏移；滑杆按 manifest `range` clamp（[-90, 90]°、[0, 60] mm）；reset 恢复全部 `restQuat`/`restPos`；mock `Mesh.name` getter 抛错（两张摆臂 mesh 都叫 `arm_b`，复刻真实 GLB TShape 复用怪癖）→ 全程 **0 次 `mesh.name` 读取**；测试 docstring 明示「Node 侧 mock 场景图验证，**不渲染 WebGL/GPU 像素**，不是真实浏览器截图验收」 | ✅ Node 侧场景图语义已实测 | 仅 Node 内存 mock：**不渲染 WebGL/GPU 像素、不是真实浏览器**；真实 GLB 加载、实际像素/帧率/交互未验 |
| 静态 GLB 在端到端链中读回 | `22509ab` | 7 passed 中 Step 7 | GLB 104,736 B、`animations=0`、`node_names=["mounting_plate"]` 唯一、`mesh_count=1`（标准库 `struct`+`json` 读 JSON chunk） | ✅ | JSON chunk 读回，非渲染 |

### Phase 1 / 前置基线（已合并且本轮回归覆盖）

| 模块/子目标 | 对应 commit | 原始测试计数 | 读回/运行证据 | 状态 | 仍缺什么 / 真实局限 |
|---|---|---|---|---|---|
| 多 `box` / `box_array` 包络校验收紧 | `d881098` | `tests/unit/test_checks_box_envelope.py` **12 passed** | `ais/checks/assertions.py`：`box_array` 按 `positions.axis/count/pitch_param/centered` 精确算阵列跨度（P09 5 片@12 仍 `[60,60,25]`；6 片@12 → `[60,62,25]`）；多 `box` 引用 `total_*` 时按声明总高（`BOX_DECLARED_TOTAL_HEIGHT`），否则 Z 按首尾堆叠 `sum(height)`（`MULTI_BOX_Z_STACKED`、`conservative: true`）；X/Y 仍共用最小角取 `max`；C2/C3 details 带 `envelope_exact=false` / `envelope_conservative=true` / `envelope_assumptions[]`；P01–P10 计数不变 | ✅ 已实测 | 多 box Z 求和是**启发式约定、不是精确 3D 包络**（v1 缺 box 偏移字段；对外不得写「精确 3D 包络」） |
| 335 测试基线记录（`#131` 验收） | `ce93857` | 历史记录 **335 passed**（2026-12-31 凌晨，21 文件 / 3 段：124+117+94；2 warnings） | `docs/PROGRESS.md`「当前状态」「已完成」`#131` 条 | ✅ 文档 | 已被 388、489 基线迭代 |
| 388 测试基线记录（`#134` 验收） | `d6cbc20` | 历史记录 **388 passed**（2026-12-31 凌晨，22 文件 / 4 段：177+16+101+94；2 warnings；307.97 s） | `docs/PROGRESS.md`「当前状态」「已完成」`#134` 条 | ✅ 文档 | 已被本轮 489 基线迭代 |
| 真实 LLM 公开 10 件基准（历史 `0/10`，**未改动**） | `8f576e4` 基准提交、`c8e5808` Prompt/包络修复（均未动） | `eval` 原始计数：`first_pass 0/10`、`post_repair 1/10`（仅 P05，2 轮修复）、`param_edits 20/20`（0-LLM）；10 件确定性回归 `test_public_10_parts.py` 22 passed、改参 `test_param_edit_suite.py` 4 passed | `docs/PHASE1_BENCHMARK_MEGASEK.md`、`/workspace/downloads/megaseek-benchmark-2026-12-30.json`（MegaSeek `deepseek-v4.1-flash`、`temperature=0.0`、每件 1 轮、`prompt_version=m5-v1`） | 🟡 已实跑但未达线（一次 ≥8/10、修复后 ≥9/10） | 9 件挂在 Spec-First 门禁（`constraints[].id` 写 `C1` 8 件、`box`/`box_array` 多写 `axis` 2 件、P03 圆柱基体 `explicit_xy` 1 件）；P05 通过带 `expected_bbox` 假阳性注记；**新 Prompt `m3-v2` 未用真实 LLM 重跑**；Gemini 线、held-out 盲测未跑；本轮未触碰历史报告与 JSON |

---

## 2. 下一阶段（Phase 2.5 / Phase 3 准备）建议方案草案

> **草案性质**：仅供神里绫华（林华）先审，**不擅自开工**、不改任何代码/测试/依赖、不推 GitHub、不花一分钱、不动宝宝电脑。
> 原则：把「零成本、离线确定性、可在本沙盒完成」的部分与「必须宝宝拍板 / 必须真实环境」的部分分开列，按价值排序。

### 2.1 为什么要做这个阶段

- Phase 2 三个子目标（2a 图生 CAD / 2b 2D 工程图 / 2c 装配与动画）已在**确定性/原型层**收口（489 passed，validate 27/27 PASS），但对照 Phase 2 总出口仍缺三块：**真实 VLM 端到端**（2a）、**真实 CAD 软件视觉渲染 + CJK 分发**（2b）、**真实浏览器/GPU 渲染与视频合成**（2c），外加 **`m3-v2` 真实 LLM 基准重跑**（Phase 1 A1 未达线）。
- 真实环境与 Key/装软件均在审批红线内，所以先把**不花钱、不需要外部 Key、不需要真实 Windows/浏览器**的「接口契约 + 离线单测 + 评测跑道」补齐，等宝宝拍板后只需接线就能跑真实端到端，不返工。

### 2.2 零成本、离线（本沙盒 / 零外部依赖）就能做的候选工作包

| # | 工作包 | 做什么 | 为什么 | 验收口径（建议） |
|---|---|---|---|---|
| W1 | **`m3-v2` 离线 Prompt/Schema 自检增强** | 对历史 MegaSeek 原始 JSON 做离线归因回放（不重跑 LLM）：9 件 Spec-First 失败逐件映射到 R1/R2/R3 规则；给 `m3-v2` 的 `PART_SPEC_RULES` 补一个**离线规则自检脚本**（把 LLM 常见错式 `C1`、`box.axis`、`explicit_xy` 圆柱孔喂给 `validate_spec` 断言被拒）；设计 C2/C3「对照参考 Spec」收紧口径（针对 P05 假阳性：当参考 spec 可得时按参考 `expected_bbox` 比对，纯测试/离线评分层，不动 v1 语义）；prompt 哈希回归锁定 | 公开 10 件真实 LLM 基准 9/10 挂在可机械阻止的 Schema 规则上；新 Key 到位前把「Prompt 是否真能拦住」离线验完，重跑时只花一次 Key 钱 | 离线回放报告逐件可对照；`m3-v2` 正反例单测 0 回归（现有 489 项全绿）；无网络、无 Key |
| W2 | **2b 工程图增强：多零件 / 孔距链式标注 + SVG/PDF 字体嵌入离线单测** | 在 `export_2d.py` 补孔距链式 `DIMENSION`（如 P03 螺栓圆 / P06 四孔 / P10 沉孔）与多零件（P02–P10）出图回归；用沙盒已有 OFL 系字体（Noto Sans CJK KR / wqy-zenhei）做 **SVG 转曲外的「PDF 嵌入字体」离线单测**（仅测试用系统字体，不下载、不随仓分发）；`summarize_dxf()` 增样式读回字段；`font_probe` 保持独立模块、默认 `export_drawing` 行为不变、由开关控制 | 2b 现仅 P01 可从 spec 建模、尺寸只有 5 个；10 件全线出图 + 链式标注是工程图真正可用的下一小步；字体嵌入单测可在 O1/O2/O3 拍板前先把「嵌入能力」验清楚，拍板后只接线 | 10/10 件 DXF 读回（DIMENSION/HATCH/TEXT/MTEXT 计数）；链式标注测量值误差 ≤0.01 mm；默认路径 0 回归；不下载任何字体 |
| W3 | **2c 导出 `ffmpeg` 离线帧序列渲染架构契约** | 定义 keyframe JSON 契约（t / joint / value）与「逐帧 `attach` → 重建 `Compound` → `drawing_view` → `ExportSVG/PNG`」的帧生成器接口；写**帧间 md5 必须不同**的防回归测试（纯 build123d，不调 ffmpeg 也能跑）；`ffmpeg` 编码封装层只做**外部可选进程契约 + 缺失时清晰报错保留帧**（`subprocess` 调用点与错误码），真正编码留待装 ffmpeg 后验证；不引入任何 GPL 进主依赖 | 2c-2「关节动画 + 2D 演示片」是 Phase 2 出口剩余项；帧生成与编码解耦后，零成本就能测 80%，装 ffmpeg 只是最后一条命令 | 帧序列表 md5 两两不同、帧数 ≥12；`ffmpeg` 缺失路径单测通过；`license_scan.py` 仍 PASS（0 新增 GPL/AGPL） |
| W4 | **Web UI 静态资源 / API 联调准备** | 为 v2 上传/估算徽标/澄清问答区起草 API 与静态资源契约（`POST /api/v2/clarify` 等，**只写契约与 TestClient 单测草案，不接真实运行时**，或按神里绫华意见另定）；`ais/web/` 现有静态资源 TestClient 覆盖 + `node --check` 继续守护；`three.js` vendored 挂点说明不变 | 2a 的 `v2_compat`/`v2_clarify` 现在只是纯函数，未来接 Web/CLI 需要先冻结数据契约，避免边接边改 | 新增路由契约测试通过；既有 489 项 0 回归；不下载 three.js、不引入新依赖 |
| W5 | **Phase 1 公开 10 件 + 私有 held-out 评测跑道准备** | 用 `m3-v2` 重新生成公开 10 件的 prompt 哈希清单（仅 `--dry-run`/离线，不调 LLM）；给 `eval/run_benchmark.py` 补 `--suite public` 的离线回放/汇总单测（读取历史 JSON 重算两率）；`tests/heldout/` 清单模板与隔离规则保持不变；**私有 held-out 10 件由评审方（神里绫华）在仓库外私有位置准备**，公开仓只留 SHA-256 清单 | 让新 Key 到位后「一条命令跑基准 + 自动两率原始计数」零手工；held-out 盲测跑道先冻结，防泄题 | `--dry-run` 退出 0 且记录 `m3-v2` 哈希；历史结果不被改写；held-out 目录仍被拒绝在仓库内/空清单拒绝 |

### 2.3 必须等宝宝拍板 / 必须真实环境的事项（本阶段一律不做）

| # | 事项 | 为什么必须等 | 需要谁/什么 |
|---|---|---|---|
| B1 | **新 MegaSeek / Gemini API Key → 重跑 `m3-v2` 真实 LLM 基准 + VLM 图生 5 样例评测** | 花钱 + 需要 Key（审批红线）；`m3-v2` 真实一次/修复后两率、VLM 图生 ≥3/5 只能真实跑才知道 | 宝宝提供 Key（一次性用完即擦）/ 批准费用 |
| B2 | **CJK 字体分发策略 O1 / O2 / O3 拍板** | 涉及下载/随仓分发体积（8.4–17 MB）与许可记账（`THIRD_PARTY_NOTICES.md`），且决定 `export_2d` 默认行为是否改变 | 宝宝拍板；随后 W2/font_probe 才接线 |
| B3 | **three.js 是否 vendored 到 `ais/web/vendor/` / 演示页 `./vendor/three/`** | 下载软件属审批红线；决定离线页面是否真能加载 | 宝宝批准下载 |
| B4 | **推 GitHub 跑 CI**（pytest + schema + license_scan；FreeCAD 26.3 A3 对账；Windows AppContainer spike；Docker 内核沙箱 `--network=none`） | 推送 GitHub 属审批红线；真实 CI runner 才能回填 A3 / Windows / Docker 证据 | 宝宝批准推送；本地仓库目前无 remote |
| B5 | **真实浏览器 / GPU 截图验收** | 需真实浏览器（Playwright/本机）与 GPU；`ais serve` 打开页面目视 3D 预览/参数面板/自检表、演示页 WebGL 帧率 | 宝宝本机 `ais serve` 目视，或批准装 Playwright |
| B6 | **ffmpeg 安装 + 真实 GIF/MP4 编码验证** | 装软件/外部进程（GPL 构建只做外部调用）；`ffprobe` 读 h264/yuv420p/偶数尺寸/帧数 | 宝宝批准装 ffmpeg |
| B7 | **SolidWorks / AutoCAD 闭源 Windows 端、FreeCAD/LibreCAD 桌面端打开本仓库 DXF 目视** | 需 Windows 真机/商业授权（Phase 4 Local Agent）；本沙盒无桌面 | 宝宝的真实 Windows 环境（不擅自动宝宝电脑） |
| B8 | **官方 `jsonschema` / `rtree` 安装复验 + 干净 venv `pip install -e .`（A4）** | 装依赖属审批红线 | 宝宝批准 |

### 2.4 建议排序（供神里绫华审）

1. **W1（`m3-v2` 离线自检增强）** → 直接服务 A1 重跑，收益最高、零风险。
2. **W2（2b 10 件出图 + 链式标注 + 字体嵌入单测）** → 补齐 2b「10/10 件」出口的离线部分，且不依赖 O1/O2/O3 决定。
3. **W3（2c 帧序列契约 + ffmpeg 壳）** → 补齐 2c-2 的离线 80%。
4. **W5（评测跑道离线化）** → 和 W1 配套。
5. **W4（Web/API 契约）** → 等神里绫华确认是否需要在本阶段冻结契约，可后置。

---

*本文件为 Phase 2 收口对照与下一阶段草案；不构成开工承诺，任何实现任务需经神里绫华评审 + 宝宝拍板后另开。*
