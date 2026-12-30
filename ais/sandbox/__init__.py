"""OS-isolated sandbox for AI-generated build123d scripts (docs/ARCHITECTURE.md §5)."""

from __future__ import annotations

import sys

from ais.sandbox.base import SandboxBackend, SandboxConfig, SandboxResult
from ais.sandbox.linux import LinuxSandboxBackend
from ais.sandbox.static_check import StaticCheckError, static_check_script
from ais.sandbox.windows import (
    JOBOBJECT_EXTENDED_LIMIT_INFORMATION_CLASS,
    WindowsSandboxBackend,
    WindowsSandboxPendingError,
)

SandboxRunner = LinuxSandboxBackend  # host-side gateway alias used in docs


def get_backend(config: SandboxConfig | None = None, platform: str | None = None) -> SandboxBackend:
    """Create the sandbox backend for the current OS."""
    plat = platform or sys.platform
    if plat.startswith("win"):
        return WindowsSandboxBackend(config)
    return LinuxSandboxBackend(config)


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
    "static_check_script",
]
