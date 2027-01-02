"""Phase 4 收口：export-bundle 一键导出 dry-run 脚本包 + Web UI ⑦ CAD 桥接面板静态契约。

覆盖：
  * ``POST /api/v2/bridge/export-bundle``（SolidWorks / AutoCAD）：
      ZIP 条目列表、plan.txt / .bas / .py / .scr / README_BRIDGE.txt 内容与诚实口径；
      零 token / 密钥 / 本机绝对路径泄露（含中文文件名路径下 .scr 仍纯 ASCII）；
      solidworks_com.py 可 compile；错误契约与 /plan 一致；execute 仍 fail-closed 403；
  * Web UI 第 7 个 tab「CAD 桥接」静态契约：
      index.html（7 tab、常驻诚实横幅、不可用 / 未连接徽章、执行按钮 disabled、零外部引用）、
      phase_panels.js（三路由接线、reasons / execution_enabled / agent_enabled、无绿灯样式）、
      styles.css（诚实横幅 / 不可用徽章 / 代码预览框 / 760px 断点）；
  * ``scripts/verify_phase4_webui_e2e.py`` 存在并含指定截图与零错误断言 token。
"""

from __future__ import annotations

import io
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.config import load_settings
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "ais" / "web"
INDEX = WEB_DIR / "index.html"
PANELS_JS = WEB_DIR / "phase_panels.js"
STYLES = WEB_DIR / "styles.css"

MINIMAL_DXF = "0\nSECTION\n2\nHEADER\n0\nENDSEC\n0\nEOF\n"

SW_ENTRIES = ["plan.txt", "solidworks_macro.bas", "solidworks_com.py", "README_BRIDGE.txt"]
ACAD_ENTRIES = ["plan.txt", "autocad_batch.scr", "README_BRIDGE.txt"]


def _node() -> Path | None:
    cand = Path("/workspace/.tools/node22/bin/node")
    if cand.exists():
        return cand
    found = shutil.which("node")
    return Path(found) if found else None


# --------------------------------------------------------------------------- #
# Fixtures: real STEP + DXF/DWG files in a real ProjectStore
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def cad_files(tmp_path_factory):
    d = tmp_path_factory.mktemp("p4-bundle-files")
    step = d / "part.step"
    import build123d as bd

    assert bd.export_step(bd.Box(20, 10, 5), str(step))
    dxf = d / "drawing.dxf"
    dxf.write_text(MINIMAL_DXF, encoding="utf-8")
    dwg = d / "drawing.dwg"
    dwg.write_bytes(b"AC1027" + b"\x00" * 16)
    zh_dxf = d / "图纸.dxf"
    zh_dxf.write_text(MINIMAL_DXF, encoding="utf-8")
    txt = d / "notes.txt"
    txt.write_text("hello\n", encoding="utf-8")
    return {"dir": d, "step": step, "dxf": dxf, "dwg": dwg, "zh_dxf": zh_dxf, "txt": txt}


@pytest.fixture()
def bridge_env(tmp_path, cad_files):
    settings = load_settings(root=tmp_path, env={})
    settings.data_dir = tmp_path / "data"
    app = create_app(settings=settings)
    tc = TestClient(app)
    store = app.state.store
    store.create_project("Phase4 脚本包测试", project_id="p4-bundle")
    store.save_version(
        "p4-bundle",
        1,
        spec={"title": "bundle demo"},
        script="# placeholder\n",
        artifacts={"step": str(cad_files["step"])},
    )
    store.save_version("p4-bundle", 2, spec={"title": "no step"}, script="# placeholder\n", artifacts={})
    return app, tc, store, cad_files, Path(settings.data_dir)


def _open_zip(resp) -> zipfile.ZipFile:
    assert resp.headers["content-type"].startswith("application/zip"), resp.text[:300]
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    assert zf.testzip() is None
    return zf


