"""PartSpec v1.0 structural validation layer (JSON Schema Draft 2020-12).

Loads ``docs/schema/part_spec.v1.schema.json`` and validates a document.
If the optional ``jsonschema`` package is installed we use the official
``Draft202012Validator``; otherwise we fall back to a built-in lightweight
validator covering the keywords used by this schema (same subset as
``docs/schema/validate.py``; this sandbox does not have ``jsonschema`` and
installing packages is an approval-gated action).

Semantic rules (S1-S12, cross-field / geometric / gating) are NOT here; they
live in ``ais/spec/semantic.py``.
"""

from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

try:  # pragma: no cover - depends on environment
    import jsonschema  # type: ignore

    HAVE_JSONSCHEMA = True
except Exception:  # pragma: no cover
    HAVE_JSONSCHEMA = False

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SCHEMA_PATH = _REPO_ROOT / "docs" / "schema" / "part_spec.v1.schema.json"
DEFAULT_EXAMPLE_PATH = _REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate.v1.json"
DEFAULT_EXAMPLE = DEFAULT_EXAMPLE_PATH


class SchemaLoadError(RuntimeError):
    pass


def schema_path() -> Path:
    override = os.environ.get("AIS_SCHEMA_PATH")
    return Path(override) if override else DEFAULT_SCHEMA_PATH


@lru_cache(maxsize=4)
def load_schema(path: str | None = None) -> dict[str, Any]:
    p = Path(path) if path else schema_path()
    if not p.exists():
        raise SchemaLoadError(f"PartSpec schema not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Lightweight JSON Schema Draft 2020-12 subset validator
# ---------------------------------------------------------------------------
def _json_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return type(a) is type(b) and a == b


def _type_ok(instance: Any, t: str) -> bool:
    if t == "object":
        return isinstance(instance, dict)
    if t == "array":
        return isinstance(instance, list)
    if t == "string":
        return isinstance(instance, str)
    if t == "boolean":
        return isinstance(instance, bool)
    if t == "number":
        return isinstance(instance, (int, float)) and not isinstance(instance, bool)
    if t == "integer":
        if isinstance(instance, bool):
            return False
        if isinstance(instance, int):
            return True
        return isinstance(instance, float) and instance.is_integer()
    if t == "null":
        return instance is None
    return True


def _resolve_ref(ref: str, root: dict[str, Any]) -> dict[str, Any]:
    if not ref.startswith("#/"):
        raise SchemaLoadError(f"only local $ref is supported, got: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def lightweight_validate(instance: Any, schema: dict[str, Any], root: dict[str, Any], path: str = "$") -> list[str]:
    """Validate ``instance`` against a Draft 2020-12 subset; return error strings."""
    if "$ref" in schema:
        return lightweight_validate(instance, _resolve_ref(schema["$ref"], root), root, path)

    errs: list[str] = []

    if "type" in schema and not _type_ok(instance, schema["type"]):
        return [f"{path}: type should be {schema['type']}, got {type(instance).__name__}"]
    if "const" in schema and not _json_equal(instance, schema["const"]):
        return [f"{path}: must equal const {schema['const']!r}, got {instance!r}"]
    if "enum" in schema and not any(_json_equal(instance, e) for e in schema["enum"]):
        errs.append(f"{path}: value {instance!r} not in enum {schema['enum']}")

    for sub in schema.get("allOf", []):
        errs.extend(lightweight_validate(instance, sub, root, path))

    if "oneOf" in schema:
        matches = 0
        for sub in schema["oneOf"]:
            if not lightweight_validate(instance, sub, root, path):
                matches += 1
        if matches != 1:
            errs.append(f"{path}: oneOf must match exactly 1 branch, matched {matches}")

    if "if" in schema:
        if not lightweight_validate(instance, schema["if"], root, path):
            if "then" in schema:
                errs.extend(lightweight_validate(instance, schema["then"], root, path))

    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errs.append(f"{path}: string shorter than minLength({schema['minLength']})")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errs.append(f"{path}: string longer than maxLength({schema['maxLength']})")
        if "pattern" in schema and re.search(schema["pattern"], instance) is None:
            errs.append(f"{path}: does not match pattern {schema['pattern']!r}")

    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errs.append(f"{path}: value {instance} < minimum({schema['minimum']})")
        if "maximum" in schema and instance > schema["maximum"]:
            errs.append(f"{path}: value {instance} > maximum({schema['maximum']})")
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            errs.append(f"{path}: value {instance} <= exclusiveMinimum({schema['exclusiveMinimum']})")

    if isinstance(instance, dict):
        props = schema.get("properties", {})
        for req in schema.get("required", []):
            if req not in instance:
                errs.append(f"{path}: missing required field {req!r}")
        for key, val in instance.items():
            if key in props:
                errs.extend(lightweight_validate(val, props[key], root, f"{path}.{key}"))
            elif schema.get("additionalProperties") is False:
                errs.append(f"{path}: additional property {key!r} not allowed")
            elif isinstance(schema.get("additionalProperties"), dict):
                errs.extend(lightweight_validate(val, schema["additionalProperties"], root, f"{path}.{key}"))

    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errs.append(f"{path}: array has {len(instance)} items < minItems({schema['minItems']})")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errs.append(f"{path}: array has {len(instance)} items > maxItems({schema['maxItems']})")
        if schema.get("uniqueItems"):
            seen: list[Any] = []
            for item in instance:
                if any(_json_equal(item, s) for s in seen):
                    errs.append(f"{path}: array items must be unique (uniqueItems)")
                    break
                seen.append(item)
        if "items" in schema:
            for i, item in enumerate(instance):
                errs.extend(lightweight_validate(item, schema["items"], root, f"{path}[{i}]"))

    return errs


def schema_errors(instance: Any, schema: dict[str, Any] | None = None) -> list[str]:
    """Structural validation errors (empty list means pass)."""
    schema = schema or load_schema()
    if HAVE_JSONSCHEMA:
        validator = jsonschema.Draft202012Validator(schema)
        out = []
        for e in validator.iter_errors(instance):
            loc = "$" + "".join(f"[{p!r}]" for p in e.absolute_path)
            out.append(f"{loc}: {e.message}")
        return out
    return lightweight_validate(instance, schema, schema, "$")


def validator_backend() -> str:
    return "jsonschema.Draft202012Validator" if HAVE_JSONSCHEMA else "builtin-lightweight-2020-12-subset"
