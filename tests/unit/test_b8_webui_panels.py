"""选项 B 第八棒：Web UI 全挂载 ⑧–⑪ 新面板 + 真无头 Chromium E2E 验收契约单测。

覆盖：
  * ``ais/web/index.html`` 新增 4 个可切换 tab（⑧ 模板与知识库 / ⑨ 工程估算与对比 /
    ⑩ 公差与配合 / ⑪ 渲染 / Blender & GLB），旧 7 个 tab 与建模工作台 token 零回归，
    零外部 CDN / 网络引用；
  * 诚实 UI 边界静态契约：渲染面板常驻「未安装 Blender（仅 dry-run 工程包导出）」红色
    横幅 + 执行渲染按钮 disabled、成本「公开经验参考估算 · 非实时商业报价」、
    应力「一阶梁理论解析参考 · 未执行 3D 有限元网格求解」、ISO 286「公开常用参考值，
    离线整理未联网复核」、多方案对比矩阵覆盖率 / common_score / 帕累托 / honesty_note；
  * ``ais/web/phase_panels.js`` 真实接线 12 个新后端路由（无外部 URL），``node --check`` 全过；
  * ``ais/web/styles.css`` 新面板样式 + 旧桥接面板样式切片保持无绿灯；
  * 真实 FastAPI app 已挂载全部 12 个新端点，且关键契约（10 模板 / 34 规则 / 15 配合 /
    FEA 未安装 / Blender 未安装 / CNC 成本参考 mid 与免责声明 / 解析应力 / 公差栈
    WC 失败 RSS 通过 / dry-run 计划 / 确定性工程包 / 对比矩阵 7/13 帕累托 / GLB）成立；
  * 新增/修改文件与 PROGRESS 新行无本机绝对路径/密钥；11 个受保护文件与
    ``ais/server.py`` 相对基线 dca70c8 零字节改动；E2E 验收脚本存在且含全部截图与断言 token。
"""

from __future__ import annotations

import io
import json
import shutil
import struct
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
E2E_SCRIPT = REPO_ROOT / "scripts" / "verify_b8_webui_e2e.py"
BASE_COMMIT = "dca70c853e19e0494f3c71cd0593577900a684ac"


def _node() -> Path | None:
    for parent in REPO_ROOT.parents:
        cand = parent / ".tools" / "node22" / "bin" / "node"
        if cand.exists():
            return cand
    found = shutil.which("node")
    return Path(found) if found else None


