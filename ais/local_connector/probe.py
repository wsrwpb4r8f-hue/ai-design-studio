"""E3 本地连接器：8 款软件统一只读探测（build123d / FreeCAD / Blender / OpenSCAD /
CadQuery / SolidWorks / AutoCAD / ffmpeg）。

设计原则（与 Phase 4 ``ais.bridge.probe``、B4 ``ais.render.probe``、C5
``ais.engines.*`` 同口径，纯只读、零安装、零启动桌面 CAD、零外呼）：

  * 每个软件返回同一结构：``installed / available / version / path_redacted /
    status / reasons / checks``；
  * ``path_redacted`` 只保留 ``<redacted>/<basename>``，**绝不输出本机绝对路径**；
  * 所有外部观测（``which`` / ``exists`` / 版本子进程 / finder / registry / process）
    均可注入，便于单测覆盖「已装 / 未装 / 版本过旧 / 版本无法解析 / 探测失败 /
    Windows COM 已注册」全部分支；只要有任何注入，结果标注 ``mocked_runner=True``；
  * 真实探测（无注入）标注 ``mocked_runner=False``，``probe_mode="live_read_only"``；
  * 只运行 ``--version``（或 ``-version``）这类只读版本命令，不安装、不启动 GUI、
    不调用任何网络接口。
"""

from __future__ import annotations

import glob
import importlib.metadata
import importlib.util
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from ais.bridge.probe import probe_capability as bridge_probe_capability
from ais.render.probe import (
    MINIMUM_SUPPORTED_TUPLE as BLENDER_MINIMUM_TUPLE,
    common_blender_candidates,
    parse_blender_version,
)

SOFTWARE_NAMES: tuple[str, ...] = (
    "build123d",
    "FreeCAD",
    "Blender",
    "OpenSCAD",
    "CadQuery",
    "SolidWorks",
    "AutoCAD",
    "ffmpeg",
)

PROBE_MODE_LIVE = "live_read_only"
PROBE_MODE_INJECTED = "injected_probe"

STATUS_INSTALLED = "installed"
STATUS_NOT_INSTALLED = "not_installed"
STATUS_VERSION_UNPARSEABLE = "installed_version_unparseable"
STATUS_VERSION_TOO_OLD = "installed_version_too_old"
STATUS_PROBE_FAILED = "probe_failed"
STATUS_INSTALLED_UNUSABLE = "installed_unusable"

VERSION_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class SoftwareSpec:
    """单款软件的静态目录信息（名称 / 类别 / 调用边界 / 许可）。"""

    name: str
    display_name: str
    category: str  # "python_library" | "external_cli" | "desktop_cad"
    invocation: str  # "in_process_library" | "isolated_subprocess_cli" | "windows_com"
    license: str
    executable_names: tuple[str, ...] = ()
    version_args: tuple[str, ...] = ("--version",)
    not_found_reason: str = ""
    description: str = ""


