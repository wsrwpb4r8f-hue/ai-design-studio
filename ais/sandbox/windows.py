"""Windows sandbox backend: subprocess(-I) + Job Object + Python audit hook.

Sandbox 4 elements (docs/ARCHITECTURE.md §5):
  S1 isolation     : dedicated child process per run — ``python -I -B runner.py``
                     in a per-run ``tempfile.mkdtemp()`` workdir used as cwd,
                     HOME, USERPROFILE, APPDATA, LOCALAPPDATA, TMP, TEMP, TMPDIR
                     and TMPDIR; the environment is a fixed allow-list (no API
                     keys, nothing copied from the parent environment).
  S2 network deny  : the child runner installs ``sys.addaudithook`` refusing
                     every socket/DNS audit event (EXEC_NETWORK_BLOCKED); no
                     opt-out switch.
  S3 workdir-only  : audit hook blocks any write outside the task workdir and
                     reads outside stdlib/site-packages/workdir/system dirs;
                     user scripts also run with restricted builtins.
  S4 resource caps : Win32 Job Object with ``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``
                     (class 9): ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` |
                     ``JOB_OBJECT_LIMIT_PROCESS_MEMORY`` (memory_mb) |
                     ``JOB_OBJECT_LIMIT_ACTIVE_PROCESS`` (=1, no child
                     processes) | ``JOB_OBJECT_LIMIT_JOB_TIME`` (cpu_seconds);
                     wall clock is enforced by the parent via
                     ``proc.communicate(timeout=...)`` and on expiry the whole
                     process tree is killed with ``TerminateJobObject`` (or
                     ``taskkill /F /T`` + ``proc.kill`` if the job could not be
                     attached).
  Fail-closed      : if the Job Object cannot be created/configured/assigned
                     (permissions, nesting, non-Windows host), the limitation
                     is recorded in the returned ``SandboxResult.result`` and
                     in ``describe()``, and the backend STILL runs the child in
                     the isolated subprocess with the audit hook + timeout +
                     process-tree kill. It never falls back to in-process
                     ``exec()``.

Honest limitations: Python audit hooks are defense-in-depth, not a kernel
boundary (ctypes could bypass them); Job Objects provide no wall-clock or
file-size cap (the wall clock is enforced by the parent and workdir-only writes
are bounded by it); AppContainer with zero network capabilities is a stronger
tier validated only by the CI Windows runner spike
(``scripts/spike_windows_appcontainer.py``, docs/ARCHITECTURE.md §5.6) and is
NOT silently claimed here. ``sandbox_mode`` and ``describe()`` state exactly
what ran.
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ais.engines.base import (
    ENGINE_UNAVAILABLE,
    EXEC_CPU_LIMIT,
    EXEC_CRASH,
    EXEC_TIMEOUT,
)
from ais.sandbox.base import SandboxBackend, SandboxConfig, SandboxResult
from ais.sandbox.static_check import StaticCheckError, static_check_script

RUNNER_PATH = Path(__file__).resolve().parent / "runner.py"
MODE = "subprocess-jobobject+audit-hook"

# Job Object constants (values from WinNT.h)
JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9  # JobObjectExtendedLimitInformation
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x8
JOB_OBJECT_LIMIT_JOB_TIME = 0x4
CREATE_SUSPENDED = 0x00000004  # documented for AppContainer tier; not used by Popen
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000  # documented for the AppContainer tier

JOB_OBJECT_LIMIT_FLAGS = (
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    | JOB_OBJECT_LIMIT_PROCESS_MEMORY
    | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    | JOB_OBJECT_LIMIT_JOB_TIME
)

# Windows terminates every process in the job with this exit code when the
# Job Object user-time limit (JOB_OBJECT_LIMIT_JOB_TIME) is exceeded.
JOB_TIME_LIMIT_EXIT_CODE = 1816  # ERROR_NOT_ENOUGH_QUOTA

WINDOWS_LIMITATIONS = (
    "Python audit hook is defense-in-depth, not a kernel boundary; Job Objects have no "
    "wall-clock limit (enforced by the parent + TerminateJobObject) and no file-size limit "
    "(workdir-only writes are bounded by the wall clock); AppContainer with zero network "
    "capabilities is a stronger tier validated only by the CI Windows runner spike "
    "(scripts/spike_windows_appcontainer.py) and is not claimed by this backend."
)


class WindowsSandboxPendingError(NotImplementedError):
    """Retained for backward compatibility.

    The Windows backend is implemented now; this error is no longer raised.
    """


# ---------------------------------------------------------------------------
# Win32 Job Object structures (ctypes works on every OS for layout/unit tests)
# ---------------------------------------------------------------------------
class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def build_job_limit_info(config: SandboxConfig) -> JOBOBJECT_EXTENDED_LIMIT_INFORMATION:
    """Fill the Job Object limit struct for ``config`` (class 9 payload)."""
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_FLAGS
    # PerJobUserTimeLimit is in 100-nanosecond units.
    info.BasicLimitInformation.PerJobUserTimeLimit = int(config.cpu_seconds) * 10_000_000
    info.BasicLimitInformation.ActiveProcessLimit = 1
    info.ProcessMemoryLimit = int(config.memory_mb) * 1024 * 1024
    return info


def job_limit_summary(config: SandboxConfig) -> dict[str, Any]:
    """Auditable summary of the Job Object limits requested for a run."""
    return {
        "class": JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
        "flags": [
            "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
            "JOB_OBJECT_LIMIT_PROCESS_MEMORY",
            "JOB_OBJECT_LIMIT_ACTIVE_PROCESS",
            "JOB_OBJECT_LIMIT_JOB_TIME",
        ],
        "limit_flags_value": JOB_OBJECT_LIMIT_FLAGS,
        "process_memory_limit_bytes": int(config.memory_mb) * 1024 * 1024,
        "job_user_time_limit_100ns": int(config.cpu_seconds) * 10_000_000,
        "active_process_limit": 1,
    }


@dataclass
class JobAttachment:
    job: Any = None
    attached: bool = False
    api: Any = None
    error: str | None = None
    limits: dict[str, Any] = field(default_factory=dict)


class _Win32JobApi:
    """Thin kernel32 wrapper (instantiated on real Windows only)."""

    def __init__(self) -> None:  # pragma: no cover - Windows only
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        k32.CreateJobObjectW.restype = ctypes.c_void_p
        k32.SetInformationJobObject.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        k32.SetInformationJobObject.restype = ctypes.c_int
        k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        k32.AssignProcessToJobObject.restype = ctypes.c_int
        k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        k32.TerminateJobObject.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
        self.k32 = k32

    def last_error(self) -> int:  # pragma: no cover - Windows only
        return int(ctypes.get_last_error())

    def create_job(self) -> Any:  # pragma: no cover - Windows only
        return self.k32.CreateJobObjectW(None, None)

    def set_information(self, job: Any, info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION) -> bool:  # pragma: no cover
        return bool(
            self.k32.SetInformationJobObject(
                job, JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS, ctypes.byref(info), ctypes.sizeof(info)
            )
        )

    def assign(self, job: Any, proc_handle: int) -> bool:  # pragma: no cover - Windows only
        return bool(self.k32.AssignProcessToJobObject(job, ctypes.c_void_p(int(proc_handle))))

    def terminate(self, job: Any, exit_code: int = 1) -> bool:  # pragma: no cover - Windows only
        return bool(self.k32.TerminateJobObject(job, int(exit_code)))

    def close(self, job: Any) -> bool:  # pragma: no cover - Windows only
        return bool(self.k32.CloseHandle(job))


def attach_job_object(proc: Any, config: SandboxConfig, *, api: Any = None) -> JobAttachment:
    """Create a Job Object with the configured limits and assign ``proc`` to it.

    Never raises. Any failure is returned as ``JobAttachment(attached=False,
    error=...)`` so the caller can record the limitation honestly; the child
    is still killed via the parent wall clock + process-tree kill and the
    runner audit hook stays in force.
    """
    limits = job_limit_summary(config)
    if api is None:
        if os.name != "nt":
            return JobAttachment(
                attached=False,
                error="job_object_unavailable:not-a-windows-host",
                limits=limits,
            )
        try:
            api = _Win32JobApi()
        except Exception as exc:  # pragma: no cover - Windows only
            return JobAttachment(
                attached=False,
                error=f"kernel32_unavailable:{type(exc).__name__}:{exc}",
                limits=limits,
            )
    job: Any = None
    try:
        job = api.create_job()
        if not job:
            return JobAttachment(attached=False, api=api, error=f"CreateJobObjectW_failed:winerror={api.last_error()}", limits=limits)
        info = build_job_limit_info(config)
        if not api.set_information(job, info):
            err = api.last_error()
            try:
                api.close(job)
            except Exception:
                pass
            return JobAttachment(attached=False, api=api, error=f"SetInformationJobObject_failed:winerror={err}", limits=limits)
        handle = getattr(proc, "_handle", None)
        if handle is None:
            try:
                api.close(job)
            except Exception:
                pass
            return JobAttachment(attached=False, api=api, error="process_handle_unavailable", limits=limits)
        if not api.assign(job, int(handle)):
            err = api.last_error()
            try:
                api.close(job)
            except Exception:
                pass
            return JobAttachment(attached=False, api=api, error=f"AssignProcessToJobObject_failed:winerror={err}", limits=limits)
        return JobAttachment(job=job, attached=True, api=api, limits=limits)
    except Exception as exc:
        if job:
            try:
                api.close(job)
            except Exception:
                pass
        return JobAttachment(attached=False, api=api, error=f"job_object_setup_error:{type(exc).__name__}:{exc}", limits=limits)


def terminate_process_tree(proc: Any, attachment: JobAttachment | None, *, api: Any = None) -> str:
    """Kill the child and any descendants; returns the mechanism actually used."""
    if attachment is not None and attachment.attached and attachment.job:
        job_api = attachment.api or api
        try:
            if job_api is not None and job_api.terminate(attachment.job, 1):
                return "TerminateJobObject"
        except Exception:
            pass
    try:
        proc.kill()
    except Exception:
        pass
    if os.name == "nt":  # pragma: no cover - Windows only fallback
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(getattr(proc, "pid", ""))],
                capture_output=True,
                timeout=10,
                creationflags=CREATE_NO_WINDOW,
            )
            return "taskkill/T+proc.kill"
        except Exception:
            pass
    return "proc.kill"


def close_job(attachment: JobAttachment | None) -> None:
    """Close the Job Object handle (KILL_ON_JOB_CLOSE kills any stragglers)."""
    if attachment is not None and attachment.attached and attachment.job:
        try:
            if attachment.api is not None:
                attachment.api.close(attachment.job)
        except Exception:
            pass
        attachment.attached = False
        attachment.job = None


def _clean_stderr(text: str) -> str:
    """Drop harmless nanobind refleak noise (same rule as the Linux backend)."""
    out = []
    for line in text.splitlines():
        low = line.lower()
        if "nanobind" in low and ("refleak" in low or "leaked" in low):
            continue
        out.append(line)
    return "\n".join(out)


class WindowsSandboxBackend(SandboxBackend):
    name = "windows-subprocess-jobobject"
    mode = MODE

    def __init__(self, config: SandboxConfig | None = None, *, platform: str | None = None):
        self.config = config or SandboxConfig()
        # ``platform`` defaults to the running OS; tests may pass "win32" on
        # POSIX to exercise the Windows orchestration (the Job Object is then
        # recorded as unavailable — the audit-hook sandbox still runs).
        self._platform = platform or sys.platform

    # -- description -------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        c = self.config
        native = os.name == "nt"
        return {
            "sandbox_mode": self.mode,
            "platform": "windows",
            "status": "implemented" if native else "implemented_non_windows_host",
            "S1_isolation": {
                "mode": "subprocess+python-Isolated+JobObject",
                "detail": (
                    "subprocess.Popen(python -I -B runner.py) with a per-run tempfile.mkdtemp workdir "
                    "as cwd/HOME/USERPROFILE/APPDATA/LOCALAPPDATA/TMP/TEMP/TMPDIR and an allow-listed minimal env"
                ),
            },
            "S2_network": {
                "mode": "deny",
                "detail": "sys.addaudithook refuses socket/DNS audit events (socket.__new__, connect, getaddrinfo, ...); no opt-out switch",
            },
            "S3_fs_write": {
                "mode": "workdir-only",
                "detail": (
                    "only the per-run workdir is writable; TEMP/TMP/LOCALAPPDATA/APPDATA/USERPROFILE/HOME point at the workdir; "
                    "reads limited to workdir + stdlib/site-packages/system dirs; env is allow-listed (no API keys)"
                ),
            },
            "S4_limits": {
                **c.describe(),
                "job_object_class": JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                "job_object_flags": list(job_limit_summary(c)["flags"]),
                "job_object": job_limit_summary(c),
                "notes": (
                    "JOBOBJECT_EXTENDED_LIMIT_INFORMATION class 9: process memory cap, job user-time cap, "
                    "active processes = 1, KILL_ON_JOB_CLOSE; wall clock enforced by the parent -> TerminateJobObject "
                    "(or taskkill /F /T fallback); no file-size cap on Windows (fsize_mb is POSIX-only)"
                ),
            },
            "limitations": WINDOWS_LIMITATIONS,
        }

    # -- run ---------------------------------------------------------------
    def run(self, script: str, params: dict[str, Any], artifact_dir: str | None = None) -> SandboxResult:
        c = self.config
        t0 = time.perf_counter()

        if not self._platform.startswith("win"):
            return SandboxResult(
                ok=False,
                error_code=EXEC_CRASH,
                message=(
                    f"WindowsSandboxBackend cannot run on platform {self._platform!r} (requires win32); "
                    "refusing to execute (use ais.sandbox.get_sandbox_backend() for platform dispatch)"
                ),
                sandbox_mode=self.mode,
                duration_s=time.perf_counter() - t0,
            )

        # L0 static check in host process (never executes the script).
        try:
            static_check_script(script, c.max_script_bytes)
        except StaticCheckError as exc:
            return SandboxResult(
                ok=False,
                error_code=exc.code,
                message=exc.message,
                traceback_excerpt="",
                sandbox_mode=self.mode,
                duration_s=time.perf_counter() - t0,
            )

        root = c.workdir_root
        if root:
            os.makedirs(root, exist_ok=True)
        workdir = tempfile.mkdtemp(prefix="ais-task-", dir=root)
        script_path = os.path.join(workdir, "script.py")
        params_path = os.path.join(workdir, "params.json")
        out_name = "result.json"
        with open(script_path, "w", encoding="utf-8") as fh:
            fh.write(script)
        with open(params_path, "w", encoding="utf-8") as fh:
            json.dump(params or {}, fh)

        python = c.python_executable or sys.executable
        cmd = [
            python,
            "-I",
            "-B",
            str(RUNNER_PATH),
            "--workdir",
            workdir,
            "--script",
            script_path,
            "--params",
            params_path,
            "--out",
            out_name,
            "--formats",
            "step,stl",
            "--stl-tolerance",
            str(c.stl_tolerance),
            "--stl-angular-tolerance",
            str(c.stl_angular_tolerance),
        ]
        env = c.child_env(workdir, platform="win32")
        creationflags = 0
        if os.name == "nt":
            creationflags = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=workdir,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
        except Exception as exc:
            # Fail closed: no child ran, nothing executed in-process.
            shutil.rmtree(workdir, ignore_errors=True)
            code = ENGINE_UNAVAILABLE if isinstance(exc, FileNotFoundError) else EXEC_CRASH
            return SandboxResult(
                ok=False,
                error_code=code,
                message=f"sandbox child failed to start (isolated subprocess not launched): {type(exc).__name__}: {exc}",
                workdir=workdir,
                result={"sandbox_start_error": f"{type(exc).__name__}: {exc}"},
                sandbox_mode=self.mode,
                duration_s=time.perf_counter() - t0,
            )

        job = attach_job_object(proc, c)
        job_report = {
            "attached": bool(job.attached),
            "error": job.error,
            "limits": job.limits,
            "kill_method": None,
        }

        timed_out = False
        kill_method: str | None = None
        stdout = stderr = ""
        try:
            stdout, stderr = proc.communicate(timeout=c.wall_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_method = terminate_process_tree(proc, job)
            job_report["kill_method"] = kill_method
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - extremely unlikely
                try:
                    proc.kill()
                except Exception:
                    pass
                stdout, stderr = "", ""
        finally:
            close_job(job)

        duration = time.perf_counter() - t0
        rc = proc.returncode
        stderr_clean = _clean_stderr(stderr or "")

        result_data: dict[str, Any] = {}
        res_file = os.path.join(workdir, out_name)
        if os.path.exists(res_file):
            try:
                with open(res_file, "r", encoding="utf-8") as fh:
                    result_data = json.load(fh)
            except Exception:
                result_data = {}

        ok = False
        error_code: str | None = None
        message = ""
        tb_excerpt = ""

        if timed_out:
            error_code = EXEC_TIMEOUT
            message = f"wall-clock timeout after {c.wall_seconds}s; process tree killed ({kill_method})"
        elif result_data:
            ok = bool(result_data.get("ok"))
            error_code = result_data.get("error_code")
            message = result_data.get("message", "")
            tb_excerpt = result_data.get("traceback_excerpt", "")
        else:
            # No result.json: process was terminated by the Job Object/limits or crashed before reporting.
            if rc == JOB_TIME_LIMIT_EXIT_CODE:
                error_code = EXEC_CPU_LIMIT
                message = f"CPU limit exceeded (Job Object job user time) after {c.cpu_seconds}s"
            elif rc is not None and rc < 0:
                error_code = EXEC_CRASH
                message = f"terminated by signal {-rc}"
            elif rc not in (0, None):
                error_code = EXEC_CRASH
                message = f"runner exited with code {rc}"
            else:
                error_code = EXEC_CRASH
                message = "runner produced no result.json"
            tb_excerpt = "\n".join(stderr_clean.splitlines()[-20:])
            result_data = {"ok": False, "error_code": error_code, "message": message}

        result_data["job_object"] = job_report
        if not job_report["attached"]:
            result_data["limitations"] = [
                f"Job Object not attached ({job_report['error']}); "
                "enforced wall-clock timeout + process-tree kill + Python audit hook only"
            ]

        step_src = os.path.join(workdir, "part.step")
        stl_src = os.path.join(workdir, "part.stl")
        step_path = step_src if os.path.exists(step_src) else None
        stl_path = stl_src if os.path.exists(stl_src) else None

        unexpected = []
        known = {"script.py", "params.json", out_name, "part.step", "part.stl", "part.dxf"}
        try:
            for name in os.listdir(workdir):
                if name not in known and name != "__pycache__":
                    unexpected.append(name)
        except OSError:
            pass
        if unexpected:
            result_data["unexpected_files"] = unexpected

        # Copy artifacts out before cleaning the workdir.
        if artifact_dir:
            os.makedirs(artifact_dir, exist_ok=True)
            if step_path:
                dst = os.path.join(artifact_dir, "part.step")
                shutil.copy2(step_path, dst)
                step_path = dst
            if stl_path:
                dst = os.path.join(artifact_dir, "part.stl")
                shutil.copy2(stl_path, dst)
                stl_path = dst
            shutil.rmtree(workdir, ignore_errors=True)
        elif not c.keep_workdir and not ok:
            shutil.rmtree(workdir, ignore_errors=True)
            step_path = None
            stl_path = None

        return SandboxResult(
            ok=ok,
            error_code=error_code,
            message=message,
            traceback_excerpt=tb_excerpt,
            workdir=workdir,
            step_path=step_path,
            stl_path=stl_path,
            result=result_data,
            model_volume=result_data.get("model_volume"),
            model_area=result_data.get("model_area"),
            model_bbox_size=result_data.get("model_bbox_size"),
            duration_s=duration,
            returncode=rc,
            stdout=stdout or "",
            stderr=stderr_clean,
            sandbox_mode=self.mode,
            env_keys=list(result_data.get("env_keys", [])),
            blocked_events=list(result_data.get("blocked_events", [])),
        )


def is_windows() -> bool:
    return sys.platform.startswith("win")
