#!/usr/bin/env python3
"""Verify the offline Web UI v2 demo bundle (HTTP + headless Chromium/Playwright).

Checks (all recorded into <bundle>/VERIFICATION.json):
  1. A temporary HTTP server bound to 127.0.0.1 serves index.html, app.js, styles.css,
     data/demo-data.json, all 10 drawing PNGs, both safe-gate PNGs, all 6 mesh JSONs,
     the vendored three.js files and MANIFEST.json — every one HTTP 200 with exact bytes.
  2. Headless Chromium (Playwright, SwiftShader WebGL) loads index.html and:
       * NO tab click, NO part click: all 4 ready=false cards AND every single
         open_questions string are already in the DOM and visible (initial load);
       * KPI strip shows 67/67 (100%), 10/10 (100%), 2/2 (100%) with N/A (0/0), 6 / 10, 6 / 6 (100%);
       * the 4-step pipeline flow is visible right under the KPI strip;
       * clicking each of the 6 ready=true parts loads its mesh, renders into the WebGL
         canvas (non-blank pixels), and shows bbox / volume / solid_count / C1–C4 PASS;
       * wireframe + color swatch + reset-view controls work;
       * 0 JS console errors, 0 uncaught page errors, 0 external network requests;
       * all <img> elements loaded with naturalWidth > 0;
       * mobile (390×844) has no horizontal overflow.
  3. Saves screenshots: overview.png, ready-3d.png, not-ready-openq.png,
     clarify-cards.png (landing section), clarify-empty.png, clarify-partial-refused.png,
     clarify-complete-3d.png, safegate.png, mobile.png into <bundle>/screenshots/.

Usage:
    /workspace/.tools/pwenv/bin/python scripts/verify_webui_v2_demo.py \
        --bundle /workspace/downloads/ais-web-ui-v2-demo
"""

from __future__ import annotations

import argparse
import datetime as _dt
import functools
import hashlib
import http.server
import io
import json
import os
import socketserver
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_BUNDLE = Path("/workspace/downloads/ais-web-ui-v2-demo")

# Headless Chromium in this sandbox needs the libs extracted to /workspace/.tools/pwlibs
# and the playwright browsers path. Set before importing/launching playwright.
_PW_LIBS = Path("/workspace/.tools/pwlibs/usr/lib/x86_64-linux-gnu")
_PW_BROWSERS = Path("/workspace/.cache/ms-playwright")
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_PW_BROWSERS))
if _PW_LIBS.is_dir():
    cur = os.environ.get("LD_LIBRARY_PATH", "")
    if str(_PW_LIBS) not in cur.split(":"):
        os.environ["LD_LIBRARY_PATH"] = str(_PW_LIBS) + ((":" + cur) if cur else "")


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
        pass


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_server(root: Path) -> tuple[_ThreadedHTTPServer, str, threading.Thread]:
    handler = functools.partial(_QuietHandler, directory=str(root))
    srv = _ThreadedHTTPServer(("127.0.0.1", 0), handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}", t


