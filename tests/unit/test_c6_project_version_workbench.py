"""C6 项目 / 版本工作台（分支 / 对比 / 回退）：纯 stdlib 持久化引擎 + API 单测。

覆盖：
  * 项目生命周期：创建（自动 / 显式 ID）、列表排序、重命名 / 改描述、软删（归档，
    绝不删除磁盘文件）、恢复、归档态写操作拒绝。
  * 不可变版本快照：``commit_version`` 字段完整、父版本 / 分支 / 时间戳 / 作者 / 备注 /
    params / metrics / checks、独立复算 SHA-256、旧版本文件字节不变、并发期望头校验。
  * 命名分支：从任意历史版本切分支、双分支并行演化、父链祖先列表、数字序 v1..v11、
    重复 / 非法分支名拒绝。
  * 结构化 diff：跨分支参数增 / 删 / 改（数值 delta、bool/int 区分、嵌套展开、列表原子、
    类型变化）、指标 delta / delta_percent、检查状态 pass→fail / fail→pass 归类、
    相同版本 identical、键序无关的确定性输出。
  * 安全回退：新增回退快照（``rolled_back_from``），旧历史 100% 保留，可多次回退 /
    回退到回退快照 / 再向前切；回退到当前头 409；跨分支回退。
  * 磁盘完整性：篡改 params / checks / message / content_hash、坏 JSON、版本号错位
    全部命中 ``VERSION_CORRUPTED``（409）；恢复原字节即恢复可读；``verify_integrity``
    检测父链缺失与分支头缺失。
  * 路径安全：路径穿越 / 非法 ID（400）、符号链接逃逸（项目目录 / project.json /
    versions 目录 / 版本文件 → 403 PATH_NOT_ALLOWED）、列表跳过符号链接目录。
  * 原子写：失败不留临时文件、不留半截文件、不破坏原 project.json / 头指针；正常写入
    的临时文件与目标同目录且清理干净。
  * 持久化：新实例 + 全新子进程从磁盘读回一致；无内存缓存。
  * API（FastAPI ``TestClient`` 挂载 ``build_projects_router()``）：全部端点 200，
    以及 400 / 403 / 404 / 409 / 422 错误信封；根目录注入（state / AIS_PROJECTS_DIR /
    settings.data_dir）；统一挂载棒起 C6 路由已挂进 ``ais/server.py``（``MOUNTED_IN_SERVER = True``）。
  * 卫生与边界：零新依赖（AST）、socket 拦截下离线可用、新文件无本机路径 / 密钥、
    11 个受保护文件相对基线 74086ca 0 字节改动、``ais/server.py`` 单列只增不删 ≤ +9 行
    （C5 3 行 + C6 挂载 3 行 + C7 挂载 3 行）、PROGRESS 顶部 C6 历史行保留且零本机路径。
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ais.api_projects import (
    MOUNTED_IN_SERVER,
    ROUTER_PREFIX,
    build_projects_router,
)
from ais.projects import workbench as wb_mod
from ais.projects.workbench import (
    CHECK_STATUSES,
    DEFAULT_BRANCH,
    ENV_PROJECTS_DIR,
    MAX_JSON_DEPTH,
    MAX_PARAMS_BYTES,
    MODULE_NAME,
    SCHEMA_VERSION,
    ProjectWorkbench,
    WorkbenchError,
    build_version_diff,
    compute_version_hash,
    diff_versions,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "74086ca6a962cff64e905f1b504a88a54703b962"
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


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
class _Clock:
    """每次调用前进 1 秒的确定性 UTC 时钟。"""

    def __init__(self, start: datetime | None = None):
        self.current = start or datetime(2027, 1, 2, 9, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        value = self.current
        self.current = self.current + timedelta(seconds=1)
        return value


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "workbench_root"


@pytest.fixture
def wb(root: Path) -> ProjectWorkbench:
    return ProjectWorkbench(root, clock=_Clock())


def _err_code(exc_info: pytest.ExceptionInfo[WorkbenchError]) -> tuple[str, int]:
    exc = exc_info.value
    return exc.code, exc.status_code


def _json_files_under(path: Path) -> list[str]:
    return sorted(str(p.relative_to(path)) for p in path.rglob("*") if p.is_file())


def _assert_no_tmp_files(path: Path) -> None:
    leftovers = [str(p) for p in path.rglob("*.tmp")]
    assert leftovers == [], f"temporary files left behind: {leftovers}"


def _make_api(tmp_path: Path, name: str = "api_root"):
    wb = ProjectWorkbench(tmp_path / name, clock=_Clock())
    app = FastAPI()
    app.include_router(build_projects_router())
    app.state.project_workbench = wb
    return TestClient(app), wb


def _error_envelope(resp) -> dict[str, Any]:
    body = resp.json()
    assert body.get("ok") is False, body
    assert body.get("module") == MODULE_NAME, body
    err = body.get("error")
    assert isinstance(err, dict) and isinstance(err.get("code"), str) and isinstance(err.get("message"), str), body
    return body


# --------------------------------------------------------------------------- #
# 1) 项目生命周期：创建 / 列表 / 重命名 / 软删归档 / 恢复
# --------------------------------------------------------------------------- #
def test_create_list_update_archive_restore_and_soft_delete(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    p1 = wb.create_project("  齿轮箱壳体  ", project_id="prj_c6", description="第一版项目")
    assert p1["project_id"] == "prj_c6"
    assert p1["name"] == "齿轮箱壳体"  # 前后空白被裁剪
    assert p1["description"] == "第一版项目"
    assert p1["archived"] is False and p1["archived_at"] is None
    assert p1["default_branch"] == "main"
    assert p1["branch_count"] == 1 and p1["version_count"] == 0
    assert [b["name"] for b in p1["branches"]] == ["main"]
    assert p1["branches"][0]["is_default"] is True
    assert p1["branches"][0]["head_version_id"] is None
    assert p1["created_at"] == p1["updated_at"] == "2027-01-02T09:00:00+00:00"

    p2 = wb.create_project("自动 ID 项目")
    assert re.match(r"^prj_[0-9a-f]{12}$", p2["project_id"])

    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_project("重复", project_id="prj_c6")
    assert _err_code(exc_info) == ("PROJECT_EXISTS", 409)

    listed = wb.list_projects()
    assert [p["project_id"] for p in listed] == [p2["project_id"], "prj_c6"]  # 按 updated_at 倒序

    renamed = wb.rename_project("prj_c6", "齿轮箱壳体 v2")
    assert renamed["name"] == "齿轮箱壳体 v2"
    assert renamed["updated_at"] > p1["updated_at"]
    updated = wb.update_project("prj_c6", description="改过描述")
    assert updated["description"] == "改过描述" and updated["name"] == "齿轮箱壳体 v2"
    with pytest.raises(WorkbenchError) as exc_info:
        wb.update_project("prj_c6")
    assert _err_code(exc_info) == ("INVALID_REQUEST", 422)

    # 软删前先在项目里提交一个版本，确认归档不碰任何既有文件
    v1 = wb.commit_version("prj_c6", params={"size_mm": 10}, message="初始")
    proj_dir = root / "prj_c6"
    before_files = {
        rel: (proj_dir / rel).read_bytes() for rel in _json_files_under(proj_dir)
    }
    assert sorted(before_files) == ["project.json", "versions/v1.json"]

    archived = wb.delete_project("prj_c6")
    assert archived["archived"] is True and archived["archived_at"] is not None
    assert wb.list_projects() == [wb.get_project(p2["project_id"])]
    assert {p["project_id"] for p in wb.list_projects(include_archived=True)} == {"prj_c6", p2["project_id"]}
    assert wb.get_project("prj_c6")["archived"] is True
    # 版本文件与 project.json 均未被删除，版本文件字节也未被改动
    assert (proj_dir / "versions" / "v1.json").read_bytes() == before_files["versions/v1.json"]
    assert sorted(_json_files_under(proj_dir)) == sorted(before_files)

    # 归档态拒绝一切写操作
    for call in (
        lambda: wb.commit_version("prj_c6", params={"size_mm": 11}),
        lambda: wb.create_branch("prj_c6", "experiment", from_version_id=v1["version_id"]),
        lambda: wb.update_project("prj_c6", name="x"),
        lambda: wb.rollback_to("prj_c6", "main", v1["version_id"]),
    ):
        with pytest.raises(WorkbenchError) as exc_info:
            call()
        assert _err_code(exc_info) == ("PROJECT_ARCHIVED", 409)

    # 重复归档幂等（archived_at 不变）
    archived_again = wb.archive_project("prj_c6")
    assert archived_again["archived_at"] == archived["archived_at"]

    restored = wb.restore_project("prj_c6")
    assert restored["archived"] is False and restored["archived_at"] is None
    assert {p["project_id"] for p in wb.list_projects()} == {"prj_c6", p2["project_id"]}
    v2 = wb.commit_version("prj_c6", params={"size_mm": 12})
    assert v2["version_id"] == "v2" and v2["parent_version_id"] == "v1"

    # 只提供软删，不存在硬删入口
    assert not any("hard" in name.lower() and "delete" in name.lower() for name in dir(ProjectWorkbench))


def test_project_validation_and_identifier_whitelist(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    for bad_name in ("", "   ", "x" * 121, 123, "bad\nname", "bad\x00name"):
        with pytest.raises(WorkbenchError) as exc_info:
            wb.create_project(bad_name)
        assert _err_code(exc_info) == ("INVALID_NAME", 422)

    valid = wb.create_project("x" * 120)
    assert valid["name"] == "x" * 120

    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_project("ok", description="d" * 501)
    assert _err_code(exc_info) == ("INVALID_DESCRIPTION", 422)

    traversal_ids = ["../evil", "a/b", "a\\b", "..", "x/../y", "a\x00b", "v1/../../x"]
    for pid in traversal_ids:
        with pytest.raises(WorkbenchError) as exc_info:
            wb.create_project("ok", project_id=pid)
        assert _err_code(exc_info) == ("PATH_TRAVERSAL_DETECTED", 400)
        assert exc_info.value.extra.get("field") == "project_id"

    invalid_ids = ["bad id", ".hidden", "-dash", "_under", "中文ID", "x" * 65, "a.b", ""]
    for pid in invalid_ids:
        with pytest.raises(WorkbenchError) as exc_info:
            wb.create_project("ok", project_id=pid)
        assert _err_code(exc_info) == ("INVALID_PROJECT_ID", 400)

    # 全部被拒后根目录下只有那个合法创建的项目，没有多出任何东西
    assert not root.exists() or [p.name for p in root.iterdir()] == [valid["project_id"]]


# --------------------------------------------------------------------------- #
# 2) 版本快照与哈希
# --------------------------------------------------------------------------- #
def test_commit_version_fields_and_independent_hash_check(root: Path):
    clock = _Clock()
    wb = ProjectWorkbench(root, clock=clock)
    wb.create_project("哈希项目", project_id="prj_hash")
    v1 = wb.commit_version(
        "prj_hash",
        params={"size": {"x": 10, "y": 20}, "wall_mm": 2.0},
        metrics={"mass_g": 50.0, "volume_mm3": 1000},
        checks={"dim_ok": "pass", "runout": "fail"},
        message="  初始版本  ",
        author="  工程师A  ",
    )
    assert v1["schema_version"] == SCHEMA_VERSION
    assert v1["module"] == MODULE_NAME
    assert v1["record_type"] == "version_snapshot"
    assert v1["project_id"] == "prj_hash"
    assert v1["version_id"] == "v1" and v1["sequence"] == 1
    assert v1["branch"] == "main"
    assert v1["parent_version_id"] is None
    assert v1["rolled_back_from"] is None
    assert v1["timestamp"] == "2027-01-02T09:00:01+00:00"  # 09:00:00 被 create_project 用掉
    assert v1["message"] == "初始版本" and v1["author"] == "工程师A"
    assert re.match(r"^[0-9a-f]{64}$", v1["content_hash"])

    # 独立复算 SHA-256：规范化 JSON（sort_keys、紧凑分隔符、UTF-8）去掉 content_hash
    payload = {k: v for k, v in v1.items() if k != "content_hash"}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert v1["content_hash"] == expected == compute_version_hash(v1)

    # 磁盘布局与落盘内容
    version_path = root / "prj_hash" / "versions" / "v1.json"
    assert version_path.is_file()
    on_disk = json.loads(version_path.read_text(encoding="utf-8"))
    assert on_disk == v1
    meta = json.loads((root / "prj_hash" / "project.json").read_text(encoding="utf-8"))
    assert meta["module"] == MODULE_NAME and meta["record_type"] == "project_meta"
    assert meta["branches"]["main"]["head_version_id"] == "v1"

    # 提交 v2 后 v1 文件字节不变、v2 父指针指向 v1
    v1_bytes = version_path.read_bytes()
    v2 = wb.commit_version("prj_hash", params={"size": {"x": 12, "y": 20}, "wall_mm": 2.0})
    assert v2["version_id"] == "v2" and v2["sequence"] == 2 and v2["parent_version_id"] == "v1"
    assert v2["author"] == "local" and v2["message"] == ""
    assert v2["metrics"] == {} and v2["checks"] == {}
    assert version_path.read_bytes() == v1_bytes
    detail = wb.get_project("prj_hash")
    assert detail["version_count"] == 2
    assert detail["branches"][0]["head_version_id"] == "v2"

    # 期望父版本（乐观并发）：匹配才写入，不匹配 409 且不产生新版本
    v3 = wb.commit_version(
        "prj_hash", params={"size": {"x": 12, "y": 20}}, expected_parent_version_id="v2"
    )
    assert v3["version_id"] == "v3" and v3["parent_version_id"] == "v2"
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_hash", params={"x": 1}, expected_parent_version_id="v1")
    assert _err_code(exc_info) == ("HEAD_CONFLICT", 409)
    assert exc_info.value.extra["actual_head_version_id"] == "v3"
    assert wb.get_project("prj_hash")["version_count"] == 3

    # 各类 JSON 值原样往返
    rich = {
        "int": 1,
        "float": 1.0,
        "bool": True,
        "none": None,
        "list": [1, "a", None, {"k": False}],
        "nested": {"k": "值", "arr": [[1, 2], [3]]},
    }
    v4 = wb.commit_version("prj_hash", params=rich)
    assert wb.get_version("prj_hash", v4["version_id"])["params"] == rich


def test_commit_version_validation_errors(root: Path, monkeypatch):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("校验项目", project_id="prj_val")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_missing", params={})
    assert _err_code(exc_info) == ("PROJECT_NOT_FOUND", 404)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", branch="nope", params={})
    assert _err_code(exc_info) == ("BRANCH_NOT_FOUND", 404)

    bad_params: list[Any] = [
        None,
        [1, 2],
        "params",
        3,
        {"x": float("nan")},
        {"x": float("inf")},
        {"x": object()},
        {"x": {1, 2}},
        {1: "non-string-key"},
        {"x": [object()]},
    ]
    for bad in bad_params:
        with pytest.raises(WorkbenchError) as exc_info:
            wb.commit_version("prj_val", params=bad)  # type: ignore[arg-type]
        assert _err_code(exc_info) == ("INVALID_PARAMS", 422)

    # 嵌套深度上限
    deep: dict[str, Any] = {"leaf": 1}
    for _ in range(MAX_JSON_DEPTH + 1):
        deep = {"n": deep}
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params=deep)
    assert _err_code(exc_info) == ("INVALID_PARAMS", 422)
    ok_depth: dict[str, Any] = {"leaf": 1}
    for _ in range(MAX_JSON_DEPTH - 1):
        ok_depth = {"n": ok_depth}
    # 深度刚好为 MAX_JSON_DEPTH 的最外层 dict 合法
    assert wb.commit_version("prj_val", params=ok_depth)["params"] == ok_depth

    # 大小上限（monkeypatch 常量以低成本触发）
    monkeypatch.setattr(wb_mod, "MAX_PARAMS_BYTES", 32)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params={"payload": "x" * 64})
    assert _err_code(exc_info) == ("INVALID_PARAMS", 422)
    assert exc_info.value.extra.get("bytes", 0) > 32
    monkeypatch.undo()

    bad_metrics: list[Any] = [
        [1, 2],
        "metrics",
        {"mass_g": "51"},
        {"mass_g": True},
        {"mass_g": None},
        {"mass_g": float("nan")},
        {"mass_g": [1]},
        {"": 1},
    ]
    for bad in bad_metrics:
        with pytest.raises(WorkbenchError) as exc_info:
            wb.commit_version("prj_val", params={}, metrics=bad)
        assert _err_code(exc_info) == ("INVALID_METRICS", 422)

    bad_checks: list[Any] = [
        ["dim_ok"],
        "checks",
        {"dim_ok": "PASS"},
        {"dim_ok": "ok"},
        {"dim_ok": 1},
        {"dim_ok": None},
        {"": "pass"},
    ]
    for bad in bad_checks:
        with pytest.raises(WorkbenchError) as exc_info:
            wb.commit_version("prj_val", params={}, checks=bad)
        assert _err_code(exc_info) == ("INVALID_CHECKS", 422)

    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params={}, message="m" * 501)
    assert _err_code(exc_info) == ("INVALID_MESSAGE", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params={}, message="bad\x01msg")
    assert _err_code(exc_info) == ("INVALID_MESSAGE", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params={}, author="a" * 81)
    assert _err_code(exc_info) == ("INVALID_AUTHOR", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", params={}, author="   ")
    assert _err_code(exc_info) == ("INVALID_AUTHOR", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_val", branch="bad branch", params={})
    assert _err_code(exc_info) == ("INVALID_BRANCH_NAME", 400)

    # 上面唯独一次合法提交（ok_depth）写入 v1；其余失败都没有产生新文件
    assert [v["version_id"] for v in wb.list_versions("prj_val")] == ["v1"]
    assert sorted(p.name for p in (root / "prj_val" / "versions").iterdir()) == ["v1.json"]
    _assert_no_tmp_files(root)


# --------------------------------------------------------------------------- #
# 3) 分支：切分支 / 并行演化 / 祖先链 / 数字序
# --------------------------------------------------------------------------- #
def test_create_branch_validation_and_listing(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("分支项目", project_id="prj_br")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_br", "experiment")
    assert _err_code(exc_info) == ("NO_VERSIONS_YET", 422)

    wb.commit_version("prj_br", params={"step": 1}, message="v1")
    wb.commit_version("prj_br", params={"step": 2}, message="v2")

    exp = wb.create_branch("prj_br", "experiment", from_version_id="v1", note="从 v1 试验")
    assert exp["name"] == "experiment" and exp["is_default"] is False
    assert exp["head_version_id"] == "v1"
    assert exp["created_from_version_id"] == "v1"
    assert exp["note"] == "从 v1 试验"
    assert exp["commit_count"] == 0  # v1 是在 main 上提交的
    assert exp["head"]["version_id"] == "v1" and exp["head"]["sequence"] == 1

    hotfix = wb.create_branch("prj_br", "hotfix", from_version_id="v2")
    assert hotfix["head_version_id"] == "v2" and hotfix["note"] == ""

    default_cut = wb.create_branch("prj_br", "feature-x")  # 缺省取 main 当前头
    assert default_cut["head_version_id"] == "v2" and default_cut["created_from_version_id"] == "v2"

    branches = wb.list_branches("prj_br")
    assert [b["name"] for b in branches] == ["main", "experiment", "feature-x", "hotfix"]  # main 优先其余字典序
    by_name = {b["name"]: b for b in branches}
    assert by_name["main"]["is_default"] is True and by_name["main"]["commit_count"] == 2
    assert by_name["main"]["head"]["version_id"] == "v2"

    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_br", "experiment", from_version_id="v2")
    assert _err_code(exc_info) == ("BRANCH_EXISTS", 409)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_br", "main")
    assert _err_code(exc_info) == ("BRANCH_EXISTS", 409)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_br", "from-missing", from_version_id="v99")
    assert _err_code(exc_info) == ("VERSION_NOT_FOUND", 404)

    for bad_branch, expected_code in (
        ("../escape", "PATH_TRAVERSAL_DETECTED"),
        ("a/b", "PATH_TRAVERSAL_DETECTED"),
        ("a\\b", "PATH_TRAVERSAL_DETECTED"),
        ("..", "PATH_TRAVERSAL_DETECTED"),
        ("", "INVALID_BRANCH_NAME"),
        (".hidden", "INVALID_BRANCH_NAME"),
        ("bad name", "INVALID_BRANCH_NAME"),
        ("trail.", "INVALID_BRANCH_NAME"),
        ("b" * 65, "INVALID_BRANCH_NAME"),
        ("中文分支", "INVALID_BRANCH_NAME"),
    ):
        with pytest.raises(WorkbenchError) as exc_info:
            wb.create_branch("prj_br", bad_branch, from_version_id="v1")
        assert _err_code(exc_info) == (expected_code, 400)

    wb.archive_project("prj_br")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_br", "late", from_version_id="v1")
    assert _err_code(exc_info) == ("PROJECT_ARCHIVED", 409)

    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_branch("prj_missing", "x")
    assert _err_code(exc_info) == ("PROJECT_NOT_FOUND", 404)


def test_dual_branch_evolution_and_ancestry_lists(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("并行项目", project_id="prj_par")
    v1 = wb.commit_version("prj_par", params={"x": 1}, message="main v1")
    v2 = wb.commit_version("prj_par", params={"x": 2}, message="main v2")

    wb.create_branch("prj_par", "experiment", from_version_id="v1")
    v3 = wb.commit_version("prj_par", branch="experiment", params={"x": 10}, message="exp v3")
    v4 = wb.commit_version("prj_par", branch="experiment", params={"x": 11}, message="exp v4")
    assert v3["version_id"] == "v3" and v3["parent_version_id"] == "v1" and v3["branch"] == "experiment"
    assert v4["version_id"] == "v4" and v4["parent_version_id"] == "v3"
    # 双分支各自演化互不影响
    assert wb.get_project("prj_par")["branches"][0]["head_version_id"] == "v2"

    v5 = wb.commit_version("prj_par", params={"x": 3}, message="main v5")
    assert v5["version_id"] == "v5" and v5["parent_version_id"] == "v2"

    wb.create_branch("prj_par", "hotfix", from_version_id="v3")

    assert [v["version_id"] for v in wb.list_versions("prj_par", branch="main")] == ["v1", "v2", "v5"]
    assert [v["version_id"] for v in wb.list_versions("prj_par", branch="experiment")] == ["v1", "v3", "v4"]
    assert [v["version_id"] for v in wb.list_versions("prj_par", branch="hotfix")] == ["v1", "v3"]
    assert [v["version_id"] for v in wb.list_versions("prj_par")] == ["v1", "v2", "v3", "v4", "v5"]

    branches = {b["name"]: b for b in wb.list_branches("prj_par")}
    assert branches["main"]["head_version_id"] == "v5" and branches["main"]["commit_count"] == 3
    assert branches["experiment"]["head_version_id"] == "v4" and branches["experiment"]["commit_count"] == 2
    assert branches["hotfix"]["head_version_id"] == "v3" and branches["hotfix"]["commit_count"] == 0
    assert branches["experiment"]["head"]["branch"] == "experiment"

    with pytest.raises(WorkbenchError) as exc_info:
        wb.list_versions("prj_par", branch="missing")
    assert _err_code(exc_info) == ("BRANCH_NOT_FOUND", 404)

    # 空分支（无头版本）不会出现在正常流程里；构造一个新建后首版本所在分支即为该分支时仍可读
    wb.create_branch("prj_par", "fresh", from_version_id="v4")
    fresh_v = wb.commit_version("prj_par", branch="fresh", params={"x": 99})
    assert fresh_v["version_id"] == "v6" and fresh_v["parent_version_id"] == "v4"
    assert [v["version_id"] for v in wb.list_versions("prj_par", branch="fresh")] == ["v1", "v3", "v4", "v6"]


def test_numeric_version_ordering_beyond_ten(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("多版本", project_id="prj_many")
    previous = None
    for i in range(1, 12):
        v = wb.commit_version("prj_many", params={"i": i})
        assert v["version_id"] == f"v{i}" and v["sequence"] == i
        assert v["parent_version_id"] == previous
        previous = v["version_id"]
    listed = [v["version_id"] for v in wb.list_versions("prj_many")]
    assert listed == [f"v{i}" for i in range(1, 12)]  # v10/v11 不因字典序排到 v2 前
    assert [v["version_id"] for v in wb.list_versions("prj_many", branch="main")] == listed
    v12 = wb.commit_version("prj_many", params={"i": 12})
    assert v12["version_id"] == "v12"


# --------------------------------------------------------------------------- #
# 4) diff 引擎
# --------------------------------------------------------------------------- #
def test_cross_branch_diff_full_structure(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("diff 项目", project_id="prj_diff")
    v1_params = {
        "size": {"x": 10.0, "y": 20.0, "z": 5.0},
        "wall_mm": 2.0,
        "material": "PLA",
        "holes": [4, 4.5],
        "flag": True,
        "legacy_param": "old",
    }
    v1_metrics = {"mass_g": 50.0, "volume_mm3": 1000.0, "cost_cny": 12.0, "old_metric": 7}
    v1_checks = {
        "dim_ok": "pass",
        "min_wall": "pass",
        "runout": "fail",
        "legacy_check": "pass",
        "warn_only": "warn",
    }
    v1 = wb.commit_version("prj_diff", params=v1_params, metrics=v1_metrics, checks=v1_checks, message="v1")

    wb.create_branch("prj_diff", "experiment", from_version_id="v1")
    v3_params = {
        "size": {"x": 12.5, "y": 20.0, "z": 5.0, "rib": 1.0},
        "wall_mm": 2.4,
        "material": "PETG",
        "holes": [4, 4.5, 6.0],
        "flag": 1,
        "new_param": {"bolt_d": 5.0, "count": 4},
        "empty_new": {},
    }
    v3_metrics = {"mass_g": 55.5, "volume_mm3": 1000.0, "cost_cny": 10.0, "defect_rate": 0.01}
    v3_checks = {
        "dim_ok": "fail",
        "min_wall": "pass",
        "runout": "pass",
        "new_check": "pass",
    }
    v3 = wb.commit_version(
        "prj_diff", branch="experiment", params=v3_params, metrics=v3_metrics, checks=v3_checks, message="exp"
    )

    diff = wb.diff_versions("prj_diff", v1["version_id"], v3["version_id"])
    assert diff["module"] == MODULE_NAME and diff["schema_version"] == SCHEMA_VERSION
    assert diff["project_id"] == "prj_diff"
    assert diff["from_version_id"] == "v1" and diff["to_version_id"] == v3["version_id"] == "v2"
    assert diff["from_summary"]["branch"] == "main" and diff["to_summary"]["branch"] == "experiment"
    assert diff["from_summary"]["content_hash"] == v1["content_hash"]
    assert diff["to_summary"]["content_hash"] == v3["content_hash"]
    assert diff["identical"] is False

    params = diff["params"]
    assert [(e["path"], e["value"]) for e in params["added"]] == [
        ("empty_new", {}),
        ("new_param.bolt_d", 5.0),
        ("new_param.count", 4),
        ("size.rib", 1.0),
    ]
    assert [(e["path"], e["value"]) for e in params["removed"]] == [("legacy_param", "old")]
    changed = {e["path"]: e for e in params["changed"]}
    assert list(changed) == ["flag", "holes", "material", "size.x", "wall_mm"]
    assert changed["size.x"]["path_parts"] == ["size", "x"]
    assert changed["size.x"]["from"] == 10.0 and changed["size.x"]["to"] == 12.5
    assert changed["size.x"]["delta"] == 2.5
    assert changed["wall_mm"]["delta"] == 0.4  # 2.4 - 2.0 的浮点误差被规整到 0.4
    assert changed["material"]["from"] == "PLA" and changed["material"]["to"] == "PETG"
    assert "delta" not in changed["material"]
    assert changed["flag"]["from"] is True and changed["flag"]["to"] == 1
    assert "delta" not in changed["flag"]  # bool 与 int 不同于数值比较，且不给 delta
    assert changed["holes"]["from"] == [4, 4.5] and changed["holes"]["to"] == [4, 4.5, 6.0]
    assert "delta" not in changed["holes"]
    assert params["total_changes"] == 4 + 1 + 5

    metrics = diff["metrics"]
    assert metrics["added"] == [{"key": "defect_rate", "value": 0.01}]
    assert metrics["removed"] == [{"key": "old_metric", "value": 7}]
    mchanged = {e["key"]: e for e in metrics["changed"]}
    assert list(mchanged) == ["cost_cny", "mass_g"]
    assert mchanged["mass_g"] == {"key": "mass_g", "from": 50.0, "to": 55.5, "delta": 5.5, "delta_percent": 11.0}
    assert mchanged["cost_cny"]["delta"] == -2.0
    assert mchanged["cost_cny"]["delta_percent"] == -16.666667
    assert metrics["total_changes"] == 1 + 1 + 2

    checks = diff["checks"]
    assert checks["added"] == [{"name": "new_check", "status": "pass"}]
    assert checks["removed"] == [
        {"name": "legacy_check", "status": "pass"},
        {"name": "warn_only", "status": "warn"},
    ]
    cchanged = {e["name"]: e for e in checks["changed"]}
    assert list(cchanged) == ["dim_ok", "runout"]
    assert cchanged["dim_ok"] == {
        "name": "dim_ok",
        "from": "pass",
        "to": "fail",
        "transition": "pass→fail",
        "direction": "regressed",
    }
    assert cchanged["runout"] == {
        "name": "runout",
        "from": "fail",
        "to": "pass",
        "transition": "fail→pass",
        "direction": "improved",
    }
    assert checks["regressions"] == ["dim_ok"]
    assert checks["improvements"] == ["runout"]
    assert checks["total_changes"] == 1 + 2 + 2

    assert diff["summary"] == {
        "params_changes": 10,
        "metrics_changes": 4,
        "checks_changes": 5,
        "total_changes": 19,
        "has_regressions": True,
        "has_improvements": True,
    }

    # 相同版本：identical、全 0
    same = wb.diff_versions("prj_diff", "v1", "v1")
    assert same["identical"] is True
    assert same["summary"]["total_changes"] == 0
    assert same["params"]["added"] == same["params"]["removed"] == same["params"]["changed"] == []
    assert same["checks"]["regressions"] == [] and same["checks"]["improvements"] == []

    # 反方向 diff 语义镜像：regressed ↔ improved
    reverse = wb.diff_versions("prj_diff", v3["version_id"], "v1")
    assert reverse["checks"]["regressions"] == ["runout"]
    assert reverse["checks"]["improvements"] == ["dim_ok"]
    assert {e["key"]: e for e in reverse["metrics"]["changed"]}["mass_g"]["delta"] == -5.5
    rchanged = {e["path"]: e for e in reverse["params"]["changed"]}
    assert rchanged["size.x"]["delta"] == -2.5


def test_diff_precision_edge_cases():
    def mk(version_id: str, params: dict, metrics: dict | None = None, checks: dict | None = None):
        return {
            "project_id": "prj_x",
            "version_id": version_id,
            "sequence": int(version_id[1:]),
            "branch": "main",
            "parent_version_id": None,
            "timestamp": "2027-01-02T09:00:00+00:00",
            "author": "local",
            "message": "",
            "rolled_back_from": None,
            "content_hash": "0" * 64,
            "params": params,
            "metrics": metrics or {},
            "checks": checks or {},
        }

    # int 1 与 float 1.0 视为数值相等；键顺序不影响结果
    a = mk("v1", {"n": 1, "a": {"y": 2, "x": 1}, "list": [1, 2]})
    b = mk("v2", {"list": [1, 2], "a": {"x": 1, "y": 2}, "n": 1.0})
    diff = build_version_diff(a, b)
    assert diff["identical"] is True and diff["summary"]["total_changes"] == 0

    # bool True 与 int 1 不相等（无 delta）；0.3 - 0.1 规整为 0.2；负 delta
    c = mk("v3", {"flag": True, "ratio": 0.1, "big": 10})
    d = mk("v4", {"flag": 1, "ratio": 0.3, "big": 7.5})
    diff2 = build_version_diff(c, d)
    ch = {e["path"]: e for e in diff2["params"]["changed"]}
    assert set(ch) == {"flag", "ratio", "big"}
    assert "delta" not in ch["flag"]
    assert ch["ratio"]["delta"] == 0.2
    assert ch["big"]["delta"] == -2.5

    # 类型变化（dict → scalar）整值 as changed；嵌套 dict 删除展开为叶子
    e = mk("v5", {"a": {"b": 1, "c": 2}, "scalar_to_dict": 5})
    f = mk("v6", {"a": {"b": 1}, "scalar_to_dict": {"nested": 9}})
    diff3 = build_version_diff(e, f)
    rem = {x["path"]: x["value"] for x in diff3["params"]["removed"]}
    assert rem == {"a.c": 2}
    ch3 = {x["path"]: x for x in diff3["params"]["changed"]}
    assert ch3["scalar_to_dict"]["from"] == 5
    assert ch3["scalar_to_dict"]["to"] == {"nested": 9}
    assert "delta" not in ch3["scalar_to_dict"]

    # 指标：0 → 非零 delta_percent 为 None；0 → 0 不算变化；int/float 相等不算变化
    g = mk("v7", {}, {"zero": 0, "same": 1, "neg": -2.0})
    h = mk("v8", {}, {"zero": 5, "same": 1.0, "neg": -1.0})
    diff4 = build_version_diff(g, h)
    mch = {x["key"]: x for x in diff4["metrics"]["changed"]}
    assert set(mch) == {"zero", "neg"}
    assert mch["zero"]["delta"] == 5.0 and mch["zero"]["delta_percent"] is None
    assert mch["neg"]["delta"] == 1.0 and mch["neg"]["delta_percent"] == 50.0

    # 无 metrics/checks 的版本 vs 带 metrics/checks：展示为 added
    diff5 = build_version_diff(mk("v9", {"x": 1}), mk("v10", {"x": 1}, {"mass_g": 3}, {"dim_ok": "pass"}))
    assert diff5["metrics"]["added"] == [{"key": "mass_g", "value": 3}]
    assert diff5["checks"]["added"] == [{"name": "dim_ok", "status": "pass"}]
    assert diff5["identical"] is False

    # 所有合法检查状态都能进入 diff；warn→fail 归为 changed 而非 regressed/improved
    statuses = {f"c{i}": status for i, status in enumerate(CHECK_STATUSES)}
    after = dict(statuses)
    after["c0"] = "fail"  # pass → fail
    after["c1"] = "pass"  # fail → pass
    after["c2"] = "fail"  # warn → fail（CHECK_STATUSES 顺序：pass, fail, warn, skipped, unavailable）
    diff6 = build_version_diff(mk("v11", {}, {}, statuses), mk("v12", {}, {}, after))
    assert diff6["checks"]["regressions"] == ["c0"]
    assert diff6["checks"]["improvements"] == ["c1"]
    warn_entry = {x["name"]: x for x in diff6["checks"]["changed"]}["c2"]
    assert warn_entry["from"] == "warn" and warn_entry["to"] == "fail"
    assert warn_entry["direction"] == "changed" and warn_entry["transition"] == "warn→fail"

    # 中文 / 含点号键：path_parts 保留原始键，path 为点号连接
    diff7 = build_version_diff(mk("v13", {"壁厚_mm": 2.0}), mk("v14", {"壁厚_mm": 2.5}))
    entry = diff7["params"]["changed"][0]
    assert entry["path"] == "壁厚_mm" and entry["path_parts"] == ["壁厚_mm"] and entry["delta"] == 0.5
    # 模块级 diff_versions(v_a, v_b) 与 build_version_diff 等价
    assert diff_versions(mk("v13", {"壁厚_mm": 2.0}), mk("v14", {"壁厚_mm": 2.5})) == diff7


# --------------------------------------------------------------------------- #
# 5) 安全回退
# --------------------------------------------------------------------------- #
def test_rollback_creates_new_snapshot_and_preserves_all_history(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("回退项目", project_id="prj_rb")
    a_params = {"size_mm": 10, "holes": [4]}
    b_params = {"size_mm": 12, "holes": [4, 5]}
    c_params = {"size_mm": 15, "holes": [4, 5, 6]}
    v1 = wb.commit_version(
        "prj_rb", params=a_params, metrics={"mass_g": 10.0}, checks={"dim_ok": "pass"}, message="A"
    )
    v2 = wb.commit_version(
        "prj_rb", params=b_params, metrics={"mass_g": 12.0}, checks={"dim_ok": "pass"}, message="B"
    )
    v3 = wb.commit_version(
        "prj_rb", params=c_params, metrics={"mass_g": 15.0}, checks={"dim_ok": "fail"}, message="C"
    )
    vdir = root / "prj_rb" / "versions"
    original_bytes = {vid: (vdir / f"{vid}.json").read_bytes() for vid in ("v1", "v2", "v3")}

    res = wb.rollback_to("prj_rb", "main", "v1", author="回退操作员", message="回到 A 方案")
    assert res["history_preserved"] is True
    assert res["target_version_id"] == "v1"
    assert res["previous_head_version_id"] == "v3"
    v4 = res["version"]
    assert v4["version_id"] == "v4" and v4["sequence"] == 4 and v4["branch"] == "main"
    assert v4["parent_version_id"] == "v3"  # 父指针指向被替换的原头，历史不断链
    assert v4["rolled_back_from"] == "v1"
    assert v4["params"] == a_params and v4["metrics"] == {"mass_g": 10.0}
    assert v4["checks"] == {"dim_ok": "pass"}
    assert v4["author"] == "回退操作员" and v4["message"] == "回到 A 方案"
    assert v4["content_hash"] == compute_version_hash(v4)
    assert v4["content_hash"] != v1["content_hash"]  # 元数据不同，哈希自然不同
    # 深拷贝，不是共享引用
    v4["params"]["holes"].append(999)
    assert wb.get_version("prj_rb", "v4")["params"]["holes"] == [4]

    # 旧历史 100% 保留：文件字节不变、祖先链完整
    for vid, data in original_bytes.items():
        assert (vdir / f"{vid}.json").read_bytes() == data
    assert [v["version_id"] for v in wb.list_versions("prj_rb", branch="main")] == ["v1", "v2", "v3", "v4"]
    assert wb.get_project("prj_rb")["version_count"] == 4
    assert wb.get_project("prj_rb")["branches"][0]["head_version_id"] == "v4"
    assert wb.verify_integrity("prj_rb")["ok"] is True

    # 内容上与 v1 完全一致
    same = wb.diff_versions("prj_rb", "v1", "v4")
    assert same["identical"] is True
    assert same["to_summary"]["rolled_back_from"] == "v1"
    assert same["to_summary"]["parent_version_id"] == "v3"

    # 第二次回退到 v2（默认 message / author）
    res2 = wb.rollback_to("prj_rb", "main", "v2")
    v5 = res2["version"]
    assert v5["version_id"] == "v5" and v5["parent_version_id"] == "v4"
    assert v5["rolled_back_from"] == "v2"
    assert v5["message"] == "rollback to v2" and v5["author"] == "local"
    assert v5["params"] == b_params

    # 回退到「回退快照」本身也支持（任意次撤销 / 再回退）
    res3 = wb.rollback_to("prj_rb", "main", "v4")
    v6 = res3["version"]
    assert v6["version_id"] == "v6" and v6["parent_version_id"] == "v5" and v6["rolled_back_from"] == "v4"
    assert v6["params"] == a_params

    # 再向前切（回到 C 方案 v3）
    res4 = wb.rollback_to("prj_rb", "main", "v3")
    v7 = res4["version"]
    assert v7["version_id"] == "v7" and v7["parent_version_id"] == "v6" and v7["rolled_back_from"] == "v3"
    assert v7["params"] == c_params and v7["checks"] == {"dim_ok": "fail"}
    assert [v["version_id"] for v in wb.list_versions("prj_rb", branch="main")] == [
        "v1",
        "v2",
        "v3",
        "v4",
        "v5",
        "v6",
        "v7",
    ]
    # 每个版本文件都能独立通过哈希校验
    for vid in ("v1", "v2", "v3", "v4", "v5", "v6", "v7"):
        assert wb.get_version("prj_rb", vid)["content_hash"] == compute_version_hash(wb.get_version("prj_rb", vid))

    # 回退到当前头 → 409 ALREADY_AT_TARGET，不产生新版本
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "main", "v7")
    assert _err_code(exc_info) == ("ALREADY_AT_TARGET", 409)
    assert exc_info.value.extra["current_head_version_id"] == "v7"
    assert wb.get_project("prj_rb")["version_count"] == 7

    # 负例
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "main", "v99")
    assert _err_code(exc_info) == ("VERSION_NOT_FOUND", 404)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "missing", "v1")
    assert _err_code(exc_info) == ("BRANCH_NOT_FOUND", 404)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "main", "../v1")
    assert _err_code(exc_info) == ("PATH_TRAVERSAL_DETECTED", 400)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "bad branch", "v1")
    assert _err_code(exc_info) == ("INVALID_BRANCH_NAME", 400)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "main", "v1", author="x" * 81)
    assert _err_code(exc_info) == ("INVALID_AUTHOR", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_rb", "main", "v1", message="m" * 501)
    assert _err_code(exc_info) == ("INVALID_MESSAGE", 422)
    assert wb.get_project("prj_rb")["version_count"] == 7
    _assert_no_tmp_files(root)


def test_rollback_cross_branch_and_archived_rejected(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("跨分支回退", project_id="prj_xrb")
    wb.commit_version("prj_xrb", params={"x": 1}, message="main v1")
    wb.commit_version("prj_xrb", params={"x": 2}, message="main v2")
    wb.create_branch("prj_xrb", "experiment", from_version_id="v1")
    wb.commit_version("prj_xrb", branch="experiment", params={"x": 100}, message="exp v3")

    # experiment 回退到 main 上的 v2
    res = wb.rollback_to("prj_xrb", "experiment", "v2")
    v4 = res["version"]
    assert v4["version_id"] == "v4" and v4["branch"] == "experiment"
    assert v4["parent_version_id"] == "v3" and v4["rolled_back_from"] == "v2"
    assert v4["params"] == {"x": 2}
    assert [v["version_id"] for v in wb.list_versions("prj_xrb", branch="experiment")] == ["v1", "v3", "v4"]
    # main 的头完全没动
    assert wb.get_project("prj_xrb")["branches"][0]["head_version_id"] == "v2"

    # main 回退到 experiment 上的 v3
    res2 = wb.rollback_to("prj_xrb", "main", "v3")
    v5 = res2["version"]
    assert v5["version_id"] == "v5" and v5["branch"] == "main" and v5["rolled_back_from"] == "v3"
    assert v5["parent_version_id"] == "v2" and v5["params"] == {"x": 100}
    assert [v["version_id"] for v in wb.list_versions("prj_xrb", branch="main")] == ["v1", "v2", "v5"]

    wb.archive_project("prj_xrb")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.rollback_to("prj_xrb", "main", "v1")
    assert _err_code(exc_info) == ("PROJECT_ARCHIVED", 409)
    assert wb.get_project("prj_xrb")["version_count"] == 5


# --------------------------------------------------------------------------- #
# 6) 持久化 / 篡改检测 / 路径安全 / 原子写
# --------------------------------------------------------------------------- #
def test_persistence_across_instances_and_fresh_subprocess(root: Path):
    clock = _Clock()
    wb1 = ProjectWorkbench(root, clock=clock)
    wb1.create_project("持久化项目", project_id="prj_persist")
    wb1.commit_version("prj_persist", params={"size_mm": 10}, metrics={"mass_g": 50.0}, checks={"dim_ok": "pass"})
    wb1.commit_version("prj_persist", params={"size_mm": 12}, metrics={"mass_g": 58.0}, checks={"dim_ok": "fail"})
    wb1.create_branch("prj_persist", "experiment", from_version_id="v1", note="持久化分支")
    wb1.commit_version("prj_persist", branch="experiment", params={"size_mm": 8}, message="exp")
    wb1.rollback_to("prj_persist", "main", "v1")

    # 全新实例（无共享内存状态）从磁盘读回
    wb2 = ProjectWorkbench(root)
    assert wb2.list_projects() == wb1.list_projects()
    assert wb2.get_project("prj_persist") == wb1.get_project("prj_persist")
    for branch in (None, "main", "experiment"):
        assert wb2.list_versions("prj_persist", branch=branch) == wb1.list_versions("prj_persist", branch=branch)
    assert wb2.list_branches("prj_persist") == wb1.list_branches("prj_persist")
    assert wb2.diff_versions("prj_persist", "v1", "v2") == wb1.diff_versions("prj_persist", "v1", "v2")
    assert wb2.get_version("prj_persist", "v1") == wb1.get_version("prj_persist", "v1")

    # 磁盘布局：只有 project.json 与 versions/vN.json
    proj_dir = root / "prj_persist"
    assert _json_files_under(proj_dir) == [
        "project.json",
        "versions/v1.json",
        "versions/v2.json",
        "versions/v3.json",
        "versions/v4.json",
    ]
    _assert_no_tmp_files(root)

    # 全新子进程（真正重启）读回
    code = (
        "import json, sys\n"
        "from ais.projects.workbench import ProjectWorkbench\n"
        "wb = ProjectWorkbench(sys.argv[1])\n"
        "out = {\n"
        "  'projects': [p['project_id'] for p in wb.list_projects()],\n"
        "  'versions': [v['version_id'] for v in wb.list_versions('prj_persist')],\n"
        "  'branches': [b['name'] for b in wb.list_branches('prj_persist')],\n"
        "  'main_head': wb.get_project('prj_persist')['branches'][0]['head_version_id'],\n"
        "  'v4_rolled_back_from': wb.get_version('prj_persist', 'v4')['rolled_back_from'],\n"
        "}\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(root)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data == {
        "projects": ["prj_persist"],
        "versions": ["v1", "v2", "v3", "v4"],
        "branches": ["main", "experiment"],
        "main_head": "v4",
        "v4_rolled_back_from": "v1",
    }

    # 新实例写入后旧实例立即可见（无内存缓存）
    wb2.commit_version("prj_persist", branch="experiment", params={"size_mm": 7})
    assert wb1.get_project("prj_persist")["version_count"] == 5
    assert wb1.get_version("prj_persist", "v5")["parent_version_id"] == "v3"


def test_disk_tamper_detection_and_recovery(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("防篡改", project_id="prj_tamper")
    wb.commit_version("prj_tamper", params={"size_mm": 10}, metrics={"mass_g": 50.0}, checks={"dim_ok": "pass"})
    wb.commit_version("prj_tamper", params={"size_mm": 12}, metrics={"mass_g": 58.0}, checks={"dim_ok": "fail"})
    v2_path = root / "prj_tamper" / "versions" / "v2.json"
    original_text = v2_path.read_text(encoding="utf-8")
    original_bytes = v2_path.read_bytes()

    def tamper(mutator) -> None:
        record = json.loads(original_text)
        mutator(record)
        v2_path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")

    tamper_cases = [
        ("params value", lambda r: r["params"].__setitem__("size_mm", 999)),
        ("checks value", lambda r: r["checks"].__setitem__("dim_ok", "pass")),
        ("metrics value", lambda r: r["metrics"].__setitem__("mass_g", 1.0)),
        ("message", lambda r: r.__setitem__("message", "forged")),
        ("content_hash", lambda r: r.__setitem__("content_hash", "0" * 64)),
        ("missing content_hash", lambda r: r.pop("content_hash")),
    ]
    for label, mutator in tamper_cases:
        tamper(mutator)
        with pytest.raises(WorkbenchError) as exc_info:
            wb.get_version("prj_tamper", "v2")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        if label != "missing content_hash":
            assert "stored_hash" in exc_info.value.extra and "expected_hash" in exc_info.value.extra
        # 所有读路径都诚实报错
        with pytest.raises(WorkbenchError) as exc_info:
            wb.list_versions("prj_tamper")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        with pytest.raises(WorkbenchError) as exc_info:
            wb.list_versions("prj_tamper", branch="main")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        with pytest.raises(WorkbenchError) as exc_info:
            wb.diff_versions("prj_tamper", "v1", "v2")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        with pytest.raises(WorkbenchError) as exc_info:
            wb.list_branches("prj_tamper")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        # 写入路径：扩展当前头之前先校验头版本完整
        with pytest.raises(WorkbenchError) as exc_info:
            wb.commit_version("prj_tamper", params={"size_mm": 14})
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        with pytest.raises(WorkbenchError) as exc_info:
            wb.rollback_to("prj_tamper", "main", "v1")
        assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409), label
        report = wb.verify_integrity("prj_tamper")
        assert report["ok"] is False and report["valid_versions"] == 1
        assert report["corrupted"] == [
            {"version_id": "v2", "code": "VERSION_CORRUPTED", "message": report["corrupted"][0]["message"]}
        ], label
        # 没有因为读失败而偷偷生成新版本
        assert sorted(p.name for p in (root / "prj_tamper" / "versions").iterdir()) == ["v1.json", "v2.json"]

    # 坏 JSON / 非对象 JSON / 版本号与文件名错位
    v2_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_version("prj_tamper", "v2")
    assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409)
    v2_path.write_text("[]", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_version("prj_tamper", "v2")
    assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409)
    record = json.loads(original_text)
    record["version_id"] = "v3"
    v2_path.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_version("prj_tamper", "v2")
    assert _err_code(exc_info) == ("VERSION_CORRUPTED", 409)

    # 恢复原字节 → 立即恢复正常
    v2_path.write_bytes(original_bytes)
    assert wb.get_version("prj_tamper", "v2")["params"] == {"size_mm": 12}
    assert wb.verify_integrity("prj_tamper") == {
        "ok": True,
        "project_id": "prj_tamper",
        "checked_versions": 2,
        "valid_versions": 2,
        "branch_count": 1,
        "corrupted": [],
    }
    assert wb.commit_version("prj_tamper", params={"size_mm": 14})["version_id"] == "v3"

    # 引用的父版本缺失 / 分支头缺失：verify_integrity 如实报告
    v1_path = root / "prj_tamper" / "versions" / "v1.json"
    saved_v1 = v1_path.read_bytes()
    v1_path.unlink()
    report = wb.verify_integrity("prj_tamper")
    assert report["ok"] is False
    assert any(item.get("version_id") == "v2" and item.get("code") == "PARENT_MISSING" for item in report["corrupted"])
    assert not any(item.get("version_id") == "v3" for item in report["corrupted"])  # v3 的父 v2 仍在
    v1_path.write_bytes(saved_v1)
    assert wb.verify_integrity("prj_tamper")["ok"] is True

    v3_path = root / "prj_tamper" / "versions" / "v3.json"
    saved_v3 = v3_path.read_bytes()
    v3_path.unlink()
    report = wb.verify_integrity("prj_tamper")
    assert report["ok"] is False
    assert {"branch": "main", "code": "HEAD_MISSING", "message": report["corrupted"][0]["message"], "head_version_id": "v3"} in report["corrupted"]
    v3_path.write_bytes(saved_v3)
    assert wb.verify_integrity("prj_tamper")["ok"] is True


def test_path_traversal_and_symlink_escape_rejected(root: Path, tmp_path: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("真实项目", project_id="prj_real")
    wb.commit_version("prj_real", params={"x": 1})
    outside = tmp_path / "outside"
    outside.mkdir()

    # 1) 项目目录是符号链接 → 拒绝访问（即使外面有看似合法的 project.json）
    (outside / "fake_proj").mkdir()
    (outside / "fake_proj" / "project.json").write_text("{}", encoding="utf-8")
    sym_proj = root / "prj_sym"
    try:
        os.symlink(outside / "fake_proj", sym_proj, target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover - 平台不支持 symlink 时跳过
        pytest.skip("symlink not supported on this platform")

    for call in (
        lambda: wb.get_project("prj_sym"),
        lambda: wb.commit_version("prj_sym", params={"x": 1}),
        lambda: wb.list_versions("prj_sym"),
        lambda: wb.create_branch("prj_sym", "experiment"),
    ):
        with pytest.raises(WorkbenchError) as exc_info:
            call()
        assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)
    assert [p["project_id"] for p in wb.list_projects()] == ["prj_real"]  # 列表跳过符号链接目录
    with pytest.raises(WorkbenchError) as exc_info:
        wb.create_project("占位", project_id="prj_sym")
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)

    # 2) 版本文件是符号链接 → 拒绝读取
    vdir = root / "prj_real" / "versions"
    ext_version = outside / "v1_outside.json"
    ext_version.write_bytes((vdir / "v1.json").read_bytes())
    (vdir / "v1.json").unlink()
    os.symlink(ext_version, vdir / "v1.json")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_version("prj_real", "v1")
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.diff_versions("prj_real", "v1", "v1")
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)
    report = wb.verify_integrity("prj_real")
    assert report["ok"] is False and report["corrupted"][0]["code"] == "PATH_NOT_ALLOWED"
    (vdir / "v1.json").unlink()
    (vdir / "v1.json").write_bytes(ext_version.read_bytes())  # 恢复 v1 真实文件
    os.symlink(ext_version, vdir / "v2.json")  # 新提交也会因为目录里已有同名符号链接被拒
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_real", params={"x": 2})
    assert _err_code(exc_info) in {("PATH_NOT_ALLOWED", 403), ("VERSION_EXISTS", 409)}
    (vdir / "v2.json").unlink()

    # 3) versions 目录是符号链接 → 拒绝
    wb2 = ProjectWorkbench(root, clock=_Clock())
    wb2.create_project("目录链接", project_id="prj_vsym")
    real_versions = root / "prj_vsym" / "versions"
    moved = outside / "moved_versions"
    real_versions.rename(moved)
    os.symlink(moved, real_versions, target_is_directory=True)
    with pytest.raises(WorkbenchError) as exc_info:
        wb2.commit_version("prj_vsym", params={"x": 1})
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)
    with pytest.raises(WorkbenchError) as exc_info:
        wb2.list_versions("prj_vsym")
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)

    # 4) project.json 是符号链接 → 拒绝
    wb3 = ProjectWorkbench(root, clock=_Clock())
    wb3.create_project("元数据链接", project_id="prj_msym")
    meta_path = root / "prj_msym" / "project.json"
    ext_meta = outside / "meta_outside.json"
    ext_meta.write_bytes(meta_path.read_bytes())
    meta_path.unlink()
    os.symlink(ext_meta, meta_path)
    with pytest.raises(WorkbenchError) as exc_info:
        wb3.get_project("prj_msym")
    assert _err_code(exc_info) == ("PATH_NOT_ALLOWED", 403)

    # 5) 路径穿越 / 非法版本 ID 在读取路径同样被拒
    wb4 = ProjectWorkbench(tmp_path / "wb_clean2", clock=_Clock())
    wb4.create_project("干净项目", project_id="prj_clean")
    bad_version_ids = (
        ("../../etc/passwd", "PATH_TRAVERSAL_DETECTED"),
        ("v1/../../x", "PATH_TRAVERSAL_DETECTED"),
        ("v1.json", "INVALID_VERSION_ID"),
        ("V1", "INVALID_VERSION_ID"),
        ("v0", "INVALID_VERSION_ID"),
    )
    for bad_vid, code in bad_version_ids:
        with pytest.raises(WorkbenchError) as exc_info:
            wb4.get_version("prj_clean", bad_vid)
        assert _err_code(exc_info) == (code, 400)
        with pytest.raises(WorkbenchError) as exc_info:
            wb4.diff_versions("prj_clean", bad_vid, "v1")
        assert _err_code(exc_info) == (code, 400)

    # 外部目录里没有多出任何东西
    assert sorted(p.name for p in outside.iterdir()) == ["fake_proj", "meta_outside.json", "moved_versions", "v1_outside.json"]


def test_atomic_write_success_and_failure_safety(root: Path, monkeypatch):
    wb = ProjectWorkbench(root, clock=_Clock())
    replace_calls: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def recording_replace(src, dst):
        replace_calls.append((Path(src), Path(dst)))
        return real_replace(src, dst)

    monkeypatch.setattr(wb_mod.os, "replace", recording_replace)
    wb.create_project("原子写", project_id="prj_atomic")
    wb.commit_version("prj_atomic", params={"x": 1})
    assert replace_calls, "expected os.replace to be used for atomic writes"
    for src, dst in replace_calls:
        assert src.parent == dst.parent
        assert src.name.startswith(".") and src.name.endswith(".tmp")
        assert not src.exists()  # 成功替换后临时文件已被移走
    _assert_no_tmp_files(root)
    # 所有落盘文件都是完整合法 JSON
    for path in root.rglob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))
    monkeypatch.undo()

    # 场景 A：create_project 写 project.json 时失败 → 清理临时文件与空目录，可重试
    root_a = root / "failure_a"
    calls = {"n": 0}

    def fail_first(src, dst):
        calls["n"] += 1
        raise OSError("simulated disk failure")

    monkeypatch.setattr(wb_mod.os, "replace", fail_first)
    with pytest.raises(OSError):
        ProjectWorkbench(root_a).create_project("会失败", project_id="prj_fail")
    assert calls["n"] == 1
    assert not (root_a / "prj_fail").exists()
    _assert_no_tmp_files(root_a) if root_a.exists() else None
    monkeypatch.undo()
    # 重试成功
    assert ProjectWorkbench(root_a).create_project("会失败", project_id="prj_fail")["project_id"] == "prj_fail"

    # 场景 B：commit 写版本文件失败 → 原 project.json 字节不变、无新版本、无 tmp
    wb_b = ProjectWorkbench(root / "failure_b", clock=_Clock())
    wb_b.create_project("提交失败", project_id="prj_cfail")
    wb_b.commit_version("prj_cfail", params={"x": 1})
    meta_path = root / "failure_b" / "prj_cfail" / "project.json"
    meta_before = meta_path.read_bytes()
    with monkeypatch.context() as ctx:
        ctx.setattr(wb_mod.os, "replace", lambda src, dst: (_ for _ in ()).throw(OSError("boom")))
        with pytest.raises(OSError):
            wb_b.commit_version("prj_cfail", params={"x": 2})
    assert meta_path.read_bytes() == meta_before
    assert wb_b.get_project("prj_cfail")["version_count"] == 1
    assert wb_b.get_project("prj_cfail")["branches"][0]["head_version_id"] == "v1"
    _assert_no_tmp_files(root / "failure_b")
    # 恢复正常后下一版本号是 v2（没有空洞）
    assert wb_b.commit_version("prj_cfail", params={"x": 2})["version_id"] == "v2"

    # 场景 C：版本文件已写好、project.json 替换失败 → 回收孤儿版本文件，头指针不动
    meta_before = meta_path.read_bytes()

    def fail_second(src, dst):
        if Path(dst).name == "project.json":
            raise OSError("meta write boom")
        return real_replace(src, dst)

    monkeypatch.setattr(wb_mod.os, "replace", fail_second)
    with pytest.raises(OSError):
        wb_b.commit_version("prj_cfail", params={"x": 3})
    monkeypatch.undo()
    assert meta_path.read_bytes() == meta_before
    assert sorted(p.name for p in (root / "failure_b" / "prj_cfail" / "versions").iterdir()) == ["v1.json", "v2.json"]
    assert wb_b.get_project("prj_cfail")["branches"][0]["head_version_id"] == "v2"
    _assert_no_tmp_files(root / "failure_b")
    assert wb_b.commit_version("prj_cfail", params={"x": 3})["version_id"] == "v3"


# --------------------------------------------------------------------------- #
# 7) 上限与时钟
# --------------------------------------------------------------------------- #
def test_resource_limits_and_clock_injection(root: Path, monkeypatch):
    clock = _Clock(datetime(2027, 1, 2, 12, 30, 45, 123456, tzinfo=timezone.utc))
    wb = ProjectWorkbench(root, clock=clock)
    p = wb.create_project("时钟项目", project_id="prj_limit")
    assert p["created_at"] == "2027-01-02T12:30:45+00:00"  # 秒级 ISO，UTC
    v1 = wb.commit_version("prj_limit", params={"x": 1})
    assert v1["timestamp"] == "2027-01-02T12:30:46+00:00"
    b = wb.create_branch("prj_limit", "experiment", from_version_id="v1")
    assert b["created_at"] == "2027-01-02T12:30:47+00:00"
    v2 = wb.commit_version("prj_limit", params={"x": 2})
    assert v2["timestamp"] == "2027-01-02T12:30:48+00:00"
    rb = wb.rollback_to("prj_limit", "main", "v1")
    assert rb["version"]["timestamp"] == "2027-01-02T12:30:49+00:00"

    # naive datetime 当作 UTC
    naive_clock = lambda: datetime(2027, 1, 2, 0, 0, 0)  # noqa: E731
    wb_naive = ProjectWorkbench(root / "naive", clock=naive_clock)
    assert wb_naive.create_project("naive")["created_at"] == "2027-01-02T00:00:00+00:00"

    # 字符串超长 / 数组超长 / 键过长
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_limit", params={"s": "x" * 20_001})
    assert _err_code(exc_info) == ("INVALID_PARAMS", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_limit", params={"arr": list(range(10_001))})
    assert _err_code(exc_info) == ("INVALID_PARAMS", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_limit", params={"k" * 101: 1})
    assert _err_code(exc_info) == ("INVALID_PARAMS", 422)

    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_limit", params={}, metrics={f"m{i}": i for i in range(201)})
    assert _err_code(exc_info) == ("INVALID_METRICS", 422)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.commit_version("prj_limit", params={}, checks={f"c{i}": "pass" for i in range(201)})
    assert _err_code(exc_info) == ("INVALID_CHECKS", 422)
    assert MAX_PARAMS_BYTES == 1_048_576

    # 恰好 200 个指标 / 200 个检查可通过
    m200 = {f"m{i}": float(i) for i in range(200)}
    v200 = wb.commit_version("prj_limit", params={"x": 2}, metrics=m200)
    assert len(v200["metrics"]) == 200


# --------------------------------------------------------------------------- #
# 8) API（FastAPI TestClient）
# --------------------------------------------------------------------------- #
def test_api_full_happy_path_all_endpoints(tmp_path: Path):
    client, wb = _make_api(tmp_path)
    base = ROUTER_PREFIX

    r = client.get(base)
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["module"] == MODULE_NAME and body["schema_version"] == SCHEMA_VERSION
    assert body["count"] == 0 and body["projects"] == []

    r = client.post(base, json={"name": "齿轮箱壳体", "description": "C6 API 测试"})
    assert r.status_code == 200
    auto_id = r.json()["project"]["project_id"]
    assert auto_id.startswith("prj_")

    r = client.post(base, json={"name": "API 项目", "project_id": "prj_api", "description": "描述"})
    assert r.status_code == 200
    assert r.json()["project"]["project_id"] == "prj_api"

    r = client.get(base)
    assert r.json()["count"] == 2

    r = client.get(f"{base}/prj_api")
    assert r.status_code == 200
    assert r.json()["project"]["name"] == "API 项目"
    assert r.json()["project"]["branch_count"] == 1

    r = client.patch(f"{base}/prj_api", json={"name": "新名字", "description": "新描述"})
    assert r.status_code == 200
    assert r.json()["project"]["name"] == "新名字" and r.json()["project"]["description"] == "新描述"

    # 还没有 v1 时切分支 → 404 VERSION_NOT_FOUND
    r = client.post(f"{base}/prj_api/branches", json={"name": "experiment", "from_version_id": "v1"})
    assert r.status_code == 404
    assert _error_envelope(r)["error"]["code"] == "VERSION_NOT_FOUND"

    r = client.post(
        f"{base}/prj_api/versions",
        json={
            "params": {"size": {"x": 10.0, "y": 20.0}, "wall_mm": 2.0},
            "metrics": {"mass_g": 50.0},
            "checks": {"dim_ok": "pass"},
            "message": "初始版本",
        },
    )
    assert r.status_code == 200
    v1 = r.json()["version"]
    assert v1["version_id"] == "v1" and v1["parent_version_id"] is None and v1["branch"] == "main"

    r = client.post(
        f"{base}/prj_api/versions",
        json={
            "params": {"size": {"x": 11.0, "y": 20.0}, "wall_mm": 2.0},
            "metrics": {"mass_g": 52.0},
            "checks": {"dim_ok": "pass"},
            "message": "微调",
        },
    )
    assert r.status_code == 200
    v2 = r.json()["version"]
    assert v2["version_id"] == "v2" and v2["parent_version_id"] == "v1"

    r = client.post(f"{base}/prj_api/branches", json={"name": "experiment", "from_version_id": "v1", "note": "试验分支"})
    assert r.status_code == 200
    branch = r.json()["branch"]
    assert branch["name"] == "experiment" and branch["head_version_id"] == "v1" and branch["note"] == "试验分支"

    r = client.post(
        f"{base}/prj_api/versions",
        json={
            "branch": "experiment",
            "params": {"size": {"x": 12.5, "y": 20.0}, "wall_mm": 2.4, "fillet_mm": 1.0},
            "metrics": {"mass_g": 55.5},
            "checks": {"dim_ok": "fail", "runout": "pass"},
            "author": "实验员",
            "message": "试验分支提交",
        },
    )
    assert r.status_code == 200
    v3 = r.json()["version"]
    assert v3["version_id"] == "v3" and v3["parent_version_id"] == "v1" and v3["branch"] == "experiment"
    assert v3["author"] == "实验员"

    r = client.get(f"{base}/prj_api/branches")
    assert r.status_code == 200
    branches = r.json()["branches"]
    assert [b["name"] for b in branches] == ["main", "experiment"]
    assert r.json()["count"] == 2
    by_name = {b["name"]: b for b in branches}
    assert by_name["main"]["head_version_id"] == "v2" and by_name["main"]["commit_count"] == 2
    assert by_name["experiment"]["head_version_id"] == "v3" and by_name["experiment"]["commit_count"] == 1
    assert by_name["experiment"]["head"]["version_id"] == "v3"

    r = client.get(f"{base}/prj_api/versions")
    assert r.status_code == 200
    assert r.json()["count"] == 3
    assert [v["version_id"] for v in r.json()["versions"]] == ["v1", "v2", "v3"]

    r = client.get(f"{base}/prj_api/versions", params={"branch": "experiment"})
    assert r.status_code == 200 and r.json()["branch"] == "experiment"
    assert [v["version_id"] for v in r.json()["versions"]] == ["v1", "v3"]
    r = client.get(f"{base}/prj_api/versions", params={"branch": "main"})
    assert [v["version_id"] for v in r.json()["versions"]] == ["v1", "v2"]

    r = client.get(f"{base}/prj_api/versions/v1")
    assert r.status_code == 200
    assert r.json()["version"]["content_hash"] == v1["content_hash"]

    r = client.get(f"{base}/prj_api/versions/v99")
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "VERSION_NOT_FOUND"

    r = client.get(f"{base}/prj_api/diff", params={"from": "v1", "to": "v3"})
    assert r.status_code == 200
    diff = r.json()["diff"]
    assert diff["from_version_id"] == "v1" and diff["to_version_id"] == "v3"
    pchanged = {e["path"]: e for e in diff["params"]["changed"]}
    assert pchanged["size.x"]["delta"] == 2.5 and pchanged["wall_mm"]["delta"] == 0.4
    assert diff["params"]["added"] == [{"path": "fillet_mm", "path_parts": ["fillet_mm"], "value": 1.0}]
    assert diff["metrics"]["changed"][0]["delta"] == 5.5
    assert diff["checks"]["regressions"] == ["dim_ok"]
    assert diff["checks"]["added"] == [{"name": "runout", "status": "pass"}]
    assert diff["summary"]["has_regressions"] is True

    r = client.get(f"{base}/prj_api/diff", params={"from": "v1", "to": "v1"})
    assert r.status_code == 200 and r.json()["diff"]["identical"] is True

    r = client.post(f"{base}/prj_api/rollback", json={"branch": "experiment", "target_version_id": "v1"})
    assert r.status_code == 200
    rb = r.json()
    assert rb["ok"] is True and rb["history_preserved"] is True
    assert rb["target_version_id"] == "v1" and rb["previous_head_version_id"] == "v3"
    v4 = rb["version"]
    assert v4["version_id"] == "v4" and v4["rolled_back_from"] == "v1" and v4["parent_version_id"] == "v3"
    assert v4["branch"] == "experiment"
    assert v4["message"] == "rollback to v1"

    r = client.get(f"{base}/prj_api/diff", params={"from": "v1", "to": "v4"})
    assert r.status_code == 200 and r.json()["diff"]["identical"] is True
    assert r.json()["diff"]["to_summary"]["rolled_back_from"] == "v1"

    r = client.get(f"{base}/prj_api/versions")
    assert [v["version_id"] for v in r.json()["versions"]] == ["v1", "v2", "v3", "v4"]
    r = client.get(f"{base}/prj_api/versions", params={"branch": "experiment"})
    assert [v["version_id"] for v in r.json()["versions"]] == ["v1", "v3", "v4"]

    r = client.get(f"{base}/prj_api/integrity")
    assert r.status_code == 200
    integrity = r.json()["integrity"]
    assert integrity["ok"] is True and integrity["checked_versions"] == 4 and integrity["valid_versions"] == 4

    # 软删（归档）不删文件
    files_before = _json_files_under(tmp_path / "api_root" / "prj_api")
    r = client.delete(f"{base}/prj_api")
    assert r.status_code == 200
    body = r.json()
    assert body["soft_delete"] is True and body["files_removed"] is False
    assert body["project"]["archived"] is True
    assert _json_files_under(tmp_path / "api_root" / "prj_api") == files_before

    r = client.get(base)
    assert r.json()["count"] == 1
    r = client.get(base, params={"include_archived": "true"})
    assert r.json()["count"] == 2
    r = client.get(f"{base}/prj_api")
    assert r.status_code == 200 and r.json()["project"]["archived"] is True

    r = client.post(f"{base}/prj_api/versions", json={"params": {"x": 1}})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "PROJECT_ARCHIVED"

    r = client.post(f"{base}/prj_api/restore")
    assert r.status_code == 200 and r.json()["project"]["archived"] is False
    r = client.get(base)
    assert r.json()["count"] == 2
    r = client.post(f"{base}/prj_api/versions", json={"params": {"x": 9}})
    assert r.status_code == 200 and r.json()["version"]["version_id"] == "v5"


def test_api_error_statuses_and_envelopes(tmp_path: Path):
    client, wb = _make_api(tmp_path, "api_err_root")
    base = ROUTER_PREFIX

    # 404 项目不存在
    for method, path in (
        ("get", f"{base}/missing"),
        ("get", f"{base}/missing/branches"),
        ("get", f"{base}/missing/versions"),
        ("get", f"{base}/missing/versions/v1"),
        ("get", f"{base}/missing/diff?from=v1&to=v2"),
        ("get", f"{base}/missing/integrity"),
        ("delete", f"{base}/missing"),
        ("post", f"{base}/missing/restore"),
        ("patch", f"{base}/missing"),
    ):
        kwargs = {"json": {"name": "x"}} if method == "patch" else {}
        r = getattr(client, method)(path, **kwargs)
        assert r.status_code == 404, (method, path, r.text)
        assert _error_envelope(r)["error"]["code"] == "PROJECT_NOT_FOUND"

    # 400 非法 ID / 路径穿越（路径参数与请求体）
    r = client.get(f"{base}/bad%20id")
    assert r.status_code == 400
    assert _error_envelope(r)["error"]["code"] == "INVALID_PROJECT_ID"
    r = client.get(f"{base}/..evil")
    assert r.status_code == 400
    assert _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.get(f"{base}/a..b")
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.post(base, json={"name": "x", "project_id": "../evil"})
    assert r.status_code == 400
    err = _error_envelope(r)["error"]
    assert err["code"] == "PATH_TRAVERSAL_DETECTED" and err["field"] == "project_id"
    r = client.post(base, json={"name": "x", "project_id": "bad id"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "INVALID_PROJECT_ID"

    # 422 Pydantic 结构错误
    for payload in ({}, {"name": ""}, {"name": "x", "unknown": 1}, {"name": "x" * 121}):
        r = client.post(base, json=payload)
        assert r.status_code == 422, payload

    # 409 重复项目
    assert client.post(base, json={"name": "重复", "project_id": "prj_dup"}).status_code == 200
    r = client.post(base, json={"name": "重复", "project_id": "prj_dup"})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "PROJECT_EXISTS"

    # 分支负例
    r = client.post(f"{base}/prj_dup/branches", json={"name": "bad name"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "INVALID_BRANCH_NAME"
    r = client.post(f"{base}/prj_dup/branches", json={"name": "../x"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.post(f"{base}/prj_dup/branches", json={"name": "experiment", "from_version_id": "v9"})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "VERSION_NOT_FOUND"
    r = client.post(f"{base}/prj_dup/branches", json={"name": "experiment"})
    assert r.status_code == 422 and _error_envelope(r)["error"]["code"] == "NO_VERSIONS_YET"
    r = client.post(f"{base}/prj_dup/branches", json={"name": "x" * 65})
    assert r.status_code == 422  # pydantic max_length

    # 版本提交负例：422 语义校验信封 / 404 分支不存在
    r = client.post(f"{base}/prj_dup/versions", json={"branch": "nope", "params": {"x": 1}})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "BRANCH_NOT_FOUND"
    for payload in (
        {},
        {"branch": "main"},
        {"params": [1, 2]},
        {"params": "x"},
        {"params": {"x": 1}, "message": "m" * 501},
    ):
        r = client.post(f"{base}/prj_dup/versions", json=payload)
        assert r.status_code == 422, payload

    # 第一个合法版本
    r = client.post(f"{base}/prj_dup/versions", json={"params": {}})
    assert r.status_code == 200 and r.json()["version"]["version_id"] == "v1"

    r = client.post(f"{base}/prj_dup/versions", json={"params": {"x": 1}, "checks": {"a": "ok"}})
    assert r.status_code == 422
    err = _error_envelope(r)["error"]
    assert err["code"] == "INVALID_CHECKS" and err["allowed"] == list(CHECK_STATUSES)
    r = client.post(f"{base}/prj_dup/versions", json={"params": {"x": 1}, "metrics": {"m": "high"}})
    assert r.status_code == 422 and _error_envelope(r)["error"]["code"] == "INVALID_METRICS"
    r = client.post(f"{base}/prj_dup/versions", json={"params": {"x": 1}, "author": "   "})
    assert r.status_code == 422 and _error_envelope(r)["error"]["code"] == "INVALID_AUTHOR"
    r = client.post(f"{base}/prj_dup/versions", json={"params": {"x": 1}, "branch": "bad branch"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "INVALID_BRANCH_NAME"
    r = client.post(f"{base}/prj_dup/versions", json={"branch": "main", "params": {"x": 2}})
    assert r.status_code == 200 and r.json()["version"]["version_id"] == "v2"
    r = client.post(
        f"{base}/prj_dup/versions",
        json={"branch": "main", "params": {"x": 3}, "expected_parent_version_id": "v1"},
    )
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "HEAD_CONFLICT"

    # 分支重复 409
    r = client.post(f"{base}/prj_dup/branches", json={"name": "experiment", "from_version_id": "v1"})
    assert r.status_code == 200
    r = client.post(f"{base}/prj_dup/branches", json={"name": "experiment", "from_version_id": "v2"})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "BRANCH_EXISTS"

    # 回退负例
    r = client.post(f"{base}/prj_dup/rollback", json={"branch": "main", "target_version_id": "v2"})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "ALREADY_AT_TARGET"
    r = client.post(f"{base}/prj_dup/rollback", json={"branch": "main", "target_version_id": "v99"})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "VERSION_NOT_FOUND"
    r = client.post(f"{base}/prj_dup/rollback", json={"branch": "nope", "target_version_id": "v1"})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "BRANCH_NOT_FOUND"
    for payload in ({"branch": "main"}, {"branch": "main", "target_version_id": "v1", "extra": 1}):
        r = client.post(f"{base}/prj_dup/rollback", json=payload)
        assert r.status_code == 422, payload
    r = client.post(f"{base}/prj_dup/rollback", json={"branch": "main", "target_version_id": "v1", "message": "m" * 501})
    assert r.status_code == 422

    # diff / versions / patch 查询与语义负例
    r = client.get(f"{base}/prj_dup/diff")
    assert r.status_code == 422
    r = client.get(f"{base}/prj_dup/diff", params={"from": "v1"})
    assert r.status_code == 422
    r = client.get(f"{base}/prj_dup/diff", params={"from": "v1", "to": "v99"})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "VERSION_NOT_FOUND"
    r = client.get(f"{base}/prj_dup/diff", params={"from": "../x", "to": "v1"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.get(f"{base}/prj_dup/versions/bad")
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "INVALID_VERSION_ID"
    r = client.get(f"{base}/prj_dup/versions/..evil")
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.get(f"{base}/prj_dup/versions", params={"branch": "nope"})
    assert r.status_code == 404 and _error_envelope(r)["error"]["code"] == "BRANCH_NOT_FOUND"
    r = client.get(f"{base}/prj_dup/versions", params={"branch": "../x"})
    assert r.status_code == 400 and _error_envelope(r)["error"]["code"] == "PATH_TRAVERSAL_DETECTED"
    r = client.patch(f"{base}/prj_dup", json={})
    assert r.status_code == 422 and _error_envelope(r)["error"]["code"] == "INVALID_REQUEST"
    r = client.patch(f"{base}/prj_dup", json={"name": "   "})
    assert r.status_code == 422 and _error_envelope(r)["error"]["code"] == "INVALID_NAME"

    # 篡改磁盘快照 → 409 VERSION_CORRUPTED 信封（GET version / diff / 提交），integrity 200 报告
    v2_path = tmp_path / "api_err_root" / "prj_dup" / "versions" / "v2.json"
    saved = v2_path.read_bytes()
    record = json.loads(saved.decode("utf-8"))
    record["params"]["x"] = 424242
    v2_path.write_text(json.dumps(record), encoding="utf-8")
    r = client.get(f"{base}/prj_dup/versions/v2")
    assert r.status_code == 409
    err = _error_envelope(r)["error"]
    assert err["code"] == "VERSION_CORRUPTED" and "expected_hash" in err and "stored_hash" in err
    r = client.get(f"{base}/prj_dup/diff", params={"from": "v1", "to": "v2"})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "VERSION_CORRUPTED"
    r = client.post(f"{base}/prj_dup/versions", json={"branch": "main", "params": {"x": 5}})
    assert r.status_code == 409 and _error_envelope(r)["error"]["code"] == "VERSION_CORRUPTED"
    r = client.get(f"{base}/prj_dup/integrity")
    assert r.status_code == 200 and r.json()["integrity"]["ok"] is False
    v2_path.write_bytes(saved)
    assert client.get(f"{base}/prj_dup/integrity").json()["integrity"]["ok"] is True

    # 符号链接项目 → 403 PATH_NOT_ALLOWED 信封
    outside = tmp_path / "api_outside"
    (outside / "fake").mkdir(parents=True)
    try:
        os.symlink(outside / "fake", tmp_path / "api_err_root" / "prj_sym", target_is_directory=True)
    except (OSError, NotImplementedError):  # pragma: no cover
        pass
    else:
        r = client.get(f"{base}/prj_sym")
        assert r.status_code == 403 and _error_envelope(r)["error"]["code"] == "PATH_NOT_ALLOWED"
        r = client.get(base)
        assert r.status_code == 200 and "prj_sym" not in [p["project_id"] for p in r.json()["projects"]]


def test_api_root_injection_env_state_and_settings(tmp_path: Path, monkeypatch):
    env_root = tmp_path / "env_root"
    monkeypatch.setenv(ENV_PROJECTS_DIR, str(env_root))
    assert ProjectWorkbench().root_dir == env_root.resolve()
    # 显式构造参数优先于环境变量
    assert ProjectWorkbench(tmp_path / "explicit").root_dir == (tmp_path / "explicit").resolve()

    # 无 state 注入时走 AIS_PROJECTS_DIR
    app1 = FastAPI()
    app1.include_router(build_projects_router())
    client1 = TestClient(app1)
    r = client1.post(ROUTER_PREFIX, json={"name": "环境变量项目"})
    assert r.status_code == 200
    assert (env_root / r.json()["project"]["project_id"] / "project.json").is_file()
    assert [p["name"] for p in client1.get(ROUTER_PREFIX).json()["projects"]] == ["环境变量项目"]

    # 环境变量缺失时走 app.state.settings.data_dir / projects_workbench
    monkeypatch.delenv(ENV_PROJECTS_DIR, raising=False)
    data_dir = tmp_path / "state_data"
    app2 = FastAPI()
    app2.include_router(build_projects_router())
    app2.state.settings = SimpleNamespace(data_dir=data_dir)
    client2 = TestClient(app2)
    r = client2.post(ROUTER_PREFIX, json={"name": "设置目录项目"})
    assert r.status_code == 200
    pid = r.json()["project"]["project_id"]
    assert (data_dir / "projects_workbench" / pid / "project.json").is_file()

    # app.state.project_workbench 注入优先级最高（即使环境变量存在）
    injected_root = tmp_path / "injected_root"
    monkeypatch.setenv(ENV_PROJECTS_DIR, str(env_root))
    app3 = FastAPI()
    app3.include_router(build_projects_router())
    app3.state.project_workbench = ProjectWorkbench(injected_root, clock=_Clock())
    client3 = TestClient(app3)
    r = client3.post(ROUTER_PREFIX, json={"name": "注入项目"})
    assert r.status_code == 200
    pid3 = r.json()["project"]["project_id"]
    assert (injected_root / pid3 / "project.json").is_file()
    assert not (env_root / pid3).exists()

    # 状态里的实例只创建一次并复用
    r = client3.post(ROUTER_PREFIX, json={"name": "注入项目 2", "project_id": pid3})
    assert r.status_code == 409  # 同一实例里可见前一个项目，说明复用了注入实例


def test_api_mounted_in_server_and_route_inventory(tmp_path: Path):
    assert MOUNTED_IN_SERVER is True
    assert ROUTER_PREFIX == "/api/v2/projects"
    server_src = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "from ais.api_projects import build_projects_router" in server_src
    assert "app.include_router(build_projects_router())" in server_src

    app = FastAPI()
    app.include_router(build_projects_router())
    schema = app.openapi()
    expected = {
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
    actual = {
        (method.upper(), path)
        for path, operations in schema["paths"].items()
        for method in operations
        if path.startswith(ROUTER_PREFIX)
    }
    assert expected <= actual
    # 全部 14 条业务路由
    assert len(actual) == len(expected)


# --------------------------------------------------------------------------- #
# 8b) 并发 / 目录边界 / 默认根目录
# --------------------------------------------------------------------------- #
def test_concurrent_commits_are_serialized_with_unique_versions(root: Path):
    fixed = lambda: datetime(2027, 1, 2, 9, 0, 0, tzinfo=timezone.utc)  # noqa: E731
    wb = ProjectWorkbench(root, clock=fixed)
    wb.create_project("并发项目", project_id="prj_conc")
    wb.commit_version("prj_conc", params={"n": 0})

    def do_commit(i: int):
        return wb.commit_version("prj_conc", params={"n": i}, message=f"worker-{i}")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(do_commit, range(1, 9)))
    ids = sorted((r["version_id"] for r in results), key=lambda vid: int(vid[1:]))
    assert ids == [f"v{i}" for i in range(2, 10)]
    chain = wb.list_versions("prj_conc", branch="main")
    assert [v["version_id"] for v in chain] == [f"v{i}" for i in range(1, 10)]
    # 每个新版本的父指针恰好是链上前一个版本（无分叉、无丢写）
    assert [v["parent_version_id"] for v in chain] == [None] + [f"v{i}" for i in range(1, 9)]
    assert wb.verify_integrity("prj_conc")["ok"] is True
    _assert_no_tmp_files(root)


def test_concurrent_expected_parent_allows_only_one_winner(root: Path):
    fixed = lambda: datetime(2027, 1, 2, 9, 0, 0, tzinfo=timezone.utc)  # noqa: E731
    wb = ProjectWorkbench(root, clock=fixed)
    wb.create_project("乐观并发", project_id="prj_cas")
    wb.commit_version("prj_cas", params={"n": 0})

    def attempt(i: int):
        try:
            rec = wb.commit_version("prj_cas", params={"n": i}, expected_parent_version_id="v1")
            return ("ok", rec["version_id"])
        except WorkbenchError as exc:
            return (exc.code, exc.status_code)

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(attempt, range(6)))
    wins = [o for o in outcomes if o[0] == "ok"]
    conflicts = [o for o in outcomes if o[0] == "HEAD_CONFLICT"]
    assert len(wins) == 1 and wins[0][1] == "v2"
    assert len(conflicts) == 5 and all(o[1] == 409 for o in conflicts)
    assert [v["version_id"] for v in wb.list_versions("prj_cas")] == ["v1", "v2"]


def test_list_projects_skips_foreign_entries_and_reports_corrupt_meta(root: Path):
    wb = ProjectWorkbench(root, clock=_Clock())
    wb.create_project("正常项目", project_id="prj_ok")
    (root / "not-a-project").mkdir()
    (root / "not-a-project" / "readme.txt").write_text("hi", encoding="utf-8")
    (root / "loose_file.txt").write_text("hi", encoding="utf-8")
    (root / "bad id").mkdir()  # 非法目录名直接跳过
    (root / "prj_emptydir").mkdir()  # 合法 ID 但没有 project.json → 跳过
    assert [p["project_id"] for p in wb.list_projects()] == ["prj_ok"]

    corrupt_dir = root / "prj_corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "project.json").write_text("{broken", encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_project("prj_corrupt")
    assert _err_code(exc_info) == ("PROJECT_CORRUPTED", 409)
    with pytest.raises(WorkbenchError) as exc_info:
        wb.list_projects()
    assert _err_code(exc_info) == ("PROJECT_CORRUPTED", 409)
    # 结构不合法（缺 branches）也算损坏
    minimal = {"module": MODULE_NAME, "record_type": "project_meta", "project_id": "prj_corrupt"}
    (corrupt_dir / "project.json").write_text(json.dumps(minimal), encoding="utf-8")
    with pytest.raises(WorkbenchError) as exc_info:
        wb.get_project("prj_corrupt")
    assert _err_code(exc_info) == ("PROJECT_CORRUPTED", 409)
    (corrupt_dir / "project.json").unlink()
    assert [p["project_id"] for p in wb.list_projects()] == ["prj_ok"]


def test_default_root_env_and_lazy_directory_creation(tmp_path: Path, monkeypatch):
    monkeypatch.delenv(ENV_PROJECTS_DIR, raising=False)
    monkeypatch.chdir(tmp_path)
    wb = ProjectWorkbench()
    assert wb.root_dir == (tmp_path / "data" / "projects_workbench").resolve()
    # 读操作不落地创建目录
    assert wb.list_projects() == []
    assert not wb.root_dir.exists()
    wb.create_project("惰性目录", project_id="prj_lazy")
    assert (wb.root_dir / "prj_lazy" / "project.json").is_file()
    assert wb.verify_integrity("prj_lazy") == {
        "ok": True,
        "project_id": "prj_lazy",
        "checked_versions": 0,
        "valid_versions": 0,
        "branch_count": 1,
        "corrupted": [],
    }
    monkeypatch.setenv(ENV_PROJECTS_DIR, str(tmp_path / "from_env"))
    assert ProjectWorkbench().root_dir == (tmp_path / "from_env").resolve()


# --------------------------------------------------------------------------- #
# 9) 卫生与边界
# --------------------------------------------------------------------------- #
def test_zero_new_dependencies_and_offline_socket_blocked(tmp_path: Path, monkeypatch):
    allowed_top = {
        "__future__",
        "copy",
        "datetime",
        "hashlib",
        "hmac",
        "json",
        "math",
        "os",
        "pathlib",
        "re",
        "threading",
        "typing",
        "uuid",
        "fastapi",
        "pydantic",
        "starlette",
        "ais",
    }
    forbidden = {
        "requests",
        "httpx",
        "urllib",
        "http",
        "socket",
        "sqlite3",
        "subprocess",
        "shutil",
        "tempfile",
        "torch",
        "numpy",
        "trimesh",
        "build123d",
        "yaml",
        "pickle",
    }
    files = [
        REPO_ROOT / "ais" / "projects" / "__init__.py",
        REPO_ROOT / "ais" / "projects" / "workbench.py",
        REPO_ROOT / "ais" / "api_projects.py",
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names = [node.module.split(".")[0]]
            for name in names:
                assert name not in forbidden, f"{path.name} imports forbidden dependency {name}"
                assert name in allowed_top, f"{path.name} imports unexpected top-level module {name}"

    # 拦截 socket 后完整流程仍可运行（零外呼）
    real_socket = socket.socket

    class _BlockedSocket(real_socket):
        def __init__(self, *args, **kwargs):
            raise AssertionError("network access attempted during C6 workbench operations")

    monkeypatch.setattr(socket, "socket", _BlockedSocket)
    try:
        wb = ProjectWorkbench(tmp_path / "offline", clock=_Clock())
        wb.create_project("离线项目", project_id="prj_off")
        wb.commit_version("prj_off", params={"x": 1}, metrics={"m": 1.0}, checks={"c": "pass"})
        wb.commit_version("prj_off", params={"x": 2}, metrics={"m": 2.0}, checks={"c": "fail"})
        wb.create_branch("prj_off", "experiment", from_version_id="v1")
        wb.commit_version("prj_off", branch="experiment", params={"x": 3})
        diff = wb.diff_versions("prj_off", "v1", "v2")
        assert diff["checks"]["regressions"] == ["c"]
        rb = wb.rollback_to("prj_off", "main", "v1")
        assert rb["version"]["rolled_back_from"] == "v1"
        assert wb.verify_integrity("prj_off")["ok"] is True
    finally:
        monkeypatch.undo()
    assert socket.socket is real_socket


def test_new_files_have_no_local_paths_or_secrets():
    files = [
        REPO_ROOT / "ais" / "projects" / "__init__.py",
        REPO_ROOT / "ais" / "projects" / "workbench.py",
        REPO_ROOT / "ais" / "api_projects.py",
        REPO_ROOT / "tests" / "unit" / "test_c6_project_version_workbench.py",
    ]
    # 用拼接避免测试文件自身命中这些字面量
    forbidden_literals = [
        "/work" + "space",
        "/ho" + "me/",
        "/Us" + "ers/",
        ".scra" + "tch",
        "C:\\\\Us" + "ers",
        "/ro" + "ot/",
        "/tm" + "p/",
    ]
    secret_re = re.compile(r"(sk-[A-Za-z0-9]{12,}|Bearer\s+[A-Za-z0-9._-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,})")
    for path in files:
        text = path.read_text(encoding="utf-8")
        for bad in forbidden_literals:
            assert bad not in text, f"{path.name} contains forbidden local path marker {bad!r}"
        assert not secret_re.search(text), f"{path.name} contains a secret-like token"

    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8")
    c6_lines = [ln for ln in progress.splitlines() if "C6" in ln and "feat/c6-project-version-workbench" in ln]
    assert c6_lines, "docs/PROGRESS.md missing C6 line"
    for line in c6_lines:
        for bad in forbidden_literals:
            assert bad not in line, f"PROGRESS C6 line contains forbidden marker {bad!r}"
        assert not secret_re.search(line)


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        which = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if which.returncode != 0:
        pytest.skip("base commit not available in this clone")
    # 11 个受保护文件相对原基线 74086ca 必须严格 0 字节。
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *PROTECTED_FILES],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"C6 must leave protected files byte-identical: {diff.stdout}"
    # C5 + C6 + C7 在 ais/server.py 只新增 9 行挂载 /api/v2/engines/*、/api/v2/projects/*、/api/v2/connector/*
    # （每棒 1 import + 1 注释 + 1 include_router = 3 行）；
    # 按 #606/#608 同口径：server.py 单列为「只增不删、最多 +9 行」。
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
        assert int(deleted_s) == 0, f"ais/server.py deleted lines vs {BASE_COMMIT}: {server_diff.stdout}"
        assert int(added_s) <= 9, f"ais/server.py added more than the allowed 9 mount lines (C5 + C6 + C7): {server_diff.stdout}"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--", *PROTECTED_FILES, "ais/server.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert status.returncode == 0 and status.stdout.strip() == "", status.stdout


def test_progress_documentation_line_is_honest_and_on_top():
    progress_path = REPO_ROOT / "docs" / "PROGRESS.md"
    lines = progress_path.read_text(encoding="utf-8").splitlines()
    c6_index = next((i for i, ln in enumerate(lines) if "C6" in ln and "feat/c6-project-version-workbench" in ln), -1)
    assert c6_index >= 0, "docs/PROGRESS.md missing C6 line"
    c4_index = next((i for i, ln in enumerate(lines) if "C4" in ln and "feat/c4-img2mesh-feasibility" in ln), -1)
    assert c4_index >= 0 and c6_index < c4_index, "C6 line must sit at the top of the status list"
    assert lines[c6_index + 1].startswith("- **C5"), "C5 line must immediately follow the C6 line"
    line = lines[c6_index]
    assert line.startswith("- **C6")
    for token in (
        "ais/projects/workbench.py",
        "ais/api_projects.py",
        "tests/unit/test_c6_project_version_workbench.py",
        "feat/c6-project-version-workbench",
        "VERSION_CORRUPTED",
        "7c87927",
        "#609",
        "MOUNTED_IN_SERVER = False",
        "1,954",
        "ais/server.py",
        "74086ca",
    ):
        assert token in line, f"PROGRESS C6 line missing token: {token}"
    assert "/work" + "space" not in line and ".scra" + "tch" not in line
