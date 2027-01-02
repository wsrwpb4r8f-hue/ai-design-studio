"""统一挂载 C6 + C7 进 ``ais/server.py`` 后的主应用端到端 E2E 单测。

被测对象是**主应用本身**（``ais.server.create_app()`` / ``ais.server.app``），不是独立的
``create_connector_app()`` 演示 app。覆盖：

  * 主应用 OpenAPI 完整路由表：路径 + 方法零重名、operationId 零重复；C6 14 条
    ``/api/v2/projects/*`` 与 C7 17 条 ``/api/v2/connector/*`` 全部已挂载；
  * ``ais/server.py`` 相对挂载基线 ``461d5fd`` 精确 ``+18/-0`` 行（C6 3 行 + C7 3 行 + 后续统一挂载 D 系列棒 D2/D3/D4/D7 12 行），
    11 个受保护文件严格 0 字节改动；
  * C6 经主应用全流程：建项目 → 提交不可变快照 v1/v2 → 从历史版本切分支 → 分支提交 →
    diff → 无损安全回退 → 回退到当前头 409 → 完整性自检；篡改检出
    ``409 VERSION_CORRUPTED``；软删归档拒写 ``409 PROJECT_ARCHIVED`` 且不删文件、可恢复；
    路径穿越 ``400``；
  * C7 经主应用：默认 ``/api/v2/connector/status`` 仍 ``default_connector_enabled=false``、
    ``real_cloud_connected=false``、``real_cad_connected=false``、``loopback_only=true``；
    未启用时敏感动作 fail-closed（未签名领单 401、未注册租户提交 400、未知连接器 404、
    本地连接器默认 ``enabled=false`` 零请求）；显式注入调度器并启用后，经主应用
    HTTP 走完「提交 → 领单 → 心跳 → 执行 → 完成 → 结算 → 审计/不变量 verify()」全闭环；
  * C6 与 C7 同进程跨模块零污染（C6 只写 ``projects_workbench/``，C7 纯内存零落盘）；
  * 原有 11 个 Web UI tab 与 ``/api/v2/{engines,export,intake,render,bridge,drawing,
    engineering,variants,assembly,templates,knowledge-base}`` 以及既有 ``/api/*`` 路由零回归；
  * 零外呼：拦截 ``socket.socket.connect`` 全程 0 次。

边界：零新依赖、零真实云服务、零真实密钥（HMAC 凭据为测试期临时随机字节）、零本机路径。
"""

from __future__ import annotations

import json
import socket
import subprocess
import warnings
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ais.api_connector import CONNECTOR_API_PREFIX, MOUNTED_IN_SERVER as CONNECTOR_MOUNTED
from ais.api_projects import MOUNTED_IN_SERVER as PROJECTS_MOUNTED
from ais.api_projects import ROUTER_PREFIX as PROJECTS_PREFIX
from ais.cloud.connector_runtime import (
    AUTH_HEADERS_MISSING,
    CONNECTOR_DISABLED,
    JOB_COMPLETED,
    PATH_CLAIM,
    SIGNATURE_INVALID,
    CloudJobDispatcher,
    InjectedTaskExecutor,
    LocalConnectorRuntime,
    build_signed_headers,
    deterministic_echo_task,
)
from ais.config import load_settings
from ais.server import app as module_app
from ais.server import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
MOUNT_BASE_COMMIT = "461d5fdb3af3164e62c3cf1762319252d3b28a4c"
SECRET = b"mount-e2e-secret-0123456789abcdef"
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

C6_ROUTES = {
    ("GET", "/api/v2/projects"),
    ("POST", "/api/v2/projects"),
    ("GET", "/api/v2/projects/{project_id}"),
    ("PATCH", "/api/v2/projects/{project_id}"),
    ("DELETE", "/api/v2/projects/{project_id}"),
    ("POST", "/api/v2/projects/{project_id}/restore"),
    ("GET", "/api/v2/projects/{project_id}/branches"),
    ("POST", "/api/v2/projects/{project_id}/branches"),
    ("GET", "/api/v2/projects/{project_id}/versions"),
    ("POST", "/api/v2/projects/{project_id}/versions"),
    ("GET", "/api/v2/projects/{project_id}/versions/{version_id}"),
    ("GET", "/api/v2/projects/{project_id}/diff"),
    ("POST", "/api/v2/projects/{project_id}/rollback"),
    ("GET", "/api/v2/projects/{project_id}/integrity"),
}

