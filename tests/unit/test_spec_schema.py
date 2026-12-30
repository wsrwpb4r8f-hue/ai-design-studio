"""M0: PartSpec v1.0 structural validation (JSON Schema Draft 2020-12) tests."""

from __future__ import annotations

import copy
import json

import pytest
from conftest import load_spec

from ais.spec import schema as spec_schema
from ais.spec.schema import HAVE_JSONSCHEMA, load_schema, schema_errors, validator_backend


def _mut(base: dict, fn) -> dict:
    d = copy.deepcopy(base)
    fn(d)
    return d


def _set_param(doc: dict, name: str, **kw) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            p.update(kw)
            return
    raise KeyError(name)


def _feature(doc: dict, fid: str) -> dict:
    for f in doc["features"]:
        if f["id"] == fid:
            return f
    raise KeyError(fid)


def test_schema_file_loads_as_draft_2020_12():
    schema = load_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:ai-design-studio:schema:part-spec:v1.0"
    assert schema["additionalProperties"] is False
    if HAVE_JSONSCHEMA:
        import jsonschema  # type: ignore

        v = jsonschema.Draft202012Validator(schema)
        assert v.is_valid(json.loads(open(spec_schema.DEFAULT_SCHEMA_PATH, encoding="utf-8").read()))
    else:
        # Honest note: jsonschema is not installed in this sandbox (approval-gated install).
        assert validator_backend() == "builtin-lightweight-2020-12-subset"


@pytest.mark.parametrize("part", ["P01", "P02", "P03"])
def test_reference_parts_pass_structural_validation(part):
    assert schema_errors(load_spec(part)) == []


def test_positive_example_matches_docs_example():
    ex = json.loads(open(spec_schema.DEFAULT_EXAMPLE, encoding="utf-8").read())
    assert ex == load_spec("P01")
    assert schema_errors(ex) == []


SCHEMA_NEGATIVES = [
    ("top-level extra field (units)", lambda d: d.update({"units": "mm"}), "additional property"),
    ("parameter unit not mm|deg", lambda d: _set_param(d, "length", unit="cm"), "not in enum"),
    ("missing confirmed", lambda d: d["parameters"][0].pop("confirmed"), "missing required field"),
    ("missing unit", lambda d: d["parameters"][0].pop("unit"), "missing required field"),
    ("missing criticality", lambda d: d["parameters"][0].pop("criticality"), "missing required field"),
    ("features.params as string list", lambda d: _feature(d, "F2").update({"params": ["hole_d"]}), "oneOf"),
    ("positions as free string", lambda d: _feature(d, "F2").update({"positions": "corners@hole_inset"}), "oneOf"),
    ("ValueRef extra field", lambda d: _feature(d, "F2")["params"].update({"diameter": {"param": "hole_d", "x": 1}}), "oneOf"),
    ("ValueRef bare number rejected", lambda d: _feature(d, "F2")["params"].update({"diameter": 6}), "oneOf"),
    ("min_wall unit=ratio rejected (if/then)", lambda d: d["constraints"][0].update({"unit": "ratio"}), "must equal const"),
    ("constraint missing confirmed", lambda d: d["constraints"][0].pop("confirmed"), "missing required field"),
    ("unknown feature type", lambda d: d["features"].append({"id": "F9", "type": "cone", "params": {}}), "oneOf"),
    ("bad feature id pattern", lambda d: _feature(d, "F2").update({"id": "X2"}), "oneOf"),
    ("missing open_questions", lambda d: d.pop("open_questions"), "missing required field"),
    ("hook must be object not bool", lambda d: _set_param(d, "length", confirmed="yes"), "type should be boolean"),
]


@pytest.mark.parametrize("label,mut,want", SCHEMA_NEGATIVES, ids=[c[0] for c in SCHEMA_NEGATIVES])
def test_structural_negatives_rejected(label, mut, want):
    errs = schema_errors(_mut(load_spec("P01"), mut))
    assert errs, f"{label} should be rejected"
    assert any(want in e for e in errs), f"{label}: got {errs[:3]}"
