"""PartSpec v1.0: structural (JSON Schema) + semantic (S1-S12) validation + editing."""

from ais.spec.editing import (
    SpecEditError,
    SpecGateError,
    SpecValidationError,
    apply_parameter_edits,
    confirm_parameter,
    ensure_codegen_ready,
    parameter_values,
    validate_spec,
    validation_issues,
)
from ais.spec.schema import (
    HAVE_JSONSCHEMA,
    load_schema,
    schema_errors,
    validator_backend,
)
from ais.spec.semantic import SemanticIssue, SemanticResult, semantic_validate

__all__ = [
    "HAVE_JSONSCHEMA",
    "SemanticIssue",
    "SemanticResult",
    "SpecEditError",
    "SpecGateError",
    "SpecValidationError",
    "apply_parameter_edits",
    "confirm_parameter",
    "ensure_codegen_ready",
    "load_schema",
    "parameter_values",
    "schema_errors",
    "semantic_validate",
    "validate_spec",
    "validation_issues",
    "validator_backend",
]
