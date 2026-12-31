# AI Design Studio · Web UI v2 诚实全链路演示（静态离线包）

**一句话**：把 2026-12-31 的公开图纸夹具 + L3 端到端报告，做成一个 **100% 离线、可交互** 的工程图 → build123d 3D 全链路演示页面。6 件 `ready=true` 用 build123d 0.15 沙盒真实建出的 STL 做 3D 预览；4 件 `ready=false` 与全部 `open_questions` 原文在首屏直接可见，**初始没有任何答案预填、没有 3D 模型、也没有占位方块** —— 但每条 `open_questions` 都有一个 1:1 对应的互动控件，逐条回答（人工确认 `user_clarification`）后重跑 `drawing_to_spec` + `build123d 0.15` 沙盒：部分回答仍 `ready=false` 并列出剩余问题，全部回答才 `ready=true` 并显示真实 3D 网格。

## 打开方式

### ① 静态离线包（默认，`python3 -m http.server`）

```bash
cd ais-web-ui-v2-demo
python3 -m http.server 8000 --bind 127.0.0.1
# 浏览器打开 http://127.0.0.1:8000/index.html
```

ES module + `fetch()` 需要本地 HTTP 服务，不能直接 `file://` 双击打开。页面 **零外部请求**（无 CDN、无外部字体、无 Google Fonts）。

离线模式下的互动澄清：
- 部分回答的拒绝由前端门禁按**同一规则**即时判定（每条 `open_questions` 都必须明确回答，任何一条未答 → `ready=false`，列出剩余原文，不生成几何）；
- 全部回答命中离线包预计算的标准答案组时，立即显示当时由 build123d 0.15 沙盒真实建出的 STL 网格，徽章明确标注 **「离线预计算真 build123d 网格」**；
- 其他答案组合不会编造 3D，徽章提示改用下方的本地实时沙箱。

### ② 本地实时沙箱（`scripts/serve_webui_v2_demo.py`）

```bash
# 在仓库根目录
.venv/bin/python scripts/serve_webui_v2_demo.py \
  --bundle /workspace/downloads/ais-web-ui-v2-demo --port 8765
# 浏览器打开 http://127.0.0.1:8765/index.html
```

本机 `127.0.0.1` 服务除静态文件外提供：
- `GET /mode.json` → `{"live_api": true}`（覆盖静态包里的 `live_api=false`，前端据此切换徽章）；
- `GET /api/health`；
- `POST /api/clarify` `{"image_id", "answers"}` → 调用 `ais.pipeline.clarification_session.apply_answers()`：**每次回答变动都实时重跑 `drawing_to_spec` + `validate_spec` + 真实 build123d 0.15 沙盒**，返回真实 bbox / volume / solid_count / C1–C5 / STL 网格（内联索引网格）。徽章标注 **「本地实时沙箱」**。

两种模式的徽章不同，绝不混淆（`data-cl-mesh-mode="offline-precomputed"` vs `"live"`）。

## 互动澄清回路（4 张 ready=false 图纸）

| 图纸 | 族 | open_questions（控件数） | 预计算标准答案组（真实 build123d 网格） |
|---|---|---|---|
| `pub-dwg-09` | heat_sink | 6 | A `pitch`（fin_pitch=12 → 总占宽 50，边距 5）；B `gap`（fin_pitch=14 → 总占宽 58，边距 1） |
| `pub-dwg-04` | enclosure | 4 | A `open_top`（内腔 114×74×37）；B `closed`（内腔 114×74×34） |
| `pub-dwg-08` | bridge_block | 4 | `canonical`（居中 20×20 方形通槽 + 4×Ø6 孔 (10/70, 10/30)） |
| `pub-dwg-02` | bracket | 4 | `canonical`（两板厚 8 + 底板 2 孔 (20,25)/(60,25) + 竖板 2 孔 z=35 y=15/35） |

合计 **18 条 `open_questions` = 18 个控件**（1:1，逐字原文照录：`control.verbatim_question` 就是 `drawing_to_spec` 产出的原文字符串）。

规则：
- **严格默认未回答**：每条控件初始都是空（radio 不选、输入框为空、checkbox 不勾），**绝不预填默认答案**；
- **部分回答拒绝**：只答 1 条或差 1 条都仍 `ready=false`，列出剩余 `open_questions` 原文，无 spec_v1 / 无 build123d / 无 3D；
- **完全回答**：重跑 `drawing_to_spec` → `validate_spec(v1)` → build123d 0.15 沙盒 → C1–C4（enclosure 另有 C5 壁厚 PASS）；显示真实 bbox / volume / solid_count / 门禁徽章 / STL 网格；
- **来源明确**：每个参数都带 provenance 徽章——**人工确认 (user_clarification)**（回答产生的参数，永不伪装成图纸提取）vs **图纸提取 (drawing)** vs **推导 (derived，带公式)**；
- **重置**：每张卡片都有「重置为未确认（恢复 ready=false）」按钮，随时可验证诚实空状态。