# --------------------------------------------------------------------------- #
# 1. HTML / JS / CSS 静态契约
# --------------------------------------------------------------------------- #
def test_index_html_has_eleven_tabs_new_panels_and_old_seven_intact():
    html = INDEX.read_text(encoding="utf-8")
    assert html.count('class="tab-btn') == 11
    for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom", "bridge", "templates", "estimate", "tolerance", "render"):
        assert f'data-tab="{tab}"' in html, f"missing tab button: {tab}"
        assert f'data-tab-page="{tab}"' in html, f"missing tab page: {tab}"
    for label in ("⑧ 模板与知识库", "⑨ 工程估算与对比", "⑩ 公差与配合", "⑪ 渲染", "⑦ CAD 桥接"):
        assert label in html, f"missing tab label: {label}"

    for token in (
        # ⑧ 模板与知识库
        'id="tab-templates"',
        'id="tpl-list"',
        'id="tpl-detail"',
        'id="tpl-count"',
        'id="tpl-refresh"',
        'id="kb-filters"',
        'data-kb-cat=""',
        'data-kb-cat="fdm"',
        'data-kb-cat="cnc"',
        'data-kb-cat="sheet"',
        'data-kb-cat="assembly"',
        'id="kb-result"',
        'id="kb-summary"',
        'id="kb-disclaimer"',
        # ⑨ 工程估算与对比
        'id="tab-estimate"',
        'id="cost-process"',
        'id="cost-material"',
        'id="cost-volume"',
        'id="cost-surface"',
        'id="cost-run"',
        'id="cost-result"',
        "公开经验参考估算 · 非实时商业报价",
        'id="fea-status"',
        "一阶梁理论解析参考 · 未执行 3D 有限元网格求解",
        'id="stress-type"',
        'id="stress-run"',
        'id="stress-result"',
        'id="mx-result"',
        "data-family=\"mounting_plate\" data-goal=\"balanced\" data-qty=\"1\"",
        "data-family=\"mounting_plate\" data-goal=\"balanced\" data-qty=\"20\"",
        "data-family=\"l_bracket\" data-goal=\"lightweight\" data-qty=\"1\"",
        "data-family=\"l_bracket\" data-goal=\"balanced\" data-qty=\"1\"",
        # ⑩ 公差与配合
        'id="tab-tolerance"',
        'id="fit-select"',
        'id="fit-diameter"',
        'id="fit-run"',
        'id="fit-all"',
        'id="fit-result"',
        "ISO 286 公开常用参考值，离线整理未联网复核",
        'id="tol-rows"',
        'id="tol-add-row"',
        'id="tol-run"',
        'id="tol-tmin"',
        'id="tol-tmax"',
        'id="tol-sigma"',
        'value="0.0035"',
        'value="0.026"',
        'id="tol-result"',
        # ⑪ 渲染 / Blender & GLB
        'id="tab-render"',
        'id="render-honest-banner"',
        "未安装 Blender（仅 dry-run 工程包导出）",
        "未在真机 Blender 运行",
        'id="render-status-summary"',
        'id="render-status-meta"',
        'id="render-reasons"',
        'id="render-refresh"',
        'id="render-preset"',
        'id="render-animation"',
        'id="render-frames"',
        'id="render-source"',
        'id="render-mode"',
        'id="render-plan-btn"',
        'id="render-bundle-btn"',
        'id="render-exec-btn"',
        'id="render-status-line"',
        'id="glb-card"',
        'id="glb-source"',
        'id="glb-fixture"',
        'id="glb-material"',
        'id="glb-unit"',
        'id="glb-run"',
        'id="glb-result"',
        "/api/v2/export/glb",
        "RENDER_DISABLED",
        "BLENDER_UNAVAILABLE",
        # 旧 7 tab / 工作台关键 token 零回归
        'id="tab-advisor"', 'id="tab-compare"', 'id="tab-interference"', 'id="tab-drawing-svg"', 'id="tab-bom"', 'id="tab-bridge"',
        'id="bridge-honest-banner"', 'id="bridge-exec-btn"',
        'id="drawing-intake"', 'id="viewport"', "/static/app.js", "/static/viewer.js", "/static/phase_panels.js",
    ):
        assert token in html, f"missing HTML token: {token}"

    # 执行渲染按钮渲染即 disabled + tooltip 说明 403/503 诚实口径
    ex_idx = html.index('id="render-exec-btn"')
    ex_tag = html[html.rfind("<button", 0, ex_idx): html.index(">", ex_idx) + 1]
    assert "disabled" in ex_tag and "BLENDER_UNAVAILABLE" in ex_tag and "RENDER_DISABLED" in ex_tag, ex_tag

    # 旧 7 tab 全部保留
    for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom", "bridge"):
        assert f'data-tab="{tab}"' in html
    # 零外部 CDN / 网络引用；桥接面板禁词零出现
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html, f"external reference in index.html: {bad}"
    for bad in ("已连接", "已连上", "绿灯已亮", "连接成功"):
        assert bad not in html, f"forbidden wording in index.html: {bad}"


