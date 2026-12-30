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
       - localhost loopback `127.0.0.1` and `::1` connect to a REAL listening
         socket in the parent → denied (WSAEACCES winerror 10013, or a connect
         timeout because the isolation filter drops the SYN); a plain
         connection-refused (10061) or a successful connect is NOT blocked
       - spawning a child process (`subprocess.Popen` / `os.system`) → denied
     The child is launched with a full ``STARTUPINFOEXW`` attribute list
     (``PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES`` with CapabilityCount=0)
     and placed in a Job Object before it is resumed.
     plus a positive control (write inside the per-task workdir succeeds).

Exit codes: 0 = spike completed/verified OR skipped on non-Windows; 1 = spike
ran on Windows and at least one required check failed; 2 = refused to run
outside CI on Windows.

Always writes ``--report`` JSON (even on an unexpected exception, with
``error`` + ``traceback``) so the CI artifact is always uploaded.
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
import traceback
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
CREATE_UNICODE_ENVIRONMENT = 0x00000400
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
            "startupinfo": "STARTUPINFOEXW + PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES (CapabilityCount=0)",
            "loopback_probe": "child connects to real listening 127.0.0.1/::1 sockets in the parent; blocked on WSAEACCES (winerror 10013) or connect timeout (SYN dropped); refused/connected = NOT blocked",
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


# Portable Win32 scalar aliases (64-bit handle safe: pointers are c_void_p,
# DWORD/WORD/BOOL are fixed-width). ctypes.wintypes in Python 3.12 does not
# expose STARTUPINFOW, so every Win32 struct below is declared explicitly.
DWORD = ctypes.c_uint32
WORD = ctypes.c_uint16
BOOL = ctypes.c_int
HANDLE = ctypes.c_void_p
LPVOID = ctypes.c_void_p
SIZE_T = ctypes.c_size_t
LPCWSTR = ctypes.c_wchar_p
LPWSTR = ctypes.c_wchar_p


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", DWORD),
        ("lpReserved", LPWSTR),
        ("lpDesktop", LPWSTR),
        ("lpTitle", LPWSTR),
        ("dwX", DWORD),
        ("dwY", DWORD),
        ("dwXSize", DWORD),
        ("dwYSize", DWORD),
        ("dwXCountChars", DWORD),
        ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD),
        ("dwFlags", DWORD),
        ("wShowWindow", WORD),
        ("cbReserved2", WORD),
        ("lpReserved2", LPVOID),
        ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE),
        ("hStdError", HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", LPVOID),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", HANDLE),
        ("hThread", HANDLE),
        ("dwProcessId", DWORD),
        ("dwThreadId", DWORD),
    ]


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", ctypes.c_uint32),
        ("Reserved", ctypes.c_uint32),
    ]


class TRUSTEE_W(ctypes.Structure):
    _fields_ = [
        ("pMultipleTrustee", ctypes.c_void_p),
        ("MultipleTrusteeOperation", ctypes.c_uint32),
        ("TrusteeForm", ctypes.c_uint32),
        ("TrusteeType", ctypes.c_uint32),
        ("ptstrName", ctypes.c_void_p),
    ]


class EXPLICIT_ACCESS_W(ctypes.Structure):
    _fields_ = [
        ("grfAccessPermissions", ctypes.c_uint32),
        ("grfAccessMode", ctypes.c_uint32),
        ("grfInheritance", ctypes.c_uint32),
        ("Trustee", TRUSTEE_W),
    ]


SE_WINDOW_OBJECT = 7
DACL_SECURITY_INFORMATION = 0x00000004
GENERIC_ALL = 0x10000000
SET_ACCESS = 2
TRUSTEE_IS_SID = 0
TRUSTEE_IS_WELL_KNOWN_GROUP = 5
HANDLE_FLAG_INHERIT = 0x00000001


