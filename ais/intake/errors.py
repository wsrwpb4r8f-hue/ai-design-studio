"""Shared error type for the C1 multimodal intake modules (pure stdlib)."""

from __future__ import annotations

from typing import Any


class IntakeError(Exception):
    """Structured intake failure carrying an HTTP status code and machine-readable code."""

    def __init__(self, status_code: int, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details)

    def to_error_dict(self) -> dict[str, Any]:
        err: dict[str, Any] = {"code": self.code, "message": self.message}
        err.update(self.details)
        return err


__all__ = ["IntakeError"]
