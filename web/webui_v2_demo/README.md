# AI Design Studio · Web UI v2 诚实全链路演示（静态离线包）

**一句话**：把 2026-12-31 的公开图纸夹具 + L3 端到端报告，做成一个 **100% 离线、可交互** 的工程图 → build123d 3D 全链路演示页面。6 件 `ready=true` 用 build123d 0.15 沙盒真实建出的 STL 做 3D 预览；4 件 `ready=false` 与全部 `open_questions` 原文在首屏直接可见，**没有 3D 模型，也没有占位方块**。

## 打开方式

```bash
cd ais-web-ui-v2-demo
python3 -m http.server 8000 --bind 127.0.0.1
# 浏览器打开 http://127.0.0.1:8000/index.html
```

ES module + `fetch()` 需要本地 HTTP 服务，不能直接 `file://` 双击打开。页面 **零外部请求**（无 CDN、无外部字体、无 Google Fonts）。

## 目录内容

| 路径 | 内容 |
|---|---|
| `index.html` · `app.js` · `styles.css` | 静态前端（深/浅主题、响应式） |
| `data/demo-data.json` | 10 件零件的指标/参数/derived/open_questions/门禁数据 + 安全门禁压力图数据 + 数据来源 SHA-256 |
| `data/meshes/pub-dwg-{01,03,05,06,07,10}.json` | 6 件 `ready=true` 的索引网格（直接解析 build123d 0.15 沙盒 `part.stl` 得到） |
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
- 6 件 3D 模型来自真实 build123d 0.15.0 沙盒输出（`part.stl` 二进制解析为索引网格；`data/meshes/*.json` 里的 `triangles / vertices / mesh_volume_mm3` 为实测），不是截图、不是占位方块。
- 4 件 `ready=false` **没有任何 3D 模型**（这是设计行为）。`open_questions` 逐字原样展示，例如 `heat_sink` 的 `fin_spacing=12` 中心距（pitch）vs 净间隙（gap）歧义。
- 页面是静态回放：展示时不调用任何 VLM/LLM、不发任何外部网络请求。
- C5 在 6 件模型上为 `not_applicable`（`C5-approx` 为 `warning`），不计入 C1–C4 通过徽章。

## 复现

在仓库根目录：

```bash
.venv/bin/python scripts/build_webui_v2_demo.py \
  --fixtures-dir /workspace/downloads/public-drawing-fixtures-2026-12-31 \
  --out /workspace/downloads/ais-web-ui-v2-demo
```

脚本会：重新走 `map_prediction_record` → 对 6 件 `ready=true` 重跑 `scripts/l3_drawing_e2e.py` 的生成器 + `ais.pipeline.run_part` 沙盒构建 → 对照已发布 L3 报告逐项校验（ready 标志、open_questions 原文、derived_items、gates、bbox、volume、solid_count、script sha256，任何不一致直接报错）→ 写出本包。

## 验证

```bash
/workspace/.tools/pwenv/bin/python scripts/verify_webui_v2_demo.py \
  --bundle /workspace/downloads/ais-web-ui-v2-demo
```

使用临时本地 HTTP 服务（`127.0.0.1` 随机端口）+ Playwright 无头 Chromium（SwiftShader WebGL）：
- 校验 `index.html`、10 张 PNG、6 个网格 JSON、vendored three.js、`data/demo-data.json` 全部 HTTP 200；
- 校验 **不点击任何标签页的初始加载** 时，4 件 `ready=false` 的卡片与**每一条** `open_questions` 都已在 DOM 中且可见；
- 依次点击 6 件 `ready=true`，确认 3D 视口 WebGL canvas 有非空渲染、网格加载成功、bbox/volume/solid_count/C1–C4 徽章在 HUD 与检查器中；
- 确认 0 条 JS 控制台错误/未捕获异常、0 个外部请求；
- 产出 3 张截图到 `screenshots/`：`overview.png`、`ready-3d.png`、`not-ready-openq.png`，并写出 `VERIFICATION.json`。