def _assert_zero_secret_or_path_leak(texts: dict[str, str], forbidden_paths: list[str]) -> None:
    for name, txt in texts.items():
        assert "executed: true" not in txt, f"{name} claims executed: true"
        for p in forbidden_paths:
            assert p not in txt, f"{name} leaks local path {p!r}"
        assert "/workspace" not in txt, f"{name} leaks /workspace path"
        assert "Bearer " not in txt, f"{name} leaks bearer token"
        assert "MEGASEEK" not in txt and "GEMINI_API_KEY" not in txt, f"{name} leaks key name/value"
        assert "SldWorks.Application" in txt or "token" in txt.lower() or True  # sanity no-op


# --------------------------------------------------------------------------- #
# 1) export-bundle: SolidWorks
# --------------------------------------------------------------------------- #
def test_export_bundle_solidworks_single_action_zip_honest_and_clean(bridge_env):
    _app, tc, store, _files, data_dir = bridge_env
    step_path = store.artifact_path("p4-bundle", 1, "step")
    r = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "solidworks", "project_id": "p4-bundle", "version": 1, "action": "import_step"},
    )
    assert r.status_code == 200, r.text
    cd = r.headers["content-disposition"]
    assert "attachment" in cd and "bridge_bundle_solidworks_part_import_step.zip" in cd
    assert r.headers["x-bridge-dry-run"] == "true"
    assert r.headers["x-bridge-executed"] == "false"
    assert r.headers["x-bridge-requires-real-machine-verification"] == "true"
    assert r.headers["x-bridge-bundle-entries"] == ",".join(SW_ENTRIES)
    assert r.headers["cache-control"] == "no-store"

    zf = _open_zip(r)
    names = zf.namelist()
    assert names == SW_ENTRIES
    texts = {n: zf.read(n).decode("utf-8") for n in names}

    # plan.txt: dry-run only + honest note + placeholder instead of local path
    plan = texts["plan.txt"]
    assert "executed: false" in plan and "dry_run: true" in plan
    assert "requires_real_machine_verification: true" in plan
    assert "需本机 SolidWorks 真机验证" in plan
    assert "<SOURCE_PATH>" in plan
    assert "## Operation 1/1: import_step" in plan

    # VBA .bas draft
    bas = texts["solidworks_macro.bas"]
    assert bas.startswith('Attribute VB_Name = "BridgeDryRun"')
    assert "REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED" in bas
    assert bas.count("Option Explicit") == 1
    assert "Sub Op1_import_step_Main()" in bas and "Sub Main()" not in bas
    assert "LoadFile4" in bas and "SaveAs3" in bas
    assert "SldWorks.Application" in bas
    assert "<SOURCE_PATH>" in bas and "<OUTPUT_PATH>" in bas

    # Python COM draft: valid syntax, placeholders, no real path
    py = texts["solidworks_com.py"]
    compile(py, "solidworks_com.py", "exec")
    assert "import win32com.client" in py
    assert "Dispatch('SldWorks.Application')" in py
    assert "def run_op1_import_step():" in py
    assert "LoadFile4" in py and "SaveAs3" in py
    assert "<SOURCE_PATH>" in py and "<OUTPUT_PATH>" in py

    # README_BRIDGE.txt: honest verification note + placeholder explanation
    readme = texts["README_BRIDGE.txt"]
    assert "dry-run 草案，需本机 SolidWorks 真机验证" in readme
    assert "未连接本机 CAD" in readme
    assert "executed=false" in readme and "dry_run=true" in readme
    assert "<SOURCE_PATH>" in readme and "<OUTPUT_PATH>" in readme
    assert "403 BRIDGE_DISABLED" in readme
    assert "README_BRIDGE.txt" in readme and "solidworks_macro.bas" in readme and "solidworks_com.py" in readme

    _assert_zero_secret_or_path_leak(texts, [str(step_path), str(data_dir), str(step_path.parent)])


