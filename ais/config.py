"""Configuration: .env loader, thresholds, LLM dual-brain and sandbox settings.

Secrets (AIS_LLM_API_KEY) are only ever held in memory from the local .env or
process environment; they are never printed, logged or passed to the sandbox.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ais.llm.client import LLMConfig
from ais.sandbox.base import SandboxConfig

REPO_ROOT = Path(__file__).resolve().parents[1]


def parse_dotenv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        if key:
            out[key] = val
    return out


def load_env(root: Path | str | None = None, env: dict[str, str] | None = None) -> dict[str, str]:
    """Merge local .env file with process env (process env wins)."""
    base = dict(os.environ) if env is None else dict(env)
    root_path = Path(root) if root is not None else REPO_ROOT
    dotenv = root_path / ".env"
    merged: dict[str, str] = {}
    if dotenv.exists():
        try:
            merged.update(parse_dotenv(dotenv.read_text(encoding="utf-8")))
        except OSError:
            pass
    merged.update(base)
    return merged


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path("./data"))
    llm: LLMConfig = field(default_factory=LLMConfig)
    sandbox: SandboxConfig = field(default_factory=SandboxConfig)
    max_repair_attempts: int = 3
    max_llm_calls: int = 8
    max_clarify_questions: int = 3
    max_script_bytes: int = 8192

    @property
    def audit_path(self) -> Path:
        return self.data_dir / "audit" / "approvals.jsonl"


def load_settings(root: Path | str | None = None, env: dict[str, str] | None = None) -> Settings:
    merged = load_env(root, env)
    data_dir = Path(merged.get("AIS_DATA_DIR", "./data"))
    if not data_dir.is_absolute():
        data_dir = (Path(root) if root is not None else Path.cwd()) / data_dir
    sandbox = SandboxConfig.from_env(merged)
    try:
        sandbox.max_script_bytes = int(merged.get("AIS_MAX_SCRIPT_BYTES", 8192))
    except ValueError:
        pass
    return Settings(
        data_dir=data_dir,
        llm=LLMConfig.from_env(merged),
        sandbox=sandbox,
        max_repair_attempts=int(merged.get("AIS_MAX_REPAIR_ATTEMPTS", 3) or 3),
        max_llm_calls=int(merged.get("AIS_MAX_LLM_CALLS", 8) or 8),
        max_clarify_questions=int(merged.get("AIS_MAX_CLARIFY_QUESTIONS", 3) or 3),
        max_script_bytes=int(merged.get("AIS_MAX_SCRIPT_BYTES", 8192) or 8192),
    )


def public_summary(settings: Settings) -> dict[str, Any]:
    """Summary safe for doctor output / logs (no secrets)."""
    return {
        "data_dir": str(settings.data_dir),
        "llm": settings.llm.safe_dict(),
        "sandbox": settings.sandbox.describe(),
        "max_repair_attempts": settings.max_repair_attempts,
        "max_llm_calls": settings.max_llm_calls,
        "max_clarify_questions": settings.max_clarify_questions,
        "max_script_bytes": settings.max_script_bytes,
    }
