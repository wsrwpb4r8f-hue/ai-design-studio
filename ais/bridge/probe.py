"""本机 CAD 环境探测（Phase 4 第一棒）：绝对诚实、零崩溃、绝不启动 CAD。

只做**只读**探测：
  * 系统平台（是否 Windows）；
  * 是否可导入 ``pywin32``（``win32com.client``）与 ``comtypes``；
  * Windows 注册表 COM ProgID（``SldWorks.Application`` / ``AutoCAD.Application``）；
  * Windows 进程列表里是否有 ``SLDWORKS.exe`` / ``acad.exe``。

非 Windows、缺依赖、任何探测异常都**纯安全跳过**，诚实返回
``available=False`` 与完整 ``reasons[]``（``platform_not_windows`` /
``pywin32_missing`` / ``solidworks_not_installed`` / ``autocad_not_installed``），
绝不假装已安装或已驱动 SolidWorks / AutoCAD。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from typing import Any, Callable

from ais.bridge.protocol import (
    BridgeCapability,
    CAD_TARGETS,
    PROG_IDS,
    REASON_AUTOCAD_NOT_INSTALLED,
    REASON_PLATFORM_NOT_WINDOWS,
    REASON_PYWIN32_MISSING,
    REASON_SOLIDWORKS_NOT_INSTALLED,
)

TARGET_EXECUTABLES: dict[str, tuple[str, ...]] = {
    "solidworks": ("SLDWORKS.exe",),
    "autocad": ("acad.exe", "acadlt.exe"),
}

TARGET_NOT_INSTALLED_REASON: dict[str, str] = {
    "solidworks": REASON_SOLIDWORKS_NOT_INSTALLED,
    "autocad": REASON_AUTOCAD_NOT_INSTALLED,
}

ModuleProbe = Callable[[str], bool]
RegistryProbe = Callable[[str], bool | None]
ProcessProbe = Callable[[tuple[str, ...]], bool | None]


def module_available(name: str) -> bool:
    """安全判断模块是否可导入；任何异常一律返回 False（零崩溃）。"""
    if not isinstance(name, str) or not name:
        return False
    if name in sys.modules:
        return True
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def registry_has_progid(prog_id: str) -> bool | None:
    """Windows 注册表查询 ``HKCR\\{prog_id}``；非 Windows 返回 None（跳过，不猜测）。"""
    if not sys.platform.startswith("win"):
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, prog_id) as key:
            try:
                winreg.QueryValue(key, "CLSID")
            except OSError:
                # ProgID 键本身存在（可能只有 CurVer 等子键）→ 视为注册存在。
                pass
            return True
    except Exception:
        return False


def windows_process_running(exe_names: tuple[str, ...]) -> bool | None:
    """用 ``tasklist`` 只读查询进程；非 Windows 或失败返回 None（未知，不猜测）。"""
    if not sys.platform.startswith("win"):
        return None
    try:
        proc = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        text = (proc.stdout or "").lower()
        if not text.strip():
            return None
        return any(name.lower() in text for name in exe_names)
    except Exception:
        return None


def _capability_honesty_note(target: str, available: bool, reasons: list[str], prog_id: str) -> str:
    if available:
        return (
            f"本机探测到 Windows + pywin32 + {prog_id}（注册表 ProgID 或进程已确认）；"
            "探测本身不会启动任何 CAD，真实 COM 驱动仍需在装有对应软件的 Windows 真机上逐项验证。"
        )
    reason_text = ", ".join(reasons) if reasons else "unknown"
    return (
        f"本机未检测到可用的 {target} COM 环境（原因：{reason_text}）；"
        f"不会假装已安装/已驱动 {prog_id}，所有执行请求一律 fail-closed。"
    )


def probe_capability(
    target: str,
    *,
    platform_name: str | None = None,
    module_probe: ModuleProbe | None = None,
    registry_probe: RegistryProbe | None = None,
    process_probe: ProcessProbe | None = None,
) -> BridgeCapability:
    """探测指定 CAD 目标的本机可用性（纯只读，零崩溃）。

    所有外部观测均可注入（``platform_name`` / ``module_probe`` /
    ``registry_probe`` / ``process_probe``），便于在 Linux 单测里安全模拟
    Windows 有/无 pywin32 的两条路径，而不会触碰真实注册表或启动 CAD。
    """
    if target not in CAD_TARGETS:
        raise ValueError(f"target must be one of {list(CAD_TARGETS)}, got {target!r}")
    plat = platform_name if platform_name is not None else sys.platform
    is_windows = isinstance(plat, str) and plat.startswith("win")
    module_probe = module_probe or module_available
    registry_probe = registry_probe or registry_has_progid
    process_probe = process_probe or windows_process_running

    try:
        pywin32_ok = bool(module_probe("win32com.client"))
    except Exception:
        pywin32_ok = False
    try:
        comtypes_ok = bool(module_probe("comtypes"))
    except Exception:
        comtypes_ok = False

    prog_id = PROG_IDS[target]
    reasons: list[str] = []
    if not is_windows:
        reasons.append(REASON_PLATFORM_NOT_WINDOWS)
    if not pywin32_ok:
        reasons.append(REASON_PYWIN32_MISSING)

    registry_found: bool | None = None
    process_running: bool | None = None
    if is_windows:
        try:
            res = registry_probe(prog_id)
            registry_found = None if res is None else bool(res)
        except Exception:
            registry_found = False
        try:
            proc_res = process_probe(TARGET_EXECUTABLES[target])
            process_running = None if proc_res is None else bool(proc_res)
        except Exception:
            process_running = None

    installed = bool(registry_found) or bool(process_running)
    if is_windows and not installed:
        reasons.append(TARGET_NOT_INSTALLED_REASON[target])

    available = bool(is_windows and pywin32_ok and installed and not reasons)

    checks: dict[str, Any] = {
        "platform_is_windows": bool(is_windows),
        "pywin32_importable": bool(pywin32_ok),
        "comtypes_installed": bool(comtypes_ok),
        "registry_progid_found": registry_found,
        "process_running": process_running,
        "installation_confirmed": bool(installed),
        "probe_mode": "read_only_no_cad_launch",
    }

    return BridgeCapability(
        target=target,
        available=available,
        platform=str(plat),
        is_windows=bool(is_windows),
        prog_id=prog_id,
        pywin32_available=bool(pywin32_ok),
        comtypes_available=bool(comtypes_ok),
        registry_progid_found=registry_found,
        process_running=process_running,
        installed=bool(installed),
        version=None,  # 不猜版本；留待真机验证时回填
        reasons=reasons,
        checks=checks,
        requires_real_machine_verification=True,
        honesty_note=_capability_honesty_note(target, available, reasons, prog_id),
    )


def probe_all(
    *,
    platform_name: str | None = None,
    module_probe: ModuleProbe | None = None,
    registry_probe: RegistryProbe | None = None,
    process_probe: ProcessProbe | None = None,
) -> dict[str, Any]:
    """一次探测 SolidWorks 与 AutoCAD，返回可直接 JSON 序列化的状态文档。"""
    plat = platform_name if platform_name is not None else sys.platform
    caps = {
        t: probe_capability(
            t,
            platform_name=plat,
            module_probe=module_probe,
            registry_probe=registry_probe,
            process_probe=process_probe,
        )
        for t in CAD_TARGETS
    }
    any_avail = any(c.available for c in caps.values())
    pywin32_ok = any(c.pywin32_available for c in caps.values())
    comtypes_ok = any(c.comtypes_available for c in caps.values())
    return {
        "platform": {
            "platform": str(plat),
            "is_windows": isinstance(plat, str) and plat.startswith("win"),
            "pywin32_available": bool(pywin32_ok),
            "comtypes_available": bool(comtypes_ok),
        },
        "targets": {t: caps[t].to_dict() for t in CAD_TARGETS},
        "any_target_available": bool(any_avail),
        "probe_mode": "read_only_no_cad_launch",
        "requires_real_machine_verification": True,
    }


__all__ = [
    "TARGET_EXECUTABLES",
    "module_available",
    "probe_all",
    "probe_capability",
    "registry_has_progid",
    "windows_process_running",
]
