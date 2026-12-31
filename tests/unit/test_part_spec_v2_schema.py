"""Phase 2a: PartSpec v2.0 (image-to-CAD) JSON Schema draft + S13–S16 prototype semantics.

Scope (task #131-4 — draft only; v1 and ``ais/`` are NOT modified):
  1. ``docs/schema/part_spec.v2.schema.json`` is Draft 2020-12, every object
     closed (``additionalProperties: false``), and keeps every v1 closed branch
     / R1 / R2 / R3 constraint intact.
  2. ``docs/schema/examples/mounting_plate_from_image.v2.json`` is a positive
     v2 example (image input, evidence with normalized bboxes,
     ``source="image_estimate"`` with confidence/evidence_ref).
  3. Structural negatives for the new v2 fields.
  4. R1 (constraints[].id), R2 (axis whitelist), R3 (cylinder base holes)
     compatibility under the v2 schema + v1 semantic layer.
  5. Prototype semantic rules S13–S16 (implemented HERE as a draft; wiring them
     into ``ais/spec/`` is a separate 2a implementation step):
        S13  input_mode containing "image" requires non-empty evidence[]
        S14  source == "image_estimate" requires confidence (0..1) + evidence_ref
             (and evidence_ref must hit an existing evidence[].id)
        S15  critical + image_estimate + confirmed=false must have a linked
             open_questions(blocking=true, status=open) entry and BLOCKS codegen
        S16  evidence[].bbox_norm in [0,1] with x2 > x1 and y2 > y1
  6. Zero regression: the v1 example ``mounting_plate.v1.json`` still validates
     with zero errors under the untouched v1 schema + v1 semantic layer.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from ais.spec import validate_spec
from ais.spec.schema import DEFAULT_EXAMPLE_PATH, DEFAULT_SCHEMA_PATH, load_schema, schema_errors, validator_backend
from ais.spec.semantic import semantic_validate as v1_semantic_validate

REPO_ROOT = Path(__file__).resolve().parents[2]
V2_SCHEMA_PATH = REPO_ROOT / "docs" / "schema" / "part_spec.v2.schema.json"
V2_EXAMPLE_PATH = REPO_ROOT / "docs" / "schema" / "examples" / "mounting_plate_from_image.v2.json"

EPS = 1e-9


# ---------------------------------------------------------------------------
# Fixtures / mutation helpers
# ---------------------------------------------------------------------------
def _v2_schema() -> dict:
    return json.loads(V2_SCHEMA_PATH.read_text(encoding="utf-8"))


def _example() -> dict:
    return json.loads(V2_EXAMPLE_PATH.read_text(encoding="utf-8"))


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


def _pop_param(doc: dict, name: str, *keys: str) -> None:
    for p in doc["parameters"]:
        if p["name"] == name:
            for k in keys:
                p.pop(k, None)
            return
    raise KeyError(name)


def _set_constraint(doc: dict, cid: str, **kw) -> None:
    for c in doc["constraints"]:
        if c["id"] == cid:
            c.update(kw)
            return
    raise KeyError(cid)


def _set_evidence(doc: dict, eid: str, **kw) -> None:
    for e in doc["evidence"]:
        if e["id"] == eid:
            e.update(kw)
            return
    raise KeyError(eid)


def _feature(doc: dict, fid: str) -> dict:
    for f in doc["features"]:
        if f["id"] == fid:
            return f
    raise KeyError(fid)


def _add_question(doc: dict, **kw) -> None:
    q = {
        "id": "Q1",
        "target_kind": "parameter",
        "target_id": "corner_r",
        "question": "圆角半径是否为 R5？",
        "blocking": True,
        "status": "open",
    }
    q.update(kw)
    doc["open_questions"].append(q)


def _structural(doc: dict) -> list[str]:
    return schema_errors(doc, _v2_schema())


def _assert_structural_error(doc: dict, want: str | None = None) -> list[str]:
    errs = _structural(doc)
    assert errs, "expected a structural error but the document validated"
    if want and validator_backend() == "builtin-lightweight-2020-12-subset":
        assert any(want in e for e in errs), errs
    return errs


# ---------------------------------------------------------------------------
# Prototype v2 semantic layer (S13–S16) — reuses v1 S1–S12 via delegation
# ---------------------------------------------------------------------------
@dataclass
class V2Result:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocks_codegen: bool = False

    def add(self, rule: str, msg: str) -> None:
        self.errors.append(f"[{rule}] {msg}")
        self.blocks_codegen = True

    def warn(self, rule: str, msg: str) -> None:
        self.warnings.append(f"[{rule}] {msg}")

    def rules(self) -> list[str]:
        return [e.split("]", 1)[0].lstrip("[") for e in self.errors]

    def has(self, rule: str) -> bool:
        return rule in self.rules()


def v2_semantic_validate(doc: dict[str, Any]) -> V2Result:
    """Prototype: v1 semantic (S1–S12) + v2 rules S13–S16."""
    base = v1_semantic_validate(doc)
    res = V2Result(
        errors=[f"[{e.code}] {e.path}: {e.message}" for e in base.errors],
        warnings=[f"[{w.code}] {w.path}: {w.message}" for w in base.warnings],
        blocks_codegen=base.blocks_codegen,
    )

    input_mode = doc.get("input_mode")
    evidence = doc.get("evidence")
    ev_list = [e for e in evidence if isinstance(e, dict)] if isinstance(evidence, list) else []
    ev_ids = {e.get("id") for e in ev_list}
    questions = doc.get("open_questions", []) or []

    # S13: image input requires non-empty evidence[]
    if input_mode in ("image", "text_and_image"):
        if not isinstance(evidence, list) or len(evidence) == 0:
            res.add(
                "S13",
                f"input_mode={input_mode!r} requires a non-empty evidence[] list",
            )

    # S14: image_estimate requires confidence (0..1) + resolvable evidence_ref
    def _check_estimate_meta(kind: str, ident: Any, item: dict) -> None:
        conf = item.get("confidence")
        if (
            isinstance(conf, bool)
            or not isinstance(conf, (int, float))
            or not (0.0 - EPS <= float(conf) <= 1.0 + EPS)
        ):
            res.add(
                "S14",
                f"{kind} {ident!r}: source=image_estimate requires confidence (number in 0..1)",
            )
        ref = item.get("evidence_ref")
        if not isinstance(ref, str) or not ref:
            res.add(
                "S14",
                f"{kind} {ident!r}: source=image_estimate requires evidence_ref",
            )
        elif ref not in ev_ids:
            res.add(
                "S14",
                f"{kind} {ident!r}: evidence_ref {ref!r} does not resolve to any evidence[].id",
            )

    for p in doc.get("parameters", []) or []:
        if p.get("source") == "image_estimate":
            _check_estimate_meta("parameter", p.get("name"), p)
    for c in doc.get("constraints", []) or []:
        if c.get("source") == "image_estimate":
            _check_estimate_meta("constraint", c.get("id"), c)

    # S15: critical + unconfirmed image_estimate must be registered & blocks codegen
    for p in doc.get("parameters", []) or []:
        name = p.get("name")
        if (
            p.get("criticality") == "critical"
            and p.get("source") == "image_estimate"
            and p.get("confirmed") is not True
        ):
            linked = [
                q
                for q in questions
                if q.get("target_kind") == "parameter"
                and q.get("target_id") == name
                and q.get("blocking") is True
                and q.get("status") == "open"
            ]
            if not linked:
                res.add(
                    "S15",
                    f"parameter {name!r}: unconfirmed critical image_estimate has no linked "
                    "open_questions(blocking=true, status=open) entry",
                )
            else:
                res.blocks_codegen = True

    # S16: bbox_norm in [0,1] and x2 > x1, y2 > y1
    for i, e in enumerate(ev_list):
        bbox = e.get("bbox_norm")
        if bbox is None:
            continue
        eid = e.get("id", f"evidence[{i}]")
        coords = {}
        ok_numeric = True
        for k in ("x1", "y1", "x2", "y2"):
            v = bbox.get(k) if isinstance(bbox, dict) else None
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                res.add("S16", f"evidence {eid}: bbox_norm.{k} must be a number")
                ok_numeric = False
                continue
            coords[k] = float(v)
            if not (0.0 - EPS <= float(v) <= 1.0 + EPS):
                res.add("S16", f"evidence {eid}: bbox_norm.{k}={v} outside [0, 1]")
        if ok_numeric:
            if not coords["x2"] > coords["x1"]:
                res.add(
                    "S16",
                    f"evidence {eid}: bbox_norm requires x2 > x1 (got x1={coords['x1']}, x2={coords['x2']})",
                )
            if not coords["y2"] > coords["y1"]:
                res.add(
                    "S16",
                    f"evidence {eid}: bbox_norm requires y2 > y1 (got y1={coords['y1']}, y2={coords['y2']})",
                )

    return res


def _text_mode_variant() -> dict:
    """A pure-text v2 document (no evidence, no image_estimate) must stay valid."""
    d = _example()
    d["input_mode"] = "text"
    d.pop("evidence", None)
    for p in d["parameters"]:
        for k in ("confidence", "estimated", "evidence_ref", "estimate_note"):
            p.pop(k, None)
        p["source"] = "user"
        p["confirmed"] = True
    d["assumptions"][0]["source"] = "ai_default"
    return d


def _flange_v2() -> dict:
    """Cylinder/tube-base v2 document (R3 fixture: tube base + polar_array)."""

    def p(name, value, unit, lo, hi, desc):
        return {
            "name": name,
            "value": value,
            "unit": unit,
            "min": lo,
            "max": hi,
            "description": desc,
            "source": "user",
            "confirmed": True,
            "criticality": "critical",
        }

    d = _example()
    d["part_type"] = "flange"
    d["title"] = "图生圆形法兰（R3 兼容夹具）"
    d["summary"] = "Ø120×12 法兰，中心 Ø40 通孔，6×Ø10 螺栓孔均布在 Ø90 分度圆上"
    d["parameters"] = [
        p("outer_d", 120, "mm", 10, 500, "法兰外径"),
        p("thickness", 12, "mm", 1, 100, "法兰厚"),
        p("bore_d", 40, "mm", 1, 200, "中心通孔直径"),
        p("bolt_d", 10, "mm", 1, 30, "螺栓孔直径"),
        p("bolt_pcd", 90, "mm", 10, 400, "分度圆直径"),
        p("start_angle", 0, "deg", -360, 360, "首个螺栓孔起始角"),
    ]
    d["features"] = [
        {
            "id": "F1",
            "type": "tube",
            "params": {
                "outer_diameter": {"param": "outer_d"},
                "inner_diameter": {"param": "bore_d"},
                "height": {"param": "thickness"},
            },
        },
        {
            "id": "F2",
            "type": "through_hole",
            "params": {"diameter": {"param": "bolt_d"}},
            "positions": {
                "kind": "polar_array",
                "count": 6,
                "pcd_param": "bolt_pcd",
                "start_angle_param": "start_angle",
            },
        },
    ]
    d["assumptions"] = [
        {
            "id": "A2",
            "text": "未指定最小壁厚要求，采用默认 min_wall=1.0 mm（次要默认约束，留痕不阻塞）",
            "source": "ai_default",
            "affects": ["min_wall"],
        }
    ]
    d["open_questions"] = []
    return d


# ===========================================================================
# 1. Schema metadata + closedness + positive examples
# ===========================================================================
def test_v2_schema_file_loads_as_draft_2020_12():
    schema = _v2_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["$id"] == "urn:ai-design-studio:schema:part-spec:v2.0"
    assert schema["additionalProperties"] is False
    assert schema["properties"]["schema_version"]["const"] == "2.0"
    assert set(schema["properties"]["input_mode"]["enum"]) == {"text", "image", "text_and_image"}
    assert "evidence" in schema["properties"]
    for req in ("schema_version", "input_mode", "part_type", "title", "summary", "parameters", "constraints",
                "features", "assumptions", "open_questions"):
        assert req in schema["required"], req


def _walk_schema(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk_schema(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_schema(v)


def test_every_object_schema_is_closed_additional_properties_false():
    offenders = [
        n.get("description", "<no description>")[:40]
        for n in _walk_schema(_v2_schema())
        if n.get("type") == "object" and n.get("additionalProperties") is not False
    ]
    assert offenders == []


def test_v2_positive_example_passes_structural_and_semantic():
    doc = _example()
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.errors == [], r.errors
    assert r.blocks_codegen is False
    # the positive example really exercises the new v2 surface
    assert doc["input_mode"] == "image"
    assert len(doc["evidence"]) == 2
    sources = {p["source"] for p in doc["parameters"]}
    assert "image_estimate" in sources
    for p in doc["parameters"]:
        if p["source"] == "image_estimate":
            assert "confidence" in p and "evidence_ref" in p and p.get("estimated") is True


def test_v2_text_mode_document_without_evidence_is_valid():
    doc = _text_mode_variant()
    assert "evidence" not in doc
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.errors == [], r.errors
    assert r.blocks_codegen is False


def test_v2_minimal_evidence_item_without_bbox_or_note_is_valid():
    doc = _mut(
        _example(),
        lambda d: d.__setitem__(
            "evidence", [{"id": "E1", "image_id": "img_001", "view_type": "dimensioned_photo"}]
        ),
    )
    for p in doc["parameters"]:
        if p.get("evidence_ref") == "E2":
            p["evidence_ref"] = "E1"
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.errors == [], r.errors


# ===========================================================================
# 2. Structural negatives — new v2 fields
# ===========================================================================
def _set_bbox(**kw):
    def _f(d):
        _set_evidence(d, "E1", bbox_norm={**d["evidence"][0]["bbox_norm"], **kw})

    return _f


STRUCTURAL_NEGATIVES = [
    # ids/labels, mutator, optional builtin-backend substring
    ("schema_version 1.0 rejected", lambda d: d.update({"schema_version": "1.0"}), "must equal const"),
    ("schema_version numeric 2.0 rejected", lambda d: d.update({"schema_version": 2.0}), "must equal const"),
    ("missing input_mode rejected", lambda d: d.pop("input_mode"), "missing required field"),
    ("input_mode camera rejected", lambda d: d.update({"input_mode": "camera"}), "not in enum"),
    ("top-level extra field still rejected", lambda d: d.update({"units": "mm"}), "additional property"),
    ("evidence empty array rejected (minItems)", lambda d: d.update({"evidence": []}), "minItems"),
    ("evidence not array rejected", lambda d: d.update({"evidence": {"id": "E1"}}), "type should be"),
    ("evidence item extra field rejected", lambda d: _set_evidence(d, "E1", sha256="0" * 64), "additional property"),
    ("evidence item missing image_id rejected", lambda d: d["evidence"][0].pop("image_id"), "missing required field"),
    ("evidence item missing view_type rejected", lambda d: d["evidence"][0].pop("view_type"), "missing required field"),
    ("evidence item missing id rejected", lambda d: d["evidence"][0].pop("id"), "missing required field"),
    ("evidence item bad view_type rejected", lambda d: _set_evidence(d, "E1", view_type="drone"), "not in enum"),
    ("evidence id pattern E1234 rejected", lambda d: _set_evidence(d, "E1", id="E1234"), "pattern"),
    ("evidence id pattern img1 rejected", lambda d: _set_evidence(d, "E1", id="img1"), "pattern"),
    ("bbox missing y2 rejected", lambda d: d["evidence"][0]["bbox_norm"].pop("y2"), "missing required field"),
    ("bbox x1 = -0.01 rejected (minimum)", _set_bbox(x1=-0.01), "minimum"),
    ("bbox x2 = 1.2 rejected (maximum)", _set_bbox(x2=1.2), "maximum"),
    ("bbox y1 = 1.01 rejected (maximum)", _set_bbox(y1=1.01), "maximum"),
    ("bbox extra field rejected", lambda d: d["evidence"][0]["bbox_norm"].update({"x3": 0.5}), "additional property"),
    ("bbox coord string rejected", _set_bbox(x1="0.1"), "type should be"),
    ("parameter extra field rejected", lambda d: _set_param(d, "length", confidence_note="x"), "additional property"),
    ("parameter confidence > 1.0 rejected", lambda d: _set_param(d, "length", confidence=1.5), "maximum"),
    ("parameter confidence < 0.0 rejected", lambda d: _set_param(d, "length", confidence=-0.1), "minimum"),
    ("parameter confidence string rejected", lambda d: _set_param(d, "length", confidence="high"), "type should be"),
    ("parameter estimated non-bool rejected", lambda d: _set_param(d, "length", estimated="yes"), "type should be"),
    ("parameter source guess rejected", lambda d: _set_param(d, "length", source="vlm_guess"), "not in enum"),
    ("parameter evidence_ref bad pattern rejected", lambda d: _set_param(d, "length", evidence_ref="img1"), "pattern"),
    ("parameter estimate_note empty rejected", lambda d: _set_param(d, "length", estimate_note=""), "minLength"),
    ("image_estimate parameter without confidence rejected (if/then)",
     lambda d: _pop_param(d, "length", "confidence"), "missing required field"),
    ("image_estimate parameter without evidence_ref rejected (if/then)",
     lambda d: _pop_param(d, "length", "evidence_ref"), "missing required field"),
    ("image_estimate constraint without confidence rejected (if/then)",
     lambda d: _set_constraint(d, "min_wall", source="image_estimate", evidence_ref="E1"), "missing required field"),
    ("image_estimate constraint without evidence_ref rejected (if/then)",
     lambda d: _set_constraint(d, "min_wall", source="image_estimate", confidence=0.8), "missing required field"),
    ("constraint extra field rejected",
     lambda d: _set_constraint(d, "min_wall", confidence_note="x"), "additional property"),
    ("assumption source camera rejected", lambda d: d["assumptions"][0].update({"source": "camera"}), "not in enum"),
    ("open_question reason invalid rejected",
     lambda d: _add_question(d, reason="blurry"), "not in enum"),
    ("open_question extra field rejected",
     lambda d: _add_question(d, note="x"), "additional property"),
    ("missing evidence in image mode is semantic (S13), not structural",
     lambda d: None, None),
]


@pytest.mark.parametrize(
    "label,mutator,want",
    [c for c in STRUCTURAL_NEGATIVES if c[2] is not None],
    ids=[c[0] for c in STRUCTURAL_NEGATIVES if c[2] is not None],
)
def test_v2_structural_negatives(label, mutator, want):
    doc = _mut(_example(), mutator)
    _assert_structural_error(doc, want)


def test_v2_image_mode_missing_evidence_is_structural_ok_but_s13_rejects():
    doc = _mut(_example(), lambda d: d.pop("evidence"))
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.has("S13"), r.errors
    assert r.blocks_codegen is True


# ===========================================================================
# 3. R1 / R2 / R3 compatibility under v2
# ===========================================================================
V1_SHARED_DEFS = [
    "ParamName",
    "RefId",
    "ValueRef",
    "XYPoint",
    "CornersPositions",
    "PolarArrayPositions",
    "ExplicitXYPositions",
    "LinearArrayPositions",
    "HolePositions",
    "PositionSpec",
    "Axis",
    "FeatureId",
    "FeatureBox",
    "FeatureCylinder",
    "FeatureTube",
    "FeatureThroughHole",
    "FeatureCounterboredHole",
    "FeatureThroughSlot",
    "FeatureCornerFillet",
    "FeatureBoxArray",
    "Feature",
]


def test_v2_keeps_every_v1_feature_branch_definition_verbatim():
    v1 = load_schema()
    v2 = _v2_schema()
    for key in V1_SHARED_DEFS:
        assert key in v2["$defs"], f"v2 lost $defs/{key}"
        assert v2["$defs"][key] == v1["$defs"][key], f"$defs/{key} drifted from v1"


def test_r1_constraint_id_regex_enforced_in_v2():
    for bad in ("C1", "C2"):
        doc = _mut(_example(), lambda d, b=bad: _set_constraint(d, "min_wall", id=b))
        doc["assumptions"][1]["affects"] = [bad]
        _assert_structural_error(doc, "pattern")

    good = _mut(_example(), lambda d: _set_constraint(d, "min_wall", id="min_wall_main"))
    good["assumptions"][1]["affects"] = ["min_wall_main"]
    assert _structural(good) == []
    r = v2_semantic_validate(good)
    assert r.errors == [], r.errors


def test_r2_axis_whitelist_enforced_in_v2():
    # box + top-level axis -> oneOf matched 0
    bad_box = _mut(_example(), lambda d: _feature(d, "F1").update({"axis": "z"}))
    _assert_structural_error(bad_box, "oneOf")

    # corner_fillet + top-level axis -> oneOf matched 0
    bad_fillet = _mut(_example(), lambda d: _feature(d, "F3").update({"axis": "z"}))
    _assert_structural_error(bad_fillet, "oneOf")

    # box_array + top-level axis -> oneOf matched 0; positions.axis stays allowed
    arr = {
        "id": "F9",
        "type": "box_array",
        "params": {
            "length": {"literal": 40},
            "width": {"literal": 3},
            "height": {"literal": 15},
        },
        "positions": {"kind": "linear_array", "axis": "y", "count": 3, "pitch_param": "hole_inset", "centered": True},
    }
    ok_arr = _mut(_example(), lambda d: d["features"].append(copy.deepcopy(arr)))
    assert _structural(ok_arr) == []
    bad_arr = _mut(ok_arr, lambda d: _feature(d, "F9").update({"axis": "z"}))
    _assert_structural_error(bad_arr, "oneOf")

    # through_hole + axis=y is whitelisted -> valid structurally + semantically
    ok_hole = _mut(_example(), lambda d: _feature(d, "F2").update({"axis": "y"}))
    assert _structural(ok_hole) == []
    r = v2_semantic_validate(ok_hole)
    assert r.errors == [], r.errors


def test_r3_cylinder_base_rules_hold_under_v2():
    # positive: tube base with inner_diameter (center bore) + polar_array bolt circle
    flange = _flange_v2()
    assert _structural(flange) == []
    r = v2_semantic_validate(flange)
    assert r.errors == [], r.errors
    assert r.blocks_codegen is False

    # negative (a): center hole as through_hole + explicit_xy on a cylinder base
    bad = copy.deepcopy(flange)
    bad["features"][0] = {
        "id": "F1",
        "type": "cylinder",
        "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}},
    }
    bad["features"].insert(
        1,
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": "bore_d"}},
            "positions": {"kind": "explicit_xy", "points": [{"x": {"literal": 0}, "y": {"literal": 0}}]},
        },
    )
    assert _structural(bad) == []
    r_bad = v2_semantic_validate(bad)
    assert any("UNRESOLVED_VALUE" in e and "explicit_xy positions require a box base feature" in e for e in r_bad.errors), r_bad.errors

    # negative (b): corners positions on a cylinder base
    bad2 = copy.deepcopy(flange)
    bad2["features"][0] = {
        "id": "F1",
        "type": "cylinder",
        "params": {"diameter": {"param": "outer_d"}, "height": {"param": "thickness"}},
    }
    bad2["features"][1]["positions"] = {"kind": "corners", "inset_param": "bolt_pcd"}
    assert _structural(bad2) == []
    r_bad2 = v2_semantic_validate(bad2)
    assert any("UNRESOLVED_VALUE" in e and "corners positions require a box base feature" in e for e in r_bad2.errors), r_bad2.errors


# ===========================================================================
# 4. S13 — input_mode containing image requires non-empty evidence
# ===========================================================================
@pytest.mark.parametrize("mode", ["image", "text_and_image"])
def test_s13_requires_non_empty_evidence_for_image_modes(mode):
    base = _mut(_example(), lambda d: d.update({"input_mode": mode}))
    assert _structural(base) == []
    assert v2_semantic_validate(base).errors == []

    # evidence key removed -> S13
    missing = _mut(base, lambda d: d.pop("evidence"))
    assert _structural(missing) == []
    r_missing = v2_semantic_validate(missing)
    assert r_missing.has("S13"), r_missing.errors
    assert r_missing.blocks_codegen is True

    # evidence present but empty -> S13 (semantic; also minItems structurally)
    empty = copy.deepcopy(missing)
    empty["evidence"] = []
    _assert_structural_error(empty, "minItems")
    r_empty = v2_semantic_validate(empty)
    assert r_empty.has("S13"), r_empty.errors


def test_s13_text_mode_does_not_require_evidence():
    doc = _text_mode_variant()
    r = v2_semantic_validate(doc)
    assert not r.has("S13")
    assert r.errors == [], r.errors


# ===========================================================================
# 5. S14 — image_estimate requires confidence + evidence_ref
# ===========================================================================
def test_s14_positive_example_has_no_s14_errors():
    r = v2_semantic_validate(_example())
    assert not r.has("S14")


def test_s14_parameter_missing_confidence():
    doc = _mut(_example(), lambda d: _pop_param(d, "length", "confidence"))
    _assert_structural_error(doc, "missing required field")
    r = v2_semantic_validate(doc)
    assert r.has("S14"), r.errors
    assert any("confidence" in e for e in r.errors), r.errors
    assert r.blocks_codegen is True


def test_s14_parameter_missing_evidence_ref():
    doc = _mut(_example(), lambda d: _pop_param(d, "length", "evidence_ref"))
    _assert_structural_error(doc, "missing required field")
    r = v2_semantic_validate(doc)
    assert r.has("S14"), r.errors
    assert any("evidence_ref" in e for e in r.errors), r.errors


def test_s14_parameter_dangling_evidence_ref():
    doc = _mut(_example(), lambda d: _set_param(d, "length", evidence_ref="E9"))
    assert _structural(doc) == []  # structurally legal pattern, dangling semantically
    r = v2_semantic_validate(doc)
    assert r.has("S14"), r.errors
    assert any("E9" in e for e in r.errors), r.errors


def test_s14_confidence_out_of_range_flagged_structurally_and_semantically():
    hi = _mut(_example(), lambda d: _set_param(d, "length", confidence=1.5))
    _assert_structural_error(hi, "maximum")
    assert v2_semantic_validate(hi).has("S14")

    lo = _mut(_example(), lambda d: _set_param(d, "length", confidence=-0.1))
    _assert_structural_error(lo, "minimum")
    assert v2_semantic_validate(lo).has("S14")


@pytest.mark.parametrize("conf", [0.0, 1.0, 0.5])
def test_s14_confidence_boundaries_accepted(conf):
    doc = _mut(_example(), lambda d: _set_param(d, "length", confidence=conf))
    assert _structural(doc) == []
    assert not v2_semantic_validate(doc).has("S14")


def test_s14_constraint_image_estimate_rules():
    # valid image_estimate constraint
    good = _mut(
        _example(),
        lambda d: _set_constraint(
            d, "min_wall", source="image_estimate", confirmed=False, confidence=0.7, estimated=True,
            evidence_ref="E1", estimate_note="按图纸最小壁厚标注估算",
        ),
    )
    assert _structural(good) == []
    r_good = v2_semantic_validate(good)
    assert r_good.errors == [], r_good.errors

    # missing confidence
    no_conf = _mut(good, lambda d: d["constraints"][0].pop("confidence"))
    assert v2_semantic_validate(no_conf).has("S14")

    # missing evidence_ref
    no_ref = _mut(good, lambda d: d["constraints"][0].pop("evidence_ref"))
    assert v2_semantic_validate(no_ref).has("S14")

    # dangling evidence_ref
    dangling = _mut(good, lambda d: _set_constraint(d, "min_wall", evidence_ref="E7"))
    assert v2_semantic_validate(dangling).has("S14")


# ===========================================================================
# 6. S15 — critical + unconfirmed image_estimate must register & block codegen
# ===========================================================================
def _unconfirm_critical(d: dict) -> None:
    _set_param(d, "corner_r", criticality="critical", confirmed=False)


def test_s15_critical_unconfirmed_image_estimate_without_question_is_error():
    doc = _mut(_example(), _unconfirm_critical)
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.has("S15"), r.errors
    assert r.blocks_codegen is True


def test_s15_critical_unconfirmed_image_estimate_with_blocking_question_blocks_only():
    doc = _mut(_example(), _unconfirm_critical)
    _add_question(doc, target_id="corner_r", blocking=True, status="open", reason="ambiguous")
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.errors == [], r.errors
    assert r.blocks_codegen is True


def test_s15_confirmed_critical_image_estimate_does_not_block():
    doc = _mut(_example(), lambda d: _set_param(d, "corner_r", criticality="critical", confirmed=True))
    r = v2_semantic_validate(doc)
    assert not r.has("S15")
    assert r.errors == [], r.errors
    assert r.blocks_codegen is False


def test_s15_non_blocking_or_resolved_question_does_not_satisfy_gate():
    doc = _mut(_example(), _unconfirm_critical)
    _add_question(doc, target_id="corner_r", blocking=False, status="open")
    r = v2_semantic_validate(doc)
    assert r.has("S15"), r.errors

    doc2 = _mut(_example(), _unconfirm_critical)
    _add_question(doc2, target_id="corner_r", blocking=True, status="resolved")
    assert _structural(doc2) == []
    r2 = v2_semantic_validate(doc2)
    assert r2.has("S15"), r2.errors
    # v1 S11 still enforced: resolved question but parameter still confirmed=false
    assert any(e.startswith("[CONFIRMATION_INCONSISTENT]") for e in r2.errors), r2.errors


def test_s15_question_for_other_parameter_does_not_satisfy_gate():
    doc = _mut(_example(), _unconfirm_critical)
    _add_question(doc, target_id="thickness", blocking=True, status="open")
    r = v2_semantic_validate(doc)
    assert r.has("S15"), r.errors


def test_s15_secondary_unconfirmed_image_estimate_is_non_blocking():
    # positive example: corner_r is secondary, image_estimate, confirmed=false
    r = v2_semantic_validate(_example())
    assert not r.has("S15")
    assert r.blocks_codegen is False


def test_v1_s10_ai_default_gate_still_active_in_v2():
    doc = _mut(_example(), lambda d: _set_param(d, "length", source="ai_default", confirmed=False))
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert any("MISSING_OPEN_QUESTION" in e for e in r.errors), r.errors

    blocked = copy.deepcopy(doc)
    _add_question(blocked, target_id="length", blocking=True, status="open")
    r2 = v2_semantic_validate(blocked)
    assert r2.errors == [], r2.errors
    assert r2.blocks_codegen is True

    # v1 S11: ai_default must not be confirmed=true
    inconsistent = _mut(_example(), lambda d: _set_param(d, "length", source="ai_default", confirmed=True))
    r3 = v2_semantic_validate(inconsistent)
    assert any("CONFIRMATION_INCONSISTENT" in e for e in r3.errors), r3.errors


# ===========================================================================
# 7. S16 — bbox_norm in [0,1] and x2 > x1, y2 > y1
# ===========================================================================
def test_s16_positive_example_bboxes_are_valid():
    r = v2_semantic_validate(_example())
    assert not r.has("S16")


@pytest.mark.parametrize(
    "label,bbox",
    [
        ("x2 == x1", {"x1": 0.4, "y1": 0.2, "x2": 0.4, "y2": 0.8}),
        ("x2 < x1", {"x1": 0.6, "y1": 0.2, "x2": 0.4, "y2": 0.8}),
        ("y2 == y1", {"x1": 0.1, "y1": 0.5, "x2": 0.9, "y2": 0.5}),
        ("y2 < y1", {"x1": 0.1, "y1": 0.7, "x2": 0.9, "y2": 0.3}),
    ],
)
def test_s16_bbox_ordering_violations_are_structural_ok_but_s16_rejects(label, bbox):
    doc = _mut(_example(), lambda d: _set_evidence(d, "E1", bbox_norm=bbox))
    assert _structural(doc) == []  # ordering is semantic, not structural
    r = v2_semantic_validate(doc)
    assert r.has("S16"), (label, r.errors)
    assert r.blocks_codegen is True


@pytest.mark.parametrize(
    "label,bbox,bad_key",
    [
        ("x1 negative", {"x1": -0.01, "y1": 0.1, "x2": 0.5, "y2": 0.5}, "x1"),
        ("y1 negative", {"x1": 0.1, "y1": -0.2, "x2": 0.5, "y2": 0.5}, "y1"),
        ("x2 above 1", {"x1": 0.1, "y1": 0.1, "x2": 1.2, "y2": 0.5}, "x2"),
        ("y2 above 1", {"x1": 0.1, "y1": 0.1, "x2": 0.5, "y2": 1.01}, "y2"),
    ],
)
def test_s16_bbox_range_violations_flagged_structurally_and_semantically(label, bbox, bad_key):
    doc = _mut(_example(), lambda d: _set_evidence(d, "E1", bbox_norm=bbox))
    errs = _assert_structural_error(doc)
    assert errs
    r = v2_semantic_validate(doc)
    assert r.has("S16"), (label, r.errors)
    assert any(bad_key in e for e in r.errors), r.errors


def test_s16_full_frame_bbox_is_valid():
    doc = _mut(_example(), lambda d: _set_evidence(d, "E2", bbox_norm={"x1": 0, "y1": 0, "x2": 1, "y2": 1}))
    assert _structural(doc) == []
    assert not v2_semantic_validate(doc).has("S16")


def test_s16_second_evidence_item_is_checked_too():
    doc = _mut(_example(), lambda d: _set_evidence(d, "E2", bbox_norm={"x1": 0.9, "y1": 0.1, "x2": 0.2, "y2": 0.9}))
    assert _structural(doc) == []
    r = v2_semantic_validate(doc)
    assert r.has("S16"), r.errors
    assert any("E2" in e for e in r.errors), r.errors


# ===========================================================================
# 8. v1 zero-regression + version isolation
# ===========================================================================
def test_v1_schema_untouched_and_v1_example_still_zero_regression():
    v1_schema = load_schema()
    assert v1_schema["$id"] == "urn:ai-design-studio:schema:part-spec:v1.0"
    assert v1_schema["properties"]["schema_version"]["const"] == "1.0"
    assert "input_mode" not in v1_schema["properties"]
    assert "image_estimate" not in v1_schema["$defs"]["Parameter"]["properties"]["source"]["enum"]

    v1_example = json.loads(DEFAULT_EXAMPLE_PATH.read_text(encoding="utf-8"))
    assert DEFAULT_SCHEMA_PATH.name == "part_spec.v1.schema.json"
    assert schema_errors(v1_example) == []
    structural, sem = validate_spec(v1_example)
    assert structural == []
    assert sem.ok, [str(e) for e in sem.errors]
    assert sem.blocks_codegen is False


def test_v1_example_is_rejected_by_v2_schema_version_gate():
    v1_example = json.loads(DEFAULT_EXAMPLE_PATH.read_text(encoding="utf-8"))
    errs = _structural(v1_example)
    assert errs
    assert any("schema_version" in e or "input_mode" in e for e in errs), errs


def test_v2_example_is_rejected_by_v1_schema():
    v2_example = _example()
    v1_schema = load_schema()
    errs = schema_errors(v2_example, v1_schema)
    assert errs
    assert any("schema_version" in e for e in errs), errs
    assert any("input_mode" in e or "evidence" in e for e in errs), errs