C7_ROUTES = {
    ("GET", "/api/v2/connector/status"),
    ("GET", "/api/v2/connector/audit/verify"),
    ("GET", "/api/v2/connector/connectors"),
    ("GET", "/api/v2/connector/connectors/{connector_id}"),
    ("POST", "/api/v2/connector/connectors/{connector_id}/rotate-token"),
    ("POST", "/api/v2/connector/connectors/{connector_id}/revoke-token"),
    ("POST", "/api/v2/connector/jobs"),
    ("POST", "/api/v2/connector/jobs/claim"),
    ("GET", "/api/v2/connector/jobs/{job_id}"),
    ("POST", "/api/v2/connector/jobs/{job_id}/cancel"),
    ("POST", "/api/v2/connector/jobs/{job_id}/heartbeat"),
    ("POST", "/api/v2/connector/jobs/{job_id}/progress"),
    ("POST", "/api/v2/connector/jobs/{job_id}/complete"),
    ("POST", "/api/v2/connector/jobs/{job_id}/fail"),
    ("POST", "/api/v2/connector/jobs/{job_id}/cancel-confirm"),
    ("POST", "/api/v2/connector/settlements/{settle_entry_id}/reverse"),
    ("POST", "/api/v2/connector/maintenance/reap-leases"),
}

# 既有路由组抽样（原始 11 tab + C1/C2/C4/C5 时代路由），用于零回归冒烟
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
    "/api/projects",
    "/api/health",
    "/api/approvals",
)

WEB_UI_TABS = (
    "workbench",
    "advisor",
    "compare",
    "interference",
    "drawing-svg",
    "bom",
    "bridge",
    "templates",
    "estimate",
    "tolerance",
    "render",
)


# =========================================================================== #
# 辅助
# =========================================================================== #
class FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> float:
        self.t += float(seconds)
        return self.t


def make_main_app(tmp_path: Path) -> FastAPI:
    """用隔离的临时 data_dir 构造主应用（enable_live_vlm=False，零外呼）。"""
    settings = load_settings(root=tmp_path, env={})
    return create_app(settings=settings, enable_live_vlm=False)


def make_dispatcher(clock: FakeClock) -> CloudJobDispatcher:
    disp = CloudJobDispatcher(clock=clock, rng_sample=0.5, skew_seconds=300.0)
    disp.register_tenant("tenant-a", plan="free")
    return disp


def make_testclient_transport(client: TestClient):
    def transport(method: str, path: str, headers: dict[str, str], body: bytes) -> tuple[int, dict[str, Any]]:
        response = client.request(method, path, headers=headers, content=body)
        return response.status_code, response.json()

    return transport


def all_files_under(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()}


# =========================================================================== #
# 1) 主应用路由表 + 精确挂载行数守卫
# =========================================================================== #
def test_main_app_route_table_unique_and_c6_c7_mounted(tmp_path: Path):
    app = make_main_app(tmp_path)
    assert isinstance(app, FastAPI)
    assert isinstance(module_app, FastAPI)
    assert PROJECTS_MOUNTED is True
    assert CONNECTOR_MOUNTED is True
    assert PROJECTS_PREFIX == "/api/v2/projects"
    assert CONNECTOR_API_PREFIX == "/api/v2/connector"

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        schema = app.openapi()
    dup_warnings = [str(w.message) for w in caught if "Duplicate Operation ID" in str(w.message)]
    assert dup_warnings == [], f"OpenAPI duplicate operationId warnings: {dup_warnings}"

    paths = schema["paths"]
    pairs: list[tuple[str, str]] = []
    operation_ids: list[str] = []
    for path, methods in paths.items():
        for method, op in methods.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            pairs.append((method.upper(), path))
            if isinstance(op, dict) and op.get("operationId"):
                operation_ids.append(str(op["operationId"]))

    # 路径 + 方法组合零重名；operationId 零重复
    assert len(pairs) == len(set(pairs)), "duplicate (method, path) in main app OpenAPI"
    assert len(operation_ids) == len(set(operation_ids)), "duplicate operationId in main app OpenAPI"
    pair_set = set(pairs)

    # C6 14 条 + C7 17 条全部挂载在主应用 OpenAPI 里（不是独立 app）
    assert len(C6_ROUTES) == 14 and len(C7_ROUTES) == 17
    assert C6_ROUTES <= pair_set, f"missing C6 routes: {sorted(C6_ROUTES - pair_set)}"
    assert C7_ROUTES <= pair_set, f"missing C7 routes: {sorted(C7_ROUTES - pair_set)}"

    # 既有路由组全部仍在
    for prefix in LEGACY_ROUTE_GROUPS:
        assert any(p.startswith(prefix) for _m, p in pair_set), f"legacy route group missing: {prefix}"

    # C6 / C7 路由与既有路由零重叠（除各自内部）
    c6_paths = {p for _m, p in C6_ROUTES}
    c7_paths = {p for _m, p in C7_ROUTES}
    assert not (c6_paths & c7_paths)
    routed_prefixes = {p.split("/")[1:4] and "/".join(p.split("/")[:4]) for _m, p in pair_set}
    assert "/api/v2/projects" in routed_prefixes and "/api/v2/connector" in routed_prefixes


