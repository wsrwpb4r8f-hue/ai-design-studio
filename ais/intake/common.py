"""Shared upload-validation helpers for the C1 multimodal intake modules."""

from __future__ import annotations

import hashlib
from typing import Any

from ais.intake.errors import IntakeError


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_filename(filename: Any) -> str:
    """Return a basename-only, traversal-free filename (never echoes a server path)."""
    if not isinstance(filename, str):
        raise IntakeError(400, "INVALID_FILENAME", "filename must be a string")
    name = filename.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", ".."):
        raise IntakeError(400, "INVALID_FILENAME", "filename must not be empty")
    if "\x00" in name:
        raise IntakeError(400, "INVALID_FILENAME", "filename contains NUL byte")
    if len(name) > 200:
        raise IntakeError(400, "INVALID_FILENAME", "filename too long (max 200 chars)")
    return name


def normalize_content_type(value: Any) -> str:
    """Normalize a declared MIME type; a missing/non-string value is rejected with 415."""
    if not isinstance(value, str):
        raise IntakeError(415, "UNSUPPORTED_MEDIA_TYPE", "content_type must be a string")
    return value.split(";")[0].strip().lower()


def from_upload_validation_error(exc: Exception) -> IntakeError:
    """Convert ``api_v2_contract.UploadValidationError`` into an :class:`IntakeError`."""
    return IntakeError(
        getattr(exc, "status_code", 400),
        getattr(exc, "code", "INVALID_UPLOAD"),
        getattr(exc, "message", str(exc)),
        **dict(getattr(exc, "details", {}) or {}),
    )


__all__ = [
    "from_upload_validation_error",
    "normalize_content_type",
    "sanitize_filename",
    "sha256_hex",
]