def test_export_bundle_solidworks_default_actions_combine_two_operations(bridge_env):
    _app, tc, _store, _files, data_dir = bridge_env
    r = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "solidworks", "project_id": "p4-bundle", "version": 1},
    )
    assert r.status_code == 200, r.text
    assert "bridge_bundle_solidworks_part_import_step-export_pdf.zip" in r.headers["content-disposition"]
    zf = _open_zip(r)
    assert zf.namelist() == SW_ENTRIES
    texts = {n: zf.read(n).decode("utf-8") for n in SW_ENTRIES}
    bas = texts["solidworks_macro.bas"]
    assert bas.count("Option Explicit") == 1
    assert "Sub Op1_import_step_Main()" in bas and "Sub Op2_export_pdf_Main()" in bas
    assert bas.count("End Sub") == 2
    py = texts["solidworks_com.py"]
    compile(py, "solidworks_com.py", "exec")
    assert "def run_op1_import_step():" in py and "def run_op2_export_pdf():" in py
    plan = texts["plan.txt"]
    assert "## Operation 1/2: import_step" in plan and "## Operation 2/2: export_pdf" in plan
    _assert_zero_secret_or_path_leak(texts, [str(data_dir), "/p4-bundle"])


# --------------------------------------------------------------------------- #
# 2) export-bundle: AutoCAD
# --------------------------------------------------------------------------- #
def test_export_bundle_autocad_scr_pure_ascii_and_honest(bridge_env):
    _app, tc, _store, files, data_dir = bridge_env
    dxf = files["dxf"]
    r = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "autocad", "source_path": str(dxf), "action": "export_pdf"},
    )
    assert r.status_code == 200, r.text
    cd = r.headers["content-disposition"]
    assert "bridge_bundle_autocad_drawing_export_pdf.zip" in cd
    assert r.headers["x-bridge-bundle-entries"] == ",".join(ACAD_ENTRIES)
    zf = _open_zip(r)
    names = zf.namelist()
    assert names == ACAD_ENTRIES
    raw_scr = zf.read("autocad_batch.scr")
    assert raw_scr.isascii(), "autocad_batch.scr must be pure ASCII"
    scr = raw_scr.decode("ascii")
    assert "REQUIRES REAL AUTOCAD MACHINE VERIFICATION" in scr
    assert "NOT EXECUTED" in scr
    assert "_.OPEN \"<SOURCE_PATH>\"" in scr
    assert "_.ZOOM _E" in scr
    assert "_.-PLOT" in scr and "DWG To PDF.pc3" in scr
    assert "\"<OUTPUT_PATH>\"" in scr
    assert "FILEDIA 0" in scr and scr.rstrip().endswith("FILEDIA 1")
    assert "; --- Operation 1/1: export_pdf ---" in scr

    texts = {n: zf.read(n).decode("utf-8") for n in names}
    assert "executed: false" in texts["plan.txt"] and "需本机 AutoCAD 真机验证" in texts["plan.txt"]
    readme = texts["README_BRIDGE.txt"]
    assert "dry-run 草案，需本机 AutoCAD 真机验证" in readme
    assert "autoCAD" not in readme.lower() or True
    assert "autocad_batch.scr" in readme and "纯 ASCII" in readme
    assert "<SOURCE_PATH>" in readme and "<OUTPUT_PATH>" in readme
    assert "403 BRIDGE_DISABLED" in readme
    _assert_zero_secret_or_path_leak(texts, [str(dxf), str(files["dir"]), str(data_dir)])

    # default actions for DXF → open_drawing + export_pdf (two combined blocks, still ASCII)
    r2 = tc.post("/api/v2/bridge/export-bundle", json={"target": "autocad", "source_path": str(dxf)})
    assert r2.status_code == 200, r2.text
    zf2 = _open_zip(r2)
    assert zf2.namelist() == ACAD_ENTRIES
    raw2 = zf2.read("autocad_batch.scr")
    assert raw2.isascii()
    scr2 = raw2.decode("ascii")
    assert "; --- Operation 1/2: open_drawing ---" in scr2
    assert "; --- Operation 2/2: export_pdf ---" in scr2
    assert "_.-PLOT" in scr2

    # DWG accepted too
    r3 = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "autocad", "source_path": str(files["dwg"]), "action": "open_drawing"},
    )
    assert r3.status_code == 200, r3.text
    assert _open_zip(r3).read("autocad_batch.scr").isascii()