## 目录内容

| 路径 | 内容 |
|---|---|
| `index.html` · `app.js` · `styles.css` | 静态前端（深/浅主题、响应式、互动澄清控件） |
| `mode.json` | `live_api:false`（静态包）；由 `serve_webui_v2_demo.py` 请求时覆盖为 `true` |
| `data/demo-data.json` | 10 件零件的指标/参数/derived/open_questions/门禁数据 + 4 件 `clarification`（schema + 预计算标准答案组结果）+ 安全门禁压力图数据 + 数据来源 SHA-256 |
| `data/meshes/pub-dwg-{01,03,05,06,07,10}.json` | 6 件 `ready=true` 的索引网格（直接解析 build123d 0.15 沙盒 `part.stl` 得到） |
| `data/clarify/*.json` | 6 个预计算真 build123d 网格（`pub-dwg-09__pitch/gap`、`pub-dwg-04__open_top/closed`、`pub-dwg-08__canonical`、`pub-dwg-02__canonical`） |
| `assets/pub-dwg-01..10.png` | 10 张 1600×1100 公开工程图（与 `manifest_public_images.json` SHA-256 一致） |
| `assets/safe-gate-01-blurry.png` · `safe-gate-02-missing-dims.png` | 独立 2 张 `safe_gate` 压力图 |
| `vendor/three/` | three.js 0.188.0（MIT）vendored：`three.module.js`、`three.core.js`、`addons/controls/OrbitControls.js`、`LICENSE` |
| `vendor/VENDOR_MANIFEST.json` | 上述 vendored 文件的字节数与 SHA-256 |
| `MANIFEST.json` | 整个包每个文件的字节数与 SHA-256（含 `index.html`） |
| `screenshots/` | 无头 Chromium（Playwright）实拍截图（验证脚本产出） |


## 页面布局（与验收标准对应）

1. **KPI 条（5 项严格分开，不混算）**：
   - L1 识图 `67/67 (100%) · 0 幻觉`
   - L2 合同 `10/10 (100%)`
   - safe_gate（独立 2 张压力图）`2/2 (100%)` —— 公开 10 图自身未触发门禁 → `N/A (0/0)`，不混算
   - L3 ready `6 / 10`（4 张 `ready=false` 如实拦截）
   - L3 build `6 / 6 (100%)`
2. **4 步全链路一览**（KPI 条正下方）：
   `① 上传工程图 PNG → ② 识图提尺寸（67/67 · 100%）→ ③ 唯一性判定（6 可建模 / 4 缺参数拒绝硬猜）→ ④ 真 build123d 建模出 3D（6/6 · 100%）`
3. **着陆页（Tab ①）**：
   - 左侧零件画廊：10 件（6 READY · 4 Needs Clarification · ready=false）
   - 中间：`ready=true` 为 three.js 交互 3D（左键旋转 / 滚轮缩放 / 右键平移 / 双击或按钮重置 / 实体着色↔线框 / 4 种实体颜色），HUD 显示 `bbox`、`volume (mm³)`、`solid_count`、`C1–C4 PASS`；`ready=false` 为澄清面板（原图 + 全部 `open_questions` 原文 + 提取参数/尺寸）
   - 右侧检查器：原图、`claimed_dims`、PartSpec v2 参数、每条 `derived: true` 推导式、构建与门禁、`open_questions` 原文、assumptions
   - **着陆页直接可见的「需人工确认 · ready=false（4 件）」区**：4 张卡片，每张都带原图缩略图、`Needs Clarification · ready=false` 徽章、提取参数 chips，以及**全部 `open_questions` 原文**；点击卡片把原图与提取尺寸聚焦到上方详情
   - 安全门禁入口横幅
4. **Tab ② 安全门禁压力图（2/2）**：`safe-gate-01-blurry`（0 尺寸、`blocks_codegen=true`、零硬猜）与 `safe-gate-02-missing-dims`（只读出 `100 / 60`，追问两处 `?`）
5. **Tab ③ 口径与数据来源**：分层口径表、L1 逐图明细、为什么 4 件 `ready=false` 是诚实、数据来源 SHA-256、局限声明

## 诚实边界

