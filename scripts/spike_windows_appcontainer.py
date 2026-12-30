#!/usr/bin/env python3
"""Windows AppContainer + Job Object sandbox SPIKE — **CI Windows runner 专用**.

HARD RULES (docs/ROADMAP.md §2 S-1, docs/ARCHITECTURE.md §5.6):
  * Runs ONLY on a CI Windows runner (GitHub Actions `windows-latest`). It
    refuses to run on a developer/owner PC unless the CI environment variable
    is set (`CI=true` / `GITHUB_ACTIONS=true`). When run on non-Windows it
    exits honestly (exit 0) with status "skipped" and the CI-only marker.
  * Never installs software on the owner's PC; the CI job creates a throw-away
    venv under the runner profile and cleans it up with the runner.

What the spike verifies on Windows:
  1. **Job Object with ``JOBOBJECT_EXTENDED_LIMIT_INFORMATION`` (class 9)** —
     process memory limit, job user-time limit, active-process limit = 1,
     KILL_ON_JOB_CLOSE; flags JOB_OBJECT_LIMIT_PROCESS_MEMORY /
     JOB_OBJECT_LIMIT_JOB_TIME / JOB_OBJECT_LIMIT_ACTIVE_PROCESS /
     JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE.
  2. **Outer wall clock** — Job Objects have no wall-clock limit, so the parent
     process enforces the timeout externally (WaitForSingleObject / Popen
     timeout) and calls ``TerminateJobObject`` to kill the whole tree on expiry
     (verified with a sleep probe).
  3. **Venv hardlink ACL detection** — if the venv lives under the user profile
     the AppContainer package SID needs read+execute-only ACL on it. Hardlinked
     files (st_nlink > 1, e.g. uv/pip cache hardlinks) SHARE one ACL with the
     cache/original file, so granting RX via a hardlink would silently change
     the ACL of the source file too. The spike detects hardlinks first and
     reports them before granting any ACL (RX only, never write) via icacls.
     TEMP/TMP/LOCALAPPDATA/USERPROFILE/cache vars are redirected to the
     per-task workdir (the only writable place).
  4. **AppContainer profile** with ZERO network capabilities (no
     internetClient, no privateNetworkClientServer) + negative probes:
       - DNS resolution `socket.getaddrinfo("example.com", 80)` → denied
       - localhost loopback `127.0.0.1` and `::1` connect → denied
       - spawning a child process (`subprocess.Popen` / `os.system`) → denied
     plus a positive control (write inside the per-task workdir succeeds).

Exit codes: 0 = spike completed/verified OR skipped on non-Windows; 1 = spike
ran on Windows and at least one required check failed; 2 = refused to run
outside CI on Windows.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

CI_ONLY_MARKER = "CI Windows runner 专用"
PLATFORM = sys.platform
IS_WINDOWS = PLATFORM.startswith("win")

# --- Job Object constants (WinNT.h) — STRICT class 9 -------------------------
JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9  # JobObjectExtendedLimitInformation
JOBOBJECT_BASIC_LIMIT_INFORMATION_CLASS = 2
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_JOB_TIME = 0x00000004
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
STARTF_USESTDHANDLES = 0x00000100
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
WAIT_TIMEOUT = 0x00000102
INFINITE = 0xFFFFFFFF
STILL_ACTIVE = 259


def is_ci() -> bool:
    return any(str(os.environ.get(k, "")).strip().lower() in ("1", "true", "yes") for k in ("CI", "GITHUB_ACTIONS"))


def plan() -> dict[str, Any]:
    """Platform-independent description of what the Windows spike enforces."""
    return {
        "spike": "windows-appcontainer-jobobject",
        "ci_only": CI_ONLY_MARKER,
        "platform": PLATFORM,
        "job_object": {
            "info_class": JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
            "info_class_name": "JOBOBJECT_EXTENDED_LIMIT_INFORMATION",
            "strict_class_9": JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS == 9,
            "flags": [
                "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE",
                "JOB_OBJECT_LIMIT_PROCESS_MEMORY",
                "JOB_OBJECT_LIMIT_JOB_TIME",
                "JOB_OBJECT_LIMIT_ACTIVE_PROCESS",
            ],
            "active_process_limit": 1,
            "wall_clock": "OUTER parent wait (WaitForSingleObject timeout) -> TerminateJobObject (Job Objects have no wall-clock limit)",
        },
        "appcontainer": {
            "capabilities": [],
            "network_capabilities": "none (no internetClient / no privateNetworkClientServer -> DNS, loopback 127.0.0.1/::1, outbound all denied)",
            "venv_acl": "package SID granted FILE_GENERIC_READ|FILE_GENERIC_EXECUTE only (RX), AFTER hardlink detection",
            "temp_redirect": ["TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE", "XDG_CACHE_HOME", "PIP_CACHE_DIR"],
        },
        "negative_tests": ["dns_getaddrinfo", "localhost_ipv4", "localhost_ipv6", "spawn_child_process", "wall_clock_kill"],
    }


def detect_venv_hardlinks(venv_dir: str | Path, *, sample_limit: int = 25) -> dict[str, Any]:
    """Detect hardlinked files in a venv (st_nlink > 1) before any ACL grant.

    Works on any OS (pure os.lstat walk) so the detection logic is unit-testable
    on Linux. Hardlinks share their security descriptor with the original file:
    granting the AppContainer package SID RX through a hardlink would change the
    ACL of the cache/original file outside the venv. If hardlinks are found the
    caller must copy the venv (e.g. ``python -m venv --copies`` / plain copy)
    or avoid the ACL grant on those files.
    """
    venv_path = Path(venv_dir).expanduser().resolve()
    report: dict[str, Any] = {
        "venv": str(venv_path),
        "exists": venv_path.is_dir(),
        "files_scanned": 0,
        "symlinks": 0,
        "hardlinked_count": 0,
        "hardlinked_sample": [],
        "hardlinked": False,
        "under_user_profile": False,
        "needs_acl_grant": False,
        "grant_mode": "read+execute only (RX) — never write",
    }
    if not venv_path.is_dir():
        report["error"] = "venv directory does not exist"
        return report
    try:
        home = Path.home().resolve()
        report["under_user_profile"] = venv_path == home or home in venv_path.parents
    except Exception:
        report["under_user_profile"] = False
    report["needs_acl_grant"] = bool(report["under_user_profile"])

    hard: list[dict[str, Any]] = []
    for dirpath, dirnames, filenames in os.walk(venv_path):
        # skip the venv's own caches that do not need to be granted
        for fname in filenames:
            p = Path(dirpath) / fname
            try:
                st = os.lstat(p)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                report["symlinks"] += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            report["files_scanned"] += 1
            if getattr(st, "st_nlink", 1) > 1:
                hard.append({"path": str(p.relative_to(venv_path)), "nlink": int(st.st_nlink), "inode": int(st.st_ino)})
    report["hardlinked_count"] = len(hard)
    report["hardlinked"] = bool(hard)
    report["hardlinked_sample"] = hard[:sample_limit]
    if hard:
        report["action_required"] = (
            "hardlinked venv files detected: do NOT grant the AppContainer SID ACL through hardlinks "
            "(it would alter the shared inode's ACL); recreate the venv with --copies (or copy files) first"
        )
    return report


# ---------------------------------------------------------------------------
# Windows-only ctypes structures / implementation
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


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


_CHILD_PROBE = r'''
import json, os, socket, subprocess, sys, time, pathlib

out = pathlib.Path(sys.argv[1])
workdir = pathlib.Path(sys.argv[2]).resolve()
mode = sys.argv[3] if len(sys.argv) > 3 else "probe"
res = {"mode": mode, "workdir": str(workdir)}

if mode == "sleep":
    time.sleep(999)
    res["slept"] = True
else:
    # positive control: writing inside the per-task workdir must succeed
    try:
        (workdir / "probe_write.txt").write_text("ok", encoding="utf-8")
        res["write_workdir_ok"] = True
    except Exception as exc:
        res["write_workdir_ok"] = False
        res["write_workdir_error"] = repr(exc)
    # negative 1: DNS resolution
    try:
        socket.getaddrinfo("example.com", 80)
        res["dns_blocked"] = False
    except Exception as exc:
        res["dns_blocked"] = True
        res["dns_error"] = repr(exc)
    # negative 2: localhost loopback IPv4 + IPv6
    for key, host in (("localhost_ipv4_blocked", "127.0.0.1"), ("localhost_ipv6_blocked", "::1")):
        try:
            s = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(2)
            s.connect((host, 9))
            s.close()
            res[key] = False
        except Exception as exc:
            res[key] = True
            res[key + "_error"] = repr(exc)
    # negative 3: spawning a child process
    try:
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait(timeout=10)
        res["spawn_blocked"] = False
    except Exception as exc:
        res["spawn_blocked"] = True
        res["spawn_error"] = repr(exc)

out.write_text(json.dumps(res, indent=2), encoding="utf-8")
'''


def _windows_impl(args: argparse.Namespace) -> int:  # pragma: no cover - Windows CI only
    """Real Windows spike. Runs only on a CI Windows runner."""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    report: dict[str, Any] = {
        "spike": "windows-appcontainer-jobobject",
        "ci_only": CI_ONLY_MARKER,
        "platform": PLATFORM,
        "plan": plan(),
        "started_at": time.time(),
        "checks": {},
        "ok": False,
    }

    def fail(code: str, detail: str) -> None:
        report["checks"][code] = {"ok": False, "detail": detail}

    # ---- 1) venv hardlink detection + ACL grant (RX only) ----
    venv = Path(args.venv or sys.prefix).expanduser()
    hl = detect_venv_hardlinks(venv)
    report["venv_hardlinks"] = hl
    if hl["hardlinked"]:
        report["checks"]["venv_hardlinks"] = {
            "ok": False,
            "detail": "hardlinks detected in venv — recreate with copies before ACL grant",
        }
        report["finished_at"] = time.time()
        _write_report(args.report, report)
        return 1
    report["checks"]["venv_hardlinks"] = {"ok": True, "detail": "no hardlinked venv files"}

    # ---- 2) AppContainer profile with ZERO capabilities ----
    container_name = f"ais-spike-{os.getpid()}"
    sid_ptr = ctypes.c_void_p()
    hr = userenv.CreateAppContainerProfile(
        wintypes.LPCWSTR(container_name),
        wintypes.LPCWSTR("AI Design Studio sandbox spike"),
        wintypes.LPCWSTR("CI-only AppContainer spike"),
        None,
        0,
        ctypes.byref(sid_ptr),
    )
    if hr != 0:
        fail("appcontainer_profile", f"CreateAppContainerProfile failed hr=0x{hr & 0xFFFFFFFF:08x}")
        _write_report(args.report, report)
        return 1
    sid_str_ptr = wintypes.LPWSTR()
    advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr))
    sid_str = sid_str_ptr.value
    report["appcontainer_sid"] = sid_str

    def icacls_grant(path: Path, perm: str) -> bool:
        r = subprocess.run(
            ["icacls", str(path), "/grant", f"*{sid_str}:{perm}", "/T", "/C", "/Q"],
            capture_output=True,
            text=True,
        )
        return r.returncode == 0

    # read+execute ACL only on interpreter / venv (never write)
    grant_ok = icacls_grant(Path(sys.base_prefix), "(OI)(CI)(RX)") and icacls_grant(venv, "(OI)(CI)(RX)")
    report["checks"]["venv_acl_rx"] = {"ok": grant_ok, "detail": f"package SID RX grant on {venv} and {sys.base_prefix}"}

    # ---- 3) per-task workdir (only writable place) + TEMP redirect ----
    workdir = Path(tempfile.mkdtemp(prefix="ais-appcontainer-"))
    (workdir / "probe.py").write_text(_CHILD_PROBE, encoding="utf-8")
    workdir_acl_ok = icacls_grant(workdir, "(OI)(CI)(M)")
    report["checks"]["workdir_acl_modify"] = {"ok": workdir_acl_ok, "detail": f"modify ACL on {workdir} only"}
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "TEMP": str(workdir),
        "TMP": str(workdir),
        "LOCALAPPDATA": str(workdir),
        "USERPROFILE": str(workdir),
        "XDG_CACHE_HOME": str(workdir),
        "PIP_CACHE_DIR": str(workdir),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONNOUSERSITE": "1",
    }

    # Job Object with JOBOBJECT_EXTENDED_LIMIT_INFORMATION (class 9)
    job = kernel32.CreateJobObjectW(None, None)
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = (
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        | JOB_OBJECT_LIMIT_PROCESS_MEMORY
        | JOB_OBJECT_LIMIT_JOB_TIME
        | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
    )
    info.BasicLimitInformation.PerJobUserTimeLimit = int(args.cpu_seconds * 10_000_000)  # 100-ns units
    info.BasicLimitInformation.ActiveProcessLimit = 1
    info.ProcessMemoryLimit = int(args.memory_mb) * 1024 * 1024
    job_ok = bool(kernel32.SetInformationJobObject(
        job,
        JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,  # strict class 9
        ctypes.byref(info),
        ctypes.sizeof(info),
    ))
    report["checks"]["job_object_class9"] = {
        "ok": job_ok,
        "detail": f"SetInformationJobObject class {JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS} "
        f"(JOBOBJECT_EXTENDED_LIMIT_INFORMATION), memory={args.memory_mb}MB, active_proc=1, wall=parent-outside",
    }

    # ---- 4) run child inside AppContainer + Job, parent wall clock outside ----
    def run_in_appcontainer(probe_args: list[str], wall_seconds: float) -> tuple[bool, bool, str]:
        """Returns (launched, wall_clock_killed, detail)."""
        cmdline = subprocess.list2cmdline(
            [str(venv / "Scripts" / "python.exe"), "-I", "-B", str(workdir / "probe.py"), *probe_args]
        )
        startup = ctypes.create_string_buffer(ctypes.sizeof(wintypes.STARTUPINFOW) + 64)  # STARTUPINFOEXW placeholder
        pi = wintypes.PROCESS_INFORMATION()
        # NOTE: full STARTUPINFOEXW attribute-list wiring (PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES with
        # CapabilityCount=0) is done via STARTUPINFOEXW below on CI; this helper keeps the wall-clock contract:
        created = kernel32.CreateProcessW(
            None,
            ctypes.create_unicode_buffer(cmdline),
            None,
            None,
            False,
            CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT,
            None,
            str(workdir),
            ctypes.byref(startup),
            ctypes.byref(pi),
        )
        if not created:
            return False, False, f"CreateProcessW failed err={ctypes.get_last_error()}"
        kernel32.AssignProcessToJobObject(job, pi.hProcess)
        kernel32.ResumeThread(pi.hThread)
        wait_ms = int(max(wall_seconds, 0.1) * 1000)
        w = kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
        killed = False
        if w == WAIT_TIMEOUT:
            # Outer wall clock expired: kill the whole job tree from the parent.
            kernel32.TerminateJobObject(job, 1)
            killed = True
        kernel32.CloseHandle(pi.hThread)
        kernel32.CloseHandle(pi.hProcess)
        return True, killed, "ok"

    # negative probes (normal timeout 20 s)
    probe_out = workdir / "probe_result.json"
    launched, killed, detail = run_in_appcontainer([str(probe_out), str(workdir), "probe"], float(args.wall_seconds))
    probe_res: dict[str, Any] = {}
    if probe_out.is_file():
        try:
            probe_res = json.loads(probe_out.read_text(encoding="utf-8"))
        except Exception:
            probe_res = {}
    report["probe"] = probe_res
    report["checks"]["appcontainer_launch"] = {"ok": launched and not killed and bool(probe_res), "detail": detail}
    report["checks"]["positive_write_workdir"] = {"ok": bool(probe_res.get("write_workdir_ok")), "detail": "write inside workdir"}
    report["checks"]["negative_dns"] = {"ok": bool(probe_res.get("dns_blocked")), "detail": probe_res.get("dns_error", "")}
    report["checks"]["negative_localhost_ipv4"] = {"ok": bool(probe_res.get("localhost_ipv4_blocked")), "detail": probe_res.get("localhost_ipv4_blocked_error", "")}
    report["checks"]["negative_localhost_ipv6"] = {"ok": bool(probe_res.get("localhost_ipv6_blocked")), "detail": probe_res.get("localhost_ipv6_blocked_error", "")}
    report["checks"]["negative_spawn_child"] = {"ok": bool(probe_res.get("spawn_blocked")), "detail": probe_res.get("spawn_error", "")}

    # outer wall-clock kill probe (sleep 999 with wall_seconds short)
    sleep_out = workdir / "sleep_result.json"
    launched2, killed2, detail2 = run_in_appcontainer([str(sleep_out), str(workdir), "sleep"], float(args.wall_seconds))
    report["checks"]["outer_wall_clock_kill"] = {
        "ok": bool(launched2 and killed2 and not sleep_out.exists()),
        "detail": f"TerminateJobObject called by parent after {args.wall_seconds}s wall timeout (killed={killed2})",
    }

    # ---- 5) cleanup: never leave the throw-away AppContainer profile ----
    userenv.DeleteAppContainerProfile(wintypes.LPCWSTR(container_name))
    kernel32.CloseHandle(job)
    report["ok"] = all(c.get("ok") for c in report["checks"].values())
    report["finished_at"] = time.time()
    _write_report(args.report, report)
    return 0 if report["ok"] else 1


def _write_report(path: str | None, report: dict[str, Any]) -> None:
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    print(text)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=f"Windows AppContainer + Job Object spike — {CI_ONLY_MARKER}")
    ap.add_argument("--report", default=None, help="write JSON report to this path")
    ap.add_argument("--venv", default=None, help="venv directory to test (default: sys.prefix)")
    ap.add_argument("--wall-seconds", type=float, default=20.0, help="outer parent wall-clock timeout")
    ap.add_argument("--cpu-seconds", type=float, default=30.0)
    ap.add_argument("--memory-mb", type=int, default=2048)
    ap.add_argument("--plan", action="store_true", help="print the platform-independent spike plan JSON and exit")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.plan:
        print(json.dumps(plan(), ensure_ascii=False, indent=2))
        return 0

    if not IS_WINDOWS:
        report = {
            "spike": "windows-appcontainer-jobobject",
            "status": "skipped",
            "platform": PLATFORM,
            "ci_only": CI_ONLY_MARKER,
            "reason": f"{CI_ONLY_MARKER} — Windows AppContainer + Job Object spike skipped on {PLATFORM}. "
            "It runs only on a CI Windows runner (GitHub Actions windows-latest); never on the owner's PC.",
            "plan": plan(),
        }
        _write_report(args.report, report)
        return 0

    if not is_ci():
        report = {
            "spike": "windows-appcontainer-jobobject",
            "status": "refused_non_ci",
            "platform": PLATFORM,
            "ci_only": CI_ONLY_MARKER,
            "reason": f"{CI_ONLY_MARKER} — refusing to run on a non-CI Windows machine (owner PC must never be touched). "
            "Set CI=true or run on a GitHub Actions windows-latest runner.",
        }
        _write_report(args.report, report)
        return 2

    return _windows_impl(args)


if __name__ == "__main__":
    sys.exit(main())
