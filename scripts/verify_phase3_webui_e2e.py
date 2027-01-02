#!/usr/bin/env python3
"""Phase 3 Web UI 收口——真实浏览器 E2E 验收 + 截图。

流程：
  1. 在临时目录里用真实 ``build123d`` 沙箱构建 P01（安装板）/ P02（L 支架）参考件与
     一个 40×30×10 mm 基准块，写进真实 ``ProjectStore``（part.step + part.stl + measure…）。
  2. 启动真实 FastAPI 应用（``ais.server.create_app``，uvicorn 绑定 127.0.0.1 随机端口）。
  3. Playwright 无头 Chromium（SwiftShader WebGL）逐一点通：
       * 原有「建模工作台」（项目列表 / 版本 / 3D 预览 / 工程图 → 3D 区未破坏）；
       * ② 工程顾问 / ③ 多方案对比 / ④ 装配干涉检查 / ⑤ 二维工程图 SVG / ⑥ BOM 物料清单；
    全程断言：0 console error、0 page error、0 失败请求（4xx/5xx 或 requestfailed）、
    0 外部网络请求；每个面板无横向溢出 / 无文本截断（overflow hidden 截断检查）。
  4. 高分辨率（deviceScaleFactor=2）截图保存到 ``--out-dir``（默认
    ``/workspace/downloads/phase3-webui-e2e/``）：
       00-workbench.png · 01-advisor.png · 02-compare.png · 03-interference.png
       · 04-drawing-svg.png · 05-bom.png
    并把全部断言证据 / 截图像素 / 关键真实数值写进 ``e2e-report.json``。

用法（必须用 aisvenv 解释器，Playwright 浏览器与 libs 用工作区已有的）：
    PLAYWRIGHT_BROWSERS_PATH=/workspace/.cache/ms-playwright \
    LD_LIBRARY_PATH=/workspace/.tools/pwlibs/usr/lib/x86_64-linux-gnu \
    /workspace/.scratch/aisvenv/bin/python scripts/verify_phase3_webui_e2e.py
"""

from __future__ import annotations

import argparse
import csv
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

DEFAULT_OUT = Path("/workspace/downloads/phase3-webui-e2e")
VIEW_W, VIEW_H = 1500, 1000
DSF = 2


# --------------------------------------------------------------------------- #
# Seeding: real build123d builds into the real ProjectStore
# --------------------------------------------------------------------------- #
def load_part(name: str) -> tuple[dict[str, Any], str]:
    spec = json.loads((REPO_ROOT / "tests" / "parts" / f"{name}.json").read_text(encoding="utf-8"))
    script = (REPO_ROOT / "tests" / "parts" / "scripts" / f"{name}.py").read_text(encoding="utf-8")
    return spec, script