SOFTWARE_SPECS: dict[str, SoftwareSpec] = {
    "build123d": SoftwareSpec(
        name="build123d",
        display_name="build123d",
        category="python_library",
        invocation="in_process_library",
        license="Apache-2.0",
        not_found_reason="build123d_not_installed",
        description="主建模引擎（进程内 Python 库，经沙箱子进程执行脚本并导出 STEP/STL）",
    ),
    "FreeCAD": SoftwareSpec(
        name="FreeCAD",
        display_name="FreeCAD",
        category="external_cli",
        invocation="isolated_subprocess_cli",
        license="LGPL-2.1",
        executable_names=("freecadcmd", "FreeCADCmd", "freecad", "FreeCAD"),
        version_args=("--version",),
        not_found_reason="freecad_not_found",
        description="开源桌面 CAD（无界面脚本入口 freecadcmd / FreeCADCmd）",
    ),
    "Blender": SoftwareSpec(
        name="Blender",
        display_name="Blender",
        category="external_cli",
        invocation="isolated_subprocess_cli",
        license="GPL-3.0",
        executable_names=("blender",),
        version_args=("--version",),
        not_found_reason="blender_not_found",
        description="渲染/动画套件；渲染引擎要求 >= 4.2（EEVEE Next 引擎 ID）",
    ),
    "OpenSCAD": SoftwareSpec(
        name="OpenSCAD",
        display_name="OpenSCAD",
        category="external_cli",
        invocation="isolated_subprocess_cli",
        license="GPL-2.0",
        executable_names=("openscad",),
        version_args=("--version",),
        not_found_reason="openscad_not_found",
        description="脚本化实体建模 CLI（仅隔离外部进程调用，不 import 进主进程）",
    ),
    "CadQuery": SoftwareSpec(
        name="CadQuery",
        display_name="CadQuery",
        category="python_library",
        invocation="in_process_library",
        license="Apache-2.0",
        not_found_reason="cadquery_not_installed",
        description="可选进程内 Python 建模库",
    ),
    "SolidWorks": SoftwareSpec(
        name="SolidWorks",
        display_name="SolidWorks",
        category="desktop_cad",
        invocation="windows_com",
        license="proprietary",
        executable_names=("SLDWORKS.exe",),
        not_found_reason="solidworks_not_installed",
        description="Windows 桌面 CAD（仅只读探测注册表 ProgID / 进程，绝不启动 CAD）",
    ),
    "AutoCAD": SoftwareSpec(
        name="AutoCAD",
        display_name="AutoCAD",
        category="desktop_cad",
        invocation="windows_com",
        license="proprietary",
        executable_names=("acad.exe", "acadlt.exe"),
        not_found_reason="autocad_not_installed",
        description="Windows 桌面 CAD（仅只读探测注册表 ProgID / 进程，绝不启动 CAD）",
    ),
    "ffmpeg": SoftwareSpec(
        name="ffmpeg",
        display_name="ffmpeg",
        category="external_cli",
        invocation="isolated_subprocess_cli",
        license="LGPL/GPL（按构建选项）",
        executable_names=("ffmpeg",),
        version_args=("-version",),
        not_found_reason="ffmpeg_not_found",
        description="音视频编解码 CLI（只做版本探测；本模块不驱动转码）",
    ),
}

_ALIAS_TO_NAME: dict[str, str] = {name.lower(): name for name in SOFTWARE_NAMES}
for _alias, _name in {
    "freecadcmd": "FreeCAD",
    "cadquery": "CadQuery",
    "solidworks": "SolidWorks",
    "autocad": "AutoCAD",
}.items():
    _ALIAS_TO_NAME.setdefault(_alias, _name)


def canonical_name(name: str) -> str:
    """把大小写/别名归一到 8 款软件的标准名；未知名称抛 ``ValueError``。"""
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"unknown software name {name!r}; allowed: {list(SOFTWARE_NAMES)}")
    key = name.strip().lower()
    if key in _ALIAS_TO_NAME:
        return _ALIAS_TO_NAME[key]
    raise ValueError(f"unknown software name {name!r}; allowed: {list(SOFTWARE_NAMES)}")


def redact_path(path: str | None) -> str | None:
    """路径脱敏：只保留 ``<redacted>/<basename>``，绝不泄露本机绝对目录。"""
    if not isinstance(path, str) or not path.strip():
        return None
    cleaned = path.strip().rstrip("/\\")
    base = cleaned.replace("\\", "/").rsplit("/", 1)[-1]
    if not base:
        return "<redacted>"
    return f"<redacted>/{base}"


@dataclass(frozen=True)
class SoftwareProbeResult:
    """统一探测记录（8 款软件同构）。"""

    name: str
    display_name: str
    category: str
    invocation: str
    license: str
    installed: bool
    available: bool
    version: str | None
    path_redacted: str | None
    status: str
    reasons: list[str] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)
    mocked_runner: bool = False
    probe_mode: str = PROBE_MODE_LIVE
    honesty_note: str = (
        "只读探测：不安装任何软件、不启动桌面 CAD、不调用网络；"
        "installed/available/version 均为本次运行环境的真实观测结果。"
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "category": self.category,
            "invocation": self.invocation,
            "license": self.license,
            "installed": bool(self.installed),
            "available": bool(self.available),
            "version": self.version,
            "path_redacted": self.path_redacted,
            "status": self.status,
            "reasons": list(self.reasons),
            "checks": dict(self.checks),
            "mocked_runner": bool(self.mocked_runner),
            "probe_mode": self.probe_mode,
            "honesty_note": self.honesty_note,
        }