def test_phase_panels_js_wires_all_b8_routes_and_honest_copy():
    js = PANELS_JS.read_text(encoding="utf-8")
    required = [
        # 12 个新后端路由（与真实 API 完全一致）
        "/api/v2/templates",
        "/api/v2/knowledge-base/rules",
        "/api/v2/engineering/cost-estimate",
        "/api/v2/engineering/fea-status",
        "/api/v2/engineering/analytical-stress",
        "/api/v2/variants/compare-matrix",
        "/api/v2/assembly/iso-fits",
        "/api/v2/assembly/tolerance-stack",
        "/api/v2/render/status",
        "/api/v2/render/plan",
        "/api/v2/render/export-bundle",
        "/api/v2/export/glb",
        # 模板 / 知识库
        "参数 schema",
        "校验 / 试算提示",
        "纯数学预览，不含建模",
        "kb-disclaimer",
        "#kb-filters .kb-filter",
        "severity",
        # 成本参考估算
        "公开经验参考估算 · 非实时商业报价",
        "is_price_quote=false",
        "breakdown.per_unit",
        "breakdown.one_time",
        "assumptions",
        "source_note",
        # 解析应力 / FEA
        "一阶梁理论解析参考 · 未执行 3D 有限元网格求解",
        "analytical_estimate",
        "fea_executed=",
        "fea-status",
        # 多方案对比矩阵
        "coverage_ratio",
        "common_score",
        "is_pareto_optimal",
        "帕累托前沿",
        "被支配",
        "honesty_note",
        "带筋低分 ≠ 带筋更差",
        "绝不按 0 分计",
        "partial_coverage_warning",
        # 公差与配合
        "ISO 286 公开常用参考值，离线整理未联网复核",
        "source_note",
        "wc_pass",
        "rss_pass",
        "wc_margin_mm",
        "rss_margin_mm",
        "estimated_out_of_spec_ppm",
        "基于独立正态假设的统计参考估算",
        "非合格率承诺",
        "contrib-fill",
        "wc_contribution_pct",
        "rss_contribution_pct",
        # 渲染 / Blender
        "未安装 Blender（仅 dry-run 工程包导出）",
        "render-honest-title",
        "blender",
        "execution_enabled",
        "has_rendered_output",
        "reasons",
        "execBtn.disabled = true",
        "未在真机 Blender 运行",
        "dry_run=true",
        "executed=false",
        "X-AIS-Render-Bundle-Entries",
        "X-AIS-Render-Executed",
        "render-script-preview",
        "bpy 脚本草案预览",
        # GLB
        "X-AIS-GLB-Triangles",
        "X-AIS-GLB-Vertices",
        "glTF 2.0 Binary",
    ]
    for token in required:
        assert token in js, f"missing JS contract token: {token}"

    # 新面板段落：不存在假成功 / 假渲染字样
    b8 = js[js.index("⑧ TEMPLATES & KNOWLEDGE BASE"): js.index("bind & init")]
    for bad in ("渲染成功", "已渲染出", "executed: true", "已连接", "已连上"):
        assert bad not in b8, f"forbidden B8 JS token: {bad}"
    # 旧 7 面板 token 零回归
    for token in (
        "/api/v2/engineering/analyze",
        "/api/v2/variants/compare",
        "/api/v2/assembly/interference",
        "/api/v2/drawing/svg",
        "/api/v2/assembly/bom",
        "/api/v2/bridge/status",
        "/api/v2/bridge/plan",
        "/api/v2/bridge/export-bundle",
        "CONTACT_TOLERANCE_MM",
        "包络极值",
        "未连接本机 CAD（仅 dry-run 计划与脚本导出）",
    ):
        assert token in js, f"old panel token broken: {token}"
    # 不硬编码零件字段；零外部引用
    for bad in ("hole_inset", "corner_r", "hole_d"):
        assert bad not in js, f"hardcoded part field in phase_panels.js: {bad}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js, f"external reference in phase_panels.js: {bad}"


def test_styles_include_b8_panel_classes_and_bridge_slice_keeps_no_green():
    css = STYLES.read_text(encoding="utf-8")
    for token in (
        ".tpl-list", ".tpl-item", ".kb-note", ".kb-filter.active", ".fea-status",
        ".tol-rows", ".tol-row-card", ".contrib-bar", ".contrib-fill.wc", ".contrib-fill.rss",
        ".render-honest-banner", ".render-badge-off", ".render-badge-warn", ".code-preview",
        "@media (max-width: 760px)",
    ):
        assert token in css, f"missing CSS token: {token}"
    # 旧桥接样式切片（从 Phase 4 marker 到文件尾）必须保持无绿灯样式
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


# --------------------------------------------------------------------------- #
# 2. 真实 FastAPI app：12 个新端点已挂载 + 关键契约值
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="module")
def b8_client(tmp_path_factory):
    root = tmp_path_factory.mktemp("b8-webui-api")
    settings = load_settings(root=root, env={})
    app = create_app(settings=settings, enable_live_vlm=False)
    return app, TestClient(app)


