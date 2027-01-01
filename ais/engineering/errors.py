"""Structured input errors for the engineering advisor extensions (option B round 5).

``EngineeringInputError`` is a ``ValueError`` subclass carrying a machine-readable
``code`` (e.g. ``INVALID_QUANTITY``, ``UNKNOWN_MATERIAL``, ``INVALID_SECTION``) so the
HTTP layer can return a structured ``{"ok": false, "error": {"code", "message"}}``
envelope instead of a generic 500. Messages never include local absolute paths.
"""

from __future__ import annotations

from typing import Any, Mapping


class EngineeringInputError(ValueError):
    """A structured input/validation error with a stable machine-readable code."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            out["details"] = dict(self.details)
        return out


def is_mapping(value: Any) -> bool:
    return isinstance(value, Mapping)


__all__ = ["EngineeringInputError", "is_mapping"]
