/* AI Design Studio — 轻量零依赖中英文切换（ZH / EN i18n，纯前端，零外呼）
 *
 * 设计：
 *   - EN 字典以「中文原文」为键（zh source text -> English）；字典是纯 JSON 对象，便于审计与单测解析；
 *   - [data-i18n]           元素（及其直接文本子节点）按字典即时替换，切回中文时从 WeakMap 恢复原文；
 *   - [data-i18n-placeholder] / [data-i18n-title] / [data-i18n-aria-label] 翻译对应属性；
 *   - [data-i18n-options]   翻译其 <option> 文本（保留 value，不改变表单语义）；
 *   - localStorage 键：ais.ui.lang（"zh" | "en"），切换即时生效、无需刷新；
 *   - 切换后派发 document 级自定义事件 ais:langchange（detail.lang），供 app.js 重绘动态文案。
 * 说明：动态 API 错误码 / JSON 字段名 / 路由保持原文，不做翻译。
 */
(function () {
  "use strict";

  var STORAGE_KEY = "ais.ui.lang";
  var SUPPORTED = ["zh", "en"];

  /* zh -> en dictionary (single JSON literal, parsed by tests/unit/test_c3_pro_ui_i18n.py) */
  var EN = {
  "+ 添加尺寸行": "+ Add dimension row",
  "+ 添加零件": "+ Add part",
  "+ 添加零件行": "+ Add part row",
  "+35（重叠 5 mm）": "+35 (5 mm overlap)",
  "+40.03（接触容差内，真值 0.03 mm）": "+40.03 (within contact tolerance, true gap 0.03 mm)",
  "+40（贴合 0 mm）": "+40 (touching, 0 mm)",
  "+50（间隙 10 mm）": "+50 (10 mm clearance)",
  "10 个参数化零件模板（GET /api/v2/templates）：点击跳转 ⑧ 模板与知识库并查看参数 schema 与默认参数试算。": "10 parametric part templates (GET /api/v2/templates): click to open ⑧ Templates & KB with parameter schema and default-parameter preview.",
  "1D / RSS 尺寸链栈": "1D / RSS Tolerance Stack-up",
  "AI Design Studio — 本地 CAD 工作台": "AI Design Studio — Local CAD Workbench",
  "BOM CSV（⑥）": "BOM CSV (⑥)",
  "BOM 物料清单": "BOM",
  "C1 多模态入口": "C1 Multimodal Intake",
  "CAD 桥接": "CAD Bridge",
  "CNC": "CNC",
  "FDM": "FDM",
  "GLB（⑪ 渲染）": "GLB (⑪ Render)",
  "ISO 286 公开常用参考值，离线整理未联网复核": "ISO 286 common reference values, compiled offline without online verification",
  "ISO 286 常用孔轴配合表": "ISO 286 Common Hole/Shaft Fits",
  "PartSpec 参数": "PartSpec Parameters",
  "Phase 1 · M3+M4 · 本地离线 · PartSpec → build123d → 沙箱 → C1–C5": "Phase 1 · M3+M4 · Local offline · PartSpec → build123d → sandbox → C1–C5",
  "SVG 工程图（⑤）": "SVG Drawing (⑤)",
  "dry-run 渲染计划 / 工程包": "dry-run Render Plan / Bundle",
  "dry-run 计划 / 脚本包": "dry-run Plan / Script Bundle",
  "l_bracket · balanced": "l_bracket · balanced",
  "l_bracket · lightweight": "l_bracket · lightweight",
  "mounting_plate · q=1 · balanced": "mounting_plate · q=1 · balanced",
  "mounting_plate · q=20 · balanced": "mounting_plate · q=20 · balanced",
  "① PDF 工程图上传校验（POST /api/v2/intake/pdf）": "① PDF Drawing Validation (POST /api/v2/intake/pdf)",
  "① 建模工作台": "① Workbench",
  "① 成本参考估算": "① Cost Reference Estimate",
  "② 多视图上传校验（2–6 张，POST /api/v2/intake/multiview）": "② Multi-view Upload Validation (2–6 images, POST /api/v2/intake/multiview)",
  "② 工程顾问": "② Engineering Advisor",
  "② 解析应力参考 + FEA 求解器探测": "② Analytical Stress Reference + FEA Solver Probe",
  "③ 多方案对比": "③ Variant Compare",
  "③ 多方案对比矩阵": "③ Variant Comparison Matrix",
  "③ 手绘草图质量预检（POST /api/v2/intake/sketch）": "③ Hand Sketch Quality Preflight (POST /api/v2/intake/sketch)",
  "④ 装配干涉检查": "④ Assembly Interference",
  "⑤ 二维工程图 SVG": "⑤ 2D Drawing SVG",
  "⑥ BOM 物料清单": "⑥ BOM",
  "⑦ CAD 桥接": "⑦ CAD Bridge",
  "⑧ 模板与知识库": "⑧ Templates & KB",
  "⑨ 工程估算与对比": "⑨ Cost / Stress / Matrix",
  "⑩ 公差与配合": "⑩ Tolerance & Fits",
  "⑪ 渲染 / Blender & GLB": "⑪ Render / Blender & GLB",
  "⚠ 未安装 Blender（仅 dry-run 工程包导出）· 未在真机 Blender 运行，不产生渲染图 / 视频": "⚠ Blender not installed (dry-run bundle export only) · Not run on a real Blender machine; no rendered images / video produced",
  "⚠ 未连接本机 CAD（仅 dry-run 计划与脚本导出）· SolidWorks / AutoCAD 需 Windows 真机验证": "⚠ No local CAD connected (dry-run plan & script export only) · SolidWorks / AutoCAD require real Windows-machine verification",
  "一键下载工程包 (.zip)": "Download render bundle (.zip)",
  "一键导出 dry-run 脚本包 (.zip)": "Export dry-run script bundle (.zip)",
  "一阶梁理论解析参考 · 未执行 3D 有限元网格求解": "First-order beam-theory reference · 3D FEA solve not executed",
  "上传工程图 → 适配器（live＝真联网识图，用本机 .env 的 GEMINI_API_KEY；未配置 Key 时后端诚实返回 503 LIVE_VLM_NOT_CONFIGURED，AIS_ENABLE_LIVE_VLM=0 时返回 403 LIVE_VLM_NOT_AUTHORIZED，绝不回退或伪造成功；replay＝回放公开夹具，零外呼；mock＝契约测试）→ PartSpec v2 合同校验 → safe_gate 拒猜拦截 → drawing_to_spec → 互动澄清 → validate_spec → build123d 0.15 沙箱真 3D。": "Upload a drawing → adapter (live = real network recognition using the local .env GEMINI_API_KEY; with no key the backend honestly returns 503 LIVE_VLM_NOT_CONFIGURED, and with AIS_ENABLE_LIVE_VLM=0 it returns 403 LIVE_VLM_NOT_AUTHORIZED — never falls back or fakes success; replay = replays public fixtures with zero external calls; mock = contract tests) → PartSpec v2 contract validation → safe_gate anti-guess gate → drawing_to_spec → interactive clarification → validate_spec → build123d 0.15 sandbox real 3D.",
  "上传并提取": "Upload & Extract",
  "下载 SVG": "Download SVG",
  "中栏 · 3D 预览 / 工程工作区": "Center · 3D Preview / Engineering Workspace",
  "仅在缺少关键尺寸或 critical 级 ai_default 未确认时出现（≤3 个问题）；确认后解锁 SPEC_READY 与代码生成。": "Shown only when key dimensions are missing or critical ai_default values are unconfirmed (≤3 questions); confirming unlocks SPEC_READY and code generation.",
  "修复记录 repair_log.json": "Repair log repair_log.json",
  "全部": "All",
  "公差与配合": "Tolerance & Fits",
  "公开经验参考估算 · 非实时商业报价": "Public empirical reference estimate · Not a live commercial quote",
  "分析输入": "Analysis Input",
  "参数化零件模板": "Parametric Part Templates",
  "参数面板完全由 PartSpec.parameters 动态渲染；改参提交走 /params（0-LLM 确定性重算：写回 PartSpec → 语义校验 → 沙箱 → C1–C5）。": "The parameter panel is rendered dynamically from PartSpec.parameters; edits submit to /params (0-LLM deterministic recompute: write back to PartSpec → semantic validation → sandbox → C1–C5).",
  "只做本地输入校验与真实能力探测：PDF 仅内存解析 / 可选文本层抽取；多视图重建固定 not_executed（未接多视图 VLM，不生成 3D）；草图仅质量预检（dimension_recognition=false，不识别尺寸）；不产生任何几何。": "Local input validation and honest capability probing only: PDF is parsed in memory with optional text-layer extraction; multi-view reconstruction is fixed at not_executed (no multi-view VLM connected, no 3D generated); sketch is quality preflight only (dimension_recognition=false, no dimension recognition); no geometry is produced.",
  "右栏 · 对话 / 图纸输入 / 参数 / 顾问": "Right · Chat / Drawing Input / Parameters / Advisor",
  "多方案对比": "Variant Compare",
  "对话 / 文字设计输入": "Chat / Text Design Input",
  "导出 / 下载": "Export / Download",
  "导出 CSV (UTF-8 BOM)": "Export CSV (UTF-8 BOM)",
  "导出 GLB (.glb)": "Export GLB (.glb)",
  "导出格式区": "Export formats",
  "尝试执行（默认禁用 · BRIDGE_DISABLED）": "Try execute (disabled by default · BRIDGE_DISABLED)",
  "展开": "Expand",
  "工程估算与对比": "Cost / Stress / Matrix",
  "工程图 → 3D": "Drawing → 3D",
  "工程工作区": "Engineering Workspace",
  "工程规则知识库": "Engineering Rules Knowledge Base",
  "工程顾问": "Engineering Advisor",
  "左栏 · 项目 / 模板 / 文件": "Left · Projects / Templates / Files",
  "左键拖拽旋转 · 滚轮缩放 · 双击重置 · 原生离线渲染（无 CDN）": "Drag to rotate · Scroll to zoom · Double-click to reset · Native offline renderer (no CDN)",
  "应用改参（0-LLM 重算）": "Apply edits (0-LLM recompute)",
  "底栏 · 实时日志": "Bottom · Live Log",
  "成本为参考估算 · unavailable 不按 0 分计": "Cost is a reference estimate · unavailable never scored as 0",
  "打开 ② 工程顾问 →": "Open ② Engineering Advisor →",
  "执行渲染（永久禁用 · 未安装 Blender）": "Execute render (permanently disabled · Blender not installed)",
  "探测能力 GET /api/v2/intake/capabilities": "Probe capabilities GET /api/v2/intake/capabilities",
  "新建": "New",
  "显示全部 15 条": "Show all 15 rows",
  "本机 Blender 探测": "Local Blender Probe",
  "本机探测结果实时来自 GET /api/v2/bridge/status，每张目标卡片独立显示「不可用 / 未连接」红色/琥珀色徽章；执行默认关闭（BRIDGE_DISABLED），本面板不会驱动任何 CAD，也不显示绿灯。": "Live probe result comes from GET /api/v2/bridge/status; each target card shows its own red/amber “unavailable / not connected” badge; execution is off by default (BRIDGE_DISABLED) — this panel never drives any CAD and never shows a green light.",
  "本机探测结果实时来自 GET /api/v2/render/status：available=false 时永久禁用「执行渲染」按钮；不会伪造渲染 PNG / EXR / MP4，也不显示绿灯。": "Live probe result comes from GET /api/v2/render/status: when available=false the Execute render button stays permanently disabled; no fake PNG / EXR / MP4 is ever produced, and no green light is shown.",
  "本机环境诚实探测": "Honest Local Environment Probe",
  "材料 / 工艺 / 可制造性分析在 ② 工程顾问面板（真实几何计算 + unavailable 项诚实标注）。": "Material / process / manufacturability analysis lives in the ② Engineering Advisor panel (real geometry computation with unavailable items honestly marked).",
  "查询配合": "Query fits",
  "校验并解析 PDF": "Validate & Parse PDF",
  "模板与知识库": "Templates & KB",
  "清空": "Clear",
  "渲染 / Blender & GLB": "Render / Blender & GLB",
  "点击任意版本 = 只读回退查看（旧版本与失败尝试都保留，不覆盖）。": "Click any version to view it read-only (old versions and failed attempts are all kept, never overwritten).",
  "版本历史": "Version History",
  "生成 BOM": "Generate BOM",
  "生成 MultiViewBundle": "Build MultiViewBundle",
  "生成 dry-run 渲染计划": "Generate dry-run render plan",
  "生成 dry-run 计划": "Generate dry-run plan",
  "生成二维工程图 SVG": "Generate 2D Drawing SVG",
  "生成并对比（真实沙箱建模）": "Generate & Compare (real sandbox build)",
  "生成（单 Agent 闭环）": "Generate (single-agent loop)",
  "硬门禁自检 C1–C5": "Hard Gate Self-checks C1–C5",
  "确认并继续生成": "Confirm & Continue Generation",
  "线框": "Wireframe",
  "统计参考 · 非合格率承诺": "Statistical reference · not a defect-rate guarantee",
  "自动二维工程图 SVG": "Automatic 2D Drawing SVG",
  "装配": "Assembly",
  "装配干涉检查": "Assembly Interference Check",
  "计算参考成本": "Compute reference cost",
  "计算尺寸链栈": "Compute tolerance stack",
  "计算解析应力参考": "Compute analytical stress",
  "设计顾问": "Design Advisor",
  "诚实边界：多视图 reconstruction_status=not_executed；草图 dimension_recognition=false；PDF 无本地渲染器时返回 unavailable（503 PDF_RENDERER_UNAVAILABLE）并如实写入 reasons；语音后端 backend_connected=false（仅浏览器端 Web Speech API，见上方隐私说明）。": "Honest boundaries: multi-view reconstruction_status=not_executed; sketch dimension_recognition=false; PDF returns unavailable (503 PDF_RENDERER_UNAVAILABLE) with honest reasons when no local renderer exists; voice backend backend_connected=false (browser-side Web Speech API only, see the privacy note above).",
  "轻量化 GLB 导出": "Lightweight GLB Export",
  "运行工程分析": "Run engineering analysis",
  "运行干涉检查": "Run interference check",
  "运行草图预检": "Run sketch preflight",
  "还原": "Reset",
  "追问确认": "Clarification",
  "重新加载": "Reload",
  "重新探测": "Probe again",
  "重置视角": "Reset view",
  "钣金": "Sheet metal",
  "零件模板快选": "Quick Template Picker",
  "项目": "Projects",
  "🔒 语音输入 = 浏览器端识别（Web Speech API）：Chromium 系可能将音频发往浏览器厂商云端服务，非完全离线；Firefox / 部分 WebView 可能不支持；本页面不上传、不保存任何音频，转写文字只填入上方输入框，需你确认后才生成。": "🔒 Voice input = browser-side recognition (Web Speech API): Chromium browsers may send audio to the browser vendor's cloud service — not fully offline; Firefox / some WebViews may not support it; this page uploads and stores no audio, and the transcript is only placed in the input box above — nothing generates until you confirm.",
  "mock 模式：粘贴 mock_prediction JSON（夹具 prediction record 或 PartSpec v2）": "mock mode: paste mock_prediction JSON (fixture prediction record or PartSpec v2)",
  "描述零件，例如：100×60×8 安装板，四角 4×Ø6 通孔（孔心距边 10），四角 R5 圆角": "Describe the part, e.g. 100×60×8 mounting plate, 4×Ø6 through holes (centres 10 from edges), R5 corner fillets",
  "新项目名称…": "New project name…",
  "live（真联网识图 · 用本机 GEMINI_API_KEY）": "live (real network recognition · uses local GEMINI_API_KEY)",
  "replay（回放夹具 · 零外呼）": "replay (replay fixtures · zero external calls)",
  "mock（契约测试）": "mock (contract tests)",
  "PDF · 多视图 · 草图（真实能力探测 + 上传校验）": "PDF · Multi-view · Sketch (honest capability probe + upload validation)",
  "需要确认": "Confirmation needed",
  "{id} {title} — 期望 {expected} / 实测 {actual}": "{id} {title} — expected {expected} / actual {actual}",
  "(当前可用版本 v{cur} · 共 {n} 项)": "(current good version v{cur} · {n} parameters)",
  "0-LLM 改参": "0-LLM param edit",
  "0-LLM 重算中：写回 PartSpec → 语义校验 → 沙箱 → C1–C5 …": "0-LLM recomputing: write back to PartSpec → semantic validation → sandbox → C1–C5 …",
  "3D 预览 — {bits}": "3D Preview — {bits}",
  "3D 预览 — 工程图 {id}{bbox}": "3D Preview — drawing {id}{bbox}",
  "3D 预览 — 未加载": "3D Preview — not loaded",
  "3D 预览初始化失败: {msg}": "3D preview init failed: {msg}",
  "JSON修复 {n}": "JSON repair {n}",
  "LLM {n} 次": "LLM calls {n}",
  "LLM {mode} · {model} · Key {key}": "LLM {mode} · {model} · Key {key}",
  "NEEDS_HUMAN": "NEEDS_HUMAN",
  "PDF 上传失败: {msg}": "PDF upload failed: {msg}",
  "PDF 返回不可用/失败 [{code}] HTTP {status}：{msg}；reasons={reasons}": "PDF unavailable/failed [{code}] HTTP {status}: {msg}; reasons={reasons}",
  "STL 预览加载失败: {msg}": "STL preview failed to load: {msg}",
  "all_checks_passed={a} · has_warnings={w}": "all_checks_passed={a} · has_warnings={w}",
  "build_error: {v}": "build_error: {v}",
  "clarified_ready · 真 3D": "clarified_ready · real 3D",
  "incomplete · 仍有未回答问题": "incomplete · unanswered questions remain",
  "live VLM 已调用": "live VLM called",
  "mock 模式需要粘贴 mock_prediction JSON": "mock mode needs mock_prediction JSON pasted",
  "multi_view_vlm_connected={c}": "multi_view_vlm_connected={c}",
  "name={name} · 范围 {min} – {max} {unit}": "name={name} · range {min} – {max} {unit}",
  "needs_clarification · 待澄清": "needs_clarification · awaiting answers",
  "open_questions（逐字，共 {n} 条；全部回答后才会构建）：": "open_questions (verbatim, {n} items; all must be answered before building):",
  "page_count={n} · renderer={r}": "page_count={n} · renderer={r}",
  "quality.verdict={v} · backend={b}": "quality.verdict={v} · backend={b}",
  "ready · 真 3D": "ready · real 3D",
  "ready（dry-run，未建沙箱）": "ready (dry-run, sandbox not built)",
  "roles_present={r}": "roles_present={r}",
  "round={round} · {n} 轮": "round={round} · {n} rounds",
  "safe_gate 拒猜拦截 — 未进入 drawing_to_spec / 建模 / 沙箱，无 spec_v1、无 3D": "safe_gate anti-guess block — did not reach drawing_to_spec / modeling / sandbox; no spec_v1, no 3D",
  "safe_gate_blocked · 拒猜拦截": "safe_gate_blocked · anti-guess block",
  "text.total_chars={n}（仅内存抽取，不落盘）": "text.total_chars={n} (in-memory extraction only, never stored on disk)",
  "vlm_connected={c}": "vlm_connected={c}",
  "v{v} 产物（白名单下载；路径穿越会被 400/404 拒绝）": "v{v} artifacts (whitelisted downloads; path traversal is rejected with 400/404)",
  "v{v} 没有 STL 产物（构建失败的版本只保留脚本与检查记录）": "v{v} has no STL artifact (failed builds keep only script and check records)",
  "{n} 条": "{n} entries",
  "— 请选择（未选择 = 不回答）—": "— choose (empty = no answer) —",
  "一次通过 first_pass": "first pass (first_pass)",
  "三角面 {n} · bbox {bbox} mm": "triangles {n} · bbox {bbox} mm",
  "上传中… 适配器={mode}（replay/mock 零外呼）": "Uploading… adapter={mode} (replay/mock, zero external calls)",
  "上传中… 适配器={mode}（真联网 · 用本机 / .env 的 GEMINI_API_KEY；未配置 Key 会返回 503）": "Uploading… adapter={mode} (real network · uses local / .env GEMINI_API_KEY; returns 503 when no key is configured)",
  "上传校验中（POST /api/v2/intake/multiview）…": "Uploading & validating (POST /api/v2/intake/multiview)…",
  "上传校验中（POST /api/v2/intake/pdf）…": "Uploading & validating (POST /api/v2/intake/pdf)…",
  "下载 STEP": "Download STEP",
  "下载 STL": "Download STL",
  "不可用": "unavailable",
  "不识别任何尺寸（{r}）": "no dimensions recognised ({r})",
  "仅告警 warning": "warning only",
  "仍缺 {n} 条 open_questions 的回答（ready=false，无 3D）：": "{n} open_questions still unanswered (ready=false, no 3D):",
  "体积 {v} mm³": "volume {v} mm³",
  "修复 {n} 轮": "repair rounds {n}",
  "修复后通过 post_repair": "passed after repair (post_repair)",
  "修复说明：{v}": "fix summary: {v}",
  "值": "Value",
  "停止语音": "Stop voice",
  "健康检查失败: {msg}": "Health check failed: {msg}",
  "原始 open_questions（逐字）：": "raw open_questions (verbatim):",
  "原始说明：{v}": "raw notes: {v}",
  "参数": "Parameter",
  "参数 {p} · 问题 {q}": "parameter {p} · question {q}",
  "可预览": "Previewable",
  "多视图上传失败: {msg}": "Multi-view upload failed: {msg}",
  "多视图最多 6 张（当前 {n} 张）": "Multi-view accepts at most 6 images (got {n})",
  "多视图校验失败 [{code}] HTTP {status}：{msg}": "Multi-view validation failed [{code}] HTTP {status}: {msg}",
  "多视图需要 2–6 张图片（当前 {n} 张）": "Multi-view needs 2–6 images (got {n})",
  "失败": "Failed",
  "失败→修复": "failed → repaired",
  "失败原因：{v}": "failure reason: {v}",
  "失败项 {ids}": "failed checks {ids}",
  "完成：status={status} · pages={n}": "Done: status={status} · pages={n}",
  "完成：status={s} · dimension_recognition.executed={e}": "Done: status={s} · dimension_recognition.executed={e}",
  "完成：view_count={n} · reconstruction_status={s}": "Done: view_count={n} · reconstruction_status={s}",
  "完成：{status} · image_id={id}": "Done: {status} · image_id={id}",
  "实体着色": "Solid shading",
  "实测": "Actual",
  "容差": "Tol.",
  "尚无 PartSpec": "No PartSpec yet",
  "尚无版本": "No versions yet",
  "尚无版本 —— 生成后出现": "No versions yet — they appear after generation",
  "尚未探测，点击上方按钮读取 GET /api/v2/intake/capabilities。": "Not probed yet — click the button above to read GET /api/v2/intake/capabilities.",
  "已回答": "answered",
  "已收到浏览器端转写（{n} 字），已追加到输入框；请核对文字后自行点击「生成」。": "Browser transcript received ({n} chars) and appended to the input box; check the text, then click Generate yourself.",
  "已生成 v{v}（0 次 LLM 调用）": "Generated v{v} (0 LLM calls)",
  "已读取真实能力契约（{v} · external_calls_made={e}）": "Read real capability contract ({v} · external_calls_made={e})",
  "已通过": "Passed",
  "已配置": "configured",
  "引擎 {v}": "Engine {v}",
  "当前": "current",
  "当前 v{v}": "current v{v}",
  "当前可用 v{n}": "current good v{n}",
  "当前浏览器不支持 Web Speech API（Firefox / 部分 WebView 常见）· 已诚实降级，不会伪造转写": "This browser does not provide Web Speech API (common in Firefox / some WebViews) · honestly degraded, no transcript is ever fabricated",
  "当前语言不受支持": "language not supported",
  "待应用 {n} 项改参（0-LLM）": "{n} pending edits (0-LLM)",
  "待确认": "Awaiting confirmation",
  "折叠": "Collapse",
  "拦截原因：": "Block reasons:",
  "探测中…": "Probing…",
  "探测失败: {msg}": "Probe failed: {msg}",
  "提交澄清并构建": "Submit clarification & build",
  "提交澄清（已回答 {a} / {b} 条）…": "Submitting clarification (answered {a} / {b})…",
  "提取失败 [403 LIVE_VLM_NOT_AUTHORIZED]：live 已被 AIS_ENABLE_LIVE_VLM=0 关闭，未发出任何请求；设为 1 并重启后端后可启用。": "Extraction failed [403 LIVE_VLM_NOT_AUTHORIZED]: live is disabled by AIS_ENABLE_LIVE_VLM=0 and no request was sent; set it to 1 and restart the backend to enable.",
  "提取失败 [503 LIVE_VLM_NOT_CONFIGURED]：本机未配置视觉 Key（GEMINI_API_KEY），live 识图未发出任何请求；请先在 .env 配置 Key，或改用 replay 回放。": "Extraction failed [503 LIVE_VLM_NOT_CONFIGURED]: no vision key (GEMINI_API_KEY) is configured on this machine, so live recognition sent no request; configure the key in .env first, or switch to replay.",
  "提取失败: {msg}": "Extraction failed: {msg}",
  "提取失败{code}: {msg}": "Extraction failed{code}: {msg}",
  "改参 {v}": "edits {v}",
  "改参被拒绝: {msg}{extra}{code}": "Parameter edit rejected: {msg}{extra}{code}",
  "新建项目失败: {msg}": "Failed to create project: {msg}",
  "方法": "Method",
  "暂无操作记录": "No operations yet",
  "暂无操作记录：本会话的真实请求与语音操作会按时间显示在这里。": "No operations yet: real requests and voice events from this session appear here in chronological order.",
  "暂无模板": "No templates",
  "期望": "Expected",
  "未做 OCR、未接 VLM、未生成 3D 几何": "no OCR, no VLM, no 3D geometry generated",
  "未回答": "unanswered",
  "未接入多视图 VLM 重建，不生成 3D 几何": "no multi-view VLM reconstruction connected; no 3D geometry generated",
  "未生成任何页面图像 / 几何（诚实降级）": "no page image / geometry generated (honest degradation)",
  "未确认": "unconfirmed",
  "未设模型": "no model set",
  "未配置": "not configured",
  "来源": "Source",
  "查看 repair_log.json 原始 JSON": "View raw repair_log.json",
  "标题": "Title",
  "模板列表加载失败: {msg}": "Failed to load templates: {msg}",
  "正在监听（浏览器端识别，可能外发厂商云端）… 再次点击停止。": "Listening (browser-side recognition; may be sent to the vendor cloud)… click again to stop.",
  "沙箱 {mode}": "Sandbox {mode}",
  "没有修复轮次（首轮即通过 / 或 0-LLM 改参）。": "No repair rounds (passed on first try / or 0-LLM param edit).",
  "没有可用麦克风": "no microphone available",
  "没有检测到语音": "no speech detected",
  "测量 after : {v}": "measure after : {v}",
  "测量 before: {v}": "measure before: {v}",
  "浏览器禁止语音识别服务": "the browser blocked the speech recognition service",
  "浏览器端 Web Speech API 语音输入（可能外发厂商云端，非完全离线）": "Browser-side Web Speech API voice input (may send audio to the vendor cloud — not fully offline)",
  "浏览器语音服务网络不可达（浏览器端识别依赖厂商服务）": "the browser speech service is unreachable (browser-side recognition depends on the vendor service)",
  "浏览器返回错误（见错误码）": "browser returned an error (see code)",
  "渲染器 Canvas 2D 兜底 · 离线": "Renderer Canvas 2D fallback · offline",
  "渲染器 three.js（本地 vendored）": "Renderer three.js (local vendored)",
  "渲染器 {name}": "Renderer {name}",
  "渲染器 原生 WebGL · 离线（无 CDN）": "Renderer native WebGL · offline (no CDN)",
  "澄清失败: {msg}": "Clarification failed: {msg}",
  "澄清结果：{status} · ready={ready}": "Clarification result: {status} · ready={ready}",
  "点击查看 v{n}（只读回退查看）": "Click to view v{n} (read-only rollback view)",
  "状态 {state}": "state {state}",
  "生成中：Clarify/Spec → CodeGen → 沙箱 → C1–C5 …": "Generating: Clarify/Spec → CodeGen → sandbox → C1–C5 …",
  "生成失败: {msg}{code}": "Generation failed: {msg}{code}",
  "硬门禁 gate": "hard gate",
  "确认": "Confirm",
  "确认值必须是数字: {raw}": "Confirmation value must be a number: {raw}",
  "确认失败: {msg}{code}": "Confirmation failed: {msg}{code}",
  "空闲": "Idle",
  "第 {round} 轮 · 失败项 {ids} · {code} · passed_after={passed}": "Round {round} · failed {ids} · {code} · passed_after={passed}",
  "结果": "Result",
  "草图上传失败: {msg}": "Sketch upload failed: {msg}",
  "草图预检失败 [{code}] HTTP {status}：{msg}": "Sketch preflight failed [{code}] HTTP {status}: {msg}",
  "规格就绪": "Spec ready",
  "规格无效": "Spec invalid",
  "规格校验失败": "spec validation failed",
  "该版本没有 repair_log.json": "This version has no repair_log.json",
  "该版本没有自检结果（生成/改参后出现）": "This version has no self-check results (they appear after generation / param edits)",
  "语音后端未接入（backend_connected=false）；本页的 🎙️ 按钮只调用浏览器原生 Web Speech API，可能外发厂商云端、非完全离线。": "No voice backend connected (backend_connected=false); the 🎙️ button on this page only calls the browser's native Web Speech API, which may send audio to the vendor cloud — not fully offline.",
  "语音识别不可用 [{code}]：{detail}。未写入任何文字，也不会伪造转写；可改用文字输入。": "Voice recognition unavailable [{code}]: {detail}. No text was written and no transcript is fabricated; use text input instead.",
  "语音识别初始化失败: {msg}；未写入任何文字。": "Voice recognition init failed: {msg}; no text was written.",
  "语音识别启动失败 [{code}]：{msg}。未写入任何文字。": "Voice recognition failed to start [{code}]: {msg}. No text was written.",
  "语音识别已中止": "voice recognition aborted",
  "语音输入": "Voice input",
  "语音输入不可用：当前浏览器未提供 SpeechRecognition / webkitSpeechRecognition 接口（Firefox / 部分 WebView 常见）。已诚实禁用按钮，不会伪造任何转写文字。": "Voice input unavailable: this browser does not expose SpeechRecognition / webkitSpeechRecognition (common in Firefox / some WebViews). The button is honestly disabled and no transcript is ever fabricated.",
  "语音输入可用（{name} · 浏览器端 Web Speech API）：点击开始、再次点击停止；识别文字只追加到输入框，需你确认后才生成。提示：Chromium 系可能将音频发往浏览器厂商云端服务，非完全离线。": "Voice input available ({name} · browser-side Web Speech API): click to start, click again to stop; the transcript is only appended to the input box and nothing generates until you confirm. Note: Chromium browsers may send audio to the browser vendor's cloud service — not fully offline.",
  "语音输入（不可用）": "Voice input (unavailable)",
  "说明：C5-approx 为射线采样近似最小壁厚（approximate: true），只报 warning，不作合格门、不触发修复。": "Note: C5-approx is a ray-sampling approximate minimum wall thickness (approximate: true); it only reports a warning, is not a pass gate and never triggers repair.",
  "请先新建或选择一个项目": "Create or select a project first",
  "请先选择一个 PDF 文件": "Select a PDF file first",
  "请先选择一张工程图（PNG/JPEG/WebP）": "Select a drawing image first (PNG/JPEG/WebP)",
  "请先选择一张草图图片（PNG/JPEG/WebP）": "Select a sketch image first (PNG/JPEG/WebP)",
  "请确认参数": "Please confirm the parameter",
  "请输入设计需求文字": "Enter the design requirement text",
  "读取版本失败: {msg}": "Failed to load version: {msg}",
  "读取项目列表失败: {msg}": "Failed to load project list: {msg}",
  "跳转 ⑧ 模板与知识库并查看参数 schema": "Open ⑧ Templates & KB and view the parameter schema",
  "输入数值": "Enter a value",
  "还没有项目 —— 在上方新建一个": "No projects yet — create one above",
  "追问中": "clarifying",
  "选择项目并生成，或点击左侧版本查看 3D 预览": "Select a project and generate, or click a version on the left to view the 3D preview",
  "错误码 {code}": "error code {code}",
  "零 LLM/VLM 外呼": "zero LLM/VLM external calls",
  "需人工": "Needs human",
  "项": "ID",
  "预检中（POST /api/v2/intake/sketch）…": "Preflighting (POST /api/v2/intake/sketch)…",
  "麦克风权限被拒绝": "microphone permission denied",
  "（不显示 Key）": " (key never shown)",
  "PNG · live 真联网 / replay / mock": "PNG · live real network / replay / mock",
  "3D 预览 — {label}": "3D Preview — {label}",
  "GLB 模型（glTF 2.0）": "GLB model (glTF 2.0)",
  "HEX 颜色格式应为 #RRGGBB": "HEX color must be in #RRGGBB format",
  "OBJ 模型": "OBJ model",
  "P1 ({x1}, {y1}, {z1}) → P2 ({x2}, {y2}, {z2}) mm": "P1 ({x1}, {y1}, {z1}) → P2 ({x2}, {y2}, {z2}) mm",
  "P1 = ({x}, {y}, {z}) mm · 请点击第二点": "P1 = ({x}, {y}, {z}) mm · click the second point",
  "STL 模型": "STL model",
  "{p} 零件 · {g} 组": "{p} parts · {g} groups",
  "ΔX {dx} · ΔY {dy} · ΔZ {dz} mm": "ΔX {dx} · ΔY {dy} · ΔZ {dz} mm",
  "三角面": "Triangles",
  "三角面 {n} · bbox {bbox} mm · 零件 {p} · 组 {g}": "triangles {n} · bbox {bbox} mm · parts {p} · groups {g}",
  "主光 {key} · 补光 {fill} · 环境光 {ambient} · 预设 {preset}": "Key {key} · Fill {fill} · Ambient {ambient} · Preset {preset}",
  "主光强度": "Key light",
  "仅支持 .stl / .obj / .glb": "Only .stl / .obj / .glb are supported",
  "体积（估算）": "Volume (est.)",
  "全部零件（{n} 件）→ {mat} {hex}": "All parts ({n}) → {mat} {hex}",
  "全部零件（{n} 件）→ 混合材质（{k} 种），选择零件可单独改材质 / 颜色": "All parts ({n}) → mixed materials ({k}); select a part to change it individually",
  "内置装配演示 · 传动支架组件": "Built-in demo assembly · drive bracket",
  "分组": "Group",
  "剖切": "Section",
  "剖切面 {axis} = {v} mm · 保留 {axis} {op} {v} mm 侧 · 断面环 {loops} · 断面积≈{area} mm²": "Section {axis} = {v} mm · keep {axis} {op} {v} mm side · cap loops {loops} · cap area ≈ {area} mm²",
  "包围盒 (mm)": "Bounding box (mm)",
  "反转方向": "Flip side",
  "实体": "Solid",
  "实体+边线": "Solid + edges",
  "展开 / 折叠分组": "Expand / collapse group",
  "工作室": "Studio",
  "已隐藏": "Hidden",
  "应用": "Apply",
  "开启剖切": "Enable section",
  "打开本地模型": "Open local model",
  "整体包围盒：宽 Y": "Overall bbox: width Y",
  "整体包围盒：对角线": "Overall bbox: diagonal",
  "整体包围盒：长 X": "Overall bbox: length X",
  "整体包围盒：高 Z": "Overall bbox: height Z",
  "显示": "Show",
  "显示中": "Visible",
  "显示全部": "Show all",
  "显示模式": "Display mode",
  "暂无模型：载入装配演示或打开本地模型": "No model yet — load the demo assembly or open a local model",
  "未开启剖切": "Section off",
  "未选中零件：点击画布或列表选择": "No part selected — click the canvas or the list",
  "本地模型加载失败: {msg}": "Failed to load local model: {msg}",
  "材质": "Material",
  "材质预设（选中件 / 未选中=全部）": "Material preset (selected part / all if none)",
  "柔和": "Soft",
  "模型": "Model",
  "测量": "Measure",
  "测量方式": "Measurement",
  "测量模式：在画布上依次点击两点（自动吸附最近特征顶点）": "Measure mode: click two points on the canvas (snaps to the nearest feature vertex)",
  "清除测量": "Clear measurement",
  "渲染器 Canvas 2D 软光栅 · 离线（零外部请求）": "Renderer Canvas 2D soft-raster · offline (zero external requests)",
  "灯光": "Lighting",
  "照明预设": "Lighting preset",
  "状态": "State",
  "环境光强度": "Ambient light",
  "线框视图": "Wireframe",
  "组已隐藏": "group hidden",
  "自定义": "Custom",
  "自定义色": "custom color",
  "自定义颜色": "Custom color",
  "自由拾取（画布点两点）": "Free pick (click two points)",
  "补光强度": "Fill light",
  "表面积（估算）": "Surface area (est.)",
  "装配分组": "Assembly groups",
  "距离 {d} mm": "distance {d} mm",
  "载入装配演示": "Load demo assembly",
  "载入装配演示失败: {msg}": "Failed to load demo assembly: {msg}",
  "选中零件 {name} → {mat} {hex}": "Selected part {name} → {mat} {hex}",
  "选中零件：包围盒对角线": "Selected part: bbox diagonal",
  "选中零件：最长外形边": "Selected part: longest edge",
  "选择预设或点击画布拾取两点": "Choose a preset or click two points on the canvas",
  "隐藏": "Hide",
  "隔离": "Isolate",
  "零件属性": "Part properties",
  "需要先选中一个零件，再使用该预设测量": "Select a part first to use this measurement preset",
  "预设 {preset} · ": "Preset {preset} · ",
  "高对比": "High contrast",
  "首页 · 快速开始": "Home · Quick Start",
  "6 个真实入口，点击即用；也可把 STL / OBJ / GLB、图片或 PDF 拖到页面任意位置": "6 real entries, one click each; you can also drag STL / OBJ / GLB, images or PDF anywhere onto the page",
  "收起": "Collapse",
  "首页快速开始": "Home quick start",
  "快速开始入口": "Quick-start entries",
  "新建项目": "New Project",
  "新建项目并聚焦名称输入框": "Create a project and focus the name field",
  "传图识图": "Upload & Recognize Image",
  "切到工程图识别 / 多视图并选择图片": "Switch to drawing recognition / multi-view and pick an image",
  "传 CAD 文件": "Load CAD File",
  "选择 STL / OBJ / GLB 直接送入 3D 查看器": "Pick STL / OBJ / GLB and load it straight into the 3D viewer",
  "文本生成": "Text Generation",
  "聚焦自然语言需求输入，示例提示词一键填入": "Focus the natural-language prompt and fill an example in one click",
  "图片生成 / 概念图": "Image Generation / Concept Art",
  "查看概念图 / 网格路线与诚实能力边界": "See the concept-image / mesh route and honest capability boundaries",
  "打开项目": "Open Project",
  "定位项目列表；空列表时诚实提示新建": "Jump to the project list; an empty list honestly prompts to create one",
  "暂无项目，点此新建": "No projects yet — click here to create one",
  "示例提示词（点击填入）：": "Example prompts (click to fill):",
  "100×60×8 安装板，四角 4×Ø6 通孔（孔心距边 10），四角 R5 圆角": "100×60×8 mounting plate, 4×Ø6 through holes at the corners (10 from the edges), R5 fillets on all four corners",
  "L 形支架 80×50×60，壁厚 6，底板 2×Ø8 安装孔，竖板 1×Ø12 轴孔": "L-bracket 80×50×60, wall 6, base plate with 2×Ø8 mounting holes, upright with 1×Ø12 shaft hole",
  "图片生成 / 概念图 · 诚实能力边界": "Image Generation / Concept Art · Honest Capability Boundary",
  "概念图/网格路线详见调研文档，暂未接入自动重建（文档：docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md；本机没有图生网格（image-to-3D）后端，结论：图生网格只适合外观概念网格，不是精密 CAD）。手绘草图入口仅做质量预检（dimension_recognition=false），不生成 3D。要由图纸得到 3D，请使用上方「工程图 → 3D」上传 PNG / JPEG / WebP。": "Concept image / mesh route: see the research report — automatic reconstruction is not connected yet (doc: docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md; no local image-to-3D (image-to-mesh) backend is installed; conclusion: image-to-mesh only suits visual concept meshes, not precision CAD). The hand-sketch intake is a quality preflight only (dimension_recognition=false) and generates no 3D. To get 3D from a drawing, upload PNG / JPEG / WebP via \"Drawing → 3D\" above.",
  "松开导入模型 / 图片 / 图纸": "Drop to import models / images / drawings",
  "STL / OBJ / GLB → 直接载入 3D 查看器 · PNG / JPG / WebP → 工程图识别 · PDF → C1 页数预检": "STL / OBJ / GLB → load straight into the 3D viewer · PNG / JPG / WebP → drawing recognition · PDF → C1 page pre-check",
  "不支持的格式（.dwg / .exe / .txt 等）会被诚实拒收并记入底栏日志": "Unsupported formats (.dwg / .exe / .txt, etc.) are honestly rejected and recorded in the bottom log",
  "拖拽导入引导": "Drag-and-drop import guide",
  "载入失败：3D 查看器不可用": "Load failed: 3D viewer unavailable",
  "已载入 {fmt} 模型：三角面 {n} · 零件 {p} · bbox {bbox} mm": "Loaded {fmt} model: {n} triangles · {p} parts · bbox {bbox} mm",
  "载入失败：{msg}": "Load failed: {msg}",
  "已接收图片：{name} · {w}×{h} px · 已切换至工程图识别入口（未自动上传，点击「上传并提取」才会调用 API）": "Image received: {name} · {w}×{h} px · switched to the drawing-recognition intake (not uploaded; the API is only called when you click \"Upload & Extract\")",
  "已接收图片：{name} · 尺寸未知 · 已切换至工程图识别入口（未自动上传，点击「上传并提取」才会调用 API）": "Image received: {name} · size unknown · switched to the drawing-recognition intake (not uploaded; the API is only called when you click \"Upload & Extract\")",
  "已分流至工程图识别：图片 {w}×{h} px（未调用 API）": "Routed to drawing recognition: image {w}×{h} px (no API call)",
  "已分流至工程图识别：图片 {name}（尺寸未知，未调用 API）": "Routed to drawing recognition: image {name} (size unknown, no API call)",
  "已识别 PDF 文件：{name}（{size}）— 请在下方「PDF 工程图上传校验」点击「校验并解析 PDF」做页数预检（最多 64 页，单次最多 8 页）": "PDF recognized: {name} ({size}) — click \"Validate & Parse PDF\" below under \"PDF Drawing Validation\" for the page pre-check (max 64 pages, up to 8 per run)",
  "已识别 PDF 文件，请在 C1 入口点击「校验并解析 PDF」进行页数预检": "PDF recognized — click \"Validate & Parse PDF\" in the C1 intake for the page pre-check",
  "已拒收：暂不支持原生 DWG，请先转为 DXF/STEP": "Rejected: native DWG is not supported yet — please convert to DXF/STEP first",
  "已拒收：不支持的格式 {ext}": "Rejected: unsupported format {ext}"
};

  var current = "zh";
  var textStore = null;  // WeakMap<Text, original zh text>
  var attrStore = null;  // WeakMap<Element, { attrName: original zh value }>

  function hasOwn(obj, key) {
    return Object.prototype.hasOwnProperty.call(obj, key);
  }

  function readStored() {
    try {
      var v = window.localStorage.getItem(STORAGE_KEY);
      return SUPPORTED.indexOf(v) >= 0 ? v : "zh";
    } catch (e) {
      return "zh";
    }
  }

  function writeStored(lang) {
    try {
      window.localStorage.setItem(STORAGE_KEY, lang);
    } catch (e) {
      /* storage unavailable: language still applies for this page view */
    }
  }

  function interpolate(tpl, params) {
    if (!params) return tpl;
    return String(tpl).replace(/\{(\w+)\}/g, function (m, k) {
      return params[k] === undefined || params[k] === null ? m : String(params[k]);
    });
  }

  // Translate a zh source string to the active language (falls back to zh).
  function t(zh, params) {
    var src = zh === undefined || zh === null ? "" : String(zh);
    var out = current === "en" && hasOwn(EN, src) ? EN[src] : src;
    return interpolate(out, params);
  }

  function translateTextNodes(el) {
    if (!el || !el.childNodes) return;
    for (var n = el.firstChild; n; n = n.nextSibling) {
      if (n.nodeType !== 3) continue;
      var raw = n.nodeValue;
      if (!/\S/.test(raw)) continue;
      var orig = textStore.get(n);
      if (orig === undefined) {
        orig = raw;
        textStore.set(n, orig);
      }
      var m = orig.match(/^(\s*)([\s\S]*?)(\s*)$/);
      var core = m[2];
      if (current === "en" && hasOwn(EN, core)) n.nodeValue = m[1] + EN[core] + m[3];
      else n.nodeValue = orig;
    }
  }

  function translateAttr(el, attr) {
    var store = attrStore.get(el);
    if (!store) {
      store = {};
      attrStore.set(el, store);
    }
    if (!hasOwn(store, attr)) store[attr] = el.getAttribute(attr) || "";
    var orig = store[attr];
    var core = String(orig).trim();
    el.setAttribute(attr, current === "en" && hasOwn(EN, core) ? EN[core] : orig);
  }

  function apply(root) {
    if (typeof document === "undefined") return;
    root = root || document;
    var lang = current === "en" ? "en" : "zh-CN";
    if (document.documentElement) document.documentElement.lang = lang;
    var i;
    var els = root.querySelectorAll("[data-i18n]");
    for (i = 0; i < els.length; i++) translateTextNodes(els[i]);
    var phs = root.querySelectorAll("[data-i18n-placeholder]");
    for (i = 0; i < phs.length; i++) translateAttr(phs[i], "placeholder");
    var tts = root.querySelectorAll("[data-i18n-title]");
    for (i = 0; i < tts.length; i++) translateAttr(tts[i], "title");
    var als = root.querySelectorAll("[data-i18n-aria-label]");
    for (i = 0; i < als.length; i++) translateAttr(als[i], "aria-label");
    var sels = root.querySelectorAll("[data-i18n-options]");
    for (i = 0; i < sels.length; i++) {
      var opts = sels[i].querySelectorAll("option");
      for (var j = 0; j < opts.length; j++) translateTextNodes(opts[j]);
    }
    var btns = document.querySelectorAll("#lang-switch .lang-btn");
    for (i = 0; i < btns.length; i++) {
      var on = btns[i].getAttribute("data-lang") === current;
      btns[i].classList.toggle("active", on);
      btns[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
  }

  function setLang(lang) {
    if (SUPPORTED.indexOf(lang) < 0) lang = "zh";
    current = lang;
    writeStored(lang);
    apply(document);
    try {
      document.dispatchEvent(new CustomEvent("ais:langchange", { detail: { lang: lang } }));
    } catch (e) {
      try {
        document.dispatchEvent(new Event("ais:langchange"));
      } catch (e2) {
        /* dispatch unavailable: static text already applied */
      }
    }
  }

  function getLang() {
    return current;
  }

  function bindSwitch() {
    var box = document.getElementById("lang-switch");
    if (!box) return;
    var btns = box.querySelectorAll(".lang-btn");
    for (var i = 0; i < btns.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () {
          setLang(btn.getAttribute("data-lang") || "zh");
        });
      })(btns[i]);
    }
  }

  function init() {
    if (typeof document === "undefined") return;
    textStore = new WeakMap();
    attrStore = new WeakMap();
    current = readStored();
    bindSwitch();
    apply(document);
  }

  function keys() {
    return Object.keys(EN);
  }

  window.AISI18N = {
    STORAGE_KEY: STORAGE_KEY,
    t: t,
    tr: t,
    getLang: getLang,
    setLang: setLang,
    apply: apply,
    keys: keys,
    EN: EN
  };

  if (typeof document !== "undefined" && document.addEventListener) {
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
    else init();
  }
})();
