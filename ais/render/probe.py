"""选项 B 第四棒：Blender 运行时诚实探测（纯只读、零崩溃、绝不安装/启动 Blender）。

探测顺序（只读）：
  1. ``shutil.which("blender")``（PATH 查找）；
  2. 常见系统安装路径（Linux / macOS / Windows 默认安装目录，经环境变量拼出，不写死用户路径）。
若找到可执行文件，只运行 ``<executable> --version``（带超时）解析版本号；
版本过旧（< :data:`MINIMUM_SUPPORTED_VERSION`，因为 ``BLENDER_EEVEE_NEXT`` 引擎 ID 需要 Blender ≥ 4.2）
同样诚实返回 ``available=False`` 并给出 ``reasons=["blender_version_too_old"]``。

未找到 → ``BlenderRuntimeStatus(available=False, executable=None, version=None,
reasons=["blender_not_found"])``。绝不假装已安装 Blender，也绝不伪造任何渲染结果。

所有外部依赖（which / 文件存在性 / glob / 版本命令）都可通过关键字参数注入，便于单测覆盖
「已安装（版本足够）/ 版本过旧 / 未安装 / 损坏输出 / 超时」全部状态。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

MINIMUM_SUPPORTED_VERSION = "4.2"
MINIMUM_SUPPORTED_TUPLE: tuple[int, int, int] = (4, 2, 0)
VERSION_TIMEOUT_SECONDS = 10.0

REASON_NOT_FOUND = "blender_not_found"
REASON_VERSION_TOO_OLD = "blender_version_too_old"
REASON_VERSION_UNPARSEABLE = "blender_version_unparseable"
REASON_PROBE_FAILED = "blender_version_probe_failed"

HONESTY_NOTE = (
    "本探测只读检查本机是否安装了 Blender 可执行文件并读取其版本；"
    "不安装、不启动渲染、不生成任何图像/视频。available=false 表示本机当前没有可用的 Blender 运行时，"
    "本系统不会假装已经渲染出 PNG/EXR/MP4。"
)

_VERSION_RE = re.compile(r"Blender\s+(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass(frozen=True)
class BlenderRuntimeStatus:
    """Blender 运行时诚实探测结果。"""

    available: bool
    executable: str | None
    version: str | None
    reasons: list[str] = field(default_factory=list)
    minimum_supported_version: str = MINIMUM_SUPPORTED_VERSION
    version_tuple: tuple[int, int, int] | None = None
    honesty_note: str = HONESTY_NOTE

    def to_dict(self) -> dict[str, Any]:
        return {
            "available": bool(self.available),
            "executable": self.executable,
            "version": self.version,
            "version_tuple": list(self.version_tuple) if self.version_tuple is not None else None,
            "reasons": list(self.reasons),
            "minimum_supported_version": self.minimum_supported_version,
            "honesty_note": self.honesty_note,
        }


# --------------------------------------------------------------------------- #
# 常见系统安装路径（只读候选；不写死任何本机用户目录）
# --------------------------------------------------------------------------- #
def common_blender_candidates(platform_system: str | None = None, env: dict[str, str] | None = None) -> list[str]:
    """返回当前平台常见的 Blender 可执行文件候选路径列表（可能不存在，仅作探测候选）。"""
    plat = platform_system if platform_system is not None else sys.platform
    environ = env if env is not None else os.environ
    out: list[str] = []
    if plat.startswith("win"):
        program_files = environ.get("ProgramFiles") or environ.get("ProgramFiles(x86)") or ""
        if program_files:
            base = os.path.join(program_files, "Blender Foundation")
            try:
                import glob as _glob

                for path in sorted(_glob.glob(os.path.join(base, "Blender *", "blender.exe"))):
                    out.append(path)
            except Exception:  # pragma: no cover - 防御
                pass
        elif program_files == "":
            pass
    elif plat == "darwin":
        out.append("/Applications/Blender.app/Contents/MacOS/Blender")
    else:
        out.extend(["/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender"])
    return out


def _run_version_default(executable: str, timeout: float = VERSION_TIMEOUT_SECONDS) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [executable, "--version"],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def parse_blender_version(output: str | None) -> tuple[str, tuple[int, int, int]] | None:
    """从 ``blender --version`` 文本解析版本，如 ``"Blender 4.2.1\nBuild ..."`` → ("4.2.1", (4,2,1))。"""
    if not isinstance(output, str):
        return None
    for line in output.splitlines():
        m = _VERSION_RE.search(line)
        if m:
            major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
            version = f"{major}.{minor}.{patch}" if m.group(3) is not None else f"{major}.{minor}"
            return version, (major, minor, patch)
    return None


WhichFn = Callable[[str], str | None]
ExistsFn = Callable[[str], bool]
VersionRunner = Callable[[str], Any]


def probe_blender(
    *,
    which: WhichFn | None = None,
    exists_fn: ExistsFn | None = None,
    version_runner: VersionRunner | None = None,
    platform_system: str | None = None,
    env: dict[str, str] | None = None,
    extra_candidates: Sequence[str] = (),
) -> BlenderRuntimeStatus:
    """诚实探测 Blender 运行时；全部依赖可注入（单测覆盖所有状态，不触碰真实 Blender）。"""
    which_fn: WhichFn = which if which is not None else shutil.which
    exists: ExistsFn = exists_fn if exists_fn is not None else os.path.isfile
    runner: VersionRunner = version_runner if version_runner is not None else _run_version_default

    # 1) PATH 查找
    exec_path: str | None = None
    try:
        found = which_fn("blender")
        if isinstance(found, str) and found.strip():
            exec_path = found.strip()
    except Exception:  # pragma: no cover - 防御
        exec_path = None

    # 2) 常见系统路径（只读存在性检查）
    if exec_path is None:
        candidates: list[str] = list(extra_candidates) + common_blender_candidates(platform_system, env)
        for cand in candidates:
            try:
                if exists(cand):
                    exec_path = cand
                    break
            except Exception:  # pragma: no cover - 防御
                continue

    if exec_path is None:
        return BlenderRuntimeStatus(
            available=False,
            executable=None,
            version=None,
            reasons=[REASON_NOT_FOUND],
            version_tuple=None,
        )

    # 3) 只跑 --version 解析版本
    try:
        result = runner(exec_path)
    except Exception:
        return BlenderRuntimeStatus(
            available=False,
            executable=exec_path,
            version=None,
            reasons=[REASON_PROBE_FAILED],
            version_tuple=None,
        )

    stdout: str = ""
    stderr: str = ""
    returncode: int | None = 0
    if isinstance(result, subprocess.CompletedProcess):
        stdout = result.stdout or ""
        stderr = result.stderr or ""
        returncode = result.returncode
    elif isinstance(result, str):
        stdout = result
    elif result is None:
        return BlenderRuntimeStatus(
            available=False,
            executable=exec_path,
            version=None,
            reasons=[REASON_PROBE_FAILED],
            version_tuple=None,
        )
    else:  # 其它对象：尽量取 stdout 属性，仍无则视为不可解析
        stdout = str(getattr(result, "stdout", "") or "")
        stderr = str(getattr(result, "stderr", "") or "")
        rc = getattr(result, "returncode", 0)
        returncode = rc if isinstance(rc, int) else 0

    if returncode not in (0, None):
        return BlenderRuntimeStatus(
            available=False,
            executable=exec_path,
            version=None,
            reasons=[REASON_PROBE_FAILED],
            version_tuple=None,
        )

    parsed = parse_blender_version(stdout) or parse_blender_version(stderr)
    if parsed is None:
        return BlenderRuntimeStatus(
            available=False,
            executable=exec_path,
            version=None,
            reasons=[REASON_VERSION_UNPARSEABLE],
            version_tuple=None,
        )
    version, vt = parsed
    if vt < MINIMUM_SUPPORTED_TUPLE:
        return BlenderRuntimeStatus(
            available=False,
            executable=exec_path,
            version=version,
            reasons=[REASON_VERSION_TOO_OLD],
            version_tuple=vt,
        )
    return BlenderRuntimeStatus(
        available=True,
        executable=exec_path,
        version=version,
        reasons=[],
        version_tuple=vt,
    )


__all__ = [
    "HONESTY_NOTE",
    "MINIMUM_SUPPORTED_VERSION",
    "MINIMUM_SUPPORTED_TUPLE",
    "REASON_NOT_FOUND",
    "REASON_PROBE_FAILED",
    "REASON_VERSION_TOO_OLD",
    "REASON_VERSION_UNPARSEABLE",
    "VERSION_TIMEOUT_SECONDS",
    "BlenderRuntimeStatus",
    "common_blender_candidates",
    "parse_blender_version",
    "probe_blender",
]
