"""C5: 多引擎统一能力契约 + 隔离外部 CLI 子进程执行器（纯 stdlib）。

三个引擎的许可边界（写死在契约里，状态接口原样回报）：

  * ``build123d``  —— 主引擎（Apache-2.0，进程内 Python 库，经 nanocct/OCCT LGPL-2.1 动态链接）。
  * ``cadquery``   —— 可选次引擎（Apache-2.0，进程内 Python 库）。**C5 不强制安装、不写入
    ``pyproject.toml``**：本机已装才真执行导 STEP 并回读对比，未装诚实 ``unavailable``。
  * ``openscad``   —— **GPL-2.0**：**只允许外部 CLI 二进制子进程隔离调用**
    （``openscad -o out.stl in.scad``），绝不 ``import`` 进 Python、绝不静态/动态链接进主进程、
    绝不写入 ``pyproject.toml``。

本模块同时提供两个适配器共用的受控子进程执行器 :func:`run_isolated_subprocess`：
独立临时工作目录、最小环境变量白名单、超时后强杀整个进程组（POSIX ``killpg(SIGKILL)``）、
stdout/stderr 只保留尾段。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Mapping

ENGINE_NAMES: tuple[str, ...] = ("build123d", "cadquery", "openscad")
EXECUTABLE_ENGINE_NAMES: tuple[str, ...] = ("cadquery", "openscad")

EXECUTION_ENV = "AIS_ENABLE_MULTI_ENGINE_EXECUTE"
DEFAULT_EXEC_TIMEOUT_S = 60.0
MIN_EXEC_TIMEOUT_S = 0.5
MAX_EXEC_TIMEOUT_S = 1800.0
TAIL_CHARS = 4000

BOUNDARY_IN_PROCESS = "in_process_library"
BOUNDARY_EXTERNAL_CLI = "isolated_external_cli"

LICENSE_BUILD123D = "Apache-2.0"
LICENSE_CADQUERY = "Apache-2.0"
LICENSE_OPENSCAD = "GPL-2.0"

LICENSE_BOUNDARY_BUILD123D = (
    "Apache-2.0 主引擎（进程内 Python 库 build123d + nanocct/OCCT LGPL-2.1 动态链接）；"
    "本系统默认建模引擎，经沙箱子进程执行脚本。"
)
LICENSE_BOUNDARY_CADQUERY = (
    "Apache-2.0（可选进程内 Python 库；其 OCCT 依赖为 LGPL-2.1 动态链接）。"
    "C5 不强制安装、不写入 pyproject.toml；仅在本机已安装时探测并真执行导 STEP，未装时诚实 unavailable。"
)
LICENSE_BOUNDARY_OPENSCAD = (
    "GPL-2.0：仅作为外部 CLI 二进制子进程隔离调用（openscad -o out.stl in.scad；独立进程 + 最小环境变量 + 超时强杀进程组）；"
    "绝不 import 进 Python、绝不静态/动态链接进主进程、绝不写入 pyproject.toml。"
)

HONESTY_NOTE_STATUS = (
    "引擎状态为本机只读探测结果：available=false 表示本机当前没有该引擎运行时，"
    "本系统不会假装已运行该引擎，也不会安装任何依赖。"
)
HONESTY_NOTE_SCRIPT = (
    "本接口只生成并静态校验参数化脚本文本（零子进程、未执行任何引擎），"
    "不产生 STEP/STL 文件。"
)
HONESTY_NOTE_EXECUTE = (
    "仅当执行开关打开且对应引擎真可用时才真正启动隔离进程执行；"
    "失败、超时或几何与解析期望不一致时一律诚实报错（executed=false），绝不假成功。"
)


# --------------------------------------------------------------------------- #
# 能力契约
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class EngineCapability:
    """单个引擎的能力契约（状态接口逐字段回报）。"""

    name: str
    role: str  # "primary" | "secondary" | "external_cli"
    available: bool
    version: str | None
    license: str
    license_boundary: str
    reasons: list[str] = field(default_factory=list)
    capabilities: dict[str, bool] = field(default_factory=dict)
    invocation: str = BOUNDARY_IN_PROCESS
    executable: str | None = None
    honesty_note: str = HONESTY_NOTE_STATUS

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "available": bool(self.available),
            "version": self.version,
            "license": self.license,
            "license_boundary": self.license_boundary,
            "reasons": list(self.reasons),
            "capabilities": dict(self.capabilities),
            "invocation": self.invocation,
            "executable": self.executable,
            "honesty_note": self.honesty_note,
        }


# --------------------------------------------------------------------------- #
# 执行结果契约
# --------------------------------------------------------------------------- #
@dataclass
class EngineExecutionResult:
    """一次引擎执行的诚实结果（只有 ok=True 时才 executed=True）。"""

    engine: str
    ok: bool = False
    status: str = "failed"  # "ok" | "unavailable" | "failed"
    executed: bool = False
    invoked: bool = False
    error_code: str | None = None
    message: str = ""
    reasons: list[str] = field(default_factory=list)
    shape: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    engine_version: str | None = None
    script_sha256: str | None = None
    script: str | None = None
    expected: dict[str, Any] = field(default_factory=dict)
    measured: dict[str, Any] | None = None
    comparison: dict[str, Any] | None = None
    outputs: list[dict[str, Any]] = field(default_factory=list)
    result_line: str = ""
    stdout_tail: str = ""
    stderr_tail: str = ""
    duration_s: float = 0.0
    timeout_s: float = DEFAULT_EXEC_TIMEOUT_S
    returncode: int | None = None
    timed_out: bool = False
    process_group_killed: bool = False
    command: list[str] = field(default_factory=list)
    workdir: str | None = None
    honesty_note: str = HONESTY_NOTE_EXECUTE

    def to_dict(self, *, include_script: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "engine": self.engine,
            "ok": bool(self.ok),
            "status": self.status,
            "executed": bool(self.executed),
            "invoked": bool(self.invoked),
            "error_code": self.error_code,
            "message": self.message,
            "reasons": list(self.reasons),
            "shape": self.shape,
            "params": dict(self.params),
            "engine_version": self.engine_version,
            "script_sha256": self.script_sha256,
            "expected": dict(self.expected),
            "measured": self.measured,
            "comparison": self.comparison,
            "outputs": [dict(o) for o in self.outputs],
            "result_line": self.result_line,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "duration_s": round(float(self.duration_s), 4),
            "timeout_s": float(self.timeout_s),
            "returncode": self.returncode,
            "timed_out": bool(self.timed_out),
            "process_group_killed": bool(self.process_group_killed),
            "command": list(self.command),
            "honesty_note": self.honesty_note,
        }
        if include_script:
            out["script"] = self.script
        return out


# --------------------------------------------------------------------------- #
# 最小环境变量（绝不透传父进程 API Key / 用户目录）
# --------------------------------------------------------------------------- #
def minimal_subprocess_env(
    workdir: str,
    *,
    platform_system: str | None = None,
    parent_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """构造隔离外部进程的最小环境变量白名单。

    POSIX：固定 PATH，HOME/TMPDIR/TMP/TEMP 全部指向任务工作目录，关闭用户 site 与字节码；
    Windows：仅保留 OS 根路径（SystemRoot / SystemDrive）与 PATH/PATHEXT，其余可写目录指向工作目录。
    ``parent_env`` 只用于读取上述固定 OS 变量，绝不整份复制。
    """
    plat = platform_system if platform_system is not None else sys.platform
    parent = parent_env if parent_env is not None else os.environ
    if plat.startswith("win"):
        return {
            "SystemRoot": parent.get("SystemRoot") or "C:\\Windows",
            "SystemDrive": parent.get("SystemDrive") or "C:",
            "PATH": parent.get("PATH") or "C:\\Windows\\System32;C:\\Windows",
            "PATHEXT": parent.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD",
            "USERPROFILE": workdir,
            "HOME": workdir,
            "TEMP": workdir,
            "TMP": workdir,
            "TMPDIR": workdir,
            "APPDATA": workdir,
            "LOCALAPPDATA": workdir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    return {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "HOME": workdir,
        "TMPDIR": workdir,
        "TMP": workdir,
        "TEMP": workdir,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONNOUSERSITE": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONHASHSEED": "0",
    }


# --------------------------------------------------------------------------- #
# 受控子进程执行器（隔离 cwd + 最小 env + 超时强杀进程组）
# --------------------------------------------------------------------------- #
@dataclass
class SubprocessOutcome:
    launched: bool
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    process_group_killed: bool = False
    launch_error: str | None = None
    duration_s: float = 0.0


def _tail(text: str | None, limit: int = TAIL_CHARS) -> str:
    if not text:
        return ""
    s = str(text)
    if len(s) <= limit:
        return s
    return s[-limit:]


def _kill_process_group(proc: subprocess.Popen[str], platform_system: str | None = None) -> bool:
    """强杀整个进程组（POSIX killpg SIGKILL；Windows taskkill /T 后回退 proc.kill()）。"""
    plat = platform_system if platform_system is not None else sys.platform
    killed = False
    if not plat.startswith("win"):
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            killed = True
        except (ProcessLookupError, PermissionError, OSError):
            killed = False
    else:  # pragma: no cover - Windows-only branch
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                check=False,
            )
            killed = True
        except Exception:
            killed = False
    if not killed:
        try:
            proc.kill()
            killed = True
        except Exception:
            pass
    return killed


def run_isolated_subprocess(
    command: list[str],
    workdir: str,
    env: Mapping[str, str],
    timeout_s: float,
    *,
    platform_system: str | None = None,
) -> SubprocessOutcome:
    """在 ``workdir`` 下以独立会话/进程组运行 ``command``，超时强杀整组。"""
    plat = platform_system if platform_system is not None else sys.platform
    t0 = time.perf_counter()
    kwargs: dict[str, Any] = {
        "cwd": workdir,
        "env": dict(env),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "errors": "replace",
    }
    if not plat.startswith("win"):
        kwargs["start_new_session"] = True
    else:  # pragma: no cover - Windows-only branch
        flags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)) | int(
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        if flags:
            kwargs["creationflags"] = flags

    try:
        proc = subprocess.Popen(command, **kwargs)
    except (FileNotFoundError, PermissionError, OSError) as exc:
        return SubprocessOutcome(
            launched=False,
            launch_error=f"{type(exc).__name__}: {exc}",
            duration_s=time.perf_counter() - t0,
        )

    timed_out = False
    killed = False
    stdout = ""
    stderr = ""
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        killed = _kill_process_group(proc, plat)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - extremely unlikely
            try:
                proc.kill()
            except Exception:
                pass
            stdout, stderr = "", ""
    return SubprocessOutcome(
        launched=True,
        returncode=proc.returncode,
        stdout=_tail(stdout),
        stderr=_tail(stderr),
        timed_out=timed_out,
        process_group_killed=killed,
        duration_s=time.perf_counter() - t0,
    )


def validate_timeout(timeout_s: Any) -> float:
    """校验执行超时（秒）；非法值抛 ``ValueError`` 由调用方包装成结构化错误。"""
    if timeout_s is None:
        return DEFAULT_EXEC_TIMEOUT_S
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise ValueError("timeout_s must be a number")
    val = float(timeout_s)
    if val != val or val in (float("inf"), float("-inf")):
        raise ValueError("timeout_s must be finite")
    if val < MIN_EXEC_TIMEOUT_S or val > MAX_EXEC_TIMEOUT_S:
        raise ValueError(f"timeout_s must be within [{MIN_EXEC_TIMEOUT_S}, {MAX_EXEC_TIMEOUT_S}]")
    return val


__all__ = [
    "BOUNDARY_EXTERNAL_CLI",
    "BOUNDARY_IN_PROCESS",
    "DEFAULT_EXEC_TIMEOUT_S",
    "ENGINE_NAMES",
    "EXECUTABLE_ENGINE_NAMES",
    "EXECUTION_ENV",
    "HONESTY_NOTE_EXECUTE",
    "HONESTY_NOTE_SCRIPT",
    "HONESTY_NOTE_STATUS",
    "LICENSE_BOUNDARY_BUILD123D",
    "LICENSE_BOUNDARY_CADQUERY",
    "LICENSE_BOUNDARY_OPENSCAD",
    "LICENSE_BUILD123D",
    "LICENSE_CADQUERY",
    "LICENSE_OPENSCAD",
    "MAX_EXEC_TIMEOUT_S",
    "MIN_EXEC_TIMEOUT_S",
    "TAIL_CHARS",
    "EngineCapability",
    "EngineExecutionResult",
    "SubprocessOutcome",
    "minimal_subprocess_env",
    "run_isolated_subprocess",
    "validate_timeout",
]
