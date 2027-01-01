"""Phase 3 Web UI 收口：Phase 2/3 面板静态资源、路由接线与前端契约单测。

覆盖：
  * ``ais/web/index.html`` 新增可切换 tabs（6 个）与 5 个面板区块，原有建模工作台 token 未破坏，
    零外部 CDN / 网络引用；
  * ``ais/web/phase_panels.js`` 通过真实 ``/api/v2`` 路由接线 5 个面板（工程顾问 / 多方案对比 /
    装配干涉 / 二维工程图 SVG / BOM），含 #455 两处口径的 UI 文案 token；
  * ``ais/server.py`` 实际挂载了全部 5 组 Phase 2/3 路由（TestClient 取静态资源 200）；
  * 后端 #455 两处说明保留（CONTACT_TOLERANCE_MM = 0.05、+40.03 → 0.03 不钳 0；
    BOM 总重区间 = 包络极值非置信区间、incomplete 不编 0），且接口行为与说明一致；
  * ``node --check`` 校验全部 ``ais/web/*.js``。
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from ais.assembly import CONTACT_TOLERANCE_MM, check_interference
from ais.assembly.bom import build_bom
from ais.config import load_settings
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "ais" / "web"
INDEX = WEB_DIR / "index.html"
PANELS_JS = WEB_DIR / "phase_panels.js"
STYLES = WEB_DIR / "styles.css"


def _node() -> Path | None:
    cand = Path("/workspace/.tools/node22/bin/node")
    if cand.exists():
        return cand
    found = shutil.which("node")
    return Path(found) if found else None


# --------------------------------------------------------------------------- #
# 1. HTML / JS / CSS 静态契约
# --------------------------------------------------------------------------- #
def test_index_html_has_all_tabs_panels_and_zero_external_assets():
    html = INDEX.read_text(encoding="utf-8")
    # 6 个可切换 tab
    for tab in ("workbench", "advisor", "compare", "interference", "drawing-svg", "bom"):
        assert f'data-tab="{tab}"' in html, f"missing tab button: {tab}"
        assert f'data-tab-page="{tab}"' in html, f"missing tab page: {tab}"
    # 5 个新面板的关键区块与控件 id
    for token in (
        'id="tab-advisor"',
        'id="adv-project"',
        'id="adv-material"',
        'id="adv-process"',
        'id="adv-run"',
        'id="tab-compare"',
        'id="cmp-family"',
        'id="cmp-goal"',
        'id="cmp-variants"',
        'id="cmp-run"',
        'id="tab-interference"',
        'id="itf-parts"',
        'id="itf-run"',
        'data-tx="40.03"',
        'id="tab-drawing-svg"',
        'id="drw-projection"',
        'id="drw-scale"',
        'id="drw-svg-host"',
        'id="drw-download"',
        'id="tab-bom"',
        'id="bom-parts"',
        'id="bom-run"',
        'id="bom-csv"',
        "导出 CSV (UTF-8 BOM)",
        '/static/phase_panels.js',
    ):
        assert token in html, f"missing HTML token: {token}"
    # 原有建模工作台接线未被破坏
    for token in ("viewport", "/static/app.js", "/static/viewer.js", "PartSpec 参数", "追问确认", "repair_log.json", 'id="drawing-intake"', 'id="drawing-form"'):
        assert token in html, f"existing workbench token broken: {token}"
    # 零外部 CDN / 网络引用
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in html, f"external reference in index.html: {bad}"


def test_phase_panels_js_wires_all_phase2_phase3_routes_and_honesty_copy():
    js = PANELS_JS.read_text(encoding="utf-8")
    required = [
        # HTTP 路由接线（与后端真实路由完全一致）
        "/api/v2/engineering/materials",
        "/api/v2/engineering/analyze",
        "/api/v2/variants/families",
        "/api/v2/variants/compare",
        "/api/v2/assembly/interference",
        "/api/v2/drawing/svg",
        "/api/v2/assembly/bom",
        "format: \"json\"",
        'format: "csv"',
        # 工程顾问：诚实 unavailable，不编 0
        "—（不编 0）",
        "unavailable",
        "fea_stress",
        # 多方案对比：覆盖率 / excluded / honesty_note / 反误读
        "coverage_label",
        "excluded_unavailable_items",
        "honesty_note",
        "不能读作「带筋更差」",
        "不计 0 分",
        # 干涉检查：#455 ① contact 容差 0.05 与原始真值不钳 0
        "CONTACT_TOLERANCE_MM",
        "contact_tolerance_mm",
        "min_clearance_mm",
        "未钳 0",
        "penetration_depth_mm",
        "overlap_volume_mm3",
        # 工程图 SVG：内联渲染 + 下载
        "DOMParser",
        "image/svg+xml",
        "下载 SVG",
        "HLRBRep",
        # BOM：#455 ② 包络极值口径 + incomplete 留空不编 0 + UTF-8 BOM CSV
        "包络极值",
        "非统计置信区间",
        "可能不在区间正中",
        "incomplete_items_count",
        "—（留空，不编 0）",
        "0xEF",
        "bom.csv",
    ]
    for token in required:
        assert token in js, f"missing JS contract token: {token}"
    # 不硬编码零件字段（沿用现有约定）
    for bad in ("hole_inset", "corner_r", "hole_d"):
        assert bad not in js, f"hardcoded part field in phase_panels.js: {bad}"
    for bad in ("http://", "https://", "cdn.", "unpkg", "jsdelivr"):
        assert bad not in js, f"external reference in phase_panels.js: {bad}"


def test_styles_support_tabbar_and_phase_panels():
    css = STYLES.read_text(encoding="utf-8")
    for token in (".tabbar", ".tab-btn", ".phase-page", ".kpi-strip", ".banner", "table.data", ".svg-host", ".part-row-card", "@media (max-width: 1100px)", "@media (max-width: 760px)"):
        assert token in css, f"missing CSS token: {token}"
    assert "--tabbar-h" in css


def test_all_web_js_pass_node_check():
    node = _node()
    if node is None:
        pytest.skip("node binary not available")
    for fname in ("app.js", "viewer.js", "phase_panels.js"):
        proc = subprocess.run([str(node), "--check", str(WEB_DIR / fname)], capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, f"node --check {fname} failed: {proc.stderr or proc.stdout}"


# --------------------------------------------------------------------------- #
# 2. 路由接线：真实 FastAPI app 挂载全部 Phase 2/3 路由 + 静态资源可取
# --------------------------------------------------------------------------- #
def test_server_exposes_phase2_phase3_routes_and_serves_panel_assets(tmp_path):
    settings = load_settings(root=tmp_path, env={})
    app = create_app(settings=settings, enable_live_vlm=False)
    tc = TestClient(app)

    paths = app.openapi().get("paths", {})
    expected = {
        ("/api/v2/engineering/materials", "get"),
        ("/api/v2/engineering/analyze", "post"),
        ("/api/v2/variants/families", "get"),
        ("/api/v2/variants/compare", "post"),
        ("/api/v2/assembly/interference", "post"),
        ("/api/v2/assembly/bom", "post"),
        ("/api/v2/drawing/svg", "post"),
    }
    missing = {(p, m) for p, m in expected if p not in paths or m not in paths[p]}
    assert not missing, f"routes not mounted: {sorted(missing)}"
    # 真实请求确认路由已挂载（无加载器请求 → 422 校验错误，而不是 404）
    assert tc.get("/api/v2/engineering/materials").status_code == 200
    assert tc.post("/api/v2/engineering/analyze", json={}).status_code == 422
    assert tc.post("/api/v2/variants/compare", json={"family": "nope"}).status_code == 422
    assert tc.post("/api/v2/assembly/interference", json={}).status_code == 422
    assert tc.post("/api/v2/assembly/bom", json={}).status_code == 422
    assert tc.post("/api/v2/drawing/svg", json={}).status_code == 422

    idx = tc.get("/")
    assert idx.status_code == 200 and 'data-tab="bom"' in idx.text
    js = tc.get("/static/phase_panels.js")
    assert js.status_code == 200
    for token in ("/api/v2/engineering/analyze", "/api/v2/variants/compare", "/api/v2/assembly/interference", "/api/v2/drawing/svg", "/api/v2/assembly/bom"):
        assert token in js.text
    css = tc.get("/static/styles.css")
    assert css.status_code == 200 and ".tabbar" in css.text


# --------------------------------------------------------------------------- #
# 3. #455 两处说明：后端 + UI 保留，行为一致（0.03 不钳 0；区间为包络极值）
# --------------------------------------------------------------------------- #
def test_455_contact_tolerance_note_and_raw_zero_point_zero_three(tmp_path):
    assert CONTACT_TOLERANCE_MM == 0.05
    import inspect

    from ais.assembly import interference as itf_mod

    src = inspect.getsource(itf_mod)
    assert "CONTACT_TOLERANCE_MM = 0.05" in src
    assert "0.03" in src and "绝不钳成 0" in src

    import build123d as bd

    step = tmp_path / "plate40.step"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    rep = check_interference(
        [
            {"part_id": "A", "name": "base", "step_path": str(step)},
            {
                "part_id": "B",
                "name": "moved",
                "step_path": str(step),
                "transform": {"translation": [40.03, 0.0, 0.0], "rotation_deg": [0, 0, 0]},
            },
        ]
    )
    pair = rep["pairs"][0]
    assert rep["tolerances"]["contact_tolerance_mm"] == 0.05
    assert pair["status"] == "contact"
    assert pair["min_clearance_mm"] == pytest.approx(0.03, rel=0.05)
    assert pair["min_clearance_mm"] != 0.0  # never clamped to 0
    assert "\u672a\u94b3 0" in PANELS_JS.read_text(encoding="utf-8")


def test_455_bom_range_is_envelope_extremes_not_confidence_interval(tmp_path):
    import inspect

    from ais.assembly import bom as bom_mod

    doc = inspect.getsource(bom_mod)
    assert "包络极值" in doc and "非统计置信区间" in doc and "绝不编 0 g" in doc

    import build123d as bd

    step = tmp_path / "plate40.step"
    assert bd.export_step(bd.Box(40, 30, 10), str(step))
    bom = build_bom(
        [
            {"part_id": "a", "part_number": "P-1", "step_path": str(step), "material_id": "pla", "quantity": 2},
            {"part_id": "b", "part_number": "P-2", "step_path": str(tmp_path / "missing.step"), "material_id": "pla", "quantity": 1},
        ]
    )
    assert bom["incomplete_items_count"] == 1
    assert bom["rows"][1]["unit_mass_g"] is None and bom["rows"][1]["subtotal_mass_g"] is None
    lo, hi = bom["total_mass_range_known_g"]
    # envelope extremes: each complete row's density-range min / max summed (density_range pla = [1.20, 1.28])
    typical = bom["total_mass_known_g"]
    assert lo == pytest.approx(typical * 1.20 / 1.24, rel=1e-3)
    assert hi == pytest.approx(typical * 1.28 / 1.24, rel=1e-3)
    assert lo < typical < hi
    js = PANELS_JS.read_text(encoding="utf-8")
    assert "包络极值" in js and "非统计置信区间" in js and "可能不在区间正中" in js


def test_phase3_e2e_verifier_script_present():
    script = REPO_ROOT / "scripts" / "verify_phase3_webui_e2e.py"
    assert script.is_file()
    text = script.read_text(encoding="utf-8")
    for token in ("01-advisor.png", "02-compare.png", "03-interference.png", "04-drawing-svg.png", "05-bom.png", "external_requests", "console_errors", "page_errors", "CONTACT_TOLERANCE_MM = 0.05 mm"):
        assert token in text, f"missing E2E verifier token: {token}"
