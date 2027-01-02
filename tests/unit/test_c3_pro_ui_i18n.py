"""C3：专业四栏工作台 + 中英文切换（ZH/EN）+ 浏览器端 Web Speech API 语音按钮 + C1 多模态入口 契约单测。

覆盖：
  * ``ais/web/index.html`` 四栏骨架（左项目/模板/文件 · 中 3D 预览 + 工程工作区 tabs · 右对话/图纸/参数/顾问 ·
    底栏可折叠实时日志）+ 顶部右上角 中/EN 切换按钮 + 语音按钮与诚实隐私说明 + C1 多模态入口卡片；
    11 个旧 tab 与全部既有 token 零回归，零外链 / 零禁词；
  * ``ais/web/i18n.js``：零依赖字典（zh 原文 -> en），index.html 中全部 data-i18n* 源文均能在 EN 字典命中、
    EN 值非空且不含中文；localStorage 键 ``ais.ui.lang``、即时切换事件 ``ais:langchange``；
  * ``ais/web/app.js``：浏览器原生 SpeechRecognition/webkitSpeechRecognition 探测与诚实降级（不支持即禁用、
    绝不伪造转写）、零后端语音 API；C1 能力探测与上传（PDF / multi-view / sketch）真实接线；底部日志面板
    只记录真实 window.fetch("/api/...") 响应与真实语音事件（清空/展开/折叠）；
  * ``ais/web/phase_panels.js`` 暴露 ``window.AISPanels``（模板快选 / 工作区 dock 导航）且旧契约零回归；
  * ``ais/web/styles.css`` 四栏 / 语音 / C1 / 日志样式 + 760px 移动端堆叠；
  * 全部前端 JS 通过 ``node --check``；
  * 真实 FastAPI app：C1 能力契约诚实地（voice.backend_connected=false / multiview not_executed /
    sketch dimension_recognition=false），未挂载任何语音路由，i18n.js 可作为静态资源取得；
  * 新增 ``scripts/verify_c3_pro_ui_e2e.py`` 存在并含 4 张截图与 0 报错断言 token；
  * 受保护 11 个文件 + ``ais/server.py`` 相对 rebase 后基线 ``c768c66``（main，含 C1+C2）0 字节改动；新增/修改文件零本机路径 / 密钥。
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "ais" / "web"
INDEX = WEB_DIR / "index.html"
I18N_JS = WEB_DIR / "i18n.js"
APP_JS = WEB_DIR / "app.js"
PANELS_JS = WEB_DIR / "phase_panels.js"
STYLES = WEB_DIR / "styles.css"
E2E_SCRIPT = REPO_ROOT / "scripts" / "verify_c3_pro_ui_e2e.py"
# Rebase 后基线：main @ c768c666（C1 78ec220 + C2 c768c66）。C2 已给 ais/server.py 增 3 行（挂载导出格式路由），
# 因此本测试的基线随 rebase 从 78ec220 更新为 c768c66：C3 自身相对新基线仍 0 字节改动（同 C2 rebase 时更新旧测试上限的做法）。
BASE_COMMIT = "c768c6662721a8bdf824c612edd4f3f2e3f16cdf"
CJK = re.compile(r"[\u4e00-\u9fff]")


def _node() -> Path | None:
    for parent in REPO_ROOT.parents:
        cand = parent / ".tools" / "node22" / "bin" / "node"
        if cand.exists():
            return cand
    found = shutil.which("node")
    return Path(found) if found else None


class _I18nSourceParser(HTMLParser):
    """Collect zh source strings referenced by data-i18n / data-i18n-placeholder / data-i18n-options."""

    VOID = {"br", "img", "input", "meta", "link", "hr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, bool, bool]] = []
        self.texts: set[str] = set()
        self.attrs: set[str] = set()
        self.options: set[str] = set()
        self._buf: dict[int, list[str]] = {}

    def handle_starttag(self, tag, attrs):
        ad = dict(attrs)
        has_i18n = "data-i18n" in ad
        has_opts = "data-i18n-options" in ad
        if has_i18n:
            self._buf[len(self.stack)] = []
        if "data-i18n-placeholder" in ad and ad.get("placeholder"):
            self.attrs.add(ad["placeholder"])
        if tag not in self.VOID:
            self.stack.append((tag, has_i18n, has_opts))

    def handle_endtag(self, tag):
        if tag in self.VOID:
            return
        while self.stack:
            t, has_i18n, _has_opts = self.stack.pop()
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
        if self.stack[-1][0] == "option" and any(s[2] for s in self.stack):
            val = data.strip()
            if val:
                self.options.add(val)


def _en_dict() -> dict[str, str]:
    js = I18N_JS.read_text(encoding="utf-8")
    m = re.search(r"var EN = (\{.*?\n\});\n", js, re.S)
    assert m, "i18n.js must embed `var EN = {...};` JSON dictionary"
    data = json.loads(m.group(1))
    assert isinstance(data, dict) and data
    return data


# --------------------------------------------------------------------------- #
# 1. index.html: four-pane workbench + i18n hooks + voice + C1 + bottom log
# --------------------------------------------------------------------------- #
def test_index_html_has_four_pane_skeleton_lang_switch_voice_c1_and_log_panel():
    html = INDEX.read_text(encoding="utf-8")

    # existing 11 tabs & workbench tokens intact
    assert html.count('class="tab-btn') == 11
    for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom", "bridge", "templates", "estimate", "tolerance", "render"):
        assert f'data-tab="{tab}"' in html
        assert f'data-tab-page="{tab}"' in html

    for token in (
        # i18n runtime + language switch (top-right, 中 / EN)
        '/static/i18n.js',
        'id="lang-switch"',
        'id="btn-lang-zh"',
        'id="btn-lang-en"',
        'data-lang="zh"',
        'data-lang="en"',
        # four-pane skeleton
        'id="tab-host"',
        'id="col-left"',
        'id="col-center"',
        'id="col-right"',
        'id="bottom-log-panel"',
        "左栏 · 项目 / 模板 / 文件",
        "中栏 · 3D 预览 / 工程工作区",
        "右栏 · 对话 / 图纸输入 / 参数 / 顾问",
        "底栏 · 实时日志",
        # left column: projects / 10-part template quick picker / versions / export formats
        'id="project-list"',
        'id="quick-template-list"',
        "零件模板快选",
        'id="version-list"',
        'id="download-links"',
        'id="export-formats"',
        'data-jump-tab="render"',
        'data-jump-tab="drawing-svg"',
        'data-jump-tab="bom"',
        # center column: main 3D preview + engineering workspace dock tabs (11)
        'id="viewport"',
        'id="workspace-dock"',
        # right column: drawing intake (live default) / chat + voice / C1 intake / params / checks / advisor
        'id="drawing-intake"',
        'id="drawing-mode"',
        '<option value="live" selected>',
        'id="chat-input"',
        'id="btn-voice"',
        'id="voice-privacy-note"',
        'id="voice-status"',
        'id="c1-intake"',
        'id="c1-probe-btn"',
        'id="c1-capabilities"',
        'id="c1-pdf-file"',
        'id="c1-pdf-run"',
        'id="c1-mv-files"',
        'id="c1-mv-run"',
        'id="c1-sketch-file"',
        'id="c1-sketch-run"',
        'id="c1-honesty"',
        'id="params-list"',
        'id="checks-table"',
        'id="advisor-quick-card"',
        # bottom log panel controls
        'id="btn-log-toggle"',
        'id="btn-log-toggle-2"',
        'id="btn-log-clear"',
        'id="log-body"',
        'id="log-list"',
        "清空",
        "展开",
        # i18n hooks on static markup
        'data-i18n>',
        'data-i18n-placeholder',
        'data-i18n-options',
        # honest boundaries kept
        "not_executed",
        "unavailable",
        "reconstruction_status=not_executed",
        "dimension_recognition=false",
        "backend_connected=false",
        "503 LIVE_VLM_NOT_CONFIGURED",
        "403 LIVE_VLM_NOT_AUTHORIZED",
        "绝不回退或伪造成功",
    ):
        assert token in html, f"missing HTML token: {token}"

    # exactly 11 workspace dock tabs
    assert html.count('class="dock-tab"') == 11

    # voice privacy note must state browser-side recognition, vendor cloud caveat, non-offline and compat limits
    m = re.search(r'<div id="voice-privacy-note"[^>]*>(.*?)</div>', html, re.S)
    assert m, "missing #voice-privacy-note"
    note = m.group(1)
    for tok in ("浏览器端识别", "Web Speech API", "Chromium", "厂商云端服务", "非完全离线", "Firefox", "WebView", "不上传、不保存任何音频"):
        assert tok in note, f"voice privacy note missing: {tok}"

    # zero external references / forbidden wording
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html, f"external reference in index.html: {bad}"
    for bad in ("已连接", "已连上", "绿灯已亮", "连接成功"):
        assert bad not in html, f"forbidden wording in index.html: {bad}"


# --------------------------------------------------------------------------- #
# 2. i18n.js: zh/en dictionary alignment + storage key + instant switch API
# --------------------------------------------------------------------------- #
def test_i18n_js_dictionary_covers_every_html_key_and_is_zero_dependency():
    js = I18N_JS.read_text(encoding="utf-8")
    for token in (
        'var STORAGE_KEY = "ais.ui.lang"',
        "localStorage.getItem(STORAGE_KEY)",
        "localStorage.setItem(STORAGE_KEY, lang)",
        'querySelectorAll("[data-i18n]")',
        'querySelectorAll("[data-i18n-placeholder]")',
        'querySelectorAll("[data-i18n-options]")',
        '"ais:langchange"',
        "window.AISI18N",
        "getLang: getLang",
        "setLang: setLang",
        "new WeakMap()",
    ):
        assert token in js, f"missing i18n.js token: {token}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr", "fetch(", "XMLHttpRequest"):
        assert bad not in js, f"i18n.js must be offline & zero dependency, found: {bad}"

    en = _en_dict()
    parser = _I18nSourceParser()
    parser.feed(INDEX.read_text(encoding="utf-8"))
    keys = parser.texts | parser.attrs | parser.options
    assert len(parser.texts) >= 120 and len(parser.attrs) == 3 and len(parser.options) == 3
    missing = sorted(k for k in keys if k not in en)
    assert not missing, f"index.html data-i18n keys missing from EN dictionary: {missing[:10]}"
    # dictionary values: non-empty and actually translated (no CJK left in EN)
    for k, v in en.items():
        assert isinstance(v, str) and v.strip(), f"empty EN value for: {k!r}"
        assert not CJK.search(v), f"untranslated CJK in EN value for {k!r}: {v!r}"

    # every dynamic T("...") copy in app.js has a dictionary entry too
    app = APP_JS.read_text(encoding="utf-8")
    dyn_missing = []
    for m in re.finditer(r'"((?:[^"\\]|\\.)*)"', app):
        s = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        if CJK.search(s) and s not in en:
            # status node ids and html fragments are not user copy
            if s.endswith("-status") or s.startswith(" / ") or s.startswith(" — "):
                continue
            dyn_missing.append(s)
    assert not dyn_missing, f"app.js zh copy missing EN translation: {dyn_missing[:10]}"


# --------------------------------------------------------------------------- #
# 3. app.js: voice button + C1 intake + live log + i18n hooks
# --------------------------------------------------------------------------- #
def test_app_js_voice_c1_and_log_panel_contracts():
    js = APP_JS.read_text(encoding="utf-8")
    for token in (
        # voice: native browser API only, honest degrade, never fabricate transcript
        "window.SpeechRecognition",
        "window.webkitSpeechRecognition",
        "voiceState.supported",
        "rec.start()",
        "rec.onresult",
        "rec.onerror",
        "语音输入不可用：当前浏览器未提供 SpeechRecognition / webkitSpeechRecognition 接口",
        "已诚实禁用按钮，不会伪造任何转写文字",
        "voice-unsupported",
        "box.value = (box.value",
        "rec.lang",
        # C1 multimodal intake: real capability probe + 3 uploads
        "/api/v2/intake/capabilities",
        "/api/v2/intake/pdf",
        "/api/v2/intake/multiview",
        "/api/v2/intake/sketch",
        "reconstruction_status",
        "not_executed",
        "dimension_recognition",
        "backend_connected",
        "geometry_generated",
        "external_calls_made",
        # bottom live log: only real fetch("/api/...") calls + real voice events
        "window.__AIS_FETCH_LOGGED__",
        'url.indexOf("/api/") < 0',
        "NETWORK_ERROR",
        "logVoiceEvent",
        "LOG.entries = []",
        "setLogExpanded",
        "btn-log-clear",
        "btn-log-toggle-2",
        "暂无操作记录：本会话的真实请求与语音操作会按时间显示在这里。",
        # i18n switch hook + quick templates
        'document.addEventListener("ais:langchange", refreshDynamicText)',
        "AISI18N.getLang",
        "loadQuickTemplates",
        "openTemplate",
    ):
        assert token in js, f"missing app.js contract token: {token}"
    # zero backend voice API calls (Web Speech API is browser-side only)
    assert "/api/v2/intake/voice" not in js
    assert "/voice/transcribe" not in js
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js, f"external reference in app.js: {bad}"


def test_phase_panels_js_exposes_navigation_api_without_regressions():
    js = PANELS_JS.read_text(encoding="utf-8")
    for token in ("window.AISPanels", "switchTab: switchTab", "openTemplate: function (id)"):
        assert token in js, f"missing phase_panels.js token: {token}"
    # existing contracts untouched
    for token in ("/api/v2/templates", "/api/v2/render/plan", "/api/v2/bridge/status", "CONTACT_TOLERANCE_MM", "包络极值"):
        assert token in js, f"old phase_panels.js token broken: {token}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js, f"external reference in phase_panels.js: {bad}"


def test_styles_include_four_pane_voice_c1_and_log_rules():
    css = STYLES.read_text(encoding="utf-8")
    for token in (
        "--logbar-h",
        ".tab-host",
        ".lang-switch",
        ".lang-btn.active",
        ".col-head",
        ".workspace-dock",
        ".dock-tab",
        ".quick-tpl-item",
        ".voice-btn",
        ".voice-privacy",
        ".c1-cap-card",
        ".c1-channel",
        ".c1-honesty",
        ".log-panel",
        ".log-head",
        ".log-line",
        ".log-panel.expanded",
        "@media (max-width: 760px)",
    ):
        assert token in css, f"missing CSS token: {token}"
    # bridge slice (kept at file tail) still contains no green pass styling
    bridge_css = css[css.index("Phase 4 CAD bridge panel"):]
    assert "var(--pass)" not in bridge_css
    assert ".badge.pass" not in bridge_css


def test_all_web_js_pass_node_check():
    node = _node()
    if node is None:
        pytest.skip("node binary not available")
    for fname in ("i18n.js", "app.js", "viewer.js", "phase_panels.js"):
        proc = subprocess.run([str(node), "--check", str(WEB_DIR / fname)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr or proc.stdout}"


# --------------------------------------------------------------------------- #
# 4. real FastAPI app: static i18n assets + C1 capability honesty (no voice route)
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def c3_client(tmp_path_factory):
    from ais.config import load_settings
    from ais.server import create_app

    root = tmp_path_factory.mktemp("c3-pro-ui")
    settings = load_settings(root=root, env={})
    settings.data_dir = root / "data"
    app = create_app(settings=settings, enable_live_vlm=False)
    return app, TestClient(app)


def test_server_serves_c3_static_assets_and_honest_c1_contract(c3_client):
    app, tc = c3_client
    idx = tc.get("/")
    assert idx.status_code == 200
    for token in ('/static/i18n.js', 'id="bottom-log-panel"', 'id="lang-switch"', 'id="c1-intake"', 'id="btn-voice"'):
        assert token in idx.text
    i18n = tc.get("/static/i18n.js")
    assert i18n.status_code == 200 and "ais.ui.lang" in i18n.text and "AISI18N" in i18n.text
    appjs = tc.get("/static/app.js")
    assert appjs.status_code == 200 and "webkitSpeechRecognition" in appjs.text and "/api/v2/intake/capabilities" in appjs.text

    paths = app.openapi().get("paths", {})
    assert "/api/v2/intake/capabilities" in paths
    assert not any("voice" in p for p in paths), f"no voice endpoint may be mounted: {[p for p in paths if 'voice' in p]}"

    caps = tc.get("/api/v2/intake/capabilities").json()
    assert caps["ok"] is True
    assert caps["external_calls_made"] is False and caps["secrets_required"] is False
    voice = caps["voice"]
    assert voice["backend_connected"] is False
    assert voice["cloud_speech_api_called"] is False
    assert voice["audio_upload_supported"] is False
    assert voice["speech_endpoints_mounted"] is False
    mv = caps["multiview"]
    assert mv["reconstruction_status"] == "not_executed"
    assert mv["multi_view_vlm_connected"] is False and mv["geometry_generated"] is False
    sk = caps["sketch"]
    assert sk["dimension_recognition"] is False
    assert sk["available"] is True


# --------------------------------------------------------------------------- #
# 5. E2E verifier script + file hygiene + protected files untouched
# --------------------------------------------------------------------------- #
def test_c3_e2e_verifier_script_present_with_required_tokens():
    assert E2E_SCRIPT.is_file()
    text = E2E_SCRIPT.read_text(encoding="utf-8")
    for token in (
        "01-desktop-zh-1440.png",
        "02-desktop-en-1440.png",
        "03-voice-privacy-and-c1-intake.png",
        "04-mobile-390-zh.png",
        "e2e-report.json",
        "console_errors",
        "page_errors",
        "failed_requests",
        "external_requests",
        "1440",
        "390",
        "not_executed",
        "ais.ui.lang",
        "reconstruction_status=not_executed",
        "dimension_recognition.executed=false",
        "backend_connected=false",
        "0 external network requests",
    ):
        assert token in text, f"missing E2E verifier token: {token}"


def test_new_and_modified_files_have_no_local_paths_or_secrets():
    files = [
        WEB_DIR / "index.html",
        WEB_DIR / "i18n.js",
        WEB_DIR / "app.js",
        WEB_DIR / "phase_panels.js",
        WEB_DIR / "styles.css",
        REPO_ROOT / "tests" / "unit" / "test_c3_pro_ui_i18n.py",
        REPO_ROOT / "scripts" / "verify_c3_pro_ui_e2e.py",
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
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad}"
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    new_line = next((ln for ln in progress if "C3" in ln and "专业四栏" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少 C3 记录行"
    for bad in forbidden:
        assert bad not in new_line, f"PROGRESS new line contains forbidden marker: {bad!r}"


def test_protected_files_and_server_have_zero_byte_diff_vs_c1_base():
    protected = [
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
    try:
        probe = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover - no git
        pytest.skip("git not available")
    if probe.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed vs {BASE_COMMIT}: {diff.stdout}"
    status = subprocess.run(["git", "status", "--porcelain", "--", *protected], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert status.returncode == 0
    # __pycache__/untracked artifacts may show up only if outside gitignore; tracked edits must be empty
    dirty_tracked = [ln for ln in status.stdout.splitlines() if not ln.startswith("??")]
    assert not dirty_tracked, f"protected files touched: {dirty_tracked}"
    # C5 + C6 + C7 + D2/D3/D4/D7（后续棒）在 ais/server.py 只新增 21 行挂载 /api/v2/engines/*、/api/v2/projects/*、/api/v2/connector/*
    # 与 /api/v2/{prompt-eng,export-d3,docs,advanced}/*（每棒 1 import + 1 注释 + 1 include_router = 3 行），
    # 11 个受保护文件仍严格 0 字节；server.py 单列为「只增不删、最多 +21 行」。
    server_diff = subprocess.run(["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs {BASE_COMMIT}: {server_diff.stdout}"
        assert int(added_s) <= 21, f"ais/server.py added more than the allowed 21 mount lines (C5 + C6 + C7 + D2~D7): {server_diff.stdout}"
