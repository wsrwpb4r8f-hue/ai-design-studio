"""Windows sandbox backend skeleton — AppContainer + Job Object.

STATUS: SKELETON ONLY — **待 CI Windows runner spike 验证** (PENDING).
Per docs/ARCHITECTURE.md §5.6, the AppContainer profile is validated ONLY on a
CI Windows runner, never on the owner's PC (installing software is an approval
red line). Until that CI spike passes, ``ais doctor`` and self-check reports on
Windows must show this backend as "pending", and Phase 1 defaults to
``jobobject + audit hook`` with the limitation stated in the UI.

Design notes that the CI spike must verify (kept here so the wiring is not lost):

1. Job Object limits
   - CreateJobObjectW + SetInformationJobObject with
     ``JobObjectExtendedLimitInformation`` (class = 9, i.e.
     ``JOBOBJECT_EXTENDED_LIMIT_INFORMATION``).
   - Flags: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE (0x2000) |
     JOB_OBJECT_LIMIT_PROCESS_MEMORY (0x100) |
     JOB_OBJECT_LIMIT_ACTIVE_PROCESS (0x8) |
     JOB_OBJECT_LIMIT_JOB_TIME (0x4) — active process limit = 1.
   - PerProcessUserTimeLimit/PerJobUserTimeLimit in 100-ns units (CPU cap);
     ProcessMemoryLimit = memory cap in bytes.
   - AssignProcessToJobObject(job, hProcess) right after CreateProcess with
     CREATE_SUSPENDED | CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW |
     CREATE_BREAKAWAY_FROM_JOB (if the parent itself is in a job).
   - Wall-clock timeout is enforced OUTSIDE the job by the parent process
     (Python ``Popen.communicate(timeout=...)``): on expiry call
     ``TerminateJobObject(job, 1)`` (kills the whole tree) and audit
     ``TerminateJobObject`` result. Job Objects have no wall-clock limit.
   - Active-process limit is the Windows equivalent of RLIMIT_NPROC but does
     NOT prevent in-process threads; rely on audit hook + Job Object memory cap.

2. AppContainer profile (stronger tier)
   - CreateAppContainerProfile / DeriveAppContainerSidFromAppContainerName →
     package SID; ``UpdateProcThreadAttribute`` with
     PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, CapabilityCount = 0
     (no internetClient / no privateNetworkClientServer → no network, incl.
     DNS, loopback 127.0.0.1/::1 and outbound).
   - **venv ACL gotcha**: if the venv lives under the user profile
     (C:\\Users\\<user>\\...), the AppContainer cannot read it by default.
     The spike must grant the package SID **read + execute only**
     (GRANT_ACCESS FILE_GENERIC_READ | FILE_GENERIC_EXECUTE, no write) on the
     interpreter directory, DLL dirs and site-packages:
     icacls <venv> /grant *S-1-15-2-...:(OI)(CI)(RX)
   - **TEMP/cache redirect**: set TEMP, TMP, LOCALAPPDATA, USERPROFILE and
     pip/uv cache variables to the per-task workdir (the only writable place),
     never the real user profile.
   - Writes: AppContainer can only write to paths with an explicit ACL grant;
     grant the per-task workdir (created with tempfile.mkdtemp) modify rights
     only.

3. Negative tests required on the CI Windows runner before marking this
   backend verified (all three mandatory, in addition to socket.connect):
   - DNS resolution: socket.getaddrinfo("example.com", 80) / nslookup → denied
   - localhost loopback: connect to 127.0.0.1 and ::1 on any port → denied
   - spawning a child: subprocess.Popen / os.system / multiprocessing → denied
"""

from __future__ import annotations

import sys
from typing import Any

from ais.sandbox.base import SandboxBackend, SandboxConfig, SandboxResult

PENDING_MESSAGE = (
    "Windows sandbox backend (AppContainer + Job Object) is a skeleton pending "
    "CI Windows runner spike verification (docs/ARCHITECTURE.md §5.6). "
    "It has NOT been validated and will not execute code."
)

# Job Object constants (documented for the CI spike; values from WinNT.h)
JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS = 9  # JobObjectExtendedLimitInformation
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x100
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x8
JOB_OBJECT_LIMIT_JOB_TIME = 0x4
CREATE_SUSPENDED = 0x00000004
CREATE_NEW_PROCESS_GROUP = 0x00000200
CREATE_NO_WINDOW = 0x08000000
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


class WindowsSandboxPendingError(NotImplementedError):
    pass


class WindowsSandboxBackend(SandboxBackend):
    name = "windows-appcontainer-jobobject-skeleton"
    mode = "appcontainer+jobobject(pending-ci-windows-runner)"

    def __init__(self, config: SandboxConfig | None = None):
        self.config = config or SandboxConfig()

    def describe(self) -> dict[str, Any]:
        return {
            "sandbox_mode": self.mode,
            "platform": "windows",
            "status": "pending_ci_windows_runner",
            "S1_isolation": {
                "mode": "AppContainer (package SID, no capabilities) + Job Object",
                "detail": "CREATE_SUSPENDED + CREATE_NEW_PROCESS_GROUP + AssignProcessToJobObject; skeleton only",
            },
            "S2_network": {
                "mode": "deny",
                "detail": "AppContainer with zero network capabilities + audit hook; DNS/loopback/outbound negative tests pending CI",
            },
            "S3_fs_write": {
                "mode": "workdir-only",
                "detail": "ACL grant only on per-run tempfile.mkdtemp workdir; venv read+execute ACL for package SID; TEMP/TMP/LOCALAPPDATA redirected to workdir",
            },
            "S4_limits": {
                **self.config.describe(),
                "job_object_class": JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
                "notes": "JOBOBJECT_EXTENDED_LIMIT_INFORMATION class 9; process memory, job user time, active processes=1; wall-clock enforced by parent -> TerminateJobObject",
            },
            "limitations": PENDING_MESSAGE,
        }

    def run(self, script: str, params: dict[str, Any], artifact_dir: str | None = None) -> SandboxResult:
        raise WindowsSandboxPendingError(PENDING_MESSAGE)


def is_windows() -> bool:
    return sys.platform.startswith("win")
