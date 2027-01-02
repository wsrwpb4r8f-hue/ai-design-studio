#!/usr/bin/env python3
"""选项 B 第八棒——Web UI ⑧–⑪ 新面板真实无头 Chromium E2E 验收 + 高清截图。

流程：
  1. 在临时目录里启动真实 FastAPI 应用（``ais.server.create_app``，uvicorn 绑定
     127.0.0.1 随机端口，零真实 Key、零外部网络）。
  2. Playwright 无头 Chromium（SwiftShader WebGL）逐一点通 ⑧–⑪ 四个新 tab，全部
     触发真实后端 API 并断言 DOM 中渲染出真实计算值：
       * ⑧ 模板与知识库：10 个模板（点击切换 + 参数 schema + 默认参数解析试算）、
         34 条规则 + severity 标签、按 FDM/CNC/钣金/装配过滤（10/9/8/7）；
       * ⑨ 工程估算与对比：CNC 成本参考 mid 与「非实时商业报价」、FDM 成本参考、
         FEA 探测 `fea_solver_not_installed`、一阶解析应力 468.75 MPa / 0.5888 /
         未执行 3D 有限元网格求解、mounting_plate 帕累托前沿 + 覆盖率 7/13 +
         common_score、mounting_plate q=20 批量摊薄、l_bracket lightweight
         honesty_note「绝不代表带筋方案更差」、l_bracket balanced；
       * ⑩ 公差与配合：ISO 286 15 条配合 + source_note、H7/h6 Ø12 查询、
         预填 Ø12 H7/h6 尺寸链 WC 失败 / RSS 通过 / PPM 1413.91 / 贡献度条、
         增删尺寸行；
       * ⑪ 渲染 / Blender & GLB：`blender_not_found` + available=false +
         诚实红色横幅 + 执行渲染按钮 disabled、dry-run 计划（turntable 动画 +
         script 预览 + 未在真机 Blender 运行 + studio 静帧）、真实浏览器下载
         确定性工程包 .zip（scene_manifest.json / render_scene.py / README_BLENDER.txt
         且 X-AIS-Render-Executed: false、零本机路径）、GLB 导出下载（glTF magic）。
    全程断言：0 console error、0 page error、0 失败请求（4xx/5xx 或 requestfailed）、
    0 外部网络请求；390px 移动宽全部 11 个 tab 横向溢出 0 px。
  3. 高分辨率（deviceScaleFactor=2）截图保存到 ``--out-dir``（默认仓库同级
    downloads/b8-webui-e2e/）：
       01-templates-kb.png · 02-cost-stress-compare.png · 03-tolerance-fits.png
       · 04-render-blender-unavailable.png · 05-mobile-390.png
    并把全部断言证据 / 截图像素 / 真实数值写进 ``e2e-report.json``。

用法（必须用仓库同级的 aisvenv 解释器；Playwright 浏览器与 libs 用工作区已有的）：
    aisvenv/bin/python scripts/verify_b8_webui_e2e.py --out-dir <downloads>/b8-webui-e2e
"""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import zipfile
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

DEFAULT_OUT = _WS / "downloads" / "b8-webui-e2e"
VIEW_W, VIEW_H = 1500, 1000
DSF = 2

OLD_TABS = ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom", "bridge")
NEW_TABS = ("templates", "estimate", "tolerance", "render")
ALL_TABS = OLD_TABS + NEW_TABS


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