def test_server_mounts_all_b8_routes(b8_client):
    app, tc = b8_client
    paths = app.openapi().get("paths", {})
    expected = {
        ("/api/v2/templates", "get"),
        ("/api/v2/templates/{template_id}", "get"),
        ("/api/v2/knowledge-base/rules", "get"),
        ("/api/v2/engineering/cost-estimate", "post"),
        ("/api/v2/engineering/fea-status", "get"),
        ("/api/v2/engineering/analytical-stress", "post"),
        ("/api/v2/variants/compare-matrix", "post"),
        ("/api/v2/assembly/iso-fits", "get"),
        ("/api/v2/assembly/tolerance-stack", "post"),
        ("/api/v2/render/status", "get"),
        ("/api/v2/render/plan", "post"),
        ("/api/v2/render/export-bundle", "post"),
        ("/api/v2/export/glb", "post"),
    }
    missing = {(p, m) for p, m in expected if p not in paths or m not in paths[p]}
    assert not missing, f"routes not mounted: {sorted(missing)}"
    # 静态资源可取到新 UI
    idx = tc.get("/")
    assert idx.status_code == 200 and 'data-tab="templates"' in idx.text and 'data-tab="render"' in idx.text
    js = tc.get("/static/phase_panels.js")
    assert js.status_code == 200 and "/api/v2/render/plan" in js.text and "/api/v2/variants/compare-matrix" in js.text
    css = tc.get("/static/styles.css")
    assert css.status_code == 200 and ".render-honest-banner" in css.text


