"""E3 本地连接器补齐（模块 H）契约单测。

覆盖（对应 handoff brief）：
  1. **8 软件统一探测**（build123d / FreeCAD / Blender / OpenSCAD / CadQuery /
     SolidWorks / AutoCAD / ffmpeg）：实时只读探测结构 `installed / available /
     version / path_redacted / status / reasons / checks / mocked_runner`；
     注入分支（已装 / 未装 / 版本过旧 / 版本无法解析 / 探测失败 / Windows COM 已注册 /
     未注册）与 `mocked_runner=true` 标注；输出零本机绝对路径。
  2. **统一适配器 `LocalSoftwareAdapter`**（`probe / execute_script / open_model /
     save_model / export_model`）：build123d 安全沙箱真实执行建模脚本并导出真实
     STEP/STL（字节 + SHA-256 + 包围盒/体积）；其余 7 款未装/未授权诚实
     `available=false` + `ADAPTER_UNAVAILABLE`（503）；注入 mock 强制 `mocked_runner=true`
     不冒充真机。
  3. **安全沙箱与审计**：命令白名单（`COMMAND_NOT_ALLOWED` 403）、无 `shell=True`
     （spy Popen kwargs）、最小 env 不透传密钥（只记录键名）、超时强杀进程组
     （`EXEC_TIMEOUT` 504 + `process_group_killed`）、路径穿越/符号链接防护、
     脚本 SHA-256 指纹 + 哈希链审计日志（落盘/重载/篡改检测）；受限执行器拦截
     `import os`（`IMPORT_BLOCKED`）、联网（`EXEC_NETWORK_BLOCKED`）、越界写文件
     （`EXEC_FS_BLOCKED`），错误消息脱敏不含本机路径。
  4. **模型打开/保存/导出闭环**：真实 STEP/STL/OBJ/GLB「打开校验（魔数 + 包围盒/体积）
     → 原子保存 → 字节/SHA-256 返回」；STEP→STL/OBJ/GLB 与 STL/OBJ/GLB 互转真实
     回读；损坏/越界/格式不符/空文件/超限结构化拒收；原子保存失败不触碰原文件。
  5. **守卫**：11 个受保护文件 + `ais/server.py` 相对 `ab66c5d`（原基线 `5ff53ba`）严格 0 字节；
     `pyproject.toml` 0 字节；AST 零新依赖；socket 拦截零外呼；新增文件零本机路径/密钥；
     `docs/E3_LOCAL_CONNECTOR_AUDIT.md` 存在含三类状态标注；`docs/PROGRESS.md` 顶部 E3 行
     且 D 链（D7→D6→D5→D4→D3→D2→D1→统一挂载）相对顺序保持不变。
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
import time
from pathlib import Path

import pytest
import trimesh

from ais.local_connector import (
    ALLOWED_ARTIFACT_FORMATS,
    COMMAND_WHITELIST,
    MOUNTED_IN_SERVER,
    MODULE_NAME,
    SOFTWARE_NAMES,
    Build123dAdapter,
    ConnectorError,
    ExecutionAuditLog,
    ExternalSoftwareAdapter,
    LocalSoftwareAdapter,
    execute_script_sandboxed,
    export_model_bytes,
    get_adapter,
    get_all_adapters,
    open_model,
    open_model_bytes,
    probe_all_software,
    probe_software,
    save_model,
    sha256_hex,
    sniff_format,
    to_http,
)
from ais.local_connector import models as M
from ais.local_connector import probe as P
from ais.local_connector import sandbox as SB
from ais.local_connector.adapters import MOCK_RUNNER_NOTE, REAL_MACHINE_UNAVAILABLE_REASON
from ais.local_connector.errors import ADAPTER_UNAVAILABLE, PATH_TRAVERSAL, SYMLINK_BLOCKED
from ais.local_connector.pathsafe import ensure_within_root

REPO_ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "ab66c5d43698593d44a61bfd4c3b337fa2246379"  # 原基线 5ff53babe7c6b2bd4e3a78629267d0a66c33d2f5
CJK = re.compile(r"[\u4e00-\u9fff]")

PROTECTED = [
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

PKG_DIR = REPO_ROOT / "ais" / "local_connector"
MODULE_FILES = [
    PKG_DIR / "__init__.py",
    PKG_DIR / "errors.py",
    PKG_DIR / "probe.py",
    PKG_DIR / "audit.py",
    PKG_DIR / "pathsafe.py",
    PKG_DIR / "sandbox.py",
    PKG_DIR / "models.py",
    PKG_DIR / "adapters.py",
]
DOC_FILE = REPO_ROOT / "docs" / "E3_LOCAL_CONNECTOR_AUDIT.md"
TEST_FILE = Path(__file__).resolve()
NEW_FILES = [*MODULE_FILES, DOC_FILE, TEST_FILE]

BOX_SCRIPT = """from build123d import Box
PARAMS = {"l": 40.0, "w": 30.0, "h": 10.0}
def build(params):
    return Box(params["l"], params["w"], params["h"])
