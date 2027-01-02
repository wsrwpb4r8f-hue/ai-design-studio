#!/usr/bin/env python3
"""Phase 4 收口——⑦ CAD 桥接面板真实浏览器 E2E 验收 + 截图。

流程：
  1. 在临时目录里用真实 ``build123d`` 导出 STEP（80×50×8 mm 实心块）写进真实
     ``ProjectStore``；并用真实 ``ezdxf`` 写一张合法 DXF 图纸（矩形 + 圆 + 标题文字）。
  2. 启动真实 FastAPI 应用（``ais.server.create_app``，uvicorn 绑定 127.0.0.1 随机端口）。
  3. Playwright 无头 Chromium（SwiftShader WebGL）逐一点通：
       * 第 7 个 tab「CAD 桥接」加载 GET /api/v2/bridge/status：常驻红色诚实横幅、
         SolidWorks / AutoCAD 两张探测卡片显示 available=false + 「不可用 / 未连接」
         + reasons[]（platform_not_windows, pywin32_missing）+ execution_enabled=false
         + agent_enabled=false；「尝试执行」按钮禁用并说明 BRIDGE_DISABLED；无任何绿灯样式；
       * 真点击「生成 dry-run 计划」（SolidWorks，项目版本 STEP）→ 展示步骤清单 +
         脚本代码预览框（VBA / Python 草案，含「需本机 SolidWorks 真机验证」）；
       * 真点击「一键导出 dry-run 脚本包 (.zip)」（浏览器真下载）→ 校验 ZIP 条目
         plan.txt / solidworks_macro.bas / solidworks_com.py / README_BRIDGE.txt 与零泄露；
       * 切到 AutoCAD + DXF 路径 → 真点击生成 .scr 计划（含 _.OPEN / _.PLOT）+
         导出 autocad_batch.scr 纯 ASCII 脚本包（plan.txt / autocad_batch.scr / README_BRIDGE.txt）；
       * 原有 6 个 tab 与建模工作台未被破坏；
    全程断言：0 console error、0 page error、0 失败请求（4xx/5xx 或 requestfailed）、
    0 外部网络请求；390px 移动宽 7 个 tab 均无横向溢出。
  4. 高分辨率（deviceScaleFactor=2）截图保存到 ``--out-dir``（默认
    ``/workspace/downloads/phase4-webui-e2e/``）：
       01-bridge-status-unavailable.png · 02-bridge-plan-solidworks.png
       · 03-bridge-plan-autocad.png
    并把全部断言证据 / 截图像素 / ZIP 条目 / 关键真实数值写进 ``e2e-report.json``。

用法（必须用 aisvenv 解释器，Playwright 浏览器与 libs 用工作区已有的）：
    PLAYWRIGHT_BROWSERS_PATH=/workspace/.cache/ms-playwright \
    LD_LIBRARY_PATH=/workspace/.tools/pwlibs/usr/lib/x86_64-linux-gnu \
    /workspace/.scratch/aisvenv/bin/python scripts/verify_phase4_webui_e2e.py
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_PW_LIBS = Path("/workspace/.tools/pwlibs/usr/lib/x86_64-linux-gnu")
_PW_BROWSERS = Path("/workspace/.cache/ms-playwright")
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_PW_BROWSERS))
if _PW_LIBS.is_dir():
    cur = os.environ.get("LD_LIBRARY_PATH", "")
    if str(_PW_LIBS) not in cur.split(":"):
        os.environ["LD_LIBRARY_PATH"] = str(_PW_LIBS) + ((":" + cur) if cur else "")

DEFAULT_OUT = Path("/workspace/downloads/phase4-webui-e2e")
VIEW_W, VIEW_H = 1500, 1000
DSF = 2

OLD_TABS = ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom")
ALL_TABS = OLD_TABS + ("bridge",)


# --------------------------------------------------------------------------- #
# Seeding: real build123d STEP + real ezdxf DXF into the real ProjectStore
# --------------------------------------------------------------------------- #
def seed_project(data_dir: Path) -> dict[str, Any]:
    from ais.config import load_settings  # noqa: F401  (import order avoids circular import)
    from ais.sandbox import SandboxConfig
    from ais.storage import ProjectStore

    import build123d as bd
    import ezdxf

    sb_root = data_dir / "_sandbox"
    sb_root.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig(wall_seconds=90.0, cpu_seconds=60, workdir_root=str(sb_root), nproc=4096)
    store = ProjectStore(data_dir)
    info: dict[str, Any] = {}

    pid = "proj-p4-bridge-plate"
    adir = data_dir / "_run-bridge-plate"
    adir.mkdir(parents=True, exist_ok=True)
    step_p = adir / "part.step"
    stl_p = adir / "part.stl"
    box = bd.Box(80, 50, 8)
    assert bd.export_step(box, str(step_p))
    assert bd.export_stl(box, str(stl_p))
    store.create_project("80×50×8 桥接示例块（Phase 4 Web UI E2E）", project_id=pid)
    store.save_version(
        pid,
        1,
        spec={
            "schema_version": "1.0",
            "part_type": "box",
            "title": "80×50×8 基准块",
            "summary": "80×50×8 mm 实心块，用于 Phase 4 CAD 桥接 dry-run 计划 / 脚本包示例",
            "parameters": [],
            "constraints": [],
            "features": [],
            "assumptions": [],
        },
        script="// 80×50×8 mm benchmark box (Phase 4 CAD bridge Web UI E2E fixture)\n",
        artifacts={"step": str(step_p), "stl": str(stl_p)},
        measure={"bbox_size": [80.0, 50.0, 8.0], "volume": 32000.0, "holes": []},
        checks=[],
        repair_log={"version": 1, "round": 0, "passed_after": 1, "rounds": []},
        version_meta={"version": 1, "status": "preview_ready", "outcome": "first_pass"},
    )
    store.update_project(pid, state="PREVIEW_READY", current_version=1, last_good_version=1)
    stored_step = store.artifact_path(pid, 1, "step")
    info[pid] = {"step": str(stored_step), "volume_mm3": 32000.0}

    # real DXF drawing via ezdxf (valid DXF R2010, SECTION header present)
    dxf_path = data_dir / "e2e_drawing.dxf"
    doc = ezdxf.new("R2010")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (80, 0), (80, 50), (0, 50)], close=True)
    msp.add_circle((40, 25), 8)
    msp.add_text("PART NO: P4-E2E", height=3.5).set_placement((2, 54))
    doc.saveas(str(dxf_path))
    assert dxf_path.is_file() and dxf_path.stat().st_size > 100
    info["dxf"] = str(dxf_path)

    return {"store_projects": info, "sandbox_config": cfg, "dxf_path": str(dxf_path), "step_path": str(stored_step)}


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(data_dir: Path, cfg: Any, port: int):
    import uvicorn

    from ais.server import create_app

    app = create_app(data_dir=data_dir, sandbox_config=cfg)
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


# --------------------------------------------------------------------------- #
# Browser helpers
# --------------------------------------------------------------------------- #
def png_size(path: Path) -> list[int]:
    raw = path.read_bytes()[:32]
    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", raw[16:24])
    return [w, h]


def shot_panel(page, section: str, path: Path) -> dict[str, Any]:
    """Resize viewport so the whole active panel is visible, then screenshot."""
    h = page.evaluate("(sel) => document.querySelector(sel).scrollHeight", section)
    vh = max(900, min(int(h) + 46 + 38 + 14, 3600))
    page.set_viewport_size({"width": VIEW_W, "height": vh})
    page.wait_for_timeout(300)
    h2 = page.evaluate("(sel) => document.querySelector(sel).scrollHeight", section)
    if h2 + 46 + 38 + 14 > vh:
        vh = min(int(h2) + 46 + 38 + 22, 4000)
        page.set_viewport_size({"width": VIEW_W, "height": vh})
        page.wait_for_timeout(300)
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
        for (const n of pageEl.querySelectorAll('table, .card, .kpi, .banner, .bridge-honest-banner, .bridge-target-card, .bridge-op-card, .code-preview')) {
          const r = n.getBoundingClientRect();
          if (r.width > 0 && (r.right > vw + 1 || r.left < -1)) {
            outOfView.push({tag: n.tagName, cls: String(n.className || ''), left: Math.round(r.left), right: Math.round(r.right)});
          }
        }
        return {docOverflow, pageOverflow, clipped, outOfView, vw};
      }""",
        section,
    )