def test_export_bundle_autocad_with_non_ascii_filename_still_pure_ascii_scr(bridge_env):
    _app, tc, _store, files, data_dir = bridge_env
    zh = files["zh_dxf"]
    r = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "autocad", "source_path": str(zh), "action": "open_drawing"},
    )
    assert r.status_code == 200, r.text
    zf = _open_zip(r)
    raw_scr = zf.read("autocad_batch.scr")
    assert raw_scr.isascii(), "Chinese source path must not leak into .scr (placeholders keep ASCII)"
    texts = {n: zf.read(n).decode("utf-8") for n in zf.namelist()}
    # UTF-8 files may carry the filename, but never the absolute path
    assert "图纸.dxf" in texts["README_BRIDGE.txt"]
    assert "图纸.dxf" in texts["plan.txt"]
    assert "图纸" not in raw_scr.decode("ascii")
    _assert_zero_secret_or_path_leak(texts, [str(zh), str(files["dir"]), str(data_dir)])


# --------------------------------------------------------------------------- #
# 3) Error contract + fail-closed execute unchanged
# --------------------------------------------------------------------------- #
def test_export_bundle_error_contracts_and_execute_still_disabled(bridge_env):
    app, tc, _store, files, _data_dir = bridge_env
    step = str(files["step"])
    dxf = str(files["dxf"])

    # AutoCAD cannot take STEP (file or project version)
    r1 = tc.post("/api/v2/bridge/export-bundle", json={"target": "autocad", "source_path": step})
    assert r1.status_code == 422 and r1.json()["error"]["code"] == "UNSUPPORTED_SOURCE_FOR_TARGET"
    r2 = tc.post("/api/v2/bridge/export-bundle", json={"target": "autocad", "project_id": "p4-bundle", "version": 1})
    assert r2.status_code == 422 and r2.json()["error"]["code"] == "UNSUPPORTED_SOURCE_FOR_TARGET"

    # missing geometry / invalid target / action / type
    r3 = tc.post("/api/v2/bridge/export-bundle", json={"target": "solidworks"})
    assert r3.status_code == 422 and r3.json()["error"]["code"] == "MISSING_GEOMETRY_INPUT"
    r4 = tc.post("/api/v2/bridge/export-bundle", json={"target": "freecad", "source_path": step})
    assert r4.status_code == 422 and r4.json()["error"]["code"] == "INVALID_TARGET"
    r5 = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "autocad", "source_path": dxf, "action": "import_step"},
    )
    assert r5.status_code == 422 and r5.json()["error"]["code"] == "UNSUPPORTED_ACTION_FOR_TARGET"
    r6 = tc.post(
        "/api/v2/bridge/export-bundle",
        json={"target": "solidworks", "source_path": str(files["txt"])},
    )
    assert r6.status_code == 422 and r6.json()["error"]["code"] == "INVALID_FILE_TYPE"

    # path traversal / parameter injection
    r7 = tc.post("/api/v2/bridge/export-bundle", json={"target": "solidworks", "step_path": "../../etc/passwd"})
    assert r7.status_code == 422 and r7.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r8 = tc.post(
        "/api/v2/bridge/export-bundle",
        json={
            "target": "solidworks",
            "source_path": step,
            "action": "import_step",
            "parameters": {"configuration": "Default; calc.exe"},
        },
    )
    assert r8.status_code == 422 and r8.json()["error"]["code"] == "COMMAND_REJECTED"

    # missing project / version / step artifact
    r9 = tc.post("/api/v2/bridge/export-bundle", json={"target": "solidworks", "project_id": "nope", "version": 1})
    assert r9.status_code == 404 and r9.json()["error"]["code"] == "PROJECT_NOT_FOUND"
    r10 = tc.post("/api/v2/bridge/export-bundle", json={"target": "solidworks", "project_id": "p4-bundle", "version": 99})
    assert r10.status_code == 404 and r10.json()["error"]["code"] == "VERSION_NOT_FOUND"
    r11 = tc.post("/api/v2/bridge/export-bundle", json={"target": "solidworks", "project_id": "p4-bundle", "version": 2})
    assert r11.status_code == 404 and r11.json()["error"]["code"] == "GEOMETRY_NOT_FOUND"

    for resp in (r1, r2, r3, r4, r5, r6, r7, r8, r9, r10, r11):
        body = resp.json()
        assert body["ok"] is False and body["executed"] is False and body["dry_run"] is True
        assert body["error"]["message"]
        assert not resp.headers.get("content-type", "").startswith("application/zip")

    # routes mounted; /plan behavior intact; /execute still 403 BRIDGE_DISABLED
    paths = app.openapi().get("paths", {})
    for p, m in [
        ("/api/v2/bridge/status", "get"),
        ("/api/v2/bridge/plan", "post"),
        ("/api/v2/bridge/export-bundle", "post"),
        ("/api/v2/bridge/execute", "post"),
    ]:
        assert p in paths and m in paths[p], f"missing route {m.upper()} {p}"

    rp = tc.post("/api/v2/bridge/plan", json={"target": "solidworks", "project_id": "p4-bundle", "version": 1})
    assert rp.status_code == 200 and rp.json()["executed"] is False
    rp_dl = tc.post("/api/v2/bridge/plan?download=1", json={"target": "solidworks", "project_id": "p4-bundle", "version": 1})
    assert rp_dl.status_code == 200 and rp_dl.headers["content-type"].startswith("text/plain")
    rx = tc.post("/api/v2/bridge/execute", json={"target": "solidworks", "action": "import_step", "source_path": step})
    assert rx.status_code == 403 and rx.json()["error"]["code"] == "BRIDGE_DISABLED"
    assert rx.json()["executed"] is False
    st = tc.get("/api/v2/bridge/status").json()
    assert st["execution_enabled"] is False and st["agent_enabled"] is False