def _default_version_runner(exe: str, args: Sequence[str] = ("--version",)) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [exe, *list(args)],
        capture_output=True,
        text=True,
        timeout=VERSION_TIMEOUT_SECONDS,
        check=False,
        shell=False,
    )


def _run_output_text(result: Any) -> tuple[str, int | None]:
    """把注入 runner 的返回值统一成 (stdout+stderr 文本, returncode)。"""
    if isinstance(result, subprocess.CompletedProcess):
        return f"{result.stdout or ''}\n{result.stderr or ''}", result.returncode
    if isinstance(result, str):
        return result, 0
    if result is None:
        return "", None
    out = str(getattr(result, "stdout", "") or "")
    err = str(getattr(result, "stderr", "") or "")
    rc = getattr(result, "returncode", 0)
    return f"{out}\n{err}", (rc if isinstance(rc, int) else 0)


def _parse_first(text: str, patterns: Sequence[re.Pattern[str]]) -> str | None:
    for pattern in patterns:
        match = pattern.search(text)
        if match:
            return match.group(1).strip()
    return None


_FFMPEG_RE = re.compile(r"ffmpeg\s+version\s+(\S+)", re.IGNORECASE)
_OPENSCAD_RE = re.compile(r"OpenSCAD\s+version\s+([0-9][0-9A-Za-z.\-+]*)", re.IGNORECASE)
_FREECAD_RE = re.compile(r"FreeCAD\s+([0-9]+(?:\.[0-9]+)+[0-9A-Za-z.\-+]*)", re.IGNORECASE)

_VERSION_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    "ffmpeg": (_FFMPEG_RE,),
    "OpenSCAD": (_OPENSCAD_RE,),
    "FreeCAD": (_FREECAD_RE,),
}


# --------------------------------------------------------------------------- #
# Python 库探测（build123d / CadQuery）：importlib.util.find_spec + 元数据版本
# --------------------------------------------------------------------------- #
def _probe_python_library(
    name: str,
    *,
    module_name: str,
    finder: Callable[[str], Any] | None,
    version_getter: Callable[[str], str | None] | None,
    injected: bool,
) -> SoftwareProbeResult:
    spec_meta = SOFTWARE_SPECS[name]
    find = finder if finder is not None else importlib.util.find_spec
    try:
        found = find(module_name)
    except Exception:
        found = None

    common = {
        "name": name,
        "display_name": spec_meta.display_name,
        "category": spec_meta.category,
        "invocation": spec_meta.invocation,
        "license": spec_meta.license,
        "mocked_runner": bool(injected),
        "probe_mode": PROBE_MODE_INJECTED if injected else PROBE_MODE_LIVE,
    }
    if found is None:
        return SoftwareProbeResult(
            **common,
            installed=False,
            available=False,
            version=None,
            path_redacted=None,
            status=STATUS_NOT_INSTALLED,
            reasons=[spec_meta.not_found_reason],
            checks={
                "module_name": module_name,
                "finder": "importlib.util.find_spec",
                "spec_found": False,
            },
        )

    origin = getattr(found, "origin", None) or None
    path_redacted = redact_path(origin) if isinstance(origin, str) else None
    getter = version_getter if version_getter is not None else importlib.metadata.version
    try:
        raw_version = getter(module_name)
    except Exception:
        raw_version = None
    version = str(raw_version).strip() if raw_version else None
    checks = {
        "module_name": module_name,
        "finder": "importlib.util.find_spec",
        "spec_found": True,
        "version_source": "importlib.metadata",
    }
    if not version:
        return SoftwareProbeResult(
            **common,
            installed=True,
            available=False,
            version=None,
            path_redacted=path_redacted,
            status=STATUS_VERSION_UNPARSEABLE,
            reasons=["version_unavailable"],
            checks=checks,
        )
    return SoftwareProbeResult(
        **common,
        installed=True,
        available=True,
        version=version,
        path_redacted=path_redacted,
        status=STATUS_INSTALLED,
        reasons=[],
        checks=checks,
    )