def _http_json(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 (loopback only)
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    ap.add_argument("--data-dir", default=None, help="seeded data dir (default: fresh temp dir)")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="ais-p4-e2e-"))
    if args.data_dir and data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    report: dict[str, Any] = {
        "ok": False,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "out_dir": str(out_dir),
        "data_dir": str(data_dir),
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
        seed = seed_project(data_dir)
        report["seed"] = seed["store_projects"]
        report["seed_dxf"] = seed["dxf_path"]
        port = _free_port()
        server = start_server(data_dir, seed["sandbox_config"], port)
        base = f"http://127.0.0.1:{port}"
        report["base_url"] = base
        forbidden_paths = [str(data_dir), seed["step_path"], seed["dxf_path"], seed["store_projects"]["proj-p4-bridge-plate"]["step"]]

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
                lambda r: (bad_responses.append(f"{r.status} {r.url}"), report["console_errors"].append(f"HTTP {r.status} {r.url}"))
                if r.status >= 400
                else None,
            )
            report["_page"] = page

            page.goto(base + "/", wait_until="load")
            page.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=60000)
            page.wait_for_function(
                "() => document.getElementById('health-engine').textContent.indexOf('build123d') >= 0",
                timeout=30000,
            )
            page.wait_for_function(
                "() => { const s = document.getElementById('bridge-status-summary'); return s && (s.textContent.indexOf('不可用') >= 0 || s.textContent.indexOf('未连接') >= 0); }",
                timeout=30000,
            )
            page.wait_for_timeout(400)

            # ------------------------------------------------------------------ 0) old 6 tabs + workbench intact
            check("tabbar has at least 7 tabs (B8 added ⑧–⑪; old 7 kept)", page.locator("#tabbar .tab-btn").count() >= 7, page.locator("#tabbar .tab-btn").count())
            check("at least 7 tab pages present", page.locator("[data-tab-page]").count() >= 7)
            check("7th tab is ⑦ CAD 桥接", "CAD 桥接" in page.inner_text("#tabbar .tab-btn[data-tab='bridge']"))
            check(
                "workbench project list populated",
                page.locator("#project-list .project-item").count() >= 1,
                page.locator("#project-list .project-item").count(),
            )
            check("drawing intake section present", page.locator("#drawing-intake #drawing-form #drawing-file").count() == 1)
            check("bridge tab button exists", page.locator("#tabbar .tab-btn[data-tab='bridge']").count() == 1)
            for tab in OLD_TABS:
                page.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                page.wait_for_selector(f"#tab-{tab}:not(.hidden)", timeout=5000)
                check(f"old tab {tab} still switches", page.locator(f"#tab-{tab}").is_visible())
            page.click("#tabbar .tab-btn[data-tab='workbench']")
            page.wait_for_selector("#tab-workbench:not(.hidden)", timeout=5000)
            check("workbench still intact after old tab round-trip", page.locator("#drawing-intake").is_visible())

            # ------------------------------------------------------------------ 1) bridge status (unavailable, honest)
            page.click("#tabbar .tab-btn[data-tab='bridge']")
            page.wait_for_selector("#tab-bridge:not(.hidden)", timeout=5000)
            page.wait_for_timeout(300)

            status_calls = [u for u in requests if u.endswith("/api/v2/bridge/status")]
            check("GET /api/v2/bridge/status really called", len(status_calls) >= 1, len(status_calls))

            banner = page.locator("#bridge-honest-banner")
            check("honest banner always visible", banner.is_visible())
            banner_txt = banner.inner_text()
            check(
                "honest banner exact wording",
                "未连接本机 CAD（仅 dry-run 计划与脚本导出）· SolidWorks / AutoCAD 需 Windows 真机验证" in banner_txt,
                banner_txt,
            )
            banner_style = page.evaluate(
                """() => { const el = document.getElementById('bridge-honest-banner'); const cs = getComputedStyle(el);
                    return {borderLeftColor: cs.borderLeftColor, bg: cs.backgroundColor, borderLeftWidth: cs.borderLeftWidth}; }"""
            )
            report["key_values"]["banner_style"] = banner_style
            check("honest banner is red/amber (not green)", "242, 102, 107" in banner_style["borderLeftColor"], banner_style)

            summary_txt = page.inner_text("#bridge-status-summary")
            summary_cls = page.get_attribute("#bridge-status-summary", "class") or ""
            check("status summary shows 未连接 / 不可用", "未连接 / 不可用" in summary_txt, summary_txt)
            check("status summary uses off badge (not green)", "bridge-badge-off" in summary_cls and "pass" not in summary_cls, summary_cls)

            bridge_txt = page.inner_text("#tab-bridge")
            for bad in ("已连接", "已连上", "连接成功", "绿灯已亮"):
                check(f"bridge panel never claims {bad}", bad not in bridge_txt)
            check("no green .badge.pass in bridge tab", page.locator("#tab-bridge .badge.pass").count() == 0)
            check("no green bridge-badge-ok in bridge tab", page.locator("#tab-bridge .bridge-badge-ok").count() == 0)

            cards = page.locator("#bridge-targets .bridge-target-card")
            check("2 target cards rendered", cards.count() == 2, cards.count())
            card_info = page.evaluate(
                """() => Array.from(document.querySelectorAll('#bridge-targets .bridge-target-card')).map(c => ({
                    text: c.innerText,
                    badge: (c.querySelector('.bridge-badge-off') || {}).innerText || '',
                    badgeCls: (c.querySelector('.bridge-badge-off') || {}).className || '',
                    rows: Array.from(c.querySelectorAll('.kv .kk')).map((k, i) => [k.innerText, c.querySelectorAll('.kv .vv')[i].innerText]),
                    chips: Array.from(c.querySelectorAll('.reason-chip')).map(x => x.innerText),
                }))"""
            )
            sw_card = [c for c in card_info if "SldWorks.Application" in c["text"]][0]
            acad_card = [c for c in card_info if "AutoCAD.Application" in c["text"]][0]
            for label, card in (("solidworks", sw_card), ("autocad", acad_card)):
                check(f"{label} card badge 不可用 / 未连接", card["badge"].strip() == "不可用 / 未连接", card["badge"])
                check(f"{label} card badge is off style", "bridge-badge-off" in card["badgeCls"], card["badgeCls"])
                rows = {k: v for k, v in card["rows"]}
                check(f"{label} card available=false", rows.get("available") == "false", rows)
                check(f"{label} card execution_enabled=false", rows.get("execution_enabled") == "false", rows)
                check(f"{label} card agent_enabled=false", rows.get("agent_enabled") == "false", rows)
                check(f"{label} card requires_real_machine_verification=true", rows.get("requires_real_machine_verification") == "true", rows)
                check(f"{label} card reasons platform_not_windows", "platform_not_windows" in card["text"], card["text"])
                check(f"{label} card reasons pywin32_missing", "pywin32_missing" in card["text"], card["text"])
                check(f"{label} card reason chips present", "platform_not_windows" in card["chips"] and "pywin32_missing" in card["chips"], card["chips"])
                check(f"{label} card 不可用 / 未连接 text", "不可用 / 未连接" in card["text"])
            meta_txt = page.inner_text("#bridge-status-meta")
            for token in ("execution_enabled: false", "agent_enabled: false", "any_target_available: false", "agent.bind_host: 127.0.0.1", "requires_real_machine_verification: true"):
                check(f"status meta shows {token}", token in meta_txt, meta_txt)
            note_txt = page.inner_text("#bridge-status-note")
            check("status honesty_note shown", "不会假装" in note_txt, note_txt)

            exec_btn = page.locator("#bridge-exec-btn")
            check("execute button disabled by default", exec_btn.is_disabled())
            exec_title = page.get_attribute("#bridge-exec-btn", "title") or ""
            check("execute button tooltip explains BRIDGE_DISABLED", "BRIDGE_DISABLED" in exec_title, exec_title)
            check("visible BRIDGE_DISABLED explanation in panel", "BRIDGE_DISABLED" in bridge_txt and "503 BRIDGE_UNAVAILABLE" in bridge_txt)
            check("bundle button disabled before plan", page.locator("#bridge-bundle-btn").is_disabled())

            report["key_values"]["bridge_status"] = {
                "banner": banner_txt,
                "summary": summary_txt,
                "solidworks_card_rows": sw_card["rows"],
                "autocad_card_rows": acad_card["rows"],
                "solidworks_chips": sw_card["chips"],
                "autocad_chips": acad_card["chips"],
                "meta": meta_txt,
            }
            st_layout = layout_check(page, "#tab-bridge")
            check(
                "bridge status layout no overflow/clipping",
                st_layout["docOverflow"] <= 1 and st_layout["pageOverflow"] <= 1 and not st_layout["clipped"] and not st_layout["outOfView"],
                st_layout,
            )
            report["screenshots"]["01-bridge-status-unavailable"] = shot_panel(
                page, "#tab-bridge", out_dir / "01-bridge-status-unavailable.png"
            )

            # ------------------------------------------------------------------ 2) SolidWorks dry-run plan
            check("default target solidworks", page.input_value("#bridge-target") == "solidworks")
            page.select_option("#bridge-action", value="import_step")
            page.select_option("#bridge-source", value="version")
            proj_opts = page.evaluate("() => Array.from(document.querySelectorAll('#bridge-project option')).map(o => o.value)")
            check("bridge project version options populated", any("::1" in v for v in proj_opts), proj_opts)
            page.select_option("#bridge-project", value="proj-p4-bridge-plate::1")
            check("bundle button still disabled before plan run", page.locator("#bridge-bundle-btn").is_disabled())
            page.click("#bridge-plan-btn")
            page.wait_for_function(
                "() => document.getElementById('bridge-status-line').textContent.indexOf('完成：target=solidworks') >= 0",
                timeout=30000,
            )
            page.wait_for_selector("#bridge-result .bridge-op-card", timeout=5000)
            sw_plan_txt = page.inner_text("#bridge-result")
            check("sw plan shows dry-run banner", "dry-run 计划（executed=false · 未执行任何 CAD · 需真机验证）" in sw_plan_txt, sw_plan_txt[:400])
            check("sw plan shows executed false", "executed=false" in page.inner_text("#bridge-status-line"))
            check("sw plan shows machine_can_execute=false", "machine_can_execute=false" in sw_plan_txt)
            check("sw plan shows blocked_reasons platform_not_windows", "platform_not_windows" in sw_plan_txt)
            check("sw plan verification note 需本机 SolidWorks 真机验证", "需本机 SolidWorks 真机验证" in sw_plan_txt)
            check("sw plan op title Operation 1/1: import_step", "Operation 1/1: import_step" in sw_plan_txt)
            check("sw plan steps list rendered", page.locator("#bridge-result .bridge-steps li").count() >= 4)
            check("sw plan api_calls LoadFile4", "LoadFile4" in sw_plan_txt)
            sw_preview = page.inner_text("#bridge-script-preview")
            check("sw script preview has VBA marker", "REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION" in sw_preview, sw_preview[:200])
            check("sw script preview has SldWorks.Application", "SldWorks.Application" in sw_preview)
            check("sw script preview has LoadFile4 + SaveAs3", "LoadFile4" in sw_preview and "SaveAs3" in sw_preview)
            check("sw script preview embeds seeded STEP path", seed["step_path"] in sw_preview)
            check("sw plan has python details draft", "其他脚本草案：python" in sw_plan_txt)
            check("bundle button enabled after plan", not page.locator("#bridge-bundle-btn").is_disabled())
            check("no green badge after plan", page.locator("#tab-bridge .badge.pass").count() == 0)

            report["key_values"]["solidworks_plan"] = {
                "status_line": page.inner_text("#bridge-status-line"),
                "banner": sw_plan_txt[:400],
                "preview_head": sw_preview[:300],
                "operations": ["import_step"],
            }
            plan_layout = layout_check(page, "#tab-bridge")
            check(
                "bridge solidworks plan layout no overflow/clipping",
                plan_layout["docOverflow"] <= 1 and plan_layout["pageOverflow"] <= 1 and not plan_layout["clipped"] and not plan_layout["outOfView"],
                plan_layout,
            )
            report["screenshots"]["02-bridge-plan-solidworks"] = shot_panel(
                page, "#tab-bridge", out_dir / "02-bridge-plan-solidworks.png"
            )

            # ------------------------------------------------------------------ 3) SolidWorks bundle download (real browser download)
            with page.expect_download(timeout=30000) as dl_info:
                page.click("#bridge-bundle-btn")
            dl = dl_info.value
            check(
                "sw bundle suggested filename",
                dl.suggested_filename.startswith("bridge_bundle_solidworks_proj-p4-") or dl.suggested_filename.startswith("bridge_bundle_solidworks_"),
                dl.suggested_filename,
            )
            check("sw bundle filename ends .zip", dl.suggested_filename.endswith(".zip"), dl.suggested_filename)
            sw_zip_path = out_dir / "bridge_bundle_solidworks.zip"
            dl.save_as(str(sw_zip_path))
            page.wait_for_function(
                "() => document.getElementById('bridge-status-line').textContent.indexOf('已导出 dry-run 脚本包') >= 0",
                timeout=15000,
            )
            sw_zip = zipfile.ZipFile(io.BytesIO(sw_zip_path.read_bytes()))
            check("sw zip is valid", sw_zip.testzip() is None)
            sw_names = sw_zip.namelist()
            check("sw zip entries exact", sw_names == ["plan.txt", "solidworks_macro.bas", "solidworks_com.py", "README_BRIDGE.txt"], sw_names)
            sw_texts = {n: sw_zip.read(n).decode("utf-8") for n in sw_names}
            sw_bas = sw_texts["solidworks_macro.bas"]
            sw_py = sw_texts["solidworks_com.py"]
            sw_readme = sw_texts["README_BRIDGE.txt"]
            check("sw bas honest marker", "REQUIRES REAL SOLIDWORKS MACHINE VERIFICATION - NOT EXECUTED" in sw_bas)
            check("sw bas has Sub Op1_import_step_Main", "Sub Op1_import_step_Main()" in sw_bas and "LoadFile4" in sw_bas)
            check("sw bas uses <SOURCE_PATH> placeholder", "<SOURCE_PATH>" in sw_bas and "<OUTPUT_PATH>" in sw_bas)
            compile(sw_py, "solidworks_com.py", "exec")
            check("sw py compiles + Dispatch", "Dispatch('SldWorks.Application')" in sw_py and "def run_op1_import_step():" in sw_py)
            check("sw readme honest dry-run note", "dry-run 草案，需本机 SolidWorks 真机验证" in sw_readme, sw_readme[:200])
            check("sw plan.txt says executed: false", "executed: false" in sw_texts["plan.txt"])
            for name, txt in sw_texts.items():
                check(f"sw zip {name} leaks no local abs path", all(p not in txt for p in forbidden_paths), name)
                check(f"sw zip {name} never says executed: true", "executed: true" not in txt, name)
                check(f"sw zip {name} has no /workspace path", "/workspace" not in txt, name)
            notice_txt = page.inner_text("#bridge-notice")
            check("bundle notice shown with entries", "solidworks_macro.bas" in notice_txt and "solidworks_com.py" in notice_txt, notice_txt)
            report["zip_entries"]["solidworks"] = sw_names
            report["key_values"]["solidworks_bundle"] = {
                "path": str(sw_zip_path),
                "suggested_filename": dl.suggested_filename,
                "bytes": sw_zip_path.stat().st_size,
                "entries": sw_names,
                "status_line": page.inner_text("#bridge-status-line"),
            }

            # ------------------------------------------------------------------ 4) AutoCAD dry-run plan
            page.select_option("#bridge-target", value="autocad")
            page.wait_for_timeout(150)
            src_opts = page.evaluate("() => Array.from(document.querySelectorAll('#bridge-source option')).map(o => o.value)")
            act_opts = page.evaluate("() => Array.from(document.querySelectorAll('#bridge-action option')).map(o => o.value)")
            check("autocad forces drawing source", src_opts == ["drawing"], src_opts)
            check("autocad actions open_drawing/export_pdf", act_opts == ["open_drawing", "export_pdf"], act_opts)
            check("bridge path field visible for autocad", page.locator("#bridge-path-field").is_visible())
            check("bundle disabled after target switch until replan", page.locator("#bridge-bundle-btn").is_disabled())
            page.select_option("#bridge-action", value="export_pdf")
            page.fill("#bridge-path", seed["dxf_path"])
            page.click("#bridge-plan-btn")
            page.wait_for_function(
                "() => document.getElementById('bridge-status-line').textContent.indexOf('完成：target=autocad') >= 0",
                timeout=30000,
            )
            page.wait_for_selector("#bridge-result .bridge-op-card", timeout=5000)
            acad_plan_txt = page.inner_text("#bridge-result")
            acad_preview = page.inner_text("#bridge-script-preview")
            check("autocad plan shows dry-run banner", "dry-run 计划（executed=false · 未执行任何 CAD · 需真机验证）" in acad_plan_txt)
            check("autocad plan shows machine_can_execute=false", "machine_can_execute=false" in acad_plan_txt)
            check("autocad plan verification note 需本机 AutoCAD 真机验证", "需本机 AutoCAD 真机验证" in acad_plan_txt)
            check("autocad plan op title Operation 1/1: export_pdf", "Operation 1/1: export_pdf" in acad_plan_txt)
            check("autocad preview has autocad-scr marker", "REQUIRES REAL AUTOCAD MACHINE VERIFICATION" in acad_preview, acad_preview[:200])
            check("autocad preview has _.OPEN + seeded DXF path", '_.OPEN "' in acad_preview and seed["dxf_path"] in acad_preview)
            check("autocad preview has _.-PLOT + DWG To PDF.pc3", "_.-PLOT" in acad_preview and "DWG To PDF.pc3" in acad_preview)
            check("autocad plan commands shown", "commands: FILEDIA, _.OPEN, _.ZOOM, _.-PLOT" in acad_plan_txt or "_.-PLOT" in acad_plan_txt)
            check("autocad bundle button enabled", not page.locator("#bridge-bundle-btn").is_disabled())
            check("no green badge after autocad plan", page.locator("#tab-bridge .badge.pass").count() == 0)
            report["key_values"]["autocad_plan"] = {
                "status_line": page.inner_text("#bridge-status-line"),
                "preview_head": acad_preview[:400],
            }
            acad_layout = layout_check(page, "#tab-bridge")
            check(
                "bridge autocad plan layout no overflow/clipping",
                acad_layout["docOverflow"] <= 1 and acad_layout["pageOverflow"] <= 1 and not acad_layout["clipped"] and not acad_layout["outOfView"],
                acad_layout,
            )
            report["screenshots"]["03-bridge-plan-autocad"] = shot_panel(
                page, "#tab-bridge", out_dir / "03-bridge-plan-autocad.png"
            )

            # ------------------------------------------------------------------ 5) AutoCAD bundle download
            with page.expect_download(timeout=30000) as dl2_info:
                page.click("#bridge-bundle-btn")
            dl2 = dl2_info.value
            check("autocad bundle filename", dl2.suggested_filename.startswith("bridge_bundle_autocad_") and dl2.suggested_filename.endswith(".zip"), dl2.suggested_filename)
            acad_zip_path = out_dir / "bridge_bundle_autocad.zip"
            dl2.save_as(str(acad_zip_path))
            page.wait_for_function(
                "() => document.getElementById('bridge-status-line').textContent.indexOf('已导出 dry-run 脚本包') >= 0 && document.getElementById('bridge-status-line').textContent.indexOf('autocad_batch.scr') >= 0",
                timeout=15000,
            )
            acad_zip = zipfile.ZipFile(io.BytesIO(acad_zip_path.read_bytes()))
            check("autocad zip is valid", acad_zip.testzip() is None)
            acad_names = acad_zip.namelist()
            check("autocad zip entries exact", acad_names == ["plan.txt", "autocad_batch.scr", "README_BRIDGE.txt"], acad_names)
            acad_raw_scr = acad_zip.read("autocad_batch.scr")
            check("autocad .scr is pure ASCII bytes", acad_raw_scr.isascii())
            acad_scr = acad_raw_scr.decode("ascii")
            check("autocad .scr has honest marker", "REQUIRES REAL AUTOCAD MACHINE VERIFICATION" in acad_scr and "NOT EXECUTED" in acad_scr)
            check("autocad .scr uses <SOURCE_PATH> placeholder", '_.OPEN "<SOURCE_PATH>"' in acad_scr)
            check("autocad .scr has _.-PLOT + <OUTPUT_PATH>", "_.-PLOT" in acad_scr and '"<OUTPUT_PATH>"' in acad_scr)
            check("autocad .scr has FILEDIA 0/1", "FILEDIA 0" in acad_scr and acad_scr.rstrip().endswith("FILEDIA 1"))
            check("autocad .scr op block", "; --- Operation 1/1: export_pdf ---" in acad_scr)
            acad_texts = {n: acad_zip.read(n).decode("utf-8") for n in acad_names}
            check("autocad readme honest dry-run note", "dry-run 草案，需本机 AutoCAD 真机验证" in acad_texts["README_BRIDGE.txt"], acad_texts["README_BRIDGE.txt"][:200])
            check("autocad plan.txt says executed: false", "executed: false" in acad_texts["plan.txt"])
            for name, txt in acad_texts.items():
                check(f"autocad zip {name} leaks no local abs path", all(p not in txt for p in forbidden_paths), name)
                check(f"autocad zip {name} never says executed: true", "executed: true" not in txt, name)
                check(f"autocad zip {name} has no /workspace path", "/workspace" not in txt, name)
            report["zip_entries"]["autocad"] = acad_names
            report["key_values"]["autocad_bundle"] = {
                "path": str(acad_zip_path),
                "suggested_filename": dl2.suggested_filename,
                "bytes": acad_zip_path.stat().st_size,
                "entries": acad_names,
                "scr_ascii": True,
                "status_line": page.inner_text("#bridge-status-line"),
            }

            # ------------------------------------------------------------------ 6) API execute still fail-closed 403 (outside browser listeners)
            code, body = _http_json(base + "/api/v2/bridge/execute", {"target": "solidworks", "action": "import_step", "source_path": seed["step_path"]})
            check("API execute still 403 BRIDGE_DISABLED", code == 403 and body.get("error", {}).get("code") == "BRIDGE_DISABLED", {"code": code, "body": body})
            check("API execute executed=false (no fake success)", body.get("executed") is False and body.get("ok") is False, body)
            report["key_values"]["execute_403"] = {"http": code, "code": body.get("error", {}).get("code"), "executed": body.get("executed")}

            # ------------------------------------------------------------------ workbench back again
            page.click("#tabbar .tab-btn[data-tab='workbench']")
            page.wait_for_selector("#tab-workbench:not(.hidden)", timeout=5000)
            check(
                "workbench still intact after bridge round-trip",
                page.locator("#project-list .project-item").count() >= 1 and page.locator("#drawing-intake").is_visible(),
            )

            # ------------------------------------------------------------------ zero-error evidence
            external = [u for u in requests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            report.pop("_page", None)
            report.pop("_requests", None)
            report.pop("_failed_requests", None)
            report.pop("_bad_responses", None)
            report["failed_requests"] = failed_requests + bad_responses
            report["external_requests"] = external
            report["request_count"] = len(requests)
            report["api_requests_seen"] = [u.replace(base, "") for u in requests if "/api/" in u]
            check("0 console errors", not console_errors, console_errors)
            check("0 page errors", not page_errors, page_errors)
            check("0 failed requests", not (failed_requests or bad_responses), {"requestfailed": failed_requests, "bad_responses": bad_responses})
            check("0 external network requests", not external, external)

            ctx.close()

            # ------------------------------------------------------------------ mobile width 390px overflow check
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
            mpage = mctx.new_page()
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=60000)
            mpage.wait_for_function(
                "() => { const s = document.getElementById('bridge-status-summary'); return s && (s.textContent.indexOf('不可用') >= 0 || s.textContent.indexOf('未连接') >= 0); }",
                timeout=30000,
            )
            mobile_overflow: dict[str, Any] = {}
            for tab in ALL_TABS:
                mpage.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                mpage.wait_for_timeout(150)
                mobile_overflow[tab] = mpage.evaluate(
                    "(t) => { const p = document.querySelector(`[data-tab-page='${t}']`); return Math.max(p.scrollWidth - p.clientWidth, document.documentElement.scrollWidth - window.innerWidth); }",
                    tab,
                )
            report["mobile_overflow_px"] = mobile_overflow
            check("mobile 390px: no horizontal overflow on any of 7 tabs", all(v <= 1 for v in mobile_overflow.values()), mobile_overflow)
            check("mobile 390px: bridge honest banner visible", mpage.locator("#bridge-honest-banner").is_visible())
            mpage.screenshot(path=str(out_dir / "04-bridge-mobile-390.png"))
            report["screenshots"]["04-bridge-mobile-390"] = {
                "path": str(out_dir / "04-bridge-mobile-390.png"),
                "bytes": (out_dir / "04-bridge-mobile-390.png").stat().st_size,
                "pixels": png_size(out_dir / "04-bridge-mobile-390.png"),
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
                    "status_line": pg.evaluate("() => (document.getElementById('bridge-status-line') || {}).textContent || ''"),
                    "result_head": pg.evaluate("() => ((document.getElementById('bridge-result') || {}).innerText || '').slice(0, 800)"),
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