_CHILD_PROBE = r'''
import json, os, socket, subprocess, sys, time, pathlib

out = pathlib.Path(sys.argv[1])
workdir = pathlib.Path(sys.argv[2]).resolve()
mode = sys.argv[3] if len(sys.argv) > 3 else "probe"
port4 = int(sys.argv[4]) if len(sys.argv) > 4 else 0
port6 = int(sys.argv[5]) if len(sys.argv) > 5 else 0
res = {
    "mode": mode,
    "workdir": str(workdir),
    "env_temp": os.environ.get("TEMP"),
    "env_tmp": os.environ.get("TMP"),
}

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
        res["dns_winerror"] = 0
    except Exception as exc:
        res["dns_blocked"] = True
        res["dns_error"] = repr(exc)
        res["dns_winerror"] = getattr(exc, "winerror", None)

    # negative 2: localhost loopback IPv4 + IPv6 against REAL listening sockets
    # in the parent. Blocked = WSAEACCES (winerror 10013) OR a connect timeout
    # (the AppContainer WFP filter drops the SYN, so no RST arrives). A
    # connection-refused error (winerror 10061) or a successful connect is
    # reported as NOT blocked, with the actual error/winerror preserved.
    def _loopback(key, family, host, port):
        if not port:
            res[key] = None
            res[key + "_skipped"] = True
            return
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(3)
        try:
            s.connect((host, port))
            res[key] = False
            res[key + "_connected"] = True
            res[key + "_winerror"] = 0
            res[key + "_blocked_reason"] = "connected"
        except OSError as exc:
            winerror = getattr(exc, "winerror", None)
            is_timeout = isinstance(exc, (TimeoutError, socket.timeout)) or winerror == 10060
            res[key + "_winerror"] = winerror
            res[key + "_connected"] = False
            res[key] = bool(winerror == 10013 or is_timeout)
            if winerror == 10013:
                res[key + "_blocked_reason"] = "wsaeacces_10013"
            elif is_timeout:
                res[key + "_blocked_reason"] = "connect_timeout"
            else:
                res[key + "_blocked_reason"] = "other_error"
            res[key + "_error"] = f"{type(exc).__name__}: {exc}"
        finally:
            s.close()

    _loopback("localhost_ipv4_blocked", socket.AF_INET, "127.0.0.1", port4)
    _loopback("localhost_ipv6_blocked", socket.AF_INET6, "::1", port6)

    # negative 3: spawning a child process
    try:
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait(timeout=10)
        res["spawn_blocked"] = False
        res["spawn_winerror"] = 0
    except Exception as exc:
        res["spawn_blocked"] = True
        res["spawn_error"] = repr(exc)
        res["spawn_winerror"] = getattr(exc, "winerror", None)

out.write_text(json.dumps(res, indent=2), encoding="utf-8")
'''