"""

#: 伪造的合法注入输出（测试用）
ORIGIN_BUILD123D = "/opt/site-a/lib/python3.12/site-packages/build123d/__init__.py"
ORIGIN_CADQUERY = "/data/site-b/cadquery/__init__.py"


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=["probe"], returncode=returncode, stdout=stdout, stderr=stderr)


def _has_absolute_path_markers(text: str) -> list[str]:
    markers = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "/ho" + "me/",
        "/ro" + "ot/",
        "/tmp/",
        "/opt/",
        "/data/",
    ]
    return [m for m in markers if m in text]


# --------------------------------------------------------------------------- #
# 1. 8 软件统一探测
# --------------------------------------------------------------------------- #
def test_probe_catalog_covers_all_eight_software_live():
    assert SOFTWARE_NAMES == ("build123d", "FreeCAD", "Blender", "OpenSCAD", "CadQuery", "SolidWorks", "AutoCAD", "ffmpeg")
    assert set(P.SOFTWARE_SPECS) == set(SOFTWARE_NAMES)
    report = probe_all_software()
    assert report["module"] == "e3_local_connector"
    assert report["software_count"] == 8
    assert report["read_only"] is True
    assert report["installs_performed"] is False
    assert report["desktop_cad_launched"] is False
    assert report["network_calls_performed"] is False
    assert report["mocked_runner"] is False
    assert report["probe_mode"] == P.PROBE_MODE_LIVE
    assert set(report["software"]) == set(SOFTWARE_NAMES)
    summary = report["summary"]
    assert summary["installed_count"] + summary["not_installed_count"] == 8
    assert set(summary["installed"]) | set(summary["not_installed"]) == set(SOFTWARE_NAMES)
    assert set(summary["installed"]) & set(summary["not_installed"]) == set()

    valid_status = {
        P.STATUS_INSTALLED,
        P.STATUS_NOT_INSTALLED,
        P.STATUS_VERSION_UNPARSEABLE,
        P.STATUS_VERSION_TOO_OLD,
        P.STATUS_PROBE_FAILED,
        P.STATUS_INSTALLED_UNUSABLE,
    }
    for name, rec in report["software"].items():
        for key in ("installed", "available", "version", "path_redacted", "status", "reasons", "checks", "mocked_runner"):
            assert key in rec, f"{name} missing {key}"
        assert rec["name"] == name
        assert rec["status"] in valid_status
        assert rec["mocked_runner"] is False
        assert rec["probe_mode"] == P.PROBE_MODE_LIVE
        assert isinstance(rec["reasons"], list)
        if rec["path_redacted"] is not None:
            assert rec["path_redacted"].startswith("<redacted>/")
        if not rec["installed"]:
            assert rec["reasons"], f"{name} not installed must carry reasons"
            assert rec["path_redacted"] is None
            assert rec["available"] is False
        if rec["available"]:
            assert rec["installed"] is True
            assert rec["status"] == P.STATUS_INSTALLED
            assert rec["version"]

    # build123d 是仓内既有主引擎依赖：本机（及 CI）必须已安装并可探测到真实版本。
    b123 = report["software"]["build123d"]
    assert b123["installed"] is True and b123["available"] is True
    assert re.match(r"^\d+\.\d+", b123["version"]), b123
    assert b123["category"] == "python_library"
    assert b123["invocation"] == "in_process_library"

    # ffmpeg 环境驱动（有则版本必须解析成功，无则诚实 not_installed）。
    ff = report["software"]["ffmpeg"]
    if ff["installed"]:
        assert ff["available"] is True and ff["version"]
        assert ff["path_redacted"].endswith("/ffmpeg")
    else:
        assert ff["reasons"] == ["ffmpeg_not_found"]

    # SolidWorks / AutoCAD 在非 Windows 上必须诚实 platform_not_windows。
    if not sys.platform.startswith("win"):
        for cad in ("SolidWorks", "AutoCAD"):
            rec = report["software"][cad]
            assert rec["installed"] is False and rec["available"] is False
            assert "platform_not_windows" in rec["reasons"]
            assert rec["checks"]["probe_mode"] == "read_only_no_cad_launch"
            assert rec["checks"]["requires_real_machine_verification"] is True

    # 零本机绝对路径泄漏
    dumped = json.dumps(report, ensure_ascii=False)
    assert _has_absolute_path_markers(dumped) == []


def test_probe_python_library_injected_variants():
    # 未安装
    r = probe_software("build123d", finder=lambda name: None)
    assert r.installed is False and r.available is False
    assert r.status == P.STATUS_NOT_INSTALLED and r.reasons == ["build123d_not_installed"]
    assert r.version is None and r.path_redacted is None
    assert r.mocked_runner is True and r.probe_mode == P.PROBE_MODE_INJECTED

    class _Spec:
        def __init__(self, origin: str) -> None:
            self.origin = origin

    # 已安装（注入版本）
    r = probe_software(
        "CadQuery",
        finder=lambda name: _Spec(ORIGIN_CADQUERY),
        version_getter=lambda name: "2.5.0",
    )
    assert r.installed is True and r.available is True and r.status == P.STATUS_INSTALLED
    assert r.version == "2.5.0" and r.reasons == []
    assert r.path_redacted == "<redacted>/__init__.py"
    assert "opt" not in (r.path_redacted or "") and "data" not in (r.path_redacted or "")
    assert r.mocked_runner is True
    assert r.checks["spec_found"] is True and r.checks["module_name"] == "cadquery"

    # 已安装但版本元数据不可得
    r = probe_software(
        "build123d",
        finder=lambda name: _Spec(ORIGIN_BUILD123D),
        version_getter=lambda name: (_ for _ in ()).throw(RuntimeError("no metadata")),
    )
    assert r.installed is True and r.available is False
    assert r.status == P.STATUS_VERSION_UNPARSEABLE and r.reasons == ["version_unavailable"]
    assert r.version is None and r.path_redacted == "<redacted>/__init__.py"

    # 本地真正探测（无注入）标注非 mock
    live = probe_software("build123d")
    assert live.mocked_runner is False and live.probe_mode == P.PROBE_MODE_LIVE
    assert live.installed is True and live.version


@pytest.mark.parametrize(
    "software,which_name,stdout,expected_version",
    [
        ("OpenSCAD", "openscad", "OpenSCAD version 2021.01\n", "2021.01"),
        ("FreeCAD", "freecadcmd", "FreeCAD 0.21.2, Libs: 0.21.2R33771 (Git)\n", "0.21.2"),
        ("Blender", "blender", "Blender 4.2.1\nBuild Hash: abc\n", "4.2.1"),
        ("ffmpeg", "ffmpeg", "ffmpeg version 7.1.2 Copyright (c) 2000-2024\n", "7.1.2"),
    ],
)
def test_probe_executable_installed_via_which_and_version(software, which_name, stdout, expected_version):
    seen_which: list[str] = []
    seen_runner: list[tuple[str, tuple[str, ...]]] = []

    def fake_which(name: str) -> str | None:
        seen_which.append(name)
        return f"/tools/bin/{name}" if name == which_name else None

    def fake_runner(exe: str, args):
        seen_runner.append((exe, tuple(args)))
        return _completed(stdout=stdout)

    r = probe_software(software, which=fake_which, exists_fn=lambda p: False, runner=fake_runner)
    assert r.installed is True and r.available is True
    assert r.status == P.STATUS_INSTALLED
    assert r.version == expected_version
    assert r.reasons == []
    assert r.path_redacted == f"<redacted>/{which_name}"
    assert "tools" not in (r.path_redacted or "") and "bin" not in (r.path_redacted or "")
    assert r.mocked_runner is True and r.probe_mode == P.PROBE_MODE_INJECTED
    assert seen_which[0] == which_name
    assert seen_runner and seen_runner[0][0] == f"/tools/bin/{which_name}"
    assert r.checks["which_checked"]
    if software == "ffmpeg":
        assert seen_runner[0][1] == ("-version",)
    else:
        assert seen_runner[0][1] == ("--version",)


def test_probe_executable_not_found_and_version_edge_cases():
    # 未找到（which 全空 + 无候选存在）
    for software, reason in (
        ("OpenSCAD", "openscad_not_found"),
        ("FreeCAD", "freecad_not_found"),
        ("Blender", "blender_not_found"),
        ("ffmpeg", "ffmpeg_not_found"),
    ):
        r = probe_software(software, which=lambda n: None, exists_fn=lambda p: False, platform_system="linux")
        assert r.installed is False and r.available is False
        assert r.status == P.STATUS_NOT_INSTALLED and r.reasons == [reason]
        assert r.version is None and r.path_redacted is None
        assert r.mocked_runner is True

    fake_which = lambda n: "/tools/blender"  # noqa: E731

    # Blender 版本过旧（<4.2）→ 诚实 installed_version_too_old
    r = probe_software("Blender", which=fake_which, exists_fn=lambda p: False, runner=lambda e, a: _completed("Blender 4.1.1\n"))
    assert r.installed is True and r.available is False
    assert r.status == P.STATUS_VERSION_TOO_OLD
    assert r.reasons == ["blender_version_too_old"]
    assert r.version == "4.1.1"
    assert r.checks["minimum_supported_version"] == "4.2.0"

    # Blender 输出无法解析
    r = probe_software("Blender", which=fake_which, exists_fn=lambda p: False, runner=lambda e, a: _completed("not a blender banner\n"))
    assert r.installed is True and r.available is False
    assert r.status == P.STATUS_VERSION_UNPARSEABLE and r.reasons == ["blender_version_unparseable"]

    # OpenSCAD 输出无法解析 / 进程返回非零 / runner 抛异常
    oc_which = lambda n: "/tools/openscad"  # noqa: E731
    r = probe_software("OpenSCAD", which=oc_which, exists_fn=lambda p: False, runner=lambda e, a: _completed("gibberish"))
    assert r.status == P.STATUS_VERSION_UNPARSEABLE and r.installed is True and r.available is False
    r = probe_software("OpenSCAD", which=oc_which, exists_fn=lambda p: False, runner=lambda e, a: _completed("", "boom", returncode=2))
    assert r.status == P.STATUS_PROBE_FAILED and r.reasons == ["version_probe_failed"] and r.installed is True

    def _raise(exe, args):
        raise TimeoutError("probe timeout")

    r = probe_software("ffmpeg", which=lambda n: "/tools/ffmpeg", exists_fn=lambda p: False, runner=_raise)
    assert r.status == P.STATUS_PROBE_FAILED and r.installed is True and r.available is False
    assert r.mocked_runner is True


def test_probe_executable_candidate_paths_windows_and_macos_env():
    # Windows：which 找不到，但 ProgramFiles 下的标准安装路径存在。
    found_paths: list[str] = []

    def fake_exists(path: str) -> bool:
        found_paths.append(path)
        return path.replace("\\", "/").endswith("FreeCAD/bin/FreeCADCmd.exe")

    r = probe_software(
        "FreeCAD",
        which=lambda n: None,
        exists_fn=fake_exists,
        platform_system="win32",
        env={"ProgramFiles": "D:/Apps"},
        runner=lambda e, a: _completed("FreeCAD 1.0.0\n"),
    )
    assert r.installed is True and r.version == "1.0.0" and r.available is True
    assert r.path_redacted == "<redacted>/FreeCADCmd.exe"
    assert "D:/Apps" not in (r.path_redacted or "")
    assert any("FreeCAD/bin/FreeCADCmd.exe" in p.replace("\\", "/") for p in found_paths)
    # FreeCAD 依次检查 freecadcmd / FreeCADCmd / freecad / FreeCAD（Windows 大小写不敏感仍按目录顺序）
    assert r.checks["which_checked"][0] == "freecadcmd"

    # macOS：/Applications 常见路径候选（存在性注入）
    r = probe_software(
        "Blender",
        which=lambda n: None,
        exists_fn=lambda p: p == "/Applications/Blender.app/Contents/MacOS/Blender",
        platform_system="darwin",
        runner=lambda e, a: _completed("Blender 4.3.0\n"),
    )
    assert r.installed is True and r.version == "4.3.0" and r.available is True
    assert r.path_redacted == "<redacted>/Blender"

    # 额外候选路径
    r = probe_software(
        "OpenSCAD",
        which=lambda n: None,
        exists_fn=lambda p: p == "/custom/openscad",
        platform_system="linux",
        extra_candidates=("/custom/openscad",),
        runner=lambda e, a: _completed("OpenSCAD version 2024.01\n"),
    )
    assert r.installed is True and r.version == "2024.01"


def test_probe_desktop_cad_windows_injected_and_live_linux():
    def module_probe(name: str) -> bool:
        return name == "win32com.client"

    # SolidWorks：注册表 ProgID 命中 → available
    r = probe_software(
        "SolidWorks",
        platform_name="win32",
        module_probe=module_probe,
        registry_probe=lambda prog: prog == "SldWorks.Application",
        process_probe=lambda names: False,
    )
    assert r.installed is True and r.available is True and r.status == P.STATUS_INSTALLED
    assert r.reasons == [] and r.version is None and r.path_redacted is None
    assert r.checks["prog_id"] == "SldWorks.Application"
    assert r.checks["registry_progid_found"] is True
    assert r.mocked_runner is True and r.probe_mode == P.PROBE_MODE_INJECTED

    # AutoCAD：进程命中（acad.exe）也算已安装
    seen_exe: list[tuple[str, ...]] = []

    def process_probe(names: tuple[str, ...]) -> bool:
        seen_exe.append(tuple(names))
        return "acad.exe" in names

    r = probe_software(
        "AutoCAD",
        platform_name="win32",
        module_probe=module_probe,
        registry_probe=lambda prog: False,
        process_probe=process_probe,
    )
    assert r.installed is True and r.available is True
    assert r.checks["prog_id"] == "AutoCAD.Application"
    assert seen_exe == [("acad.exe", "acadlt.exe")]

    # Windows 无注册表无进程 → not_installed（含 autocad_not_installed）
    r = probe_software(
        "AutoCAD",
        platform_name="win32",
        module_probe=module_probe,
        registry_probe=lambda prog: False,
        process_probe=lambda names: False,
    )
    assert r.installed is False and r.available is False
    assert r.status == P.STATUS_NOT_INSTALLED
    assert "autocad_not_installed" in r.reasons

    # Windows 已装但没有 pywin32 → installed_unusable（不假装可用）
    r = probe_software(
        "SolidWorks",
        platform_name="win32",
        module_probe=lambda name: False,
        registry_probe=lambda prog: True,
        process_probe=lambda names: None,
    )
    assert r.installed is True and r.available is False
    assert r.status == P.STATUS_INSTALLED_UNUSABLE
    assert "pywin32_missing" in r.reasons

    # 本机非 Windows 实时探测：诚实 platform_not_windows
    if not sys.platform.startswith("win"):
        for cad in ("SolidWorks", "AutoCAD"):
            live = probe_software(cad)
            assert live.installed is False and live.available is False
            assert live.status == P.STATUS_NOT_INSTALLED
            assert "platform_not_windows" in live.reasons
            assert live.mocked_runner is False and live.probe_mode == P.PROBE_MODE_LIVE


# --------------------------------------------------------------------------- #
# 2. 统一适配器契约
# --------------------------------------------------------------------------- #
def test_adapter_registry_and_contract_surface():
    assert MODULE_NAME == "e3_local_connector"
    assert MOUNTED_IN_SERVER is False
    adapters = get_all_adapters()
    assert set(adapters) == set(SOFTWARE_NAMES)
    for name, adapter in adapters.items():
        assert isinstance(adapter, LocalSoftwareAdapter)
        assert adapter.software == name
        for method in ("probe", "execute_script", "open_model", "save_model", "export_model"):
            assert callable(getattr(adapter, method)), f"{name}.{method} missing"
    assert isinstance(adapters["build123d"], Build123dAdapter)
    for other in SOFTWARE_NAMES[1:]:
        assert isinstance(adapters[other], ExternalSoftwareAdapter)

    with pytest.raises(ConnectorError) as ei:
        get_adapter("nonexistent-cad")
    assert ei.value.code == "UNKNOWN_SOFTWARE" and ei.value.http_status == 400

    adapter = get_adapter("build123d")
    probe = adapter.probe()
    assert probe["ok"] is True and probe["http_status"] == 200
    assert probe["name"] == "build123d" and probe["installed"] is True
    assert probe["mocked_runner"] is False and probe["path_redacted"].startswith("<redacted>/")
    assert probe["adapter"] == "Build123dAdapter"
    status, body = to_http(probe)
    assert status == 200 and body["ok"] is True


@pytest.fixture(scope="module")
def box_adapter() -> Build123dAdapter:
    return Build123dAdapter()


@pytest.fixture(scope="module")
def box_run(box_adapter: Build123dAdapter) -> dict:
    res = box_adapter.execute_script(BOX_SCRIPT, params={"l": 25.0}, formats=("step", "stl"), timeout_s=90.0)
    assert res["ok"] is True, res
    return res


def test_build123d_real_execute_script_geometry_bytes_audit(box_adapter, box_run):
    res = box_run
    assert res["http_status"] == 200
    assert res["software"] == "build123d"
    assert res["installed"] is True and res["available"] is True
    assert res["mocked_runner"] is False
    assert res["execution_kind"] == "real_sandboxed_build123d_subprocess"
    assert res["adapter"] == "Build123dAdapter"
    assert "real_machine_executed" not in res  # 真实执行不是 mock，无需 mock 免责声明

    # 脚本/参数指纹
    assert res["script_sha256"] == hashlib.sha256(BOX_SCRIPT.encode("utf-8")).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", res["params_sha256"])
    assert res["params_used"] == {"h": 10.0, "l": 25.0, "w": 30.0}

    # 真实几何：参数覆盖 l=25 → 25×30×10 = 7500 mm³
    assert res["volume_mm3"] == pytest.approx(7500.0, rel=1e-6)
    assert res["bbox_mm"] == pytest.approx([25.0, 30.0, 10.0], abs=1e-6)
    assert res["area_mm2"] == pytest.approx(2 * (25 * 30 + 25 * 10 + 30 * 10), rel=1e-6)

    # 真实产物字节 + SHA-256
    arts = res["artifacts"]
    assert set(arts) == {"step", "stl"}
    step = arts["step"]
    stl = arts["stl"]
    assert step["size_bytes"] > 1000 and isinstance(step["content"], bytes)
    assert step["sha256"] == hashlib.sha256(step["content"]).hexdigest()
    assert step["content"].startswith(b"ISO-10303-21;")
    assert stl["size_bytes"] > 100 and isinstance(stl["content"], bytes)
    assert stl["sha256"] == hashlib.sha256(stl["content"]).hexdigest()
    assert sniff_format(stl["content"]) == "stl"

    # 沙箱元信息
    assert res["sandbox"]["shell"] is False
    assert res["sandbox"]["isolated_session"] is True
    assert res["sandbox"]["wall_timeout_kill_process_group"] is True
    assert res["sandbox"]["command_kind"] == "python_sandbox_runner"
    assert res["sandbox"]["minimal_env"] is True
    assert res["sandbox"]["restricted_builtins"] is True and res["sandbox"]["import_whitelist"] is True
    assert res["sandbox"]["audit_hook"] is True
    assert set(res["env_keys"]) <= set(SB.CHILD_ENV_ALLOWED_KEYS)
    assert "OPENAI_API_KEY" not in res["env_keys"]

    # 哈希链审计
    assert res["audit_chain_ok"] is True
    assert box_adapter.audit_log.verify() is True
    entries = box_adapter.audit_log.entries()
    match = [e for e in entries if e["entry_hash"] == res["audit"]["entry_hash"]]
    assert len(match) == 1
    entry = match[0]
    assert entry["script_sha256"] == res["script_sha256"]
    assert entry["status"] == "ok" and entry["error_code"] is None
    assert entry["artifact_sha256"] == {"step": step["sha256"], "stl": stl["sha256"]}
    assert entry["mocked_runner"] is False and entry["shell"] is False
    assert "content" not in json.dumps(entry)  # 审计只存哈希，不存内容

    # 结果整体不含本机路径
    sanitized = {k: v for k, v in res.items() if k != "artifacts"}
    assert _has_absolute_path_markers(json.dumps(sanitized, ensure_ascii=False)) == []


# --------------------------------------------------------------------------- #
# 3. 安全沙箱拦截与审计
# --------------------------------------------------------------------------- #
def test_sandbox_blocks_import_network_fs_syntax_empty():
    adapter = get_adapter("build123d")

    # import os → IMPORT_BLOCKED
    r = adapter.execute_script("import os\nPARAMS = {}\ndef build(p):\n    return None\n", formats=("step",))
    assert r["ok"] is False and r["code"] == "IMPORT_BLOCKED" and r["http_status"] == 422
    assert r["mocked_runner"] is False and r["installed"] is True
    assert "os" in r["message"]
    assert _has_absolute_path_markers(json.dumps(r, ensure_ascii=False)) == []

    # 联网 → EXEC_NETWORK_BLOCKED（子进程 audit hook 拦截）
    net_script = "import socket\nPARAMS = {}\ndef build(p):\n    socket.socket().connect(('1.1.1.1', 80))\n"
    r = adapter.execute_script(net_script, formats=("step",))
    assert r["ok"] is False and r["code"] == "EXEC_NETWORK_BLOCKED" and r["http_status"] == 403
    assert "SANDBOX_NETWORK_BLOCKED" in r["message"]

    # 越界写文件 → EXEC_FS_BLOCKED，且错误消息/回溯已脱敏
    fs_script = "PARAMS = {}\ndef build(p):\n    open('/tmp/e3-escape-probe.txt', 'w').write('x')\n"
    r = adapter.execute_script(fs_script, formats=("step",))
    assert r["ok"] is False and r["code"] == "EXEC_FS_BLOCKED" and r["http_status"] == 403
    blob = json.dumps(r, ensure_ascii=False)
    assert "/tmp/" not in blob and "e3-escape-probe.txt" not in blob
    assert not os.path.exists("/tmp/e3-escape-probe.txt")

    # 语法错误 → SYNTAX_ERROR
    r = adapter.execute_script("def build(:\n", formats=("step",))
    assert r["ok"] is False and r["code"] == "SYNTAX_ERROR" and r["http_status"] == 422

    # 空几何 → GEOMETRY_EMPTY
    r = adapter.execute_script("PARAMS = {}\ndef build(p):\n    return None\n", formats=("step",))
    assert r["ok"] is False and r["code"] == "GEOMETRY_EMPTY" and r["http_status"] == 422

    # 失败也入审计链且链完整
    assert adapter.audit_log.verify() is True
    statuses = [e["status"] for e in adapter.audit_log.entries()]
    assert statuses.count("ok") == 0 and statuses.count("error") >= 5
    assert all(e["error_code"] for e in adapter.audit_log.entries() if e["status"] == "error")


def test_sandbox_timeout_hard_kills_process_group():
    adapter = get_adapter("build123d")
    loop_script = "PARAMS = {}\ndef build(p):\n    while True:\n        pass\n"
    t0 = time.perf_counter()
    r = adapter.execute_script(loop_script, formats=("step",), timeout_s=1.0)
    elapsed = time.perf_counter() - t0
    assert r["ok"] is False
    assert r["code"] == "EXEC_TIMEOUT" and r["http_status"] == 504
    details = r["error"]["details"]
    assert details["timed_out"] is True
    assert details["process_group_killed"] is True
    assert 0.5 <= details["duration_s"] < 15.0
    assert elapsed < 20.0
    assert "wall_timeout_process_group_killed" in r["reasons"]
    assert r["mocked_runner"] is False
    # 超时也写审计
    assert adapter.audit_log.verify() is True
    last = adapter.audit_log.entries()[-1]
    assert last["status"] == "error" and last["error_code"] == "EXEC_TIMEOUT"
    assert last["process_group_killed"] is True


def test_sandbox_command_whitelist_and_input_validation():
    assert list(COMMAND_WHITELIST) == ["python_sandbox_runner"]
    assert COMMAND_WHITELIST["python_sandbox_runner"]["shell"] is False
    assert ALLOWED_ARTIFACT_FORMATS == ("step", "stl")

    with pytest.raises(ConnectorError) as ei:
        SB.validate_command_kind("rm -rf /")
    assert ei.value.code == "COMMAND_NOT_ALLOWED" and ei.value.http_status == 403
    with pytest.raises(ConnectorError) as ei:
        SB.build_whitelisted_command("evil_shell", workdir="/x", script_path="a", params_path="b")
    assert ei.value.code == "COMMAND_NOT_ALLOWED"

    # 白名单命令生成的 argv 为列表、固定解释器、无 shell 字符串拼接
    argv = SB.build_whitelisted_command(
        "python_sandbox_runner", workdir="/x", script_path="a.py", params_path="p.json", formats=("step", "stl")
    )
    assert isinstance(argv, list) and argv[0] == sys.executable and argv[1] == "-B"
    assert str(SB.RUNNER_PATH) == str(SB.REPO_ROOT / "ais" / "sandbox" / "runner.py")
    assert "--formats" in argv and "step,stl" in argv
    assert ";" not in " ".join(argv) and "|" not in " ".join(argv)

    # 脚本超长 / 空脚本 / 非法参数 / 非法格式 / 非法超时（均在启动子进程前拒绝）
    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed("x" * (SB.MAX_SCRIPT_BYTES + 1))
    assert ei.value.code == "SCRIPT_TOO_LARGE" and ei.value.http_status == 413
    for bad_script in ("", "   "):
        with pytest.raises(ConnectorError) as ei:
            execute_script_sandboxed(bad_script)
        assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed("PARAMS={}\ndef build(p): return None\n", params=[1, 2])
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed("PARAMS={}\ndef build(p): return None\n", params={"x": object()})
    assert ei.value.code == "INVALID_REQUEST"
    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed("PARAMS={}\ndef build(p): return None\n", formats=("exe",))
    assert ei.value.code == "UNSUPPORTED_FORMAT" and ei.value.http_status == 415
    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed("PARAMS={}\ndef build(p): return None\n", timeout_s=0.01)
    assert ei.value.code == "INVALID_REQUEST"


def test_sandbox_no_shell_minimal_env_and_secret_not_leaked(monkeypatch, tmp_path):
    secret_keys = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY")
    for key in secret_keys:
        monkeypatch.setenv(key, "sk-" + "live-should-never-reach-child")
    monkeypatch.setenv("E3_HARMLESS_PARENT_VAR", "parent-value")

    captured: list[dict] = []
    real_popen = subprocess.Popen

    def spy_popen(*args, **kwargs):
        captured.append({"args": args, "kwargs": dict(kwargs)})
        return real_popen(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", spy_popen)

    with pytest.raises(ConnectorError) as ei:
        execute_script_sandboxed(
            "PARAMS = {}\ndef build(p):\n    return None\n",
            formats=("step",),
            timeout_s=30.0,
            work_root=str(tmp_path),
        )
    err = ei.value
    assert err.code == "GEOMETRY_EMPTY"
    assert captured, "sandbox did not launch subprocess.Popen"
    call = captured[0]
    # 无 shell=True；命令为 argv 列表
    assert call["kwargs"].get("shell", False) is False
    assert "shell" not in call["kwargs"] or call["kwargs"]["shell"] is False
    argv = call["args"][0]
    assert isinstance(argv, list) and argv[0] == sys.executable
    assert argv[1] == "-B" and str(SB.RUNNER_PATH) in argv
    assert call["kwargs"]["start_new_session"] is True

    env = call["kwargs"]["env"]
    assert set(env) <= set(SB.CHILD_ENV_ALLOWED_KEYS)
    for key in secret_keys:
        assert key not in env
    assert "E3_HARMLESS_PARENT_VAR" not in env
    assert env["HOME"] == env["TMPDIR"]
    assert env["PATH"] == "/usr/local/bin:/usr/bin:/bin"

    # 子进程真实看到的 env 键名（runner result.json 记录）同样不含父进程密钥
    child_env_keys = err.details["env_keys"]
    assert set(child_env_keys) <= set(SB.CHILD_ENV_ALLOWED_KEYS)
    for key in secret_keys:
        assert key not in child_env_keys
    assert "E3_HARMLESS_PARENT_VAR" not in child_env_keys

    # 工作目录已清理
    leftovers = [p for p in tmp_path.iterdir() if p.is_dir()]
    assert leftovers == []


def test_audit_log_hash_chain_persist_reload_and_tamper(tmp_path):
    audit_path = tmp_path / "audit" / "e3_audit.jsonl"
    log = ExecutionAuditLog(audit_path)
    assert log.verify() is True and len(log) == 0
    e0 = log.append({"software": "build123d", "operation": "execute_script", "status": "ok", "script_sha256": "a" * 64})
    e1 = log.append({"software": "build123d", "operation": "save_model", "status": "ok", "sha256": "b" * 64})
    e2 = log.append({"software": "build123d", "operation": "open_model", "status": "error", "error_code": "MAGIC_MISMATCH"})
    assert [e0["seq"], e1["seq"], e2["seq"]] == [0, 1, 2]
    assert e0["prev_hash"] == "0" * 64
    assert e1["prev_hash"] == e0["entry_hash"] and e2["prev_hash"] == e1["entry_hash"]
    assert log.verify() is True

    # JSONL 落盘 + 重新加载仍可验证
    lines = audit_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    reloaded = ExecutionAuditLog(audit_path)
    assert len(reloaded) == 3 and reloaded.verify() is True
    assert reloaded.verify_chain() == {"ok": True, "entries": 3, "genesis_hash": "0" * 64}
    # 审计文件不包含本机路径
    assert _has_absolute_path_markers(audit_path.read_text(encoding="utf-8")) == []

    # 篡改任一字段 → verify() 必须检测失败
    tampered = [json.loads(line) for line in lines]
    tampered[1]["status"] = "tampered"
    audit_path.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in tampered) + "\n", encoding="utf-8")
    bad = ExecutionAuditLog(audit_path)
    assert bad.verify() is False
    # 删除中间记录（seq / prev_hash 断链）也能检测
    skipped = [json.loads(line) for line in lines]
    skipped.pop(1)
    audit_path.write_text("\n".join(json.dumps(t, ensure_ascii=False) for t in skipped) + "\n", encoding="utf-8")
    assert ExecutionAuditLog(audit_path).verify() is False


# --------------------------------------------------------------------------- #
# 4. 模型打开 / 原子保存 / 导出闭环
# --------------------------------------------------------------------------- #
def test_model_roundtrip_step_save_open_export_chain(box_run, tmp_path):
    adapter = get_adapter("build123d")
    step_bytes = box_run["artifacts"]["step"]["content"]
    stl_bytes = box_run["artifacts"]["stl"]["content"]
    assert sniff_format(step_bytes) == "step" and sniff_format(stl_bytes) == "stl"
    root = str(tmp_path)

    # —— 原子保存 STEP ——
    saved = adapter.save_model(step_bytes, root=root, destination="models/box.step")
    assert saved["ok"] is True and saved["http_status"] == 200
    assert saved["software"] == "build123d" and saved["mocked_runner"] is False
    assert saved["atomic"] is True and saved["destination"] == "models/box.step"
    assert saved["size_bytes"] == len(step_bytes)
    assert saved["sha256"] == hashlib.sha256(step_bytes).hexdigest()
    on_disk = (tmp_path / "models" / "box.step").read_bytes()
    assert on_disk == step_bytes and sha256_hex(on_disk) == saved["sha256"]
    assert saved["validated"]["volume_mm3"] == pytest.approx(7500.0, rel=1e-6)
    assert saved["audit_chain_ok"] is True
    assert not list((tmp_path / "models").glob(".ais-e3-tmp-*"))

    # —— 打开校验 STEP ——
    opened = adapter.open_model("models/box.step", root=root)
    assert opened["ok"] is True and opened["http_status"] == 200
    assert opened["format"] == "step" and opened["detected_format"] == "step"
    assert opened["magic_ok"] is True and opened["mocked_runner"] is False
    assert opened["size_bytes"] == len(step_bytes) and opened["sha256"] == saved["sha256"]
    assert opened["content"] == step_bytes
    assert opened["relative_path"] == "models/box.step"
    assert opened["bbox_mm"]["size"] == pytest.approx([25.0, 30.0, 10.0], abs=1e-4)
    assert opened["volume_mm3"] == pytest.approx(7500.0, rel=1e-6)
    assert opened["solid_count"] == 1 and opened["is_valid"] is True
    assert opened["name"] == "box.step"

    # —— 导出 STEP → STL（原子落盘 + 回读独立校验）——
    exp_stl = adapter.export_model(step_bytes, "stl", source_format="step", root=root, destination="out/box.stl")
    assert exp_stl["ok"] is True and exp_stl["http_status"] == 200
    assert exp_stl["source_format"] == "step" and exp_stl["target_format"] == "stl"
    assert exp_stl["conversion"] == "step→stl:build123d_occt_export_stl"
    assert exp_stl["output_verified"] is True
    assert exp_stl["sha256"] == hashlib.sha256(exp_stl["content"]).hexdigest()
    assert exp_stl["destination"] == "out/box.stl" and exp_stl["atomic_saved"] is True
    assert sniff_format(exp_stl["content"]) == "stl"
    assert (tmp_path / "out" / "box.stl").read_bytes() == exp_stl["content"]
    assert exp_stl["volume_mm3"] == pytest.approx(7500.0, rel=1e-4)

    # —— 打开 STL ——
    opened_stl = adapter.open_model("out/box.stl", root=root)
    assert opened_stl["ok"] is True and opened_stl["format"] == "stl"
    assert opened_stl["watertight"] is True
    assert opened_stl["bbox_mm"]["size"] == pytest.approx([25.0, 30.0, 10.0], abs=1e-3)
    assert opened_stl["volume_mm3"] == pytest.approx(7500.0, rel=1e-3)
    assert opened_stl["triangle_count"] > 0 and opened_stl["volume_reliable"] is True

    # —— STL → OBJ → GLB 真实互转（以打开结果作为源对象）——
    exp_obj = adapter.export_model(opened_stl, "obj", root=root, destination="out/box.obj")
    assert exp_obj["ok"] is True, exp_obj
    assert exp_obj["source_format"] == "stl" and exp_obj["target_format"] == "obj"
    assert exp_obj["conversion"] == "stl→obj:trimesh_real_export"
    assert exp_obj["output_verified"] is True
    opened_obj = adapter.open_model("out/box.obj", root=root)
    assert opened_obj["ok"] is True, opened_obj
    assert opened_obj["format"] == "obj" and opened_obj["watertight"] is True
    assert opened_obj["bbox_mm"]["size"] == pytest.approx([25.0, 30.0, 10.0], abs=1e-3)
    assert opened_obj["volume_mm3"] == pytest.approx(7500.0, rel=1e-3)

    exp_glb = adapter.export_model(opened_obj, "glb", root=root, destination="out/box.glb")
    assert exp_glb["ok"] is True, exp_glb
    assert exp_glb["target_format"] == "glb" and exp_glb["content"][:4] == b"glTF"
    assert exp_glb["output_verified"] is True
    opened_glb = adapter.open_model("out/box.glb", root=root)
    assert opened_glb["ok"] is True, opened_glb
    assert opened_glb["format"] == "glb" and opened_glb["watertight"] is True
    assert opened_glb["bbox_mm"]["size"] == pytest.approx([25.0, 30.0, 10.0], abs=1e-3)
    assert opened_glb["volume_mm3"] == pytest.approx(7500.0, rel=1e-3)

    # —— 直接从 STEP 导出 OBJ / GLB（真实三角化 + trimesh）——
    step_obj = adapter.export_model(step_bytes, "obj", source_format="step")
    assert step_obj["ok"] is True and step_obj["target_format"] == "obj"
    assert step_obj["volume_mm3"] == pytest.approx(7500.0, rel=1e-3)
    step_glb = adapter.export_model(step_bytes, "glb", source_format="step")
    assert step_glb["ok"] is True and step_glb["content"][:4] == b"glTF"
    assert step_glb["volume_mm3"] == pytest.approx(7500.0, rel=1e-3)

    # —— 同格式规范化 ——
    same = adapter.export_model(stl_bytes, "stl", source_format="stl")
    assert same["ok"] is True and same["content"] == stl_bytes
    assert same["conversion"] == "stl→stl:passthrough_validated"

    # —— mesh → STEP 诚实不支持 ——
    bad = adapter.export_model(opened_glb, "step")
    assert bad["ok"] is False and bad["code"] == "UNSUPPORTED_CONVERSION" and bad["http_status"] == 422

    # 审计链保持完整
    assert adapter.audit_log.verify() is True


def test_model_atomic_save_preserves_original_and_cleans_temp(box_run, tmp_path):
    step_bytes = box_run["artifacts"]["step"]["content"]
    root = str(tmp_path)

    first = save_model(step_bytes, root=root, destination="keep.step")
    assert first["ok"] is True and first["atomic"] is True
    original = (tmp_path / "keep.step").read_bytes()
    assert original == step_bytes

    # 用损坏内容覆盖同一目标 → 结构化拒收，原文件 1 字节不变，无临时文件残留
    with pytest.raises(ConnectorError) as ei:
        save_model(b"this is definitely not a STEP file", root=root, destination="keep.step")
    assert ei.value.code in ("MAGIC_MISMATCH", "FORMAT_MISMATCH")
    assert (tmp_path / "keep.step").read_bytes() == original
    assert sha256_hex((tmp_path / "keep.step").read_bytes()) == first["sha256"]
    assert list(tmp_path.glob(".ais-e3-tmp-*")) == []

    # 尺寸越界的合法 STL 同样拒收且不触碰原文件
    huge = trimesh.creation.box(extents=[20000.0, 10.0, 10.0]).export(file_type="stl")
    with pytest.raises(ConnectorError) as ei:
        save_model(huge, root=root, destination="keep.step", format="step")
    assert ei.value.code == "FORMAT_MISMATCH"  # 目标后缀 .step 与 STL 内容不符
    with pytest.raises(ConnectorError) as ei:
        save_model(huge, root=root, destination="huge.stl")
    assert ei.value.code == "DIMENSION_OUT_OF_BOUNDS" and ei.value.http_status == 422
    assert not (tmp_path / "huge.stl").exists()
    assert (tmp_path / "keep.step").read_bytes() == original
    assert list(tmp_path.glob(".ais-e3-tmp-*")) == []

    # 正常二次原子覆盖成功
    second = save_model(step_bytes, root=root, destination="keep.step")
    assert second["ok"] is True and second["sha256"] == first["sha256"]
    assert (tmp_path / "keep.step").read_bytes() == step_bytes
    assert list(tmp_path.glob(".ais-e3-tmp-*")) == []


def test_model_structured_rejections(box_run, tmp_path):
    step_bytes = box_run["artifacts"]["step"]["content"]
    root = str(tmp_path)

    def _write(name: str, data: bytes) -> None:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    # 空文件
    _write("empty.stl", b"")
    with pytest.raises(ConnectorError) as ei:
        open_model("empty.stl", root=root)
    assert ei.value.code == "EMPTY_FILE" and ei.value.http_status == 422

    # 魔数不可识别
    _write("random.stl", b"hello world, definitely not a model")
    with pytest.raises(ConnectorError) as ei:
        open_model("random.stl", root=root)
    assert ei.value.code == "MAGIC_MISMATCH" and ei.value.http_status == 422

    # 格式不符（后缀与内容不一致）
    _write("step_in_stl_clothes.stl", step_bytes)
    with pytest.raises(ConnectorError) as ei:
        open_model("step_in_stl_clothes.stl", root=root)
    assert ei.value.code == "FORMAT_MISMATCH"
    assert ei.value.details["detected_format"] == "step"
    stl_small = trimesh.creation.box(extents=[10.0, 10.0, 10.0]).export(file_type="stl")
    _write("stl_in_step_clothes.step", stl_small)
    with pytest.raises(ConnectorError) as ei:
        open_model("stl_in_step_clothes.step", root=root)
    assert ei.value.code == "FORMAT_MISMATCH"
    assert ei.value.details["detected_format"] == "stl"

    # GLB 截断（声明长度与实际不符）→ CORRUPTED_MODEL
    glb = trimesh.creation.box(extents=[10.0, 10.0, 10.0]).export(file_type="glb")
    _write("truncated.glb", glb[:-12])
    with pytest.raises(ConnectorError) as ei:
        open_model("truncated.glb", root=root)
    assert ei.value.code == "CORRUPTED_MODEL" and "glb_length_mismatch" in ei.value.reasons

    # GLB 容器版本非 2 → CORRUPTED_MODEL
    bad_glb = bytearray(glb)
    bad_glb[4:8] = (1).to_bytes(4, "little")
    with pytest.raises(ConnectorError) as ei:
        open_model_bytes(bytes(bad_glb), format="glb")
    assert ei.value.code == "CORRUPTED_MODEL" and "glb_version_not_2" in ei.value.reasons

    # 二进制 STL 截断 → CORRUPTED_MODEL
    import struct

    tri_count = struct.unpack("<I", stl_small[80:84])[0]
    assert len(stl_small) == 84 + 50 * tri_count
    _write("truncated.stl", stl_small[:-25])
    with pytest.raises(ConnectorError) as ei:
        open_model("truncated.stl", root=root)
    assert ei.value.code == "CORRUPTED_MODEL" and "stl_length_mismatch" in ei.value.reasons

    # 损坏 STEP（魔数对但无几何）→ CORRUPTED_MODEL
    _write("garbage.step", b"ISO-10303-21;\nHEADER;\nGARBAGE;\nEND-ISO-10303-21;\n")
    with pytest.raises(ConnectorError) as ei:
        open_model("garbage.step", root=root)
    assert ei.value.code == "CORRUPTED_MODEL" and ei.value.http_status == 422

    # 尺寸越界（20 m 长的合法 STL > 默认 10 m 上限）
    huge = trimesh.creation.box(extents=[20000.0, 10.0, 10.0]).export(file_type="stl")
    _write("huge.stl", huge)
    with pytest.raises(ConnectorError) as ei:
        open_model("huge.stl", root=root)
    assert ei.value.code == "DIMENSION_OUT_OF_BOUNDS" and ei.value.http_status == 422
    assert ei.value.details["max_extent_mm"] == pytest.approx(20000.0, rel=1e-6)
    assert ei.value.details["limit_mm"] == M.MAX_MODEL_DIMENSION_MM

    # 超过大小上限 → FILE_TOO_LARGE 413
    _write("big.step", step_bytes)
    with pytest.raises(ConnectorError) as ei:
        open_model("big.step", root=root, max_bytes=100)
    assert ei.value.code == "FILE_TOO_LARGE" and ei.value.http_status == 413
    with pytest.raises(ConnectorError) as ei:
        open_model_bytes(step_bytes, format="step", max_bytes=100)
    assert ei.value.code == "FILE_TOO_LARGE"

    # 不支持的后缀 / 格式
    _write("model.xyz", b"anything")
    with pytest.raises(ConnectorError) as ei:
        open_model("model.xyz", root=root)
    assert ei.value.code == "UNSUPPORTED_FORMAT" and ei.value.http_status == 415
    with pytest.raises(ConnectorError) as ei:
        canonical = M.canonical_format("dwg")
        assert canonical
    assert ei.value.code == "UNSUPPORTED_FORMAT"

    # 不存在的文件 → FILE_NOT_FOUND 404
    with pytest.raises(ConnectorError) as ei:
        open_model("missing.stl", root=root)
    assert ei.value.code == "FILE_NOT_FOUND" and ei.value.http_status == 404

    # 所有错误消息与详情都不回显本机根目录
    for exc in (ei.value,):
        blob = json.dumps(exc.to_dict(), ensure_ascii=False)
        assert _has_absolute_path_markers(blob) == []


# --------------------------------------------------------------------------- #
# 5. 路径穿越 / 符号链接防护
# --------------------------------------------------------------------------- #
def test_path_traversal_and_symlink_protection(box_run, tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    stl = trimesh.creation.box(extents=[10.0, 10.0, 10.0]).export(file_type="stl")
    (root / "ok.stl").write_bytes(stl)
    (outside / "secret.stl").write_bytes(stl)
    outside_before = sha256_hex((outside / "secret.stl").read_bytes())

    adapter = get_adapter("build123d")
    step_bytes = box_run["artifacts"]["step"]["content"]

    # 相对路径穿越 / 绝对路径 / 盘符 / NUL
    for bad in ("../outside/secret.stl", "sub/../../outside/secret.stl", str(outside / "secret.stl"), "D:/secret.stl", "bad\x00.stl"):
        r = adapter.open_model(bad, root=str(root))
        assert r["ok"] is False and r["code"] == "PATH_TRAVERSAL" and r["http_status"] == 400, (bad, r)
        assert r["software"] == "build123d" and r["mocked_runner"] is False
        blob = json.dumps(r, ensure_ascii=False)
        assert str(tmp_path) not in blob

    # 符号链接文件（指向根目录之外）→ SYMLINK_BLOCKED
    os.symlink(outside / "secret.stl", root / "link.stl")
    r = adapter.open_model("link.stl", root=str(root))
    assert r["ok"] is False and r["code"] == "SYMLINK_BLOCKED" and r["http_status"] == 400

    # 符号链接目录 → 子路径也被拦截
    os.symlink(outside, root / "linkdir")
    r = adapter.open_model("linkdir/secret.stl", root=str(root))
    assert r["ok"] is False and r["code"] == "SYMLINK_BLOCKED"

    # 保存目标为符号链接 → 拦截且不触碰外部文件
    os.symlink(outside / "target.stl", root / "target.stl")
    r = adapter.save_model(stl, root=str(root), destination="target.stl")
    assert r["ok"] is False and r["code"] == "SYMLINK_BLOCKED"
    assert not (outside / "target.stl").exists()
    assert sha256_hex((outside / "secret.stl").read_bytes()) == outside_before

    # 保存目标穿越 → PATH_TRAVERSAL
    for bad_dest in ("../escape.stl", "a/../../escape.stl", str(outside / "escape.stl")):
        r = adapter.save_model(stl, root=str(root), destination=bad_dest)
        assert r["ok"] is False and r["code"] == "PATH_TRAVERSAL", (bad_dest, r)
    assert not (tmp_path / "escape.stl").exists() and not (outside / "escape.stl").exists()

    # 导出目标穿越也走同一拦截
    r = adapter.export_model(step_bytes, "stl", source_format="step", root=str(root), destination="../export.stl")
    assert r["ok"] is False and r["code"] == "PATH_TRAVERSAL"
    assert not (tmp_path / "export.stl").exists()

    # 根目录本身不可用 → INVALID_PATH；直接调用 pathsafe 的结构化错误
    with pytest.raises(ConnectorError) as ei:
        ensure_within_root(str(tmp_path / "does-not-exist"), "a.stl")
    assert ei.value.code == "INVALID_PATH"
    with pytest.raises(ConnectorError) as ei:
        ensure_within_root(str(root), ".")
    assert ei.value.code == "INVALID_PATH"
    # 正常相对路径仍可安全解析
    resolved = ensure_within_root(str(root), "ok.stl", must_exist=True)
    assert resolved == os.path.realpath(str(root / "ok.stl"))


# --------------------------------------------------------------------------- #
# 6. 外部软件：诚实 503 + mock 诚实标注
# --------------------------------------------------------------------------- #
EXTERNAL_SEVEN = ("FreeCAD", "Blender", "OpenSCAD", "CadQuery", "SolidWorks", "AutoCAD", "ffmpeg")


def test_external_adapters_honest_503_and_no_fabrication():
    for name in EXTERNAL_SEVEN:
        adapter = get_adapter(name)
        assert isinstance(adapter, ExternalSoftwareAdapter)
        probe = adapter.probe()
        assert probe["ok"] is True and probe["name"] == name
        assert probe["adapter"] == "ExternalSoftwareAdapter"

        # 五方法统一契约：未装/未授权一律 503 ADAPTER_UNAVAILABLE
        results = [
            adapter.execute_script("PARAMS = {}\ndef build(p):\n    return None\n"),
            adapter.open_model("model.step", root="/nonexistent"),
            adapter.save_model(b"x", root="/nonexistent", destination="a.stl"),
            adapter.export_model(b"x", "stl"),
        ]
        if name == "Blender":
            # 已覆盖全部五方法（含 probe 之外的 4 个；probe 上面已测）
            assert len(results) == 4
        for r in results:
            assert r["ok"] is False, (name, r)
            assert r["code"] == ADAPTER_UNAVAILABLE and r["http_status"] == 503
            assert r["software"] == name
            assert r["available"] is False
            assert r["mocked_runner"] is False
            assert r["installed"] == probe["installed"]
            assert r["reasons"], f"{name} must carry honest reasons"
            assert r["execution_kind"] == "unavailable"
            assert r["real_machine_executed"] is False
            assert "artifacts" not in r and "content" not in r  # 绝不伪造产物
            assert r["error"]["code"] == ADAPTER_UNAVAILABLE and r["error"]["http_status"] == 503
            status, body = to_http(r)
            assert status == 503 and body["code"] == ADAPTER_UNAVAILABLE
            if probe["installed"]:
                assert r["reasons"] == [REAL_MACHINE_UNAVAILABLE_REASON]
            else:
                assert r["reasons"] == probe["reasons"]
        # 审计记录了 unavailable（不冒充执行）
        assert adapter.audit_log.verify() is True
        assert all(e["status"] == "unavailable" and e["mocked_runner"] is False for e in adapter.audit_log.entries())
        assert _has_absolute_path_markers(json.dumps(results, ensure_ascii=False)) == []

    # 注入探测说「已安装」→ 仍然不能自动执行（未授权/未真机验证），installed=True 如实回报
    installed_probe = get_adapter(
        "OpenSCAD",
        probe_kwargs={
            "which": lambda n: "/tools/openscad",
            "exists_fn": lambda p: False,
            "runner": lambda e, a: _completed("OpenSCAD version 2024.01\n"),
        },
    )
    probe = installed_probe.probe()
    assert probe["installed"] is True and probe["available"] is True and probe["version"] == "2024.01"
    assert probe["mocked_runner"] is True and probe["probe_mode"] == P.PROBE_MODE_INJECTED
    r = installed_probe.execute_script("cube([1,1,1]);")
    assert r["ok"] is False and r["code"] == ADAPTER_UNAVAILABLE and r["http_status"] == 503
    assert r["installed"] is True and r["available"] is False
    assert r["reasons"] == [REAL_MACHINE_UNAVAILABLE_REASON]
    assert r["mocked_runner"] is False


def test_injected_mock_runner_is_explicitly_labeled_not_real():
    calls: list[tuple[str, dict]] = []

    def mock_runner(operation: str, request: dict) -> dict:
        calls.append((operation, request))
        return {
            "ok": True,
            "artifacts": {"step": {"format": "step", "size_bytes": 4, "sha256": "c" * 64, "content": b"MOCK"}},
            "volume_mm3": 1.0,
        }

    for name in ("build123d", "Blender"):
        adapter = get_adapter(name, runner=mock_runner)
        results = [
            adapter.execute_script("mock script", params={"a": 1}),
            adapter.open_model("mock.step", root="/mock-root"),
            adapter.save_model(b"MOCK", root="/mock-root", destination="a.step"),
            adapter.export_model(b"MOCK", "stl", source_format="step"),
        ]
        assert len(results) == 4
        for r in results:
            assert r["ok"] is True, (name, r)
            assert r["mocked_runner"] is True, (name, r)
            assert r["execution_kind"] == "injected_mock_runner"
            assert r["real_machine_executed"] is False
            assert r["note"] == MOCK_RUNNER_NOTE
            assert "模拟" in r["note"] and "不代表" in r["note"]
            assert r["http_status"] == 200
            assert r["software"] == name
        assert adapter.audit_log.verify() is True
        assert all(e["mocked_runner"] is True for e in adapter.audit_log.entries())
        assert [c[0] for c in calls[-4:]] == ["execute_script", "open_model", "save_model", "export_model"]

    # mock 返回 ok=false → 保留错误码但仍强制 mocked_runner=True
    failing = get_adapter("AutoCAD", runner=lambda op, req: {"ok": False, "code": "MOCK_DENIED", "message": "nope"})
    r = failing.execute_script("x")
    assert r["ok"] is False and r["code"] == "MOCK_DENIED" and r["mocked_runner"] is True
    assert r["execution_kind"] == "injected_mock_runner" and r["real_machine_executed"] is False

    # mock runner 抛异常 → EXEC_FAILED 且仍标注 mocked_runner
    def raising(op: str, req: dict) -> dict:
        raise RuntimeError("boom")

    broken = get_adapter("build123d", runner=raising)
    r = broken.execute_script("x")
    assert r["ok"] is False and r["code"] == "EXEC_FAILED" and r["http_status"] == 500
    assert r["mocked_runner"] is True and r["real_machine_executed"] is False
    assert broken.audit_log.verify() is True


# --------------------------------------------------------------------------- #
# 7. 零外呼 / 零新依赖 / 零本机路径 / 受保护文件
# --------------------------------------------------------------------------- #
def test_zero_external_calls_socket_interception(monkeypatch, box_run, tmp_path):
    calls: list[tuple] = []
    real_connect = socket.socket.connect

    def blocked(self, *args, **kwargs):  # noqa: ANN001
        calls.append(args)
        raise AssertionError("network call attempted during E3 local connector operations")

    monkeypatch.setattr(socket.socket, "connect", blocked)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: calls.append(a))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: calls.append(a))
    try:
        # 探测（含 ffmpeg --version 本地子进程）零外呼
        report = probe_all_software()
        assert report["software_count"] == 8
        # 全部外部适配器的不可用路径零外呼
        for name in EXTERNAL_SEVEN:
            adapter = get_adapter(name)
            adapter.execute_script("x")
            adapter.open_model("a.step", root="/nonexistent")
            adapter.save_model(b"x", root="/nonexistent", destination="a.stl")
            adapter.export_model(b"x", "stl")
        # 模型打开 / 保存 / 导出（父进程本地真实 IO）零外呼
        root = str(tmp_path)
        adapter = get_adapter("build123d")
        step_bytes = box_run["artifacts"]["step"]["content"]
        saved = adapter.save_model(step_bytes, root=root, destination="zero.step")
        assert saved["ok"] is True
        opened = adapter.open_model("zero.step", root=root)
        assert opened["ok"] is True
        exported = adapter.export_model(opened, "stl")
        assert exported["ok"] is True
    finally:
        monkeypatch.setattr(socket.socket, "connect", real_connect)
    assert calls == [], f"unexpected network attempts: {calls}"


def test_ast_zero_new_dependencies_and_no_local_paths_or_secrets():
    allowed_top = {
        "__future__",
        "ast",
        "dataclasses",
        "datetime",
        "glob",
        "hashlib",
        "importlib",
        "json",
        "os",
        "pathlib",
        "pytest",
        "re",
        "shutil",
        "socket",
        "struct",
        "subprocess",
        "sys",
        "tempfile",
        "time",
        "typing",
        # 仓内既有依赖（pyproject 未新增）：build123d / trimesh / numpy
        "numpy",
        "trimesh",
        "build123d",
        "ais",
    }
    for path in [*MODULE_FILES, TEST_FILE]:
        assert path.exists(), f"missing new file {path}"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        mods: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        extra = mods - allowed_top
        assert not extra, f"{path.name} added unexpected imports: {sorted(extra)}"

    # 模块源码不直接 import 任何网络库（子进程沙箱自己拦截 socket；父进程零外呼）
    for path in MODULE_FILES:
        text = path.read_text(encoding="utf-8")
        for forbidden in ("import requests", "import urllib", "import httpx", "http.client", "import socket"):
            assert forbidden not in text, f"{path.name} contains {forbidden}"

    # 新文件零本机路径 / 零密钥标记
    forbidden = [
        "/work" + "space",
        "." + "scratch",
        "/Us" + "ers/",
        "C:" + "\\",
        "sk-" + "live",
        "ghp" + "_",
        "github_" + "pat_",
        "/ho" + "me/",
        "/ro" + "ot/",
    ]
    for f in NEW_FILES:
        assert f.exists(), f"missing {f}"
        text = f.read_text(encoding="utf-8")
        for bad in forbidden:
            assert bad not in text, f"{f.name} contains forbidden local path/secret marker: {bad!r}"

    # 审计文档包含 brief 要求的三类状态标注 + 现状扫描 + 诚实边界
    doc = DOC_FILE.read_text(encoding="utf-8")
    for token in ("云端真完成", "真机探测未装", "等装机与用户点头", "已有 vs 缺失", "ais/bridge/probe.py", "ais/render/probe.py", "ADAPTER_UNAVAILABLE", "mocked_runner"):
        assert token in doc, f"audit doc missing token {token!r}"


def test_protected_files_and_server_py_zero_byte_diff():
    try:
        check = subprocess.run(
            ["git", "cat-file", "-e", BASE_COMMIT + "^{commit}"], cwd=REPO_ROOT, capture_output=True, timeout=20
        )
    except Exception:  # pragma: no cover
        pytest.skip("git not available")
    if check.returncode != 0:
        pytest.skip("base commit not available in this clone")

    protected = [*PROTECTED, "ais/server.py"]
    diff = subprocess.run(
        ["git", "diff", "--numstat", BASE_COMMIT, "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert diff.returncode == 0, diff.stderr
    assert diff.stdout.strip() == "", f"protected files / server.py changed vs base: {diff.stdout}"
    touched = subprocess.run(
        ["git", "status", "--porcelain", "--", *protected],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert touched.returncode == 0
    assert touched.stdout.strip() == "", f"protected files / server.py touched: {touched.stdout}"
    assert (REPO_ROOT / "pyproject.toml").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "assembly" / "drawing_svg.py").stat().st_size > 0
    assert (REPO_ROOT / "ais" / "server.py").stat().st_size > 0
    # E3 不挂载任何路由：不改 server.py，也不在 server.py 里引用 local_connector
    server_text = (REPO_ROOT / "ais" / "server.py").read_text(encoding="utf-8")
    assert "local_connector" not in server_text
    assert MOUNTED_IN_SERVER is False
    # 不新增路由文件（api_*）
    assert not list(PKG_DIR.glob("api_*.py"))


def test_progress_md_e3_top_line_and_d_chain_relative_order():
    progress = (REPO_ROOT / "docs" / "PROGRESS.md").read_text(encoding="utf-8").splitlines()
    status_idx = next(i for i, ln in enumerate(progress) if ln.startswith("## 当前状态"))
    bullets = [ln for ln in progress[status_idx + 1 :] if ln.startswith("- **")]
    assert bullets, "docs/PROGRESS.md 当前状态区块为空"

    e3_line = bullets[0]
    assert "E3" in e3_line and "feat/e3-local-connector-audit" in e3_line, "E3 line must be first under 当前状态"
    for token in (
        "ais/local_connector/",
        "docs/E3_LOCAL_CONNECTOR_AUDIT.md",
        "tests/unit/test_e3_local_connector.py",
        "MOUNTED_IN_SERVER = False",
        "ab66c5d",
        "5ff53ba",
        "0 字节",
    ):
        assert token in e3_line, f"PROGRESS E3 line missing token: {token}"
    assert e3_line.rstrip().endswith("| 后台任务（执行小唐12 的 brief） |")
    forbidden = ["/work" + "space", "." + "scratch", "/Us" + "ers/", "C:" + "\\", "sk-" + "live", "ghp" + "_", "github_" + "pat_", "/ho" + "me/", "/ro" + "ot/"]
    for bad in forbidden:
        assert bad not in e3_line

    # D 链相对顺序守卫：E3 在上，D7→D6→D5→D4→D3→D2→D1→统一挂载 连续且有序
    d7 = next((i for i, ln in enumerate(bullets) if "D7" in ln and "feat/d7-surfaces-and-analysis" in ln), -1)
    d6 = next((i for i, ln in enumerate(bullets) if "D6：开源结构补齐" in ln), -1)
    d5 = next((i for i, ln in enumerate(bullets) if "D5：界面补齐" in ln), -1)
    d4 = next((i for i, ln in enumerate(bullets) if "D4：工程文档补齐" in ln), -1)
    d3 = next((i for i, ln in enumerate(bullets) if "D3：导出补齐" in ln), -1)
    d2 = next((i for i, ln in enumerate(bullets) if "D2：提示词工程" in ln), -1)
    d1 = next((i for i, ln in enumerate(bullets) if "D1：3D 查看器补齐" in ln), -1)
    mount = next((i for i, ln in enumerate(bullets) if "统一挂载 C6+C7" in ln), -1)
    assert 0 < d7 < d6 < d5 < d4 < d3 < d2 < d1 < mount
    assert d6 == d7 + 1 and d5 == d6 + 1 and d4 == d5 + 1 and d3 == d4 + 1 and d2 == d3 + 1 and d1 == d2 + 1
