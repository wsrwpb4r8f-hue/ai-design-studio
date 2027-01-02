#!/usr/bin/env python3
"""D1 — 3D 查看器补齐（模块 F）真无头 Chromium E2E 验收 + 高清截图。

流程：
  1. 在临时目录里启动真实 FastAPI 应用（``ais.server.create_app``，uvicorn 绑定
     127.0.0.1 随机端口，零真实 Key、零外部网络、零后端改动）。
  2. Playwright 无头 Chromium（deviceScaleFactor=2）打开工作台：页面默认自动载入内置多零件
     装配演示（11 零件 / 3 组 / 1716 三角面，纯原生 Canvas 2D 软光栅渲染器），逐项真交互并断言：
       * 默认实体视图 + 左侧「显示模式 / 剖切 / 测量 / 材质 / 灯光」工具栏 + 装配分组树 + 零件属性；
       * 剖切：X / Y / Z 轴切换、滑块拖动、反转方向、关闭；调用真实读数字符串（断面环数 / 断面积），
         在剖切断面采样剖面线的暖色填充像素（证明确实画出断面而不是整块消失）；
       * 线框：实体 / 线框 / 实体+边线 三模式切换（像素哈希两两不同 + 目标像素数变化），旧「线框」按钮同步；
       * 测量：预设整体包围盒 X=200.00 / Z=98.00 / 对角线=257.88 mm、未选中零件的预设提示、
         画布两点自由拾取（射线命中表面 + 顶点吸附，读数 = 真实 mm 值 + ΔX/ΔY/ΔZ + P1/P2 坐标）、清除；
       * 材质 / 颜色：铝合金 → 黄铜（像素由冷灰变金色）、不锈钢轴 → PLA 塑料（橙）、
         自定义 HEX #ff5c8a（零件属性显示「自定义色」+ 像素变粉）、非法 HEX 提示；
       * 灯光：工作室 / 柔和 / 高对比预设读数与亮度差、主光 / 补光 / 环境光滑块实时生效并自动切「自定义」；
       * 分组与选择：列表点选 + 画布射线拾取（点中螺栓头 → 选中 bolt_1）、属性面板真实包围盒 / 体积 / 面积、
         组级隐藏（紧固件 4 螺栓全消失 + 像素变化）、隔离组、显示全部、展开折叠、零件级显示隐藏、空白处取消选择；
       * 模型来源：GLB（仓库 demos/phase2c_assembly/demo.glb 4 节点 → 4 零件 3 组 + 剖切断面）、
         OBJ（2 个 o 对象 → 2 零件 2 组）、ASCII STL（四面体 4 面）；「载入装配演示」恢复 11 零件演示；
       * 中英文切换（EN 下查看器标签 / 分组按钮 / 测量预设 / 标题全部翻译，切回 ZH 恢复）。
    全程断言：0 console error、0 page error、0 失败请求（4xx/5xx 或 requestfailed）、0 外部网络请求。
  3. 高分辨率截图保存到 ``--out-dir``（默认 <workspace>/downloads/d1-viewer-e2e/）：
       01-viewer-default-solid.png · 02-viewer-section-cut.png · 03-viewer-wireframe-and-measure.png
       · 04-viewer-material-and-light.png · 05-viewer-part-selected.png · 06-viewer-mobile-390.png
     并把全部断言证据 / 截图像素 / 真实数值写进 ``e2e-report.json``。
  4. 390px 移动宽：文档级 + 查看器各部件 0 px 横向溢出、四个工具面板逐个切换 0 溢出、画布尺寸可用、
     移动宽剖切交互可用，并整列截取中心栏（工具栏 + 侧栏 + 画布 + dock）。

用法（必须用仓库同级的 aisvenv 解释器；Playwright 浏览器与 libs 用工作区已有的）：
    aisvenv/bin/python scripts/verify_d1_viewer_e2e.py --out-dir <downloads>/d1-viewer-e2e
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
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

DEFAULT_OUT = _WS / "downloads" / "d1-viewer-e2e"
VIEW_W, VIEW_H = 1500, 1000
DSF = 2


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


def canvas_stats(page) -> dict[str, Any]:
    """Sample the 2D canvas bitmap (every 41st pixel): object pixel count, luminance stats, FNV hash."""
    return page.evaluate(
        """() => {
        const c = document.getElementById('viewport');
        const ctx = c.getContext('2d');
        const img = ctx.getImageData(0, 0, c.width, c.height).data;
        let n = 0, sum = 0, sum2 = 0, sr = 0, sg = 0, sb = 0, hash = 2166136261, allSum = 0, allCount = 0;
        const step = 4 * 41;
        for (let i = 0; i + 2 < img.length; i += step) {
          const r = img[i], g = img[i + 1], b = img[i + 2];
          const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
          allSum += lum; allCount++;
          if (lum > 46) { n++; sum += lum; sum2 += lum * lum; sr += r; sg += g; sb += b; }
          hash ^= (r << 16) ^ (g << 8) ^ b;
          hash = Math.imul(hash, 16777619) >>> 0;
        }
        const mean = n ? sum / n : 0;
        const variance = n ? sum2 / n - mean * mean : 0;
        return {
          pixels: Math.floor(img.length / step), objPixels: n,
          meanLum: Math.round(mean * 10) / 10, stdLum: Math.round(Math.sqrt(Math.max(0, variance)) * 10) / 10,
          allLum: allCount ? Math.round((allSum / allCount) * 10) / 10 : 0,
          meanR: n ? Math.round(sr / n) : 0, meanG: n ? Math.round(sg / n) : 0, meanB: n ? Math.round(sb / n) : 0,
          hash: hash
        };
      }"""
    )


def pixel_at_world(page, pt: list[float]) -> list[int]:
    return page.evaluate(
        """(pt) => {
        const v = window.__AIS_VIEWER__;
        const s = v.worldToScreen(pt);
        const c = document.getElementById('viewport');
        const dpr = c.width / c.clientWidth;
        const d = c.getContext('2d').getImageData(Math.round(s[0] * dpr), Math.round(s[1] * dpr), 1, 1).data;
        return [d[0], d[1], d[2]];
      }""",
        pt,
    )


def page_point_of_world(page, pt: list[float]) -> list[float]:
    return page.evaluate(
        """(pt) => {
        const v = window.__AIS_VIEWER__;
        const s = v.worldToScreen(pt);
        const r = document.getElementById('viewport').getBoundingClientRect();
        return [r.left + s[0], r.top + s[1]];
      }""",
        pt,
    )


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", default=str(DEFAULT_OUT))
    args = ap.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    data_dir = Path(tempfile.mkdtemp(prefix="ais-d1-e2e-"))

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
            console_errors = report["console_errors"]
            page_errors = report["page_errors"]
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
                "() => window.__AIS_VIEWER_READY__ === true && document.querySelectorAll('#viewer-groups .vpart-row').length === 11",
                timeout=60000,
            )
            page.wait_for_timeout(500)

            # ================================================================== 0) default solid demo view
            title = page.inner_text("#viewer-title")
            check("title shows built-in demo assembly", "3D 预览 — 内置装配演示" in title and "传动支架组件" in title, title)
            stats_txt = page.inner_text("#viewport-stats")
            check("stats: 1716 triangles", "三角面 1716" in stats_txt, stats_txt)
            check("stats: bbox 200 × 130 × 98 mm", "bbox 200 × 130 × 98 mm" in stats_txt, stats_txt)
            check("stats: 11 parts / 3 groups", "零件 11" in stats_txt and "组 3" in stats_txt, stats_txt)
            backend = page.inner_text("#viewer-backend")
            check("backend is offline Canvas 2D soft-raster", "Canvas 2D 软光栅" in backend and "离线" in backend, backend)
            check("viewer-group-count summary rendered", "11 零件" in page.inner_text("#viewer-group-count") and "3 组" in page.inner_text("#viewer-group-count"), page.inner_text("#viewer-group-count"))
            check("3 groups rendered in sidebar", page.locator("#viewer-groups .vgroup").count() == 3, page.locator("#viewer-groups .vgroup").count())
            check("11 part rows rendered in sidebar", page.locator("#viewer-groups .vpart-row").count() == 11, page.locator("#viewer-groups .vpart-row").count())
            for gid, gname in (("frame", "机架 (4)"), ("drive", "传动 (3)"), ("fasteners", "紧固件 (4)")):
                gt = page.inner_text(f"#viewer-groups .vgroup[data-group-id='{gid}'] .vgroup-name")
                check(f"group {gid} name+count {gname}", gt.strip() == gname, gt)
            for pid in ("base_plate", "housing", "support_left", "support_right", "shaft", "bushing", "pulley", "bolt_1", "bolt_4"):
                check(f"part row present: {pid}", page.locator(f"#viewer-groups .vpart-row[data-part-id='{pid}']").count() == 1)
            check("display-mode segmented buttons present (3)", page.locator("#shade-mode .seg-btn").count() == 3, page.locator("#shade-mode .seg-btn").count())
            check("default shade mode = solid", "active" in (page.get_attribute("#shade-mode .seg-btn[data-shade-mode='solid']", "class") or ""))
            check("default tool pane = section", page.locator("#vt-pane-section").is_visible() and not page.locator("#vt-pane-measure").is_visible())
            check("6 engineering material presets in select", page.locator("#mat-preset option").count() == 6, page.locator("#mat-preset option").count())
            si = page.evaluate("() => window.__AIS_VIEWER__.getSceneInfo()")
            check("viewer scene info: 11 parts / 3 groups / 1716 tris / demo kind", si["partCount"] == 11 and si["groupCount"] == 3 and si["triangles"] == 1716 and si["kind"] == "demo", si)
            stats_solid = canvas_stats(page)
            check("default canvas renders visible model pixels", stats_solid["objPixels"] > 2500, stats_solid)
            report["key_values"]["default_scene"] = {"title": title, "stats": stats_txt, "backend": backend, "canvas": stats_solid}
            report["screenshots"]["01-viewer-default-solid"] = shot(page, out_dir / "01-viewer-default-solid.png")

            # ================================================================== 1) section clipping
            page.check("#clip-enabled")
            page.wait_for_timeout(300)
            readout = page.inner_text("#clip-readout")
            check("clip readout: plane X = 0 mm, keep X <= 0", "剖切面 X = 0 mm" in readout and "保留 X <= 0 mm 侧" in readout, readout)
            check("clip readout: 6 cap loops, cap area ≈ 5447 mm²", "断面环 6" in readout and "断面积≈5447" in readout, readout)
            stats_sec_x = canvas_stats(page)
            check("enabling section changes rendered pixels", stats_sec_x["hash"] != stats_solid["hash"], {"solid": stats_solid["hash"], "section": stats_sec_x["hash"]})
            # sample the hatched cap on the housing wall (ring r=22..36 around axis (y=0,z=62) at plane x=0)
            cap_samples = []
            for k in range(6):
                ang = (3.14159265 * 2 * k) / 6 + 0.26
                cap_samples.append(pixel_at_world(page, [0.0, 29.0 * math.cos(ang), 62.0 + 29.0 * math.sin(ang)]))
            warm = sum(1 for c in cap_samples if (c[0] - c[2]) > 22 and c[0] > 120)
            check("section cap is really drawn as warm hatched cross-section", warm >= 4, {"samples": cap_samples, "warm": warm})
            si_x = page.evaluate("() => ({sec: window.__AIS_VIEWER__.getSection(), p: window.__AIS_VIEWER__.getParts()})")
            check("clip X state: plane 0, t 0.5, 6 loops, capArea>5000", si_x["sec"]["enabled"] is True and si_x["sec"]["plane"] == 0 and si_x["sec"]["loops"] == 6 and si_x["sec"]["capArea"] > 5000, si_x["sec"])
            # removed-side parts are trimmed: pulley (x 66..86) is gone from the clipped triangles
            clip_counts = page.evaluate("() => window.__AIS_VIEWER__.parts.map(p => [p.id, p._clip ? p._clip.count : -1])")
            cc = dict(clip_counts)
            check("clip X keeps x<=0: pulley clipped to 0 tris, support_left kept 12", cc.get("pulley") == 0 and cc.get("support_left") == 12 and cc.get("bolt_2") == 0, clip_counts)

            # flip side
            page.check("#clip-flip")
            page.wait_for_timeout(300)
            readout_flip = page.inner_text("#clip-readout")
            check("flip readout: keep X >= 0", "保留 X >= 0 mm 侧" in readout_flip, readout_flip)
            stats_sec_xf = canvas_stats(page)
            check("flip direction changes pixels", stats_sec_xf["hash"] != stats_sec_x["hash"], {"keep<=0": stats_sec_x["hash"], "keep>=0": stats_sec_xf["hash"]})
            px_pulley = pixel_at_world(page, [76, 0, 62])
            check("flipped side shows the pulley again (orange PLA pixel)", px_pulley[0] > px_pulley[2] + 40, px_pulley)
            page.uncheck("#clip-flip")
            page.wait_for_timeout(250)

            # axis Y
            page.click("#clip-axis .seg-btn[data-clip-axis='y']")
            page.wait_for_timeout(300)
            readout_y = page.inner_text("#clip-readout")
            my = re.search(r"断面环 (\d+)", readout_y)
            check("axis Y: plane Y = 0 mm with cap loops", "剖切面 Y = 0 mm" in readout_y and my is not None and int(my.group(1)) >= 4, readout_y)
            stats_sec_y = canvas_stats(page)
            check("axis Y changes pixels vs axis X", stats_sec_y["hash"] != stats_sec_x["hash"], {"x": stats_sec_x["hash"], "y": stats_sec_y["hash"]})
            # axis Z
            page.click("#clip-axis .seg-btn[data-clip-axis='z']")
            page.wait_for_timeout(300)
            readout_z = page.inner_text("#clip-readout")
            check("axis Z: plane Z = 49 mm with cap loops", "剖切面 Z = 49 mm" in readout_z and "断面环" in readout_z, readout_z)
            stats_sec_z = canvas_stats(page)
            check("axis Z changes pixels vs axis Y", stats_sec_z["hash"] != stats_sec_y["hash"])
            # slider drag (Z at 25% → z = 24.5)
            page.locator("#clip-slider").fill("25")
            page.wait_for_timeout(300)
            readout_z25 = page.inner_text("#clip-readout")
            check("slider at 25% → section Z = 24.5 mm", "剖切面 Z = 24.5 mm" in readout_z25, readout_z25)
            stats_sec_z25 = canvas_stats(page)
            check("slider move changes pixels in real time", stats_sec_z25["hash"] != stats_sec_z["hash"])
            # back to X at 50% for the screenshot
            page.click("#clip-axis .seg-btn[data-clip-axis='x']")
            page.locator("#clip-slider").fill("50")
            page.wait_for_timeout(350)
            readout_final = page.inner_text("#clip-readout")
            check("section final state: X = 0 mm keep <= 0, 6 loops", "剖切面 X = 0 mm" in readout_final and "保留 X <= 0 mm 侧" in readout_final and "断面环 6" in readout_final, readout_final)
            report["key_values"]["section"] = {"readout_X": readout, "readout_Y": readout_y, "readout_Z": readout_z, "readout_Z25": readout_z25, "cap_samples": cap_samples}
            report["screenshots"]["02-viewer-section-cut"] = shot(page, out_dir / "02-viewer-section-cut.png")

            # ================================================================== 2) wireframe modes
            page.uncheck("#clip-enabled")
            page.wait_for_timeout(300)
            solid2 = canvas_stats(page)
            page.click("#shade-mode .seg-btn[data-shade-mode='wire']")
            page.wait_for_timeout(300)
            check("wire button active", "active" in (page.get_attribute("#shade-mode .seg-btn[data-shade-mode='wire']", "class") or ""))
            check("legacy wireframe button label switches to 实体着色", page.inner_text("#btn-wireframe").strip() == "实体着色", page.inner_text("#btn-wireframe"))
            stats_wire = canvas_stats(page)
            check("wireframe differs from solid: fewer lit pixels and different hash", stats_wire["hash"] != solid2["hash"] and stats_wire["objPixels"] < solid2["objPixels"], {"solid": solid2["objPixels"], "wire": stats_wire["objPixels"]})
            page.click("#shade-mode .seg-btn[data-shade-mode='solid-edge']")
            page.wait_for_timeout(300)
            check("solid-edge button active", "active" in (page.get_attribute("#shade-mode .seg-btn[data-shade-mode='solid-edge']", "class") or ""))
            stats_edge = canvas_stats(page)
            check("solid-edge mode differs from both solid and wire", stats_edge["hash"] not in (solid2["hash"], stats_wire["hash"]) and stats_edge["objPixels"] >= solid2["objPixels"] * 0.6, {"solid": solid2["hash"], "wire": stats_wire["hash"], "edge": stats_edge["hash"]})
            page.click("#btn-wireframe")
            page.wait_for_timeout(250)
            check("legacy 线框 button switches to wire mode", page.inner_text("#btn-wireframe").strip() == "实体着色" and "active" in (page.get_attribute("#shade-mode .seg-btn[data-shade-mode='wire']", "class") or ""))
            page.click("#btn-wireframe")
            page.wait_for_timeout(250)
            check("legacy 线框 button toggles back to solid mode", page.inner_text("#btn-wireframe").strip() == "线框" and "active" in (page.get_attribute("#shade-mode .seg-btn[data-shade-mode='solid']", "class") or ""))
            # wire mode is the final state for screenshot 03
            page.click("#shade-mode .seg-btn[data-shade-mode='wire']")
            page.wait_for_timeout(300)
            report["key_values"]["shade_modes"] = {"solid": solid2["objPixels"], "wire": stats_wire["objPixels"], "solid_edge": stats_edge["objPixels"]}

            # ================================================================== 3) measurement
            page.click("#viewer-side .vt-tab[data-vtool='measure']")
            page.wait_for_timeout(250)
            check("measure pane visible / section pane hidden", page.locator("#vt-pane-measure").is_visible() and not page.locator("#vt-pane-section").is_visible())
            check("measure mode auto-enabled for free preset", page.evaluate("() => window.__AIS_VIEWER__.getSceneInfo().measureMode") is True)
            page.select_option("#measure-preset", "bbox-x")
            page.wait_for_timeout(250)
            mr = page.inner_text("#measure-readout")
            check("preset bbox-x: distance 200.00 mm, ΔX 200.00", "距离 200.00 mm" in mr and "ΔX 200.00" in mr and "整体包围盒：长 X" in mr, mr)
            page.select_option("#measure-preset", "bbox-y")
            page.wait_for_timeout(250)
            mr = page.inner_text("#measure-readout")
            check("preset bbox-y: distance 130.00 mm", "距离 130.00 mm" in mr, mr)
            page.select_option("#measure-preset", "bbox-z")
            page.wait_for_timeout(250)
            mr = page.inner_text("#measure-readout")
            check("preset bbox-z: distance 98.00 mm", "距离 98.00 mm" in mr, mr)
            page.select_option("#measure-preset", "bbox-diag")
            page.wait_for_timeout(250)
            mr = page.inner_text("#measure-readout")
            check("preset bbox-diag: distance 257.88 mm", "距离 257.88 mm" in mr, mr)
            page.select_option("#measure-preset", "part-diag")
            page.wait_for_timeout(250)
            mr = page.inner_text("#measure-readout")
            check("part preset without selection shows honest hint", "需要先选中一个零件" in mr, mr)
            # free two-point pick: click the centres of bolt_1 and bolt_4 heads on canvas
            page.select_option("#measure-preset", "free")
            page.wait_for_timeout(250)
            p1 = page_point_of_world(page, [-86, -52, 15])
            p2 = page_point_of_world(page, [-86, 52, 15])
            page.mouse.click(p1[0], p1[1])
            page.wait_for_timeout(200)
            mr1 = page.inner_text("#measure-readout")
            check("after 1st canvas click: shows P1 coords + prompt for 2nd point", "P1 = (" in mr1 and "请点击第二点" in mr1, mr1)
            page.mouse.click(p2[0], p2[1])
            page.wait_for_timeout(300)
            m = page.evaluate("() => window.__AIS_VIEWER__.getMeasure()")
            mr2 = page.inner_text("#measure-readout")
            check("two-point measure complete with vertex snapping", m["complete"] and m["snapped1"] and m["snapped2"] and m["distance"] > 0, m)
            check("two-point distance is a real value between the two bolts (85-125 mm)", 85 < m["distance"] < 125, m["distance"])
            want = "距离 %.2f mm" % m["distance"]
            check("measure readout shows real distance + mm unit", want in mr2 and "mm" in mr2, mr2)
            check("measure readout shows ΔX/ΔY/ΔZ and P1/P2 coordinates", "ΔX" in mr2 and "P1 (" in mr2 and "P2 (" in mr2, mr2)
            page.click("#measure-clear")
            page.wait_for_timeout(200)
            mr3 = page.inner_text("#measure-readout")
            check("clear measure resets readout to free-pick prompt", "P1" not in mr3 and "测量模式" in mr3, mr3)
            # redo the two-click measurement as the final state for screenshot 03
            page.mouse.click(p1[0], p1[1])
            page.mouse.click(p2[0], p2[1])
            page.wait_for_timeout(350)
            report["key_values"]["measure"] = {"two_point": m, "readout": page.inner_text("#measure-readout")}
            report["screenshots"]["03-viewer-wireframe-and-measure"] = shot(page, out_dir / "03-viewer-wireframe-and-measure.png")

            # ================================================================== 4) material / color / lighting
            page.click("#measure-clear")
            page.wait_for_timeout(200)
            check("measurement cleared before leaving the measure tool", page.evaluate("() => window.__AIS_VIEWER__.getMeasure().p1") is None)
            page.click("#viewer-side .vt-tab[data-vtool='material']")
            page.wait_for_timeout(250)
            page.click("#shade-mode .seg-btn[data-shade-mode='solid']")
            page.wait_for_timeout(300)
            check("measure mode auto-disabled after leaving measure tab", page.evaluate("() => window.__AIS_VIEWER__.getSceneInfo().measureMode") is False)
            check("material pane visible", page.locator("#vt-pane-material").is_visible() and not page.locator("#vt-pane-measure").is_visible())

            page.click("#viewer-groups .vpart-row[data-part-id='base_plate']")
            page.wait_for_timeout(250)
            info_txt = page.inner_text("#viewer-part-info")
            check("part info: base_plate name / group / material", "底板 base_plate" in info_txt and "机架" in info_txt and "铝合金 6061" in info_txt, info_txt)
            check("part info: real bbox 200 × 130 × 12, volume 312000 mm³, triangles", "200 × 130 × 12" in info_txt and "312000 mm³" in info_txt and "三角面" in info_txt, info_txt)
            pt_plate = [-60.0, -40.0, 12.0]
            c_plate_before = pixel_at_world(page, pt_plate)
            page.select_option("#mat-preset", "brass_c360")
            page.wait_for_timeout(300)
            info_txt = page.inner_text("#viewer-part-info")
            check("base_plate material → 黄铜 C360 #d8b054", "黄铜 C360" in info_txt and "#d8b054" in info_txt, info_txt)
            mat_readout = page.inner_text("#mat-readout")
            check("material readout names selected part → brass", "底板 base_plate" in mat_readout and "黄铜 C360" in mat_readout, mat_readout)
            c_plate_brass = pixel_at_world(page, pt_plate)
            check("brass render turns golden (R > B + 25)", c_plate_brass[0] > c_plate_brass[2] + 25, {"before": c_plate_before, "after": c_plate_brass})

            page.click("#viewer-groups .vpart-row[data-part-id='shaft']")
            page.wait_for_timeout(250)
            pt_shaft = [-80.0, 0.0, 62.0]
            c_shaft_before = pixel_at_world(page, pt_shaft)
            page.select_option("#mat-preset", "pla_matte")
            page.wait_for_timeout(300)
            info_txt = page.inner_text("#viewer-part-info")
            check("shaft material → PLA 塑料 #e87e46", "PLA 塑料" in info_txt and "#e87e46" in info_txt, info_txt)
            c_shaft_pla = pixel_at_world(page, pt_shaft)
            check("PLA render turns orange (R > B + 50)", c_shaft_pla[0] > c_shaft_pla[2] + 50, {"before": c_shaft_before, "after": c_shaft_pla})

            page.click("#viewer-groups .vpart-row[data-part-id='housing']")
            page.wait_for_timeout(250)
            pt_housing = [0.0, -36.0, 62.0]
            page.fill("#mat-custom-hex", "#ff5c8a")
            page.click("#mat-apply-custom")
            page.wait_for_timeout(300)
            info_txt = page.inner_text("#viewer-part-info")
            check("housing custom color #ff5c8a applied (自定义色)", "自定义色" in info_txt and "#ff5c8a" in info_txt and "空心轴承座 housing" in info_txt, info_txt)
            c_housing_pink = pixel_at_world(page, pt_housing)
            check("custom color renders pink (R > G + 30 and B > G)", c_housing_pink[0] > c_housing_pink[1] + 30 and c_housing_pink[2] > c_housing_pink[1], c_housing_pink)
            page.fill("#mat-custom-hex", "not-a-color")
            page.click("#mat-apply-custom")
            page.wait_for_timeout(200)
            check("invalid HEX rejected with format hint", "HEX 颜色格式应为 #RRGGBB" in page.inner_text("#mat-readout"), page.inner_text("#mat-readout"))

            # lighting
            page.click("#viewer-side .vt-tab[data-vtool='light']")
            page.wait_for_timeout(250)
            check("light pane visible", page.locator("#vt-pane-light").is_visible() and not page.locator("#vt-pane-material").is_visible())
            lit_studio = canvas_stats(page)
            page.select_option("#light-preset", "contrast")
            page.wait_for_timeout(350)
            lr = page.inner_text("#light-readout")
            check("contrast preset: key 1.30 / fill 0.06 / ambient 0.10 / 高对比", "主光 1.30" in lr and "补光 0.06" in lr and "环境光 0.10" in lr and "高对比" in lr, lr)
            lit_contrast = canvas_stats(page)
            check("contrast lighting changes pixels (hash differs, overall canvas luminance drops)", lit_contrast["hash"] != lit_studio["hash"] and lit_contrast["allLum"] < lit_studio["allLum"], {"studio_allLum": lit_studio["allLum"], "contrast_allLum": lit_contrast["allLum"]})
            page.select_option("#light-preset", "soft")
            page.wait_for_timeout(350)
            lr_soft = page.inner_text("#light-readout")
            check("soft preset: key 0.55 / fill 0.50 / ambient 0.58 / 柔和", "主光 0.55" in lr_soft and "补光 0.50" in lr_soft and "环境光 0.58" in lr_soft and "柔和" in lr_soft, lr_soft)
            lit_soft = canvas_stats(page)
            check("soft lighting is brighter than high-contrast", lit_soft["allLum"] > lit_contrast["allLum"] and lit_soft["hash"] != lit_contrast["hash"], {"soft_allLum": lit_soft["allLum"], "contrast_allLum": lit_contrast["allLum"]})
            page.locator("#light-key").fill("150")
            page.wait_for_timeout(300)
            check("key slider → 1.50, preset switches to 自定义", "主光 1.50" in page.inner_text("#light-readout") and page.input_value("#light-preset") == "custom", page.inner_text("#light-readout"))
            page.locator("#light-ambient").fill("70")
            page.wait_for_timeout(300)
            check("ambient slider → 0.70", "环境光 0.70" in page.inner_text("#light-readout") and page.inner_text("#light-ambient-val").strip() == "0.70", page.inner_text("#light-readout"))
            page.locator("#light-fill").fill("45")
            page.wait_for_timeout(300)
            check("fill slider → 0.45", "补光 0.45" in page.inner_text("#light-readout") and page.inner_text("#light-fill-val").strip() == "0.45", page.inner_text("#light-readout"))
            # final state for screenshot 04: select the PLA shaft (part info shows material), high-contrast lighting
            page.click("#viewer-groups .vpart-row[data-part-id='shaft']")
            page.wait_for_timeout(250)
            page.select_option("#light-preset", "contrast")
            page.wait_for_timeout(400)
            report["key_values"]["material_light"] = {
                "plate_before": c_plate_before, "plate_brass": c_plate_brass,
                "shaft_pla": c_shaft_pla, "housing_pink": c_housing_pink,
                "allLum_studio": lit_studio["allLum"], "allLum_soft": lit_soft["allLum"], "allLum_contrast": lit_contrast["allLum"],
            }
            report["screenshots"]["04-viewer-material-and-light"] = shot(page, out_dir / "04-viewer-material-and-light.png")

            # ================================================================== 5) grouping + selection
            page.select_option("#light-preset", "studio")
            page.wait_for_timeout(300)
            page.click("#viewer-side .vt-tab[data-vtool='section']")
            page.wait_for_timeout(200)
            # deselect by clicking an empty canvas corner
            bg = page.evaluate(
                "() => { const r = document.getElementById('viewport').getBoundingClientRect(); return [r.left + r.width * 0.90, r.top + r.height * 0.16]; }"
            )
            page.mouse.click(bg[0], bg[1])
            page.wait_for_timeout(250)
            check("click on empty canvas clears selection", "未选中零件" in page.inner_text("#viewer-part-info"), page.inner_text("#viewer-part-info"))
            check("no selected row in list", page.locator("#viewer-groups .vpart-row.selected").count() == 0)
            # canvas ray-pick: click the bolt_1 hex head
            p_bolt = page_point_of_world(page, [-86, -52, 15])
            page.mouse.click(p_bolt[0], p_bolt[1])
            page.wait_for_timeout(300)
            sel_row = page.evaluate("() => { const r = document.querySelector('#viewer-groups .vpart-row.selected'); return r ? r.getAttribute('data-part-id') : null; }")
            check("canvas ray-pick selects bolt_1", sel_row == "bolt_1", sel_row)
            info_txt = page.inner_text("#viewer-part-info")
            check("canvas-picked part info: name / group / 哑光黑 / bbox 18 × 20.78 × 19 / volume 2875 mm³", "六角螺栓 M10 #1" in info_txt and "紧固件" in info_txt and "哑光黑" in info_txt and "18 × 20.78 × 19" in info_txt and "2875 mm³" in info_txt, info_txt)
            # list select housing
            page.click("#viewer-groups .vpart-row[data-part-id='housing']")
            page.wait_for_timeout(300)
            info_txt = page.inner_text("#viewer-part-info")
            check("list select housing: custom material + bbox 60 × 72 × 72 + volume 152539 mm³", "空心轴承座 housing" in info_txt and "#ff5c8a" in info_txt and "60 × 72 × 72" in info_txt and "152539 mm³" in info_txt and "26932 mm²" in info_txt, info_txt)
            check("selected row highlighted (single)", page.locator("#viewer-groups .vpart-row.selected[data-part-id='housing']").count() == 1)
            before_hide = canvas_stats(page)
            page.click("#viewer-groups [data-group-toggle='fasteners']")
            page.wait_for_timeout(350)
            gcls = page.get_attribute("#viewer-groups .vgroup[data-group-id='fasteners']", "class") or ""
            check("hiding fasteners group marks it hidden-group", "hidden-group" in gcls, gcls)
            vis = page.evaluate("() => window.__AIS_VIEWER__.getParts().filter(p => !p.visible).map(p => p.id).sort()")
            check("group hide removes all 4 bolts", vis == ["bolt_1", "bolt_2", "bolt_3", "bolt_4"], vis)
            after_hide = canvas_stats(page)
            check("hiding the fasteners group changes rendered pixels", after_hide["hash"] != before_hide["hash"])
            toggle_txt = page.inner_text("#viewer-groups [data-group-toggle='fasteners']")
            check("group toggle button flips to 显示 (off state)", toggle_txt.strip() == "显示" and "off" in (page.get_attribute("#viewer-groups [data-group-toggle='fasteners']", "class") or ""), toggle_txt)
            report["key_values"]["selection"] = {"picked": sel_row, "hidden_parts": vis, "housing_info": info_txt}
            report["screenshots"]["05-viewer-part-selected"] = shot(page, out_dir / "05-viewer-part-selected.png")

            # isolate drive group
            page.click("#viewer-groups [data-group-isolate='drive']")
            page.wait_for_timeout(300)
            gv = dict(page.evaluate("() => window.__AIS_VIEWER__.getGroups().map(g => [g.id, g.visible])"))
            check("isolate drive: frame & fasteners hidden, drive visible", gv == {"frame": False, "drive": True, "fasteners": False}, gv)
            page.click("#btn-viewer-showall")
            page.wait_for_timeout(300)
            n_vis = page.evaluate("() => window.__AIS_VIEWER__.getParts().filter(p => p.visible).length")
            check("show all restores 11 visible parts", n_vis == 11, n_vis)
            # collapse / expand
            page.click("#viewer-groups [data-group-caret='fasteners']")
            page.wait_for_timeout(250)
            check("collapse hides the group part list", "collapsed" in (page.get_attribute("#viewer-groups .vgroup[data-group-id='fasteners']", "class") or "") and not page.locator("#viewer-groups .vgroup[data-group-id='fasteners'] .vgroup-parts").is_visible())
            page.click("#viewer-groups [data-group-caret='fasteners']")
            page.wait_for_timeout(250)
            check("expand shows the group part list again", page.locator("#viewer-groups .vgroup[data-group-id='fasteners'] .vgroup-parts").is_visible())
            # part-level visibility
            page.click("#viewer-groups [data-part-toggle='bolt_2']")
            page.wait_for_timeout(250)
            hidden_parts = page.evaluate("() => window.__AIS_VIEWER__.getParts().filter(p => !p.visible).map(p => p.id)")
            check("part-level toggle hides only bolt_2", hidden_parts == ["bolt_2"], hidden_parts)
            page.click("#viewer-groups .vpart-row[data-part-id='bolt_2']")
            page.wait_for_timeout(250)
            info_txt = page.inner_text("#viewer-part-info")
            check("hidden part still selectable, info shows 已隐藏", "六角螺栓 M10 #2" in info_txt and "已隐藏" in info_txt, info_txt)
            page.click("#viewer-groups [data-part-toggle='bolt_2']")
            page.wait_for_timeout(250)
            check("part-level toggle shows bolt_2 again", page.evaluate("() => window.__AIS_VIEWER__.getPartInfo('bolt_2').visible") is True)

            # ================================================================== 6) model sources: GLB / OBJ / STL
            glb_path = REPO_ROOT / "demos" / "phase2c_assembly" / "demo.glb"
            page.set_input_files("#viewer-file", str(glb_path))
            page.wait_for_function(
                "() => document.querySelectorAll('#viewer-groups .vpart-row').length === 4 && document.getElementById('viewer-title').textContent.indexOf('GLB') >= 0",
                timeout=20000,
            )
            page.wait_for_timeout(400)
            g_txt = page.inner_text("#viewer-groups")
            check("GLB loaded: 4 parts / 3 groups (底座 base, 摆臂 arm, 滑块 slider)", page.locator("#viewer-groups .vgroup").count() == 3 and "底座 base" in g_txt and "摆臂 arm" in g_txt and "滑块 slider" in g_txt, g_txt[:400])
            stats_g = page.inner_text("#viewport-stats")
            check("GLB stats: 5844 tris, bbox 200 × 140 × 24 mm, 4 parts", "三角面 5844" in stats_g and "bbox 200 × 140 × 24 mm" in stats_g and "零件 4" in stats_g, stats_g)
            page.click("#viewer-groups .vpart-row[data-part-id='glb_base']")
            page.wait_for_timeout(300)
            info_txt = page.inner_text("#viewer-part-info")
            check("GLB base part: bbox 200 × 140 × 8 mm, volume ≈ 222392 mm³ (4 real holes)", "200 × 140 × 8" in info_txt and "222392 mm³" in info_txt, info_txt)
            page.click("#viewer-side .vt-tab[data-vtool='section']")
            page.wait_for_timeout(200)
            page.check("#clip-enabled")
            page.wait_for_timeout(350)
            glb_readout = page.inner_text("#clip-readout")
            mglb = re.search(r"断面环 (\d+)", glb_readout)
            check("GLB real assembly section X=0 draws cap loops with real area", "剖切面 X = 0 mm" in glb_readout and mglb is not None and int(mglb.group(1)) >= 2 and "断面积≈0 mm²" not in glb_readout, glb_readout)
            page.uncheck("#clip-enabled")
            page.wait_for_timeout(250)

            obj_path = data_dir / "d1_two_parts.obj"
            obj_path.write_text(
                "o plate_a\nv 0 0 0\nv 40 0 0\nv 40 30 0\nv 0 30 0\nv 0 0 6\nv 40 0 6\nv 40 30 6\nv 0 30 6\n"
                "f 1 4 3 2\nf 5 6 7 8\nf 1 2 6 5\nf 2 3 7 6\nf 3 4 8 7\nf 4 1 5 8\n"
                "o block_b\nv 50 0 0\nv 60 0 0\nv 60 10 0\nv 50 10 0\nv 50 0 5\nv 60 0 5\nv 60 10 5\nv 50 10 5\n"
                "f 9 12 11 10\nf 13 14 15 16\nf 9 10 14 13\nf 10 11 15 14\nf 11 12 16 15\nf 12 9 13 16\n",
                encoding="utf-8",
            )
            page.set_input_files("#viewer-file", str(obj_path))
            page.wait_for_function(
                "() => document.getElementById('viewer-title').textContent.indexOf('OBJ') >= 0 && document.querySelectorAll('#viewer-groups .vpart-row').length === 2",
                timeout=20000,
            )
            page.wait_for_timeout(350)
            o_txt = page.inner_text("#viewer-groups")
            check("OBJ loaded: 2 objects → 2 parts / 2 groups (plate_a, block_b)", page.locator("#viewer-groups .vgroup").count() == 2 and "plate_a" in o_txt and "block_b" in o_txt, o_txt[:300])
            stats_o = page.inner_text("#viewport-stats")
            check("OBJ stats: 24 tris (2 boxes × 12), bbox 60 × 30 × 6 mm", "三角面 24" in stats_o and "bbox 60 × 30 × 6 mm" in stats_o, stats_o)
            page.click("#viewer-groups .vpart-row[data-part-id='obj_0']")
            page.wait_for_timeout(250)
            check("OBJ part volume estimated 7200 mm³", "7200 mm³" in page.inner_text("#viewer-part-info"), page.inner_text("#viewer-part-info"))

            stl_path = data_dir / "d1_tetra.stl"
            faces = [
                ((0, 0, 0), (0, 30, 0), (40, 0, 0)),
                ((0, 0, 0), (40, 0, 0), (0, 0, 20)),
                ((0, 0, 0), (0, 0, 20), (0, 30, 0)),
                ((40, 0, 0), (0, 30, 0), (0, 0, 20)),
            ]
            stl_text = "solid tetra\n" + "".join(
                "facet normal 0 0 0\nouter loop\n" + "".join("vertex %g %g %g\n" % v for v in f) + "endloop\nendfacet\n" for f in faces
            ) + "endsolid tetra\n"
            stl_path.write_text(stl_text, encoding="utf-8")
            page.set_input_files("#viewer-file", str(stl_path))
            page.wait_for_function(
                "() => document.getElementById('viewer-title').textContent.indexOf('d1_tetra.stl') >= 0 && document.querySelectorAll('#viewer-groups .vpart-row').length === 1",
                timeout=20000,
            )
            page.wait_for_timeout(350)
            stats_s = page.inner_text("#viewport-stats")
            check("STL loaded: 4 tris, bbox 40 × 30 × 20 mm", "三角面 4" in stats_s and "bbox 40 × 30 × 20 mm" in stats_s, stats_s)
            page.click("#viewer-groups .vpart-row")
            page.wait_for_timeout(250)
            check("STL tetrahedron volume estimated 4000 mm³", "4000 mm³" in page.inner_text("#viewer-part-info"), page.inner_text("#viewer-part-info"))
            # back to the built-in multi-part demo
            page.click("#btn-load-demo")
            page.wait_for_function("() => document.querySelectorAll('#viewer-groups .vpart-row').length === 11", timeout=10000)
            page.wait_for_timeout(350)
            check("载入装配演示 restores the 11-part demo", "内置装配演示" in page.inner_text("#viewer-title") and "零件 11" in page.inner_text("#viewport-stats"))

            # ================================================================== 7) EN / ZH switch
            page.click("#btn-lang-en")
            page.wait_for_timeout(500)
            en_title = page.inner_text("#viewer-title")
            check("EN: viewer title translated", "3D Preview — Built-in demo assembly" in en_title, en_title)
            check("EN: tool tabs translated", page.inner_text("#viewer-side .vt-tab[data-vtool='section']").strip() == "Section" and page.inner_text("#viewer-side .vt-tab[data-vtool='measure']").strip() == "Measure" and page.inner_text("#viewer-side .vt-tab[data-vtool='material']").strip() == "Material" and page.inner_text("#viewer-side .vt-tab[data-vtool='light']").strip() == "Lighting")
            check("EN: shade mode buttons translated", page.inner_text("#shade-mode .seg-btn[data-shade-mode='solid']").strip() == "Solid" and page.inner_text("#shade-mode .seg-btn[data-shade-mode='solid-edge']").strip() == "Solid + edges")
            check("EN: group toggle button translated", page.inner_text("#viewer-groups [data-group-toggle='frame']").strip() == "Hide", page.inner_text("#viewer-groups [data-group-toggle='frame']"))
            check("EN: part info placeholder translated", "No part selected" in page.inner_text("#viewer-part-info"), page.inner_text("#viewer-part-info"))
            check("EN: measure preset options translated", "Free pick" in page.inner_text("#measure-preset option[value='free']"), page.inner_text("#measure-preset"))
            check("EN: material preset options translated", "Aluminum 6061" in page.inner_text("#mat-preset"), page.inner_text("#mat-preset")[:200])
            page.click("#btn-lang-zh")
            page.wait_for_timeout(500)
            check("ZH: tool tabs restored", page.inner_text("#viewer-side .vt-tab[data-vtool='section']").strip() == "剖切" and "内置装配演示" in page.inner_text("#viewer-title"))
            check("ZH: demo scene still loaded after language round-trip", page.locator("#viewer-groups .vpart-row").count() == 11)

            # ------------------------------------------------------------------ zero-error evidence (desktop)
            external = [u for u in requests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            report["failed_requests"] = failed_requests + bad_responses
            report["external_requests"] = external
            report["request_count"] = len(requests)
            report["api_requests_seen"] = sorted({u.replace(base, "") for u in requests if "/api/" in u})
            check("0 console errors", not console_errors, console_errors)
            check("0 page errors", not page_errors, page_errors)
            check("0 failed requests", not (failed_requests or bad_responses), {"requestfailed": failed_requests, "bad_responses": bad_responses})
            check("0 external network requests", not external, external)
            check("only local API + static requests were made", all("/api/" in u or "/static/" in u or u.rstrip("/") == base for u in requests if not u.startswith("data:")), [u for u in requests if "/api/" not in u])
            ctx.close()

            # ================================================================== 8) mobile 390px
            m_console: list[str] = []
            m_pageerrors: list[str] = []
            m_requests: list[str] = []
            m_failed: list[str] = []
            m_bad: list[str] = []
            mctx = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2)
            mpage = mctx.new_page()
            mpage.on("console", lambda m: m_console.append(m.text) if m.type == "error" else None)
            mpage.on("pageerror", lambda e: m_pageerrors.append(str(e)))
            mpage.on("request", lambda r: m_requests.append(r.url))
            mpage.on("requestfailed", lambda r: m_failed.append(f"{r.url} :: {r.failure}"))
            mpage.on("response", lambda r: m_bad.append(f"{r.status} {r.url}") if r.status >= 400 else None)
            mpage.goto(base + "/", wait_until="load")
            mpage.wait_for_function(
                "() => window.__AIS_VIEWER_READY__ === true && document.querySelectorAll('#viewer-groups .vpart-row').length === 11",
                timeout=60000,
            )
            mpage.wait_for_timeout(500)
            ov = mpage.evaluate(
                """() => {
                const q = (s) => document.querySelector(s);
                const over = (el) => el ? el.scrollWidth - el.clientWidth : 0;
                const cc = q('#col-center');
                return {
                  doc: document.documentElement.scrollWidth - window.innerWidth,
                  workbench: over(q('#tab-workbench')),
                  center: over(cc),
                  viewerBody: over(q('.viewer-body')),
                  side: over(q('#viewer-side')),
                  groups: over(q('#viewer-groups')),
                  tools: over(q('.vs-tools')),
                  toolbar: over(q('.viewer-toolbar')),
                  centerClipV: cc.scrollHeight - cc.clientHeight,
                  canvasW: q('#viewport').clientWidth, canvasH: q('#viewport').clientHeight,
                  canvasBottom: Math.round(q('#viewport').getBoundingClientRect().bottom),
                  centerBottom: Math.round(cc.getBoundingClientRect().bottom)
                };
              }"""
            )
            check(
                "mobile 390: zero horizontal overflow (doc + workbench + center + viewer parts)",
                ov["doc"] <= 1 and all(ov[k] <= 1 for k in ("workbench", "center", "viewerBody", "side", "groups", "tools", "toolbar")),
                ov,
            )
            check("mobile 390: center column not vertically clipped, canvas visible", ov["centerClipV"] <= 1 and ov["canvasBottom"] <= ov["centerBottom"] + 1, ov)
            check("mobile 390: canvas has usable size", ov["canvasW"] >= 300 and ov["canvasH"] >= 320, ov)
            for tool in ("section", "measure", "material", "light"):
                mpage.click(f"#viewer-side .vt-tab[data-vtool='{tool}']")
                mpage.wait_for_timeout(200)
                side_ov = mpage.evaluate("() => document.getElementById('viewer-side').scrollWidth - document.getElementById('viewer-side').clientWidth")
                pane_ov = mpage.evaluate("() => { const p = document.querySelector('#viewer-side .vt-pane:not(.hidden)'); return p ? p.scrollWidth - p.clientWidth : 0; }")
                check(f"mobile 390: {tool} pane no horizontal overflow", side_ov <= 1 and pane_ov <= 1, {"side": side_ov, "pane": pane_ov})
            mpage.click("#viewer-side .vt-tab[data-vtool='section']")
            mpage.wait_for_timeout(200)
            mpage.check("#clip-enabled")
            mpage.wait_for_timeout(350)
            check("mobile 390: section clipping works (readout updates)", "剖切面 X = 0 mm" in mpage.inner_text("#clip-readout"), mpage.inner_text("#clip-readout"))
            m_stats = mpage.evaluate(
                """() => {
                const c = document.getElementById('viewport');
                const img = c.getContext('2d').getImageData(0, 0, c.width, c.height).data;
                let n = 0;
                for (let i = 0; i + 2 < img.length; i += 4 * 37) {
                  const lum = 0.2126 * img[i] + 0.7152 * img[i + 1] + 0.0722 * img[i + 2];
                  if (lum > 46) n++;
                }
                return {w: c.width, h: c.height, objPixels: n};
              }"""
            )
            check("mobile 390: canvas renders the sectioned demo model", m_stats["objPixels"] > 400, m_stats)
            # scroll the mobile workbench container so the 3D viewport + lower sidebar are in the 844px viewport
            mpage.evaluate(
                """() => {
                const wb = document.getElementById('tab-workbench');
                const c = document.getElementById('viewport');
                const r = c.getBoundingClientRect();
                wb.scrollTop += r.top - 300;
              }"""
            )
            mpage.wait_for_timeout(350)
            m_shot_path = out_dir / "06-viewer-mobile-390.png"
            mpage.screenshot(path=str(m_shot_path))
            report["screenshots"]["06-viewer-mobile-390"] = {"path": str(m_shot_path), "bytes": m_shot_path.stat().st_size, "pixels": png_size(m_shot_path)}
            report["mobile_overflow"] = ov
            m_ext = [u for u in m_requests if not (u.startswith(base) or u.startswith("data:") or u.startswith("blob:"))]
            check("mobile: 0 console errors", not m_console, m_console)
            check("mobile: 0 page errors", not m_pageerrors, m_pageerrors)
            check("mobile: 0 failed requests", not (m_failed or m_bad), {"failed": m_failed, "bad": m_bad})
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
                    "clip_readout": pg.inner_text("#clip-readout") if pg.locator("#clip-readout").count() else "",
                    "measure_readout": pg.inner_text("#measure-readout") if pg.locator("#measure-readout").count() else "",
                    "part_info": pg.inner_text("#viewer-part-info") if pg.locator("#viewer-part-info").count() else "",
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
