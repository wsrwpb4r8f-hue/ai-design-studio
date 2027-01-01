"""Linux sandbox backend (default Phase 1 mode): subprocess-rlimit+audit-hook.

S1 isolation     : subprocess.Popen(start_new_session=True) + python -I -B +
                   per-run tempfile.mkdtemp() workdir (cwd/HOME/TMPDIR).
S2 network deny  : child installs sys.addaudithook refusing every socket/DNS
                   audit event (EXEC_NETWORK_BLOCKED); no opt-out switch.
S3 workdir-only  : audit hook blocks any write outside the task workdir and
                   reads outside stdlib/site-packages/workdir/system dirs.
S4 resource caps : RLIMIT_AS / RLIMIT_CPU / RLIMIT_FSIZE / RLIMIT_NOFILE /
                   RLIMIT_NPROC (preexec_fn) + parent wall-clock timeout that
                   kills the whole process group (os.killpg SIGKILL).

Honest limitation: Python audit hooks are "defense against accidental misuse",
not a kernel boundary (ctypes could bypass them). Kernel-level isolation
(netns / bwrap / Docker --network=none) is unavailable in this sandbox; the
mode string is always reported to the user.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:  # POSIX-only module; guarded so this file never breaks a Windows import
    import resource
except ImportError:  # pragma: no cover - exercised on Windows only
    resource = None  # type: ignore[assignment]

from ais.engines.base import (
    EXEC_CPU_LIMIT,
    EXEC_CRASH,
    EXEC_FSIZE_LIMIT,
    EXEC_TIMEOUT,
    SYNTAX_ERROR,
)
from ais.sandbox.base import SandboxBackend, SandboxConfig, SandboxResult
from ais.sandbox.static_check import StaticCheckError, static_check_script

RUNNER_PATH = Path(__file__).resolve().parent / "runner.py"
MODE = "subprocess-rlimit+audit-hook"


def _clamp_to_hard(res: int, value: int) -> int:
    try:
        _soft, hard = resource.getrlimit(res)
    except (ValueError, OSError):
        return value
    if hard != resource.RLIM_INFINITY and value > hard:
        return int(hard)
    return value


def _make_preexec(config: SandboxConfig):
    mem_bytes = config.memory_mb * 1024 * 1024
    fsize_bytes = config.fsize_mb * 1024 * 1024

    def _preexec() -> None:  # runs in the forked child before exec
        limits = [
            (resource.RLIMIT_AS, mem_bytes),
            (resource.RLIMIT_CPU, config.cpu_seconds),
            (resource.RLIMIT_FSIZE, fsize_bytes),
            (resource.RLIMIT_NOFILE, config.nofile),
        ]
        if hasattr(resource, "RLIMIT_NPROC"):
            limits.append((resource.RLIMIT_NPROC, config.nproc))
        for res, value in limits:
            v = _clamp_to_hard(res, int(value))
            try:
                soft, hard = resource.getrlimit(res)
                # Keep the hard limit strictly above the soft limit so SIGXCPU (not the
                # hard-limit SIGKILL) arrives first when CPU time is exhausted.
                if hard == resource.RLIM_INFINITY:
                    new_hard = v + 5 if res == resource.RLIMIT_CPU else v
                else:
                    new_hard = min(int(hard), v + 5) if res == resource.RLIMIT_CPU else min(v, int(hard))
                resource.setrlimit(res, (v, new_hard))
            except (ValueError, OSError):
                pass
        # Ignore SIGXFSZ so oversized writes raise OSError(EFBIG), classified in runner.
        try:
            signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
        except (ValueError, OSError):
            pass

    return _preexec


def _clean_stderr(text: str) -> str:
    """Drop harmless nanobind refleak noise (docs/PROGRESS Known Issue #8)."""
    out = []
    for line in text.splitlines():
        low = line.lower()
        if "nanobind" in low and ("refleak" in low or "leaked" in low):
            continue
        out.append(line)
    return "\n".join(out)


class LinuxSandboxBackend(SandboxBackend):
    name = "linux-subprocess"
    mode = MODE

    def __init__(self, config: SandboxConfig | None = None):
        self.config = config or SandboxConfig()

    # -- description -------------------------------------------------------
    def describe(self) -> dict[str, Any]:
        c = self.config
        return {
            "sandbox_mode": self.mode,
            "platform": "linux",
            "S1_isolation": {
                "mode": "subprocess+start_new_session+python-Isolated",
                "detail": "subprocess.Popen(start_new_session=True), python -I -B, per-run tempfile.mkdtemp workdir as cwd/HOME/TMPDIR",
            },
            "S2_network": {
                "mode": "deny",
                "detail": "sys.addaudithook refuses socket/DNS audit events (socket.__new__, connect, getaddrinfo, ...)",
            },
            "S3_fs_write": {
                "mode": "workdir-only",
                "detail": "only the per-run workdir is writable; reads limited to workdir + stdlib/site-packages/system dirs; env is allow-listed (no API keys)",
            },
            "S4_limits": c.describe(),
            "limitations": "Python audit hook is defense-in-depth, not a kernel boundary; no netns/Docker/seccomp in this sandbox (see docs/ARCHITECTURE.md §5.3-5.5)",
        }

    # -- run ---------------------------------------------------------------
    def run(self, script: str, params: dict[str, Any], artifact_dir: str | None = None) -> SandboxResult:
        c = self.config
        t0 = time.perf_counter()

        if resource is None:  # pragma: no cover - Windows-only guard (fail closed)
            return SandboxResult(
                ok=False,
                error_code=EXEC_CRASH,
                message=(
                    f"LinuxSandboxBackend requires POSIX resource limits (platform {sys.platform!r}); "
                    "use ais.sandbox.get_sandbox_backend() for platform dispatch"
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
        env = c.child_env(workdir)

        proc = subprocess.Popen(
            cmd,
            cwd=workdir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            preexec_fn=_make_preexec(c),
        )
        timed_out = False
        stdout = stderr = ""
        try:
            stdout, stderr = proc.communicate(timeout=c.wall_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                stdout, stderr = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:  # pragma: no cover - extremely unlikely
                proc.kill()
                stdout, stderr = "", ""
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
            message = f"wall-clock timeout after {c.wall_seconds}s; process group killed"
        elif result_data:
            ok = bool(result_data.get("ok"))
            error_code = result_data.get("error_code")
            message = result_data.get("message", "")
            tb_excerpt = result_data.get("traceback_excerpt", "")
        else:
            # No result.json: process died by signal or before runner could report.
            if rc == -signal.SIGXCPU:
                error_code = EXEC_CPU_LIMIT
                message = f"CPU limit exceeded (SIGXCPU) after {c.cpu_seconds}s"
            elif rc == -signal.SIGXFSZ:
                error_code = EXEC_FSIZE_LIMIT
                message = "file size limit exceeded (SIGXFSZ)"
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