# --------------------------------------------------------------------------- #
# 可执行 CLI 探测（FreeCAD / Blender / OpenSCAD / ffmpeg）
# --------------------------------------------------------------------------- #
def _candidate_paths(
    spec: SoftwareSpec,
    *,
    platform_system: str,
    env: dict[str, str] | None,
    extra_candidates: Sequence[str],
) -> list[str]:
    environ = env if env is not None else os.environ
    out: list[str] = list(extra_candidates)
    if spec.name == "Blender":
        out.extend(common_blender_candidates(platform_system, environ))
        return out
    plat = platform_system
    if spec.name == "OpenSCAD":
        if plat.startswith("win"):
            pf = environ.get("ProgramFiles") or ""
            if pf:
                out.append(os.path.join(pf, "OpenSCAD", "openscad.exe"))
                out.extend(sorted(glob.glob(os.path.join(pf, "OpenSCAD*", "openscad.exe"))))
        elif plat == "darwin":
            out.append("/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD")
        else:
            out.extend(["/usr/bin/openscad", "/usr/local/bin/openscad", "/snap/bin/openscad"])
    elif spec.name == "FreeCAD":
        if plat.startswith("win"):
            pf = environ.get("ProgramFiles") or ""
            if pf:
                base = os.path.join(pf, "FreeCAD")
                out.append(os.path.join(base, "bin", "FreeCADCmd.exe"))
                out.extend(sorted(glob.glob(os.path.join(pf, "FreeCAD*", "bin", "FreeCADCmd.exe"))))
        elif plat == "darwin":
            out.extend(
                [
                    "/Applications/FreeCAD.app/Contents/MacOS/FreeCADCmd",
                    "/Applications/FreeCAD.app/Contents/MacOS/FreeCAD",
                ]
            )
        else:
            out.extend(
                [
                    "/usr/bin/freecadcmd",
                    "/usr/bin/FreeCADCmd",
                    "/usr/bin/freecad",
                    "/usr/lib/freecad/bin/FreeCADCmd",
                    "/usr/lib/freecad/bin/freecadcmd",
                    "/snap/bin/freecad.cmd",
                ]
            )
    elif spec.name == "ffmpeg":
        if plat.startswith("win"):
            pf = environ.get("ProgramFiles") or ""
            if pf:
                out.append(os.path.join(pf, "ffmpeg", "bin", "ffmpeg.exe"))
        elif plat == "darwin":
            out.extend(["/opt/homebrew/bin/ffmpeg", "/usr/local/bin/ffmpeg"])
        else:
            out.extend(["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg"])
    # 去重保序
    return list(dict.fromkeys([p for p in out if isinstance(p, str) and p.strip()]))


