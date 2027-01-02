"""统一挂载 D2 + D3 + D4 + D7 进 ``ais/server.py`` 后的主应用真 E2E 单测。

被测对象是**主应用本身**（``ais.server.create_app()``），零 mock：所有请求都经真实
FastAPI 路由、真实 build123d/OCCT 几何导出与真实错误信封。

覆盖：
  * 主应用 OpenAPI 完整路由表：路径 + 方法零重名、operationId 零重复；D2 11 条
    ``/api/v2/prompt-eng/*`` + D3 11 条 ``/api/v2/export-d3/*`` + D4 6 条 ``/api/v2/docs/*``
    + D7 12 条 ``/api/v2/advanced/*`` 共 40 个操作全部已挂载（总操作数 128）；
  * ``ais/server.py`` 相对挂载基线 ``5ff53ba`` 精确 ``+12/-0`` 行（每个模块 1 import +
    1 注释 + 1 include_router = 3 行），11 个受保护文件严格 0 字节改动；
  * D2 经主应用：``GET /status``（诚实 mounted_in_server=true、零 LLM / 零外呼）→
    ``POST /optimize``（真优化 + 零矛盾）→ ``POST /contradictions``（18 条规则命中）→
    ``POST /routes``（透明规则推荐）→ 会话创建 / 改参 / 矛盾拦截 / 确认 / 回退闭环；
  * D3 经主应用：``GET /capabilities``（10 格式诚实状态）→ ``POST svg`` 真导出 + 独立 XML /
    sha256 / 字节头回读 → ``POST mp4`` 诚实 503 ``MP4_PIPELINE_UNAVAILABLE``（零产物）；
    ``step_path`` 越白名单 403 ``PATH_NOT_ALLOWED``；
  * D4 经主应用：``GET /capabilities`` → ``POST section-view``（真实 STEP 平面切割 + SVG）→
    ``POST dfm-advice``（CNC 可制造性建议）；``step_path`` 越白名单 403；
  * D7 经主应用：``GET /capabilities``（3D 求解器诚实 flags 恒 False）→ ``POST surfaces/build``
    （真 loft B-rep + 质量指标）→ ``POST analysis/inertia``（40×30×10 铝件 32.4 g / 12,000 mm³）→
    ``POST fea`` 诚实 503 ``SOLVER_UNAVAILABLE``（``fea_3d_performed=false``）；
  * 跨模块零污染 + 既有路由零回归（``/api/health`` 与既有只读端点 200）；
  * 零外呼：拦截 ``socket.socket.connect`` 全程 0 次；
  * ``docs/API.md`` 与主应用 OpenAPI 一致、``docs/PROGRESS.md`` 顶部含本棒记录行。

边界：零新依赖、零密钥、零本机路径。
"""

from __future__ import annotations

import hashlib
import socket
import subprocess
import warnings
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import build123d as bd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ais.api_advanced_d7 import MOUNTED_IN_SERVER as ADVANCED_MOUNTED
from ais.api_docs_gen import MOUNTED_IN_SERVER as DOCS_MOUNTED
from ais.api_export_d3 import MOUNTED_IN_SERVER as EXPORT_D3_MOUNTED
from ais.api_prompt_eng import MOUNTED_IN_SERVER as PROMPT_ENG_MOUNTED
from ais.config import load_settings
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
MOUNT_BASE_COMMIT = "5ff53babe7c6b2bd4e3a78629267d0a66c33d2f5"

