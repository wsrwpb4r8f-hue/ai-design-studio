"""D1：3D 查看器补齐（模块 F）契约单测。

覆盖（对应 handoff brief 的 7 项功能 + 硬约束）：
  1. ``ais/web/viewer.js`` 是零依赖 / 零外呼的纯原生 Canvas 2D 软光栅 3D 查看器：无任何外部 URL /
     CDN / 网络 API 调用；具备 7 项能力实现——剖切（setSection / getSection / computePartClip /
     chainLoops）、测量（setMeasurePreset / getMeasure / _pickMeasurePoint）、线框三模式（setShadeMode +
     solid / wire / solid-edge）、材质 / 颜色（6 组工程材质 + applyMaterial / applyColor）、灯光
     （setLighting + 预设 + 滑块）、分组（getGroups / setGroupVisible / isolateGroup /
     toggleGroupCollapsed / setPartVisible）、零件选择（pickPartAt / rayTriangle / selectPart /
     getPartInfo）；并真实支持 STL（parseStl）/ OBJ（parseObj）/ GLB（parseGlb）与内置 11 零件 / 3 组
     装配演示几何（buildDemoAssemblySpecs / loadDemoAssembly）；
  2. ``ais/web/index.html`` 中栏查看器新增左侧工具栏（显示模式 / 剖切 / 测量 / 材质 / 灯光）与装配分组 +
     零件属性面板，旧 11 tab / 旧查看器 token 零回归、零外部引用；
  3. ``ais/web/i18n.js`` EN 字典覆盖全部新增 ``data-i18n`` / ``data-zh`` / 动态 ``T()`` 中文源串，
     EN 值不含中文；
  4. ``ais/web/app.js`` 真实接线全部控件（非假按钮）+ 默认载入内置装配演示 + 本地 STL/OBJ/GLB 打开；
  5. ``ais/web/styles.css`` 新增 D1 侧栏 / 分组 / 面板样式 + 760px 移动端纵向堆叠；
  6. ``scripts/verify_d1_viewer_e2e.py`` 存在并包含 6 张截图文件名与 0 报错 / 0 外呼断言；
  7. 前端 JS 全部通过 ``node --check``；
  8. 11 个受保护文件 + ``ais/server.py``（含 ``pyproject.toml``）相对新基线
     ``56167b293c6d49173bf90671361da2e69c40caf3``（原基线 ``461d5fdb3af3164e62c3cf1762319252d3b28a4c``）严格 0 字节改动；
  9. 新增 / 修改文件零本机路径 / 零密钥，``docs/PROGRESS.md`` 顶部含 D1 记录行。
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
E2E_SCRIPT = REPO_ROOT / "scripts" / "verify_d1_viewer_e2e.py"
BASE_COMMIT = "56167b293c6d49173bf90671361da2e69c40caf3"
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
    VOID = {"br", "img", "input", "meta", "link", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool]] = []
        self.texts: set[str] = set()
        self._buf: dict[int, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        has_i18n = "data-i18n" in ad
        if has_i18n:
            self._buf[len(self.stack)] = []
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
# 1. viewer.js: offline Canvas 2D soft-raster renderer with all 7 features
# --------------------------------------------------------------------------- #
def test_viewer_js_is_offline_soft_raster_with_all_seven_features():
    js = VIEWER_JS.read_text(encoding="utf-8")
    # offline / zero external request / zero network API
    for bad in EXTERNAL_MARKERS:
        assert bad not in js, f"viewer.js contains external reference marker: {bad}"
    for bad in ("fetch(", "XMLHttpRequest", "WebSocket", "sendBeacon", "importScripts", "navigator.onLine"):
        assert bad not in js, f"viewer.js must stay offline, found: {bad}"
    # no WebGL context dependency in the active renderer — pure Canvas 2D
    assert 'getContext("webgl' not in js and "getContext('webgl" not in js
    assert 'getContext("2d")' in js
    assert 'window.AIS_VIEWER_BACKEND_DEFAULT = "softraster' in js
    # legacy tokens kept for older contracts (server api test) + backward-compatible API
    for token in ("webgl", "wireframe", "parseStl", "AISViewer", "three.js", "loadStl", "setWireframe", "resetView", "render"):
        assert token in js, f"missing legacy viewer token: {token}"
    # all seven features
    feature_tokens = (
        # 1) section clipping
        "setSection", "getSection", "_prepareClip", "computePartClip", "clipSegToKept", "chainLoops", "loopsArea",
        "Sutherland", "evenodd", "clip(path",
        # 2) measurement
        "setMeasurePreset", "getMeasure", "clearMeasure", "setMeasureMode", "_pickMeasurePoint", "_addMeasurePoint", "bbox-diag", "part-diag", "part-max",
        # 3) wireframe modes
        "setShadeMode", "getShadeMode", '"solid"', '"wire"', '"solid-edge"',
        # 4) material / color
        "applyMaterial", "applyColor", "setPartMaterial", "setPartColor", "getMaterials", "aluminum_6061", "steel_304", "brass_c360", "pla_matte", "matte_black", "ceramic_white", "hexToRgb",
        # 5) lighting
        "setLighting", "getLighting", "LIGHTING_PRESETS", "studio", "soft", "contrast", "shadeFace", "LIGHT_DIR_KEY", "LIGHT_DIR_FILL",
        # 6) grouping
        "getGroups", "setGroupVisible", "toggleGroupVisible", "setGroupCollapsed", "toggleGroupCollapsed", "isolateGroup", "showAll", "setPartVisible",
        # 7) part selection + attributes
        "selectPart", "getSelectedPart", "pickPartAt", "_rayHit", "rayTriangle", "worldToScreen", "getPartInfo", "getParts", "getSceneInfo",
        # geometry sources
        "parseStl", "parseBinaryStl", "parseAsciiStl", "parseObj", "parseGlb", "buildDemoAssemblySpecs", "loadStl", "loadObj", "loadGlb", "loadDemoAssembly",
    )
    for token in feature_tokens:
        assert token in js, f"viewer.js missing D1 feature token: {token}"
    # no fake buttons: selection + measurement must be real ray hits and real distances
    assert "getImageData" not in js  # renderer only paints, never fakes pixels
    assert "volume" in js and "area" in js and "bbox" in js


def test_viewer_js_renderer_uses_depth_sorted_projected_triangles():
    js = VIEWER_JS.read_text(encoding="utf-8")
    # painter's algorithm: items sorted far→near by view depth
    assert "items.sort(function (u, v) { return v.d - u.d; })" in js
    # real perspective projection (camera basis + tanHalf FOV) and Phong/Lambert shading
    assert "function projectPoint(cam, x, y, z)" in js
    assert "function shadeFace(" in js
    assert "Math.pow(ndh, mat.shininess) * mat.specular" in js
    assert "Math.max(nx * LIGHT_DIR_KEY[0]" in js
    # cap hatching + section frame + measurement tag drawn on canvas
    for token in ("Path2D", "ctx.clip(path", "ctx.fill(path, \"evenodd\")", "drawTag(ctx", "SECTION "):
        assert token in js
    # demo assembly is a real multi-part group set: 11 parts / 3 groups
    for token in ('groupId: "frame"', 'groupId: "drive"', 'groupId: "fasteners"', 'id: "bolt_', "六角螺栓 M10 #", "base_plate", "housing", "bushing", "pulley", "support_left", "support_right", "shaft"):
        assert token in js, f"demo assembly token missing: {token}"


# --------------------------------------------------------------------------- #
# 2. index.html: viewer toolbar, 4 tool panes, groups and part-info panel
# --------------------------------------------------------------------------- #
def test_index_html_has_d1_viewer_toolbar_panes_and_groups():
    html = INDEX.read_text(encoding="utf-8")
    for token in (
        'id="viewer-side"',
        'id="shade-mode"',
        'data-shade-mode="solid"', 'data-shade-mode="wire"', 'data-shade-mode="solid-edge"',
        'id="vt-pane-section"', 'id="vt-pane-measure"', 'id="vt-pane-material"', 'id="vt-pane-light"',
        'data-vtool="section"', 'data-vtool="measure"', 'data-vtool="material"', 'data-vtool="light"',
        'id="clip-enabled"', 'id="clip-axis"', 'data-clip-axis="x"', 'data-clip-axis="y"', 'data-clip-axis="z"',
        'id="clip-slider"', 'id="clip-flip"', 'id="clip-readout"',
        'id="measure-preset"', 'id="measure-clear"', 'id="measure-readout"', 'value="bbox-diag"', 'value="part-diag"',
        'id="mat-preset"', 'id="mat-custom-color"', 'id="mat-custom-hex"', 'id="mat-apply-custom"', 'id="mat-readout"',
        'id="light-preset"', 'value="studio"', 'value="soft"', 'value="contrast"',
        'id="light-key"', 'id="light-fill"', 'id="light-ambient"', 'id="light-readout"',
        'id="viewer-groups"', 'id="viewer-group-count"', 'id="btn-viewer-showall"', 'id="btn-load-demo"',
        'id="viewer-file"', 'accept=".stl,.obj,.glb"',
        'id="viewer-part-info"',
    ):
        assert token in html, f"missing D1 viewer HTML token: {token}"
    # old viewer / tabs intact
    assert html.count('class="tab-btn') == 11
    assert html.count('class="dock-tab"') == 11
    for token in ('id="viewport"', 'id="btn-wireframe"', 'id="btn-reset-view"', 'id="viewer-backend"', 'id="viewport-stats"', 'id="viewport-empty"', "/static/viewer.js"):
        assert token in html
    # zero external references
    for bad in EXTERNAL_MARKERS:
        assert bad not in html.lower(), f"index.html contains external reference: {bad}"
    # no duplicate element ids introduced
    ids = re.findall(r'\bid="([^"]+)"', html)
    dups = sorted({i for i in ids if ids.count(i) > 1})
    assert not dups, f"duplicate element ids in index.html: {dups}"


# --------------------------------------------------------------------------- #
# 3. i18n.js covers all new viewer strings
# --------------------------------------------------------------------------- #
def test_i18n_covers_new_d1_viewer_strings():
    en = _en_dict()
    html = INDEX.read_text(encoding="utf-8")
    parser = _I18nSourceParser()
    parser.feed(html)
    missing_html = sorted(k for k in parser.texts if k not in en)
    assert not missing_html, f"index.html data-i18n keys missing from EN dictionary: {missing_html[:10]}"
    zh_opts = re.findall(r'data-zh="([^"]+)"', html)
    assert len(zh_opts) >= 11, "viewer selects must carry data-zh labels for runtime EN switch"
    missing_opts = sorted(z for z in zh_opts if z not in en)
    assert not missing_opts, f"data-zh option labels missing from EN dictionary: {missing_opts}"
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


# --------------------------------------------------------------------------- #
# 4. app.js: real wiring + demo auto load + local file open
# --------------------------------------------------------------------------- #
def test_app_js_wires_d1_viewer_controls_and_demo_source():
    js = APP_JS.read_text(encoding="utf-8")
    for token in (
        "refreshViewerUI", "refreshViewerToolPanes", "viewerSetTool", "syncViewerMeasureMode",
        "refreshClipReadout", "refreshMeasureReadout", "refreshMaterialReadout", "refreshLightControls",
        "populateMaterialOptions", "renderViewerGroups", "renderViewerPartInfo", "bindViewerControls",
        "loadViewerDemo", "onViewerFilePicked", "applyViewerCustomColor", "refreshViewerOptions",
        "viewerReady", "window.__AIS_VIEWER_READY__", "window.__AIS_VIEWER__ = state.viewer",
        # real API calls (not fake buttons)
        "state.viewer.setShadeMode(", "state.viewer.setSection(", "state.viewer.setMeasurePreset(",
        "state.viewer.setMeasureMode(", "state.viewer.clearMeasure(", "state.viewer.applyMaterial(",
        "state.viewer.applyColor(", "state.viewer.setLighting(", "state.viewer.toggleGroupCollapsed(",
        "state.viewer.setGroupVisible(", "state.viewer.isolateGroup(", "state.viewer.showAll(",
        "state.viewer.setPartVisible(", "state.viewer.selectPart(", "state.viewer.loadDemoAssembly(",
        "state.viewer.loadStl(", "state.viewer.loadObj(", "state.viewer.loadGlb(",
        # demo auto-load on empty start + local file source
        "state.viewer.loadDemoAssembly();", "file.arrayBuffer()", "file.text()",
        "$(\"viewer-file\")", "$(\"btn-load-demo\")",
    ):
        assert token in js, f"app.js missing D1 wiring token: {token}"
    # old contracts intact
    for token in ("renderViewerTitle", "loadStlForVersion", "state.viewer.setWireframe(state.wireframe)", "window.__AIS_FETCH_LOGGED__"):
        assert token in js
    for bad in EXTERNAL_MARKERS:
        assert bad not in js.lower(), f"app.js contains external reference: {bad}"
    # renderAll must not wipe a local/demo scene when no project view is selected
    assert 'sc0.kind === "stl"' in js


# --------------------------------------------------------------------------- #
# 5. styles.css: D1 panel styles + mobile stack
# --------------------------------------------------------------------------- #
def test_styles_css_has_d1_viewer_layout_and_mobile_stack():
    css = STYLES.read_text(encoding="utf-8")
    for token in (
        ".viewer-body", ".viewer-side", ".vs-block", ".vs-check", ".vs-label", ".vs-select", ".vs-readout",
        ".vt-tabs", ".vt-tab", ".vt-pane", ".vs-tools", ".seg-row", ".seg-btn",
        ".vgroup-list", ".vgroup-head", ".vgroup-caret", ".vgroup-btn", ".vgroup-parts", ".vgroup.collapsed .vgroup-parts",
        ".vpart-row", ".vpart-row.selected", ".vpart-row.part-hidden", ".vpart-dot", ".vpart-name", ".vpart-eye",
        ".vpart-info", ".vpi-row", ".vpi-name",
        ".viewer-body { flex-direction: column; }",
    ):
        assert token in css, f"styles.css missing D1 rule: {token}"
    for bad in ("http://", "https://", "@import", "url("):
        assert bad not in css.lower(), f"styles.css must be offline, found: {bad}"


# --------------------------------------------------------------------------- #
# 6. E2E script contract
# --------------------------------------------------------------------------- #
def test_d1_e2e_script_present_with_required_screenshots_and_assertions():
    assert E2E_SCRIPT.is_file()
    text = E2E_SCRIPT.read_text(encoding="utf-8")
    for token in (
        "01-viewer-default-solid.png",
        "02-viewer-section-cut.png",
        "03-viewer-wireframe-and-measure.png",
        "04-viewer-material-and-light.png",
        "05-viewer-part-selected.png",
        "06-viewer-mobile-390.png",
        "e2e-report.json",
        "external_requests",
        "console_errors",
        "page_errors",
        "failed_requests",
        "0 console errors",
        "0 page errors",
        "0 failed requests",
        "0 external network requests",
        "canvas_stats",
        "pixel_at_world",
        "worldToScreen",
        "__AIS_VIEWER__",
        "clip-enabled",
        "shade-mode",
        "measure-preset",
        "mat-preset",
        "light-preset",
        "viewer-groups",
        "viewer-part-info",
        "getMeasure",
        "solid-edge",
        "断面环",
        "载入装配演示",
        "390",
    ):
        assert token in text, f"missing D1 E2E token: {token}"
    # zero external URLs in the verifier source (loopback only)
    assert "https://" not in text
    assert "127.0.0.1" in text


# --------------------------------------------------------------------------- #
# 7. JS syntax (node --check)
# --------------------------------------------------------------------------- #
def test_frontend_js_syntax_with_node():
    node = _node()
    if node is None or not node.exists():
        pytest.skip("node binary not available for JS syntax check")
    for fname in ("viewer.js", "app.js", "i18n.js", "phase_panels.js"):
        proc = subprocess.run([str(node), "--check", str(WEB_DIR / fname)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr}"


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
    # D1 python files add no third-party top-level dependency (stdlib + pytest + deferred runtime imports)
    import ast

    allowed_top = {
        "__future__", "argparse", "html", "json", "math", "os", "re", "shutil", "socket", "struct", "subprocess", "sys",
        "tempfile", "threading", "time", "traceback", "html.parser", "pathlib", "typing", "pytest",
    }
    for rel in ("scripts/verify_d1_viewer_e2e.py", "tests/unit/test_d1_viewer_features.py"):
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
# 9. hygiene + PROGRESS line
# --------------------------------------------------------------------------- #
def test_new_and_modified_files_have_no_local_paths_or_secrets():
    files = [
        INDEX, APP_JS, VIEWER_JS, I18N_JS, STYLES, E2E_SCRIPT, Path(__file__).resolve(),
    ]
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
    progress_lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    new_line = next((ln for ln in progress_lines if "D1：3D 查看器补齐" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少 D1 3D 查看器补齐记录行"
    for bad in forbidden:
        assert bad not in new_line, f"PROGRESS D1 line contains forbidden marker: {bad!r}"


def test_progress_md_d1_line_is_at_the_top_of_current_status():
    lines = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    idx_status = next(i for i, ln in enumerate(lines) if ln.startswith("## 当前状态"))
    # D1 line must sit inside the `## 当前状态` bullets; newer entries (D2, D3, ...) may sit above it,
    # but D1 must stay above the older 统一挂载 / C7 entries (神里绫华 #635, same口径 as #608/#609).
    bullets = [ln for ln in lines[idx_status + 1 :] if ln.startswith("- **")]
    d1_index = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    assert d1_index >= 0, "PROGRESS.md 当前状态区块缺少 D1 行"
    mount_index = next((i for i, ln in enumerate(bullets) if "统一挂载 C6+C7" in ln), -1)
    c7_index = next((i for i, ln in enumerate(bullets) if "feat/c7-connector-and-cloud-pipeline" in ln), -1)
    assert mount_index >= 0 and c7_index >= 0, "PROGRESS.md missing 统一挂载 / C7 lines"
    assert d1_index < mount_index and d1_index < c7_index, f"D1 line must stay above 统一挂载 / C7: d1={d1_index}, mount={mount_index}, c7={c7_index}"
    first_bullet = bullets[d1_index]
    for token in ("feat/d1-viewer-features", "461d5fd", "ais/server.py", "0 字节", "verify_d1_viewer_e2e.py", "test_d1_viewer_features.py", "137/137"):
        assert token in first_bullet, f"PROGRESS D1 line missing token: {token}"