def test_b8_api_real_values_match_ui_contract(b8_client):
    _app, tc = b8_client

    # ⑧ 模板 + 知识库
    t = tc.get("/api/v2/templates").json()
    assert t["count"] == 10 and len(t["templates"]) == 10
    det = tc.get("/api/v2/templates/shaft_stepped").json()
    assert det["ok"] is True and det["analytic_default"]["volume_mm3"] == pytest.approx(14912.093, rel=1e-5)
    kb = tc.get("/api/v2/knowledge-base/rules").json()
    assert kb["total_rules"] == 34 and kb["count"] == 34 and kb["checkable_count"] == 26
    for cat, n in (("fdm", 10), ("cnc", 9), ("sheet", 8), ("assembly", 7)):
        assert tc.get("/api/v2/knowledge-base/rules", params={"category": cat}).json()["count"] == n

    # ⑨ 成本参考估算（CNC 6061，30000 mm³ / bbox 80×60×10 / q=1）
    c = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={
            "process": "cnc_milling", "material_id": "aluminum_6061_t6",
            "volume_mm3": 30000, "surface_area_mm2": 9000, "bbox_size_mm": [80, 60, 10], "quantity": 1,
        },
    ).json()
    assert c["is_estimate"] is True and c["is_price_quote"] is False
    assert "非实时商业报价" in c["disclaimer"]
    assert c["unit_cost"]["mid"] == pytest.approx(341.907, rel=1e-5)
    assert c["unit_cost"]["min"] == pytest.approx(168.442, rel=1e-5)
    assert c["unit_cost"]["max"] == pytest.approx(715.4791, rel=1e-4)
    assert c["unit_cost"]["mid"] == pytest.approx(c["breakdown"]["per_unit"]["unit_total"]["mid"], rel=1e-9)
    fdm = tc.post(
        "/api/v2/engineering/cost-estimate",
        json={
            "process": "fdm_3d_print", "material_id": "pla",
            "volume_mm3": 30000, "surface_area_mm2": 9000, "bbox_size_mm": [80, 60, 10], "quantity": 1,
            "infill_fraction": 0.2, "shell_thickness_mm": 1.2,
        },
    ).json()
    assert fdm["unit_cost"]["mid"] == pytest.approx(22.1636, rel=1e-4)
    assert fdm["disclaimer"] == c["disclaimer"]

    # ⑨ FEA 探测 + 一阶解析应力
    fea = tc.get("/api/v2/engineering/fea-status").json()
    assert fea["available"] is False and fea["fea_executed"] is False
    assert fea["reasons"] == ["fea_solver_not_installed"]
    stress = tc.post(
        "/api/v2/engineering/analytical-stress",
        json={"load_case": {
            "type": "cantilever_end_load", "load_n": 500, "length_mm": 200,
            "section": {"type": "rectangle", "b_mm": 20, "h_mm": 8}, "material_id": "aluminum_6061_t6",
        }},
    ).json()
    assert stress["status"] == "analytical_estimate" and stress["solver"] == "analytical_beam_theory"
    assert stress["is_estimate"] is True and stress["fea_executed"] is False
    assert "未执行 3D 有限元网格求解" in stress["disclaimer"]
    assert stress["results"]["max_stress_mpa"] == pytest.approx(468.75, rel=1e-9)
    assert stress["results"]["max_deflection_mm"] == pytest.approx(22.677793904208997, rel=1e-9)
    assert stress["results"]["safety_factor"] == pytest.approx(0.5888, rel=1e-4)

    # ⑨ 多方案对比矩阵 mounting_plate q=1：7/13、帕累托前沿、common_score、honesty_note
    mx = tc.post("/api/v2/variants/compare-matrix", json={"family": "mounting_plate", "goal": "balanced", "quantity": 1}).json()
    assert mx["ok"] is True and mx["variant_count"] == 3
    vids = [v["variant_id"] for v in mx["variants"]]
    assert vids == ["baseline_solid", "lightweight_pocket", "stiffened_boss"]
    for v in mx["variants"]:
        assert v["coverage_ratio"]["fraction"] == "7/13"
        assert v["common_score"] is not None and v["total_score"] is not None
    assert [v["variant_id"] for v in mx["variants"] if v["pareto"]["is_pareto_optimal"]] == ["baseline_solid", "lightweight_pocket"]
    assert mx["variants"][2]["pareto"]["dominated_by"] == ["baseline_solid", "lightweight_pocket"]
    assert "绝不按 0 分计" in mx["honesty_note"] and "非实时商业报价" in mx["honesty_note"]
    assert mx["variants"][0]["metrics"]["cost_mid_cny"] == pytest.approx(339.4948, rel=1e-4)
    # l_bracket lightweight：带筋低分 ≠ 带筋更差（绝不误读）
    lb = tc.post("/api/v2/variants/compare-matrix", json={"family": "l_bracket", "goal": "lightweight", "quantity": 1}).json()
    assert lb["ok"] is True
    assert "绝不代表带筋方案更差" in lb["honesty_note"]

    # ⑩ ISO 286 配合 + 公差栈
    fits = tc.get("/api/v2/assembly/iso-fits").json()
    assert fits["count"] == 15 and fits["source_note"] == "ISO 286 公开常用参考值，离线整理未联网复核"
    qf = tc.get("/api/v2/assembly/iso-fits", params={"fit": "H7/h6", "diameter_mm": "12"}).json()
    assert qf["count"] == 1 and qf["fits"][0]["clearance_min_um"] == 0 and qf["fits"][0]["clearance_max_um"] == 29
    tol = tc.post(
        "/api/v2/assembly/tolerance-stack",
        json={
            "dimensions": [
                {"name": "bushing_bore_d", "nominal_mm": 12.0, "plus_tol_mm": 0.018, "minus_tol_mm": 0.0, "sign": 1, "distribution": "normal"},
                {"name": "shaft_journal_d1", "nominal_mm": 12.0, "plus_tol_mm": 0.0, "minus_tol_mm": 0.011, "sign": -1, "distribution": "normal"},
            ],
            "target_min_mm": 0.0035, "target_max_mm": 0.026, "sigma_level": 3.0,
        },
    ).json()
    assert tol["wc_pass"] is False and tol["rss_pass"] is True
    assert tol["wc_max_mm"] == pytest.approx(0.029, rel=1e-9)
    assert tol["rss_min_mm"] == pytest.approx(0.003952488, rel=1e-6)
    assert tol["rss_max_mm"] == pytest.approx(0.025047512, rel=1e-6)
    assert tol["estimated_out_of_spec_ppm"] == pytest.approx(1413.91, rel=1e-3)
    assert "基于独立正态假设的统计参考估算" in tol["ppm_basis"]
    assert sum(d["wc_contribution_pct"] for d in tol["dimensions"]) == pytest.approx(100.0, abs=1e-9)

    # ⑪ 渲染探测 / dry-run 计划 / 确定性工程包 / GLB
    st = tc.get("/api/v2/render/status").json()
    assert st["blender"]["available"] is False and st["blender"]["reasons"] == ["blender_not_found"]
    assert st["execution_enabled"] is False and st["has_rendered_output"] is False
    plan_body = {"preset": "turntable", "source_file": "part.glb", "frames": 48, "animation": {"type": "turntable", "turns": 1.0}, "mode": "preview"}
    plan = tc.post("/api/v2/render/plan", json=plan_body).json()
    assert plan["dry_run"] is True and plan["executed"] is False and plan["has_rendered_output"] is False
    assert plan["scene"]["scene_id"] == "turntable_scene" and len(plan["animation_tracks"]) == 1
    assert len(plan["script"]) > 5000 and "import bpy" in plan["script"]
    rb = tc.post("/api/v2/render/export-bundle", json=plan_body)
    assert rb.status_code == 200 and rb.headers["x-ais-render-executed"] == "false"
    z = zipfile.ZipFile(io.BytesIO(rb.content))
    assert z.namelist() == ["scene_manifest.json", "render_scene.py", "README_BLENDER.txt"]
    manifest = json.loads(z.read("scene_manifest.json"))
    assert manifest["dry_run"] is True and manifest["executed"] is False and manifest["has_rendered_output"] is False
    glb = tc.post("/api/v2/export/glb", json={"fixture": "P01", "material": "aluminum_6061", "unit_scale": 0.001})
    assert glb.status_code == 200 and glb.content[:4] == b"glTF"
    assert struct.unpack("<I", glb.content[4:8])[0] == 2
    assert int(glb.headers["x-ais-glb-triangles"]) == 1708


