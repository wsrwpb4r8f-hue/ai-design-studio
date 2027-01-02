#!/usr/bin/env python3
"""C3 —— 专业四栏工作台 + 中英文切换（ZH/EN）+ 浏览器端 Web Speech API 语音按钮 + C1 多模态入口 真无头 Chromium E2E 验收。

流程：
  1. 在临时目录用真实 build123d 沙箱构建 P01 安装板并写入真实 ProjectStore（离线、零外部网络）。
  2. 启动真实 FastAPI 应用（ais.server.create_app，uvicorn 绑定 127.0.0.1 随机端口，零真实 Key）。
  3. Playwright 无头 Chromium 断言：
       * 四栏骨架：左栏项目/模板/文件（10 零件模板快选 + 导出格式区）、中栏 3D 预览 + 工程工作区 tabs、
         右栏对话/工程图输入/参数/顾问、底栏可折叠实时日志（展开/折叠/清空，条目全部来自真实 /api/ 响应，
         时间戳 + 方法 + 路径 + HTTP 状态码 + 错误码）；
       * 真实项目载入：P01 版本、STL 预览、PartSpec 参数面板、C1–C5 自检表、STEP/STL 下载链接；
       * 中英文切换：点右上角 EN → 页面标题/四栏标题/topbar/全部 tab 标签/drawing-mode 下拉/按钮/语言隐私说明
         即时切为英文（无需刷新），localStorage ais.ui.lang=en；切回「中」恢复中文；
       * 语音按钮：真实按钮 + 永不隐藏的隐私说明（浏览器端识别、Chromium 可能外发厂商云端、非完全离线、
         Firefox/部分 WebView 可能不支持），能力探测诚实（可用则启用，不支持则 disabled 且零伪造转写）；
       * C1 多模态入口：GET /api/v2/intake/capabilities 真实能力面板（PDF available/渲染器、Multi-view
         reconstruction_status=not_executed、Sketch dimension_recognition=false、Voice backend_connected=false），
         并真实上传 PDF / 2 视图 MultiView / 手绘草图 走 POST /api/v2/intake/{pdf,multiview,sketch}，
         断言诚实边界（not_executed / geometry_generated=false / 未接入 VLM）；
    全程断言：0 console error、0 page error、0 失败请求、0 外部网络请求。
  4. 高清（deviceScaleFactor=2）截图保存到 --out-dir（默认 downloads/c3-pro-ui-e2e/）：
       01-desktop-zh-1440.png（中文 1440×900 四栏 + 展开底日志）
       02-desktop-en-1440.png（英文 1440×900 同场景）
       03-voice-privacy-and-c1-intake.png（语音隐私说明 + C1 多模态入口真实能力/上传结果）
       04-mobile-390-zh.png（390px 移动端，断言全部 11 tab 横向溢出 0 px）

用法（用工作区 aisvenv 解释器）：
    aisvenv/bin/python scripts/verify_c3_pro_ui_e2e.py --out-dir <workspace>/downloads/c3-pro-ui-e2e
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import zlib
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _workspace_root() -> Path:
    for cand in (REPO_ROOT.parents[1], REPO_ROOT.parents[0]):
        try:
            if (cand / "downloads").is_dir():
                return cand
        except Exception:
            continue
    return REPO_ROOT.parent


_WS = _workspace_root()
_PW_LIBS = _WS / ".tools" / "pwlibs" / "usr" / "lib" / "x86_64-linux-gnu"
_PW_BROWSERS = _WS / ".cache" / "ms-playwright"
if _PW_BROWSERS.is_dir():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_PW_BROWSERS))
if _PW_LIBS.is_dir():
    _cur = os.environ.get("LD_LIBRARY_PATH", "")
    if str(_PW_LIBS) not in _cur.split(":"):
        os.environ["LD_LIBRARY_PATH"] = str(_PW_LIBS) + ((":" + _cur) if _cur else "")

DEFAULT_OUT = _WS / "downloads" / "c3-pro-ui-e2e"
VIEW_W, VIEW_H = 1440, 900
DSF = 2

ALL_TABS = (
    "workbench", "advisor", "compare", "interference", "drawing-svg", "bom",
    "bridge", "templates", "estimate", "tolerance", "render",
)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def seed_project(data_dir: Path) -> dict[str, Any]:
    """Build P01 mounting plate with the real sandbox pipeline and store it (offline, no LLM)."""
    from ais.config import load_settings  # noqa: F401  (import order avoids circular import)
    from ais.pipeline import run_part
    from ais.sandbox import SandboxConfig
    from ais.storage import ProjectStore

    spec = json.loads((REPO_ROOT / "tests" / "parts" / "P01.json").read_text(encoding="utf-8"))
    script = (REPO_ROOT / "tests" / "parts" / "scripts" / "P01.py").read_text(encoding="utf-8")
    sb_root = data_dir / "_sandbox"
    sb_root.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig(wall_seconds=90.0, cpu_seconds=60, workdir_root=str(sb_root), nproc=4096)
    store = ProjectStore(data_dir)
    adir = data_dir / "_run-P01"
    adir.mkdir(parents=True, exist_ok=True)
    res = run_part(spec, script, artifact_dir=adir, sandbox_config=cfg)
    assert res.build.get("ok"), f"P01 build failed: {res.build}"
    pid = "proj-p01-mounting-plate"
    store.create_project("安装板 P01（100×60×8）", project_id=pid)
    store.save_version(
        pid,
        1,
        spec=res.spec,
        script=script,
        artifacts={"step": res.build["step_path"], "stl": res.build["stl_path"]},
        measure=res.measurement,
        checks=res.checks,
        repair_log={"version": 1, "round": 0, "passed_after": 1, "rounds": []},
        version_meta={"version": 1, "status": "preview_ready", "outcome": "first_pass"},
    )
    store.update_project(pid, state="PREVIEW_READY", current_version=1, last_good_version=1)
    return {"project_id": pid, "volume_mm3": (res.measurement or {}).get("volume"), "bbox": (res.measurement or {}).get("bbox_size")}


def start_server(data_dir: Path, port: int):
    import uvicorn

    from ais.config import load_settings
    from ais.server import create_app

    settings = load_settings(root=data_dir, env={})
    settings.data_dir = data_dir
    app = create_app(settings=settings, enable_live_vlm=False)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "uvicorn server did not start"
    return server


def png_size(path: Path) -> list[int]:
    raw = path.read_bytes()[:32]
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", raw[16:24])
    return [w, h]


def make_png(width: int, height: int, pattern: str = "lines") -> bytes:
    """Create a small real PNG (stdlib only): white background with black ink strokes."""
    rows = []
    for y in range(height):
        row = bytearray([0])  # filter type 0
        for x in range(width):
            edge = 6 <= x < width - 6 and 6 <= y < height - 6
            ink = False
            if edge:
                if pattern == "lines":
                    ink = (x == 20 or y == 20 or abs((x - y)) <= 1)
                elif pattern == "box":
                    ink = (x in (20, width - 21) or y in (20, height - 21) or abs(x - y - 10) <= 2)
                else:
                    ink = (x + y) % 17 == 0
            v = 30 if ink else 245
            row.extend((v, v, v))
        rows.append(bytes(row))
    raw = b"".join(rows)

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def make_pdf() -> bytes:
    """Create a tiny real 1-page PDF with pymupdf (local library, offline)."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=200, height=150)
    page.insert_text((20, 40), "P01 mounting plate 100x60x8", fontsize=9)
    data = doc.tobytes()
    doc.close()
    return data


