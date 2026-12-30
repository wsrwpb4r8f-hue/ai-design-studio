"""PartSpec editing helpers: confirmation flow and parameter edits (0 LLM).

- ``confirm_parameter``: user confirms an AI-default question -> parameter
  becomes ``source=user`` + ``confirmed=true`` and the linked blocking
  open_question turns ``resolved`` (unlocks code generation).
- ``apply_parameter_edits``: writes new parameter values back into a copy of
  the PartSpec, then re-runs structural + semantic validation so out-of-range
  values and geometric interference (S5-S8: holes too large / out of bounds /
  overlapping, fillet too large) are rejected BEFORE any geometry is run.
"""

from __future__ import annotations

import copy
from typing import Any

from ais.spec import schema as _schema
from ais.spec.semantic import SemanticIssue, SemanticResult, semantic_validate


class SpecValidationError(ValueError):
    """Raised when a PartSpec fails structural or semantic validation."""

    def __init__(self, message: str, structural_errors: list[str] | None = None, semantic: SemanticResult | None = None):
        super().__init__(message)
        self.structural_errors = structural_errors or []
        self.semantic = semantic or SemanticResult()

    @property
    def error_codes(self) -> list[str]:
        codes = ["SCHEMA_INVALID"] if self.structural_errors else []
        return codes + self.semantic.error_codes()


class SpecEditError(SpecValidationError):
    """Raised when a parameter edit violates range or geometric constraints."""


class SpecGateError(SpecValidationError):
    """Raised when a valid PartSpec still blocks code generation (critical ai_default)."""


def validate_spec(doc: dict[str, Any]) -> tuple[list[str], SemanticResult]:
    """Structural then semantic validation. Returns (structural_errors, semantic)."""
    structural = _schema.schema_errors(doc)
    if structural:
        return structural, SemanticResult()
    return [], semantic_validate(doc)


def validation_issues(structural: list[str], semantic: SemanticResult) -> list[SemanticIssue]:
    issues = [SemanticIssue(code="SCHEMA_INVALID", message=m, path="$", severity="error") for m in structural]
    issues.extend(semantic.errors)
    return issues


def ensure_codegen_ready(doc: dict[str, Any]) -> SemanticResult:
    """Validate a spec for code generation. Raises SpecValidationError / SpecGateError."""
    structural, sem = validate_spec(doc)
    if structural:
        raise SpecValidationError("PartSpec failed structural validation: " + structural[0], structural, sem)
    if not sem.ok:
        raise SpecValidationError("PartSpec failed semantic validation: " + str(sem.errors[0]), structural, sem)
    if sem.blocks_codegen:
        raise SpecGateError(
            "PartSpec blocks code generation: unconfirmed critical ai_default parameter(s) need confirmation"
        )
    return sem


def confirm_parameter(
    spec: dict[str, Any],
    name: str,
    value: float | int | None = None,
    answer: str | None = None,
) -> dict[str, Any]:
    """Confirm one parameter as user-provided; resolves its linked question(s)."""
    new = copy.deepcopy(spec)
    target = next((p for p in new["parameters"] if p["name"] == name), None)
    if target is None:
        raise KeyError(f"unknown parameter {name!r}")
    if value is not None:
        target["value"] = value
    target["source"] = "user"
    target["confirmed"] = True
    for q in new.get("open_questions", []):
        if q.get("target_kind") == "parameter" and q.get("target_id") == name and q.get("status") == "open":
            q["status"] = "resolved"
            if answer is not None:
                q["answer"] = answer
    structural, sem = validate_spec(new)
    if structural or not sem.ok:
        raise SpecValidationError("confirmed spec is invalid", structural, sem)
    return new


def apply_parameter_edits(
    spec: dict[str, Any],
    edits: dict[str, float | int],
    *,
    resolve_questions: bool = True,
) -> dict[str, Any]:
    """Write edits back into a copy of PartSpec and validate range/interference.

    Only parameters declared in ``spec['parameters']`` can be edited. New
    values are treated as user-provided (``source=user, confirmed=true``).
    Out-of-range edits and geometric interference (S5-S8) raise
    ``SpecEditError`` without touching the original spec.
    """
    new = copy.deepcopy(spec)
    by_name = {p["name"]: p for p in new["parameters"]}
    for name, value in edits.items():
        if name not in by_name:
            raise SpecEditError(f"unknown parameter {name!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SpecEditError(f"parameter {name!r} edit value must be numeric, got {value!r}")
        p = by_name[name]
        p["value"] = value
        p["source"] = "user"
        p["confirmed"] = True
        if resolve_questions:
            for q in new.get("open_questions", []):
                if q.get("target_kind") == "parameter" and q.get("target_id") == name and q.get("status") == "open":
                    q["status"] = "resolved"
                    q["answer"] = f"parameter edited by user to {value}"
    structural, sem = validate_spec(new)
    if structural:
        raise SpecEditError("edited PartSpec failed structural validation: " + structural[0], structural, sem)
    if not sem.ok:
        raise SpecEditError("edited PartSpec failed semantic validation: " + str(sem.errors[0]), structural, sem)
    return new


def parameter_values(spec: dict[str, Any]) -> dict[str, float | int]:
    """Extract the numeric parameter map passed to build123d ``build(params)``."""
    return {p["name"]: p["value"] for p in spec["parameters"]}
