"""Log redaction for API keys and request headers (docs/ARCHITECTURE.md §6.1).

Rules:
  * API keys are NEVER logged in plaintext — not in messages, exceptions,
    audit records or contract records.
  * Request headers are logged by **name + sha256 prefix (8 hex chars)** only,
    never by value (``Authorization``, ``Cookie``, ``x-api-key`` ...).
  * A logging filter can be attached to the ``ais.llm`` logger so every log
    record passing through is scrubbed defensively.
"""

from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Iterable

SENSITIVE_HEADER_NAMES = {
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "api-key",
    "x-auth-token",
    "authentication",
}

_REDACTED = "[REDACTED]"

_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{4,}")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}")
_KV_RE = re.compile(r"(?i)\b(api[_-]?key|authorization|x-api-key|access[_-]?token|token|secret|password)\b(\s*[:=]\s*)([\"']?)[^\s\"',;}]{4,}\3")


def sha256_prefix(value: str, n: int = 8) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:n]


def is_sensitive_header(name: str) -> bool:
    low = name.lower()
    return low in SENSITIVE_HEADER_NAMES or "key" in low or "token" in low or "authorization" in low or "cookie" in low


def redact_headers(headers: dict[str, str] | None) -> dict[str, str]:
    """Return {header_name: 'sha256:<8 hex>'} — never the header value."""
    if not headers:
        return {}
    out: dict[str, str] = {}
    for name, value in headers.items():
        out[str(name)] = sha256_prefix(str(value))
    return out


def redact_text(text: Any, secrets: Iterable[str] = ()) -> str:
    s = str(text)
    for secret in secrets:
        if secret and isinstance(secret, str) and len(secret) >= 4:
            s = s.replace(secret, _REDACTED)
    s = _BEARER_RE.sub(lambda m: f"{m.group(1)} {_REDACTED}", s)
    s = _SK_RE.sub(_REDACTED, s)
    s = _KV_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", s)
    return s


def collect_secrets(env: dict[str, str] | None = None) -> list[str]:
    """Collect secret-like values from the environment (for defensive redaction)."""
    import os

    e = env if env is not None else os.environ
    out = []
    for k, v in e.items():
        up = k.upper()
        if any(tok in up for tok in ("API_KEY", "SECRET", "TOKEN", "PASSWORD", "CREDENTIAL")) and v and len(v) >= 4:
            out.append(v)
    return out


class RedactingFilter(logging.Filter):
    """Scrub secrets from log records before they reach any handler."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self.secrets = [s for s in secrets if s and len(s) >= 4]

    def add_secret(self, secret: str) -> None:
        if secret and len(secret) >= 4 and secret not in self.secrets:
            self.secrets.append(secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = redact_text(msg, self.secrets)
        record.args = ()
        return True


def install_redacting_filter(logger: logging.Logger, secrets: Iterable[str] = ()) -> RedactingFilter:
    flt = RedactingFilter(secrets)
    logger.addFilter(flt)
    return flt
