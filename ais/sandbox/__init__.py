"""OS-isolated sandbox for AI-generated build123d scripts (docs/ARCHITECTURE.md §5)."""

from __future__ import annotations

import sys

from ais.sandbox.base import SandboxBackend, SandboxConfig, SandboxResult
from ais.sandbox.static_check import StaticCheckError, static_check_script
from ais.sandbox.windows import (
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
    WindowsSandboxBackend,
    WindowsSandboxPendingError,
)

if sys.platform.startswith("win"):
    # POSIX-only backend: on Windows never import ais.sandbox.linux (it imports
    # the POSIX `resource` module). This placeholder fails closed if misused.
    class LinuxSandboxBackend(SandboxBackend):  # type: ignore[no-redef]
        name = "linux-subprocess"
        mode = "unavailable-on-windows"

        def __init__(self, config: SandboxConfig | None = None):
            self.config = config or SandboxConfig()

        def describe(self):
            return {
                "sandbox_mode": self.mode,
                "platform": "windows",
                "status": "unavailable_on_windows",
                "limitations": (
                    "LinuxSandboxBackend requires POSIX resource limits and is not available on "
                    "Windows; use get_sandbox_backend() for platform dispatch."
                ),
            }

        def run(self, script, params, artifact_dir=None):
            raise RuntimeError("LinuxSandboxBackend is POSIX-only; use ais.sandbox.get_sandbox_backend()")
else:
    from ais.sandbox.linux import LinuxSandboxBackend

SandboxRunner = LinuxSandboxBackend  # host-side gateway alias used in docs


def get_sandbox_backend(config: SandboxConfig | None = None, platform: str | None = None) -> SandboxBackend:
    """Create the sandbox backend for the current OS.

    Windows (``win32``) -> :class:`WindowsSandboxBackend` (subprocess -I +
    Job Object + audit hook). POSIX -> :class:`LinuxSandboxBackend`
    (subprocess rlimit + audit hook, unchanged).
    """
    plat = platform or sys.platform
    if plat.startswith("win"):
        return WindowsSandboxBackend(config, platform=plat)
    return LinuxSandboxBackend(config)


get_backend = get_sandbox_backend  # backward-compatible alias used by cli/server


__all__ = [
    "JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS",
    "LinuxSandboxBackend",
    "SandboxBackend",
    "SandboxConfig",
    "SandboxResult",
    "SandboxRunner",
    "StaticCheckError",
    "WindowsSandboxBackend",
    "WindowsSandboxPendingError",
    "get_backend",
    "get_sandbox_backend",
    "static_check_script",
]
