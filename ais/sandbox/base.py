"""Sandbox abstractions: configuration, result, backend interface.

Sandbox 4 elements (docs/ARCHITECTURE.md §5.0):
  S1 isolation     — dedicated child process per run (Linux: subprocess + new
                     session + ``-I`` isolated mode; Windows: subprocess + ``-I``
                     isolated mode + Job Object, see ``windows.py``)
  S2 network deny  — default deny; audit hook refuses every socket/DNS event
  S3 workdir-only  — only the per-run ``tempfile.mkdtemp()`` workdir is writable
  S4 resource caps — memory / CPU / file size / wall clock (+ NOFILE, NPROC)
"""

from __future__ import annotations

import os
import sys
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class SandboxConfig:
    cpu_seconds: int = 30
    wall_seconds: float = 45.0
    memory_mb: int = 2048
    fsize_mb: int = 64
    nofile: int = 128
    nproc: int = 64
    network: str = "deny"
    max_script_bytes: int = 8192
    workdir_root: str | None = None
    python_executable: str | None = None
    allowed_outputs: tuple[str, ...] = ("part.step", "part.stl", "part.dxf", "result.json")
    keep_workdir: bool = False
    stl_tolerance: float = 0.05
    stl_angular_tolerance: float = 0.2

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "SandboxConfig":
        e = env if env is not None else os.environ

        def _int(name: str, default: int) -> int:
            try:
                return int(e.get(name, default))
            except (TypeError, ValueError):
                return default

        def _float(name: str, default: float) -> float:
            try:
                return float(e.get(name, default))
            except (TypeError, ValueError):
                return default

        return cls(
            cpu_seconds=_int("AIS_SANDBOX_CPU_SECONDS", 30),
            wall_seconds=_float("AIS_SANDBOX_WALL_SECONDS", 45.0),
            memory_mb=_int("AIS_SANDBOX_MEMORY_MB", 2048),
            fsize_mb=_int("AIS_SANDBOX_FSIZE_MB", 64),
            nofile=_int("AIS_SANDBOX_NOFILE", 128),
            nproc=_int("AIS_SANDBOX_NPROC", 64),
            network=e.get("AIS_SANDBOX_NETWORK", "deny"),
            workdir_root=e.get("AIS_TMPDIR") or None,
        )

    def child_env(self, workdir: str, platform: str | None = None) -> dict[str, str]:
        """Minimal environment for the sandbox child — NEVER includes API keys or parent env.

        Only a fixed allow-list of variables is passed; HOME/TMPDIR/TMP/TEMP all
        point at the task workdir so no library can write to the real home.
        POSIX (default) and Windows get separate allow-lists; ``platform`` is
        only overridden by unit tests.
        """
        plat = platform or sys.platform
        if plat.startswith("win"):
            return self._windows_child_env(workdir)
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": workdir,
            "TMPDIR": workdir,
            "TMP": workdir,
            "TEMP": workdir,
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONHASHSEED": "0",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "AIS_SANDBOX": "1",
        }
        return env

    def _windows_child_env(self, workdir: str) -> dict[str, str]:
        """Minimal allow-listed environment for a Windows sandbox child.

        No parent variables are copied except the two fixed OS root paths
        (SystemRoot / SystemDrive), which hold no user data. Every writable
        location a library might reach for (HOME, USERPROFILE, APPDATA,
        LOCALAPPDATA, TMP, TEMP, TMPDIR) points at the task workdir.
        """
        py = self.python_executable or sys.executable
        py_dir = os.path.dirname(os.path.abspath(py))
        sysroot = os.environ.get("SystemRoot") or r"C:\Windows"
        sysdrive = os.environ.get("SystemDrive") or sysroot[:2] or "C:"
        path_entries = [
            py_dir,
            os.path.join(py_dir, "Scripts"),
            os.path.join(sysroot, "System32"),
            sysroot,
        ]
        return {
            "PATH": ";".join(dict.fromkeys(path_entries)),
            "SystemRoot": sysroot,
            "SystemDrive": sysdrive,
            "HOME": workdir,
            "USERPROFILE": workdir,
            "APPDATA": workdir,
            "LOCALAPPDATA": workdir,
            "TMPDIR": workdir,
            "TMP": workdir,
            "TEMP": workdir,
            "LANG": "C.UTF-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
            "PYTHONHASHSEED": "0",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "OMP_NUM_THREADS": "1",
            "OPENBLAS_NUM_THREADS": "1",
            "MKL_NUM_THREADS": "1",
            "NUMEXPR_NUM_THREADS": "1",
            "AIS_SANDBOX": "1",
        }

    def describe(self) -> dict[str, Any]:
        return {
            "cpu_seconds": self.cpu_seconds,
            "wall_seconds": self.wall_seconds,
            "memory_mb": self.memory_mb,
            "fsize_mb": self.fsize_mb,
            "nofile": self.nofile,
            "nproc": self.nproc,
            "network": self.network,
            "max_script_bytes": self.max_script_bytes,
            "allowed_outputs": list(self.allowed_outputs),
        }


@dataclass
class SandboxResult:
    ok: bool
    error_code: str | None = None
    message: str = ""
    traceback_excerpt: str = ""
    workdir: str | None = None
    step_path: str | None = None
    stl_path: str | None = None
    result: dict[str, Any] = field(default_factory=dict)
    model_volume: float | None = None
    model_area: float | None = None
    model_bbox_size: list[float] | None = None
    duration_s: float = 0.0
    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    sandbox_mode: str = ""
    env_keys: list[str] = field(default_factory=list)
    blocked_events: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class SandboxBackend(ABC):
    name: str
    mode: str

    @abstractmethod
    def describe(self) -> dict[str, Any]:
        """Return the 4-element description for doctor / self-check reports."""

    @abstractmethod
    def run(self, script: str, params: dict[str, Any], artifact_dir: str | None = None) -> SandboxResult:
        """Run an untrusted build123d script in the sandbox."""

    def python_executable(self, config: SandboxConfig) -> str:
        return config.python_executable or sys.executable
