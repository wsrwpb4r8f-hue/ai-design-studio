#!/usr/bin/env python3
"""D5 — 界面补齐（首页六入口 + 拖拽文件进工作区）真无头 Chromium E2E 验收 + 高清截图。

流程：
  1. 在临时目录启动真实 FastAPI 应用（``ais.server.create_app``，uvicorn 绑定 127.0.0.1
     随机端口，零真实 Key、零外部网络、零后端改动）。
  2. Playwright 无头 Chromium（deviceScaleFactor=2，1440×900）打开工作台，逐项真交互并断言：
       * 首页六入口面板（Home Quick-Start Hub）：默认展开、🏠 标题 + 6 张带图标/标题/说明的卡片、
         面板位于中栏顶部且不遮挡 D1 3D 查看器（hub bottom <= viewer-toolbar top）；
       * 一键收起 / 再展开：收起后卡片体隐藏、aria-expanded=false、查看器画布真实变高（ResizeObserver 重绘），
         再展开恢复原高度；
       * 6 个入口逐个真点击：
           1. 新建项目 → 切到建模工作台 + 聚焦 #new-project-title + 高亮表单；
           2. 传图识图 → 切到工程图识别入口 + 真实触发 #drawing-file 文件选择器（filechooser）并回显图片尺寸
              （不自动外呼 API）；
           3. 传 CAD 文件 → 真实触发 #viewer-file 文件选择器 + STL 载入 D1 查看器（4 三角面 / bbox 40×30×20）
              + 底栏日志记录文件名/大小/载入状态；
           4. 文本生成 → 聚焦 #design-text + 显示示例提示词并一键填入（安装板 / L 形支架）；
           5. 图片生成 / 概念图 → 切到 C1 多模态区块，诚实展示「本机无图生网格后端，暂未接入自动重建」+
              打开手绘草图预检通道；
           6. 打开项目 → 空列表诚实提示「暂无项目，点此新建」→ 点提示聚焦新建输入框 → 真建项目后再点
              → 高亮已有项目并聚焦；
       * 中英文完整切换（EN）：六入口标题/说明、面板标题、收起/展开按钮、拖拽浮层、概念图诚实说明、
         示例提示词、动态日志（已载入 STL 模型 / 已拒收 DWG）全部切英文且零 CJK 残留；切回中文恢复；
       * 工作区拖拽（dragenter / dragover / dragleave / drop 全链路）：
           - dragenter/dragover 显示半透明引导遮罩（「松开导入模型 / 图片 / 图纸」），dragleave 隐藏；
           - drop STL → 载入 D1 查看器（真实三角面 / bbox 读数）+ 日志记录文件名、大小与状态；
           - drop OBJ → 2 对象 / 2 零件载入；
           - drop PNG（64×48 真实 PNG）→ 分流到工程图识别入口，回显文件名 + 64×48 px 尺寸、不调用任何 API；
           - drop PDF → 打开 C1 PDF 校验通道、回显文件名 / 大小 / 页数预检指引、不调用任何 API；
           - drop DWG → 诚实拒收「暂不支持原生 DWG，请先转为 DXF/STEP」并记入日志；
           - drop EXE / TXT → 诚实拒收「不支持的格式」并记入日志（ok=false 红行）。
    全程断言：0 console error、0 page error、0 失败请求（4xx/5xx 或 requestfailed）、0 外部网络请求。
  3. 高清截图（deviceScaleFactor=2）保存到 ``--out-dir``（默认 <workspace>/downloads/d5-ui-e2e/）：
       01-home-hub-zh-1440.png（中文桌面 1440px 首页六入口面板）
       02-home-hub-en-1440.png（英文桌面 1440px 双语完整切换）
       03-drag-drop-overlay-and-loaded.png（拖拽浮层 + 已载入 STL 的 D1 查看器 + 底栏日志）
       04-mobile-390.png（移动端 390px 六入口卡片自适应零横向溢出）
  4. 390px 移动宽：六入口 2 列自适应、文档 + 中栏 + 面板 + 卡片 0 px 横向溢出、收起/展开可用、
     全部 11 个 tab 0 px 横向溢出、中文 / 英文切换后仍 0 溢出。

用法（必须用工作区 aisvenv 解释器；Playwright 浏览器与 libs 用工作区已有的）：
    aisvenv/bin/python scripts/verify_d5_home_hub_e2e.py --out-dir <downloads>/d5-ui-e2e
"""

from __future__ import annotations

import argparse
import base64
import json
import os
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
    cur = os.environ.get("LD_LIBRARY_PATH", "")
    if str(_PW_LIBS) not in cur.split(":"):
        os.environ["LD_LIBRARY_PATH"] = str(_PW_LIBS) + ((":" + cur) if cur else "")

DEFAULT_OUT = _WS / "downloads" / "d5-ui-e2e"
VIEW_W, VIEW_H = 1440, 900
DSF = 2

ALL_TABS = (
    "workbench", "advisor", "compare", "interference", "drawing-svg", "bom",
    "bridge", "templates", "estimate", "tolerance", "render",
)
ZH_CARD_TITLES = ("新建项目", "传图识图", "传 CAD 文件", "文本生成", "图片生成 / 概念图", "打开项目")
EN_CARD_TITLES = ("New Project", "Upload & Recognize Image", "Load CAD File", "Text Generation", "Image Generation / Concept Art", "Open Project")
ZH_PLATE_PROMPT = "100×60×8 安装板，四角 4×Ø6 通孔（孔心距边 10），四角 R5 圆角"
ZH_BRACKET_PROMPT = "L 形支架 80×50×60，壁厚 6，底板 2×Ø8 安装孔，竖板 1×Ø12 轴孔"
STL_TEXT = (
    "solid tetra\n"
    "facet normal 0 0 0\nouter loop\nvertex 0 0 0\nvertex 0 30 0\nvertex 40 0 0\nendloop\nendfacet\n"
    "facet normal 0 0 0\nouter loop\nvertex 0 0 0\nvertex 40 0 0\nvertex 0 0 20\nendloop\nendfacet\n"
    "facet normal 0 0 0\nouter loop\nvertex 0 0 0\nvertex 0 0 20\nvertex 0 30 0\nendloop\nendfacet\n"
    "facet normal 0 0 0\nouter loop\nvertex 40 0 0\nvertex 0 30 0\nvertex 0 0 20\nendloop\nendfacet\n"
    "endsolid tetra\n"
)
OBJ_TEXT = (
    "o plate_a\nv 0 0 0\nv 40 0 0\nv 40 30 0\nv 0 30 0\nv 0 0 6\nv 40 0 6\nv 40 30 6\nv 0 30 6\n"
    "f 1 4 3 2\nf 5 6 7 8\nf 1 2 6 5\nf 2 3 7 6\nf 3 4 8 7\nf 4 1 5 8\n"
    "o block_b\nv 50 0 0\nv 60 0 0\nv 60 10 0\nv 50 10 0\nv 50 0 5\nv 60 0 5\nv 60 10 5\nv 50 10 5\n"
    "f 9 12 11 10\nf 13 14 15 16\nf 9 10 14 13\nf 10 11 15 14\nf 11 12 16 15\nf 12 9 13 16\n"
)


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(data_dir: Path, port: int):
    import uvicorn

    from ais.config import load_settings
    from ais.server import create_app

    settings = load_settings(root=data_dir, env={})
    app = create_app(settings=settings, enable_live_vlm=False)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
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