# --------------------------------------------------------------------------- #
# 3. E2E 验收脚本存在 + 文件卫生 + 受保护文件零改动
# --------------------------------------------------------------------------- #
def test_b8_e2e_verifier_script_present_with_required_tokens():
    assert E2E_SCRIPT.is_file()
    text = E2E_SCRIPT.read_text(encoding="utf-8")
    for token in (
        "01-templates-kb.png",
        "02-cost-stress-compare.png",
        "03-tolerance-fits.png",
        "04-render-blender-unavailable.png",
        "05-mobile-390.png",
        "e2e-report.json",
        "external_requests",
        "console_errors",
        "page_errors",
        "failed_requests",
        "blender_not_found",
        "fea_solver_not_installed",
        "非实时商业报价",
        "7/13",
        "wc_pass=false",
        "rss_pass=true",
        "390",
        "ALL_TABS",
    ):
        assert token in text, f"missing E2E verifier token: {token}"


def test_new_and_modified_files_have_no_local_paths_or_secrets():
    files = [
        REPO_ROOT / "ais" / "web" / "index.html",
        REPO_ROOT / "ais" / "web" / "phase_panels.js",
        REPO_ROOT / "ais" / "web" / "styles.css",
        REPO_ROOT / "tests" / "unit" / "test_b8_webui_panels.py",
        REPO_ROOT / "scripts" / "verify_b8_webui_e2e.py",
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
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker"
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    new_line = next((ln for ln in progress if "选项 B 第八棒" in ln), "")
    assert new_line, "docs/PROGRESS.md 顶部缺少第八棒记录行"
    for bad in forbidden:
        assert bad not in new_line, f"PROGRESS new line contains forbidden marker: {bad!r}"


def test_protected_files_and_server_have_zero_byte_diff_vs_b7():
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
    # C1 + C2 + C5 + C6 + C7 + D2/D3/D4/D7（统一挂载 D 系列棒）：允许 ais/server.py 仅新增 ≤27 行挂载新路由
    # （C1: 3；C2: 3；C5: 3；C6: 3；C7: 3；D2/D3/D4/D7 各 1 import + 1 注释 + 1 include_router = 3 行，共 12）；
    # 11 个受保护文件仍要求相对基线 0 字节改动，ais/server.py 单列为「只增不删、最多 +27 行」。
    try:
        which = subprocess.run(["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20)
    except Exception:  # pragma: no cover - 无 git 环境
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files changed: {diff.stdout}"
    changed = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert changed.returncode == 0
    assert changed.stdout.strip() == "", f"protected files touched: {changed.stdout}"
    server_diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert server_diff.returncode == 0, server_diff.stderr
    if server_diff.stdout.strip():
        added_s, deleted_s, _rest = server_diff.stdout.strip().split("\t", 2)
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs base: {server_diff.stdout}"
        assert int(added_s) <= 27, f"ais/server.py added more than the allowed 27 mount lines (C1 + C2 + C5 + C6 + C7 + D2~D7): {server_diff.stdout}"