def _probe_executable(
    name: str,
    *,
    which: Callable[[str], str | None] | None,
    exists_fn: Callable[[str], bool] | None,
    runner: Callable[[str, Sequence[str]], Any] | None,
    platform_system: str | None,
    env: dict[str, str] | None,
    extra_candidates: Sequence[str],
    injected: bool,
) -> SoftwareProbeResult:
    spec = SOFTWARE_SPECS[name]
    plat = platform_system if platform_system is not None else sys.platform
    which_fn = which if which is not None else shutil.which
    exists = exists_fn if exists_fn is not None else os.path.isfile

    exe: str | None = None
    which_checked: list[str] = []
    for candidate_name in spec.executable_names:
        which_checked.append(candidate_name)
        try:
            found = which_fn(candidate_name)
        except Exception:
            found = None
        if isinstance(found, str) and found.strip():
            exe = found.strip()
            break

    candidates = _candidate_paths(spec, platform_system=plat, env=env, extra_candidates=extra_candidates)
    checks: dict[str, Any] = {
        "which_checked": which_checked,
        "common_candidate_count": len(candidates),
        "executable_found": False,
        "version_command_args": list(spec.version_args),
    }
    common = {
        "name": name,
        "display_name": spec.display_name,
        "category": spec.category,
        "invocation": spec.invocation,
        "license": spec.license,
        "mocked_runner": bool(injected),
        "probe_mode": PROBE_MODE_INJECTED if injected else PROBE_MODE_LIVE,
    }

    if exe is None:
        for cand in candidates:
            try:
                if exists(cand):
                    exe = cand
                    break
            except Exception:
                continue
    if exe is None:
        return SoftwareProbeResult(
            **common,
            installed=False,
            available=False,
            version=None,
            path_redacted=None,
            status=STATUS_NOT_INSTALLED,
            reasons=[spec.not_found_reason],
            checks=checks,
        )

    checks["executable_found"] = True
    path_redacted = redact_path(exe)
    version_runner = runner if runner is not None else _default_version_runner
    try:
        raw = version_runner(exe, spec.version_args)
    except Exception:
        return SoftwareProbeResult(
            **common,
            installed=True,
            available=False,
            version=None,
            path_redacted=path_redacted,
            status=STATUS_PROBE_FAILED,
            reasons=["version_probe_failed"],
            checks={**checks, "version_probe_ok": False},
        )
    text, rc = _run_output_text(raw)
    if rc is None or (isinstance(rc, int) and rc != 0):
        return SoftwareProbeResult(
            **common,
            installed=True,
            available=False,
            version=None,
            path_redacted=path_redacted,
            status=STATUS_PROBE_FAILED,
            reasons=["version_probe_failed"],
            checks={**checks, "version_probe_ok": False, "returncode": rc},
        )

    if name == "Blender":
        parsed = parse_blender_version(text)
        if parsed is None:
            return SoftwareProbeResult(
                **common,
                installed=True,
                available=False,
                version=None,
                path_redacted=path_redacted,
                status=STATUS_VERSION_UNPARSEABLE,
                reasons=["blender_version_unparseable"],
                checks={**checks, "version_probe_ok": True},
            )
        version, vt = parsed
        if vt < BLENDER_MINIMUM_TUPLE:
            return SoftwareProbeResult(
                **common,
                installed=True,
                available=False,
                version=version,
                path_redacted=path_redacted,
                status=STATUS_VERSION_TOO_OLD,
                reasons=["blender_version_too_old"],
                checks={
                    **checks,
                    "version_probe_ok": True,
                    "minimum_supported_version": ".".join(str(x) for x in BLENDER_MINIMUM_TUPLE),
                },
            )
        return SoftwareProbeResult(
            **common,
            installed=True,
            available=True,
            version=version,
            path_redacted=path_redacted,
            status=STATUS_INSTALLED,
            reasons=[],
            checks={**checks, "version_probe_ok": True},
        )

    version = _parse_first(text, _VERSION_PATTERNS[name])
    if not version:
        return SoftwareProbeResult(
            **common,
            installed=True,
            available=False,
            version=None,
            path_redacted=path_redacted,
            status=STATUS_VERSION_UNPARSEABLE,
            reasons=[f"{name.lower()}_version_unparseable"],
            checks={**checks, "version_probe_ok": True},
        )
    return SoftwareProbeResult(
        **common,
        installed=True,
        available=True,
        version=version,
        path_redacted=path_redacted,
        status=STATUS_INSTALLED,
        reasons=[],
        checks={**checks, "version_probe_ok": True},
    )


# --------------------------------------------------------------------------- #
# Windows 桌面 CAD 探测（SolidWorks / AutoCAD）：复用 Phase 4 只读 COM 探测
# --------------------------------------------------------------------------- #
def _probe_desktop_cad(
    name: str,
    *,
    platform_name: str | None,
    module_probe: Callable[[str], bool] | None,
    registry_probe: Callable[[str], bool | None] | None,
    process_probe: Callable[[tuple[str, ...]], bool | None] | None,
    injected: bool,
) -> SoftwareProbeResult:
    spec = SOFTWARE_SPECS[name]
    cap = bridge_probe_capability(
        name.lower(),
        platform_name=platform_name,
        module_probe=module_probe,
        registry_probe=registry_probe,
        process_probe=process_probe,
    )
    if cap.available:
        status = STATUS_INSTALLED
        available = True
    elif cap.installed:
        status = STATUS_INSTALLED_UNUSABLE
        available = False
    else:
        status = STATUS_NOT_INSTALLED
        available = False
    checks = dict(cap.checks)
    checks.update(
        {
            "prog_id": cap.prog_id,
            "requires_real_machine_verification": bool(cap.requires_real_machine_verification),
            "expected_executable_names": list(spec.executable_names),
        }
    )
    return SoftwareProbeResult(
        name=name,
        display_name=spec.display_name,
        category=spec.category,
        invocation=spec.invocation,
        license=spec.license,
        installed=bool(cap.installed),
        available=available,
        version=cap.version,
        path_redacted=None,
        status=status,
        reasons=list(cap.reasons),
        checks=checks,
        mocked_runner=bool(injected),
        probe_mode=PROBE_MODE_INJECTED if injected else PROBE_MODE_LIVE,
        honesty_note=cap.honesty_note,
    )