- **未读取、未包含** `ground_truth_dims.json` 的任何内容；`assets/` 里只有公开 10 张图 + 独立 2 张压力图。
- 6 件 3D 模型与 6 个澄清后 3D 模型都来自真实 build123d 0.15.0 沙盒输出（`part.stl` 二进制解析为索引网格；`triangles / vertices / mesh_volume_mm3` 为实测），不是截图、不是占位方块。
- 4 件 `ready=false` **初始没有任何 3D 模型**（这是设计行为）；只有全部回答 18 条 `open_questions`（对每件而言是其全部控件）之后才重跑门禁并构建。预计算网格只是把演示当时真实构建的结果随静态包附带，徽章明确写「离线预计算真 build123d 网格」；不是实时重算就绝不冒称实时。
- 页面是静态回放：展示时不调用任何 VLM/LLM、不发任何外部网络请求。
- 本地实时沙箱模式（`serve_webui_v2_demo.py`）同样 0 次 LLM 调用、0 外部网络；沙盒子进程的 `nproc` 放宽到 4096（`RLIMIT_NPROC` 按 UID 计数，浏览器在跑时会占掉默认 64 的额度），其它沙盒限制不变。
- C5 在 6 件原 `ready=true` 模型上为 `not_applicable`；enclosure 澄清后声明了 `wall_thickness=3`，C5 实测 3 mm → PASS。

## 复现

在仓库根目录：

```bash
.venv/bin/python scripts/build_webui_v2_demo.py \
  --fixtures-dir /workspace/downloads/public-drawing-fixtures-2026-12-31 \
  --out /workspace/downloads/ais-web-ui-v2-demo
```

脚本会：重新走 `map_prediction_record` → 对 6 件 `ready=true` 重跑 `scripts/l3_drawing_e2e.py` 的生成器 + `ais.pipeline.run_part` 沙盒构建 → 对照已发布 L3 报告逐项校验（ready 标志、open_questions 原文、derived_items、gates、bbox、volume、solid_count、script sha256，任何不一致直接报错）→ 构建 4 件澄清 schema（18 控件、1:1 逐字原文）→ 构建时校验：空回答 `ready=false` 无几何；每条控件单独回答（部分拒绝）仍 `ready=false` 且剩余原文正确 → 对 6 个标准答案组重跑 `ais.pipeline.clarification_session.apply_answers`（drawing_to_spec + validate_spec + build123d 0.15 沙盒），校验 C1–C4 全 PASS、solid_count=1、体积与独立解析式误差 ≤1e-6 → 写出本包。

## 验证

```bash
/workspace/.tools/pwenv/bin/python scripts/verify_webui_v2_demo.py \
  --bundle /workspace/downloads/ais-web-ui-v2-demo
```

使用临时本地 HTTP 服务（`127.0.0.1` 随机端口）+ Playwright 无头 Chromium（SwiftShader WebGL），25 项检查全部写入 `VERIFICATION.json`：
- HTTP：`index.html`、10 张 PNG、6 个网格 JSON、6 个澄清网格 JSON、vendored three.js、`mode.json`、`data/demo-data.json` 全部 200 且与磁盘字节一致；
- **不点击任何标签页的初始加载**：4 件 `ready=false` 卡片与全部 18 条 `open_questions` 原文可见；**18 个控件零预填**（radio 未选 / 输入框为空 / checkbox 未勾），4 个「重置为未确认」按钮存在，澄清诊断 ready 全 false，无澄清网格加载；
- 依次点击 6 件 `ready=true` 验 3D 渲染与门禁；
- **互动澄清回路**：只答 1 条 → `ready=false` + 剩余 5 条原文（部分拒绝）；答全 heat_sink（pitch）→ `ready=true` + 真实 3D 网格 + bbox 60×60×20 / volume 27,000 / solid_count 1 / C1–C4 PASS + provenance 徽章（`人工确认 (user_clarification)` vs `图纸提取 (drawing)`）+ 「离线预计算真 build123d 网格」徽章；重置 → 诚实空状态；gap 变体 → 另一套真实网格 `...__gap.json`（派生 fin_pitch=14）；enclosure open-top → volume 71,717.20、closed → 97,025.20，切换即换网格；重置 → 空状态；
- **本地实时沙箱模式**：起 `serve_webui_v2_demo.py` 子进程，浏览器走到 `POST /api/clarify`，徽章为「本地实时沙箱」，内联真实网格，结果一致；
- 0 条 JS 控制台错误 / 未捕获异常、0 个外部请求、0 个失败请求；移动端（390×844）无横向溢出。
- 产出 9 张截图到 `screenshots/`：`overview.png`、`ready-3d.png`、`not-ready-openq.png`、`clarify-cards.png`、**`clarify-empty.png`**、**`clarify-partial-refused.png`**、**`clarify-complete-3d.png`**、`safegate.png`、`mobile.png`。
