"""D5：界面补齐（首页六入口 + 拖拽文件进工作区 + 真无头 Chromium E2E 截图）契约单测。

覆盖：
  * ``ais/web/index.html``：首页六入口面板（🏠 标题 / 6 张带图标+标题+说明的卡片 / 一键收起-再展开 /
    空项目诚实提示 / 示例提示词 / 概念图诚实边界 / 拖拽引导遮罩）全部标记，旧 11 tab + D1 查看器零回归、
    零外链、零重复 id；
  * ``ais/web/i18n.js``：EN 字典零缺失覆盖 index.html 全部 data-i18n / data-i18n-placeholder /
    data-i18n-aria-label / data-zh 与 app.js 全部中文动态文案，EN 值非空且不含中文；
  * ``ais/web/app.js``：6 个入口全部真实接线（新建项目聚焦 / 传图识图真实触发 #drawing-file 文件选择器 /
    传 CAD 文件真实触发 #viewer-file 并送入 D1 查看器 / 文本生成聚焦 + 示例提示词一键填入 / 概念图诚实边界 /
    打开项目空列表提示与已有项目高亮）；工作区拖拽 dragenter / dragover / dragleave / drop 全链路 +
    真实分流（STL/OBJ/GLB → D1 查看器并记日志；PNG/JPG/JPEG/WebP → 工程图识别并回显文件名/尺寸、
    不自动外呼；PDF → C1 PDF 校验入口；DWG 诚实拒收并提示转 DXF/STEP；其它扩展名诚实拒收），
    底栏日志支持文件条目标题（statusText / ok）与英文动态重译；
  * ``ais/web/styles.css``：首页六入口 / 拖拽浮层 / 提示框 / 390px 移动端自适应样式，零外链；
  * 全部前端 JS 通过 ``node --check``；D1 查看器 ``viewer.js`` 与 ``phase_panels.js`` 零改动零回归；
  * 真实 FastAPI app 静态资源提供 D5 新标记；
  * 新增 ``scripts/verify_d5_home_hub_e2e.py`` 存在并含 4 张截图名 + 0 报错 / 0 外呼断言 token；
  * 11 个受保护文件 + ``ais/server.py`` 相对新基线 ``9cb6f1f9a34869b1bcb1eef5e0889cea32ba1de3``
    （origin/main，含 D1 查看器 + D2 提示词工程 + D3 导出 + D4 工程文档；原基线
    ``8c2deb92075c5d1f055ae7f8fe32c7063f7eefe9``（仅 D1 + D2））严格 0 字节改动；零新依赖（``pyproject.toml`` 0 字节）；
  * 新增 / 修改文件零本机路径 / 零密钥，``docs/PROGRESS.md`` 顶部含 D5 记录行（D2 行仍紧随其后是 D1 行）。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "ais" / "web"
INDEX = WEB_DIR / "index.html"
APP_JS = WEB_DIR / "app.js"
VIEWER_JS = WEB_DIR / "viewer.js"
I18N_JS = WEB_DIR / "i18n.js"
PANELS_JS = WEB_DIR / "phase_panels.js"
STYLES = WEB_DIR / "styles.css"
E2E_SCRIPT = REPO_ROOT / "scripts" / "verify_d5_home_hub_e2e.py"
BASE_COMMIT = "9cb6f1f9a34869b1bcb1eef5e0889cea32ba1de3"  # 原基线（D5 开发期）：8c2deb92075c5d1f055ae7f8fe32c7063f7eefe9
CJK = re.compile(r"[\u4e00-\u9fff]")

PROTECTED = [
    "ais/llm/prompts.py",
    "ais/checks/assertions.py",
    "docs/schema/prompt_lock.m3_v2.json",
    "docs/schema/prompt_lock.m3_v3.json",
    "docs/schema/prompt_lock.m3_v4.json",
    ".github/workflows/ci.yml",
    "docs/schema/cloud_contract.v1.schema.json",
    "docs/schema/cloud_contract.v1_1.schema.json",
    "docs/schema/cloud_contract.v1_2.schema.json",
    "pyproject.toml",
    "ais/assembly/drawing_svg.py",
]

EXTERNAL_MARKERS = ("http://", "https://", "cdn.", "unpkg", "jsdelivr", "esm.sh", "skypack")

SIX_CARD_IDS = (
    "home-card-new-project",
    "home-card-image",
    "home-card-cad",
    "home-card-text",
    "home-card-concept",
    "home-card-projects",
)
SIX_ACTIONS = ("new-project", "image-intake", "cad-file", "text-generate", "concept-image", "open-project")


def _node() -> Path | None:
    for parent in REPO_ROOT.parents:
        cand = parent / ".tools" / "node22" / "bin" / "node"
        if cand.exists():
            return cand
    found = shutil.which("node")
    return Path(found) if found else None


def _en_dict() -> dict[str, str]:
    js = I18N_JS.read_text(encoding="utf-8")
    m = re.search(r"var EN = (\{.*?\n\});\n", js, re.S)
    assert m, "i18n.js must embed `var EN = {...};` JSON dictionary"
    data = json.loads(m.group(1))
    assert isinstance(data, dict) and data
    return data


class _I18nSourceParser(HTMLParser):
    """Collect zh source strings referenced by data-i18n / placeholder / aria-label / data-zh."""

    VOID = {"br", "img", "input", "meta", "link", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.texts: set[str] = set()
        self.attrs: set[str] = set()
        self.arias: set[str] = set()
        self.zh_opts: set[str] = set()
        self._buf: dict[int, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        has_i18n = "data-i18n" in ad
        if has_i18n:
            self._buf[len(self.stack)] = []
        if "data-i18n-placeholder" in ad and ad.get("placeholder"):
            self.attrs.add(ad["placeholder"])
        if "data-i18n-aria-label" in ad and ad.get("aria-label"):
            self.arias.add(ad["aria-label"])
        if "data-zh" in ad:
            self.zh_opts.add(ad["data-zh"])
        if tag not in self.VOID:
            self.stack.append((tag, has_i18n))

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        while self.stack:
            t, has_i18n = self.stack.pop()
            if has_i18n and len(self.stack) in self._buf:
                buf = "".join(self._buf.pop(len(self.stack))).strip()
                if buf:
                    self.texts.add(buf)
            if t == tag:
                break

    def handle_data(self, data):
        if not self.stack:
            return
        idx = len(self.stack) - 1
        if self.stack[idx][1]:
            self._buf.setdefault(idx, []).append(data)


# --------------------------------------------------------------------------- #
# 1. index.html: home hub six entries + drag-drop overlay, D1 / 11 tabs intact
# --------------------------------------------------------------------------- #
def test_index_html_has_home_hub_six_entries_and_drop_overlay():
    html = INDEX.read_text(encoding="utf-8")
    for token in (
        'id="home-hub"',
        'id="btn-home-hub-toggle"',
        'aria-controls="home-hub-body"',
        'id="home-hub-toggle-collapse"',
        'id="home-hub-toggle-expand"',
        'id="home-hub-body"',
        'id="home-hub-grid"',
        "首页 · 快速开始",
        "6 个真实入口，点击即用",
        "收起",
        # six cards with icons / titles / one-line descriptions
        *[f'id="{cid}"' for cid in SIX_CARD_IDS],
        *[f'data-home-action="{act}"' for act in SIX_ACTIONS],
        "新建项目",
        "新建项目并聚焦名称输入框",
        "传图识图",
        "切到工程图识别 / 多视图并选择图片",
        "传 CAD 文件",
        "选择 STL / OBJ / GLB 直接送入 3D 查看器",
        "文本生成",
        "聚焦自然语言需求输入，示例提示词一键填入",
        "图片生成 / 概念图",
        "查看概念图 / 网格路线与诚实能力边界",
        "打开项目",
        "定位项目列表；空列表时诚实提示新建",
        # entry 1/6: empty project hint
        'id="project-empty-hint"',
        'id="btn-project-empty-new"',
        "暂无项目，点此新建",
        # entry 2: image intake echo
        'id="drawing-picked-hint"',
        # entry 4: example prompts (one-click fill)
        'id="chat-example-prompts"',
        'id="chat-example-plate"',
        'id="chat-example-bracket"',
        "100×60×8 安装板，四角 4×Ø6 通孔（孔心距边 10），四角 R5 圆角",
        "L 形支架 80×50×60，壁厚 6，底板 2×Ø8 安装孔，竖板 1×Ø12 轴孔",
        # entry 5: honest concept / img2mesh boundary panel + sketch channel
        'id="home-concept-panel"',
        "概念图/网格路线详见调研文档，暂未接入自动重建",
        "docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md",
        'id="c1-sketch-channel"',
        # drop routing hints
        'id="pdf-drop-hint"',
        'id="c1-pdf-channel"',
        'id="c1-pdf-file"',
        # global drag overlay
        'id="drop-overlay"',
        "松开导入模型 / 图片 / 图纸",
        "STL / OBJ / GLB → 直接载入 3D 查看器 · PNG / JPG / WebP → 工程图识别 · PDF → C1 页数预检",
        "不支持的格式（.dwg / .exe / .txt 等）会被诚实拒收并记入底栏日志",
    ):
        assert token in html, f"missing D5 HTML token: {token}"
    # six cards each carry an emoji icon
    assert html.count('class="home-card-ico"') == 6
    assert html.count('class="home-card"') == 6
    assert html.count('data-home-action=') == 6

    # old 11 tabs / dock / D1 viewer / log panel zero regression
    assert html.count('class="tab-btn') == 11
    assert html.count('class="dock-tab"') == 11
    assert html.count("data-tab-page=") == 11
    for token in (
        'id="viewer-side"',
        'id="shade-mode"',
        'id="vt-pane-section"',
        'id="viewer-groups"',
        'id="viewer-file"',
        'accept=".stl,.obj,.glb"',
        'id="viewer-part-info"',
        'id="bottom-log-panel"',
        'id="lang-switch"',
        'id="c1-intake"',
        'id="drawing-intake"',
        "/static/viewer.js",
        "/static/i18n.js",
    ):
        assert token in html, f"missing existing token (regression): {token}"

    # zero external references
    for bad in EXTERNAL_MARKERS:
        assert bad not in html.lower(), f"index.html contains external reference: {bad}"
    # no duplicate element ids
    ids = re.findall(r'\bid="([^"]+)"', html)
    dups = sorted({i for i in ids if ids.count(i) > 1})
    assert not dups, f"duplicate element ids in index.html: {dups}"


# --------------------------------------------------------------------------- #
# 2. i18n.js: zero missing EN translation (HTML + dynamic app.js copy)
# --------------------------------------------------------------------------- #
def test_i18n_js_covers_every_d5_string_with_zero_cjk_in_en():
    en = _en_dict()
    assert len(en) >= 446, f"EN dictionary unexpectedly shrank: {len(en)}"
    html = INDEX.read_text(encoding="utf-8")
    parser = _I18nSourceParser()
    parser.feed(html)
    for label, keys in (("data-i18n", parser.texts), ("placeholder", parser.attrs), ("aria-label", parser.arias), ("data-zh", parser.zh_opts)):
        missing = sorted(k for k in keys if k not in en)
        assert not missing, f"index.html {label} keys missing from EN dictionary: {missing[:10]}"

    app = APP_JS.read_text(encoding="utf-8")
    dyn_missing = []
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', app):
        s = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        if CJK.search(s) and s not in en:
            if s.endswith("-status") or s.startswith(" / ") or s.startswith(" — "):
                continue
            dyn_missing.append(s)
    assert not dyn_missing, f"app.js zh copy missing EN translation: {dyn_missing[:10]}"

    for k, v in en.items():
        assert isinstance(v, str) and v.strip(), f"empty EN value for: {k!r}"
        assert not CJK.search(v), f"untranslated CJK in EN value for {k!r}: {v!r}"

    # spot-check the D5 English copy is really translated (not placeholder)
    assert en["首页 · 快速开始"] == "Home · Quick Start"
    assert en["收起"] == "Collapse"
    assert en["松开导入模型 / 图片 / 图纸"] == "Drop to import models / images / drawings"
    assert "DXF/STEP" in en["已拒收：暂不支持原生 DWG，请先转为 DXF/STEP"]
    assert "Concept image / mesh route" in en["概念图/网格路线详见调研文档，暂未接入自动重建（文档：docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md；本机没有图生网格（image-to-3D）后端，结论：图生网格只适合外观概念网格，不是精密 CAD）。手绘草图入口仅做质量预检（dimension_recognition=false），不生成 3D。要由图纸得到 3D，请使用上方「工程图 → 3D」上传 PNG / JPEG / WebP。"]
    assert "Loaded {fmt} model" in en["已载入 {fmt} 模型：三角面 {n} · 零件 {p} · bbox {bbox} mm"]


# --------------------------------------------------------------------------- #
# 3. app.js: six home entries wired to real interactions (no dead buttons)
# --------------------------------------------------------------------------- #
def test_app_js_wires_six_home_entries_with_real_actions():
    js = APP_JS.read_text(encoding="utf-8")
    for token in (
        "bindHomeHub",
        "bindWorkspaceDnd",
        "setHomeHubExpanded",
        "homeState",
        "homeActionNewProject",
        "homeActionImageIntake",
        "homeActionCadFile",
        "homeActionTextGenerate",
        "homeActionConceptImage",
        "homeActionOpenProject",
        "HOME_EXAMPLE_PROMPTS",
        "flashHomeHighlight",
        "scrollToEl",
        "switchToTab",
        'data-home-action',
        "home-hub-toggle-collapse",
        "home-hub-toggle-expand",
        "btn-project-empty-new",
        # entry 1: focus the new-project input
        '"new-project-title"',
        "focus({ preventScroll: true })",
        # entry 2/3: real native file chooser triggers
        'var input = $("drawing-file");',
        "input.click();",
        '$("viewer-file")',
        # entry 4: example prompt one-click fill
        "chat-example-prompts",
        "design-text",
        # entry 5: honest concept panel + sketch channel
        "home-concept-panel",
        "c1-sketch-channel",
        # entry 6: empty hint + highlight existing project
        "project-empty-hint",
        "project-list",
        "home-highlight",
        "homeActionOpenProject();",
    ):
        assert token in js, f"app.js missing D5 home-hub wiring token: {token}"
    # every data-home-action in html has a real branch in app.js
    html = INDEX.read_text(encoding="utf-8")
    actions = re.findall(r'data-home-action="([^"]+)"', html)
    assert tuple(actions) == SIX_ACTIONS
    for act in actions:
        assert f'action === "{act}"' in js, f"no real handler branch for home action: {act}"
    # entry 2 must switch the drawing intake into view and trigger the file input
    assert 'homeActionImageIntake' in js and 'flashHomeHighlight(box)' in js
    # entry 5 honest copy exists as dynamic / static copy
    assert "概念图/网格路线详见调研文档，暂未接入自动重建" in html
    # the example prompts fill exact prompt text defined for both languages
    assert "100×60×8 mounting plate, 4×Ø6 through holes at the corners (10 from the edges), R5 fillets on all four corners" in js
    assert "L-bracket 80×50×60, wall 6, base plate with 2×Ø8 mounting holes, upright with 1×Ø12 shaft hole" in js


# --------------------------------------------------------------------------- #
# 4. app.js: workspace drag & drop with real per-extension routing + log
# --------------------------------------------------------------------------- #
def test_app_js_implements_drag_and_drop_with_real_routing_and_log():
    js = APP_JS.read_text(encoding="utf-8")
    for token in (
        'addEventListener("dragenter"',
        'addEventListener("dragover"',
        'addEventListener("dragleave"',
        'addEventListener("drop"',
        "hasDragFiles",
        "dndState",
        "setDropOverlay",
        'setAttribute("aria-hidden"',
        "handleDroppedFiles",
        "routeDroppedFile",
        "handleDroppedImage",
        "handleDroppedPdf",
        "rejectDroppedFile",
        "readImageDimensions",
        "assignInputFile",
        "showDrawingPicked",
        "renderDropHints",
        "onDrawingFilePicked",
        "humanFileSize",
        "homeLogFile",
        "logStatusLabel",
        "e.ok !== undefined",
        "e.statusText !== undefined",
        'dropEffect = "copy"',
        "dt.files",
        "new DataTransfer()",
        # real routing sets
        'var DND_MODEL_EXT = [".stl", ".obj", ".glb"]',
        'var DND_IMAGE_EXT = [".png", ".jpg", ".jpeg", ".webp"]',
        'if (ext === ".pdf")',
        'if (ext === ".dwg")',
        # real PNG / JPEG / WebP header parsing
        "0x89", "0x50", "0x4e", "0x47",
        "0xff", "0xd8", "0xc0", "0xcf",
        "0x56", "0x50", "0x38", "0x4c", "0x58",
        # honest statuses written to the live log
        "已拒收：暂不支持原生 DWG，请先转为 DXF/STEP",
        "已拒收：不支持的格式 {ext}",
        "已分流至工程图识别：图片 {w}×{h} px（未调用 API）",
        "已识别 PDF 文件，请在 C1 入口点击「校验并解析 PDF」进行页数预检",
        "已载入 {fmt} 模型：三角面 {n} · 零件 {p} · bbox {bbox} mm",
        "载入失败：{msg}",
        "已接收图片：{name} · {w}×{h} px · 已切换至工程图识别入口（未自动上传，点击「上传并提取」才会调用 API）",
    ):
        assert token in js, f"app.js missing D5 drag-and-drop token: {token}"
    # real import helper shared by picker + drop
    assert "async function importViewerFile(file, method)" in js
    assert 'await importViewerFile(file, "FILE");' in js
    assert 'importViewerFile(file, "DROP")' in js
    # image drop never calls an API: no fetch inside handleDroppedImage / handleDroppedPdf
    img_fn = js[js.index("async function handleDroppedImage"): js.index("function handleDroppedPdf")]
    pdf_fn = js[js.index("function handleDroppedPdf"): js.index("function rejectDroppedFile")]
    reject_fn = js[js.index("function rejectDroppedFile"): js.index("function routeDroppedFile")]
    assert "fetch(" not in img_fn and "fetch(" not in pdf_fn and "fetch(" not in reject_fn
    # file drop outcomes auto-expand the bottom live log panel
    assert js.count("setLogExpanded(true)") >= 4
    # zero external references / CDN
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js.lower(), f"app.js contains external reference: {bad}"


# --------------------------------------------------------------------------- #
# 5. styles.css: D5 hub + overlay + mobile rules (offline, no url())
# --------------------------------------------------------------------------- #
def test_styles_css_has_d5_hub_and_drop_overlay_rules():
    css = STYLES.read_text(encoding="utf-8")
    for token in (
        ".home-hub",
        ".home-hub.collapsed",
        ".home-hub-body",
        ".home-hub-grid",
        ".home-card",
        ".home-card-ico",
        ".home-card-title",
        ".home-card-desc",
        "white-space: normal",
        ".home-highlight",
        ".project-empty-hint",
        ".drop-picked-hint",
        ".chat-example",
        ".home-example-chip",
        ".home-concept-panel",
        ".drop-overlay",
        ".drop-overlay-card",
        "pointer-events: none",
        ".home-hub-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }",
        "@media (max-width: 760px)",
    ):
        assert token in css, f"styles.css missing D5 rule: {token}"
    for bad in ("http://", "https://", "@import", "url("):
        assert bad not in css.lower(), f"styles.css must stay offline, found: {bad}"


# --------------------------------------------------------------------------- #
# 6. all web JS pass node --check; viewer.js & phase_panels.js untouched
# --------------------------------------------------------------------------- #
def test_all_web_js_pass_node_check():
    node = _node()
    if node is None:
        pytest.skip("node binary not available for JS syntax check")
    for fname in ("i18n.js", "app.js", "viewer.js", "phase_panels.js"):
        proc = subprocess.run([str(node), "--check", str(WEB_DIR / fname)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr or proc.stdout}"


def test_d1_viewer_and_phase_panels_js_are_byte_identical_to_base():
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/web/viewer.js", "ais/web/phase_panels.js"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"D5 must not touch viewer.js / phase_panels.js: {diff.stdout}"


# --------------------------------------------------------------------------- #
# 7. E2E verifier script contract
# --------------------------------------------------------------------------- #
def test_d5_e2e_script_present_with_required_screenshots_and_assertions():
    assert E2E_SCRIPT.is_file()
    text = E2E_SCRIPT.read_text(encoding="utf-8")
    for token in (
        "01-home-hub-zh-1440.png",
        "02-home-hub-en-1440.png",
        "03-drag-drop-overlay-and-loaded.png",
        "04-mobile-390.png",
        "e2e-report.json",
        "console_errors",
        "page_errors",
        "failed_requests",
        "external_requests",
        "0 console errors",
        "0 page errors",
        "0 failed requests",
        "0 external network requests",
        "1440",
        "390",
        "expect_file_chooser",
        "dragenter",
        "dragover",
        "dragleave",
        '"drop"',
        "DataTransfer",
        "DragEvent",
        "drop-overlay",
        "home-card-new-project",
        "home-card-image",
        "home-card-cad",
        "home-card-text",
        "home-card-concept",
        "home-card-projects",
        "project-empty-hint",
        "暂不支持原生 DWG，请先转为 DXF/STEP",
        "已拒收：不支持的格式 .exe",
        "64×48",
        "松开导入模型 / 图片 / 图纸",
        "概念图/网格路线详见调研文档，暂未接入自动重建",
        "Home · Quick Start",
    ):
        assert token in text, f"missing D5 E2E verifier token: {token}"
    # zero external URLs in the verifier source (loopback only)
    assert "https://" not in text
    assert "127.0.0.1" in text


# --------------------------------------------------------------------------- #
# 8. protected files + ais/server.py strictly 0 bytes vs base commit
# --------------------------------------------------------------------------- #
def test_protected_files_and_server_py_zero_byte_diff_vs_base():
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    assert len(PROTECTED) == 11
    diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed vs base: {diff.stdout}"
    changed = subprocess.run(["git", "status", "--porcelain", "--", *PROTECTED], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files touched: {changed.stdout}"
    # 统一挂载 D 系列棒：ais/server.py 单列为「只增不删、最多 +12 行」（D2/D3/D4/D7 各 3 行）
    server_diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 12, f"ais/server.py added more than the allowed 12 mount lines (D2 + D3 + D4 + D7): {server_diff.stdout}"
    assert (REPO_ROOT / "ais" / "server.py").stat().st_size > 0


def test_pyproject_untouched_and_zero_new_dependencies():
    diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", "pyproject.toml"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    if diff.returncode != 0:
        pytest.skip("git not available")
    assert diff.returncode == 0 and diff.stdout.strip() == "", f"pyproject.toml changed: {diff.stdout}"
    import ast

    allowed_top = {
        "__future__", "argparse", "base64", "json", "os", "re", "shutil", "socket", "struct", "subprocess",
        "sys", "tempfile", "threading", "time", "traceback", "zlib", "html.parser", "pathlib", "typing",
        "pytest", "fastapi", "html",
    }
    for rel in ("scripts/verify_d5_home_hub_e2e.py", "tests/unit/test_d5_home_hub_and_dnd.py"):
        tree = ast.parse((REPO_ROOT / rel).read_text(encoding="utf-8"))
        mods = set()
        for node in tree.body:
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        extra = mods - allowed_top
        assert not extra, f"{rel} added unexpected top-level imports: {sorted(extra)}"


# --------------------------------------------------------------------------- #
# 9. real FastAPI app serves D5 static assets
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def d5_client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from ais.config import load_settings
    from ais.server import create_app

    root = tmp_path_factory.mktemp("d5-home-hub")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    return TestClient(app)


def test_server_serves_d5_home_hub_and_drop_assets(d5_client):
    idx = d5_client.get("/")
    assert idx.status_code == 200
    for token in ('id="home-hub"', 'id="home-hub-grid"', 'id="drop-overlay"', 'id="home-concept-panel"', 'id="project-empty-hint"'):
        assert token in idx.text, f"served index missing {token}"
    i18n = d5_client.get("/static/i18n.js")
    assert i18n.status_code == 200 and "Home · Quick Start" in i18n.text and "Drop to import models / images / drawings" in i18n.text
    appjs = d5_client.get("/static/app.js")
    assert appjs.status_code == 200 and "bindWorkspaceDnd" in appjs.text and "handleDroppedPdf" in appjs.text
    css = d5_client.get("/static/styles.css")
    assert css.status_code == 200 and ".home-hub-grid" in css.text and ".drop-overlay" in css.text


# --------------------------------------------------------------------------- #
# 10. hygiene + PROGRESS D5 line
# --------------------------------------------------------------------------- #
def test_new_and_modified_files_have_no_local_paths_or_secrets():
    files = [INDEX, APP_JS, I18N_JS, STYLES, E2E_SCRIPT, Path(__file__).resolve()]
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
    ]
    for f in files:
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad!r}"
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    new_line = next((ln for ln in progress.splitlines() if "D5：界面补齐" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少 D5 界面补齐记录行"
    for bad in forbidden:
        assert bad not in new_line, f"PROGRESS D5 line contains forbidden marker: {bad!r}"


def test_progress_md_d5_line_sits_on_top_and_d2_d1_pair_intact():
    lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    idx_status = next(i for i, ln in enumerate(lines) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in lines[idx_status + 1:] if ln.startswith("- **")]
    d5_index = next((i for i, ln in enumerate(bullets) if "D5：界面补齐" in ln), -1)
    d4_index = next((i for i, ln in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3_index = next((i for i, ln in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2_index = next((i for i, ln in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    d1_index = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    # 相对顺序（按神里绫华 #635 同口径最小放宽）：允许更新的条目（如 D6）排在 D5 上面，
    # 但 D5 行仍须高于 D4 且 D5→D4→D3→D2→D1 链保持连续。
    assert d5_index >= 0, f"D5 line missing under 当前状态"
    assert d4_index == d5_index + 1 and d3_index == d4_index + 1 and d2_index == d3_index + 1 and d1_index == d2_index + 1, (
        f"D5→D4→D3→D2→D1 chain broken: d5={d5_index}, d4={d4_index}, d3={d3_index}, d2={d2_index}, d1={d1_index}")
    line = bullets[d5_index]
    for token in (
        "D5：界面补齐",
        "feat/d5-home-hub-and-dragdrop",
        "9cb6f1f",
        "8c2deb9",
        "ais/web/index.html",
        "ais/web/app.js",
        "ais/web/i18n.js",
        "ais/web/styles.css",
        "scripts/verify_d5_home_hub_e2e.py",
        "tests/unit/test_d5_home_hub_and_dnd.py",
        "0 字节",
        "87/87",
        "01-home-hub-zh-1440.png",
        "02-home-hub-en-1440.png",
        "03-drag-drop-overlay-and-loaded.png",
        "04-mobile-390.png",
        "2,131",
        "2,126",
        "verify_d1_viewer_e2e.py",
        "verify_c3_pro_ui_e2e.py",
    ):
        assert token in line, f"PROGRESS D5 line missing token: {token}"
    assert line.rstrip().endswith("| 后台任务（执行小唐12 的 brief） |")
    assert "/work" + "space" not in line and ".scra" + "tch" not in line