# --------------------------------------------------------------------------- #
# 统一入口
# --------------------------------------------------------------------------- #
def probe_software(
    name: str,
    *,
    finder: Callable[[str], Any] | None = None,
    version_getter: Callable[[str], str | None] | None = None,
    which: Callable[[str], str | None] | None = None,
    exists_fn: Callable[[str], bool] | None = None,
    runner: Callable[[str, Sequence[str]], Any] | None = None,
    platform_system: str | None = None,
    env: dict[str, str] | None = None,
    extra_candidates: Sequence[str] = (),
    platform_name: str | None = None,
    module_probe: Callable[[str], bool] | None = None,
    registry_probe: Callable[[str], bool | None] | None = None,
    process_probe: Callable[[tuple[str, ...]], bool | None] | None = None,
) -> SoftwareProbeResult:
    """探测单款软件（统一记录结构；所有外部观测可注入并诚实标注 ``mocked_runner``）。"""
    canonical = canonical_name(name)
    injected = any(
        x is not None
        for x in (
            finder,
            version_getter,
            which,
            exists_fn,
            runner,
            platform_system,
            env,
            platform_name,
            module_probe,
            registry_probe,
            process_probe,
        )
    ) or bool(extra_candidates)

    if canonical == "build123d":
        return _probe_python_library(
            canonical,
            module_name="build123d",
            finder=finder,
            version_getter=version_getter,
            injected=injected,
        )
    if canonical == "CadQuery":
        return _probe_python_library(
            canonical,
            module_name="cadquery",
            finder=finder,
            version_getter=version_getter,
            injected=injected,
        )
    if canonical in ("SolidWorks", "AutoCAD"):
        return _probe_desktop_cad(
            canonical,
            platform_name=platform_name,
            module_probe=module_probe,
            registry_probe=registry_probe,
            process_probe=process_probe,
            injected=injected,
        )
    return _probe_executable(
        canonical,
        which=which,
        exists_fn=exists_fn,
        runner=runner,
        platform_system=platform_system,
        env=env,
        extra_candidates=extra_candidates,
        injected=injected,
    )


def probe_all_software(
    *,
    probes: dict[str, Callable[[], SoftwareProbeResult]] | None = None,
) -> dict[str, Any]:
    """一次只读探测全部 8 款软件，返回可 JSON 序列化的汇总文档。"""
    table = dict(probes or {})
    records: dict[str, dict[str, Any]] = {}
    for name in SOFTWARE_NAMES:
        fn = table.get(name)
        rec = fn() if fn is not None else probe_software(name)
        records[name] = rec.to_dict()
    installed = [n for n in SOFTWARE_NAMES if records[n]["installed"]]
    available = [n for n in SOFTWARE_NAMES if records[n]["available"]]
    not_installed = [n for n in SOFTWARE_NAMES if not records[n]["installed"]]
    any_mock = any(records[n]["mocked_runner"] for n in SOFTWARE_NAMES)
    return {
        "module": "e3_local_connector",
        "software_count": len(SOFTWARE_NAMES),
        "software": records,
        "summary": {
            "installed": installed,
            "available": available,
            "not_installed": not_installed,
            "installed_count": len(installed),
            "available_count": len(available),
            "not_installed_count": len(not_installed),
        },
        "probe_mode": PROBE_MODE_INJECTED if any_mock else PROBE_MODE_LIVE,
        "mocked_runner": bool(any_mock),
        "read_only": True,
        "installs_performed": False,
        "desktop_cad_launched": False,
        "network_calls_performed": False,
    }


__all__ = [
    "PROBE_MODE_INJECTED",
    "PROBE_MODE_LIVE",
    "SOFTWARE_NAMES",
    "SOFTWARE_SPECS",
    "STATUS_INSTALLED",
    "STATUS_INSTALLED_UNUSABLE",
    "STATUS_NOT_INSTALLED",
    "STATUS_PROBE_FAILED",
    "STATUS_VERSION_TOO_OLD",
    "STATUS_VERSION_UNPARSEABLE",
    "SoftwareProbeResult",
    "SoftwareSpec",
    "canonical_name",
    "probe_all_software",
    "probe_software",
    "redact_path",
]