def test_server_py_mount_delta_c6_c7_then_d_series_and_protected_files_untouched():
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
    assert parts[0] == "18" and parts[1] == "0", f"ais/server.py must be exactly +18/-0 vs mount base: {numstat.stdout}"

    # 新增的 18 行必须是 C6 + C7 的 3+3 挂载行与后续 D2/D3/D4/D7 的 3×4 挂载行（只增不删、无夹带）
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
        "from ais.api_connector import build_connector_router",
        "from ais.api_docs_gen import build_docs_gen_router",
        "from ais.api_export_d3 import build_export_d3_router",
        "from ais.api_prompt_eng import build_prompt_eng_router",
        "from ais.api_projects import build_projects_router",
        "    # C6 项目 / 版本工作台: 不可变快照、分支、diff、安全回退（本地 JSON，零外呼）",
        "    app.include_router(build_projects_router())",
        "    # C7 本地连接器 ↔ 云端任务: 回环 HMAC-SHA256 签名链路（默认禁用、零真实云 / CAD）",
        "    app.include_router(build_connector_router())",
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
    assert server_src.count("from ais.api_projects import build_projects_router") == 1
    assert server_src.count("from ais.api_connector import build_connector_router") == 1
    assert server_src.count("app.include_router(build_projects_router())") == 1
    assert server_src.count("app.include_router(build_connector_router())") == 1