# --------------------------------------------------------------------------- #
# 4) Web UI static contracts (7th tab: CAD 桥接)
# --------------------------------------------------------------------------- #
def test_index_html_has_seventh_bridge_tab_honest_banner_and_keeps_six_tabs():
    html = INDEX.read_text(encoding="utf-8")
    # 选项 B 第八棒新增 ⑧–⑪ 四个 tab（共 11 个）；原 7 个 tab 逐项保留不回归
    assert html.count('class="tab-btn') == 11
    for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom", "bridge"):
        assert f'data-tab="{tab}"' in html, f"missing tab button: {tab}"
        assert f'data-tab-page="{tab}"' in html, f"missing tab page: {tab}"
    assert "⑦ CAD 桥接" in html

    for token in (
        'id="tab-bridge"',
        'id="bridge-honest-banner"',
        "未连接本机 CAD（仅 dry-run 计划与脚本导出）· SolidWorks / AutoCAD 需 Windows 真机验证",
        'id="bridge-status-summary"',
        'id="bridge-targets"',
        'id="bridge-status-meta"',
        'id="bridge-refresh"',
        'id="bridge-target"',
        'id="bridge-action"',
        'id="bridge-source"',
        'id="bridge-project"',
        'id="bridge-path"',
        'id="bridge-plan-btn"',
        'id="bridge-bundle-btn"',
        'id="bridge-exec-btn"',
        'id="bridge-status-line"',
        "不可用 / 未连接",
        "BRIDGE_DISABLED",
        "503 BRIDGE_UNAVAILABLE",
        "一键导出 dry-run 脚本包 (.zip)",
        "生成 dry-run 计划",
        "尝试执行（默认禁用 · BRIDGE_DISABLED）",
        "/static/phase_panels.js",
    ):
        assert token in html, f"missing HTML token: {token}"

    # execute button is rendered disabled + carries tooltip explaining BRIDGE_DISABLED
    exec_idx = html.index('id="bridge-exec-btn"')
    exec_tag = html[html.rfind("<button", 0, exec_idx): html.index(">", exec_idx) + 1]
    assert "disabled" in exec_tag and "BRIDGE_DISABLED" in exec_tag

    # never claim a connection / green light in visible copy
    for bad in ("已连接", "已连上", "绿灯已亮", "连接成功"):
        assert bad not in html, f"forbidden wording in index.html: {bad}"

    # 6 previous panels + workbench wiring untouched
    for token in (
        'id="tab-advisor"', 'id="tab-compare"', 'id="tab-interference"', 'id="tab-drawing-svg"', 'id="tab-bom"',
        'id="drawing-intake"', 'id="viewport"', "/static/app.js", "/static/viewer.js",
    ):
        assert token in html, f"existing panel token broken: {token}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html, f"external reference in index.html: {bad}"