def layout_check(page, section: str) -> dict[str, Any]:
    return page.evaluate(
        """(sel) => {
        const pageEl = document.querySelector(sel);
        const vw = window.innerWidth;
        const docOverflow = document.documentElement.scrollWidth - vw;
        const pageOverflow = pageEl.scrollWidth - pageEl.clientWidth;
        const clipped = [];
        const outOfView = [];
        for (const n of pageEl.querySelectorAll('*')) {
          const cs = getComputedStyle(n);
          if (n.clientWidth > 0 && n.scrollWidth > n.clientWidth + 2 && cs.overflowX === 'hidden') {
            const cls = String(n.className || '');
            if (cls.indexOf('code-preview') < 0 && cls.indexOf('project-title') < 0) {
              clipped.push({tag: n.tagName, cls: cls, text: (n.textContent || '').slice(0, 80)});
            }
          }
        }
        for (const n of pageEl.querySelectorAll('table, .card, .kpi, .banner, .c1-cap-card, .c1-channel, .param-row, .clarify-card, .viewer-toolbar, .workspace-dock')) {
          const r = n.getBoundingClientRect();
          if (r.width > 0 && (r.right > vw + 1 || r.left < -1)) {
            outOfView.push({tag: n.tagName, cls: String(n.className || ''), left: Math.round(r.left), right: Math.round(r.right)});
          }
        }
        return {docOverflow, pageOverflow, clipped, outOfView, vw};
      }""",
        section,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(tempfile.mkdtemp(prefix="ais-c3-e2e-"))

    report: dict[str, Any] = {
        "ok": False,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "out_dir": str(out_dir),
        "checks": [],
        "screenshots": {},
        "key_values": {},
        "console_errors": [],
        "page_errors": [],
        "failed_requests": [],
        "external_requests": [],
    }

    def check(name: str, cond: bool, detail: Any = None) -> None:
        report["checks"].append({"name": name, "ok": bool(cond), "detail": detail})
        if not cond:
            raise AssertionError(f"CHECK FAILED: {name} :: {detail!r}")

    try:
        seed = seed_project(data_dir)
        report["seed"] = seed
        port = _free_port()
        server = start_server(data_dir, port)
        base = f"http://127.0.0.1:{port}"
        report["base_url"] = base

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(
                headless=True,
                args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"],
            )
            ctx = browser.new_context(viewport={"width": VIEW_W, "height": VIEW_H}, device_scale_factor=DSF)
            page = ctx.new_page()
            console_errors = report["console_errors"]
            page_errors = report["page_errors"]
            requests: list[str] = []
            failed_requests: list[str] = []
            bad_responses: list[str] = []
            report["_requests"] = requests
            report["_failed_requests"] = failed_requests
            report["_bad_responses"] = bad_responses

            page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("request", lambda r: requests.append(r.url))
            page.on("requestfailed", lambda r: failed_requests.append(f"{r.url} :: {r.failure}"))
            page.on(
                "response",
                lambda r: (bad_responses.append(f"{r.status} {r.url}"), console_errors.append(f"HTTP {r.status} {r.url}"))
                if r.status >= 400
                else None,
            )
            report["_page"] = page

            page.goto(base + "/", wait_until="load")
            page.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=90000)
            page.wait_for_function(
                "() => document.getElementById('health-engine').textContent.indexOf('build123d') >= 0",
                timeout=30000,
            )
            page.wait_for_function(
                "() => document.querySelectorAll('#quick-template-list .quick-tpl-item').length === 10",
                timeout=30000,
            )
            page.wait_for_function(
                "() => document.querySelectorAll('#c1-capabilities .c1-cap-card').length === 4",
                timeout=30000,
            )
            page.wait_for_timeout(400)

            # ------------------------------------------------------------------ 1) four-pane skeleton + chrome
            check("11 tab buttons remain", page.locator("#tabbar .tab-btn").count() == 11, page.locator("#tabbar .tab-btn").count())
            check("11 tab pages remain", page.locator("[data-tab-page]").count() == 11, page.locator("[data-tab-page]").count())
            for sel in ("#col-left", "#col-center", "#col-right", "#bottom-log-panel"):
                check(f"four-pane element {sel} visible", page.locator(sel).is_visible())
            check("left column title (zh)", "左栏 · 项目 / 模板 / 文件" in page.inner_text("#col-left .col-title"), page.inner_text("#col-left .col-title"))
            check("center column title (zh)", "中栏 · 3D 预览 / 工程工作区" in page.inner_text("#col-center .col-title"), page.inner_text("#col-center .col-title"))
            check("right column title (zh)", "右栏 · 对话 / 图纸输入 / 参数 / 顾问" in page.inner_text("#col-right .col-title"), page.inner_text("#col-right .col-title"))
            check("bottom log title (zh)", "底栏 · 实时日志" in page.inner_text("#btn-log-toggle"), page.inner_text("#btn-log-toggle"))
            check("language switch present with 中/EN", page.locator("#lang-switch .lang-btn").count() == 2 and page.inner_text("#btn-lang-zh") == "中" and page.inner_text("#btn-lang-en") == "EN")
            check("zh active by default", "active" in (page.get_attribute("#btn-lang-zh", "class") or ""))

            boxes = page.evaluate(
                """() => {
                const get = (s) => { const r = document.querySelector(s).getBoundingClientRect(); return {l: r.left, t: r.top, r: r.right, b: r.bottom, w: r.width, h: r.height}; };
                return {left: get('#col-left'), center: get('#col-center'), right: get('#col-right'), log: get('#bottom-log-panel'), vw: window.innerWidth, vh: window.innerHeight};
              }"""
            )
            report["key_values"]["desktop_boxes"] = boxes
            check("desktop 3 columns side by side (left < center < right, no overlap)", boxes["left"]["r"] <= boxes["center"]["l"] + 1 and boxes["center"]["r"] <= boxes["right"]["l"] + 1, boxes)
            check("desktop columns fill 1440 width", abs(boxes["right"]["r"] - 1440) <= 1 and boxes["left"]["l"] == 0, boxes)
            check("desktop columns have usable widths (>= 240px each)", boxes["left"]["w"] >= 240 and boxes["center"]["w"] >= 400 and boxes["right"]["w"] >= 360, boxes)
            check("bottom log bar spans full width under the three columns", boxes["log"]["l"] <= 1 and abs(boxes["log"]["r"] - 1440) <= 1 and boxes["log"]["t"] >= boxes["left"]["b"] - 1, boxes)

            wb_layout = layout_check(page, "#tab-workbench")
            check(
                "workbench layout: no horizontal overflow / no clipped text / nothing out of view",
                wb_layout["docOverflow"] <= 1 and wb_layout["pageOverflow"] <= 1 and not wb_layout["clipped"] and not wb_layout["outOfView"],
                wb_layout,
            )

            # left column: 10-part template quick picker + export formats area
            check("quick templates list has 10 templates", page.locator("#quick-template-list .quick-tpl-item").count() == 10, page.locator("#quick-template-list .quick-tpl-item").count())
            check("quick templates loaded from GET /api/v2/templates", any(u.endswith("/api/v2/templates") for u in requests))
            check("export formats area present (GLB / SVG / BOM CSV)", page.locator("#export-formats [data-jump-tab]").count() == 3)
            # center column: workspace dock with all 11 tabs
            check("workspace dock lists 11 engineering tabs", page.locator("#workspace-dock .dock-tab").count() == 11, page.locator("#workspace-dock .dock-tab").count())
            check("center main 3D viewport present", page.locator("#col-center #viewport").count() == 1 and page.locator("#viewport").is_visible())
            # right column: drawing intake (live default), text/voice input, C1 intake, params, checks, advisor card
            check("drawing intake inside right column", page.locator("#col-right #drawing-intake #drawing-form #drawing-file").count() == 1)
            check("drawing-mode default is live", page.evaluate("() => document.getElementById('drawing-mode').value") == "live")
            check("chat input + voice button inside right column", page.locator("#col-right #chat-input #design-text").count() == 1 and page.locator("#col-right #btn-voice").count() == 1)
            check("C1 multimodal intake inside right column", page.locator("#col-right #c1-intake").count() == 1)
            check("advisor quick card opens ② Engineering Advisor tab", page.locator("#col-right #advisor-quick-card [data-jump-tab='advisor']").count() == 1)

            # ------------------------------------------------------------------ 2) voice privacy note + honest capability
            check("voice button visible with label", page.locator("#btn-voice").is_visible() and "语音输入" in page.inner_text("#btn-voice"), page.inner_text("#btn-voice"))
            privacy = page.inner_text("#voice-privacy-note")
            for tok in ("浏览器端识别", "Web Speech API", "Chromium", "厂商云端服务", "非完全离线", "Firefox", "WebView", "不上传、不保存任何音频"):
                check(f"voice privacy note carries: {tok}", tok in privacy, privacy)
            voice_status = page.inner_text("#voice-status")
            check("voice capability honestly probed (available or disabled with reason)", ("语音输入可用" in voice_status) or ("语音输入不可用" in voice_status), voice_status)
            if "语音输入不可用" in voice_status:
                check("unsupported browser -> voice button honestly disabled", page.locator("#btn-voice").is_disabled())
                check("unsupported browser -> button marked voice-unsupported", "voice-unsupported" in (page.get_attribute("#btn-voice", "class") or ""))
            else:
                check("supported browser -> voice button enabled", not page.locator("#btn-voice").is_disabled())
            report["key_values"]["voice_status_zh"] = voice_status
            report["key_values"]["voice_privacy_note_zh"] = privacy

            # ------------------------------------------------------------------ 3) C1 real capability panel
            caps_txt = page.inner_text("#c1-capabilities")
            check("C1 capability panel rendered 4 channels (PDF / Multi-view / Sketch / Voice)", page.locator("#c1-capabilities .c1-cap-card").count() == 4)
            check("C1 capabilities read from GET /api/v2/intake/capabilities", any(u.endswith("/api/v2/intake/capabilities") for u in requests))
            check("C1 Multi-view honestly shows reconstruction_status not_executed", "not_executed" in caps_txt and "geometry_generated=false" in caps_txt, caps_txt[:500])
            check("C1 Sketch honestly shows dimension_recognition=false", "dimension_recognition=false" in caps_txt, caps_txt[:800])
            check("C1 Voice honestly shows backend_connected=false", "backend_connected=false" in caps_txt, caps_txt[:1200])
            check("C1 probe status shows real contract_version + external_calls_made=false", "c1-multimodal-intake-v1" in page.inner_text("#c1-probe-status") and "external_calls_made=false" in page.inner_text("#c1-probe-status"), page.inner_text("#c1-probe-status"))
            check("C1 honest boundary box present", "not_executed" in page.inner_text("#c1-honesty") and "backend_connected=false" in page.inner_text("#c1-honesty"))
            report["key_values"]["c1_capabilities_zh"] = caps_txt

            # ------------------------------------------------------------------ 4) bottom live log: real entries only
            page.click("#btn-log-toggle-2")
            page.wait_for_selector("#log-body:not(.hidden)", timeout=5000)
            check("log panel expands", page.locator("#log-body").is_visible() and page.get_attribute("#btn-log-toggle", "aria-expanded") == "true")
            log_lines = page.locator("#log-list .log-line")
            check("log panel recorded real operations (>= 8)", log_lines.count() >= 8, log_lines.count())
            log_texts = page.evaluate("() => Array.from(document.querySelectorAll('#log-list .log-line')).map(n => Array.from(n.children).map(c => c.textContent).join(' '))")
            ts_re = re.compile(r"^\[\d\d:\d\d:\d\d\]\s+(GET|POST|PUT|DELETE|PATCH|VOICE)")
            check("every log line has real timestamp + method", all(ts_re.match(t.strip()) for t in log_texts), log_texts[:3])
            joined_log = "\n".join(log_texts)
            for tok in ("GET /api/health 200", "GET /api/projects 200", "GET /api/v2/templates 200", "GET /api/v2/intake/capabilities 200"):
                check(f"log shows real {tok}", tok in joined_log, joined_log[:800])
            api_paths_in_log = set(re.findall(r"(/api/[A-Za-z0-9_./-]+)", joined_log))
            api_paths_requested = set(re.findall(r"^https?://[^/]+(/api/[A-Za-z0-9_./-]+)", "\n".join(requests), re.M))
            check("log contains no API path that was not actually requested", api_paths_in_log.issubset(api_paths_requested), sorted(api_paths_in_log - api_paths_requested))
            check("log summary shows latest real entry", "→ 200" in page.inner_text("#log-summary"), page.inner_text("#log-summary"))

            # clear then re-collapse
            page.click("#btn-log-clear")
            page.wait_for_timeout(150)
            check("log clear empties the list honestly", page.locator("#log-list .log-line").count() == 0 and page.inner_text("#log-count").strip().startswith("0"), page.inner_text("#log-count"))
            check("log empty state text present", "暂无操作记录" in page.inner_text("#log-list"), page.inner_text("#log-list"))
            page.click("#btn-log-toggle-2")
            page.wait_for_timeout(150)
            check("log panel collapses again", not page.locator("#log-body").is_visible() and page.get_attribute("#btn-log-toggle", "aria-expanded") == "false")

            # ------------------------------------------------------------------ 5) open seeded project in workbench
            page.locator("#project-list .project-item", has_text="安装板 P01").first.click()
            page.wait_for_function(
                "() => { const s = document.getElementById('viewport-stats'); return s && s.textContent.indexOf('三角面') >= 0; }",
                timeout=30000,
            )
            page.wait_for_timeout(500)
            wtxt = page.inner_text("#tab-workbench")
            check("project list shows the seeded project", "安装板 P01" in page.inner_text("#project-list"))
            check("version list shows v1 passed", "v1" in page.inner_text("#version-list") and "一次通过" in page.inner_text("#version-list"), page.inner_text("#version-list"))
            check("3D preview loaded real STL stats", "三角面" in page.inner_text("#viewport-stats") and "bbox 100 × 60 × 8 mm" in page.inner_text("#viewport-stats"), page.inner_text("#viewport-stats"))
            check("viewer title shows v1 (zh)", "3D 预览 — v1" in page.inner_text("#viewer-title"), page.inner_text("#viewer-title"))
            check("PartSpec params rendered dynamically", page.locator("#params-list .param-row").count() >= 4, page.locator("#params-list .param-row").count())
            check("C1–C5 checks table rendered", page.locator("#checks-table table.checks tr.check-row").count() >= 4, page.locator("#checks-table table.checks tr.check-row").count())
            check("STEP/STL download links present", page.locator("#download-links a.dl-btn").count() == 2)
            check("zh drawing-mode options intact (live/replay/mock)", page.evaluate("() => Array.from(document.querySelectorAll('#drawing-mode option')).map(o => o.value).join(',')") == "live,replay,mock")

            # expand log again so both language screenshots show the live log with real entries
            page.click("#btn-log-toggle-2")
            page.wait_for_timeout(250)
            log_lines_after = page.locator("#log-list .log-line").count()
            check("log records the project/version/STL operations after clear", log_lines_after >= 3, log_lines_after)
            joined_log2 = page.evaluate("() => Array.from(document.querySelectorAll('#log-list .log-line')).map(n => Array.from(n.children).map(c => c.textContent).join(' ')).join('\\n')")
            for tok in ("GET /api/projects/proj-p01-mounting-plate/versions/1 200",):
                check(f"log shows real {tok}", tok in joined_log2, joined_log2[:600])

            shot01 = out_dir / "01-desktop-zh-1440.png"
            page.screenshot(path=str(shot01))
            report["screenshots"]["01-desktop-zh-1440"] = {"path": str(shot01), "bytes": shot01.stat().st_size, "pixels": png_size(shot01)}

            # ------------------------------------------------------------------ 6) EN switch: instant, complete, no reload
            req_count_before = len(requests)
            page.click("#btn-lang-en")
            page.wait_for_function("() => document.querySelector('#tabbar .tab-btn[data-tab=\"workbench\"]').textContent.indexOf('Workbench') >= 0", timeout=5000)
            page.wait_for_timeout(300)
            check("language switch triggers zero extra network requests", len(requests) == req_count_before, [u for u in requests[req_count_before:]])
            check("EN: page title translated", "Local CAD Workbench" in page.title(), page.title())
            check("EN: html lang attribute is en", page.evaluate("() => document.documentElement.lang") == "en")
            check("EN: localStorage remembers choice", page.evaluate("() => localStorage.getItem('ais.ui.lang')") == "en")
            check("EN: EN button active / 中 inactive", "active" in (page.get_attribute("#btn-lang-en", "class") or "") and "active" not in (page.get_attribute("#btn-lang-zh", "class") or ""))
            en_tabs = page.evaluate("() => Array.from(document.querySelectorAll('#tabbar .tab-btn')).map(b => b.textContent)")
            for lbl in ("① Workbench", "② Engineering Advisor", "③ Variant Compare", "④ Assembly Interference", "⑤ 2D Drawing SVG", "⑥ BOM", "⑦ CAD Bridge", "⑧ Templates & KB", "⑨ Cost / Stress / Matrix", "⑩ Tolerance & Fits", "⑪ Render / Blender & GLB"):
                check(f"EN tab label: {lbl}", any(lbl in t for t in en_tabs), en_tabs)
            check("EN: left/center/right column titles translated", all(s in page.inner_text("#col-left .col-title") + page.inner_text("#col-center .col-title") + page.inner_text("#col-right .col-title") for s in ("Left ·", "Center ·", "Right ·")))
            check("EN: bottom log title translated", "Bottom · Live Log" in page.inner_text("#btn-log-toggle"), page.inner_text("#btn-log-toggle"))
            check("EN: drawing-mode live option translated (value kept)", "real network recognition" in page.inner_text("#drawing-mode option[value='live']") and page.evaluate("() => document.getElementById('drawing-mode').value") == "live", page.inner_text("#drawing-mode option[value='live']"))
            check("EN: buttons translated", page.inner_text("#btn-drawing-extract") == "Upload & Extract" and "Generate (single-agent loop)" in page.inner_text("#btn-generate") and page.inner_text("#btn-wireframe") == "Wireframe", [page.inner_text("#btn-drawing-extract"), page.inner_text("#btn-generate"), page.inner_text("#btn-wireframe")])
            check("EN: voice privacy note translated", "browser-side recognition" in page.inner_text("#voice-privacy-note") and "Chromium" in page.inner_text("#voice-privacy-note") and "not fully offline" in page.inner_text("#voice-privacy-note"), page.inner_text("#voice-privacy-note"))
            check("EN: voice button label translated", "Voice input" in page.inner_text("#btn-voice"), page.inner_text("#btn-voice"))
            check("EN: topbar health pills translated", page.inner_text("#health-engine").startswith("Engine ") and "Key not configured" in page.inner_text("#health-llm"), [page.inner_text("#health-engine"), page.inner_text("#health-llm")])
            check("EN: dynamic viewer title translated", "3D Preview — v1" in page.inner_text("#viewer-title"), page.inner_text("#viewer-title"))
            check("EN: dynamic checks table headers translated", "Title" in page.inner_text("#checks-table thead") and "Result" in page.inner_text("#checks-table thead"), page.inner_text("#checks-table thead"))
            check("EN: C1 intake heading translated", "C1 Multimodal Intake" in page.inner_text("#c1-intake h2"), page.inner_text("#c1-intake h2"))
            check("EN: log panel still lists real entries", page.locator("#log-list .log-line").count() >= 3 and "entries" in page.inner_text("#log-count"), page.inner_text("#log-count"))
            en_wb = layout_check(page, "#tab-workbench")
            check("EN workbench layout no overflow/clipping", en_wb["docOverflow"] <= 1 and not en_wb["clipped"] and not en_wb["outOfView"], en_wb)
            report["key_values"]["en_tabs"] = en_tabs

            shot02 = out_dir / "02-desktop-en-1440.png"
            page.screenshot(path=str(shot02))
            report["screenshots"]["02-desktop-en-1440"] = {"path": str(shot02), "bytes": shot02.stat().st_size, "pixels": png_size(shot02)}

            # switch back to zh: instant restore
            page.click("#btn-lang-zh")
            page.wait_for_function("() => document.querySelector('#tabbar .tab-btn[data-tab=\"workbench\"]').textContent.indexOf('建模工作台') >= 0", timeout=5000)
            page.wait_for_timeout(250)
            check("switch back to zh restores Chinese title + localStorage", "本地 CAD 工作台" in page.title() and page.evaluate("() => localStorage.getItem('ais.ui.lang')") == "zh", page.title())
            check("zh: drawing-mode live label restored", "真联网识图" in page.inner_text("#drawing-mode option[value='live']"))
            check("zh: voice privacy note restored", "浏览器端识别" in page.inner_text("#voice-privacy-note"))

            # ------------------------------------------------------------------ 7) C1 real uploads: PDF / multi-view / sketch
            tmp_files = data_dir / "_c1_uploads"
            tmp_files.mkdir(parents=True, exist_ok=True)
            pdf_path = tmp_files / "drawing_p01.pdf"
            pdf_path.write_bytes(make_pdf())
            mv1 = tmp_files / "view_front.png"
            mv2 = tmp_files / "view_top.png"
            mv1.write_bytes(make_png(120, 96, "lines"))
            mv2.write_bytes(make_png(120, 96, "box"))
            sk_path = tmp_files / "sketch.png"
            sk_path.write_bytes(make_png(160, 120, "grid"))

            # -- PDF
            page.click("#c1-pdf-channel summary")
            page.set_input_files("#c1-pdf-file", str(pdf_path))
            page.click("#c1-pdf-run")
            page.wait_for_function("() => /完成：status=|不可用/.test(document.getElementById('c1-pdf-status').textContent)", timeout=30000)
            pdf_status = page.inner_text("#c1-pdf-status")
            check("POST /api/v2/intake/pdf called", any(u.endswith("/api/v2/intake/pdf") for u in requests))
            check("PDF upload returns real status (rendered) with zero fake geometry", "完成：status=rendered" in pdf_status and "not_executed" in page.inner_text("#c1-pdf-result"), [pdf_status, page.inner_text("#c1-pdf-result")])
            report["key_values"]["c1_pdf_status"] = pdf_status
            report["key_values"]["c1_pdf_result"] = page.inner_text("#c1-pdf-result")

            # -- multi-view (2 views)
            page.click("#c1-mv-channel summary")
            page.set_input_files("#c1-mv-files", [str(mv1), str(mv2)])
            page.click("#c1-mv-run")
            page.wait_for_function("() => /完成：view_count=|校验失败/.test(document.getElementById('c1-mv-status').textContent)", timeout=30000)
            mv_status = page.inner_text("#c1-mv-status")
            mv_result = page.inner_text("#c1-mv-result")
            check("POST /api/v2/intake/multiview called", any(u.endswith("/api/v2/intake/multiview") for u in requests))
            check("multi-view bundle real view_count=2 + reconstruction_status=not_executed", "view_count=2" in mv_status and "reconstruction_status=not_executed" in mv_status, mv_status)
            check("multi-view result honestly shows geometry_generated=false", "geometry_generated=false" in mv_result and "not_executed" in mv_result, mv_result)
            report["key_values"]["c1_mv_status"] = mv_status
            report["key_values"]["c1_mv_result"] = mv_result

            # -- sketch preflight
            page.click("#c1-sketch-channel summary")
            page.set_input_files("#c1-sketch-file", str(sk_path))
            page.click("#c1-sketch-run")
            page.wait_for_function("() => /完成：status=|预检失败/.test(document.getElementById('c1-sketch-status').textContent)", timeout=30000)
            sk_status = page.inner_text("#c1-sketch-status")
            sk_result = page.inner_text("#c1-sketch-result")
            check("POST /api/v2/intake/sketch called", any(u.endswith("/api/v2/intake/sketch") for u in requests))
            check("sketch preflight real status + dimension_recognition.executed=false", "完成：status=" in sk_status and "dimension_recognition.executed=false" in sk_status, sk_status)
            check("sketch result honestly shows no dimension recognition / no geometry", "dimension_recognition.executed=false" in sk_result and "geometry_generated=false" in sk_result, sk_result)
            report["key_values"]["c1_sketch_status"] = sk_status
            report["key_values"]["c1_sketch_result"] = sk_result

            # log records all three real C1 uploads with 200
            page.wait_for_timeout(300)
            log_after_c1 = page.evaluate("() => Array.from(document.querySelectorAll('#log-list .log-line')).map(n => Array.from(n.children).map(c => c.textContent).join(' ')).join('\\n')")
            for tok in ("POST /api/v2/intake/pdf 200", "POST /api/v2/intake/multiview 200", "POST /api/v2/intake/sketch 200"):
                check(f"log shows real {tok}", tok in log_after_c1, log_after_c1[:900])

            # ------------------------------------------------------------------ 8) screenshot 03: voice privacy + C1 intake panel
            # collapse the log, move the right column so the voice privacy note sits at the top, and
            # grow the 1440-wide viewport just enough to show the whole C1 capability panel + upload results
            page.click("#btn-log-toggle-2")
            page.wait_for_timeout(150)
            page.set_viewport_size({"width": 1440, "height": 1250})
            page.wait_for_timeout(300)
            page.evaluate("() => { const r = document.getElementById('col-right'); const c = document.getElementById('chat-input'); const delta = c.getBoundingClientRect().top - r.getBoundingClientRect().top; r.scrollTop = Math.max(0, r.scrollTop + delta - 34); }")
            page.wait_for_timeout(250)
            for _ in range(5):
                probe = page.evaluate(
                    "() => { const v = document.getElementById('voice-privacy-note').getBoundingClientRect(); const h = document.getElementById('c1-honesty').getBoundingClientRect(); return {voiceTop: Math.round(v.top), honestyBottom: Math.round(h.bottom), vh: window.innerHeight}; }"
                )
                if probe["honestyBottom"] <= probe["vh"] and probe["voiceTop"] >= 0:
                    break
                need = max(int(probe["honestyBottom"] - probe["vh"]) + 24, 24)
                page.set_viewport_size({"width": 1440, "height": min(2400, int(probe["vh"]) + need)})
                page.wait_for_timeout(300)
                page.evaluate("() => { const r = document.getElementById('col-right'); const c = document.getElementById('chat-input'); const delta = c.getBoundingClientRect().top - r.getBoundingClientRect().top; r.scrollTop = Math.max(0, r.scrollTop + delta - 34); }")
                page.wait_for_timeout(250)
            c3_box = page.evaluate(
                """() => {
                const v = document.getElementById('voice-privacy-note').getBoundingClientRect();
                const c = document.getElementById('c1-intake').getBoundingClientRect();
                const caps = document.getElementById('c1-capabilities').getBoundingClientRect();
                const h = document.getElementById('c1-honesty').getBoundingClientRect();
                return {voiceTop: Math.round(v.top), voiceBottom: Math.round(v.bottom), c1Top: Math.round(c.top), c1Bottom: Math.round(h.bottom), capsBottom: Math.round(caps.bottom), vh: window.innerHeight};
              }"""
            )
            report["key_values"]["shot03_boxes"] = c3_box
            check("shot03 viewport shows voice privacy note, C1 capability panel and upload results together", c3_box["voiceTop"] >= 0 and c3_box["voiceBottom"] <= c3_box["vh"] and c3_box["c1Top"] >= 0 and c3_box["c1Bottom"] <= c3_box["vh"], c3_box)
            shot03 = out_dir / "03-voice-privacy-and-c1-intake.png"
            page.screenshot(path=str(shot03))
            report["screenshots"]["03-voice-privacy-and-c1-intake"] = {"path": str(shot03), "bytes": shot03.stat().st_size, "pixels": png_size(shot03)}
            page.set_viewport_size({"width": VIEW_W, "height": VIEW_H})
            page.wait_for_timeout(250)

            # ------------------------------------------------------------------ 9) zero-error evidence (desktop)
            external = [u for u in requests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            report["failed_requests"] = failed_requests + bad_responses
            report["external_requests"] = external
            report["request_count"] = len(requests)
            report["api_requests_seen"] = sorted({u.replace(base, "") for u in requests if "/api/" in u})
            check("0 console errors", not console_errors, console_errors)
            check("0 page errors", not page_errors, page_errors)
            check("0 failed requests", not (failed_requests or bad_responses), {"requestfailed": failed_requests, "bad_responses": bad_responses})
            check("0 external network requests", not external, external)
            ctx.close()

            # ------------------------------------------------------------------ 10) mobile 390px: stacked, zero horizontal overflow, all tabs usable
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF)
            mpage = mctx.new_page()
            mconsole: list[str] = []
            mpage_errors: list[str] = []
            mpage.on("console", lambda m: mconsole.append(m.text) if m.type == "error" else None)
            mpage.on("pageerror", lambda e: mpage_errors.append(str(e)))
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=90000)
            mpage.wait_for_function("() => document.querySelectorAll('#quick-template-list .quick-tpl-item').length === 10", timeout=30000)
            mpage.wait_for_timeout(350)
            check("mobile: language switch visible", mpage.locator("#lang-switch").is_visible())
            check("mobile: 4 panes stacked in DOM/visible", all(mpage.locator(s).is_visible() for s in ("#col-left", "#col-center", "#col-right", "#bottom-log-panel")))
            mobile_overflow: dict[str, Any] = {}
            for tab in ALL_TABS:
                mpage.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                mpage.wait_for_timeout(200)
                mobile_overflow[tab] = mpage.evaluate(
                    "(t) => { const p = document.querySelector(`[data-tab-page='${t}']`); return {page: p.scrollWidth - p.clientWidth, doc: document.documentElement.scrollWidth - window.innerWidth, max: Math.max(p.scrollWidth - p.clientWidth, document.documentElement.scrollWidth - window.innerWidth)}; }",
                    tab,
                )
            report["mobile_overflow_px"] = mobile_overflow
            check("mobile 390px: horizontal overflow 0 px on all 11 tabs", all(v["max"] <= 1 for v in mobile_overflow.values()), mobile_overflow)
            mpage.click("#tabbar .tab-btn[data-tab='workbench']")
            mpage.wait_for_timeout(250)
            mpage.screenshot(path=str(out_dir / "04-mobile-390-zh.png"))
            report["screenshots"]["04-mobile-390-zh"] = {
                "path": str(out_dir / "04-mobile-390-zh.png"),
                "bytes": (out_dir / "04-mobile-390-zh.png").stat().st_size,
                "pixels": png_size(out_dir / "04-mobile-390-zh.png"),
            }
            # mobile language toggle works too
            mpage.click("#btn-lang-en")
            mpage.wait_for_function("() => document.querySelector('#tabbar .tab-btn[data-tab=\"workbench\"]').textContent.indexOf('Workbench') >= 0", timeout=5000)
            check("mobile: EN switch works and keeps overflow 0", mpage.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1)
            check("mobile: 0 console errors", not mconsole, mconsole)
            check("mobile: 0 page errors", not mpage_errors, mpage_errors)
            mctx.close()
            browser.close()

        report["ok"] = all(c["ok"] for c in report["checks"])
        print("E2E OK" if report["ok"] else "E2E FAILED")
        print(f"checks: {sum(1 for c in report['checks'] if c['ok'])}/{len(report['checks'])} passed")
        print(
            f"requests: {report.get('request_count')} · console errors: {len(report['console_errors'])} · page errors: {len(report['page_errors'])} · failed requests: {len(report['failed_requests'])} · external: {len(report['external_requests'])}"
        )
        for name, s in report["screenshots"].items():
            print(f"  screenshot {name}: {s['path']} ({s['pixels'][0]}×{s['pixels'][1]} px, {s['bytes']} bytes)")
        return 0 if report["ok"] else 1
    except Exception as exc:  # noqa: BLE001
        pg = report.pop("_page", None)
        if pg is not None:
            try:
                report["failure_snapshot"] = {
                    "status_lines": pg.evaluate("() => Array.from(document.querySelectorAll('.status-line')).map(n => (n.id || '') + ': ' + n.textContent).filter(x => x.length > 10).slice(-14)"),
                }
                pg.screenshot(path=str(out_dir / "failure.png"))
            except Exception:
                pass
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        print("E2E FAILED:", report["error"])
        print(report["traceback"])
        print("console:", report.get("console_errors"))
        print("pageerrors:", report.get("page_errors"))
        print("failed:", report.get("_failed_requests"), report.get("_bad_responses"))
        print("snapshot:", report.get("failure_snapshot"))
        return 1
    finally:
        for k in ("_requests", "_failed_requests", "_bad_responses", "_page"):
            report.pop(k, None)
        try:
            (out_dir / "e2e-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as write_exc:  # pragma: no cover
            print("WARNING: failed to write e2e-report.json:", type(write_exc).__name__, write_exc)


if __name__ == "__main__":
    sys.exit(main())