# =========================================================================== #
# 2) C6 经主应用：项目 / 版本全流程
# =========================================================================== #
def test_main_app_c6_full_flow_create_commit_branch_diff_rollback_integrity(tmp_path: Path):
    app = make_main_app(tmp_path)
    client = TestClient(app)
    root = tmp_path / "data" / "projects_workbench"

    # 建项目
    r = client.post(PROJECTS_PREFIX, json={"name": "支架", "description": "主应用 E2E", "project_id": "proj-e2e"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True and body["module"] == "project_version_workbench"
    assert body["project"]["project_id"] == "proj-e2e" and body["project"]["archived"] is False
    # 重复项目 → 409
    dup = client.post(PROJECTS_PREFIX, json={"name": "重复", "project_id": "proj-e2e"})
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "PROJECT_EXISTS"
    # 列表可见
    lst = client.get(PROJECTS_PREFIX)
    assert lst.status_code == 200 and lst.json()["count"] == 1

    # 提交不可变快照 v1 / v2
    v1_body = {
        "params": {"alpha": 1, "beta": [2, 3], "note": "x"},
        "metrics": {"mass_g": 10.5, "vol": 3},
        "checks": {"closed": "pass"},
        "message": "v1 baseline",
    }
    v2_body = {
        "params": {"alpha": 2, "beta": [2, 4], "extra": True},
        "metrics": {"mass_g": 12.0, "vol": 3},
        "checks": {"closed": "fail", "new": "warn"},
        "message": "v2 tweak",
    }
    r1 = client.post(f"{PROJECTS_PREFIX}/proj-e2e/versions", json=v1_body)
    assert r1.status_code == 200, r1.text
    v1 = r1.json()["version"]
    assert v1["version_id"] == "v1" and v1["branch"] == "main" and v1["parent_version_id"] is None
    v1_hash = v1["content_hash"]
    assert len(v1_hash) == 64
    v1_file = root / "proj-e2e" / "versions" / "v1.json"
    v1_bytes_before = v1_file.read_bytes()

    r2 = client.post(f"{PROJECTS_PREFIX}/proj-e2e/versions", json=v2_body)
    assert r2.status_code == 200, r2.text
    v2 = r2.json()["version"]
    assert v2["version_id"] == "v2" and v2["parent_version_id"] == "v1"
    # 不可变：提交 v2 后 v1 文件逐字节不变
    assert v1_file.read_bytes() == v1_bytes_before

    # 从历史版本 v1 切分支 exp 并在分支上提交 v3
    br = client.post(f"{PROJECTS_PREFIX}/proj-e2e/branches", json={"name": "exp", "from_version_id": "v1", "note": "实验分支"})
    assert br.status_code == 200, br.text
    assert br.json()["branch"]["head_version_id"] == "v1" and br.json()["branch"]["created_from_version_id"] == "v1"
    rexp = client.post(
        f"{PROJECTS_PREFIX}/proj-e2e/versions",
        json={"branch": "exp", "params": {"alpha": 3, "beta": [2, 3]}, "message": "exp1"},
    )
    assert rexp.status_code == 200, rexp.text
    assert rexp.json()["version"]["version_id"] == "v3" and rexp.json()["version"]["branch"] == "exp"

    # 分支列表 + 分支过滤版本
    branches = client.get(f"{PROJECTS_PREFIX}/proj-e2e/branches").json()
    assert branches["count"] == 2 and {b["name"] for b in branches["branches"]} == {"main", "exp"}
    exp_versions = client.get(f"{PROJECTS_PREFIX}/proj-e2e/versions?branch=exp").json()
    assert [v["version_id"] for v in exp_versions["versions"]] == ["v1", "v3"]
    main_versions = client.get(f"{PROJECTS_PREFIX}/proj-e2e/versions?branch=main").json()
    assert [v["version_id"] for v in main_versions["versions"]] == ["v1", "v2"]

    # 结构化 diff（v1 → v2）
    diff = client.get(f"{PROJECTS_PREFIX}/proj-e2e/diff?from=v1&to=v2")
    assert diff.status_code == 200, diff.text
    d = diff.json()["diff"]
    assert d["identical"] is False
    changed_params = {c["path"]: c for c in d["params"]["changed"]}
    assert changed_params["alpha"]["from"] == 1 and changed_params["alpha"]["to"] == 2
    assert changed_params["beta"]["from"] == [2, 3] and changed_params["beta"]["to"] == [2, 4]
    assert [a["path"] for a in d["params"]["added"]] == ["extra"]
    assert [r0["path"] for r0 in d["params"]["removed"]] == ["note"]
    assert d["metrics"]["changed"][0]["key"] == "mass_g" and d["metrics"]["changed"][0]["delta"] == pytest.approx(1.5)
    assert d["checks"]["regressions"] == ["closed"] and d["params"]["total_changes"] == 4

    # 无损安全回退：main 从 v2 回退到 v1 → 新增 v4 快照，旧版本全部保留
    rb = client.post(f"{PROJECTS_PREFIX}/proj-e2e/rollback", json={"branch": "main", "target_version_id": "v1", "message": "back to v1"})
    assert rb.status_code == 200, rb.text
    rb_body = rb.json()
    assert rb_body["target_version_id"] == "v1" and rb_body["previous_head_version_id"] == "v2"
    assert rb_body["history_preserved"] is True
    v4 = rb_body["version"]
    assert v4["version_id"] == "v4" and v4["rolled_back_from"] == "v1" and v4["parent_version_id"] == "v2"
    assert v4["params"] == v1_body["params"] and v4["metrics"] == v1_body["metrics"]
    for vid in ("v1", "v2", "v3", "v4"):
        assert (root / "proj-e2e" / "versions" / f"{vid}.json").is_file(), vid
    # 回退不销毁历史：v2 仍可按内容哈希完整读回
    v2_again = client.get(f"{PROJECTS_PREFIX}/proj-e2e/versions/v2")
    assert v2_again.status_code == 200 and v2_again.json()["version"]["content_hash"] == v2["content_hash"]

    # 回退到当前头 → 409 ALREADY_AT_TARGET
    noop = client.post(f"{PROJECTS_PREFIX}/proj-e2e/rollback", json={"branch": "main", "target_version_id": "v4"})
    assert noop.status_code == 409 and noop.json()["error"]["code"] == "ALREADY_AT_TARGET"

    # 完整性自检：4 个版本（v1/v2/v3/v4）全部有效
    integrity = client.get(f"{PROJECTS_PREFIX}/proj-e2e/integrity")
    assert integrity.status_code == 200
    ig = integrity.json()["integrity"]
    assert ig["ok"] is True and ig["checked_versions"] == 4 and ig["valid_versions"] == 4 and ig["corrupted"] == []

    # 与旧版 Phase 1 项目存储完全隔离（/api/projects 仍为空，/api/v2/projects 有 1 个）
    legacy = client.get("/api/projects")
    assert legacy.status_code == 200 and legacy.json() == {"projects": [], "count": 0}
    assert client.get(PROJECTS_PREFIX).json()["count"] == 1


def test_main_app_c6_tamper_archive_restore_and_path_traversal(tmp_path: Path):
    app = make_main_app(tmp_path)
    client = TestClient(app)
    root = tmp_path / "data" / "projects_workbench"

    assert client.post(PROJECTS_PREFIX, json={"name": "p", "project_id": "proj-sec"}).status_code == 200
    assert client.post(f"{PROJECTS_PREFIX}/proj-sec/versions", json={"params": {"alpha": 1}}).status_code == 200
    assert client.post(f"{PROJECTS_PREFIX}/proj-sec/versions", json={"params": {"alpha": 2}}).status_code == 200

    # 篡改 v2 快照字段 → 409 VERSION_CORRUPTED（stored_hash != expected_hash）
    v2_file = root / "proj-sec" / "versions" / "v2.json"
    original_v2_bytes = v2_file.read_bytes()
    tampered = json.loads(original_v2_bytes.decode("utf-8"))
    tampered["params"]["alpha"] = 999
    v2_file.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    r = client.get(f"{PROJECTS_PREFIX}/proj-sec/versions/v2")
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "VERSION_CORRUPTED" and err["stored_hash"] != err["expected_hash"]
    # 其它未篡改版本仍可读；完整性自检准确报出 v2 损坏
    assert client.get(f"{PROJECTS_PREFIX}/proj-sec/versions/v1").status_code == 200
    ig = client.get(f"{PROJECTS_PREFIX}/proj-sec/integrity").json()["integrity"]
    assert ig["ok"] is False and [c["version_id"] for c in ig["corrupted"]] == ["v2"]
    # 篡改态下继续写入也被拒（损坏头版本 409 VERSION_CORRUPTED，fail-closed）
    blocked = client.post(f"{PROJECTS_PREFIX}/proj-sec/versions", json={"params": {"alpha": 5}})
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "VERSION_CORRUPTED"
    # 还原原始快照字节后完整性恢复（仅测试夹具还原，产品代码不会自动回滚被篡改文件）
    v2_file.write_bytes(original_v2_bytes)
    assert client.get(f"{PROJECTS_PREFIX}/proj-sec/integrity").json()["integrity"]["ok"] is True

    # 软删 = 仅归档：文件一个不删；默认列表隐藏；拒写 409 PROJECT_ARCHIVED；可恢复
    before_files = all_files_under(root / "proj-sec")
    dl = client.delete(f"{PROJECTS_PREFIX}/proj-sec")
    assert dl.status_code == 200 and dl.json()["soft_delete"] is True and dl.json()["files_removed"] is False
    assert all_files_under(root / "proj-sec") == before_files
    assert client.get(PROJECTS_PREFIX).json()["count"] == 0
    assert client.get(f"{PROJECTS_PREFIX}?include_archived=true").json()["count"] == 1
    w = client.post(f"{PROJECTS_PREFIX}/proj-sec/versions", json={"params": {"alpha": 3}})
    assert w.status_code == 409 and w.json()["error"]["code"] == "PROJECT_ARCHIVED"
    w_rb = client.post(f"{PROJECTS_PREFIX}/proj-sec/rollback", json={"branch": "main", "target_version_id": "v1"})
    assert w_rb.status_code == 409 and w_rb.json()["error"]["code"] == "PROJECT_ARCHIVED"
    rs = client.post(f"{PROJECTS_PREFIX}/proj-sec/restore")
    assert rs.status_code == 200 and rs.json()["project"]["archived"] is False
    w2 = client.post(f"{PROJECTS_PREFIX}/proj-sec/versions", json={"params": {"alpha": 4}})
    assert w2.status_code == 200 and w2.json()["version"]["version_id"] == "v3"

    # 路径穿越：project_id / 分支名 400 PATH_TRAVERSAL_DETECTED；URL 编码穿越不落任何文件
    bad_id = client.post(PROJECTS_PREFIX, json={"name": "evil", "project_id": "../evil"})
    assert bad_id.status_code == 400 and bad_id.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    bad_branch = client.post(f"{PROJECTS_PREFIX}/proj-sec/branches", json={"name": "../x"})
    assert bad_branch.status_code == 400 and bad_branch.json()["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    raw_traversal = client.get(PROJECTS_PREFIX + "/..%2fetc/versions")
    assert raw_traversal.status_code in (400, 404) and "root:" not in raw_traversal.text
    raw_version = client.get(f"{PROJECTS_PREFIX}/proj-sec/versions/..%2fv1")
    assert raw_version.status_code in (400, 404)
    assert not (tmp_path / "evil").exists() and not (tmp_path.parent / "evil").exists()


# =========================================================================== #
# 3) C7 经主应用：默认诚实 + 默认禁用 fail-closed
# =========================================================================== #
def test_main_app_c7_default_status_honest_and_disabled_fail_closed(tmp_path: Path):
    app = make_main_app(tmp_path)
    client = TestClient(app)

    # 默认状态：主应用挂载后仍诚实声明零真实云 / 零真实 CAD / 回环专用 / 默认禁用
    r = client.get(f"{CONNECTOR_API_PREFIX}/status")
    assert r.status_code == 200, r.text
    st = r.json()
    assert st["ok"] is True and st["module"] == "connector"
    assert st["mounted_in_server"] is True
    assert st["loopback_only"] is True
    assert st["real_cloud_connected"] is False
    assert st["real_cad_connected"] is False
    assert st["default_connector_enabled"] is False
    assert st["local_connector"] is None  # 主应用未创建/未启用本地连接器
    d = st["dispatcher"]
    assert d["runtime_version"] == "connector.v1"
    assert d["loopback_only"] is True and d["real_cloud_connected"] is False and d["real_cad_connected"] is False
    assert d["default_connector_enabled"] is False and d["connector_count"] == 0 and d["tenants"] == []

    # 空调度器：审计链完整、零事件、零连接器
    av = client.get(f"{CONNECTOR_API_PREFIX}/audit/verify")
    assert av.status_code == 200 and av.json()["ok"] is True and av.json()["audit_chain_ok"] is True
    assert av.json()["invariant_violations"] == [] and av.json()["audit_event_count"] == 0
    assert client.get(f"{CONNECTOR_API_PREFIX}/connectors").json()["connectors"] == []

    # 未启用 / 未注入凭据时的敏感动作全部 fail-closed
    claim_unsigned = client.post(f"{CONNECTOR_API_PREFIX}/jobs/claim", content=b"{}")
    assert claim_unsigned.status_code == 401 and claim_unsigned.json()["code"] == AUTH_HEADERS_MISSING
    claim_partial = client.post(f"{CONNECTOR_API_PREFIX}/jobs/claim", headers={"X-AIS-Connector-Id": "ghost"}, content=b"{}")
    assert claim_partial.status_code == 401 and claim_partial.json()["code"] == AUTH_HEADERS_MISSING
    submit_ghost = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs",
        json={
            "tenant_id": "ghost-tenant",
            "project_id": "p",
            "dimension": "exports",
            "amount": 1.0,
            "idempotency_key": "k-ghost",
            "params": {"task": {"a": 1}},
        },
    )
    assert submit_ghost.status_code == 400 and submit_ghost.json()["ok"] is False
    assert "未注册" in submit_ghost.json()["message"]
    rotate_ghost = client.post(f"{CONNECTOR_API_PREFIX}/connectors/ghost/rotate-token", json={})
    assert rotate_ghost.status_code == 404
    reverse_ghost = client.post(
        f"{CONNECTOR_API_PREFIX}/settlements/ghost-entry/reverse",
        json={"tenant_id": "ghost-tenant", "idempotency_key": "rev-1", "reason": "x"},
    )
    assert reverse_ghost.status_code == 403  # 默认 editor 无权冲正，fail-closed
    # 被拒动作只留审计痕迹，不产生任何连接器 / 租户 / 任务 / 不变量破坏
    st2 = client.get(f"{CONNECTOR_API_PREFIX}/status").json()["dispatcher"]
    assert st2["connector_count"] == 0 and st2["tenants"] == []
    av2 = client.get(f"{CONNECTOR_API_PREFIX}/audit/verify").json()
    assert av2["ok"] is True and av2["audit_violations"] == [] and av2["invariant_violations"] == []
    no_job = client.get(f"{CONNECTOR_API_PREFIX}/jobs/ghost-job?tenant_id=ghost-tenant")
    assert no_job.status_code == 404 and no_job.json()["code"] == "JOB_NOT_FOUND"

    # 本地连接器默认构造 enabled=False：零凭据 / 零传输也不发任何请求
    conn = LocalConnectorRuntime(connector_id="conn-local", tenant_id="tenant-a")
    cs = conn.status()
    assert cs["enabled"] is False and cs["real_cloud_connected"] is False and cs["real_cad_connected"] is False
    assert cs["loopback_only"] is True and cs["execution_source"] == "unconfigured"
    run = conn.run_once()
    assert run.outcome == "disabled" and run.code == CONNECTOR_DISABLED and run.http_status == 403
    assert conn.requests_sent == 0


# =========================================================================== #
# 4) C7 经主应用：启用后签名全闭环（提交→领单→心跳→执行→结算→verify）
# =========================================================================== #
def test_main_app_c7_enabled_signed_full_loop_closed_loop(tmp_path: Path):
    app = make_main_app(tmp_path)
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = disp.register_connector("tenant-a", "conn-local", secret=SECRET)
    # 文档化注入点：主应用通过 app.state.connector_dispatcher 接入调度器（仍是主应用路由）
    app.state.connector_dispatcher = disp
    client = TestClient(app)

    st = client.get(f"{CONNECTOR_API_PREFIX}/status").json()
    assert st["mounted_in_server"] is True and st["loopback_only"] is True
    assert st["real_cloud_connected"] is False and st["real_cad_connected"] is False
    assert st["default_connector_enabled"] is False
    assert st["dispatcher"]["tenants"] == ["tenant-a"] and st["dispatcher"]["connector_count"] == 1

    # 安全仍生效：未签名 / 签名与 body 不匹配 → 401，零副作用
    assert client.post(f"{CONNECTOR_API_PREFIX}/jobs/claim", content=b"{}").status_code == 401
    headers = build_signed_headers(
        cred, method="POST", path=PATH_CLAIM, body=b"{}", timestamp=int(clock()), nonce="nonce-e2e-tamper-01"
    )
    tampered = client.post(f"{CONNECTOR_API_PREFIX}/jobs/claim", headers=headers, content=b'{"x":1}')
    assert tampered.status_code == 401 and tampered.json()["code"] == SIGNATURE_INVALID

    # 用户侧提交（主应用 HTTP）：RBAC + 配额预占 + 幂等
    submit_body = {
        "tenant_id": "tenant-a",
        "actor_id": "user-editor",
        "role": "editor",
        "project_id": "proj-c7",
        "dimension": "exports",
        "amount": 1.0,
        "idempotency_key": "idem-e2e-1",
        "params": {"task": {"alpha": 1, "beta": [2, 3]}},
    }
    sub = client.post(f"{CONNECTOR_API_PREFIX}/jobs", json=submit_body)
    assert sub.status_code == 200, sub.text
    sb = sub.json()
    assert sb["ok"] is True and sb["job_status"] == "queued" and sb["replayed"] is False
    job_id = sb["job_id"] and sb["job_id"]
    assert job_id and sb["reserve_entry_id"] and sb["trace_id"]
    assert disp.contract.ledger("tenant-a").used("exports") == pytest.approx(1.0)
    # 幂等重放：同 key 再次提交 → replayed=True 同一 job_id，不重复预占
    replay = client.post(f"{CONNECTOR_API_PREFIX}/jobs", json=submit_body)
    assert replay.status_code == 200 and replay.json()["replayed"] is True and replay.json()["job_id"] == job_id
    assert disp.contract.ledger("tenant-a").used("exports") == pytest.approx(1.0)

    # 连接器侧（本地进程内，经主应用 TestClient 回环，无真实 TCP）：领单→心跳→执行→完成→结算
    conn = LocalConnectorRuntime(
        connector_id="conn-local",
        tenant_id="tenant-a",
        credential=cred,
        transport=make_testclient_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    run = conn.run_once(actual=0.5)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED and run.http_status == 200, run
    assert run.job_id == job_id and run.execution_source == "injected_task"
    assert list(run.steps) == [
        "claim_requested",
        "claimed",
        "started",
        "validate",
        "digest",
        "executed",
        "complete_reported",
    ]
    assert run.result_sha256 and len(run.result_sha256) == 64 and run.settle_entry_id

    # 查询任务：succeeded + 心跳 + 完成元数据 + 实际结算 0.5（多退少补）
    got = client.get(f"{CONNECTOR_API_PREFIX}/jobs/{job_id}?tenant_id=tenant-a")
    assert got.status_code == 200, got.text
    g = got.json()
    assert g["job"]["status"] == "succeeded" and g["job"]["attempts"] == 1
    assert g["heartbeat_count"] >= 3 and g["progress"]["progress"] == pytest.approx(75.0)
    comp = g["completion"]
    assert comp["execution_source"] == "injected_task"
    assert comp["sha256"] == run.result_sha256 and comp["settle_entry_id"] == run.settle_entry_id
    assert comp["actual"] == pytest.approx(0.5)
    entries = disp.contract.ledger("tenant-a").entries()
    assert [e.kind for e in entries] == ["reserve", "settle"]
    assert entries[1].amount == pytest.approx(0.5)
    assert disp.contract.ledger("tenant-a").used("exports") == pytest.approx(0.5)

    # 审计哈希链 + 全链路不变量 verify() 全过
    av = client.get(f"{CONNECTOR_API_PREFIX}/audit/verify")
    assert av.status_code == 200
    avb = av.json()
    assert avb["ok"] is True and avb["code"] == "OK" and avb["audit_chain_ok"] is True
    assert avb["audit_violations"] == [] and avb["invariant_violations"] == []
    assert avb["audit_event_count"] > 0
    assert disp.verify() == () and disp.verify_audit_chain() == ()
    assert disp.contract.ledger("tenant-a").verify_invariants() == ()

    # 闭环后状态仍诚实：零真实云 / 零真实 CAD / 回环专用
    st_after = client.get(f"{CONNECTOR_API_PREFIX}/status").json()
    assert st_after["real_cloud_connected"] is False and st_after["real_cad_connected"] is False
    assert st_after["loopback_only"] is True and st_after["default_connector_enabled"] is False


# =========================================================================== #
# 5) 同进程 C6 + C7 跨模块零污染 + 零外呼
# =========================================================================== #
def test_c6_c7_cross_module_isolation_and_zero_outbound_sockets(tmp_path: Path, monkeypatch):
    app = make_main_app(tmp_path)
    clock = FakeClock()
    disp = make_dispatcher(clock)
    cred = disp.register_connector("tenant-a", "conn-local", secret=SECRET)
    app.state.connector_dispatcher = disp
    client = TestClient(app)

    # C6：建项目 + 提交 v1（落在 isolated data_dir 的 projects_workbench/ 下）
    assert client.post(PROJECTS_PREFIX, json={"name": "隔离测试", "project_id": "proj-iso"}).status_code == 200
    assert client.post(f"{PROJECTS_PREFIX}/proj-iso/versions", json={"params": {"alpha": 1}}).status_code == 200
    c6_files_before = all_files_under(tmp_path)
    assert any("projects_workbench" in f for f in c6_files_before)

    # 拦截所有 socket.connect：后续主应用全部请求（C6 + C7 全闭环）必须 0 次外呼
    connects: list[Any] = []

    def blocked_connect(self, address):  # type: ignore[no-untyped-def]
        connects.append(address)
        raise AssertionError(f"unexpected outbound socket.connect: {address!r}")

    monkeypatch.setattr(socket.socket, "connect", blocked_connect)

    assert client.get("/api/health").status_code == 200
    assert client.get(PROJECTS_PREFIX).json()["count"] == 1
    assert client.get(f"{CONNECTOR_API_PREFIX}/status").status_code == 200

    sub = client.post(
        f"{CONNECTOR_API_PREFIX}/jobs",
        json={
            "tenant_id": "tenant-a",
            "actor_id": "user-editor",
            "role": "editor",
            "project_id": "proj-iso",
            "dimension": "exports",
            "amount": 1.0,
            "idempotency_key": "idem-iso-1",
            "params": {"task": {"only": "memory"}},
        },
    )
    assert sub.status_code == 200 and sub.json()["ok"] is True
    conn = LocalConnectorRuntime(
        connector_id="conn-local",
        tenant_id="tenant-a",
        credential=cred,
        transport=make_testclient_transport(client),
        executor=InjectedTaskExecutor(deterministic_echo_task),
        clock=clock,
        enabled=True,
    )
    run = conn.run_once(actual=0.25)
    assert run.outcome == "completed" and run.code == JOB_COMPLETED
    assert client.get(f"{CONNECTOR_API_PREFIX}/audit/verify").json()["ok"] is True
    assert disp.verify() == ()
    assert connects == [], f"unexpected outbound connects: {connects!r}"

    # 跨模块零污染：C7 纯内存不落盘（文件集合与 C7 前一致），C6 数据完好且与旧存储互不可见
    assert all_files_under(tmp_path) == c6_files_before
    ig = client.get(f"{PROJECTS_PREFIX}/proj-iso/integrity").json()["integrity"]
    assert ig["ok"] is True and ig["checked_versions"] == 1 and ig["corrupted"] == []
    assert client.get("/api/projects").json() == {"projects": [], "count": 0}
    assert client.get(PROJECTS_PREFIX).json()["count"] == 1
    # C6 项目 ID 不会被误注册成云端租户 / 连接器
    d = client.get(f"{CONNECTOR_API_PREFIX}/status").json()["dispatcher"]
    assert d["tenants"] == ["tenant-a"] and d["connector_count"] == 1
    assert "proj-iso" not in json.dumps(d)


# =========================================================================== #
# 6) 原有 11 个 Web UI tab 与既有路由组零回归
# =========================================================================== #
def test_main_app_legacy_web_ui_tabs_and_route_groups_no_regression(tmp_path: Path):
    app = make_main_app(tmp_path)
    client = TestClient(app)

    # 首页 11 个 tab 全部还在
    idx = client.get("/")
    assert idx.status_code == 200
    for tab in WEB_UI_TABS:
        assert f'data-tab="{tab}"' in idx.text, f"missing Web UI tab {tab}"
    assert idx.text.count('class="tab-btn') == 11

    # 静态资源可取
    for asset in ("phase_panels.js", "app.js", "styles.css", "i18n.js"):
        assert client.get(f"/static/{asset}").status_code == 200, asset

    # 各既有路由组只读端点 200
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
    ]
    for path in read_only:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} -> {resp.status_code}: {resp.text[:200]}"
    assert client.get("/api/health").json()["status"] == "ok"

    # 既有默认 fail-closed 开关零回归（未开环境变量时仍拒绝）
    assert client.post("/api/v2/render/execute", json={"preset": "studio", "source_file": "part.glb"}).status_code == 403
    assert (
        client.post(
            "/api/v2/engines/execute",
            json={"engine": "openscad", "shape": "box", "params": {"length_mm": 10, "width_mm": 10, "height_mm": 10}},
        ).status_code
        == 403
    )
    bridge_exec = client.post("/api/v2/bridge/execute", json={})
    assert bridge_exec.status_code in (401, 403, 422)  # 未提供必需字段 / 默认未授权，绝不伪执行