def http_get(base: str, path: str) -> tuple[int, bytes]:
    with urllib.request.urlopen(base + "/" + path.lstrip("/"), timeout=15) as r:
        return r.status, r.read()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def png_color_stats(png_bytes: bytes) -> dict[str, Any]:
    """Rough render check: count distinct colors and non-background fraction with PIL."""
    try:
        from PIL import Image

        img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        img = img.resize((min(img.width, 400), min(img.height, 300)))
        colors = img.getcolors(maxcolors=10_000_000) or []
        # ignore near-grayscale background; count pixels that are clearly colored
        colored = 0
        total = img.width * img.height
        for cnt, (r, g, b) in colors:
            if max(r, g, b) - min(r, g, b) > 28:
                colored += cnt
        return {"distinct_colors": len(colors), "colored_pixels_fraction": round(colored / max(total, 1), 4)}
    except Exception as exc:  # pragma: no cover
        return {"error": str(exc)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify the Web UI v2 demo bundle")
    ap.add_argument("--bundle", default=str(DEFAULT_BUNDLE))
    ap.add_argument("--no-browser", action="store_true", help="HTTP checks only")
    args = ap.parse_args(argv)

    bundle = Path(args.bundle).resolve()
    data_path = bundle / "data" / "demo-data.json"
    manifest_path = bundle / "MANIFEST.json"
    if not data_path.exists() or not manifest_path.exists():
        print(f"missing bundle files under {bundle}", file=sys.stderr)
        return 2
    data = json.loads(data_path.read_text(encoding="utf-8"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    report: dict[str, Any] = {
        "schema": "ais-webui-v2-demo-verification-v1",
        "verified_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bundle": str(bundle),
        "index_html_sha256": sha256_bytes((bundle / "index.html").read_bytes()),
        "manifest_sha256": sha256_bytes(manifest_path.read_bytes()),
        "http": {},
        "browser": {},
        "screenshots": {},
        "ok": False,
    }

    srv, base, _ = start_server(bundle)
    try:
        # ---------------- 1. HTTP 200 checks ----------------
        must = [
            "index.html",
            "app.js",
            "styles.css",
            "data/demo-data.json",
            "vendor/three/three.module.js",
            "vendor/three/three.core.js",
            "vendor/three/addons/controls/OrbitControls.js",
            "vendor/LICENSE",
            "vendor/VENDOR_MANIFEST.json",
            "MANIFEST.json",
        ]
        pngs = [p["png"] for p in data["parts"]] + [s["png"] for s in data["safe_gate"]["items"]]
        meshes = [p["mesh"]["file"] for p in data["parts"] if p.get("mesh")]
        clarify_mesh_files: list[str] = []
        for p in data["parts"]:
            cl = p.get("clarification")
            if not cl:
                continue
            for pre in cl.get("precomputed") or []:
                clarify_mesh_files.append(pre["mesh"]["file"])
        must += ["mode.json"] + pngs + meshes + clarify_mesh_files

        http_results: dict[str, Any] = {}
        all_200 = True
        for rel in must:
            try:
                status, body = http_get(base, rel)
            except Exception as exc:
                status, body = 0, b""
                http_results[rel] = {"status": 0, "error": str(exc)}
                all_200 = False
                continue
            disk = bundle / rel
            ok = status == 200 and body == disk.read_bytes()
            http_results[rel] = {"status": status, "bytes": len(body), "sha256": sha256_bytes(body), "matches_disk": ok}
            if not ok:
                all_200 = False
        report["http"] = {
            "base": base,
            "checked": len(must),
            "all_200_and_match_disk": all_200,
            "png_count": len(pngs),
            "mesh_count": len(meshes),
            "clarify_mesh_count": len(clarify_mesh_files),
            "results": http_results,
        }
        print(f"[http] {len(must)} routes checked (10+2 PNG, {len(meshes)} meshes, {len(clarify_mesh_files)} clarify meshes, vendor, mode.json) → all_ok={all_200}")
        if not all_200:
            print(json.dumps({k: v for k, v in http_results.items() if v.get("status") != 200 or not v.get("matches_disk")}, indent=1))

        # ---------------- 2. browser checks ----------------
        if not args.no_browser:
            from playwright.sync_api import sync_playwright

            shots_dir = bundle / "screenshots"
            shots_dir.mkdir(parents=True, exist_ok=True)

            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--use-gl=angle", "--use-angle=swiftshader", "--enable-unsafe-swiftshader"],
                )
                ctx = browser.new_context(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
                page = ctx.new_page()

                console_errors: list[str] = []
                page_errors: list[str] = []
                requests: list[str] = []
                responses: dict[str, int] = {}
                failed_requests: list[str] = []

                page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.on("request", lambda r: requests.append(r.url))
                page.on("response", lambda r: responses.__setitem__(r.url, r.status))
                page.on("requestfailed", lambda r: failed_requests.append(f"{r.url} :: {r.failure}"))

                page.goto(base + "/index.html", wait_until="load")
                page.wait_for_function("() => window.__demoDiag && window.__demoDiag.ready === true", timeout=30000)
                page.wait_for_timeout(600)

                # ---------- INITIAL LOAD (no clicks, no tab switches) ----------
                initial = page.evaluate(
                    """() => {
                        const cards = Array.from(document.querySelectorAll('.clarify-card'));
                        const oqEls = Array.from(document.querySelectorAll('.open-question'));
                        const vis = (el) => {
                            const r = el.getBoundingClientRect();
                            const cs = getComputedStyle(el);
                            return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none';
                        };
                        return {
                            activeTab: document.querySelector('.tab-btn.active')?.dataset.tab,
                            clarifyCards: cards.map(c => ({
                                id: c.dataset.clarifyPart,
                                visible: vis(c),
                                oqCount: c.querySelectorAll('.open-question').length,
                                oq: Array.from(c.querySelectorAll('.open-question')).map(e => ({
                                    text: e.querySelector('.oq-text')?.innerText || e.innerText,
                                    visible: vis(e),
                                })),
                            })),
                            allOpenQuestionEls: oqEls.length,
                            allOpenQuestionVisible: oqEls.every(vis),
                            metrics: Array.from(document.querySelectorAll('.metric')).map(m => ({
                                id: m.dataset.metric,
                                value: m.querySelector('.m-value')?.innerText,
                                sub: m.querySelector('.m-sub')?.innerText,
                                visible: vis(m),
                            })),
                            flowSteps: Array.from(document.querySelectorAll('#flow-strip .flow-step')).map(s => s.innerText),
                            flowVisible: vis(document.querySelector('#flow-strip')),
                            safegateBannerVisible: vis(document.querySelector('#safegate-banner')),
                            tabs: Array.from(document.querySelectorAll('.tab-btn')).map(b => ({ tab: b.dataset.tab, active: b.classList.contains('active') })),
                            imgs: Array.from(document.images).filter(i => i.getAttribute('src')).map(i => ({ src: i.getAttribute('src'), complete: i.complete, nw: i.naturalWidth })),
                            viewerTitle: document.querySelector('#viewer-title')?.innerText,
                            hud: document.querySelector('#viewer-hud')?.innerText,
                            selected: window.__demoDiag.selected,
                            diagErrors: window.__demoDiag.errors.slice(),
                            externalRequests: window.__demoDiag.externalRequests.slice(),
                            clarifyDiag: JSON.parse(JSON.stringify(window.__demoDiag.clarify || {})),
                            clarifyMode: JSON.parse(JSON.stringify(window.__demoDiag.liveMode || null)),
                            clarifyControls: Array.from(document.querySelectorAll('.clarify-card .cl-widget')).map(w => ({
                                part: w.dataset.clPart, control: w.dataset.clControl, kind: w.dataset.clKind,
                                radiosChecked: w.querySelectorAll('input.cl-radio:checked').length,
                                inputsFilled: Array.from(w.querySelectorAll('input.cl-num')).filter(i => i.value !== '').length,
                                checksChecked: w.querySelectorAll('input.cl-check:checked').length,
                            })),
                            clarifyCardStates: cards.map(c => c.querySelector('[data-cl-card-state]')?.getAttribute('data-cl-card-state') || null),
                            clarifyResetButtons: document.querySelectorAll('.clarify-card [data-cl-reset]').length,
                            clarifyMeshLoads: Object.keys(window.__demoDiag.meshLoads || {}).filter(k => k.startsWith('clarify:')).length,
                        };
                    }"""
                )

                expected_not_ready = [p for p in data["parts"] if not p["ready"]]
                not_ready_ok = len(initial["clarifyCards"]) == len(expected_not_ready) == 4
                oq_ok = True
                oq_detail: dict[str, Any] = {}
                for p in expected_not_ready:
                    card = next((c for c in initial["clarifyCards"] if c["id"] == p["id"]), None)
                    if card is None:
                        not_ready_ok = False
                        oq_ok = False
                        oq_detail[p["id"]] = {"error": "card missing on initial load"}
                        continue
                    want = list(p["open_questions"])
                    got = [q["text"].strip() for q in card["oq"]]
                    texts_match = got == [w.strip() for w in want]
                    all_vis = card["visible"] and all(q["visible"] for q in card["oq"])
                    oq_detail[p["id"]] = {
                        "card_visible_initial_load": card["visible"],
                        "expected_oq": len(want),
                        "rendered_oq": len(got),
                        "verbatim_match": texts_match,
                        "all_oq_visible_initial_load": all_vis,
                    }
                    if not (texts_match and all_vis and card["visible"]):
                        oq_ok = False
                        not_ready_ok = False

                metric_by_id = {m["id"]: m for m in initial["metrics"]}
                no_space = lambda s: str(s).replace(" ", "")
                metrics_ok = (
                    len(initial["metrics"]) == 5
                    and "67/67" in metric_by_id["l1"]["value"]
                    and "100%" in metric_by_id["l1"]["value"]
                    and "0 幻觉" in metric_by_id["l1"]["sub"]
                    and "10/10" in metric_by_id["l2"]["value"]
                    and "2/2" in metric_by_id["safe_gate"]["value"]
                    and "N/A (0/0)" in metric_by_id["safe_gate"]["sub"]
                    and no_space(metric_by_id["l3_ready"]["value"]) == "6/10"
                    and "6/6" in no_space(metric_by_id["l3_build"]["value"])
                    and "100%" in metric_by_id["l3_build"]["value"]
                    and all(m["visible"] for m in initial["metrics"])
                )

                flow_steps_ns = [no_space(s) for s in initial["flowSteps"]]
                flow_ok = (
                    initial["flowVisible"]
                    and len(initial["flowSteps"]) == 4
                    and "上传工程图PNG" in flow_steps_ns[0]
                    and "识图提尺寸" in flow_steps_ns[1]
                    and "67/67" in flow_steps_ns[1]
                    and "唯一性判定" in flow_steps_ns[2]
                    and "6可建模/4缺参数拒绝硬猜" in flow_steps_ns[2]
                    and "真build123d建模出3D" in flow_steps_ns[3]
                    and "6/6" in flow_steps_ns[3]
                )
                all_10_pngs_loaded = all(f"assets/{p['id']}.png" in {i["src"] for i in initial["imgs"] if i["nw"] > 0} for p in data["parts"])
                imgs_ok = len(initial["imgs"]) >= 17 and all(i["complete"] and i["nw"] > 0 for i in initial["imgs"]) and all_10_pngs_loaded
                bad_imgs = [i for i in initial["imgs"] if not (i["complete"] and i["nw"] > 0)]
                initial_tab_ok = initial["activeTab"] == "workbench"
                initial_selected_ok = initial["selected"] == "pub-dwg-01"

                # screenshot 1: overview (initial load, viewport 1440×1000)
                overview_path = shots_dir / "overview.png"
                page.screenshot(path=str(overview_path))

                # screenshot: landing clarify cards section (4 cards with open_questions verbatim)
                page.locator("#clarify-section").scroll_into_view_if_needed()
                page.wait_for_timeout(250)
                clarify_cards_path = shots_dir / "clarify-cards.png"
                page.locator("#clarify-section").screenshot(path=str(clarify_cards_path))
                # screenshot: clarify-empty.png — INITIAL load: 4 ready=false parts, 18 verbatim
                # open_questions + controls, ZERO pre-filled answers, NO 3D for these parts
                page.locator("#clarify-section").screenshot(path=str(shots_dir / "clarify-empty.png"))

                # ---------- click all 6 ready parts ----------
                ready_parts = [p for p in data["parts"] if p["ready"]]
                ready_results: dict[str, Any] = {}
                render_ok = True
                for p in ready_parts:
                    pid = p["id"]
                    page.evaluate("window.scrollTo(0, 0)")
                    page.locator(f'.part-item[data-part-id="{pid}"]').click()
                    page.wait_for_function(
                        "(id) => window.__demoDiag.meshLoads[id] && window.__demoDiag.meshLoads[id].status === 'ok' && window.__demoDiag.selected === id",
                        arg=pid,
                        timeout=20000,
                    )
                    page.wait_for_timeout(450)
                    st = page.evaluate(
                        """(id) => {
                            const hud = document.querySelector('#viewer-hud')?.innerText || '';
                            const insp = document.querySelector('#inspector')?.innerText || '';
                            const title = document.querySelector('#viewer-title')?.innerText || '';
                            const canvas = document.querySelector('#viewport');
                            const wrap = document.querySelector('#viewer-wrap');
                            return {
                                title, hud, selected: window.__demoDiag.selected,
                                wrapVisible: !wrap.hidden && wrap.getBoundingClientRect().width > 100,
                                canvasW: canvas.width, canvasH: canvas.height,
                                mesh: window.__demoDiag.meshLoads[id],
                                inspHasBbox: insp.includes('bbox'),
                                inspHasGates: insp.includes('C1') && insp.includes('C4'),
                                derivedRows: document.querySelectorAll('#inspector .derived-row').length,
                            };
                        }""",
                        pid,
                    )
                    # canvas pixel check: screenshot the viewport and count colored pixels
                    shot = page.locator("#viewport").screenshot()
                    stats = png_color_stats(shot)
                    colored_ok = stats.get("colored_pixels_fraction", 0) > 0.002 and stats.get("distinct_colors", 0) > 30
                    hud_ok = all(k in st["hud"] for k in ["bbox", "volume", "solid_count", "C1 ✓ PASS", "C2 ✓ PASS", "C3 ✓ PASS", "C4 ✓ PASS"])
                    bbox_ok = " × " in st["hud"]
                    ready_results[pid] = {
                        "mesh": st["mesh"],
                        "title": st["title"],
                        "hud": st["hud"],
                        "hud_ok": hud_ok,
                        "canvas_px": [st["canvasW"], st["canvasH"]],
                        "canvas_render": stats,
                        "rendered_ok": colored_ok,
                        "inspector_gates": st["inspHasGates"],
                        "derived_rows_rendered": st["derivedRows"],
                        "expected_derived": len(p["derived_items"]),
                        "derived_ok": st["derivedRows"] == len(p["derived_items"]),
                    }
                    if not (hud_ok and bbox_ok and colored_ok and st["inspHasGates"] and st["derivedRows"] == len(p["derived_items"])):
                        render_ok = False

                    if pid == "pub-dwg-03":
                        page.screenshot(path=str(shots_dir / "ready-3d.png"))

                # ---------- interaction checks on pub-dwg-03 ----------
                page.locator(f'.part-item[data-part-id="pub-dwg-03"]').click()
                page.wait_for_function("() => window.__demoDiag.selected === 'pub-dwg-03'", timeout=10000)
                page.wait_for_timeout(350)
                page.locator('#shade-seg .seg-btn[data-shade="wire"]').click()
                page.wait_for_timeout(250)
                wire_state = page.evaluate("() => window.__demo.getState().shade")
                wire_shot = page.locator("#viewport").screenshot()
                wire_stats = png_color_stats(wire_shot)
                page.locator('#shade-seg .seg-btn[data-shade="solid"]').click()
                page.locator('#swatches .swatch[data-swatch="2"]').click()
                page.wait_for_timeout(250)
                solid_state = page.evaluate("() => ({shade: window.__demo.getState().shade, color: window.__demo.getState().colorIndex})")
                color_shot = page.locator("#viewport").screenshot()
                color_stats = png_color_stats(color_shot)
                # reset view button (no error, state unchanged)
                page.locator("#btn-reset-view").click()
                page.wait_for_timeout(200)
                controls_ok = wire_state == "wire" and solid_state["shade"] == "solid" and solid_state["color"] == 2 and color_stats["distinct_colors"] > 30

                # ---------- click a ready=false card → clarify stage + original PNG ----------
                page.locator('[data-clarify-part="pub-dwg-09"] .btn').click()
                page.wait_for_function("() => window.__demoDiag.selected === 'pub-dwg-09'", timeout=10000)
                page.wait_for_timeout(500)
                clarify_stage = page.evaluate(
                    """() => {
                        const wrap = document.querySelector('#clarify-wrap');
                        const oq = Array.from(wrap.querySelectorAll('.open-question')).map(e => (e.querySelector('.oq-text')||e).innerText.trim());
                        const img = wrap.querySelector('img.drawing-img');
                        return {
                            visible: !wrap.hidden && wrap.getBoundingClientRect().width > 100,
                            oq,
                            imgSrc: img ? img.getAttribute('src') : null,
                            imgOk: img ? (img.complete && img.naturalWidth > 0) : false,
                            params: wrap.querySelectorAll('table.kv tr').length,
                            badge: wrap.querySelector('.badge.notready')?.innerText || '',
                        };
                    }"""
                )
                heat = next(p for p in data["parts"] if p["id"] == "pub-dwg-09")
                clarify_stage_ok = (
                    clarify_stage["visible"]
                    and clarify_stage["oq"] == [q.strip() for q in heat["open_questions"]]
                    and clarify_stage["imgOk"]
                    and clarify_stage["imgSrc"] == "assets/pub-dwg-09.png"
                    and "ready=false" in clarify_stage["badge"]
                )
                page.wait_for_timeout(400)
                page.screenshot(path=str(shots_dir / "not-ready-openq.png"))

                # ---------- INTERACTIVE CLARIFICATION LOOP ----------
                # (A) initial-load contract: zero pre-filled answers, all 18 verbatim questions, no 3D
                expected_clarify_parts = [p for p in data["parts"] if p.get("clarification")]
                expected_controls_total = sum(
                    len(p["clarification"]["schema"]["controls"]) for p in expected_clarify_parts
                )
                ctrl_initial = initial["clarifyControls"]
                zero_prefilled = all(
                    c["radiosChecked"] == 0 and c["inputsFilled"] == 0 and c["checksChecked"] == 0 for c in ctrl_initial
                )
                clarify_diag_ok = all(
                    (initial["clarifyDiag"].get(p["id"]) or {}).get("ready") is False
                    and (initial["clarifyDiag"].get(p["id"]) or {}).get("answered") == 0
                    and (initial["clarifyDiag"].get(p["id"]) or {}).get("status") == "unanswered"
                    for p in expected_clarify_parts
                )
                reset_labels = page.evaluate(
                    "() => Array.from(document.querySelectorAll('.clarify-card [data-cl-reset]')).map(b => b.innerText.trim())"
                )
                clarify_initial_ok = (
                    len(expected_clarify_parts) == 4
                    and expected_controls_total == 18
                    and sum(c["oqCount"] for c in initial["clarifyCards"]) == 18
                    and len(ctrl_initial) == expected_controls_total
                    and zero_prefilled
                    and clarify_diag_ok
                    and initial["clarifyResetButtons"] == 4
                    and reset_labels == ["重置为未确认（恢复 ready=false）"] * 4
                    and all(s != "ready" for s in initial["clarifyCardStates"])
                    and initial["clarifyMeshLoads"] == 0
                    and initial["clarifyMode"] is not None
                    and initial["clarifyMode"].get("available") is False
                )

                def _cl(scope, cid):
                    return page.locator(f'{scope} .cl-widget[data-cl-control="{cid}"]')

                def _choose(scope, cid, value):
                    _cl(scope, cid).locator(f'input.cl-radio[value="{value}"]').check()
                    page.wait_for_timeout(180)

                def _fill(scope, cid, values):
                    for k, v in values.items():
                        inp = _cl(scope, cid).locator(f'input.cl-num[data-cl-field="{k}"]')
                        inp.fill(str(v))
                        inp.press("Tab")
                        page.wait_for_timeout(200)

                def _wait_diag(pid, expr):
                    page.wait_for_function(
                        "(args) => { const d = window.__demoDiag.clarify[args.id]; return !!(d && ( " + expr + " )); }",
                        arg={"id": pid},
                        timeout=30000,
                    )

                # (B) PARTIAL refusal: answer ONLY 1 of 6 heat_sink questions -> stays ready=false
                _choose("#clarify-wrap", "q2_spacing_semantics", "pitch")
                _wait_diag("pub-dwg-09", "d.answered === 1 && d.remaining === 5 && d.ready === false && d.status === 'incomplete'")
                page.wait_for_timeout(250)
                partial = page.evaluate(
                    """() => {
                        const wrap = document.querySelector('#clarify-wrap');
                        const card = document.querySelector('.clarify-card[data-clarify-part="pub-dwg-09"]');
                        const status = card.querySelector('.cl-status');
                        return {
                            stageStatus: wrap.querySelector('.cl-status')?.getAttribute('data-cl-status'),
                            stageRemaining: Array.from(wrap.querySelectorAll('.cl-remain-list li')).map(e => e.innerText.trim()),
                            cardState: card.querySelector('[data-cl-card-state]')?.getAttribute('data-cl-card-state'),
                            cardStatus: status?.getAttribute('data-cl-status'),
                            cardRemainingCount: card.querySelectorAll('.cl-remain-list li').length,
                            cardRemaining: Array.from(card.querySelectorAll('.cl-remain-list li')).map(e => e.innerText.trim()),
                            cardHasReadyBadge: !!card.querySelector('.badge.ready'),
                            answeredMarks: card.querySelectorAll('.oq-item.answered').length,
                            answeredBadgeText: card.querySelector('.oq-item.answered .badge.usercl')?.innerText || '',
                            viewerHidden: document.querySelector('#viewer-wrap').hidden,
                            clarifyMeshLoads: Object.keys(window.__demoDiag.meshLoads || {}).filter(k => k.startsWith('clarify:')).length,
                            diagReady: window.__demoDiag.clarify['pub-dwg-09'].ready,
                        };
                    }"""
                )
                heat_q = [q.strip() for q in heat["open_questions"]]
                partial_ok = (
                    partial["stageStatus"] == "incomplete"
                    and partial["cardState"] == "incomplete"
                    and partial["cardStatus"] == "incomplete"
                    and partial["cardRemainingCount"] == 5
                    and partial["cardRemaining"] == [q for i, q in enumerate(heat_q) if i != 2]
                    and partial["stageRemaining"] == [q for i, q in enumerate(heat_q) if i != 2]
                    and partial["cardHasReadyBadge"] is False
                    and partial["answeredMarks"] == 1
                    and "人工确认 (user_clarification)" in partial["answeredBadgeText"]
                    and partial["viewerHidden"] is True
                    and partial["clarifyMeshLoads"] == 0
                    and partial["diagReady"] is False
                )
                page.locator('.clarify-card[data-clarify-part="pub-dwg-09"]').screenshot(
                    path=str(shots_dir / "clarify-partial-refused.png")
                )

                # (C) COMPLETE answers on pub-dwg-09 heat_sink (pitch) -> ready=true + real 3D
                _choose("#clarify-wrap", "q0_total_height", "includes_base")
                _wait_diag("pub-dwg-09", "d.answered === 2")
                _fill("#clarify-wrap", "q1_fin_count", {"fin_count": 5})
                _wait_diag("pub-dwg-09", "d.answered === 3")
                _choose("#clarify-wrap", "q3_centered", "centered")
                _wait_diag("pub-dwg-09", "d.answered === 4")
                _fill("#clarify-wrap", "q4_fin_length", {"fin_length": 60})
                _wait_diag("pub-dwg-09", "d.answered === 5")
                _choose("#clarify-wrap", "q5_orientation", "x_full_length_array_y")
                _wait_diag("pub-dwg-09", "d.ready === true && d.status === 'clarified_ready' && d.mode === 'offline-precomputed'")
                page.wait_for_function(
                    "() => { const m = window.__demoDiag.meshLoads['clarify:pub-dwg-09']; return !!(m && m.status === 'ok'); }",
                    timeout=20000,
                )
                page.wait_for_timeout(600)
                complete = page.evaluate(
                    """() => {
                        const card = document.querySelector('.clarify-card[data-clarify-part="pub-dwg-09"]');
                        const wrap = document.querySelector('#viewer-wrap');
                        const insp = document.querySelector('#inspector')?.innerText || '';
                        const hud = document.querySelector('#viewer-hud')?.innerText || '';
                        const cardText = card.innerText;
                        return {
                            selected: window.__demoDiag.selected,
                            viewerVisible: !wrap.hidden && wrap.getBoundingClientRect().width > 100,
                            viewerTitle: document.querySelector('#viewer-title')?.innerText,
                            hud,
                            cardState: card.querySelector('[data-cl-card-state]')?.getAttribute('data-cl-card-state'),
                            cardMode: card.querySelector('[data-cl-card-mode]')?.getAttribute('data-cl-card-mode'),
                            cardModeText: card.querySelector('[data-cl-card-mode]')?.innerText,
                            cardStatus: card.querySelector('.cl-status')?.getAttribute('data-cl-status'),
                            cardStatusMode: card.querySelector('.cl-status')?.getAttribute('data-cl-mode'),
                            cardHasOfflineBadge: cardText.includes('离线预计算真 build123d 网格'),
                            cardHasUserClarBadge: cardText.includes('人工确认 (user_clarification)'),
                            cardHasDrawingBadge: cardText.includes('图纸提取 (drawing)'),
                            cardProvRows: Array.from(card.querySelectorAll('.cl-prov tr[data-prov]')).map(r => ({name: r.children[0].innerText, prov: r.getAttribute('data-prov'), label: r.children[2].innerText.trim()})),
                            inspHasProv: insp.includes('参数来源 provenance') && insp.includes('人工确认 (user_clarification)') && insp.includes('图纸提取 (drawing)'),
                            inspHasGates: insp.includes('C1') && insp.includes('C4'),
                            inspHasBbox: insp.includes('bbox'),
                            mesh: window.__demoDiag.meshLoads['clarify:pub-dwg-09'],
                            cardResetEnabled: !card.querySelector('[data-cl-reset]').disabled,
                            answeredMarks: card.querySelectorAll('.oq-item.answered').length,
                            selectedBadge: window.__demoDiag.clarify['pub-dwg-09'],
                        };
                    }"""
                )
                complete_stats = png_color_stats(page.locator("#viewport").screenshot())
                prov_rows = {r["name"]: r for r in complete["cardProvRows"]}
                complete_ok = (
                    complete["selected"] == "pub-dwg-09"
                    and complete["viewerVisible"]
                    and complete["cardState"] == "ready"
                    and complete["cardMode"] == "offline-precomputed"
                    and complete["cardModeText"] == "离线预计算真 build123d 网格"
                    and complete["cardStatus"] == "ready"
                    and complete["cardStatusMode"] == "offline-precomputed"
                    and complete["cardHasOfflineBadge"]
                    and complete["cardHasUserClarBadge"]
                    and complete["cardHasDrawingBadge"]
                    and complete["inspHasProv"]
                    and complete["inspHasGates"]
                    and complete["inspHasBbox"]
                    and complete["mesh"]
                    and complete["mesh"].get("file") == "data/clarify/pub-dwg-09__pitch.json"
                    and "bbox 60 × 60 × 20" in complete["hud"]
                    and "27,000" in complete["hud"]
                    and "solid_count 1" in complete["hud"]
                    and "C1 ✓ PASS" in complete["hud"] and "C4 ✓ PASS" in complete["hud"]
                    and complete["cardResetEnabled"]
                    and complete["answeredMarks"] == 6
                    and prov_rows.get("fin_pitch", {}).get("prov") == "user_clarification"
                    and prov_rows.get("fin_pitch", {}).get("label") == "人工确认 (user_clarification)"
                    and prov_rows.get("fin_count", {}).get("prov") == "user_clarification"
                    and prov_rows.get("fin_length", {}).get("prov") == "user_clarification"
                    and prov_rows.get("length", {}).get("prov") == "drawing"
                    and prov_rows.get("length", {}).get("label") == "图纸提取 (drawing)"
                    and prov_rows.get("base_height", {}).get("prov") == "drawing"
                    and complete_stats.get("colored_pixels_fraction", 0) > 0.002
                    and complete_stats.get("distinct_colors", 0) > 30
                )
                # screenshot: clarify-complete-3d.png (real 3D mesh + bbox/volume/C1–C4 + provenance)
                page.evaluate("document.querySelector('#workbench').scrollIntoView({block:'start'})")
                page.wait_for_timeout(350)
                page.screenshot(path=str(shots_dir / "clarify-complete-3d.png"))

                # (D) reset -> honest empty state (ready=false), then GAP variant -> distinct mesh
                page.locator('.clarify-card[data-clarify-part="pub-dwg-09"] [data-cl-reset]').click()
                _wait_diag("pub-dwg-09", "d.ready === false && d.answered === 0 && d.status === 'unanswered'")
                page.wait_for_timeout(250)
                reset_state = page.evaluate(
                    """() => {
                        const card = document.querySelector('.clarify-card[data-clarify-part="pub-dwg-09"]');
                        const wrap = document.querySelector('#clarify-wrap');
                        return {
                            cardState: card.querySelector('[data-cl-card-state]')?.getAttribute('data-cl-card-state'),
                            cardProgress: card.querySelector('[data-cl-progress]')?.getAttribute('data-cl-progress'),
                            cardControlsFilled: Array.from(card.querySelectorAll('.cl-widget input')).filter(i => (i.type === 'checkbox' || i.type === 'radio') ? i.checked : i.value !== '').length,
                            stageVisible: !wrap.hidden,
                            stageQuestions: Array.from(wrap.querySelectorAll('.open-question .oq-text')).map(e => e.innerText.trim()),
                            viewerHidden: document.querySelector('#viewer-wrap').hidden,
                            resetDisabled: card.querySelector('[data-cl-reset]').disabled,
                        };
                    }"""
                )
                reset_ok = (
                    reset_state["cardState"] == "unanswered"
                    and reset_state["cardProgress"] == "0/6"
                    and reset_state["cardControlsFilled"] == 0
                    and reset_state["stageVisible"]
                    and reset_state["stageQuestions"] == heat_q
                    and reset_state["viewerHidden"]
                    and reset_state["resetDisabled"]
                )
                _choose("#clarify-wrap", "q0_total_height", "includes_base")
                _wait_diag("pub-dwg-09", "d.answered === 1")
                _fill("#clarify-wrap", "q1_fin_count", {"fin_count": 5})
                _wait_diag("pub-dwg-09", "d.answered === 2")
                _choose("#clarify-wrap", "q2_spacing_semantics", "gap")
                _wait_diag("pub-dwg-09", "d.answered === 3")
                _choose("#clarify-wrap", "q3_centered", "centered")
                _wait_diag("pub-dwg-09", "d.answered === 4")
                _fill("#clarify-wrap", "q4_fin_length", {"fin_length": 60})
                _wait_diag("pub-dwg-09", "d.answered === 5")
                _choose("#clarify-wrap", "q5_orientation", "x_full_length_array_y")
                _wait_diag("pub-dwg-09", "d.ready === true && d.mode === 'offline-precomputed'")
                page.wait_for_function(
                    "() => { const m = window.__demoDiag.meshLoads['clarify:pub-dwg-09']; return !!(m && m.status === 'ok' && m.file === 'data/clarify/pub-dwg-09__gap.json'); }",
                    timeout=20000,
                )
                page.wait_for_timeout(500)
                gap_state = page.evaluate(
                    """() => ({
                        file: window.__demoDiag.meshLoads['clarify:pub-dwg-09']?.file,
                        hud: document.querySelector('#viewer-hud')?.innerText || '',
                        prov: Array.from(document.querySelectorAll('.clarify-card[data-clarify-part="pub-dwg-09"] .cl-prov tr[data-prov]')).map(r => ({name: r.children[0].innerText, prov: r.getAttribute('data-prov'), value: r.children[1].innerText.trim()})),
                    })"""
                )
                gap_rows = {r["name"]: r for r in gap_state["prov"]}
                gap_ok = (
                    gap_state["file"] == "data/clarify/pub-dwg-09__gap.json"
                    and "27,000" in gap_state["hud"]
                    and "C1 ✓ PASS" in gap_state["hud"]
                    and gap_rows.get("fin_gap", {}).get("prov") == "user_clarification"
                    and gap_rows.get("fin_pitch", {}).get("prov") == "derived"
                    and "14" in gap_rows.get("fin_pitch", {}).get("value", "")
                )

                # (E) COMPLETE answers on pub-dwg-04 enclosure (open-top -> closed) -> real 3D
                ENC = '.clarify-card[data-clarify-part="pub-dwg-04"]'
                _choose(ENC, "q0_top_type", "open_top")
                _wait_diag("pub-dwg-04", "d.answered === 1")
                _fill(ENC, "q1_bottom_thickness", {"bottom_thickness": 3})
                _wait_diag("pub-dwg-04", "d.answered === 2")
                _choose(ENC, "q2_holes_face", "bottom_z")
                _wait_diag("pub-dwg-04", "d.answered === 3")
                _choose(ENC, "q3_cavity", "uniform_inset")
                _wait_diag("pub-dwg-04", "d.ready === true && d.status === 'clarified_ready' && d.mode === 'offline-precomputed'")
                page.wait_for_function(
                    "() => { const m = window.__demoDiag.meshLoads['clarify:pub-dwg-04']; return !!(m && m.status === 'ok' && m.file === 'data/clarify/pub-dwg-04__open_top.json'); }",
                    timeout=20000,
                )
                page.wait_for_timeout(600)
                enc_open = page.evaluate(
                    """() => ({
                        selected: window.__demoDiag.selected,
                        hud: document.querySelector('#viewer-hud')?.innerText || '',
                        viewerVisible: !document.querySelector('#viewer-wrap').hidden,
                        insp: document.querySelector('#inspector')?.innerText || '',
                        prov: Array.from(document.querySelectorAll('.clarify-card[data-clarify-part="pub-dwg-04"] .cl-prov tr[data-prov]')).map(r => ({name: r.children[0].innerText, prov: r.getAttribute('data-prov')})),
                    })"""
                )
                enc_open_stats = png_color_stats(page.locator("#viewport").screenshot())
                enc_prov = {r["name"]: r for r in enc_open["prov"]}
                enc_open_ok = bool(
                    enc_open["selected"] == "pub-dwg-04"
                    and enc_open["viewerVisible"]
                    and "bbox 120 × 80 × 40" in enc_open["hud"]
                    and "71,717.2" in enc_open["hud"]
                    and "solid_count 1" in enc_open["hud"]
                    and "C1 ✓ PASS" in enc_open["hud"] and "C4 ✓ PASS" in enc_open["hud"]
                    and enc_prov.get("bottom_thickness", {}).get("prov") == "user_clarification"
                    and enc_prov.get("top_thickness", {}).get("prov") == "user_clarification"
                    and enc_prov.get("length", {}).get("prov") == "drawing"
                    and enc_prov.get("wall_thickness", {}).get("prov") == "drawing"
                    and "人工确认 (user_clarification)" in enc_open["insp"]
                    and enc_open_stats.get("colored_pixels_fraction", 0) > 0.002
                )
                # switch enclosure to CLOSED -> distinct volume 97,025.20 + distinct mesh
                _choose(ENC, "q0_top_type", "closed")
                _wait_diag("pub-dwg-04", "d.ready === true && d.status === 'clarified_ready'")
                page.wait_for_function(
                    "() => { const m = window.__demoDiag.meshLoads['clarify:pub-dwg-04']; return !!(m && m.status === 'ok' && m.file === 'data/clarify/pub-dwg-04__closed.json'); }",
                    timeout=20000,
                )
                page.wait_for_timeout(500)
                enc_closed = page.evaluate(
                    """() => ({hud: document.querySelector('#viewer-hud')?.innerText || '', file: window.__demoDiag.meshLoads['clarify:pub-dwg-04']?.file})"""
                )
                enc_closed_ok = bool(
                    enc_closed["file"] == "data/clarify/pub-dwg-04__closed.json"
                    and "97,025.2" in enc_closed["hud"]
                    and "C1 ✓ PASS" in enc_closed["hud"]
                    and "C4 ✓ PASS" in enc_closed["hud"]
                )
                # reset enclosure -> honest empty state again
                page.locator(ENC + " [data-cl-reset]").click()
                _wait_diag("pub-dwg-04", "d.ready === false && d.answered === 0 && d.status === 'unanswered'")
                page.wait_for_timeout(200)
                enc_reset_ok = page.evaluate(
                    """() => {
                        const card = document.querySelector('.clarify-card[data-clarify-part="pub-dwg-04"]');
                        const wrap = document.querySelector('#clarify-wrap');
                        return card.querySelector('[data-cl-card-state]')?.getAttribute('data-cl-card-state') === 'unanswered'
                            && !wrap.hidden
                            && wrap.querySelectorAll('.open-question').length === 4
                            && document.querySelector('#viewer-wrap').hidden;
                    }"""
                )
                clarify_loop_report = {
                    "initial": {
                        "parts": len(expected_clarify_parts),
                        "controls": expected_controls_total,
                        "widgets": len(ctrl_initial),
                        "zero_prefilled": zero_prefilled,
                        "diag_ok": clarify_diag_ok,
                        "reset_buttons": initial["clarifyResetButtons"],
                        "reset_labels": reset_labels,
                        "card_states": initial["clarifyCardStates"],
                        "clarify_mesh_loads": initial["clarifyMeshLoads"],
                        "mode": initial["clarifyMode"],
                        "ok": clarify_initial_ok,
                    },
                    "partial_one_answer": {**partial, "ok": partial_ok},
                    "complete_heat_sink_pitch": {**complete, "canvas_render": complete_stats, "ok": complete_ok},
                    "reset_heat_sink": {**reset_state, "ok": reset_ok},
                    "complete_heat_sink_gap": {**gap_state, "ok": gap_ok},
                    "complete_enclosure_open_top": {**enc_open, "canvas_render": enc_open_stats, "ok": enc_open_ok},
                    "enclosure_closed": {**enc_closed, "ok": enc_closed_ok},
                    "reset_enclosure": {"ok": bool(enc_reset_ok)},
                }
                clarify_loop_ok = all(
                    [
                        clarify_initial_ok,
                        partial_ok,
                        complete_ok,
                        reset_ok,
                        gap_ok,
                        enc_open_ok,
                        enc_closed_ok,
                        bool(enc_reset_ok),
                    ]
                )

                # ---------- safe gate tab ----------
                page.locator('.tab-btn[data-tab="safegate"]').click()
                page.wait_for_timeout(300)
                safegate = page.evaluate(
                    """() => {
                        const cards = Array.from(document.querySelectorAll('.sg-card'));
                        return {
                            panelVisible: !document.querySelector('#tab-safegate').hidden,
                            cards: cards.map(c => ({
                                id: c.dataset.safegateId,
                                visible: c.getBoundingClientRect().width > 100,
                                oq: Array.from(c.querySelectorAll('.open-question')).map(e => (e.querySelector('.oq-text')||e).innerText.trim()),
                                text: c.innerText,
                            })),
                            gridOk: cards.length === 2,
                        };
                    }"""
                )
                sg_items = data["safe_gate"]["items"]
                safegate_ok = safegate["panelVisible"] and safegate["gridOk"] and all(
                    c["visible"] and c["oq"] == [q.strip() for q in s["open_questions"]]
                    and (s["dimension_count"] == 0 and "0 条" in c["text"] or s["dimension_count"] > 0 and "100" in c["text"])
                    for c, s in zip(safegate["cards"], sg_items)
                )
                page.screenshot(path=str(shots_dir / "safegate.png"))

                # ---------- about tab ----------
                page.locator('.tab-btn[data-tab="about"]').click()
                page.wait_for_timeout(250)
                about_ok = page.evaluate(
                    "() => !document.querySelector('#tab-about').hidden && document.querySelector('#about-panel').innerText.includes('ground_truth_dims.json') && document.querySelector('#about-panel').innerText.includes('67/67')"
                )
                page.locator('.tab-btn[data-tab="workbench"]').click()

                # ---------- external requests / errors ----------
                ext_reqs = [u for u in requests if not u.startswith(base + "/")]
                all_responses = dict(responses)
                bad_statuses = {u: s for u, s in all_responses.items() if s >= 400}
                diag_refresh = page.evaluate("() => { window.__demoDiag.refresh(); return {errors: window.__demoDiag.errors.slice(), external: window.__demoDiag.externalRequests.slice()}; }")
                console_ok = len(console_errors) == 0 and len(page_errors) == 0 and len(diag_refresh["errors"]) == 0
                no_external = len(ext_reqs) == 0 and len(diag_refresh["external"]) == 0
                no_http_err = len(bad_statuses) == 0 and len(failed_requests) == 0

                # ---------- mobile check ----------
                mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
                mpage = mctx.new_page()
                mobile_errors: list[str] = []
                mpage.on("pageerror", lambda e: mobile_errors.append(str(e)))
                mpage.goto(base + "/index.html", wait_until="load")
                mpage.wait_for_function("() => window.__demoDiag && window.__demoDiag.ready === true", timeout=30000)
                mpage.wait_for_timeout(500)
                mobile = mpage.evaluate(
                    """() => ({
                        scrollWidth: document.documentElement.scrollWidth,
                        innerWidth: window.innerWidth,
                        clarifyCards: document.querySelectorAll('.clarify-card').length,
                        clarifyVisible: Array.from(document.querySelectorAll('.clarify-card')).every(c => c.getBoundingClientRect().width > 100),
                        metrics: document.querySelectorAll('.metric').length,
                        overflowX: document.documentElement.scrollWidth - window.innerWidth,
                    })"""
                )
                mobile_ok = mobile["overflowX"] <= 1 and mobile["clarifyCards"] == 4 and mobile["clarifyVisible"] and not mobile_errors
                mpage.screenshot(path=str(shots_dir / "mobile.png"), full_page=False)
                mctx.close()

                # ---------- LIVE local sandbox mode (scripts/serve_webui_v2_demo.py) ----------
                live_report: dict[str, Any] = {"ok": False}
                lp = None
                try:
                    import socket as _socket
                    import subprocess as _subprocess
                    import time as _time

                    _sock = _socket.socket()
                    _sock.bind(("127.0.0.1", 0))
                    lport = _sock.getsockname()[1]
                    _sock.close()
                    lpred = Path(
                        "/workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json"
                    )
                    venv_py = Path(__file__).resolve().parents[1] / ".venv" / "bin" / "python"
                    lp = _subprocess.Popen(
                        [
                            str(venv_py),
                            str(Path(__file__).resolve().parent / "serve_webui_v2_demo.py"),
                            "--bundle",
                            str(bundle),
                            "--predictions",
                            str(lpred),
                            "--host",
                            "127.0.0.1",
                            "--port",
                            str(lport),
                        ],
                        stdout=_subprocess.DEVNULL,
                        stderr=_subprocess.DEVNULL,
                    )
                    lbase = f"http://127.0.0.1:{lport}"
                    try:
                        health = None
                        for _ in range(160):
                            try:
                                with urllib.request.urlopen(lbase + "/api/health", timeout=2) as r:
                                    health = json.loads(r.read().decode("utf-8"))
                                break
                            except Exception:
                                _time.sleep(0.25)
                        if health is None:
                            raise RuntimeError("live server did not become healthy")
                        lctx = browser.new_context(viewport={"width": 1440, "height": 1000}, device_scale_factor=1)
                        lpage = lctx.new_page()
                        lerrs: list[str] = []
                        lpage.on("pageerror", lambda e: lerrs.append(str(e)))
                        lpage.goto(lbase + "/index.html", wait_until="load")
                        lpage.wait_for_function("() => window.__demoDiag && window.__demoDiag.ready === true", timeout=30000)
                        lpage.wait_for_timeout(500)
                        lmode = lpage.evaluate(
                            """() => ({live: window.__demoDiag.liveMode, pill: document.querySelector('#offline-pill')?.innerText, note: document.querySelector('#clarify-mode-note')?.innerText})"""
                        )
                        L = '.clarify-card[data-clarify-part="pub-dwg-09"]'

                        def _lw(cid):
                            return lpage.locator(f'{L} .cl-widget[data-cl-control="{cid}"]')

                        # partial: 1 answer -> still ready=false
                        _lw("q2_spacing_semantics").locator('input.cl-radio[value="pitch"]').check()
                        lpage.wait_for_timeout(400)
                        lpartial = lpage.evaluate(
                            "() => JSON.parse(JSON.stringify(window.__demoDiag.clarify['pub-dwg-09']))"
                        )
                        # complete all 6 -> real live sandbox POST /api/clarify (build123d 0.15)
                        _lw("q0_total_height").locator('input.cl-radio[value="includes_base"]').check()
                        lpage.wait_for_timeout(350)
                        fin_inp = _lw("q1_fin_count").locator('input.cl-num[data-cl-field="fin_count"]')
                        fin_inp.fill("5")
                        fin_inp.press("Tab")
                        lpage.wait_for_timeout(350)
                        _lw("q3_centered").locator('input.cl-radio[value="centered"]').check()
                        lpage.wait_for_timeout(350)
                        len_inp = _lw("q4_fin_length").locator('input.cl-num[data-cl-field="fin_length"]')
                        len_inp.fill("60")
                        len_inp.press("Tab")
                        lpage.wait_for_timeout(350)
                        _lw("q5_orientation").locator('input.cl-radio[value="x_full_length_array_y"]').check()
                        lpage.wait_for_function(
                            "() => { const d = window.__demoDiag.clarify['pub-dwg-09']; return !!(d && d.ready === true && d.status === 'clarified_ready' && d.mode === 'live'); }",
                            timeout=90000,
                        )
                        lpage.wait_for_timeout(700)
                        lfin = lpage.evaluate(
                            """() => {
                                const card = document.querySelector('.clarify-card[data-clarify-part="pub-dwg-09"]');
                                return {
                                    selected: window.__demoDiag.selected,
                                    hud: document.querySelector('#viewer-hud')?.innerText || '',
                                    title: document.querySelector('#viewer-title')?.innerText || '',
                                    cardMode: card.querySelector('[data-cl-mesh-mode]')?.getAttribute('data-cl-mesh-mode'),
                                    cardModeText: card.querySelector('[data-cl-mesh-mode]')?.innerText,
                                    mesh: window.__demoDiag.meshLoads['clarify:pub-dwg-09'],
                                    viewerVisible: !document.querySelector('#viewer-wrap').hidden,
                                    inspProv: (document.querySelector('#inspector')?.innerText || '').includes('人工确认 (user_clarification)'),
                                    events: window.__demoDiag.clarifyEvents.slice(),
                                };
                            }"""
                        )
                        lstats = png_color_stats(lpage.locator("#viewport").screenshot())
                        live_report = {
                            "base": lbase,
                            "health": health,
                            "mode": lmode,
                            "partial": lpartial,
                            "final": lfin,
                            "canvas_render": lstats,
                            "page_errors": lerrs,
                            "ok": bool(
                                health.get("ok")
                                and health.get("mode") == "live"
                                and lmode["live"]
                                and lmode["live"].get("available") is True
                                and "本地实时沙箱" in (lmode.get("pill") or "")
                                and lpartial
                                and lpartial.get("answered") == 1
                                and lpartial.get("remaining") == 5
                                and lpartial.get("ready") is False
                                and lfin["selected"] == "pub-dwg-09"
                                and lfin["viewerVisible"]
                                and lfin["cardMode"] == "live"
                                and "本地实时沙箱" in (lfin["cardModeText"] or "")
                                and lfin["mesh"]
                                and lfin["mesh"].get("status") == "ok"
                                and lfin["mesh"].get("file") == "inline:/api/clarify"
                                and "bbox 60 × 60 × 20" in lfin["hud"]
                                and "27,000" in lfin["hud"]
                                and "C1 ✓ PASS" in lfin["hud"]
                                and "C4 ✓ PASS" in lfin["hud"]
                                and lfin["inspProv"]
                                and lstats.get("colored_pixels_fraction", 0) > 0.002
                                and lstats.get("distinct_colors", 0) > 30
                                and not lerrs
                            ),
                        }
                        lpage.wait_for_timeout(100)
                        lctx.close()
                    finally:
                        if lp is not None:
                            lp.terminate()
                            try:
                                lp.wait(timeout=5)
                            except Exception:
                                lp.kill()
                except Exception as exc:  # pragma: no cover - defensive
                    live_report = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

                browser.close()

            screenshot_info = {}
            for name in (
                "overview.png",
                "ready-3d.png",
                "not-ready-openq.png",
                "clarify-cards.png",
                "clarify-empty.png",
                "clarify-partial-refused.png",
                "clarify-complete-3d.png",
                "safegate.png",
                "mobile.png",
            ):
                f = shots_dir / name
                if f.exists():
                    screenshot_info[name] = {"path": f"file://{f}", "bytes": f.stat().st_size}
            report["screenshots"] = screenshot_info

            browser_report = {
                "initial_load": {
                    "activeTab": initial["activeTab"],
                    "initial_tab_ok": initial_tab_ok,
                    "initial_selected": initial["selected"],
                    "initial_selected_ok": initial_selected_ok,
                    "clarify_cards_count": len(initial["clarifyCards"]),
                    "not_ready_cards_ok": not_ready_ok,
                    "open_questions_ok_initial_load": oq_ok,
                    "open_questions_detail": oq_detail,
                    "total_open_question_elements_visible": initial["allOpenQuestionVisible"],
                    "metrics": initial["metrics"],
                    "metrics_ok": metrics_ok,
                    "flow_steps": initial["flowSteps"],
                    "flow_ok": flow_ok,
                    "safegate_banner_visible": initial["safegateBannerVisible"],
                    "images_count": len(initial["imgs"]),
                    "all_images_loaded": imgs_ok,
                    "bad_images": bad_imgs,
                    "all_10_pngs_present_and_loaded": all_10_pngs_loaded,
                },
                "ready_3d_parts": ready_results,
                "all_6_ready_3d_ok": render_ok and len(ready_results) == 6,
                "controls": {
                    "wireframe_state": wire_state,
                    "wireframe_canvas_stats": wire_stats,
                    "solid_color_state": solid_state,
                    "solid_color_canvas_stats": color_stats,
                    "controls_ok": controls_ok,
                },
                "clarify_stage_pub_dwg_09": clarify_stage,
                "clarify_stage_ok": clarify_stage_ok,
                "clarify_loop": clarify_loop_report,
                "clarify_loop_ok": clarify_loop_ok,
                "clarify_live_mode": live_report,
                "clarify_live_mode_ok": bool(live_report.get("ok")),
                "safegate_tab": {"ok": safegate_ok, "cards": [c["id"] for c in safegate["cards"]]},
                "about_tab_ok": about_ok,
                "console_errors": console_errors,
                "page_errors": page_errors,
                "diag_errors": diag_refresh["errors"],
                "external_requests": ext_reqs,
                "diag_external_requests": diag_refresh["external"],
                "bad_http_statuses": bad_statuses,
                "failed_requests": failed_requests,
                "total_requests": len(requests),
                "console_ok": console_ok,
                "no_external_requests": no_external,
                "no_http_errors": no_http_err,
                "mobile": mobile,
                "mobile_ok": mobile_ok,
                "mobile_errors": mobile_errors,
            }
            report["browser"] = browser_report

            checks = {
                "http_all_200": all_200,
                "initial_tab_ok": initial_tab_ok,
                "not_ready_4_cards_visible_initial_load": not_ready_ok,
                "all_open_questions_verbatim_visible_initial_load": oq_ok,
                "metrics_ok": metrics_ok,
                "flow_strip_ok": flow_ok,
                "all_images_loaded": imgs_ok,
                "all_6_ready_3d_ok": browser_report["all_6_ready_3d_ok"],
                "controls_ok": controls_ok,
                "clarify_stage_ok": clarify_stage_ok,
                "clarify_initial_zero_prefilled_no_3d_ok": clarify_initial_ok,
                "clarify_partial_one_answer_refused_ok": partial_ok,
                "clarify_complete_heat_sink_pitch_3d_ok": complete_ok,
                "clarify_reset_ok": reset_ok,
                "clarify_complete_heat_sink_gap_3d_ok": gap_ok,
                "clarify_complete_enclosure_open_top_3d_ok": enc_open_ok,
                "clarify_enclosure_closed_ok": enc_closed_ok,
                "clarify_enclosure_reset_ok": bool(enc_reset_ok),
                "clarify_live_mode_ok": bool(live_report.get("ok")),
                "safegate_tab_ok": safegate_ok,
                "about_tab_ok": about_ok,
                "console_ok": console_ok,
                "no_external_requests": no_external,
                "no_http_errors": no_http_err,
                "mobile_ok": mobile_ok,
            }
        else:
            checks = {"http_all_200": all_200}

        report["checks"] = checks
        report["ok"] = all(bool(v) for v in checks.values())
        (bundle / "VERIFICATION.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

        print("[checks]")
        for k, v in checks.items():
            print(f"  {'PASS' if v else 'FAIL'}  {k}")
        print(f"[result] ok={report['ok']} → {bundle / 'VERIFICATION.json'}")
        if report.get("screenshots"):
            for name, info in report["screenshots"].items():
                print(f"  screenshot {name}: {info['bytes']} bytes → {info['path']}")
        return 0 if report["ok"] else 1
    finally:
        srv.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