def shot(page, path: Path) -> dict[str, Any]:
    page.screenshot(path=str(path))
    return {"path": str(path), "bytes": path.stat().st_size, "pixels": png_size(path)}


def make_png(width: int, height: int) -> bytes:
    raw = b"".join(b"\x00" + bytes([120, 160, 220]) * width for _ in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def make_pdf() -> bytes:
    return b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n2 0 obj\n<< /Type /Pages /Count 0 >>\nendobj\n%%EOF\n"


def dispatch_drag(page, evt: str, name: str, data: bytes, mime: str) -> bool:
    b64 = base64.b64encode(data).decode("ascii")
    return page.evaluate(
        """([evt, name, b64, mime]) => {
        const bin = atob(b64);
        const arr = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
        const file = new File([arr], name, { type: mime });
        const dt = new DataTransfer();
        dt.items.add(file);
        window.__D5_DT = dt;
        const target = document.getElementById('viewport') || document.body;
        const ev = new DragEvent(evt, { bubbles: true, cancelable: true, dataTransfer: dt });
        target.dispatchEvent(ev);
        return ev.defaultPrevented;
      }""",
        [evt, name, b64, mime],
    )


def log_lines(page) -> list[str]:
    return page.evaluate(
        "() => Array.from(document.querySelectorAll('#log-list .log-line')).map(n => Array.from(n.children).map(c => c.textContent).join(' '))"
    )


def log_line_classes(page) -> list[str]:
    return page.evaluate("() => Array.from(document.querySelectorAll('#log-list .log-line')).map(n => n.className)")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(tempfile.mkdtemp(prefix="ais-d5-e2e-"))
    files_dir = data_dir / "d5_files"
    files_dir.mkdir(parents=True, exist_ok=True)

    stl_bytes = STL_TEXT.encode("utf-8")
    obj_bytes = OBJ_TEXT.encode("utf-8")
    png_bytes = make_png(64, 48)
    pdf_bytes = make_pdf()
    (files_dir / "pick_tetra.stl").write_bytes(stl_bytes)
    (files_dir / "pick_blueprint_64x48.png").write_bytes(png_bytes)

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
        port = _free_port()
        server = start_server(data_dir, port)
        base = f"http://127.0.0.1:{port}"
        report["base_url"] = base

        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx = browser.new_context(viewport={"width": VIEW_W, "height": VIEW_H}, device_scale_factor=DSF)
            page = ctx.new_page()
            console_errors: list[str] = report["console_errors"]
            page_errors: list[str] = report["page_errors"]
            requests: list[str] = []
            failed_requests: list[str] = []
            bad_responses: list[str] = []
            report["_requests"] = requests
            report["_failed_requests"] = failed_requests
            report["_bad_responses"] = bad_responses
            report["_page"] = page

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

            page.goto(base + "/", wait_until="load")
            page.wait_for_function(
                "() => window.__AIS_VIEWER_READY__ === true && window.__AIS_PANELS_READY__ === true"
                " && document.querySelectorAll('#viewer-groups .vpart-row').length === 11"
                " && document.querySelectorAll('#home-hub .home-card').length === 6",
                timeout=90000,
            )
            page.wait_for_timeout(600)

            # ================================================================== 1) home hub default (ZH, 1440)
            hub_layout = page.evaluate(
                """() => {
                const hub = document.getElementById('home-hub');
                const r = hub.getBoundingClientRect();
                const tb = document.querySelector('.viewer-toolbar').getBoundingClientRect();
                const cv = document.getElementById('viewport');
                const cards = Array.from(document.querySelectorAll('#home-hub .home-card'));
                return {
                  hubTop: r.top, hubBottom: r.bottom, hubLeft: r.left, hubRight: r.right, hubH: r.height,
                  tbTop: tb.top, canvasW: cv.clientWidth, canvasH: cv.clientHeight,
                  cardCount: cards.length,
                  cardsWithIco: cards.filter(c => (c.querySelector('.home-card-ico') || {}).textContent).length,
                  cardsWithTitle: cards.filter(c => (c.querySelector('.home-card-title') || {}).textContent.trim().length > 0).length,
                  cardsWithDesc: cards.filter(c => (c.querySelector('.home-card-desc') || {}).textContent.trim().length > 0).length,
                  docOverflow: document.documentElement.scrollWidth - window.innerWidth,
                  hubOverflow: hub.scrollWidth - hub.clientWidth,
                  gridCols: getComputedStyle(document.getElementById('home-hub-grid')).gridTemplateColumns.split(' ').filter(Boolean).length,
                  collapsed: hub.classList.contains('collapsed')
                };
              }"""
            )
            check("hub visible & expanded by default with 6 cards", page.locator("#home-hub").is_visible() and page.locator("#home-hub-body").is_visible() and hub_layout["cardCount"] == 6 and not hub_layout["collapsed"], hub_layout)
            check("6 cards each have icon + title + one-line description", hub_layout["cardsWithIco"] == 6 and hub_layout["cardsWithTitle"] == 6 and hub_layout["cardsWithDesc"] == 6, hub_layout)
            card_titles_zh = page.evaluate("() => Array.from(document.querySelectorAll('#home-hub .home-card-title')).map(n => n.textContent.trim())")
            check("6 card titles (zh) match the brief", tuple(card_titles_zh) == ZH_CARD_TITLES, card_titles_zh)
            hub_head = page.inner_text("#home-hub .home-hub-head")
            check("hub title shows 首页 · 快速开始", "首页 · 快速开始" in hub_head and "🏠" in page.inner_text("#home-hub .home-hub-title"), hub_head)
            check("hub subtitle mentions drag & drop STL/OBJ/GLB/图片/PDF", "STL / OBJ / GLB" in hub_head and "拖到页面任意位置" in hub_head, hub_head)
            check("hub sits inside center column at 1440 without overflow", hub_layout["hubLeft"] >= 260 and hub_layout["hubRight"] <= VIEW_W - 389 and hub_layout["docOverflow"] <= 1 and hub_layout["hubOverflow"] <= 1, hub_layout)
            check("hub does not overlap the D1 viewer toolbar (hub bottom <= toolbar top)", hub_layout["hubBottom"] <= hub_layout["tbTop"] + 1, hub_layout)
            check("desktop hub grid is 3 columns of cards", hub_layout["gridCols"] == 3, hub_layout["gridCols"])
            check("D1 demo assembly still loaded with hub visible", page.locator("#viewer-groups .vpart-row").count() == 11 and "内置装配演示" in page.inner_text("#viewer-title"))
            check("toggle button shows 收起 and aria-expanded=true", page.inner_text("#btn-home-hub-toggle").strip() == "收起" and page.get_attribute("#btn-home-hub-toggle", "aria-expanded") == "true", page.inner_text("#btn-home-hub-toggle"))
            report["key_values"]["hub_layout_zh"] = hub_layout
            report["screenshots"]["01-home-hub-zh-1440"] = shot(page, out_dir / "01-home-hub-zh-1440.png")

            # ================================================================== 2) collapse / expand
            canvas_h_expanded = hub_layout["canvasH"]
            page.click("#btn-home-hub-toggle")
            page.wait_for_timeout(350)
            collapsed = page.evaluate(
                """() => {
                const hub = document.getElementById('home-hub');
                const body = document.getElementById('home-hub-body');
                return {
                  collapsed: hub.classList.contains('collapsed'),
                  bodyVisible: !(body.offsetWidth === 0 && body.offsetHeight === 0) && body.clientHeight > 0,
                  aria: document.getElementById('btn-home-hub-toggle').getAttribute('aria-expanded'),
                  toggleText: document.getElementById('btn-home-hub-toggle').innerText.trim(),
                  hubH: hub.getBoundingClientRect().height,
                  canvasH: document.getElementById('viewport').clientHeight,
                  parts: document.querySelectorAll('#viewer-groups .vpart-row').length
                };
              }"""
            )
            check("collapse: hub body hidden, aria-expanded=false, label 展开", collapsed["collapsed"] and not collapsed["bodyVisible"] and collapsed["aria"] == "false" and collapsed["toggleText"] == "展开", collapsed)
            check("collapse: hub shrinks to a slim bar (< 60px)", collapsed["hubH"] < 60, collapsed["hubH"])
            check("collapse frees viewer space (canvas grows >= 40px) and keeps 11 parts", collapsed["canvasH"] >= canvas_h_expanded + 40 and collapsed["parts"] == 11, {"expanded": canvas_h_expanded, "collapsed": collapsed["canvasH"]})
            page.click("#btn-home-hub-toggle")
            page.wait_for_timeout(350)
            expanded_again = page.evaluate(
                """() => ({
                  collapsed: document.getElementById('home-hub').classList.contains('collapsed'),
                  aria: document.getElementById('btn-home-hub-toggle').getAttribute('aria-expanded'),
                  toggleText: document.getElementById('btn-home-hub-toggle').innerText.trim(),
                  canvasH: document.getElementById('viewport').clientHeight,
                  bodyH: document.getElementById('home-hub-body').clientHeight
                })"""
            )
            check("expand: hub body restored, aria-expanded=true, label 收起, canvas back", (not expanded_again["collapsed"]) and expanded_again["aria"] == "true" and expanded_again["toggleText"] == "收起" and abs(expanded_again["canvasH"] - canvas_h_expanded) <= 2 and expanded_again["bodyH"] > 60, expanded_again)
            report["key_values"]["collapse_expand"] = {"expanded_canvas_h": canvas_h_expanded, "collapsed": collapsed, "expanded_again": expanded_again}

            def expand_hub() -> None:
                if page.evaluate("() => document.getElementById('home-hub').classList.contains('collapsed')"):
                    page.click("#btn-home-hub-toggle")
                    page.wait_for_timeout(250)

            # ================================================================== 3) entry 1: 新建项目
            page.click("#home-card-new-project")
            page.wait_for_timeout(250)
            e1 = page.evaluate(
                """() => ({
                  active: document.activeElement ? document.activeElement.id : '',
                  tab: document.querySelector('#tabbar .tab-btn.active').getAttribute('data-tab'),
                  hubCollapsed: document.getElementById('home-hub').classList.contains('collapsed'),
                  formHl: document.getElementById('new-project-form').classList.contains('home-highlight')
                })"""
            )
            check("entry 1 新建项目 → focuses #new-project-title on workbench tab", e1["active"] == "new-project-title" and e1["tab"] == "workbench" and e1["formHl"], e1)
            check("entry 1 auto-collapses hub after launch (does not block viewer)", e1["hubCollapsed"])
            report["key_values"]["entry_1_new_project"] = e1
            expand_hub()

            # ================================================================== 4) entry 2: 传图识图
            reqs_before = len(requests)
            with page.expect_file_chooser(timeout=15000) as fc_info:
                page.click("#home-card-image")
            chooser = fc_info.value
            chooser.set_files(str(files_dir / "pick_blueprint_64x48.png"))
            page.wait_for_function("() => !document.getElementById('drawing-picked-hint').classList.contains('hidden')", timeout=10000)
            page.wait_for_timeout(300)
            e2 = page.evaluate(
                """() => ({
                  hint: document.getElementById('drawing-picked-hint').textContent,
                  hintVisible: document.getElementById('drawing-picked-hint').clientHeight > 0,
                  fileName: document.getElementById('drawing-file').files.length ? document.getElementById('drawing-file').files[0].name : '',
                  intakeHl: document.getElementById('drawing-intake').classList.contains('home-highlight'),
                  hubCollapsed: document.getElementById('home-hub').classList.contains('collapsed'),
                  tab: document.querySelector('#tabbar .tab-btn.active').getAttribute('data-tab')
                })"""
            )
            check("entry 2 传图识图 → real file chooser picks image and switches to workbench", e2["tab"] == "workbench" and e2["hubCollapsed"] and e2["fileName"] == "pick_blueprint_64x48.png", e2)
            check("entry 2 echoes preview filename + real pixel size 64×48 px", e2["hintVisible"] and "pick_blueprint_64x48.png" in e2["hint"] and "64×48 px" in e2["hint"], e2["hint"])
            check("entry 2 does NOT auto-call any API and marks intake highlighted", len(requests) == reqs_before and e2["intakeHl"], {"new_requests": requests[reqs_before:], "intakeHl": e2["intakeHl"]})
            report["key_values"]["entry_2_image_intake"] = e2
            expand_hub()

            # ================================================================== 5) entry 3: 传 CAD 文件
            reqs_before = len(requests)
            with page.expect_file_chooser(timeout=15000) as fc_info:
                page.click("#home-card-cad")
            fc_info.value.set_files(str(files_dir / "pick_tetra.stl"))
            page.wait_for_function(
                "() => document.getElementById('viewer-title').textContent.indexOf('pick_tetra.stl') >= 0"
                " && document.querySelectorAll('#viewer-groups .vpart-row').length === 1",
                timeout=20000,
            )
            page.wait_for_timeout(400)
            e3_stats = page.inner_text("#viewport-stats")
            e3_log = log_lines(page)
            e3_resp = page.evaluate("() => document.getElementById('bottom-log-panel').classList.contains('expanded')")
            check("entry 3 传 CAD 文件 → real file chooser loads STL into D1 viewer", "pick_tetra.stl" in page.inner_text("#viewer-title") and "三角面 4" in e3_stats and "bbox 40 × 30 × 20 mm" in e3_stats, {"title": page.inner_text("#viewer-title"), "stats": e3_stats})
            pick_log = next((ln for ln in e3_log if "pick_tetra.stl" in ln and "已载入 STL 模型" in ln), "")
            check("entry 3 logs filename + size + loaded status in live log (auto-expanded)", bool(pick_log) and (f"{len(stl_bytes)} B" in pick_log) and "FILE" in pick_log and "三角面 4" in pick_log and e3_resp, pick_log)
            check("entry 3 made zero extra API requests (local parse only)", len(requests) == reqs_before, requests[reqs_before:])
            report["key_values"]["entry_3_cad_file"] = {"stats": e3_stats, "log_line": pick_log}
            # restore built-in demo for the remaining checks
            page.click("#btn-load-demo")
            page.wait_for_function("() => document.querySelectorAll('#viewer-groups .vpart-row').length === 11", timeout=10000)
            page.wait_for_timeout(350)
            expand_hub()

            # ================================================================== 6) entry 4: 文本生成
            page.click("#home-card-text")
            page.wait_for_timeout(250)
            e4 = page.evaluate(
                """() => ({
                  active: document.activeElement ? document.activeElement.id : '',
                  exVisible: document.getElementById('chat-example-prompts').clientHeight > 0,
                  chips: document.querySelectorAll('#chat-example-prompts .home-example-chip').length,
                  hubCollapsed: document.getElementById('home-hub').classList.contains('collapsed')
                })"""
            )
            check("entry 4 文本生成 → focuses #design-text and reveals example prompts", e4["active"] == "design-text" and e4["exVisible"] and e4["chips"] == 2 and e4["hubCollapsed"], e4)
            page.click("#chat-example-plate")
            page.wait_for_timeout(200)
            val_plate = page.input_value("#design-text")
            check("example prompt chip fills the natural-language input in one click", val_plate == ZH_PLATE_PROMPT and page.evaluate("() => document.activeElement && document.activeElement.id") == "design-text", val_plate)
            page.click("#chat-example-bracket")
            page.wait_for_timeout(200)
            val_bracket = page.input_value("#design-text")
            check("second example prompt chip replaces with L-bracket prompt", val_bracket == ZH_BRACKET_PROMPT, val_bracket)
            page.fill("#design-text", "")
            report["key_values"]["entry_4_text_generate"] = {"plate": val_plate, "bracket": val_bracket}
            expand_hub()

            # ================================================================== 7) entry 5: 图片生成 / 概念图
            page.click("#home-card-concept")
            page.wait_for_timeout(250)
            e5 = page.evaluate(
                """() => ({
                  panelVisible: document.getElementById('home-concept-panel').clientHeight > 0,
                  panelText: document.getElementById('home-concept-panel').textContent,
                  sketchOpen: document.getElementById('c1-sketch-channel').open,
                  c1Hl: document.getElementById('c1-intake').classList.contains('home-highlight'),
                  hubCollapsed: document.getElementById('home-hub').classList.contains('collapsed'),
                  tab: document.querySelector('#tabbar .tab-btn.active').getAttribute('data-tab')
                })"""
            )
            check("entry 5 图片生成 / 概念图 → shows honest concept panel on workbench", e5["panelVisible"] and e5["tab"] == "workbench" and e5["hubCollapsed"], e5)
            check("concept panel honestly states 概念图/网格路线详见调研文档，暂未接入自动重建", "概念图/网格路线详见调研文档" in e5["panelText"] and "暂未接入自动重建" in e5["panelText"] and "docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md" in e5["panelText"], e5["panelText"])
            check("entry 5 opens C1 sketch preflight channel and highlights intake", e5["sketchOpen"] and e5["c1Hl"], e5)
            report["key_values"]["entry_5_concept_image"] = {"sketchOpen": e5["sketchOpen"], "c1Hl": e5["c1Hl"]}
            expand_hub()

            # ================================================================== 8) entry 6: 打开项目 (empty → create → existing)
            page.click("#home-card-projects")
            page.wait_for_timeout(250)
            e6a = page.evaluate(
                """() => ({
                  hintVisible: document.getElementById('project-empty-hint').clientHeight > 0,
                  hintText: document.getElementById('project-empty-hint').textContent,
                  listHl: document.getElementById('project-list').classList.contains('home-highlight'),
                  hubCollapsed: document.getElementById('home-hub').classList.contains('collapsed')
                })"""
            )
            check("entry 6 打开项目 → empty list honestly shows 暂无项目，点此新建 + highlights list", e6a["hintVisible"] and "暂无项目，点此新建" in e6a["hintText"] and e6a["listHl"] and e6a["hubCollapsed"], e6a)
            page.click("#btn-project-empty-new")
            page.wait_for_timeout(200)
            check("empty-project hint click focuses #new-project-title", page.evaluate("() => document.activeElement && document.activeElement.id") == "new-project-title")
            page.fill("#new-project-title", "D5 首页入口测试项目")
            page.press("#new-project-title", "Enter")
            page.wait_for_function("() => document.querySelectorAll('#project-list .project-item').length === 1", timeout=15000)
            page.wait_for_timeout(500)
            check("real project created via form (POST /api/projects → 1 item)", page.locator("#project-list .project-item").count() == 1 and any(u.endswith("/api/projects") for u in requests), page.inner_text("#project-list")[:200])
            expand_hub()
            page.click("#home-card-projects")
            page.wait_for_timeout(300)
            e6b = page.evaluate(
                """() => {
                  const item = document.querySelector('#project-list .project-item');
                  return {
                    hintVisible: document.getElementById('project-empty-hint').clientHeight > 0,
                    listHl: document.getElementById('project-list').classList.contains('home-highlight'),
                    itemHl: !!(item && item.classList.contains('home-highlight')),
                    itemFocused: !!(item && document.activeElement === item),
                    itemCount: document.querySelectorAll('#project-list .project-item').length
                  };
                }"""
            )
            check("entry 6 again → empty hint hidden, existing project highlighted & focused", (not e6b["hintVisible"]) and e6b["listHl"] and e6b["itemHl"] and e6b["itemFocused"] and e6b["itemCount"] == 1, e6b)
            report["key_values"]["entry_6_open_project"] = {"empty": e6a, "existing": e6b}
            expand_hub()
            page.wait_for_timeout(200)

            # ================================================================== 9) EN bilingual switch
            reqs_before = len(requests)
            page.click("#btn-lang-en")
            page.wait_for_function("() => document.getElementById('home-hub').textContent.indexOf('Home · Quick Start') >= 0", timeout=5000)
            page.wait_for_timeout(450)
            en_state = page.evaluate(
                """() => {
                  const hub = document.getElementById('home-hub');
                  const overlay = document.getElementById('drop-overlay');
                  const cjk = /[\\u4e00-\\u9fff]/;
                  const titles = Array.from(document.querySelectorAll('#home-hub .home-card-title')).map(n => n.textContent.trim());
                  const descs = Array.from(document.querySelectorAll('#home-hub .home-card-desc')).map(n => n.textContent.trim());
                  return {
                    lang: document.documentElement.lang,
                    stored: localStorage.getItem('ais.ui.lang'),
                    hubTitle: hub.querySelector('.home-hub-title').textContent.trim(),
                    hubSub: hub.querySelector('.home-hub-sub').textContent.trim(),
                    toggle: document.getElementById('btn-home-hub-toggle').innerText.trim(),
                    titles, descs,
                    hubHasCjk: cjk.test(hub.innerText),
                    overlayHasCjk: cjk.test(overlay.innerText),
                    conceptHasCjk: cjk.test(document.getElementById('home-concept-panel').innerText),
                    conceptText: document.getElementById('home-concept-panel').textContent,
                    chips: Array.from(document.querySelectorAll('#chat-example-prompts .home-example-chip')).map(n => n.textContent.trim()),
                    tipHasCjk: cjk.test(document.getElementById('drawing-picked-hint').textContent)
                  };
                }"""
            )
            check("EN: html lang=en + localStorage ais.ui.lang=en + zero extra requests", en_state["lang"] == "en" and en_state["stored"] == "en" and len(requests) == reqs_before, {"lang": en_state["lang"], "stored": en_state["stored"], "new_requests": requests[reqs_before:]})
            check("EN: hub title / subtitle / toggle fully translated", "Home · Quick Start" in en_state["hubTitle"] and "real entries" in en_state["hubSub"] and en_state["toggle"] == "Collapse", {k: en_state[k] for k in ("hubTitle", "hubSub", "toggle")})
            check("EN: 6 card titles fully translated", tuple(en_state["titles"]) == EN_CARD_TITLES, en_state["titles"])
            check("EN: 6 card descriptions translated and hub has zero CJK", len(en_state["descs"]) == 6 and all(en_state["descs"]) and not en_state["hubHasCjk"], en_state["descs"])
            check("EN: drag-drop overlay translated with zero CJK", not en_state["overlayHasCjk"] and "Drop to import models / images / drawings" in page.inner_text("#drop-overlay"), page.inner_text("#drop-overlay"))
            check("EN: concept panel honest text translated with zero CJK", not en_state["conceptHasCjk"] and "not connected yet" in en_state["conceptText"] and "docs/C4_IMG2MESH_AND_MESH2CAD_REPORT.md" in en_state["conceptText"], en_state["conceptText"][:200])
            check("EN: example prompt chips translated", len(en_state["chips"]) == 2 and all("mounting plate" in c or "L-bracket" in c for c in en_state["chips"]), en_state["chips"])
            check("EN: image pick hint re-rendered in English", not en_state["tipHasCjk"] and "Image received: pick_blueprint_64x48.png" in page.inner_text("#drawing-picked-hint"), page.inner_text("#drawing-picked-hint"))
            en_log = "\n".join(log_lines(page))
            check("EN: dynamic file log translated (Loaded STL model)", "Loaded STL model: 4 triangles" in en_log, [ln for ln in log_lines(page) if "pick_tetra" in ln])
            report["key_values"]["en_state"] = {k: en_state[k] for k in ("hubTitle", "hubSub", "toggle", "titles", "descs", "chips")}
            report["screenshots"]["02-home-hub-en-1440"] = shot(page, out_dir / "02-home-hub-en-1440.png")

            # EN example chip fills English prompt
            page.click("#home-card-text")
            page.wait_for_timeout(250)
            check("EN: example prompt chip visible with English label", "mounting plate" in page.inner_text("#chat-example-plate"), page.inner_text("#chat-example-plate"))
            page.click("#chat-example-plate")
            page.wait_for_timeout(200)
            en_val = page.input_value("#design-text")
            check("EN: example chip fills English natural-language prompt", en_val.startswith("100×60×8 mounting plate"), en_val)
            page.fill("#design-text", "")
            expand_hub()

            # EN drag overlay + EN DWG rejection (dynamic bilingual log)
            dispatch_drag(page, "dragenter", "en.dwg", b"DWG-EN", "application/acad")
            page.wait_for_timeout(200)
            check("EN: dragenter shows overlay with English guidance", page.locator("#drop-overlay").is_visible() and "Drop to import models / images / drawings" in page.inner_text("#drop-overlay"), page.inner_text("#drop-overlay"))
            dispatch_drag(page, "dragleave", "en.dwg", b"DWG-EN", "application/acad")
            page.wait_for_timeout(200)
            check("EN: dragleave hides overlay", not page.locator("#drop-overlay").is_visible())
            dispatch_drag(page, "drop", "en_part.dwg", b"DWG-EN", "application/acad")
            page.wait_for_timeout(400)
            en_dwg_line = next((ln for ln in log_lines(page) if "en_part.dwg" in ln), "")
            check("EN: DWG rejection logged in English (honest, red line)", "Rejected: native DWG is not supported yet" in en_dwg_line and "DXF/STEP" in en_dwg_line, en_dwg_line)
            page.click("#btn-lang-zh")
            page.wait_for_function("() => document.getElementById('home-hub').textContent.indexOf('首页 · 快速开始') >= 0", timeout=5000)
            page.wait_for_timeout(450)
            zh_dwg_line = next((ln for ln in log_lines(page) if "en_part.dwg" in ln), "")
            check("ZH: same DWG log line re-rendered in Chinese after switching back", "已拒收：暂不支持原生 DWG，请先转为 DXF/STEP" in zh_dwg_line, zh_dwg_line)
            check("ZH: hub restored to Chinese after round-trip", "首页 · 快速开始" in page.inner_text("#home-hub") and page.inner_text("#btn-home-hub-toggle").strip() == "收起")

            # ================================================================== 10) ZH drag & drop routing
            # collapse hub so the viewer + log take the full workspace for screenshot 03
            if not page.evaluate("() => document.getElementById('home-hub').classList.contains('collapsed')"):
                page.click("#btn-home-hub-toggle")
                page.wait_for_timeout(300)
            check("viewer shows 11-part demo before drops", page.locator("#viewer-groups .vpart-row").count() == 11, page.locator("#viewer-groups .vpart-row").count())

            # 10a) dragenter / dragover show translucent guidance overlay
            pd = dispatch_drag(page, "dragenter", "drop_tetra.stl", stl_bytes, "model/stl")
            page.wait_for_timeout(200)
            ov_state = page.evaluate(
                """() => ({
                  visible: document.getElementById('drop-overlay').clientHeight > 0,
                  text: document.getElementById('drop-overlay').textContent,
                  ariaHidden: document.getElementById('drop-overlay').getAttribute('aria-hidden'),
                  position: getComputedStyle(document.getElementById('drop-overlay')).position,
                  zIndex: getComputedStyle(document.getElementById('drop-overlay')).zIndex
                })"""
            )
            check("dragenter shows fixed full-screen guidance overlay (defaultPrevented)", pd and ov_state["visible"] and ov_state["position"] == "fixed" and ov_state["ariaHidden"] == "false", ov_state)
            check("overlay guidance text: 松开导入模型 / 图片 / 图纸 (+ accepted formats)", "松开导入模型 / 图片 / 图纸" in ov_state["text"] and "STL / OBJ / GLB" in ov_state["text"] and ".dwg / .exe / .txt" in ov_state["text"], ov_state["text"])
            pd_over = dispatch_drag(page, "dragover", "drop_tetra.stl", stl_bytes, "model/stl")
            page.wait_for_timeout(120)
            check("dragover keeps overlay visible and is defaultPrevented", pd_over and page.locator("#drop-overlay").is_visible())
            dispatch_drag(page, "dragleave", "drop_tetra.stl", stl_bytes, "model/stl")
            page.wait_for_timeout(200)
            check("dragleave hides the overlay again (no drop)", not page.locator("#drop-overlay").is_visible() and page.locator("#viewer-groups .vpart-row").count() == 11)

            # 10b) drop STL → D1 viewer + log
            reqs_before = len(requests)
            dispatch_drag(page, "dragenter", "drop_tetra.stl", stl_bytes, "model/stl")
            page.wait_for_timeout(120)
            pd_drop = dispatch_drag(page, "drop", "drop_tetra.stl", stl_bytes, "model/stl")
            page.wait_for_function(
                "() => document.getElementById('viewer-title').textContent.indexOf('drop_tetra.stl') >= 0"
                " && document.querySelectorAll('#viewer-groups .vpart-row').length === 1",
                timeout=20000,
            )
            page.wait_for_timeout(450)
            drop_stl = {
                "title": page.inner_text("#viewer-title"),
                "stats": page.inner_text("#viewport-stats"),
                "overlayVisible": page.locator("#drop-overlay").is_visible(),
                "logExpanded": page.evaluate("() => document.getElementById('bottom-log-panel').classList.contains('expanded')"),
            }
            stl_log_lines = log_lines(page)
            stl_log = next((ln for ln in reversed(stl_log_lines) if "drop_tetra.stl" in ln and "已载入 STL 模型" in ln), "")
            check("drop STL: defaultPrevented, overlay hidden, title + 4 tris / bbox 40×30×20 loaded into D1 viewer", pd_drop and (not drop_stl["overlayVisible"]) and "drop_tetra.stl" in drop_stl["title"] and "三角面 4" in drop_stl["stats"] and "bbox 40 × 30 × 20 mm" in drop_stl["stats"], drop_stl)
            check("drop STL: log panel auto-expanded and records name + size + loaded status", drop_stl["logExpanded"] and bool(stl_log) and "DROP" in stl_log and (f"{len(stl_bytes)} B" in stl_log) and "三角面 4" in stl_log and "零件 1" in stl_log, stl_log)
            stl_line_classes = log_line_classes(page)
            check("drop STL: log line marked ok (not error)", stl_line_classes[-1].find(" ok") >= 0 or any(" ok" in c for c in stl_line_classes), stl_line_classes[-3:])
            check("drop STL: zero API requests (pure local parse)", len(requests) == reqs_before, requests[reqs_before:])
            report["key_values"]["drop_stl"] = {"drop": drop_stl, "log_line": stl_log}

            # screenshot 03: overlay visible on top of the loaded STL viewer + expanded log, then cancel drag
            dispatch_drag(page, "dragenter", "drop_blueprint.png", png_bytes, "image/png")
            page.wait_for_timeout(300)
            shot03_state = page.evaluate(
                """() => ({
                  overlayVisible: document.getElementById('drop-overlay').clientHeight > 0,
                  viewerTitle: document.getElementById('viewer-title').textContent,
                  logVisible: document.getElementById('log-body').clientHeight > 0,
                  logHasStl: document.getElementById('log-list').textContent.indexOf('drop_tetra.stl') >= 0
                })"""
            )
            check("screenshot 03 state: drag overlay + loaded STL viewer + expanded log together", shot03_state["overlayVisible"] and "drop_tetra.stl" in shot03_state["viewerTitle"] and shot03_state["logVisible"] and shot03_state["logHasStl"], shot03_state)
            report["screenshots"]["03-drag-drop-overlay-and-loaded"] = shot(page, out_dir / "03-drag-drop-overlay-and-loaded.png")
            dispatch_drag(page, "dragleave", "drop_blueprint.png", png_bytes, "image/png")
            page.wait_for_timeout(200)
            check("drag leave after screenshot hides overlay again", not page.locator("#drop-overlay").is_visible())

            # 10c) drop OBJ → 2 objects / 2 parts
            dispatch_drag(page, "drop", "drop_two.obj", obj_bytes, "model/obj")
            page.wait_for_function(
                "() => document.getElementById('viewer-title').textContent.indexOf('OBJ') >= 0"
                " && document.querySelectorAll('#viewer-groups .vpart-row').length === 2",
                timeout=20000,
            )
            page.wait_for_timeout(400)
            obj_stats = page.inner_text("#viewport-stats")
            obj_log = next((ln for ln in reversed(log_lines(page)) if "drop_two.obj" in ln), "")
            check("drop OBJ: 2 objects → 2 parts / 24 tris / bbox 60×30×6 mm + graded log", "三角面 24" in obj_stats and "bbox 60 × 30 × 6 mm" in obj_stats and "零件 2" in obj_stats and "已载入 OBJ 模型" in obj_log and (f"{len(obj_bytes)} B" in obj_log), {"stats": obj_stats, "log": obj_log})
            report["key_values"]["drop_obj"] = {"stats": obj_stats, "log": obj_log}

            # 10d) drop PNG → drawing intake routing (no API)
            reqs_before = len(requests)
            dispatch_drag(page, "drop", "drop_blueprint.png", png_bytes, "image/png")
            page.wait_for_function("() => document.getElementById('drawing-picked-hint').textContent.indexOf('drop_blueprint.png') >= 0", timeout=10000)
            page.wait_for_timeout(300)
            png_res = page.evaluate(
                """() => ({
                  hint: document.getElementById('drawing-picked-hint').textContent,
                  hintVisible: document.getElementById('drawing-picked-hint').clientHeight > 0,
                  inputFile: document.getElementById('drawing-file').files.length ? document.getElementById('drawing-file').files[0].name : '',
                  intakeHl: document.getElementById('drawing-intake').classList.contains('home-highlight'),
                  title: document.getElementById('viewer-title').textContent
                })"""
            )
            png_log = next((ln for ln in reversed(log_lines(page)) if "drop_blueprint.png" in ln), "")
            check("drop PNG: routed to drawing intake, echoes filename + 64×48 px, not uploaded", png_res["hintVisible"] and "drop_blueprint.png" in png_res["hint"] and "64×48 px" in png_res["hint"] and "未自动上传" in png_res["hint"] and png_res["inputFile"] == "drop_blueprint.png" and png_res["intakeHl"], png_res)
            check("drop PNG: log records routing + size, zero API calls, viewer untouched", "已分流至工程图识别" in png_log and "64×48 px" in png_log and "未调用 API" in png_log and "DROP" in png_log and len(requests) == reqs_before and "OBJ" in png_res["title"], {"log": png_log, "new_requests": requests[reqs_before:], "title": png_res["title"]})
            report["key_values"]["drop_png"] = {"hint": png_res["hint"], "log_line": png_log}

            # 10e) drop PDF → C1 PDF validation channel opened, size/page precheck guidance, no API
            reqs_before = len(requests)
            dispatch_drag(page, "drop", "drop_drawing.pdf", pdf_bytes, "application/pdf")
            page.wait_for_function("() => document.getElementById('pdf-drop-hint').textContent.indexOf('drop_drawing.pdf') >= 0", timeout=10000)
            page.wait_for_timeout(350)
            pdf_res = page.evaluate(
                """() => ({
                  detailsOpen: document.getElementById('c1-pdf-channel').open,
                  hint: document.getElementById('pdf-drop-hint').textContent,
                  hintVisible: document.getElementById('pdf-drop-hint').clientHeight > 0,
                  inputFile: document.getElementById('c1-pdf-file').files.length ? document.getElementById('c1-pdf-file').files[0].name : '',
                  c1Hl: document.getElementById('c1-intake').classList.contains('home-highlight')
                })"""
            )
            pdf_log = next((ln for ln in reversed(log_lines(page)) if "drop_drawing.pdf" in ln), "")
            check("drop PDF: opens C1 PDF channel and echoes filename + size + page precheck guidance", pdf_res["detailsOpen"] and pdf_res["hintVisible"] and "drop_drawing.pdf" in pdf_res["hint"] and (f"{len(pdf_bytes)} B" in pdf_res["hint"]) and "页数预检" in pdf_res["hint"] and "校验并解析 PDF" in pdf_res["hint"] and pdf_res["inputFile"] == "drop_drawing.pdf" and pdf_res["c1Hl"], pdf_res)
            check("drop PDF: log records recognized PDF + C1 guidance, zero API calls", "已识别 PDF 文件" in pdf_log and "校验并解析 PDF" in pdf_log and "DROP" in pdf_log and (f"{len(pdf_bytes)} B" in pdf_log) and len(requests) == reqs_before, {"log": pdf_log, "new_requests": requests[reqs_before:]})
            report["key_values"]["drop_pdf"] = {"hint": pdf_res["hint"], "log_line": pdf_log}

            # 10f) drop DWG / EXE / TXT → honest rejection in log (red)
            dispatch_drag(page, "drop", "flange.dwg", b"DWG-BYTES", "application/acad")
            page.wait_for_timeout(350)
            dwg_log = next((ln for ln in reversed(log_lines(page)) if "flange.dwg" in ln), "")
            dwg_cls = log_line_classes(page)[-1]
            check("drop DWG honestly rejected: 暂不支持原生 DWG，请先转为 DXF/STEP (red log line, name + 9 B)", "已拒收：暂不支持原生 DWG，请先转为 DXF/STEP" in dwg_log and "DROP" in dwg_log and "flange.dwg · 9 B" in dwg_log and "err" in dwg_cls, {"log": dwg_log, "class": dwg_cls})
            dispatch_drag(page, "drop", "installer.exe", b"MZ-EXE", "application/octet-stream")
            page.wait_for_timeout(350)
            exe_log = next((ln for ln in reversed(log_lines(page)) if "installer.exe" in ln), "")
            check("drop EXE honestly rejected: 已拒收：不支持的格式 .exe", "已拒收：不支持的格式 .exe" in exe_log and "installer.exe · 6 B" in exe_log and "err" in log_line_classes(page)[-1], exe_log)
            dispatch_drag(page, "drop", "notes.txt", b"hello", "text/plain")
            page.wait_for_timeout(350)
            txt_log = next((ln for ln in reversed(log_lines(page)) if "notes.txt" in ln), "")
            check("drop TXT honestly rejected: 已拒收：不支持的格式 .txt", "已拒收：不支持的格式 .txt" in txt_log and "notes.txt · 5 B" in txt_log, txt_log)
            check("rejections leave D1 viewer content unchanged (still OBJ 2 parts)", page.locator("#viewer-groups .vpart-row").count() == 2 and "OBJ" in page.inner_text("#viewer-title"), page.inner_text("#viewer-title"))
            summary_txt = page.inner_text("#log-summary")
            check("log summary shows latest real file entry with status", "notes.txt" in summary_txt and "已拒收" in summary_txt, summary_txt)
            report["key_values"]["rejections"] = {"dwg": dwg_log, "exe": exe_log, "txt": txt_log, "summary": summary_txt}

            # ================================================================== 11) zero-error evidence (desktop)
            external = [u for u in requests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            report["failed_requests"] = failed_requests + bad_responses
            report["external_requests"] = external
            report["request_count"] = len(requests)
            report["api_requests_seen"] = sorted({u.replace(base, "") for u in requests if "/api/" in u})
            check("0 console errors", not console_errors, console_errors)
            check("0 page errors", not page_errors, page_errors)
            check("0 failed requests", not (failed_requests or bad_responses), {"requestfailed": failed_requests, "bad_responses": bad_responses})
            check("0 external network requests", not external, external)
            report["log_count_final"] = page.locator("#log-list .log-line").count()
            ctx.close()

            # ================================================================== 12) mobile 390px
            mconsole: list[str] = []
            mpage_errors: list[str] = []
            mrequests: list[str] = []
            mfailed: list[str] = []
            mbad: list[str] = []
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=DSF)
            mpage = mctx.new_page()
            mpage.on("console", lambda m: mconsole.append(m.text) if m.type == "error" else None)
            mpage.on("pageerror", lambda e: mpage_errors.append(str(e)))
            mpage.on("request", lambda r: mrequests.append(r.url))
            mpage.on("requestfailed", lambda r: mfailed.append(f"{r.url} :: {r.failure}"))
            mpage.on("response", lambda r: mbad.append(f"{r.status} {r.url}") if r.status >= 400 else None)
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function(
                "() => window.__AIS_VIEWER_READY__ === true && window.__AIS_PANELS_READY__ === true"
                " && document.querySelectorAll('#viewer-groups .vpart-row').length === 11"
                " && document.querySelectorAll('#home-hub .home-card').length === 6",
                timeout=90000,
            )
            mpage.wait_for_timeout(500)
            m_layout = mpage.evaluate(
                """() => {
                const hub = document.getElementById('home-hub');
                const grid = document.getElementById('home-hub-grid');
                const cards = Array.from(document.querySelectorAll('#home-hub .home-card'));
                const over = (el) => el ? el.scrollWidth - el.clientWidth : 0;
                return {
                  doc: document.documentElement.scrollWidth - window.innerWidth,
                  workbench: over(document.getElementById('tab-workbench')),
                  center: over(document.getElementById('col-center')),
                  hub: over(hub),
                  grid: over(grid),
                  cardsOver: cards.map(over),
                  cardCount: cards.length,
                  cols: getComputedStyle(grid).gridTemplateColumns.split(' ').filter(Boolean).length,
                  cardRights: cards.map(c => Math.round(c.getBoundingClientRect().right)),
                  cardWidths: cards.map(c => Math.round(c.getBoundingClientRect().width)),
                  canvasW: document.getElementById('viewport').clientWidth,
                  canvasH: document.getElementById('viewport').clientHeight
                };
              }"""
            )
            report["mobile_layout"] = m_layout
            check("mobile 390: hub 6 cards adapt to 2 columns", m_layout["cardCount"] == 6 and m_layout["cols"] == 2, m_layout)
            check("mobile 390: zero horizontal overflow (doc + workbench + center + hub + grid + every card)", m_layout["doc"] <= 1 and all(m_layout[k] <= 1 for k in ("workbench", "center", "hub", "grid")) and all(v <= 1 for v in m_layout["cardsOver"]), m_layout)
            check("mobile 390: all 6 cards stay inside 390px width with usable size", all(r <= 390 for r in m_layout["cardRights"]) and all(w >= 120 for w in m_layout["cardWidths"]), {"rights": m_layout["cardRights"], "widths": m_layout["cardWidths"]})
            check("mobile 390: D1 viewer canvas still usable", m_layout["canvasW"] >= 300 and m_layout["canvasH"] >= 320, {"w": m_layout["canvasW"], "h": m_layout["canvasH"]})
            mpage.click("#btn-home-hub-toggle")
            mpage.wait_for_timeout(300)
            check("mobile 390: hub collapse works, body hidden, no overflow", mpage.evaluate("() => document.getElementById('home-hub').classList.contains('collapsed') && document.getElementById('home-hub-body').clientHeight === 0 && document.getElementById('tab-workbench').scrollWidth - document.getElementById('tab-workbench').clientWidth <= 1"))
            mpage.click("#btn-home-hub-toggle")
            mpage.wait_for_timeout(300)
            check("mobile 390: hub expands again", mpage.evaluate("() => !document.getElementById('home-hub').classList.contains('collapsed') && document.getElementById('home-hub-body').clientHeight > 60"))
            # tap entry 6 on mobile: jumps to project list (the desktop-created project exists), still no overflow
            mpage.click("#home-card-projects")
            mpage.wait_for_timeout(300)
            m_hint = mpage.evaluate(
                """() => ({
                  hintVisible: document.getElementById('project-empty-hint').clientHeight > 0,
                  itemCount: document.querySelectorAll('#project-list .project-item').length,
                  listHl: document.getElementById('project-list').classList.contains('home-highlight'),
                  doc: document.documentElement.scrollWidth - window.innerWidth
                })"""
            )
            check("mobile 390: entry 6 jumps to project list (existing project highlighted, empty hint hidden), zero overflow", m_hint["listHl"] and m_hint["itemCount"] == 1 and (not m_hint["hintVisible"]) and m_hint["doc"] <= 1, m_hint)
            # all 11 tabs zero horizontal overflow on mobile (regression guard)
            mobile_overflow: dict[str, Any] = {}
            for tab in ALL_TABS:
                mpage.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                mpage.wait_for_timeout(180)
                mobile_overflow[tab] = mpage.evaluate(
                    "(t) => { const p = document.querySelector(`[data-tab-page='${t}']`); return {page: p.scrollWidth - p.clientWidth, doc: document.documentElement.scrollWidth - window.innerWidth, max: Math.max(p.scrollWidth - p.clientWidth, document.documentElement.scrollWidth - window.innerWidth)}; }",
                    tab,
                )
            report["mobile_overflow_px"] = mobile_overflow
            check("mobile 390: horizontal overflow 0 px on all 11 tabs", all(v["max"] <= 1 for v in mobile_overflow.values()), mobile_overflow)
            mpage.click("#tabbar .tab-btn[data-tab='workbench']")
            mpage.wait_for_timeout(250)
            if mpage.evaluate("() => document.getElementById('home-hub').classList.contains('collapsed')"):
                mpage.click("#btn-home-hub-toggle")
                mpage.wait_for_timeout(300)
            mpage.evaluate("() => document.getElementById('home-hub').scrollIntoView({ block: 'start' })")
            mpage.wait_for_timeout(300)
            m_shot_box = mpage.evaluate(
                """() => {
                const r = document.getElementById('home-hub').getBoundingClientRect();
                const cards = Array.from(document.querySelectorAll('#home-hub .home-card'));
                return {
                  top: Math.round(r.top), bottom: Math.round(r.bottom), vh: window.innerHeight,
                  cardsVisible: cards.filter(c => { const b = c.getBoundingClientRect(); return b.top >= 0 && b.bottom <= window.innerHeight && b.width > 100; }).length,
                  doc: document.documentElement.scrollWidth - window.innerWidth
                };
              }"""
            )
            check("mobile 390: hub fully in viewport for screenshot with 6 visible cards", m_shot_box["top"] >= 0 and m_shot_box["bottom"] <= m_shot_box["vh"] and m_shot_box["cardsVisible"] == 6 and m_shot_box["doc"] <= 1, m_shot_box)
            report["screenshots"]["04-mobile-390"] = shot(mpage, out_dir / "04-mobile-390.png")
            # mobile language toggle keeps zero overflow
            mpage.click("#btn-lang-en")
            mpage.wait_for_function("() => document.getElementById('home-hub').textContent.indexOf('Home · Quick Start') >= 0", timeout=5000)
            mpage.wait_for_timeout(350)
            check("mobile 390: EN switch works and keeps overflow 0", "Home · Quick Start" in mpage.inner_text("#home-hub") and mpage.evaluate("() => document.documentElement.scrollWidth - window.innerWidth") <= 1)
            m_ext = [u for u in mrequests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            check("mobile: 0 console errors", not mconsole, mconsole)
            check("mobile: 0 page errors", not mpage_errors, mpage_errors)
            check("mobile: 0 failed requests", not (mfailed or mbad), {"failed": mfailed, "bad": mbad})
            check("mobile: 0 external requests", not m_ext, m_ext)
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
                    "title": pg.inner_text("#viewer-title"),
                    "stats": pg.inner_text("#viewport-stats"),
                    "hub": pg.inner_text("#home-hub")[:400],
                    "log": log_lines(pg)[-6:],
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