PROTECTED_FILES = [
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

D2_ROUTES = {
    ("GET", "/api/v2/prompt-eng/status"),
    ("POST", "/api/v2/prompt-eng/optimize"),
    ("POST", "/api/v2/prompt-eng/contradictions"),
    ("POST", "/api/v2/prompt-eng/routes"),
    ("POST", "/api/v2/prompt-eng/sessions"),
    ("GET", "/api/v2/prompt-eng/sessions/{session_id}"),
    ("POST", "/api/v2/prompt-eng/sessions/{session_id}/messages"),
    ("POST", "/api/v2/prompt-eng/sessions/{session_id}/confirm"),
    ("POST", "/api/v2/prompt-eng/sessions/{session_id}/cancel"),
    ("POST", "/api/v2/prompt-eng/sessions/{session_id}/rollback"),
    ("GET", "/api/v2/prompt-eng/sessions/{session_id}/rollback-points"),
}

D3_ROUTES = {
    ("GET", "/api/v2/export-d3/capabilities"),
    ("POST", "/api/v2/export-d3/svg"),
    ("POST", "/api/v2/export-d3/png"),
    ("POST", "/api/v2/export-d3/jpg"),
    ("POST", "/api/v2/export-d3/pdf"),
    ("POST", "/api/v2/export-d3/mp4"),
    ("POST", "/api/v2/export-d3/scad"),
    ("POST", "/api/v2/export-d3/fcstd"),
    ("POST", "/api/v2/export-d3/fcmacro"),
    ("POST", "/api/v2/export-d3/blend"),
    ("POST", "/api/v2/export-d3/blender-py"),
}

D4_ROUTES = {
    ("GET", "/api/v2/docs/capabilities"),
    ("POST", "/api/v2/docs/section-view"),
    ("POST", "/api/v2/docs/detail-view"),
    ("POST", "/api/v2/docs/assembly-guide"),
    ("POST", "/api/v2/docs/design-report"),
    ("POST", "/api/v2/docs/dfm-advice"),
}

D7_ROUTES = {
    ("GET", "/api/v2/advanced/capabilities"),
    ("POST", "/api/v2/advanced/surfaces/build"),
    ("POST", "/api/v2/advanced/surfaces/export"),
    ("POST", "/api/v2/advanced/analysis/inertia"),
    ("POST", "/api/v2/advanced/analysis/stability"),
    ("POST", "/api/v2/advanced/analysis/thermal"),
    ("POST", "/api/v2/advanced/analysis/buckling"),
    ("POST", "/api/v2/advanced/analysis/overhang"),
    ("POST", "/api/v2/advanced/fea"),
    ("POST", "/api/v2/advanced/cfd"),
    ("POST", "/api/v2/advanced/modal"),
    ("POST", "/api/v2/advanced/fatigue"),
}

LEGACY_ROUTE_GROUPS = (
    "/api/v2/engines/",
    "/api/v2/export/",
    "/api/v2/intake/",
    "/api/v2/render/",
    "/api/v2/bridge/",
    "/api/v2/drawing/",
    "/api/v2/engineering/",
    "/api/v2/variants/",
    "/api/v2/assembly/",
    "/api/v2/templates",
    "/api/v2/knowledge-base/",
    "/api/v2/projects",
    "/api/v2/connector/",
    "/api/v2/docs/",
    "/api/projects",
    "/api/health",
    "/api/approvals",
)

CLEAN_CNC_TEXT = (
    "CNC 铣削 6061 铝合金安装支架，壁厚 4 mm，公差 ±0.05 mm，承重 20 kg，批量 20 件，"
    "成本 ≤ 200 元，板厚 10 mm，孔径 6 mm，外径 40 mm，内径 20 mm，2 个安装孔"
)
FDM_BASE_TEXT = "FDM 打印 PLA 安装支架，壁厚 2 mm，公差 ±0.3 mm，承重 5 kg，2 个安装孔，批量 10 件，成本 ≤ 80 元"


# =========================================================================== #
# 辅助
# =========================================================================== #
def make_main_app(tmp_path: Path) -> tuple[FastAPI, Path]:
    """构建隔离临时 data_dir 的主应用（关闭 live VLM，零真实 LLM / 零外呼）。"""
    settings = load_settings(root=tmp_path, env={})
    app = create_app(settings=settings, enable_live_vlm=False)
    data_dir = Path(settings.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    return app, data_dir


def make_step(data_dir: Path, name: str = "plate_40x30x10") -> Path:
    """用真实 build123d 在 data_dir（主应用白名单根）内落一个真 STEP 文件。"""
    path = data_dir / f"{name}.step"
    bd.export_step(bd.Box(40, 30, 10), str(path))
    assert path.is_file() and path.stat().st_size > 0
    return path


def _route_ops(app: FastAPI) -> list[tuple[str, str]]:
    spec = app.openapi()
    return [
        (method.upper(), path)
        for path, ops in spec["paths"].items()
        for method in ops
        if method in ("get", "post", "put", "patch", "delete")
    ]


# =========================================================================== #
# 1) 主应用路由表：零重名 + D2/D3/D4/D7 全部已挂载
# =========================================================================== #
def test_main_app_route_table_unique_and_d_series_mounted(tmp_path: Path):
    app, _ = make_main_app(tmp_path)
    assert PROMPT_ENG_MOUNTED is True
    assert EXPORT_D3_MOUNTED is True
    assert DOCS_MOUNTED is True
    assert ADVANCED_MOUNTED is True

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema = app.openapi()
    dup_warnings = [str(w.message) for w in caught if "Duplicate Operation ID" in str(w.message)]
    assert dup_warnings == [], f"OpenAPI duplicate operationId warnings: {dup_warnings}"

    pairs: list[tuple[str, str]] = []
    operation_ids: list[str] = []
    for path, methods in schema["paths"].items():
        for method, op in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            pairs.append((method.upper(), path))
            if isinstance(op, dict) and op.get("operationId"):
                operation_ids.append(str(op["operationId"]))

    assert len(pairs) == len(set(pairs)), "duplicate (method, path) in main app OpenAPI"
    assert len(operation_ids) == len(set(operation_ids)), "duplicate operationId in main app OpenAPI"
    # 既有 88 个操作 + D2(11) + D3(11) + D4(6) + D7(12) = 128
    assert len(pairs) == 128, f"expected 128 operations in main app, got {len(pairs)}"

    pair_set = set(pairs)
    assert len(D2_ROUTES) == 11 and len(D3_ROUTES) == 11 and len(D4_ROUTES) == 6 and len(D7_ROUTES) == 12
    for name, expected in (("D2", D2_ROUTES), ("D3", D3_ROUTES), ("D4", D4_ROUTES), ("D7", D7_ROUTES)):
        assert expected <= pair_set, f"missing {name} routes in main app: {sorted(expected - pair_set)}"

    # 四组前缀与既有路由零重叠
    d_paths = {p for _m, p in D2_ROUTES | D3_ROUTES | D4_ROUTES | D7_ROUTES}
    assert len(d_paths) == 40
    for prefix in ("/api/v2/prompt-eng", "/api/v2/export-d3", "/api/v2/docs", "/api/v2/advanced"):
        mounted = [p for _m, p in pair_set if p == prefix or p.startswith(prefix + "/")]
        assert mounted, f"prefix {prefix} missing from main app"

    # 既有路由组全部仍在
    for prefix in LEGACY_ROUTE_GROUPS:
        assert any(p.startswith(prefix) for _m, p in pair_set), f"legacy route group missing: {prefix}"


# =========================================================================== #
# 2) ais/server.py 精确 +12/-0 行 + 11 个受保护文件 0 字节
# =========================================================================== #
def test_server_py_mount_delta_is_exact_twelve_lines_and_protected_files_untouched():
    try:
        probe = subprocess.run(
            ["git", "cat-file", "-e", MOUNT_BASE_COMMIT + "^{commit}"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=20,
        )
    except Exception:  # pragma: no cover - 无 git 环境
        pytest.skip("git not available")
    if probe.returncode != 0:
        pytest.skip("mount base commit not available in this clone")

    numstat = subprocess.run(
        ["git", "diff", "--numstat", MOUNT_BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert numstat.returncode == 0, numstat.stderr
    parts = numstat.stdout.strip().split("\t")
    assert len(parts) == 3 and parts[2] == "ais/server.py", numstat.stdout
    assert parts[0] == "12" and parts[1] == "0", f"ais/server.py must be exactly +12/-0 vs mount base: {numstat.stdout}"

    diff = subprocess.run(
        ["git", "diff", MOUNT_BASE_COMMIT, "--", "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    added_lines = [ln[1:] for ln in diff.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")]
    removed_lines = [ln[1:] for ln in diff.stdout.splitlines() if ln.startswith("-") and not ln.startswith("---")]
    assert removed_lines == [], f"ais/server.py must not delete any line: {removed_lines}"
    assert added_lines == [
        "from ais.api_advanced_d7 import build_advanced_d7_router",
        "from ais.api_docs_gen import build_docs_gen_router",
        "from ais.api_export_d3 import build_export_d3_router",
        "from ais.api_prompt_eng import build_prompt_eng_router",
        "    # D2 提示词工程: 优化对比 / 18 条矛盾规则 / 路线推荐 / 多轮对话修改（纯规则，零外呼）",
        "    app.include_router(build_prompt_eng_router())",
        "    # D3 导出补齐: SVG/PNG/JPG/PDF 真导出 + 原生工程文件（MP4/.FCStd/.blend 诚实 503）",
        "    app.include_router(build_export_d3_router())",
        "    # D4 工程文档补齐: 剖视图 / 局部放大图 SVG + 装配说明 / 设计说明书 / 加工建议",
        "    app.include_router(build_docs_gen_router())",
        "    # D7 复杂曲面与高级分析: 放样 / 扫掠 / 旋转 / 惯量 / 悬垂 + FEA/CFD/模态/疲劳诚实 503",
        "    app.include_router(build_advanced_d7_router())",
    ]

    # 11 个受保护文件相对挂载基线严格 0 字节
    protected = subprocess.run(
        ["git", "diff", "--numstat", MOUNT_BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert protected.returncode == 0, protected.stderr
    assert protected.stdout.strip() == "", f"protected files changed vs mount base: {protected.stdout}"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout

    # server.py 源码中每个挂载仅出现一次
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    for token in (
        "from ais.api_prompt_eng import build_prompt_eng_router",
        "from ais.api_export_d3 import build_export_d3_router",
        "from ais.api_docs_gen import build_docs_gen_router",
        "from ais.api_advanced_d7 import build_advanced_d7_router",
        "app.include_router(build_prompt_eng_router())",
        "app.include_router(build_export_d3_router())",
        "app.include_router(build_docs_gen_router())",
        "app.include_router(build_advanced_d7_router())",
    ):
        assert server_src.count(token) == 1, f"{token!r} must appear exactly once in ais/server.py"


# =========================================================================== #
# 3) mounted_in_server 标志与四组能力端点诚实
# =========================================================================== #
def test_mounted_in_server_flags_and_capabilities_honesty(tmp_path: Path):
    app, _ = make_main_app(tmp_path)
    client = TestClient(app)

    r = client.get("/api/v2/prompt-eng/status")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "prompt_engineering"
    assert j["mounted_in_server"] is True
    assert j["llm_connected"] is False and j["external_calls"] is False
    assert j["simulation_performed"] is False and j["fea_performed"] is False
    assert j["contradiction_rule_count"] == 18

    r = client.get("/api/v2/export-d3/capabilities")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "export_d3" and j["count"] == 10
    assert j["mounted_in_server"] is True and len(j["routes"]) == 11
    assert j["format_index"]["mp4"]["available"] is False

    r = client.get("/api/v2/docs/capabilities")
    assert r.status_code == 200
    j = r.json()
    assert j["module"] == "engineering_docs_api"
    assert j["mounted_in_server"] is True and j["offline"] is True and j["outbound_network"] is False
    assert [d["id"] for d in j["deliverables"]] == [
        "section_view", "detail_view", "assembly_guide", "design_report", "dfm_advice",
    ]

    r = client.get("/api/v2/advanced/capabilities")
    assert r.status_code == 200
    j = r.json()
    assert j["ok"] is True and j["module"] == "advanced_d7"
    assert j["mounted_in_server"] is True and len(j["routes"]) == 12
    assert j["honest_flags"] == {
        "fea_3d_performed": False,
        "cfd_performed": False,
        "modal_performed": False,
        "fatigue_performed": False,
        "simulation_performed": False,
    }


# =========================================================================== #
# 4) D2 经主应用：优化 / 矛盾 / 路线 / 会话闭环
# =========================================================================== #
def test_main_app_d2_prompt_eng_full_loop(tmp_path: Path):
    app, _ = make_main_app(tmp_path)
    client = TestClient(app)
    base = "/api/v2/prompt-eng"

    # 优化：干净 CNC 输入 → 结构化提示词 + 0 矛盾
    r = client.post(f"{base}/optimize", json={"original_text": CLEAN_CNC_TEXT, "note": "mount-e2e"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True and j["module"] == "prompt_engineering"
    rev = j["revision"]
    assert rev["original_text"] == CLEAN_CNC_TEXT and rev["revision"] == 1
    assert rev["state"]["process"] == "cnc_milling"
    assert rev["optimized_text"].startswith("【结构化优化提示词】")
    assert j["contradiction_count"] == 0 and j["has_critical"] is False

    # 矛盾：FDM + 过严公差 → 18 条规则中命中 TIGHT_TOLERANCE_VS_PROCESS
    r = client.post(f"{base}/contradictions", json={"text": "FDM 打印 PLA 外壳，壁厚 1 mm，公差 ±0.01 mm"})
    assert r.status_code == 200, r.text
    j = r.json()
    rule_ids = [c["rule_id"] for c in j["contradictions"]]
    assert "TIGHT_TOLERANCE_VS_PROCESS" in rule_ids and "WALL_BELOW_PROCESS_MINIMUM" in rule_ids
    assert j["has_critical"] is True and j["rules_checked"] == 18

    # 路线推荐：轻载低公差 → 强度优先 CNC，规则透明、非仿真
    r = client.post(f"{base}/routes", json={"state": {"load_kg": 100, "tolerance_mm": 0.01, "batch_size": 10}})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True and j["rule_based"] is True and j["simulation_performed"] is False
    assert j["recommended_route_id"] == "strength_priority_cnc"
    assert j["route_count"] == len(j["routes"]) == 4
    assert sum(j["weights"].values()) == pytest.approx(1.0)

    # 会话闭环：创建 → 改壁厚 → 公差矛盾拦截 → 确认 → 回退
    r = client.post(f"{base}/sessions", json={"session_id": "mount-e2e-sess", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 200, r.text
    sess = r.json()["session"]
    assert sess["session_id"] == "mount-e2e-sess" and sess["current_turn"] == 0
    assert sess["state"]["wall_thickness_mm"] == 2.0 and sess["revision_integrity"]["ok"] is True

    r = client.post(f"{base}/sessions/mount-e2e-sess/messages", json={"text": "把壁厚改成 4 mm"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "applied" and j["turn"] == 1 and j["state"]["wall_thickness_mm"] == 4.0

    r = client.post(f"{base}/sessions/mount-e2e-sess/messages", json={"text": "把公差改成 ±0.01 mm"})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "needs_confirmation" and j["applied"] is False
    cid = j["confirmation_id"]
    assert [c["rule_id"] for c in j["contradictions"]] == ["TIGHT_TOLERANCE_VS_PROCESS"]

    r = client.post(f"{base}/sessions/mount-e2e-sess/confirm", json={"confirmation_id": cid})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "applied_with_acknowledged_contradictions" and j["turn"] == 2
    assert j["state"]["tolerance_mm"] == 0.01

    r = client.post(f"{base}/sessions/mount-e2e-sess/rollback", json={"target_turn": 0})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "rolled_back" and j["state"]["wall_thickness_mm"] == 2.0
    assert j["state"]["tolerance_mm"] == 0.3

    r = client.get(f"{base}/sessions/mount-e2e-sess/rollback-points")
    assert r.status_code == 200 and [p["turn"] for p in r.json()["rollback_points"]] == [0, 1, 2, 3]

    # 会话仓库挂在 app.state 上：另一主应用实例看不到本实例会话（零全局共享）
    app2, _ = make_main_app(tmp_path / "second")
    client2 = TestClient(app2)
    assert client2.get(f"{base}/sessions/mount-e2e-sess").status_code == 404


# =========================================================================== #
# 5) D3 经主应用：真 SVG 导出回读 + MP4 诚实 503 + 路径白名单
# =========================================================================== #
def test_main_app_d3_export_svg_readback_and_honest_mp4(tmp_path: Path):
    app, data_dir = make_main_app(tmp_path)
    client = TestClient(app)
    step = make_step(data_dir)

    # SVG：真导出字节 + 头 + 独立 XML/sha256 回读
    payload = {"step_path": str(step), "part_name": "Plate 40x30x10", "date": "2027-01-03"}
    r = client.post("/api/v2/export-d3/svg", json=payload)
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["content-disposition"] == 'attachment; filename="plate_40x30x10.svg"'
    assert r.headers["x-ais-export-format"] == "svg"
    assert r.headers["x-ais-export-bytes"] == str(len(r.content))
    assert r.headers["x-ais-export-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert r.headers["x-ais-export-verified"] == "true"
    root = ET.fromstring(r.content.decode("utf-8"))
    assert root.tag.rsplit("}", 1)[-1] == "svg"
    assert root.attrib.get("viewBox")
    assert len(list(root.iter())) > 10

    # meta=1 的 sha256 与原始字节一致（同输入字节确定性）
    rm = client.post("/api/v2/export-d3/svg?meta=1", json=payload)
    assert rm.status_code == 200, rm.text
    jm = rm.json()
    assert jm["ok"] is True and jm["format"] == "svg"
    assert jm["download"]["sha256"] == hashlib.sha256(r.content).hexdigest()
    assert "dimensions" in jm and "readback" in jm

    # MP4：诚实 503，零产物字节
    rm = client.post("/api/v2/export-d3/mp4")
    assert rm.status_code == 503, rm.text
    jm = rm.json()
    assert jm["ok"] is False
    err = jm["error"]
    assert err["code"] == "MP4_PIPELINE_UNAVAILABLE"
    assert jm.get("produced_bytes", err.get("produced_bytes")) == 0
    assert "blender" in str(err).lower() or "render" in str(err).lower()

    # step_path 越白名单 → 403 PATH_NOT_ALLOWED（错误不回显路径）
    outside = tmp_path / "outside.step"
    outside.write_bytes(step.read_bytes())
    bad = client.post("/api/v2/export-d3/svg", json={"step_path": str(outside)})
    assert bad.status_code == 403, bad.text
    assert bad.json()["error"]["code"] == "PATH_NOT_ALLOWED"
    assert str(outside) not in bad.text


# =========================================================================== #
# 6) D4 经主应用：剖视图 SVG + 加工建议 + 路径白名单
# =========================================================================== #
def test_main_app_d4_docs_section_view_and_dfm_advice(tmp_path: Path):
    app, data_dir = make_main_app(tmp_path)
    client = TestClient(app)
    step = make_step(data_dir)

    body = {"step_path": str(step), "axis": "z", "offset_mm": 0, "date": "2027-01-03"}
    r = client.post("/api/v2/docs/section-view", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True
    assert j["section"]["loop_count"] == 1
    assert "A-A 剖视图" in j["section"]["label_text"]
    svg_root = ET.fromstring(j["svg"])
    assert svg_root.tag.rsplit("}", 1)[-1] == "svg"
    assert j["svg_sha256"] == hashlib.sha256(j["svg"].encode("utf-8")).hexdigest()

    # download=1 返回完全一致的真实 SVG 字节
    dl = client.post("/api/v2/docs/section-view?download=1", json=body)
    assert dl.status_code == 200, dl.text
    assert dl.headers["content-type"].startswith("image/svg+xml")
    assert dl.headers["x-ais-docs-sha256"] == j["svg_sha256"]
    assert dl.content.decode("utf-8") == j["svg"]

    # 加工建议：CNC 铝件真实几何 + 知识库机检
    fbody = {
        "process": "cnc_milling",
        "material_id": "aluminum_6061_t6",
        "part_name": "Plate 40x30x10",
        "step_path": str(step),
        "date": "2027-01-03",
    }
    rf = client.post("/api/v2/docs/dfm-advice", json=fbody)
    assert rf.status_code == 200, rf.text
    fj = rf.json()
    assert fj["ok"] is True and fj["process"] == "cnc_milling"
    assert fj["advice"]["setup_and_orientation"]
    assert fj["geometry"]["status"] == "ok" and fj["geometry"]["source"] == "step"
    assert fj["kb"]["summary"]["considered"] >= 1
    assert "离线经验参考" in fj["markdown"]

    # 路径安全：白名单外 403、缺失 422 process
    outside = tmp_path / "outside_docs.step"
    outside.write_bytes(step.read_bytes())
    bad = client.post("/api/v2/docs/section-view", json={"step_path": str(outside)})
    assert bad.status_code == 403, bad.text
    assert bad.json()["error"]["code"] == "PATH_NOT_ALLOWED"
    assert str(outside) not in bad.text
    badp = client.post("/api/v2/docs/dfm-advice", json={"step_path": str(step)})
    assert badp.status_code == 422 and badp.json()["error"]["code"] == "INVALID_PROCESS"


# =========================================================================== #
# 7) D7 经主应用：loft 真建模 + 转动惯量 + FEA 诚实 503
# =========================================================================== #
def test_main_app_d7_surfaces_analysis_and_honest_503(tmp_path: Path):
    app, _ = make_main_app(tmp_path)
    client = TestClient(app)
    base = "/api/v2/advanced"

    # 真 loft B-rep 建模 + 质量指标
    body = {
        "type": "loft",
        "params": {
            "sections": [
                {"shape": "circle", "radius": 20.0, "z": 0.0},
                {"shape": "rectangle", "width": 40.0, "height": 40.0, "z": 30.0},
            ]
        },
        "name": "api_loft",
        "include_quality": True,
    }
    r = client.post(f"{base}/surfaces/build", json=body)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["ok"] is True and j["module"] == "advanced_d7"
    assert j["surface"]["surface_type"] == "loft" and j["surface"]["is_valid"] is True
    assert j["validation"]["ok"] is True
    assert j["validation"]["checks"]["mesh_watertight"] is True
    assert j["validation"]["checks"]["no_self_intersection"] is True
    assert j["quality"]["quality_ok"] is True
    assert j["quality"]["thickness"]["min_mm"] > 0.0

    # 真 STEP 导出字节
    re_ = client.post(f"{base}/surfaces/export?format=step", json={"type": "finned_heatsink", "params": {}, "name": "sink"})
    assert re_.status_code == 200, re_.text
    assert re_.headers["content-type"].startswith("model/step")
    assert re_.content[:13] == b"ISO-10303-21;"
    assert re_.headers["x-ais-advanced-sha256"] == hashlib.sha256(re_.content).hexdigest()

    # 转动惯量：40×30×10 铝 6061-T6 → 32.4 g / 12,000 mm³
    r = client.post(
        f"{base}/analysis/inertia",
        json={"shape": {"type": "box", "params": {"length": 40, "width": 30, "height": 10}}, "material_id": "aluminum_6061_t6"},
    )
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    assert res["mass_g"] == pytest.approx(32.4, rel=1e-4)
    assert res["volume_mm3"] == pytest.approx(12000.0, rel=1e-9)
    assert res["principal_moments_g_mm2"]["I1"] == pytest.approx(2700.0, rel=1e-4)

    # FEA：恒诚实 503 SOLVER_UNAVAILABLE，绝不输出伪造数值
    r = client.post(f"{base}/fea", json={"shape": {"type": "box", "params": {"length": 10, "width": 10, "height": 10}}})
    assert r.status_code == 503, r.text
    j = r.json()
    assert j["ok"] is False
    err = j["error"]
    assert err["code"] == "SOLVER_UNAVAILABLE"
    assert err["fea_3d_performed"] is False
    assert err["solver_binary_detected"] is False
    for bad_key in ("max_stress", "displacement_mm", "temperature_field", "mode_frequency_hz", "life_cycles"):
        assert bad_key not in r.text

    # 参数错误也会经挂载路由返回结构化 422 信封
    r = client.post(f"{base}/surfaces/build", json={"type": "loft", "params": {}})
    assert r.status_code == 422 and r.json()["error"]["code"] == "MISSING_PARAMETER"


# =========================================================================== #
# 8) 跨模块零外呼（socket.connect 拦截）+ 既有路由零回归
# =========================================================================== #
def test_d_series_zero_outbound_sockets_and_legacy_routes_no_regression(tmp_path: Path, monkeypatch):
    app, data_dir = make_main_app(tmp_path)
    client = TestClient(app)
    step = make_step(data_dir)

    connects: list[Any] = []

    def blocked_connect(self, address):  # noqa: ANN001
        connects.append(address)
        raise AssertionError(f"unexpected outbound socket.connect: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", blocked_connect)

    # D2
    assert client.get("/api/v2/prompt-eng/status").status_code == 200
    assert client.post("/api/v2/prompt-eng/optimize", json={"original_text": CLEAN_CNC_TEXT}).status_code == 200
    assert client.post("/api/v2/prompt-eng/routes", json={"text": CLEAN_CNC_TEXT}).status_code == 200
    r = client.post("/api/v2/prompt-eng/sessions", json={"session_id": "net-sess", "initial_text": FDM_BASE_TEXT})
    assert r.status_code == 200
    assert client.post("/api/v2/prompt-eng/sessions/net-sess/messages", json={"text": "把壁厚改成 3 mm"}).status_code == 200
    assert client.get("/api/v2/prompt-eng/sessions/net-sess/rollback-points").status_code == 200

    # D3
    assert client.get("/api/v2/export-d3/capabilities").status_code == 200
    assert client.post("/api/v2/export-d3/svg", json={"step_path": str(step), "part_name": "Plate", "date": "2027-01-03"}).status_code == 200
    assert client.post("/api/v2/export-d3/mp4").status_code == 503

    # D4
    assert client.get("/api/v2/docs/capabilities").status_code == 200
    assert client.post("/api/v2/docs/section-view", json={"step_path": str(step), "axis": "z", "offset_mm": 0, "date": "2027-01-03"}).status_code == 200
    assert client.post(
        "/api/v2/docs/dfm-advice",
        json={"process": "cnc_milling", "material_id": "aluminum_6061_t6", "step_path": str(step), "date": "2027-01-03"},
    ).status_code == 200

    # D7
    assert client.get("/api/v2/advanced/capabilities").status_code == 200
    assert client.post(
        "/api/v2/advanced/surfaces/build",
        json={"type": "torus", "params": {"major_radius": 12.0, "minor_radius": 3.0}},
    ).status_code == 200
    assert client.post(
        "/api/v2/advanced/analysis/inertia",
        json={"shape": {"type": "box", "params": {"length": 40, "width": 30, "height": 10}}, "material_id": "aluminum_6061_t6"},
    ).status_code == 200
    assert client.post("/api/v2/advanced/fea", json={}).status_code == 503

    # 既有主应用只读端点零回归（含 C6/C7 已挂载路由）
    read_only = [
        "/api/health",
        "/api/projects",
        "/api/approvals",
        "/api/v2/drawing/contract",
        "/api/v2/engineering/materials",
        "/api/v2/engineering/fea-status",
        "/api/v2/variants/families",
        "/api/v2/export/formats",
        "/api/v2/assembly/iso-fits",
        "/api/v2/bridge/status",
        "/api/v2/templates",
        "/api/v2/knowledge-base/rules",
        "/api/v2/render/status",
        "/api/v2/intake/capabilities",
        "/api/v2/engines/status",
        "/api/v2/projects",
        "/api/v2/connector/status",
    ]
    for path in read_only:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} -> {resp.status_code}: {resp.text[:200]}"
    assert client.get("/api/health").json()["status"] == "ok"

    assert connects == [], f"unexpected outbound connects: {connects!r}"


# =========================================================================== #
# 9) docs/API.md 与 docs/PROGRESS.md 同步
# =========================================================================== #
def test_api_md_and_progress_record_d_series_mount(tmp_path: Path):
    app, _ = make_main_app(tmp_path)
    actual = set(_route_ops(app))
    doc = (REPO_ROOT / "docs" / "API.md").read_text(encoding="utf-8")

    marker_mounted = "## 主应用已挂载路由（机器可读清单）"
    marker_unmounted = "## 尚未挂载路由（机器可读清单）"
    assert marker_mounted in doc and marker_unmounted in doc
    mounted_section = doc.split(marker_mounted, 1)[1].split(marker_unmounted, 1)[0]
    unmounted_section = doc.split(marker_unmounted, 1)[1]
    import re

    mounted_ops = set()
    for line in mounted_section.split("```text", 1)[1].split("```", 1)[0].strip().splitlines():
        m = re.fullmatch(r"(GET|POST|PUT|PATCH|DELETE) (/\S+)", line.strip())
        assert m, f"malformed mounted line: {line!r}"
        mounted_ops.add((m.group(1), m.group(2)))
    assert mounted_ops == actual and len(mounted_ops) == 128

    unmounted_lines = [ln.strip() for ln in unmounted_section.split("```text", 1)[1].split("```", 1)[0].strip().splitlines() if ln.strip()]
    assert len(unmounted_lines) == 8
    assert all(ln.startswith(("reverse ", "v2_contract ")) for ln in unmounted_lines)
    assert not any("/api/v2/prompt-eng" in ln or "/api/v2/export-d3" in ln or "/api/v2/docs" in ln or "/api/v2/advanced" in ln for ln in unmounted_lines)

    # 已挂载章节表格覆盖四组新路径
    for _m, path in D2_ROUTES | D3_ROUTES | D4_ROUTES | D7_ROUTES:
        assert f"`{path}`" in doc, f"API.md missing mounted path {path}"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    idx_status = next(i for i, ln in enumerate(progress) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in progress[idx_status + 1 :] if ln.startswith("- **")]
    # 按 #635 同口径最小放宽：允许更新的条目（如 E1 多智能体编排）排在统一挂载 D 系列之上，
    # 但本条目须仍在 `## 当前状态` bullets 内、位于 D7 之上；token 断言不变。
    mount_idx = next((i for i, ln in enumerate(bullets) if "feat/mount-d-series-and-e2e" in ln), -1)
    assert mount_idx >= 0, "PROGRESS 当前状态 missing 统一挂载 D 系列 line"
    top = bullets[mount_idx]
    d7_idx = next((i for i, ln in enumerate(bullets) if "feat/d7-surfaces-and-analysis" in ln), -1)
    assert d7_idx > mount_idx, "统一挂载 D 系列 line must stay above the D7 line"
    for token in (
        "统一挂载 D2+D3+D4+D7",
        "feat/mount-d-series-and-e2e",
        "ais/server.py",
        "+12/-0",
        "MOUNTED_IN_SERVER = True",
        "test_mount_d_series_e2e.py",
        "128 个操作",
    ):
        assert token in top, f"PROGRESS top line missing token {token!r}"
    for bad in ("/work" + "space", "." + "scratch", "/Us" + "ers/", "/ho" + "me/", "/ro" + "ot/"):
        assert bad not in top, f"PROGRESS top line contains forbidden marker {bad!r}"