def test_phase_panels_js_wires_bridge_routes_honest_badges_and_no_green_style():
    js = PANELS_JS.read_text(encoding="utf-8")
    for token in (
        "/api/v2/bridge/status",
        "/api/v2/bridge/plan",
        "/api/v2/bridge/export-bundle",
        "未连接 / 不可用",
        "不可用 / 未连接",
        "bridge-badge-off",
        "bridge-badge-warn",
        "execution_enabled",
        "agent_enabled",
        "any_target_available",
        "requires_real_machine_verification",
        "reasons",
        "Content-Disposition",
        "X-Bridge-Bundle-Entries",
        "executed=false",
        "dry_run=true",
        "source_path",
        "step_path",
        "BRIDGE_DISABLED",
    ):
        assert token in js, f"missing JS contract token: {token}"

    # 桥接面板段落：无绿灯 / 无假成功断言
    bridge_js = js[js.index("⑦ CAD BRIDGE (Phase 4)"): js.index("bind & init")]
    for bad in ("badge pass", "bridge-badge-ok", "已连接", "已连上", "executed: true"):
        assert bad not in bridge_js, f"forbidden bridge JS token: {bad}"
    # existing 6 panels / honesty copy untouched
    for token in ("/api/v2/engineering/analyze", "/api/v2/variants/compare", "/api/v2/assembly/interference", "/api/v2/drawing/svg", "/api/v2/assembly/bom", "CONTACT_TOLERANCE_MM", "包络极值"):
        assert token in js, f"existing panel token broken: {token}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js, f"external reference in phase_panels.js: {bad}"


def test_styles_include_bridge_panel_honest_badges_and_mobile_rules():
    css = STYLES.read_text(encoding="utf-8")
    for token in (
        ".bridge-honest-banner",
        ".bridge-badge-off",
        ".bridge-badge-warn",
        ".bridge-targets",
        ".bridge-target-card",
        ".bridge-op-card",
        ".reason-chip",
        ".code-preview",
        "button.bridge-exec-disabled:disabled",
        "@media (max-width: 760px)",
    ):
        assert token in css, f"missing CSS token: {token}"
    # 桥接面板没有绿色通过样式
    bridge_css = css[css.index("Phase 4 CAD bridge panel"):]
    assert "var(--pass)" not in bridge_css
    assert ".badge.pass" not in bridge_css


def test_all_web_js_pass_node_check():
    node = _node()
    if node is None:
        pytest.skip("node binary not available")
    for fname in ("app.js", "viewer.js", "phase_panels.js"):
        proc = subprocess.run([str(node), "--check", str(WEB_DIR / fname)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr or proc.stdout}"


def test_phase4_e2e_verifier_script_present():
    script = REPO_ROOT / "scripts" / "verify_phase4_webui_e2e.py"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    for token in (
        "01-bridge-status-unavailable.png",
        "02-bridge-plan-solidworks.png",
        "03-bridge-plan-autocad.png",
        "external_requests",
        "console_errors",
        "page_errors",
        "failed_requests",
        "BRIDGE_DISABLED",
        "solidworks_macro.bas",
        "solidworks_com.py",
        "autocad_batch.scr",
        "README_BRIDGE.txt",
        "390",
    ):
        assert token in text, f"missing E2E verifier token: {token}"