def shot_panel(page, section: str, path: Path, max_h: int = 5600) -> dict[str, Any]:
    """Resize viewport so the whole active panel is visible, then screenshot."""
    h = page.evaluate("(sel) => document.querySelector(sel).scrollHeight", section)
    vh = max(900, min(int(h) + 46 + 38 + 14, max_h))
    page.set_viewport_size({"width": VIEW_W, "height": vh})
    page.wait_for_timeout(350)
    h2 = page.evaluate("(sel) => document.querySelector(sel).scrollHeight", section)
    if h2 + 46 + 38 + 14 > vh:
        vh = min(int(h2) + 46 + 38 + 22, max_h)
        page.set_viewport_size({"width": VIEW_W, "height": vh})
        page.wait_for_timeout(350)
    page.screenshot(path=str(path), full_page=False)
    page.set_viewport_size({"width": VIEW_W, "height": VIEW_H})
    page.wait_for_timeout(200)
    return {"path": str(path), "bytes": path.stat().st_size, "pixels": png_size(path)}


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
        for (const n of pageEl.querySelectorAll('table, .card, .kpi, .banner, .render-honest-banner, .tpl-item, .tol-row-card, .contrib-row, .code-preview')) {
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
    data_dir = Path(tempfile.mkdtemp(prefix="ais-b8-e2e-"))

    report: dict[str, Any] = {
        "ok": False,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "out_dir": str(out_dir),
        "checks": [],
        "screenshots": {},
        "key_values": {},
        "zip_entries": {},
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
            page.wait_for_timeout(300)

            # ------------------------------------------------------------------ 0) 11 tabs; old 7 tabs intact
            check("tabbar has 11 tabs", page.locator("#tabbar .tab-btn").count() == 11, page.locator("#tabbar .tab-btn").count())
            check("11 tab pages present", page.locator("[data-tab-page]").count() == 11, page.locator("[data-tab-page]").count())
            for tab, label in (("templates", "⑧ 模板与知识库"), ("estimate", "⑨ 工程估算与对比"), ("tolerance", "⑩ 公差与配合"), ("render", "⑪ 渲染")):
                txt = page.inner_text(f"#tabbar .tab-btn[data-tab='{tab}']")
                check(f"new tab {tab} label contains {label}", label in txt, txt)
            for tab in OLD_TABS:
                page.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                page.wait_for_selector(f"#tab-{tab}:not(.hidden)", timeout=5000)
                check(f"old tab {tab} still switches", page.locator(f"#tab-{tab}").is_visible())
            page.click("#tabbar .tab-btn[data-tab='workbench']")
            page.wait_for_selector("#tab-workbench:not(.hidden)", timeout=5000)
            check("workbench drawing intake still visible", page.locator("#drawing-intake").is_visible())

            # ================================================================== ⑧ TEMPLATES & KB
            page.click("#tabbar .tab-btn[data-tab='templates']")
            page.wait_for_selector("#tab-templates:not(.hidden)", timeout=5000)
            check("GET /api/v2/templates called", any(u.endswith("/api/v2/templates") for u in requests))
            check("GET /api/v2/templates/{id} called", any("/api/v2/templates/shaft_stepped" in u for u in requests))
            check("GET /api/v2/knowledge-base/rules called", any("/api/v2/knowledge-base/rules" in u for u in requests))

            tpl_items = page.locator("#tpl-list .tpl-item")
            check("10 template items rendered", tpl_items.count() == 10, tpl_items.count())
            check("template count label shows 10", "10 个模板" in page.inner_text("#tpl-count"), page.inner_text("#tpl-count"))
            tpl_detail_txt = page.inner_text("#tpl-detail")
            for token in ("阶梯轴", "shaft_stepped", "参数 schema", "d1", "default_params", "14912.093", "校验 / 试算提示", "不含建模"):
                check(f"template detail shows {token}", token in tpl_detail_txt, tpl_detail_txt[:600])
            tpl_rows = page.locator("#tpl-detail table.data").first.locator("tbody tr").count()
            check("template parameter schema table rows = 7 (shaft_stepped)", tpl_rows == 7, tpl_rows)

            # click another template
            page.click("#tpl-list .tpl-item[data-tpl-id='bearing_housing_pillow']")
            page.wait_for_function(
                "() => document.getElementById('tpl-detail').innerText.indexOf('bearing_housing_pillow') >= 0 && document.getElementById('tpl-detail').innerText.indexOf('81969.376') >= 0",
                timeout=15000,
            )
            bh_txt = page.inner_text("#tpl-detail")
            check("clicked template bearing_housing_pillow rendered", "轴承座" in bh_txt and "81969.376" in bh_txt, bh_txt[:500])
            check("bearing_housing_pillow GET requested", any("/api/v2/templates/bearing_housing_pillow" in u for u in requests))
            page.click("#tpl-list .tpl-item[data-tpl-id='shaft_stepped']")
            page.wait_for_function(
                "() => document.getElementById('tpl-detail').innerText.indexOf('shaft_stepped') >= 0 && document.getElementById('tpl-detail').innerText.indexOf('14912.093') >= 0",
                timeout=15000,
            )
            # one-click recheck button exists inside detail
            check("recheck button rendered", page.locator("#tpl-detail button:has-text('重新校验 / 试算默认参数')").count() == 1)

            # KB: 34 rules + severity badges
            kb_rows = page.locator("#kb-result table.data tbody tr")
            check("34 knowledge-base rules rendered", kb_rows.count() == 34, kb_rows.count())
            kb_txt = page.inner_text("#kb-result")
            check("KB severity badge critical present", "critical" in kb_txt and page.locator("#kb-result .badge.fail").count() == 4, page.locator("#kb-result .badge.fail").count())
            check("KB severity badge warn present", page.locator("#kb-result .badge.warn").count() == 15, page.locator("#kb-result .badge.warn").count())
            check("KB severity badge info present", page.locator("#kb-result .badge.info").count() == 15, page.locator("#kb-result .badge.info").count())
            check("KB disclaimer shown", "不构成标准条文" in page.inner_text("#kb-disclaimer"), page.inner_text("#kb-disclaimer")[:300])
            check("KB summary 34 / checkable 26", "34 条" in page.inner_text("#kb-summary") and "26 条" in page.inner_text("#kb-summary"), page.inner_text("#kb-summary"))
            report["key_values"]["templates_kb"] = {
                "template_count": tpl_items.count(),
                "first_detail_head": tpl_detail_txt[:260],
                "kb_rows": kb_rows.count(),
                "kb_summary": page.inner_text("#kb-summary"),
                "kb_first_row": page.locator("#kb-result table.data tbody tr").first.inner_text(),
            }
            for cat, expect in (("fdm", 10), ("cnc", 9), ("sheet", 8), ("assembly", 7), ("", 34)):
                if cat:
                    page.click(f"#kb-filters .kb-filter[data-kb-cat='{cat}']")
                else:
                    page.click("#kb-filters .kb-filter[data-kb-cat='']")
                page.wait_for_function(
                    "(n) => document.querySelectorAll('#kb-result table.data tbody tr').length === n",
                    arg=expect,
                    timeout=15000,
                )
                check(f"KB filter category={cat or 'all'} rows = {expect}", page.locator("#kb-result table.data tbody tr").count() == expect, page.locator("#kb-result table.data tbody tr").count())
                if cat:
                    check(f"GET rules category={cat} requested", any(f"/api/v2/knowledge-base/rules?category={cat}" in u for u in requests))
            report["key_values"]["kb_filter_counts"] = {"fdm": 10, "cnc": 9, "sheet": 8, "assembly": 7, "all": 34}

            tl_layout = layout_check(page, "#tab-templates")
            check(
                "templates/kb layout no overflow/clipping",
                tl_layout["docOverflow"] <= 1 and tl_layout["pageOverflow"] <= 1 and not tl_layout["clipped"] and not tl_layout["outOfView"],
                tl_layout,
            )
            report["screenshots"]["01-templates-kb"] = shot_panel(page, "#tab-templates", out_dir / "01-templates-kb.png")

            # ================================================================== ⑨ ESTIMATE & COMPARE
            page.click("#tabbar .tab-btn[data-tab='estimate']")
            page.wait_for_selector("#tab-estimate:not(.hidden)", timeout=5000)

            # FEA status loaded at init
            check("GET /api/v2/engineering/fea-status called", any(u.endswith("/api/v2/engineering/fea-status") for u in requests))
            fea_txt = page.inner_text("#fea-status")
            for token in ("available=false", "fea_executed=false", "fea_solver_not_installed"):
                check(f"FEA status shows {token}", token in fea_txt, fea_txt[:400])
            check("FEA status chip fea_solver_not_installed", page.locator("#fea-status .reason-chip").count() >= 1 and "fea_solver_not_installed" in page.inner_text("#fea-status .reason-chip"))

            # ---- cost estimate: CNC
            page.select_option("#cost-process", value="cnc_milling")
            page.select_option("#cost-material", value="aluminum_6061_t6")
            page.click("#cost-run")
            page.wait_for_function(
                "() => document.getElementById('cost-status').textContent.indexOf('完成：') >= 0",
                timeout=30000,
            )
            check("POST /api/v2/engineering/cost-estimate called", any(u.endswith("/api/v2/engineering/cost-estimate") for u in requests))
            cost_txt = page.inner_text("#cost-result")
            for token in ("公开经验参考估算 · 非实时商业报价", "341.907", "168.442", "715.479", "machine_time", "programming_amortized", "setup_amortized", "is_price_quote=false", "CNC 铣削"):
                check(f"CNC cost result shows {token}", token in cost_txt, cost_txt[:700])
            check("CNC cost status line shows mid 341.907", "341.907" in page.inner_text("#cost-status"), page.inner_text("#cost-status"))

            # ---- cost estimate: FDM (PLA)
            page.select_option("#cost-process", value="fdm_3d_print")
            page.select_option("#cost-material", value="pla")
            page.click("#cost-run")
            page.wait_for_function(
                "() => document.getElementById('cost-status').textContent.indexOf('FDM 3D 打印') >= 0 && document.getElementById('cost-status').textContent.indexOf('完成：') >= 0",
                timeout=30000,
            )
            fdm_txt = page.inner_text("#cost-result")
            check("FDM cost mid 22.164 rendered", "22.164" in fdm_txt and "FDM 3D 打印" in fdm_txt, fdm_txt[:500])
            check("FDM cost keeps non-quote banner", "非实时商业报价" in fdm_txt)

            # back to CNC for screenshot
            page.select_option("#cost-process", value="cnc_milling")
            page.select_option("#cost-material", value="aluminum_6061_t6")
            page.click("#cost-run")
            page.wait_for_function(
                "() => document.getElementById('cost-result').innerText.indexOf('341.907') >= 0 && document.getElementById('cost-status').textContent.indexOf('CNC 铣削') >= 0",
                timeout=30000,
            )
            report["key_values"]["cost_estimate"] = {
                "status_line_cnc": page.inner_text("#cost-status"),
                "disclaimer_banner": page.locator("#cost-result .banner").first.inner_text()[:300],
            }

            # ---- analytical stress: cantilever
            page.select_option("#stress-type", value="cantilever_end_load")
            page.click("#stress-run")
            page.wait_for_function(
                "() => document.getElementById('stress-status').textContent.indexOf('完成：') >= 0",
                timeout=30000,
            )
            check("POST /api/v2/engineering/analytical-stress called", any(u.endswith("/api/v2/engineering/analytical-stress") for u in requests))
            stress_txt = page.inner_text("#stress-result")
            for token in ("一阶梁理论解析参考 · 未执行 3D 有限元网格求解", "468.75", "22.678", "0.5888", "analytical_estimate", "analytical_beam_theory", "fea_executed=false"):
                check(f"stress result shows {token}", token in stress_txt, stress_txt[:700])
            check("stress shows strength warning (>276 MPa)", "超过材料强度参考值" in stress_txt)

            # simply supported check
            page.select_option("#stress-type", value="simply_supported_center_load")
            page.click("#stress-run")
            page.wait_for_function(
                "() => document.getElementById('stress-result').innerText.indexOf('117.188') >= 0",
                timeout=30000,
            )
            check("simply_supported_center_load 117.188 MPa rendered", "117.188" in page.inner_text("#stress-result"))
            # back to cantilever for screenshot
            page.select_option("#stress-type", value="cantilever_end_load")
            page.click("#stress-run")
            page.wait_for_function(
                "() => document.getElementById('stress-result').innerText.indexOf('468.75') >= 0",
                timeout=30000,
            )
            report["key_values"]["analytical_stress"] = {
                "status_line": page.inner_text("#stress-status"),
                "banner": page.locator("#stress-result .banner").first.inner_text()[:300],
            }

            # ---- compare matrix: mounting_plate q=1
            page.click("#matrix-card .mx-preset[data-family='mounting_plate'][data-qty='1']")
            page.wait_for_function(
                "() => document.getElementById('mx-status').textContent.indexOf('完成：mounting_plate') >= 0",
                timeout=120000,
            )
            check("POST /api/v2/variants/compare-matrix called", any(u.endswith("/api/v2/variants/compare-matrix") for u in requests))
            mx_txt = page.inner_text("#mx-result")
            for token in ("7/13", "帕累托前沿", "common_score", "lightweight_pocket", "stiffened_boss", "339.495", "126.694", "honesty_note"):
                check(f"mounting_plate q=1 matrix shows {token}", token in mx_txt, mx_txt[:900])
            check("mounting_plate q=1 table rows = 3", page.locator("#mx-result table.data").first.locator("tbody tr").count() == 3, page.locator("#mx-result table.data").first.locator("tbody tr").count())
            check("mounting_plate Pareto badge count = 2", page.locator("#mx-result .badge.pass").count() == 2, page.locator("#mx-result .badge.pass").count())
            check("mounting_plate dominated badge shown", "被支配" in mx_txt)
            check("mounting_plate status shows Pareto front", "帕累托前沿 [baseline_solid, lightweight_pocket]" in page.inner_text("#mx-status"), page.inner_text("#mx-status"))
            check("matrix honesty_note mentions unavailable not scored 0", "unavailable 的指标绝不按 0 分计" in mx_txt)
            report["key_values"]["matrix_mounting_q1"] = {
                "status_line": page.inner_text("#mx-status"),
                "kpi_text": page.inner_text("#mx-result .kpi-strip"),
                "first_row": page.locator("#mx-result table.data").first.locator("tbody tr").first.inner_text(),
            }

            est_layout = layout_check(page, "#tab-estimate")
            check(
                "estimate/compare layout no overflow/clipping",
                est_layout["docOverflow"] <= 1 and est_layout["pageOverflow"] <= 1 and not est_layout["clipped"] and not est_layout["outOfView"],
                est_layout,
            )
            report["screenshots"]["02-cost-stress-compare"] = shot_panel(page, "#tab-estimate", out_dir / "02-cost-stress-compare.png")

            # ---- compare matrix: l_bracket lightweight (anti-misread honesty_note)
            page.click("#matrix-card .mx-preset[data-family='l_bracket'][data-goal='lightweight']")
            page.wait_for_function(
                "() => document.getElementById('mx-status').textContent.indexOf('完成：l_bracket') >= 0 && document.getElementById('mx-status').textContent.indexOf('lightweight') >= 0",
                timeout=120000,
            )
            lb_txt = page.inner_text("#mx-result")
            for token in ("绝不代表带筋方案更差", "l_bracket_gusset", "l_bracket_plain", "30.32", "28.12", "7/13", "带筋低分 ≠ 带筋更差"):
                check(f"l_bracket lightweight matrix shows {token}", token in lb_txt, lb_txt[:900])
            check("l_bracket Pareto badge count = 2 (both non-dominated)", page.locator("#mx-result .badge.pass").count() == 2, page.locator("#mx-result .badge.pass").count())
            report["key_values"]["matrix_l_bracket_lightweight"] = {
                "status_line": page.inner_text("#mx-status"),
                "honesty_contains_anti_misread": "绝不代表带筋方案更差" in lb_txt,
            }

            # ---- compare matrix: mounting_plate q=20 (batch amortization)
            page.click("#matrix-card .mx-preset[data-family='mounting_plate'][data-qty='20']")
            page.wait_for_function(
                "() => document.getElementById('mx-status').textContent.indexOf('完成：mounting_plate') >= 0 && document.getElementById('mx-status').textContent.indexOf('quantity=20') >= 0",
                timeout=120000,
            )
            q20_txt = page.inner_text("#mx-result")
            for token in ("quantity=20", "101.995", "2039.895", "7/13"):
                check(f"mounting_plate q=20 matrix shows {token}", token in q20_txt, q20_txt[:700])
            report["key_values"]["matrix_mounting_q20"] = {"status_line": page.inner_text("#mx-status")}

            # ---- compare matrix: l_bracket balanced
            page.click("#matrix-card .mx-preset[data-family='l_bracket'][data-goal='balanced']")
            page.wait_for_function(
                "() => document.getElementById('mx-status').textContent.indexOf('完成：l_bracket') >= 0 && document.getElementById('mx-status').textContent.indexOf('goal=balanced') >= 0",
                timeout=120000,
            )
            lbb_txt = page.inner_text("#mx-result")
            check("l_bracket balanced renders both variants + honesty_note", "l_bracket_gusset" in lbb_txt and "l_bracket_plain" in lbb_txt and "honesty_note" in lbb_txt, lbb_txt[:600])
            report["key_values"]["matrix_l_bracket_balanced"] = {"status_line": page.inner_text("#mx-status")}

            # ================================================================== ⑩ TOLERANCE & FITS
            page.click("#tabbar .tab-btn[data-tab='tolerance']")
            page.wait_for_selector("#tab-tolerance:not(.hidden)", timeout=5000)
            check("GET /api/v2/assembly/iso-fits called", any("/api/v2/assembly/iso-fits" in u for u in requests))
            fit_rows = page.locator("#fit-result table.data tbody tr")
            check("15 ISO 286 fits rendered", fit_rows.count() == 15, fit_rows.count())
            fit_txt = page.inner_text("#fit-result")
            for token in ("H7/h6", "H7/g6", "H8/f7", "ISO 286 公开常用参考值，离线整理未联网复核", ">10–18 mm", ">18–30 mm", ">30–50 mm"):
                check(f"ISO fits table shows {token}", token in fit_txt, fit_txt[:700])
            check("fit source note shown", "ISO 286 公开常用参考值，离线整理未联网复核" in page.inner_text("#fit-source-note"), page.inner_text("#fit-source-note")[:240])

            # query H7/h6 @ diameter 12
            page.select_option("#fit-select", value="H7/h6")
            page.fill("#fit-diameter", "12")
            page.click("#fit-run")
            page.wait_for_function(
                "() => document.querySelectorAll('#fit-result table.data tbody tr').length === 1 && document.getElementById('fit-result').innerText.indexOf('H7/h6') >= 0",
                timeout=15000,
            )
            check("H7/h6 Ø12 query returns 1 row", page.locator("#fit-result table.data tbody tr").count() == 1)
            q_fit_txt = page.inner_text("#fit-result")
            check("H7/h6 Ø12 clearance 0–29 μm rendered", "29" in q_fit_txt and ">10–18 mm" in q_fit_txt, q_fit_txt[:400])
            check("iso-fits query params really sent", any("/api/v2/assembly/iso-fits?fit=H7%2Fh6&diameter_mm=12" in u for u in requests), [u for u in requests if "iso-fits" in u])
            page.click("#fit-all")
            page.wait_for_function(
                "() => document.querySelectorAll('#fit-result table.data tbody tr').length === 15",
                timeout=15000,
            )
            check("fit-all restores 15 rows", page.locator("#fit-result table.data tbody tr").count() == 15)

            # tolerance stack: prefilled Ø12 H7/h6 example
            tol_rows = page.locator("#tol-rows .tol-row-card")
            check("2 prefilled tolerance rows", tol_rows.count() == 2, tol_rows.count())
            check("prefilled row 1 name bushing_bore_d", page.input_value("#tol-rows .tol-row-card[data-tol-row='0'] [data-f='name']") == "bushing_bore_d")
            check("prefilled row 2 name shaft_journal_d1", page.input_value("#tol-rows .tol-row-card[data-tol-row='1'] [data-f='name']") == "shaft_journal_d1")
            page.click("#tol-run")
            page.wait_for_function(
                "() => document.getElementById('tol-status').textContent.indexOf('完成：WC 区间') >= 0",
                timeout=30000,
            )
            check("POST /api/v2/assembly/tolerance-stack called", any(u.endswith("/api/v2/assembly/tolerance-stack") for u in requests))
            tol_txt = page.inner_text("#tol-result")
            for token in ("wc_pass=false", "rss_pass=true", "WC 失败", "RSS 通过", "1413.91", "62.069%", "37.931%", "72.809%", "27.191%", "0.029", "0.003952", "0.025048", "基于独立正态假设的统计参考估算", "非合格率承诺", "WC 贡献", "RSS 贡献"):
                check(f"tolerance result shows {token}", token in tol_txt, tol_txt[:900])
            check("tolerance contrib bars rendered (4 fills)", page.locator("#tol-result .contrib-fill").count() == 4, page.locator("#tol-result .contrib-fill").count())
            bar_widths = page.evaluate(
                "() => Array.from(document.querySelectorAll('#tol-result .contrib-fill')).map(e => ({cls: e.className, style: e.style.width, px: Math.round(e.getBoundingClientRect().width * 10) / 10}))"
            )
            check("tolerance contrib bars have nonzero width", all(b["px"] > 5 for b in bar_widths), bar_widths)
            check("tolerance WC bar widths 62.069% / 37.931%", bar_widths[0]["style"] == "62.069%..." or bar_widths[0]["style"].startswith("62.0"), bar_widths[:2])
            check("tolerance status line shows WC 失败 / RSS 通过", "WC 失败" in page.inner_text("#tol-status") and "RSS 通过" in page.inner_text("#tol-status"), page.inner_text("#tol-status"))
            report["key_values"]["tolerance_stack"] = {
                "status_line": page.inner_text("#tol-status"),
                "kpi_text": page.inner_text("#tol-result .kpi-strip"),
                "bar_widths": bar_widths,
            }

            tol_layout = layout_check(page, "#tab-tolerance")
            check(
                "tolerance/fits layout no overflow/clipping",
                tol_layout["docOverflow"] <= 1 and tol_layout["pageOverflow"] <= 1 and not tol_layout["clipped"] and not tol_layout["outOfView"],
                tol_layout,
            )
            report["screenshots"]["03-tolerance-fits"] = shot_panel(page, "#tab-tolerance", out_dir / "03-tolerance-fits.png")

            # add / remove dimension rows
            page.click("#tol-add-row")
            page.wait_for_function("() => document.querySelectorAll('#tol-rows .tol-row-card').length === 3", timeout=5000)
            check("add row -> 3 tolerance rows", page.locator("#tol-rows .tol-row-card").count() == 3)
            page.click("#tol-rows .tol-row-card[data-tol-row='2'] [data-remove-idx='2']")
            page.wait_for_function("() => document.querySelectorAll('#tol-rows .tol-row-card').length === 2", timeout=5000)
            check("remove row -> back to 2 tolerance rows", page.locator("#tol-rows .tol-row-card").count() == 2)

            # ================================================================== ⑪ RENDER / BLENDER & GLB
            page.click("#tabbar .tab-btn[data-tab='render']")
            page.wait_for_selector("#tab-render:not(.hidden)", timeout=5000)
            check("GET /api/v2/render/status called", any(u.endswith("/api/v2/render/status") for u in requests))

            banner = page.locator("#render-honest-banner")
            check("render honest banner visible", banner.is_visible())
            banner_txt = banner.inner_text()
            check("render honest banner exact wording", "未安装 Blender（仅 dry-run 工程包导出）" in banner_txt, banner_txt)
            banner_style = page.evaluate(
                "() => { const el = document.getElementById('render-honest-banner'); const cs = getComputedStyle(el); return {borderLeftColor: cs.borderLeftColor, borderLeftWidth: cs.borderLeftWidth}; }"
            )
            check("render honest banner is red/amber", "242, 102, 107" in banner_style["borderLeftColor"], banner_style)
            summary_txt = page.inner_text("#render-status-summary")
            summary_cls = page.get_attribute("#render-status-summary", "class") or ""
            check("render status summary 未安装 / 不可用", "未安装 / 不可用" in summary_txt, summary_txt)
            check("render status summary uses off badge", "render-badge-off" in summary_cls and "pass" not in summary_cls, summary_cls)
            meta_txt = page.inner_text("#render-status-meta")
            for token in ("available: false", "execution_enabled: false", "execution_switch_enabled: false", "has_rendered_output: false", "minimum_supported_version: 4.2"):
                check(f"render status meta shows {token}", token in meta_txt, meta_txt)
            check("render reasons chip blender_not_found", "blender_not_found" in page.inner_text("#render-reasons"), page.inner_text("#render-reasons"))
            check("render status note honesty copy shown", "不会假装已经渲染" in page.inner_text("#render-status-note"), page.inner_text("#render-status-note")[:200])
            render_txt = page.inner_text("#tab-render")
            for bad in ("已渲染出", "渲染成功", "绿灯已亮"):
                check(f"render panel never claims {bad}", bad not in render_txt)
            check("no green .badge.pass in render tab", page.locator("#tab-render .badge.pass").count() == 0)

            exec_btn = page.locator("#render-exec-btn")
            check("execute render button disabled", exec_btn.is_disabled())
            exec_title = page.get_attribute("#render-exec-btn", "title") or ""
            check("execute render button tooltip explains BLENDER_UNAVAILABLE / RENDER_DISABLED", "BLENDER_UNAVAILABLE" in exec_title and "RENDER_DISABLED" in exec_title, exec_title)
            check("bundle button disabled before plan", page.locator("#render-bundle-btn").is_disabled())
            report["key_values"]["render_status"] = {
                "banner": banner_txt,
                "summary": summary_txt,
                "meta": meta_txt,
                "reasons": page.inner_text("#render-reasons"),
            }

            # ---- dry-run plan: studio still (single frame)
            page.select_option("#render-preset", value="studio")
            page.select_option("#render-animation", value="none")
            page.click("#render-plan-btn")
            page.wait_for_function(
                "() => document.getElementById('render-status-line').textContent.indexOf('完成：dry-run 计划') >= 0 && document.getElementById('render-status-line').textContent.indexOf('studio_scene') >= 0",
                timeout=30000,
            )
            studio_txt = page.inner_text("#render-result")
            check("studio plan scene_id studio_scene", "studio_scene" in studio_txt and "无动画轨道" in studio_txt, studio_txt[:400])
            check("studio plan executed=false / 未在真机 Blender 运行", "executed=false" in studio_txt and "未在真机 Blender 运行" in studio_txt)

            # ---- dry-run plan: turntable + turntable animation (final state for screenshot)
            page.select_option("#render-preset", value="turntable")
            page.select_option("#render-animation", value="turntable")
            page.fill("#render-frames", "48")
            page.fill("#render-source", "part.glb")
            page.select_option("#render-mode", value="preview")
            page.click("#render-plan-btn")
            page.wait_for_function(
                "() => document.getElementById('render-status-line').textContent.indexOf('完成：dry-run 计划') >= 0 && document.getElementById('render-status-line').textContent.indexOf('turntable_scene') >= 0",
                timeout=30000,
            )
            check("POST /api/v2/render/plan called", any(u.endswith("/api/v2/render/plan") for u in requests))
            plan_txt = page.inner_text("#render-result")
            for token in ("dry-run 渲染计划（未在真机 Blender 运行 · dry_run=true · executed=false · has_rendered_output=false）", "turntable_scene", "EEVEE_NEXT", "MP4", "1 – 48", "script_sha256", "关键帧采样摘要", "bpy 脚本草案预览", "未在真机 Blender 运行", "blender --background --python render_scene.py"):
                check(f"render plan shows {token}", token in plan_txt, plan_txt[:900])
            check("render sampling table row = 1 track", page.locator("#render-result table.data").first.locator("tbody tr").count() == 1)
            script_preview = page.inner_text("#render-script-preview")
            check("script preview has HONESTY marker", "HONESTY" in script_preview, script_preview[:200])
            check("script preview has bpy import + render_scene", "import bpy" in script_preview and len(script_preview) > 5000, len(script_preview))
            check("bundle button enabled after plan", not page.locator("#render-bundle-btn").is_disabled())
            check("execute render still disabled after plan", page.locator("#render-exec-btn").is_disabled())
            report["key_values"]["render_plan"] = {
                "status_line": page.inner_text("#render-status-line"),
                "plan_head": plan_txt[:400],
                "script_chars": len(script_preview),
            }

            # ---- export bundle (real browser download)
            with page.expect_download(timeout=30000) as dl_info:
                page.click("#render-bundle-btn")
            dl = dl_info.value
            check("render bundle filename .zip", dl.suggested_filename.startswith("ais_render_bundle_") and dl.suggested_filename.endswith(".zip"), dl.suggested_filename)
            zip_path = out_dir / "render_bundle_turntable.zip"
            dl.save_as(str(zip_path))
            page.wait_for_function(
                "() => document.getElementById('render-status-line').textContent.indexOf('已导出 dry-run 工程包') >= 0",
                timeout=15000,
            )
            zf = zipfile.ZipFile(io.BytesIO(zip_path.read_bytes()))
            check("render bundle zip valid", zf.testzip() is None)
            znames = zf.namelist()
            check("render bundle entries exact", znames == ["scene_manifest.json", "render_scene.py", "README_BLENDER.txt"], znames)
            ztexts = {n: zf.read(n).decode("utf-8") for n in znames}
            ast.parse(ztexts["render_scene.py"])
            check("render_scene.py parses + references bpy", "import bpy" in ztexts["render_scene.py"])
            check("README_BLENDER has real-machine command", "blender --background --python render_scene.py" in ztexts["README_BLENDER.txt"], ztexts["README_BLENDER.txt"][:200])
            manifest = json.loads(ztexts["scene_manifest.json"])
            check(
                "scene_manifest dry_run true / executed false / has_rendered_output false",
                manifest.get("dry_run") is True and manifest.get("executed") is False and manifest.get("has_rendered_output") is False,
                {k: manifest.get(k) for k in ("dry_run", "executed", "has_rendered_output")},
            )
            for name, txt in ztexts.items():
                check(f"render bundle {name} no local workspace path", ("/" + "workspace") not in txt and (".scr" + "atch") not in txt, name)
            notice_txt = page.inner_text("#render-notice")
            check("render bundle notice shows entries", "scene_manifest.json" in notice_txt and "render_scene.py" in notice_txt and "README_BLENDER.txt" in notice_txt, notice_txt[:300])
            check("render bundle notice says X-AIS-Render-Executed: false", "X-AIS-Render-Executed: false" in notice_txt, notice_txt[:300])
            report["zip_entries"]["render_bundle"] = znames
            report["key_values"]["render_bundle"] = {
                "path": str(zip_path),
                "suggested_filename": dl.suggested_filename,
                "bytes": zip_path.stat().st_size,
                "entries": znames,
            }

            # ---- GLB export (real browser download)
            page.select_option("#glb-source", value="fixture")
            page.select_option("#glb-fixture", value="P01")
            page.select_option("#glb-material", value="aluminum_6061")
            page.select_option("#glb-unit", value="0.001")
            with page.expect_download(timeout=60000) as glb_info:
                page.click("#glb-run")
            gdl = glb_info.value
            check("GLB filename ends .glb", gdl.suggested_filename.endswith(".glb"), gdl.suggested_filename)
            glb_path = out_dir / "fixture_P01.glb"
            gdl.save_as(str(glb_path))
            page.wait_for_function(
                "() => document.getElementById('glb-status').textContent.indexOf('已导出 GLB') >= 0",
                timeout=15000,
            )
            check("POST /api/v2/export/glb called", any(u.endswith("/api/v2/export/glb") for u in requests))
            raw_glb = glb_path.read_bytes()
            check("GLB magic glTF + version 2", raw_glb[:4] == b"glTF" and struct.unpack("<I", raw_glb[4:8])[0] == 2, raw_glb[:8].hex())
            glb_txt = page.inner_text("#glb-result")
            for token in ("glTF 2.0 Binary", "vertices", "2544", "1708", "aluminum_6061", "100,60,8"):
                check(f"GLB result shows {token}", token in glb_txt, glb_txt[:500])
            report["key_values"]["glb_export"] = {
                "suggested_filename": gdl.suggested_filename,
                "bytes": len(raw_glb),
                "result_text": glb_txt[:400],
            }

            rl_layout = layout_check(page, "#tab-render")
            check(
                "render/glb layout no overflow/clipping",
                rl_layout["docOverflow"] <= 1 and rl_layout["pageOverflow"] <= 1 and not rl_layout["clipped"] and not rl_layout["outOfView"],
                rl_layout,
            )
            report["screenshots"]["04-render-blender-unavailable"] = shot_panel(page, "#tab-render", out_dir / "04-render-blender-unavailable.png")

            # ------------------------------------------------------------------ zero-error evidence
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

            # ------------------------------------------------------------------ mobile width 390px overflow check (11 tabs)
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
            mpage = mctx.new_page()
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=90000)
            mpage.wait_for_timeout(300)
            mobile_overflow: dict[str, Any] = {}
            for tab in ALL_TABS:
                mpage.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                mpage.wait_for_timeout(180)
                mobile_overflow[tab] = mpage.evaluate(
                    "(t) => { const p = document.querySelector(`[data-tab-page='${t}']`); return {page: p.scrollWidth - p.clientWidth, doc: document.documentElement.scrollWidth - window.innerWidth, max: Math.max(p.scrollWidth - p.clientWidth, document.documentElement.scrollWidth - window.innerWidth)}; }",
                    tab,
                )
            report["mobile_overflow_px"] = mobile_overflow
            check("mobile 390px: no horizontal overflow on all 11 tabs (0 px)", all(v["max"] <= 1 for v in mobile_overflow.values()), mobile_overflow)
            check("mobile 390px: render honest banner visible", mpage.locator("#render-honest-banner").is_visible())
            check("mobile 390px: template list rendered", mpage.locator("#tpl-list .tpl-item").count() == 10)
            mpage.screenshot(path=str(out_dir / "05-mobile-390.png"))
            report["screenshots"]["05-mobile-390"] = {
                "path": str(out_dir / "05-mobile-390.png"),
                "bytes": (out_dir / "05-mobile-390.png").stat().st_size,
                "pixels": png_size(out_dir / "05-mobile-390.png"),
            }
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
        for tgt, entries in report["zip_entries"].items():
            print(f"  zip {tgt}: {entries}")
        return 0 if report["ok"] else 1
    except Exception as exc:  # noqa: BLE001
        pg = report.pop("_page", None)
        if pg is not None:
            try:
                report["failure_snapshot"] = {
                    "active_tab": pg.evaluate("() => (document.querySelector('#tabbar .tab-btn.active') || {}).dataset ? document.querySelector('#tabbar .tab-btn.active').dataset.tab : null"),
                    "status_lines": pg.evaluate("() => Array.from(document.querySelectorAll('.status-line')).map(n => n.id + ': ' + n.textContent).filter(x => x.length > 10).slice(-12)"),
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