def seed_project(data_dir: Path) -> dict[str, Any]:
    from ais.config import load_settings  # noqa: F401  (import order avoids circular import)
    from ais.pipeline import run_part
    from ais.sandbox import SandboxConfig
    from ais.storage import ProjectStore

    import build123d as bd

    sb_root = data_dir / "_sandbox"
    sb_root.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig(wall_seconds=90.0, cpu_seconds=60, workdir_root=str(sb_root), nproc=4096)
    store = ProjectStore(data_dir)
    info: dict[str, Any] = {}

    # P01 mounting plate + P02 L bracket via the real sandbox pipeline
    for name, pid, title in (
        ("P01", "proj-p01-mounting-plate", "安装板 P01（100×60×8）"),
        ("P02", "proj-p02-l-bracket", "L 支架 P02（80×50×60）"),
    ):
        spec, script = load_part(name)
        adir = data_dir / f"_run-{name}"
        adir.mkdir(parents=True, exist_ok=True)
        res = run_part(spec, script, artifact_dir=adir, sandbox_config=cfg)
        assert res.build.get("ok"), f"{name} build failed: {res.build}"
        store.create_project(title, project_id=pid)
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
        info[pid] = {"volume_mm3": (res.measurement or {}).get("volume"), "bbox": (res.measurement or {}).get("bbox_size")}

    # 40×30×10 mm bench block (40 mm long → +40.03 mm shift = 0.03 mm contact gap)
    pid = "proj-plate40"
    adir = data_dir / "_run-plate40"
    adir.mkdir(parents=True, exist_ok=True)
    step_p = adir / "part.step"
    stl_p = adir / "part.stl"
    box = bd.Box(40, 30, 10)
    assert bd.export_step(box, str(step_p))
    assert bd.export_stl(box, str(stl_p))
    store.create_project("40×30×10 基准块（干涉/接触示例）", project_id=pid)
    store.save_version(
        pid,
        1,
        spec={
            "schema_version": "1.0",
            "part_type": "box",
            "title": "40×30×10 基准块",
            "summary": "40×30×10 mm 实心块，用于装配干涉/接触容差示例（+40.03 mm → 0.03 mm 间隙）",
            "parameters": [],
            "constraints": [],
            "features": [],
            "assumptions": [],
        },
        script="// 40×30×10 mm benchmark box (Phase 3 Web UI E2E fixture)\n",
        artifacts={"step": str(step_p), "stl": str(stl_p)},
        measure={"bbox_size": [40.0, 30.0, 10.0], "volume": 12000.0, "holes": []},
        checks=[],
        repair_log={"version": 1, "round": 0, "passed_after": 1, "rounds": []},
        version_meta={"version": 1, "status": "preview_ready", "outcome": "first_pass"},
    )
    store.update_project(pid, state="PREVIEW_READY", current_version=1, last_good_version=1)
    info[pid] = {"volume_mm3": 12000.0, "bbox": [40.0, 30.0, 10.0]}

    return {"store_projects": info, "sandbox_config": cfg}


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
            if (cls.indexOf('project-title') < 0 && cls.indexOf('viewer-title') < 0 && cls.indexOf('param-name') < 0) {
              clipped.push({tag: n.tagName, cls: cls, text: (n.textContent || '').slice(0, 80)});
            }
          }
        }
        for (const n of pageEl.querySelectorAll('table, .card, .kpi, .banner, .part-row-card, .svg-host, .rank-card')) {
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
    ap.add_argument("--data-dir", default=None, help="seeded data dir (default: fresh temp dir)")
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="ais-p3-e2e-"))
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
        port = _free_port()
        server = start_server(data_dir, seed["sandbox_config"], port)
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
                lambda r: (bad_responses.append(f"{r.status} {r.url}"), report["console_errors"].append(f"HTTP {r.status} {r.url}")) if r.status >= 400 else None,
            )
            report["_page"] = page

            page.goto(base + "/", wait_until="load")
            page.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=60000)
            page.wait_for_function(
                "() => document.getElementById('health-engine').textContent.indexOf('build123d') >= 0",
                timeout=30000,
            )
            page.wait_for_timeout(400)

            # ------------------------------------------------------------------ 0) workbench intact
            check("tabbar has at least 6 tabs (Phase 4 added 7th bridge tab)", page.locator("#tabbar .tab-btn").count() >= 6)
            check(
                "workbench project list populated",
                page.locator("#project-list .project-item").count() >= 3,
                page.locator("#project-list .project-item").count(),
            )
            check("drawing intake section present", page.locator("#drawing-intake #drawing-form #drawing-file").count() == 1)
            check(
                "drawing file accept attr intact",
                "image/png" in (page.get_attribute("#drawing-file", "accept") or ""),
            )
            # select the P01 mounting plate project → version list + 3D stats + checks table
            page.locator("#project-list .project-item", has_text="安装板 P01").first.click()
            page.wait_for_function(
                "() => { const s = document.getElementById('viewport-stats'); return s && s.textContent.indexOf('三角面') >= 0; }",
                timeout=30000,
            )
            page.wait_for_timeout(400)
            wtxt = page.inner_text("#tab-workbench")
            check("workbench viewer loaded v1 STL stats", "三角面" in wtxt and "bbox 100 × 60 × 8 mm" in wtxt, wtxt[:400])
            check("workbench checks table rendered", page.locator("#checks-table table.checks tr.check-row").count() >= 4)
            check("workbench viewer title shows v1", "3D 预览 — v1" in page.inner_text("#viewer-title"))
            check("workbench download links present", page.locator("#download-links a.dl-btn").count() == 2)
            wb_layout = layout_check(page, "#tab-workbench")
            check("workbench no horizontal overflow", wb_layout["docOverflow"] <= 1, wb_layout)
            report["screenshots"]["00-workbench"] = shot_panel(page, "#tab-workbench", out_dir / "00-workbench.png")

            # ------------------------------------------------------------------ 1) advisor
            page.click("#tabbar .tab-btn[data-tab='advisor']")
            page.wait_for_selector("#tab-advisor:not(.hidden)", timeout=5000)
            page.select_option("#adv-project", value="proj-p01-mounting-plate::1")
            page.select_option("#adv-material", value="aluminum_6061_t6")
            page.select_option("#adv-process", value="auto")
            page.click("#adv-run")
            try:
                page.wait_for_selector("#adv-result table.data", timeout=90000)
            except Exception:
                report["debug_advisor"] = {
                    "status": page.inner_text("#adv-status"),
                    "result": page.inner_text("#adv-result")[:800],
                    "api_requests": [u for u in requests if "/api/" in u],
                    "console": list(console_errors),
                    "pageerrors": list(page_errors),
                }
                raise
            page.wait_for_function("() => document.getElementById('adv-status').textContent.indexOf('完成') >= 0", timeout=30000)
            adv_txt = page.inner_text("#tab-advisor")
            check("advisor volume 46923.54 mm³ shown", "46923.54 mm³" in adv_txt, adv_txt[:600])
            check("advisor surface area 14825.398 mm² shown", "14825.398 mm²" in adv_txt)
            check("advisor typical mass 126.694 g shown", "126.694 g" in adv_txt)
            check("advisor mass range 125.76–128.10 g shown", "125.76" in adv_txt and "128.10" in adv_txt)
            check("advisor density range 2.68–2.73 shown", "2.68" in adv_txt and "2.73" in adv_txt)
            check("advisor center of mass [0, 0, 4] shown", "[0, 0, 4] mm" in adv_txt)
            check("advisor material name shown", "6061-T6 铝合金" in adv_txt)
            check("advisor unavailable items listed", all(k in adv_txt for k in ("fea_stress", "interference_check", "cost_estimate")))
            check("advisor forces honest placeholder (no fake 0)", adv_txt.count("—（不编 0）") >= 3, adv_txt.count("—（不编 0）"))
            adv_rows = page.evaluate(
                """() => Array.from(document.querySelectorAll('#adv-result table.data tbody tr')).map(tr => ({
                    id: tr.children[0] ? tr.children[0].innerText.trim() : '',
                    status: tr.children[2] ? tr.children[2].innerText.trim() : '',
                    value: tr.children[3] ? tr.children[3].innerText.trim() : '',
                }))"""
            )
            unavail = [r for r in adv_rows if "unavailable" in r["status"]]
            check("advisor 3 unavailable rows", len(unavail) == 3, unavail)
            check("advisor unavailable values never fabricated", all(r["value"] == "—（不编 0）" for r in unavail), unavail)
            report["key_values"]["advisor"] = {
                "volume_mm3": "46923.54",
                "surface_area_mm2": "14825.398",
                "mass_g": "126.694",
                "mass_range_g": "125.76–128.10",
                "density_range": "[2.68, 2.73]",
                "unavailable_items": [r["id"] for r in unavail],
                "rows": adv_rows,
            }
            adv_layout = layout_check(page, "#tab-advisor")
            check("advisor layout no overflow/clipping", adv_layout["docOverflow"] <= 1 and adv_layout["pageOverflow"] <= 1 and not adv_layout["clipped"] and not adv_layout["outOfView"], adv_layout)
            report["screenshots"]["01-advisor"] = shot_panel(page, "#tab-advisor", out_dir / "01-advisor.png")

            # ------------------------------------------------------------------ 2) compare
            page.click("#tabbar .tab-btn[data-tab='compare']")
            page.wait_for_selector("#tab-compare:not(.hidden)", timeout=5000)
            page.select_option("#cmp-family", value="l_bracket")
            page.wait_for_function("() => document.querySelectorAll('#cmp-variants input[type=checkbox]').length === 2", timeout=10000)
            page.select_option("#cmp-goal", value="balanced")
            page.select_option("#cmp-material", value="")
            page.click("#cmp-run")
            page.wait_for_selector("#cmp-result .rank-card", timeout=300000)
            page.wait_for_function("() => document.getElementById('cmp-status').textContent.indexOf('完成') >= 0", timeout=30000)
            cmp_txt = page.inner_text("#tab-compare")
            check("compare l_bracket_plain score 56.59 shown", "56.59" in cmp_txt, cmp_txt[:500])
            check("compare l_bracket_gusset score 55.73 shown", "55.73" in cmp_txt)
            check("compare coverage 8/11 shown", "8/11" in cmp_txt)
            check("compare excluded unavailable explanation shown", "不计 0 分" in cmp_txt and "从分母排除" in cmp_txt)
            check("compare honesty_note shown", "honesty_note" in cmp_txt and "绝不按 0 分计" in cmp_txt)
            check("compare anti-misread banner shown", "不能读作「带筋更差」" in cmp_txt)
            check("compare volume 64651.68 shown", "64651.68" in cmp_txt)
            check("compare volume 66526.68 shown", "66526.68" in cmp_txt)
            check("compare variant labels shown", "l_bracket_plain" in cmp_txt and "l_bracket_gusset" in cmp_txt)
            check("compare excluded items fea_stress listed", "fea_stress" in cmp_txt and "interference_check" in cmp_txt and "cost_estimate" in cmp_txt)
            cmp_rank = page.evaluate(
                """() => Array.from(document.querySelectorAll('#cmp-result .rank-card')).map(c => c.innerText)"""
            )
            report["key_values"]["compare"] = {
                "family": "l_bracket",
                "goal": "balanced",
                "ranking_cards": cmp_rank,
                "coverage": "8/11",
                "excluded": ["fea_stress", "interference_check", "cost_estimate"],
            }
            cmp_layout = layout_check(page, "#tab-compare")
            check("compare layout no overflow/clipping", cmp_layout["docOverflow"] <= 1 and cmp_layout["pageOverflow"] <= 1 and not cmp_layout["clipped"] and not cmp_layout["outOfView"], cmp_layout)
            report["screenshots"]["02-compare"] = shot_panel(page, "#tab-compare", out_dir / "02-compare.png")

            # ------------------------------------------------------------------ 3) interference
            page.click("#tabbar .tab-btn[data-tab='interference']")
            page.wait_for_selector("#tab-interference:not(.hidden)", timeout=5000)

            def itf_set_row(row_idx: int, field: str, value: str, event: str = "input") -> None:
                sel = f"#itf-parts .part-row-card[data-row='{row_idx}'] [data-f='{field}']"
                loc = page.locator(sel).first
                tag = loc.evaluate("e => e.tagName")
                if tag == "SELECT":
                    loc.select_option(value=value)
                else:
                    loc.fill(value)
                    if event == "change":
                        loc.dispatch_event("change")

            itf_set_row(0, "project", "proj-plate40")
            itf_set_row(0, "name", "A_base")
            itf_set_row(1, "project", "proj-plate40")
            itf_set_row(1, "name", "B_moved")
            # run 1: +35 mm → interference (5 mm penetration, 1500 mm³ overlap)
            itf_set_row(1, "tx", "35")
            page.click("#itf-run")
            page.wait_for_function("() => document.getElementById('itf-status').textContent.indexOf('result=interference') >= 0", timeout=90000)
            itf1 = page.inner_text("#itf-result")
            check("interference +35 detected (interference)", "interference · 穿透干涉" in itf1, itf1[:500])
            check("interference +35 penetration 5 mm", "5 mm" in itf1)
            check("interference +35 overlap volume 1500 mm³", "1500 mm³" in itf1)
            check("interference tolerance 0.05 banner present", "CONTACT_TOLERANCE_MM = 0.05 mm" in page.inner_text("#tab-interference"))

            # run 2: +40.03 mm → contact with raw 0.03 mm clearance (never clamped to 0)
            itf_set_row(1, "tx", "40.03")
            page.click("#itf-run")
            page.wait_for_function("() => document.getElementById('itf-status').textContent.indexOf('result=pass') >= 0", timeout=90000)
            itf2 = page.inner_text("#itf-result")
            check("interference +40.03 → contact", "contact · 贴合/容差内" in itf2, itf2[:500])
            check("interference +40.03 raw truth 0.03 mm shown", "0.03" in itf2 and "未钳 0" in itf2)
            check("interference +40.03 not clamped to 0", "原始真值 0.03 mm（在 0.05 mm 容差内，未钳 0）" in itf2)
            check("interference +40.03 contact_count 1", "contact" in page.evaluate("() => document.querySelectorAll('#itf-result .kpi')[2].innerText") and "1" in page.evaluate("() => document.querySelectorAll('#itf-result .kpi')[2].innerText"))
            pair_cells = page.evaluate(
                """() => Array.from(document.querySelectorAll('#itf-result table.data tbody tr')).slice(0,1).map(tr =>
                    Array.from(tr.children).map(td => td.innerText.trim()))"""
            )
            check("interference clearance cell starts with 0.03", pair_cells and pair_cells[0][7].split("\n")[0].strip() == "0.03", pair_cells)
            check("interference status cell contact", pair_cells and "contact" in pair_cells[0][4])
            report["key_values"]["interference"] = {
                "run_plus35": "interference · penetration 5 mm · overlap 1500 mm³",
                "run_plus40.03": pair_cells[0] if pair_cells else None,
                "contact_tolerance_mm": "0.05",
                "raw_min_clearance_mm": "0.03",
            }
            itf_layout = layout_check(page, "#tab-interference")
            check("interference layout no overflow/clipping", itf_layout["docOverflow"] <= 1 and itf_layout["pageOverflow"] <= 1 and not itf_layout["clipped"] and not itf_layout["outOfView"], itf_layout)
            report["screenshots"]["03-interference"] = shot_panel(page, "#tab-interference", out_dir / "03-interference.png")

            # ------------------------------------------------------------------ 4) drawing svg
            page.click("#tabbar .tab-btn[data-tab='drawing-svg']")
            page.wait_for_selector("#tab-drawing-svg:not(.hidden)", timeout=5000)
            page.select_option("#drw-project", value="proj-p01-mounting-plate::1")
            page.fill("#drw-part-name", "mounting_plate")
            page.select_option("#drw-material", value="aluminum_6061_t6")
            page.select_option("#drw-projection", value="third")
            page.select_option("#drw-scale", value="auto")
            page.click("#drw-run")
            page.wait_for_selector("#drw-svg-host svg", timeout=120000)
            page.wait_for_function("() => document.getElementById('drw-status').textContent.indexOf('完成') >= 0", timeout=30000)
            # efca194 polished the A3 drawing layout: "auto" scale now picks the largest
            # standard ISO/GB ratio whose views+labels+dims fit, which for P01 mounting_plate
            # is 3:2 (scale=1.5) instead of the pre-efca194 1:1, so the title block SCALE cell
            # (drawing_svg._scale_label) renders "3:2" (matches the meta check below).
            svg_info = page.evaluate(
                """() => {
                const svg = document.querySelector('#drw-svg-host svg');
                const t = svg.textContent || '';
                return {paths: svg.querySelectorAll('path').length, texts: svg.querySelectorAll('text').length,
                        hasThird: t.indexOf('Third-angle') >= 0, hasScale: t.indexOf('3:2') >= 0,
                        hasDim100: t.indexOf('100') >= 0, hasDim60: t.indexOf('60') >= 0, hasDim8: t.indexOf('8') >= 0};
              }"""
            )
            check("drawing inline svg has real paths", svg_info["paths"] > 10, svg_info)
            check("drawing svg title block third-angle", svg_info["hasThird"] and svg_info["hasScale"], svg_info)
            check("drawing svg dimension values 100/60/8", svg_info["hasDim100"] and svg_info["hasDim60"] and svg_info["hasDim8"], svg_info)
            drw_txt = page.inner_text("#tab-drawing-svg")
            check("drawing meta projection third-angle", "Third-angle (第三角法, ISO-E)" in drw_txt)
            check("drawing meta scale 3:2 auto", "3:2 (scale=1.5, source=auto)" in drw_txt)
            check("drawing meta visible 47 / hidden 29", "visible 47 · hidden 29" in drw_txt)
            check("drawing meta mass 126.694 g", "126.694 g" in drw_txt)
            check("drawing meta HLRBRep projection method", "HLRBRep" in drw_txt)
            check("drawing meta page A3 420×297", "420 × 297 mm" in drw_txt)
            check("drawing meta drawing number", "AIS-3D-0001" in drw_txt)

            # download SVG
            with page.expect_download(timeout=30000) as dl_info:
                page.click("#drw-download")
            dl = dl_info.value
            svg_dl = out_dir / "drawing-mounting_plate.svg"
            dl.save_as(str(svg_dl))
            svg_raw = svg_dl.read_bytes()
            check("downloaded SVG is real xml svg", svg_raw[:5] == b"<?xml" and b"<svg" in svg_raw[:400] and len(svg_raw) > 2000, len(svg_raw))
            check("downloaded SVG size > 2000 bytes", len(svg_raw) > 2000, len(svg_raw))

            # first-angle switch (projection option works) then back to third for screenshot
            page.select_option("#drw-projection", value="first")
            page.click("#drw-run")
            page.wait_for_function("() => document.getElementById('drw-meta').innerText.indexOf('First-angle (第一角法') >= 0", timeout=120000)
            fa_txt = page.inner_text("#drw-meta")
            check("drawing first-angle projection applied", "First-angle (第一角法" in fa_txt)
            page.select_option("#drw-projection", value="third")
            page.click("#drw-run")
            page.wait_for_function("() => document.getElementById('drw-meta').innerText.indexOf('Third-angle (第三角法') >= 0 && document.getElementById('drw-status').textContent.indexOf('完成') >= 0", timeout=120000)
            report["key_values"]["drawing_svg"] = {
                "projection": "Third-angle (第三角法, ISO-E)",
                "scale": "3:2 (auto)",
                "visible_edges": 47,
                "hidden_edges": 29,
                "mass_g": "126.694",
                "svg_paths": svg_info["paths"],
                "svg_texts": svg_info["texts"],
                "svg_bytes": len(svg_raw),
                "first_angle_switch_ok": True,
                "download_path": str(svg_dl),
            }
            drw_layout = layout_check(page, "#tab-drawing-svg")
            check("drawing layout no overflow/clipping", drw_layout["docOverflow"] <= 1 and drw_layout["pageOverflow"] <= 1 and not drw_layout["clipped"] and not drw_layout["outOfView"], drw_layout)
            report["screenshots"]["04-drawing-svg"] = shot_panel(page, "#tab-drawing-svg", out_dir / "04-drawing-svg.png")

            # ------------------------------------------------------------------ 5) bom
            page.click("#tabbar .tab-btn[data-tab='bom']")
            page.wait_for_selector("#tab-bom:not(.hidden)", timeout=5000)

            def bom_set(row_idx: int, field: str, value: str) -> None:
                loc = page.locator(f"#bom-parts .part-row-card[data-row='{row_idx}'] [data-f='{field}']").first
                tag = loc.evaluate("e => e.tagName")
                if tag == "SELECT":
                    loc.select_option(value=value)
                else:
                    loc.fill(value)

            bom_set(0, "name", "安装板")
            bom_set(0, "part_number", "P-100")
            bom_set(0, "project", "proj-p01-mounting-plate")
            bom_set(0, "material_id", "aluminum_6061_t6")
            bom_set(0, "quantity", "2")
            bom_set(0, "notes", "阳极氧化")

            bom_set(1, "name", "L 支架")
            bom_set(1, "part_number", "P-200")
            bom_set(1, "project", "proj-p02-l-bracket")
            bom_set(1, "material_id", "steel_304")
            bom_set(1, "quantity", "1")

            page.click("#bom-add-row")
            page.wait_for_function("() => document.querySelectorAll('#bom-parts .part-row-card').length === 3", timeout=5000)
            bom_set(2, "name", "缺材料件")
            bom_set(2, "part_number", "N-001")
            bom_set(2, "project", "proj-p01-mounting-plate")
            bom_set(2, "quantity", "1")
            # leave row 2 material empty (missing material_id → incomplete, mass must stay blank)

            page.click("#bom-run")
            page.wait_for_function("() => document.getElementById('bom-status').textContent.indexOf('完成') >= 0", timeout=120000)
            bom_txt = page.inner_text("#tab-bom")
            check("bom total mass 770.601 g shown", "770.601 g" in bom_txt, bom_txt[:700])
            check("bom range 762.259 – 776.649 g shown", "762.259 – 776.649 g" in bom_txt)
            check("bom incomplete_items_count 1 shown", "1" in page.evaluate("() => document.querySelectorAll('#bom-result .kpi')[3].innerText"))
            check("bom range envelope explanation shown", "包络极值" in bom_txt and "非统计置信区间" in bom_txt and "可能不在区间正中" in bom_txt)
            check("bom incomplete placeholder shown (no 0 g)", "—（留空，不编 0）" in bom_txt)
            bom_rows = page.evaluate(
                """() => Array.from(document.querySelectorAll('#bom-result table.data tbody tr')).map(tr =>
                    Array.from(tr.children).map(td => td.innerText.trim()))"""
            )
            check("bom has 3 rows", len(bom_rows) == 3, bom_rows)
            r100 = [r for r in bom_rows if r[1] == "P-100"][0]
            r200 = [r for r in bom_rows if r[1] == "P-200"][0]
            rn = [r for r in bom_rows if r[1] == "N-001"][0]
            check("bom P-100 qty 2 subtotal 253.387", r100[4] == "2" and r100[8] == "253.387", r100)
            check("bom P-200 subtotal 517.213", r200[8] == "517.213", r200)
            check("bom N-001 mass cells blank (not 0)", rn[7] == "—（留空，不编 0）" and rn[8] == "—（留空，不编 0）", rn)
            check("bom N-001 notes explain missing material_id", "material_id" in rn[12], rn[12])

            # export CSV (UTF-8 BOM)
            with page.expect_download(timeout=30000) as dl2_info:
                page.click("#bom-csv")
            dl2 = dl2_info.value
            csv_path = out_dir / "bom-sample.csv"
            dl2.save_as(str(csv_path))
            raw = csv_path.read_bytes()
            check("bom CSV starts with UTF-8 BOM EF BB BF", raw[:3] == b"\xef\xbb\xbf", list(raw[:6]))
            parsed = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
            header = parsed[0]
            check("bom CSV header has Part Number", "Part Number" in header, header)
            crow = {row[1]: row for row in parsed[1:-1] if len(row) > 1}
            check("bom CSV N-001 mass cells empty, status incomplete", crow["N-001"][9] == "" and crow["N-001"][10] == "" and crow["N-001"][13] == "incomplete", crow["N-001"])
            check("bom CSV total row is 770.6007", abs(float(parsed[-1][10]) - 770.6007) < 1e-6, parsed[-1][10])
            report["key_values"]["bom"] = {
                "total_mass_known_g": "770.6007 (shown 770.601 g)",
                "total_mass_range_known_g": "[762.2585, 776.6486] (shown 762.259 – 776.649 g)",
                "incomplete_items_count": 1,
                "P-100_subtotal_mass_g": r100[8],
                "P-200_subtotal_mass_g": r200[8],
                "N-001_unit_mass_cell": rn[7],
                "csv_bom_bytes": list(raw[:3]),
                "csv_path": str(csv_path),
            }
            bom_layout = layout_check(page, "#tab-bom")
            check("bom layout no overflow/clipping", bom_layout["docOverflow"] <= 1 and bom_layout["pageOverflow"] <= 1 and not bom_layout["clipped"] and not bom_layout["outOfView"], bom_layout)
            report["screenshots"]["05-bom"] = shot_panel(page, "#tab-bom", out_dir / "05-bom.png")

            # ------------------------------------------------------------------ workbench back again
            page.click("#tabbar .tab-btn[data-tab='workbench']")
            page.wait_for_selector("#tab-workbench:not(.hidden)", timeout=5000)
            check("workbench still intact after tab round-trip", "3D 预览 — v1" in page.inner_text("#viewer-title") and page.locator("#drawing-intake").is_visible())

            # ------------------------------------------------------------------ zero-error evidence
            external = [
                u for u in requests
                if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))
            ]
            report.pop("_page", None)
            report.pop("_requests", None)
            report.pop("_failed_requests", None)
            report.pop("_bad_responses", None)
            report["failed_requests"] = failed_requests + bad_responses
            report["external_requests"] = external
            report["request_count"] = len(requests)
            check("0 console errors", not console_errors, console_errors)
            check("0 page errors", not page_errors, page_errors)
            check("0 failed requests", not (failed_requests or bad_responses), {"requestfailed": failed_requests, "bad_responses": bad_responses})
            check("0 external network requests", not external, external)

            ctx.close()

            # ------------------------------------------------------------------ mobile width overflow check
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
            mpage = mctx.new_page()
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function("() => window.__AIS_PANELS_READY__ === true", timeout=60000)
            mobile_overflow: dict[str, Any] = {}
            for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom"):
                mpage.click(f"#tabbar .tab-btn[data-tab='{tab}']")
                mpage.wait_for_timeout(150)
                mobile_overflow[tab] = mpage.evaluate(
                    "(t) => { const p = document.querySelector(`[data-tab-page='${t}']`); return p.scrollWidth - p.clientWidth; }",
                    tab,
                )
            report["mobile_overflow_px"] = mobile_overflow
            check("mobile 390px: no horizontal overflow on any tab", all(v <= 1 for v in mobile_overflow.values()), mobile_overflow)
            mctx.close()
            browser.close()

        report["ok"] = all(c["ok"] for c in report["checks"])
        print("E2E OK" if report["ok"] else "E2E FAILED")
        print(f"checks: {sum(1 for c in report['checks'] if c['ok'])}/{len(report['checks'])} passed")
        print(f"requests: {report.get('request_count')} · console errors: {len(report['console_errors'])} · page errors: {len(report['page_errors'])} · failed requests: {len(report['failed_requests'])} · external: {len(report['external_requests'])}")
        for name, s in report["screenshots"].items():
            print(f"  screenshot {name}: {s['path']} ({s['pixels'][0]}×{s['pixels'][1]} px, {s['bytes']} bytes)")
        return 0 if report["ok"] else 1
    except Exception as exc:  # noqa: BLE001
        pg = report.pop("_page", None)
        if pg is not None:
            try:
                report["failure_snapshot"] = {
                    "active_tab": pg.evaluate("() => (document.querySelector('#tabbar .tab-btn.active') || {}).dataset ? document.querySelector('#tabbar .tab-btn.active').dataset.tab : null"),
                    "statuses": pg.evaluate("() => ['adv-status','cmp-status','itf-status','drw-status','bom-status'].map(id => (document.getElementById(id)||{}).textContent || '')"),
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