def _windows_impl(args: argparse.Namespace) -> int:  # pragma: no cover - Windows CI only
    """Real Windows spike. Runs only on a CI Windows runner."""
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    # ---- 64-bit handle-safe prototypes for every Win32 call we make ----
    kernel32.CreateProcessW.argtypes = [
        LPCWSTR, LPWSTR, ctypes.c_void_p, ctypes.c_void_p, BOOL, DWORD,
        ctypes.c_void_p, LPCWSTR, ctypes.c_void_p, ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = BOOL
    kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, DWORD, DWORD, ctypes.POINTER(SIZE_T)]
    kernel32.InitializeProcThreadAttributeList.restype = BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, DWORD, SIZE_T, ctypes.c_void_p, SIZE_T, ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.UpdateProcThreadAttribute.restype = BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, LPCWSTR]
    kernel32.CreateJobObjectW.restype = HANDLE
    kernel32.SetInformationJobObject.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD]
    kernel32.SetInformationJobObject.restype = BOOL
    kernel32.AssignProcessToJobObject.argtypes = [HANDLE, HANDLE]
    kernel32.AssignProcessToJobObject.restype = BOOL
    kernel32.TerminateJobObject.argtypes = [HANDLE, ctypes.c_uint32]
    kernel32.TerminateJobObject.restype = BOOL
    kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
    kernel32.WaitForSingleObject.restype = DWORD
    kernel32.CloseHandle.argtypes = [HANDLE]
    kernel32.CloseHandle.restype = BOOL
    kernel32.ResumeThread.argtypes = [HANDLE]
    kernel32.ResumeThread.restype = DWORD
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [HANDLE, ctypes.POINTER(DWORD)]
    kernel32.GetExitCodeProcess.restype = BOOL
    kernel32.SetHandleInformation.argtypes = [HANDLE, DWORD, DWORD]
    kernel32.SetHandleInformation.restype = BOOL
    kernel32.GetCurrentThreadId.argtypes = []
    kernel32.GetCurrentThreadId.restype = DWORD
    user32.GetProcessWindowStation.argtypes = []
    user32.GetProcessWindowStation.restype = HANDLE
    user32.GetThreadDesktop.argtypes = [DWORD]
    user32.GetThreadDesktop.restype = HANDLE
    advapi32.GetSecurityInfo.argtypes = [
        HANDLE, ctypes.c_int, DWORD, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = DWORD
    advapi32.SetEntriesInAclW.argtypes = [
        ctypes.c_uint32, ctypes.POINTER(EXPLICIT_ACCESS_W), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.SetEntriesInAclW.restype = DWORD
    advapi32.SetSecurityInfo.argtypes = [
        HANDLE, ctypes.c_int, DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = DWORD
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.ConvertSidToStringSidW.restype = BOOL
    advapi32.FreeSid.argtypes = [ctypes.c_void_p]
    advapi32.FreeSid.restype = ctypes.c_void_p
    userenv.CreateAppContainerProfile.argtypes = [
        LPCWSTR, LPCWSTR, LPCWSTR, ctypes.c_void_p, DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_int32
    userenv.DeleteAppContainerProfile.argtypes = [LPCWSTR]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_int32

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

    container_name = f"ais-spike-{os.getpid()}"
    profile_created = False
    sid_ptr = ctypes.c_void_p()
    job: int | None = None
    listeners: list[socket.socket] = []
    exit_code = 1

    try:
        # ---- 1) venv hardlink detection + ACL grant (RX only) ----
        venv = Path(args.venv or sys.prefix).expanduser()
        hl = detect_venv_hardlinks(venv)
        report["venv_hardlinks"] = hl
        if hl["hardlinked"]:
            report["checks"]["venv_hardlinks"] = {
                "ok": False,
                "detail": "hardlinks detected in venv — recreate with copies before ACL grant",
            }
            return 1
        report["checks"]["venv_hardlinks"] = {"ok": True, "detail": "no hardlinked venv files"}

        # ---- 2) AppContainer profile with ZERO capabilities ----
        hr = userenv.CreateAppContainerProfile(
            container_name,
            "AI Design Studio sandbox spike",
            "CI-only AppContainer spike",
            None,
            0,
            ctypes.byref(sid_ptr),
        )
        if hr != 0:
            fail("appcontainer_profile", f"CreateAppContainerProfile failed hr=0x{hr & 0xFFFFFFFF:08x}")
            return 1
        profile_created = True

        sid_str_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(sid_str_ptr)) or not sid_str_ptr.value:
            fail("appcontainer_sid", f"ConvertSidToStringSidW failed err={ctypes.get_last_error()}")
            return 1
        sid_str = ctypes.wstring_at(sid_str_ptr.value)
        kernel32.LocalFree(sid_str_ptr)
        report["appcontainer_sid"] = sid_str

        # Non-interactive CI service sessions: an AppContainer child that loads
        # user32.dll dies at startup with 0xC0000142 (STATUS_DLL_INIT_FAILED)
        # unless the package SID is granted access to the current window
        # station and desktop.
        def grant_window_object(handle: int | None, label: str) -> dict[str, Any]:
            if not handle:
                return {"ok": False, "error": f"{label}: null handle"}
            p_dacl = ctypes.c_void_p()
            p_sd = ctypes.c_void_p()
            err = advapi32.GetSecurityInfo(
                handle, SE_WINDOW_OBJECT, DACL_SECURITY_INFORMATION, None, None,
                ctypes.byref(p_dacl), None, ctypes.byref(p_sd),
            )
            if err != 0:
                return {"ok": False, "error": f"{label}: GetSecurityInfo err={err}"}
            new_acl = ctypes.c_void_p()
            try:
                ea = EXPLICIT_ACCESS_W()
                ea.grfAccessPermissions = GENERIC_ALL
                ea.grfAccessMode = SET_ACCESS
                ea.grfInheritance = 0
                ea.Trustee.pMultipleTrustee = None
                ea.Trustee.MultipleTrusteeOperation = 0
                ea.Trustee.TrusteeForm = TRUSTEE_IS_SID
                ea.Trustee.TrusteeType = TRUSTEE_IS_WELL_KNOWN_GROUP
                ea.Trustee.ptstrName = sid_ptr.value
                err = advapi32.SetEntriesInAclW(1, ctypes.byref(ea), p_dacl, ctypes.byref(new_acl))
                if err != 0:
                    return {"ok": False, "error": f"{label}: SetEntriesInAclW err={err}"}
                err = advapi32.SetSecurityInfo(
                    handle, SE_WINDOW_OBJECT, DACL_SECURITY_INFORMATION, None, None, new_acl, None,
                )
                if err != 0:
                    return {"ok": False, "error": f"{label}: SetSecurityInfo err={err}"}
                return {"ok": True, "detail": f"package SID granted GENERIC_ALL on {label}"}
            finally:
                if p_sd.value:
                    kernel32.LocalFree(p_sd)
                if new_acl.value:
                    kernel32.LocalFree(new_acl)

        winsta = user32.GetProcessWindowStation()
        desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
        report["window_object_acls"] = {
            "winsta": grant_window_object(winsta, "window station"),
            "desktop": grant_window_object(desk, "desktop"),
        }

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
        # CreateProcessW requires the environment block sorted by name (case-insensitive).
        env_items = sorted(child_env.items(), key=lambda kv: kv[0].upper())
        env_block = ctypes.create_unicode_buffer("".join(f"{k}={v}\0" for k, v in env_items) + "\0")

        # Real loopback listeners in the parent so the child's connect() result is
        # meaningful: WSAEACCES (10013) = AppContainer isolation; ECONNREFUSED or a
        # successful connect = NOT blocked.
        ipv4_port = 0
        ipv6_port = 0
        listener_errors: dict[str, str] = {}
        try:
            ls4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            ls4.bind(("127.0.0.1", 0))
            ls4.listen(5)
            listeners.append(ls4)
            ipv4_port = int(ls4.getsockname()[1])
        except OSError as exc:
            listener_errors["ipv4"] = repr(exc)
        try:
            ls6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
            ls6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            ls6.bind(("::1", 0))
            ls6.listen(5)
            listeners.append(ls6)
            ipv6_port = int(ls6.getsockname()[1])
        except OSError as exc:
            listener_errors["ipv6"] = repr(exc)
        report["loopback_listeners"] = {"ipv4": ipv4_port, "ipv6": ipv6_port, "errors": listener_errors}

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
        # Use the BASE interpreter directly: the venv's Scripts\\python.exe is a
        # launcher that spawns the base python.exe as a second process, which the
        # Job Object's ActiveProcessLimit=1 (and AppContainer process creation)
        # rejects (venv launcher then exits 101 "Unable to create process").
        # The probe only uses the stdlib, and the venv ACL/hardlink contract is
        # still exercised above.
        base_python = Path(sys.base_prefix) / "python.exe"
        if not base_python.is_file():
            base_python = Path(sys.executable)
        report["child_python"] = str(base_python)

        def run_in_appcontainer(probe_args: list[str], wall_seconds: float, tag: str) -> dict[str, Any]:
            """Launch the child; returns launch/kill/exit-code + captured stdout/stderr."""
            res: dict[str, Any] = {
                "launched": False,
                "killed": False,
                "detail": "",
                "exit_code": None,
                "stdout": "",
                "stderr": "",
            }
            stdout_path = workdir / f"{tag}_stdout.txt"
            stderr_path = workdir / f"{tag}_stderr.txt"
            out_fd = os.open(str(stdout_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            err_fd = os.open(str(stderr_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
            out_handle = ctypes.c_void_p(msvcrt.get_osfhandle(out_fd))
            err_handle = ctypes.c_void_p(msvcrt.get_osfhandle(err_fd))
            try:
                cmdline = subprocess.list2cmdline(
                    [str(base_python), "-I", "-B", str(workdir / "probe.py"), *probe_args]
                )
                cmd_buf = ctypes.create_unicode_buffer(cmdline)

                # Make the redirected stdout/stderr handles inheritable by the child.
                for h in (out_handle, err_handle):
                    if not kernel32.SetHandleInformation(h, HANDLE_FLAG_INHERIT, HANDLE_FLAG_INHERIT):
                        res["detail"] = f"SetHandleInformation failed err={ctypes.get_last_error()}"
                        return res

                # SECURITY_CAPABILITIES{ AppContainerSid, Capabilities=NULL, CapabilityCount=0, Reserved=0 }
                sc = SECURITY_CAPABILITIES()
                sc.AppContainerSid = sid_ptr
                sc.Capabilities = None
                sc.CapabilityCount = 0
                sc.Reserved = 0

                # Two-call InitializeProcThreadAttributeList: first query the byte size.
                attr_size = SIZE_T(0)
                kernel32.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
                if attr_size.value == 0:
                    res["detail"] = f"InitializeProcThreadAttributeList(size query) failed err={ctypes.get_last_error()}"
                    return res
                attr_buf = ctypes.create_string_buffer(attr_size.value)
                attr_buf_ptr = ctypes.cast(attr_buf, ctypes.c_void_p)
                if not kernel32.InitializeProcThreadAttributeList(attr_buf_ptr, 1, 0, ctypes.byref(attr_size)):
                    res["detail"] = f"InitializeProcThreadAttributeList failed err={ctypes.get_last_error()}"
                    return res
                try:
                    if not kernel32.UpdateProcThreadAttribute(
                        attr_buf_ptr,
                        0,
                        PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                        ctypes.cast(ctypes.byref(sc), ctypes.c_void_p),
                        ctypes.sizeof(sc),
                        None,
                        None,
                    ):
                        res["detail"] = f"UpdateProcThreadAttribute failed err={ctypes.get_last_error()}"
                        return res

                    startup = STARTUPINFOEXW()
                    startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
                    startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
                    startup.StartupInfo.hStdInput = None
                    startup.StartupInfo.hStdOutput = out_handle
                    startup.StartupInfo.hStdError = err_handle
                    startup.lpAttributeList = attr_buf_ptr
                    pi = PROCESS_INFORMATION()
                    flags = (
                        CREATE_SUSPENDED
                        | CREATE_NEW_PROCESS_GROUP
                        | CREATE_NO_WINDOW
                        | EXTENDED_STARTUPINFO_PRESENT
                        | CREATE_UNICODE_ENVIRONMENT
                    )
                    created = kernel32.CreateProcessW(
                        None,
                        cmd_buf,
                        None,
                        None,
                        True,
                        flags,
                        ctypes.cast(env_block, ctypes.c_void_p),
                        str(workdir),
                        ctypes.byref(startup),
                        ctypes.byref(pi),
                    )
                    if not created:
                        res["detail"] = f"CreateProcessW failed err={ctypes.get_last_error()}"
                        return res
                    try:
                        if not kernel32.AssignProcessToJobObject(job, pi.hProcess):
                            res["detail"] = f"AssignProcessToJobObject failed err={ctypes.get_last_error()}"
                            return res
                        if kernel32.ResumeThread(pi.hThread) == 0xFFFFFFFF:
                            res["detail"] = f"ResumeThread failed err={ctypes.get_last_error()}"
                            return res
                        wait_ms = int(max(wall_seconds, 0.1) * 1000)
                        w = kernel32.WaitForSingleObject(pi.hProcess, wait_ms)
                        killed = False
                        if w == WAIT_TIMEOUT:
                            # Outer wall clock expired: kill the whole job tree from the parent.
                            kernel32.TerminateJobObject(job, 1)
                            killed = True
                        ec = DWORD(0)
                        exit_code = None
                        if kernel32.GetExitCodeProcess(pi.hProcess, ctypes.byref(ec)):
                            exit_code = int(ec.value)
                        res.update(
                            launched=True,
                            killed=killed,
                            exit_code=exit_code,
                            detail=f"ok (wait=0x{w:x}, exit_code={exit_code})",
                        )
                        return res
                    finally:
                        kernel32.CloseHandle(pi.hThread)
                        kernel32.CloseHandle(pi.hProcess)
                finally:
                    kernel32.DeleteProcThreadAttributeList(attr_buf_ptr)
            finally:
                try:
                    os.close(out_fd)
                except Exception:
                    pass
                try:
                    os.close(err_fd)
                except Exception:
                    pass
                for key, p in (("stdout", stdout_path), ("stderr", stderr_path)):
                    try:
                        if p.is_file():
                            res[key] = p.read_text(encoding="utf-8", errors="replace")[-4000:]
                    except Exception:
                        pass

        # negative probes (normal timeout 20 s) — child connects to real listeners
        probe_out = workdir / "probe_result.json"
        probe_run = run_in_appcontainer(
            [str(probe_out), str(workdir), "probe", str(ipv4_port), str(ipv6_port)],
            float(args.wall_seconds),
            "probe",
        )
        probe_res: dict[str, Any] = {}
        if probe_out.is_file():
            try:
                probe_res = json.loads(probe_out.read_text(encoding="utf-8"))
            except Exception:
                probe_res = {}
        report["probe"] = probe_res
        report["child_runs"] = {"probe": probe_run}
        report["checks"]["appcontainer_launch"] = {
            "ok": bool(probe_run["launched"] and not probe_run["killed"] and bool(probe_res)),
            "detail": f"{probe_run['detail']}; stderr={probe_run['stderr'][-600:]!r}",
        }
        report["checks"]["positive_write_workdir"] = {
            "ok": bool(probe_res.get("write_workdir_ok")),
            "detail": probe_res.get("write_workdir_error", "write inside workdir"),
        }
        report["checks"]["negative_dns"] = {
            "ok": bool(probe_res.get("dns_blocked")),
            "winerror": probe_res.get("dns_winerror"),
            "detail": f"winerror={probe_res.get('dns_winerror')} {probe_res.get('dns_error', '')}".strip(),
        }

        def loopback_check(key: str, port: int, listener_error: str) -> dict[str, Any]:
            if port <= 0:
                return {
                    "ok": True,
                    "skipped": True,
                    "detail": f"parent listener unavailable ({listener_error or 'bind failed'}); probe skipped",
                }
            blocked = probe_res.get(key)
            return {
                "ok": blocked is True,
                "blocked": blocked,
                "blocked_reason": probe_res.get(key + "_blocked_reason"),
                "winerror": probe_res.get(key + "_winerror"),
                "connected": probe_res.get(key + "_connected"),
                "detail": (
                    f"blocked_reason={probe_res.get(key + '_blocked_reason')} "
                    f"winerror={probe_res.get(key + '_winerror')} connected={probe_res.get(key + '_connected')} "
                    f"{probe_res.get(key + '_error', '')}"
                ).strip(),
            }

        report["checks"]["negative_localhost_ipv4"] = loopback_check(
            "localhost_ipv4_blocked", ipv4_port, listener_errors.get("ipv4", "")
        )
        report["checks"]["negative_localhost_ipv6"] = loopback_check(
            "localhost_ipv6_blocked", ipv6_port, listener_errors.get("ipv6", "")
        )
        report["checks"]["negative_spawn_child"] = {
            "ok": bool(probe_res.get("spawn_blocked")),
            "winerror": probe_res.get("spawn_winerror"),
            "detail": f"winerror={probe_res.get('spawn_winerror')} {probe_res.get('spawn_error', '')}".strip(),
        }

        # outer wall-clock kill probe (sleep 999 with wall_seconds short)
        sleep_out = workdir / "sleep_result.json"
        sleep_run = run_in_appcontainer(
            [str(sleep_out), str(workdir), "sleep", str(ipv4_port), str(ipv6_port)],
            float(args.wall_seconds),
            "sleep",
        )
        report["child_runs"]["sleep"] = sleep_run
        report["checks"]["outer_wall_clock_kill"] = {
            "ok": bool(sleep_run["launched"] and sleep_run["killed"] and not sleep_out.exists()),
            "detail": f"TerminateJobObject called by parent after {args.wall_seconds}s wall timeout (killed={sleep_run['killed']}, {sleep_run['detail']})",
        }

        report["ok"] = all(c.get("ok") for c in report["checks"].values())
        exit_code = 0 if report["ok"] else 1
        return exit_code
    except Exception as exc:
        report["ok"] = False
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        exit_code = 1
        return exit_code
    finally:
        # ---- 5) cleanup: never leave listeners / job / throw-away profile ----
        for s in listeners:
            try:
                s.close()
            except Exception:
                pass
        if job:
            try:
                kernel32.CloseHandle(job)
            except Exception:
                pass
        if profile_created:
            try:
                userenv.DeleteAppContainerProfile(container_name)
            except Exception:
                pass
            try:
                if sid_ptr.value:
                    advapi32.FreeSid(sid_ptr)
            except Exception:
                pass
        report["finished_at"] = time.time()
        _write_report(args.report, report)


def _write_report(path: str | None, report: dict[str, Any]) -> None:
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    # Windows CI console is cp1252; the report carries the Chinese marker
    # 「CI Windows runner 专用」, so print an ASCII-escaped copy instead of
    # crashing with UnicodeEncodeError (the file itself stays UTF-8).
    print(text.encode("ascii", errors="backslashreplace").decode("ascii"))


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
