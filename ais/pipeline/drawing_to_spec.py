"""CAD L3 end-to-end mapping: drawing dimensions/parameters -> features -> PartSpec v2 -> v1.

This module is the **generic, deterministic L3 mapper** between a drawing-reading
prediction (``spec.parameters`` + ``claimed_dims`` as produced by the VLM eval
fixture) and a buildable :class:`PartSpec` v1.0 document:

    parameters + dimensions (+ optional part_description)
        -> geometry-family classification (semantic only)
        -> enriched PartSpec v2 (features[] with ``derived: true`` + ``derivation``)
        -> readiness gate (``ready`` + verbatim ``open_questions`` list[str])
        -> downgraded PartSpec v1.0 (strict schema, suitable for validate_spec
           + build123d sandbox build)

Hard rules (from Pachat #326/#327/#328):

* **No image_id / filename / magic-number matching.**  The pure core
  :func:`map_dimensions_and_parameters` does not even accept an ``image_id``;
  classification relies strictly on parameter-name semantics, dimension kinds,
  counts and optional ``part_description`` domain terms.  Values are only
  compared against *geometric formulas* (e.g. ``length/4``, ``3*length/4``),
  never against remembered drawing numbers.
* **Honest derived provenance.**  Every derived coordinate, offset or remainder
  (corner hole centres, bolt-pattern angles, shaft 3rd segment, bushing body
  length, counterbore hole coordinates, ...) is tagged ``derived: true`` with a
  non-empty ``derivation`` formula string and listed in ``derived_items``.
* **Strict uniqueness gate.**  If the placement / count / remainder cannot be
  justified as uniquely determined (ambiguous bare numbers, unclear hole face
  ownership on a multi-view bracket, unspecified open/closed enclosure, unbound
  bridge-block cutout/coordinates, ambiguous heat-sink fin spacing), the mapper
  returns ``ready=false`` with concrete, actionable ``open_questions`` instead
  of forcing a guess.
* **Enriched v2 is an L3 superset.**  It extends PartSpec v2.0 with top-level
  ``geometry_family`` / ``ready`` / ``open_questions`` (list[str]) /
  ``derived_items`` and per-feature ``derived`` / ``derivation`` provenance.
  Because the strict v2 JSON Schema sets ``additionalProperties: false``, the
  enriched document is validated by this module's own gate and is intentionally
  NOT passed to ``validate_v2_spec``.  :func:`downgrade_enriched_v2_to_v1`
  strips the enrichment and emits a strict v1.0 PartSpec that must pass the
  untouched ``ais.spec.validate_spec``.

Supported geometry families: ``plate``, ``flange`` / ``disk``, ``shaft``,
``bushing``, ``heat_sink`` (only if uniquely determined), ``counterbore_plate``.
Ambiguous families (``bracket``, ``enclosure``, ``bridge_block``, ``unknown``)
never become ``ready=true``.

Zero LLM calls, zero network, zero ground-truth peeking.
"""

from __future__ import annotations

import copy
import math
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

__all__ = [
    "DrawingToSpecResult",
    "SUPPORTED_FAMILIES",
    "map_dimensions_and_parameters",
    "map_prediction_record",
    "downgrade_enriched_v2_to_v1",
]

SUPPORTED_FAMILIES: tuple[str, ...] = (
    "plate",
    "flange",
    "disk",
    "shaft",
    "bushing",
    "heat_sink",
    "counterbore_plate",
)
_READY_FAMILIES = frozenset(SUPPORTED_FAMILIES)
# Families that stay ready=false by default and can only become ready after an
# explicit, documented user clarification (see ais/pipeline/clarification_session.py).
CLARIFIABLE_FAMILIES: tuple[str, ...] = ("bracket", "enclosure", "bridge_block")
_CLARIFIABLE = frozenset(CLARIFIABLE_FAMILIES)
_CLAR_MARKER_PREFIX = "clar:"
_V1_FEATURE_TYPES = frozenset(
    {"box", "cylinder", "tube", "through_hole", "counterbored_hole", "through_slot", "corner_fillet", "box_array"}
)


def _clar_markers(desc: str | None) -> dict[str, str]:
    """Parse ``| clar:k=v;k2=v2`` clarification markers appended to part_description.

    The markers are a machine-readable record of explicit user answers (only
    ever written by clarification_session.py after the user answered the exact
    verbatim open_question).  They never appear in an un-clarified drawing.
    """
    out: dict[str, str] = {}
    for seg in str(desc or "").split("|"):
        seg = seg.strip()
        if not seg.lower().startswith(_CLAR_MARKER_PREFIX):
            continue
        for tok in seg[len(_CLAR_MARKER_PREFIX):].split(";"):
            if "=" in tok:
                k, v = tok.split("=", 1)
                k, v = k.strip(), v.strip()
                if k:
                    out[k] = v
    return out

_COUNT_ROLES = frozenset({"bolt_count", "fin_count", "hole_count"})
_DEG_ROLES = frozenset({"start_angle"})

_PARAM_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_DIM_TOL = 1e-6

_UNIT_TO_MM = {
    "mm": 1.0,
    "millimeter": 1.0,
    "millimetre": 1.0,
    "millimeters": 1.0,
    "millimetres": 1.0,
    "毫米": 1.0,
    "cm": 10.0,
    "centimeter": 10.0,
    "centimetre": 10.0,
    "厘米": 10.0,
    "m": 1000.0,
    "meter": 1000.0,
    "metre": 1000.0,
    "米": 1000.0,
    "in": 25.4,
    "inch": 25.4,
    "inches": 25.4,
    "英寸": 25.4,
    "um": 0.001,
    "µm": 0.001,
    "μm": 0.001,
    "micrometer": 0.001,
}


# ---------------------------------------------------------------------------
# Result type
# ---------------------------------------------------------------------------
@dataclass
class DrawingToSpecResult:
    """Result of the L3 mapping for one drawing-reading prediction."""

    geometry_family: str
    ready: bool
    open_questions: list[str]
    spec_v2: dict[str, Any]
    spec_v1: dict[str, Any] | None
    derived_items: list[dict[str, Any]] = field(default_factory=list)

    @property
    def derived_count(self) -> int:
        return len(self.derived_items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "geometry_family": self.geometry_family,
            "ready": self.ready,
            "open_questions": list(self.open_questions),
            "derived_items": [copy.deepcopy(d) for d in self.derived_items],
            "spec_v2": copy.deepcopy(self.spec_v2),
            "spec_v1": copy.deepcopy(self.spec_v1),
        }


# ---------------------------------------------------------------------------
# Small numeric helpers
# ---------------------------------------------------------------------------
def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _fmt(v: Any) -> str:
    """Compact deterministic number text (100 -> '100', 6.6 -> '6.6')."""
    if isinstance(v, bool) or v is None:
        return str(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.4f}".rstrip("0").rstrip(".")


def _clean_num(v: float) -> int | float:
    f = float(v)
    if abs(f - round(f)) < 1e-9:
        return int(round(f))
    return round(f, 6)


def _v_bounds(value: float, unit: str) -> tuple[float, float]:
    v = float(value)
    if unit == "deg":
        return -360.0, 360.0
    if unit == "count":
        return 1.0, 1000.0
    hi = max(v * 10.0, v + 100.0, 10.0)
    return 0.0, float(round(hi, 6))


def _safe_name(name: str, existing: set[str] | None = None) -> str:
    n = (name or "").strip().lower()
    n = re.sub(r"[^a-z0-9_]", "_", n)
    if not n or not n[0].isalpha():
        n = "p_" + n
    n = n[:32]
    if existing:
        base = n
        i = 2
        while n in existing:
            suffix = f"_{i}"
            n = base[: 32 - len(suffix)] + suffix
            i += 1
    return n


# ---------------------------------------------------------------------------
# Normalisation of raw prediction pieces
# ---------------------------------------------------------------------------
def _normalize_parameters(parameters: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in parameters or []:
        if not isinstance(p, Mapping):
            continue
        name = str(p.get("name") or "").strip().lower()
        if not name:
            continue
        val = p.get("value_mm") if _is_num(p.get("value_mm")) else p.get("value")
        if not _is_num(val):
            continue
        unit = str(p.get("unit") or "mm").strip().lower() or "mm"
        conf = p.get("confidence")
        src = str(p.get("source") or "image_estimate").strip().lower()
        out.append(
            {
                "raw_name": name,
                "value": float(val),
                "unit": unit,
                "confidence": float(conf) if _is_num(conf) else None,
                "evidence_ref": p.get("evidence_ref") if isinstance(p.get("evidence_ref"), str) else None,
                "source": "user_clarification" if src == "user_clarification" else "image_estimate",
                "note": str(p.get("clarification_note") or "")[:200],
                "description": str(p.get("description") or "")[:200],
            }
        )
    # Canonical order: name.  Input order is never allowed to matter.
    out.sort(key=lambda r: r["raw_name"])
    return out


def _dim_value_mm(d: Mapping[str, Any]) -> float | None:
    if _is_num(d.get("value_mm")):
        return float(d["value_mm"])
    if _is_num(d.get("value")):
        v = float(d["value"])
        unit = str(d.get("unit") or "mm").strip().lower()
        if unit == "deg":
            return None
        return v * _UNIT_TO_MM.get(unit, 1.0)
    return None


def _normalize_dimensions(dimensions: Sequence[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for d in dimensions or []:
        if not isinstance(d, Mapping):
            continue
        v = _dim_value_mm(d)
        if v is None:
            continue
        try:
            count = int(d.get("count") if d.get("count") is not None else 1)
        except (TypeError, ValueError):
            count = 1
        out.append(
            {
                "label": str(d.get("label") if d.get("label") is not None else ""),
                "value_mm": float(v),
                "kind": str(d.get("kind") or "unknown").strip().lower() or "unknown",
                "count": max(1, count),
            }
        )
    # Canonical order: kind, value, count, label.  Input order is never allowed to matter.
    out.sort(key=lambda r: (r["kind"], round(r["value_mm"], 6), r["count"], r["label"]))
    return out


# ---------------------------------------------------------------------------
# Evidence remapping (never used for classification; provenance only)
# ---------------------------------------------------------------------------
def _build_evidence(
    raw_evidence: Sequence[Mapping[str, Any]] | None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Return (v2-style evidence list with E-ids, raw_id -> E-id map).

    Evidence image ids are provenance passthrough only — they never take part in
    classification, readiness, features or open_questions.
    """
    items: list[dict[str, Any]] = []
    id_map: dict[str, str] = {}
    for i, ev in enumerate(raw_evidence or []):
        if not isinstance(ev, Mapping):
            continue
        new_id = f"E{i + 1}"
        raw_id = ev.get("id")
        if isinstance(raw_id, str) and raw_id:
            id_map[raw_id] = new_id
        text = ev.get("text")
        note = text if isinstance(text, str) and text else (ev.get("note") if isinstance(ev.get("note"), str) else "")
        if not note:
            note = "dimension_text"
        image_id = ev.get("image_id") if isinstance(ev.get("image_id"), str) and ev.get("image_id") else "unlabelled"
        items.append(
            {
                "id": new_id,
                "image_id": str(image_id),
                "view_type": "dimensioned_photo",
                "note": str(note)[:300],
            }
        )
    if not items:
        items.append(
            {
                "id": "E1",
                "image_id": "unlabelled",
                "view_type": "dimensioned_photo",
                "note": "drawing dimensions (dimension_text)",
            }
        )
    return items, id_map


# ---------------------------------------------------------------------------
# Parameter role semantics (the ONLY classification signal, with dimension kinds)
# ---------------------------------------------------------------------------
def _role_for_param(name: str) -> str:
    """Map a parameter name to a geometric role purely by domain semantics."""
    n = (name or "").strip().lower()

    # clarification-only roles (only supplied by clarification_session.py as
    # source=user_clarification; never present in an un-clarified drawing)
    if n == "plate_thickness":
        return "plate_thickness"
    if n == "base_thickness":
        return "base_thickness"
    if n == "bottom_thickness":
        return "bottom_thickness"
    if n == "top_thickness":
        return "top_thickness"
    if n == "upper_hole_z":
        return "upper_hole_z"
    if n == "upper_hole_y1":
        return "upper_hole_y1"
    if n == "upper_hole_y2":
        return "upper_hole_y2"
    if n == "fin_gap":
        return "fin_gap"
    if n == "cutout_x":
        return "cutout_x"
    if n == "cutout_y":
        return "cutout_y"

    # spot-face / counterbore
    if "counterbore" in n or "cbore" in n or "spotface" in n:
        return "counterbore_depth" if "depth" in n else "counterbore_d"

    # cut-out / slot / recess / pocket (bridge block domain terms)
    if any(tok in n for tok in ("cutout", "cut_out", "slot", "notch", "pocket", "recess")):
        if "width" in n:
            return "cutout_width"
        if "length" in n:
            return "cutout_length"
        return "cutout_size"

    # heat-sink fins
    if "fin" in n:
        if "spacing" in n or "pitch" in n:
            return "fin_pitch"
        if "count" in n or "qty" in n or "number" in n:
            return "fin_count"
        if "height" in n:
            return "fin_height"
        if "thick" in n or "width" in n:
            return "fin_thickness"
        if "length" in n:
            return "fin_length"
        return "fin_other"

    # enclosure wall
    if "wall" in n:
        return "wall_thickness"

    # stepped shaft segment lengths
    if "step" in n and ("length" in n or "len" in n):
        if "left" in n:
            return "left_step_length"
        if "right" in n:
            return "right_step_length"
        return "center_step_length"

    # bolt circle / polar pattern
    if "pitch_circle" in n or "pcd" in n:
        return "pcd"
    if "bolt" in n or ("hole" in n and ("count" in n or "qty" in n or "number" in n)):
        if "count" in n or "qty" in n or "number" in n:
            return "bolt_count"
        if "diameter" in n or "dia" in n or n.endswith("_d"):
            return "bolt_d"
        return "bolt_other"

    # flange (bushing / flange disk)
    if "flange" in n:
        return "flange_thickness" if "thick" in n else "flange_d"

    # corner radius / fillet
    if ("corner" in n and ("radius" in n or n.endswith("_r") or n == "corner_r")) or (
        "fillet" in n and "radius" in n
    ):
        return "corner_radius"

    # bore / inner diameter
    if "center_hole" in n or "center_bore" in n:
        return "inner_d"
    if "inner" in n or "bore" in n:
        return "inner_d"

    # outer diameter / body outer diameter
    if "outer" in n or n.startswith("od") or "body_d" in n or "body_diameter" in n:
        return "outer_d"

    # shaft diameters
    if "center_diameter" in n or "centre_diameter" in n or "middle_d" in n or "center_d" in n:
        return "center_d"
    if "end_diameter" in n or "end_d" in n:
        return "end_d"

    # explicit hole coordinate parameters
    if "hole" in n:
        tail = n.rsplit("_", 1)[-1]
        head = n.rsplit("_", 1)[0] if "_" in n else ""
        if tail in ("x1", "x") or head in ("hole_x1", "hole_x"):
            return "hole_x1"
        if tail == "x2" or head == "hole_x2":
            return "hole_x2"
        if tail in ("y", "y1") or head in ("hole_y", "hole_y1"):
            return "hole_y"
        if tail == "y2" or head == "hole_y2":
            return "hole_y2"
        if "offset" in n or "inset" in n or "distance" in n or "edge" in n:
            return "hole_offset"
        if "diameter" in n or "dia" in n or n.endswith("_d"):
            return "hole_d"

    # count of holes (generic)
    if "hole_count" in n or (n.endswith("_count") and "hole" in n):
        return "hole_count"

    # axial overall dimensions
    if n in ("total_height",) or "height_overall" in n or "overall_height" in n or n == "height":
        return "height"
    if "base_height" in n:
        return "base_height"
    if n in ("total_length",) or "full_length" in n or "total_span" in n:
        return "total_length"
    if "length_overall" in n or "overall_length" in n:
        return "length"

    if "thick" in n:
        return "thickness"
    if "length" in n or n.endswith("_len"):
        return "length"
    if "width" in n:
        return "width"
    return "unknown"


def _classify(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], desc: str) -> str:
    d = (desc or "").lower()
    r = set(roles)
    if {"fin_pitch", "fin_thickness", "fin_length", "fin_height", "fin_count", "fin_other"} & r or any(
        t in d for t in ("heat sink", "heat_sink", "heatsink", "散热")
    ):
        return "heat_sink"
    if {"counterbore_d", "counterbore_depth"} & r or "counterbore" in d or "沉孔" in d:
        return "counterbore_plate"
    if {"cutout_size", "cutout_width", "cutout_length"} & r or "bridge" in d or "桥接" in d:
        return "bridge_block"
    if "wall_thickness" in r or "enclosure" in d or "外壳" in d or "壳体" in d:
        return "enclosure"
    if "flange_d" in r and "inner_d" in r and "outer_d" in r:
        return "bushing"
    if "pcd" in r or "bolt_d" in r or "bolt_count" in r:
        if "bolt_d" in r or "bolt_count" in r:
            return "flange"
        return "disk"
    if {"left_step_length", "center_step_length", "right_step_length", "center_d", "end_d"} & r:
        return "shaft"
    # clarified L-bracket: base_thickness + plate_thickness + overall length/width + hole_d
    if {"base_thickness", "plate_thickness", "length", "width"} <= r:
        return "bracket"
    if {"length", "width", "thickness", "hole_d"} <= r:
        if "hole_offset" in r:
            return "plate"
        n_thickness_dims = sum(1 for x in dims if x["kind"] == "thickness")
        if n_thickness_dims >= 2:
            return "bracket"
        return "plate"
    return "unknown"


# ---------------------------------------------------------------------------
# Dimension accounting (1:1 multiset match)
# ---------------------------------------------------------------------------
def _account_dimensions(
    dims: Sequence[Mapping[str, Any]], known_linear: Sequence[float], tol: float = _DIM_TOL
) -> list[dict[str, Any]]:
    """Consume each claimed dimension against the known linear values 1:1.

    Every dimension annotation read off the drawing must be accounted for by
    either a named parameter value or an explicit derived value.  Returns the
    list of unbound dimensions in canonical order.
    """
    pool = sorted(float(v) for v in known_linear if _is_num(v))
    used = [False] * len(pool)
    unbound: list[dict[str, Any]] = []
    for d in sorted(dims, key=lambda x: (round(x["value_mm"], 6), x["kind"], x["count"], x["label"])):
        v = float(d["value_mm"])
        hit = -1
        for i, cand in enumerate(pool):
            if not used[i] and abs(cand - v) <= tol:
                hit = i
                break
        if hit >= 0:
            used[hit] = True
        else:
            unbound.append(d)
    return unbound


def _format_unbound(dims: Sequence[Mapping[str, Any]]) -> str:
    def _lab(d: Mapping[str, Any]) -> str:
        t = _fmt(d["value_mm"])
        if d["kind"] not in ("length", "unknown", "other"):
            t += f"({d['kind']})"
        return t

    parts = [_lab(d) for d in sorted(dims, key=lambda x: (x["value_mm"], x["kind"], x["count"]))]
    counts: dict[float, int] = {}
    for d in dims:
        counts[round(float(d["value_mm"]), 6)] = counts.get(round(float(d["value_mm"]), 6), 0) + 1
    dup = sorted(v for v, c in counts.items() if c > 1)
    dup_txt = ""
    if dup:
        dup_txt = "（含重复裸尺寸：" + "、".join(f"{_fmt(v)}×{counts[v]}" for v in dup) + "）"
    return "、".join(parts) + dup_txt


def _dim_counts_for(dims: Sequence[Mapping[str, Any]], value: float, kinds: Sequence[str] | None = None) -> list[int]:
    out = []
    for d in dims:
        if abs(float(d["value_mm"]) - float(value)) <= _DIM_TOL:
            if kinds is None or d["kind"] in kinds:
                out.append(int(d["count"]))
    return sorted(out)


# ---------------------------------------------------------------------------
# Draft accumulator
# ---------------------------------------------------------------------------
class _Draft:
    def __init__(self, family: str, part_type: str, title: str):
        self.family = family
        self.part_type = part_type
        self.title = title
        self.summary = ""
        self.params: list[dict[str, Any]] = []
        self.features: list[dict[str, Any]] = []
        self.derived: list[dict[str, Any]] = []
        self.questions: list[str] = []
        self.known_linear: list[float] = []
        self.used_params: set[str] = set()
        self.count_metadata: list[dict[str, Any]] = []
        self.clarified: bool = False

    # -- params ------------------------------------------------------------
    def add_direct(
        self,
        raw: Mapping[str, Any],
        *,
        description: str,
        criticality: str = "critical",
        name: str | None = None,
        unit: str | None = None,
    ) -> dict[str, Any]:
        pname = _safe_name(name or str(raw["raw_name"]), {p["name"] for p in self.params})
        u = unit or ("mm" if str(raw.get("unit", "mm")).lower() not in ("deg",) else "deg")
        val = float(raw["value"])
        lo, hi = _v_bounds(val, u)
        conf = raw.get("confidence")
        is_user = str(raw.get("source") or "") == "user_clarification"
        note = str(raw.get("note") or "").strip()
        if is_user:
            provenance = "user_clarification"
            provenance_label = "人工确认 (user_clarification)"
        else:
            provenance = "drawing"
            provenance_label = "图纸提取 (drawing)"
        d = {
            "name": pname,
            "value": _clean_num(val),
            "unit": u,
            "min": lo,
            "max": hi,
            "description": (description or str(raw.get("description") or pname))[:200],
            "source": "user_clarification" if is_user else "image_estimate",
            "confirmed": True if is_user else False,
            "criticality": criticality,
            "confidence": 1.0 if is_user else (float(conf) if conf is not None else 0.9),
            "estimated": (not is_user),
            "provenance": provenance,
            "provenance_label": provenance_label,
            "evidence_ref": raw.get("evidence_ref") or "E1",
            "estimate_note": (
                f"user clarification: {note or description}"[:200]
                if is_user
                else f"drawing read: {raw['raw_name']}={_fmt(val)} {u}"
            ),
            "derived": False,
        }
        if is_user and note:
            d["clarification_note"] = note
        self.params.append(d)
        self.used_params.add(str(raw["raw_name"]))
        return d

    def add_derived_param(
        self,
        name: str,
        value: float,
        unit: str,
        description: str,
        derivation: str,
        *,
        criticality: str = "critical",
    ) -> dict[str, Any]:
        pname = _safe_name(name, {p["name"] for p in self.params})
        val = float(value)
        lo, hi = _v_bounds(val, unit)
        d = {
            "name": pname,
            "value": _clean_num(val),
            "unit": unit,
            "min": lo,
            "max": hi,
            "description": description[:200],
            "source": "ai_default",
            "confirmed": False,
            "criticality": criticality,
            "derived": True,
            "derivation": derivation,
            "provenance": "derived",
            "provenance_label": "推导 (derived, 见 derivation)",
        }
        self.params.append(d)
        return d

    # -- derived items -------------------------------------------------------
    def add_derived_item(
        self,
        target: str,
        field_name: str,
        value: Any,
        unit: str,
        derivation: str,
    ) -> dict[str, Any]:
        did = f"D{len(self.derived) + 1}"
        item = {
            "id": did,
            "target": target,
            "field": field_name,
            "value": value,
            "unit": unit,
            "derived": True,
            "derivation": derivation,
        }
        self.derived.append(item)
        return item

    def question(self, text: str) -> None:
        if text not in self.questions:
            self.questions.append(text)


# ---------------------------------------------------------------------------
# Family mappers
# ---------------------------------------------------------------------------
def _map_plate(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]]) -> _Draft:
    draft = _Draft("plate", "mounting_plate", "矩形安装板")
    L = roles.get("length")
    W = roles.get("width")
    T = roles.get("thickness")
    HD = roles.get("hole_d")
    HO = roles.get("hole_offset")
    CR = roles.get("corner_radius")
    missing = []
    if not L:
        missing.append("length（板长）")
    if not W:
        missing.append("width（板宽）")
    if not T:
        missing.append("thickness（板厚）")
    if not HD:
        missing.append("hole_diameter（通孔直径）")
    if not HO:
        missing.append("hole_offset（孔心距相邻两边的距离）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法唯一确定矩形板与角孔布置。")
        return draft

    Lv, Wv, Tv, HDv, HOv = float(L["value"]), float(W["value"]), float(T["value"]), float(HD["value"]), float(HO["value"])

    # hole count must be read as 4 (symmetric corner pattern) from dimension multiplicity or hole_count param
    counts = _dim_counts_for(dims, HDv, kinds=("diameter",))
    hc_param = roles.get("hole_count")
    if hc_param is not None:
        cnt = int(round(float(hc_param["value"])))
        draft.used_params.add(str(hc_param["raw_name"]))
    elif counts:
        cnt = counts[0]
        if len(set(counts)) > 1:
            draft.question(f"Ø{_fmt(HDv)} 标注重数不一致：{sorted(set(counts))}，无法确认角孔数量。")
    else:
        cnt = None
        draft.question(
            f"缺少孔数标注：Ø{_fmt(HDv)} 没有 multiplicity（如 '4×Ø{_fmt(HDv)}'），无法确认是否为 4 个对称角孔。"
        )
    if cnt is not None and cnt != 4:
        draft.question(f"孔数 count={cnt} ≠ 4：与「四角对称角孔」布置不符，无法唯一确定孔位。")

    if HOv - HDv / 2.0 < -_DIM_TOL:
        draft.question(f"hole_offset={_fmt(HOv)} < hole_diameter/2={_fmt(HDv / 2)}：角孔超出板边。")
    if 2 * HOv + HDv > min(Lv, Wv) + _DIM_TOL:
        draft.question(
            f"2·hole_offset + hole_diameter = {_fmt(2 * HOv + HDv)} > min(length,width)={_fmt(min(Lv, Wv))}：角孔相互重叠或越界。"
        )
    if CR is not None:
        CRv = float(CR["value"])
        if CRv < 0 or CRv > min(Lv, Wv) / 2.0 + _DIM_TOL:
            draft.question(f"corner_radius={_fmt(CRv)} 超出 [0, min(length,width)/2={_fmt(min(Lv, Wv) / 2)}]。")

    pL = draft.add_direct(L, description="板长 X")
    pW = draft.add_direct(W, description="板宽 Y")
    pT = draft.add_direct(T, description="板厚 Z")
    pHD = draft.add_direct(HD, description="四角通孔直径")
    pHO = draft.add_direct(HO, description="孔中心距相邻两边的距离")
    pCR = draft.add_direct(CR, description="四角竖直棱圆角半径", criticality="secondary") if CR is not None else None

    # derived corner hole coordinates
    xc = Lv / 2.0 - HOv
    yc = Wv / 2.0 - HOv
    corners = [
        [_clean_num(HOv), _clean_num(HOv)],
        [_clean_num(Lv - HOv), _clean_num(HOv)],
        [_clean_num(HOv), _clean_num(Wv - HOv)],
        [_clean_num(Lv - HOv), _clean_num(Wv - HOv)],
    ]
    centred = [
        [_clean_num(-xc), _clean_num(-yc)],
        [_clean_num(xc), _clean_num(-yc)],
        [_clean_num(-xc), _clean_num(yc)],
        [_clean_num(xc), _clean_num(yc)],
    ]
    corners_txt = "(" + "), (".join(f"{_fmt(p[0])}, {_fmt(p[1])}" for p in corners) + ")"
    deriv = (
        f"x = ±(length/2 - hole_offset) = ±({_fmt(Lv)}/2 - {_fmt(HOv)}) = ±{_fmt(xc)} mm; "
        f"y = ±(width/2 - hole_offset) = ±({_fmt(Wv)}/2 - {_fmt(HOv)}) = ±{_fmt(yc)} mm (centred frame); "
        f"bbox-min-corner frame: (hole_offset, hole_offset), (length-hole_offset, hole_offset), "
        f"(hole_offset, width-hole_offset), (length-hole_offset, width-hole_offset) = {corners_txt}; "
        f"count = {cnt} from dimension multiplicity '4×Ø{_fmt(HDv)}'"
    )
    d1 = draft.add_derived_item("F2", "hole_centres_xy_corner_frame_mm", corners, "mm", deriv)
    draft.add_derived_item(
        "F2",
        "hole_centres_xy_centred_mm",
        centred,
        "mm",
        f"centred coordinates = (±(length/2 - hole_offset), ±(width/2 - hole_offset)) = (±{_fmt(xc)}, ±{_fmt(yc)}) mm",
    )

    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pT["name"]},
            },
            "derived": False,
        }
    )
    draft.features.append(
        {
            "id": "F2",
            "type": "through_hole",
            "params": {"diameter": {"param": pHD["name"]}},
            "positions": {"kind": "corners", "inset_param": pHO["name"]},
            "count": cnt,
            "count_source": f"dimension multiplicity '4×Ø{_fmt(HDv)}' (count={cnt})",
            "derived": True,
            "derivation": deriv,
            "derived_coordinates": {
                "frame": "bbox_min_corner",
                "unit": "mm",
                "points_xy": corners,
                "centred_xy": centred,
                "derived": True,
                "derivation": deriv,
                "item_id": d1["id"],
            },
        }
    )
    if pCR is not None and float(CR["value"]) > 0:
        draft.features.append(
            {
                "id": "F3",
                "type": "corner_fillet",
                "params": {"radius": {"param": pCR["name"]}},
                "derived": False,
            }
        )

    fillet_txt = f"，四角 R{_fmt(CR['value'])} 圆角" if (CR is not None and float(CR["value"]) > 0) else ""
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Tv)} mm 矩形板，四角 4×Ø{_fmt(HDv)} 通孔"
        f"（孔心距相邻两边 {_fmt(HOv)} mm，孔位由 length/width/hole_offset 推导{fillet_txt}）"
    )
    return draft


def _map_flange_disk(
    roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], family: str
) -> _Draft:
    if family == "disk":
        draft = _Draft("disk", "disk", "带中心孔与均布通孔的圆盘")
        hole_desc = "均布通孔直径"
    else:
        draft = _Draft("flange", "flange", "圆形法兰")
        hole_desc = "螺栓孔直径"
    OD = roles.get("outer_d")
    bore = roles.get("inner_d")
    BD = roles.get("bolt_d") or roles.get("hole_d")
    PCD = roles.get("pcd")
    T = roles.get("thickness")
    BC = roles.get("bolt_count")
    missing = []
    if not OD:
        missing.append("outer_diameter（外径）")
    if not bore:
        missing.append("inner_diameter / center_hole_diameter（中心孔直径）")
    if not BD:
        missing.append("bolt_hole_diameter / hole_diameter（均布孔直径）")
    if not PCD:
        missing.append("pitch_circle_diameter（分度圆直径 PCD）")
    if not T:
        missing.append("thickness（厚度）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法唯一确定圆形件与均布孔。")
        return draft

    ODv, borev, BDv, PCDv, Tv = (
        float(OD["value"]),
        float(bore["value"]),
        float(BD["value"]),
        float(PCD["value"]),
        float(T["value"]),
    )
    # hole count: named count parameter and/or dimension multiplicity must agree
    dim_counts = _dim_counts_for(dims, BDv, kinds=("diameter",))
    cnt: int | None = None
    count_sources = []
    if BC is not None:
        cnt = int(round(float(BC["value"])))
        draft.used_params.add(str(BC["raw_name"]))
        count_sources.append(f"parameter {BC['raw_name']}={cnt}")
    if dim_counts:
        if len(set(dim_counts)) > 1:
            draft.question(f"Ø{_fmt(BDv)} 标注重数不一致：{sorted(set(dim_counts))}。")
        dc = dim_counts[0]
        count_sources.append(f"dimension multiplicity count={dc}")
        if cnt is not None and cnt != dc:
            draft.question(f"孔数不一致：参数 {BC['raw_name']}={cnt} 与标注重数 {dc} 冲突，无法唯一确定孔数。")
        if cnt is None:
            cnt = dc
    if cnt is None or cnt < 1:
        draft.question("均布孔数量未给出：缺少 bolt_hole_count / 标注重数，无法确定孔数。")
        cnt = 1
    if cnt > 360:
        draft.question(f"均布孔数量 {cnt} 超出极坐标阵列上限 360。")

    if borev >= ODv - _DIM_TOL:
        draft.question(f"中心孔直径 {_fmt(borev)} ≥ 外径 {_fmt(ODv)}。")
    if PCDv + BDv > ODv + _DIM_TOL:
        draft.question(f"PCD + 孔直径 = {_fmt(PCDv + BDv)} > 外径 {_fmt(ODv)}：螺栓孔超出外圆。")
    if PCDv - BDv < borev - _DIM_TOL:
        draft.question(f"PCD - 孔直径 = {_fmt(PCDv - BDv)} < 中心孔 {_fmt(borev)}：螺栓孔侵入中心孔。")
    if cnt >= 2:
        chord = PCDv * abs(math.sin(math.pi / cnt))
        if chord < BDv - _DIM_TOL:
            draft.question(f"相邻均布孔弦距 {_fmt(chord)} < 孔径 {_fmt(BDv)}：孔相互重叠。")

    pOD = draft.add_direct(OD, description="外径")
    pBore = draft.add_direct(bore, description="中心通孔直径")
    pBD = draft.add_direct(BD, description=hole_desc)
    pPCD = draft.add_direct(PCD, description="均布孔分度圆直径 (PCD)")
    pT = draft.add_direct(T, description="厚度")

    start = roles.get("start_angle")
    if start is not None:
        pStart = draft.add_direct(start, description="首个均布孔起始角（0° 为 +x）", unit="deg")
        start_val = float(start["value"])
        start_derivation = None
    else:
        start_val = 0.0
        start_derivation = (
            "start_angle = 0° (+x axis): 均布圆周孔没有角度基准标注，按极坐标阵列 (polar_array) 约定"
            "首孔位于 +x 轴；相邻孔角距 360°/count"
        )
        pStart = draft.add_derived_param(
            "start_angle", start_val, "deg", "首个均布孔起始角（推导，0° 为 +x）", start_derivation
        )

    step = 360.0 / float(cnt) if cnt else 0.0
    angles = [_clean_num((start_val + k * step) % 360.0) for k in range(cnt)]
    radius = PCDv / 2.0
    centres = [
        [_clean_num(round(radius * math.cos(math.radians(a)), 6)), _clean_num(round(radius * math.sin(math.radians(a)), 6))]
        for a in angles
    ]
    angles_deriv = (
        f"angle_k = start_angle + k·360°/count = {_fmt(start_val)}° + k·{_fmt(step)}° for k=0..{cnt - 1}"
        + (" (start_angle = 0° derived: no angular datum dimensioned -> polar array convention +x)" if start_derivation else "")
    )
    d_angle = draft.add_derived_item("F2", "bolt_hole_angles_deg", angles, "deg", angles_deriv)
    draft.add_derived_item(
        "F2",
        "bolt_circle_radius_mm",
        _clean_num(radius),
        "mm",
        f"r = pitch_circle_diameter / 2 = {_fmt(PCDv)} / 2 = {_fmt(radius)} mm",
    )
    draft.add_derived_item(
        "F2",
        "bolt_hole_centres_xy_mm",
        centres,
        "mm",
        f"centre_k = (r·cos(angle_k), r·sin(angle_k)) with r = pitch_circle_diameter/2 = {_fmt(radius)} mm, "
        f"angle_k = start_angle + k·360°/count",
    )

    draft.features.append(
        {
            "id": "F1",
            "type": "tube",
            "params": {
                "outer_diameter": {"param": pOD["name"]},
                "inner_diameter": {"param": pBore["name"]},
                "height": {"param": pT["name"]},
            },
            "axis": "z",
            "derived": False,
        }
    )
    draft.features.append(
        {
            "id": "F2",
            "type": "through_hole",
            "params": {"diameter": {"param": pBD["name"]}},
            "positions": {
                "kind": "polar_array",
                "count": int(cnt),
                "pcd_param": pPCD["name"],
                "start_angle_param": pStart["name"],
            },
            "axis": "z",
            "derived": True,
            "derivation": angles_deriv,
            "derived_coordinates": {
                "units": "deg/mm",
                "angles_deg": angles,
                "centres_xy_mm": centres,
                "derived": True,
                "derivation": angles_deriv,
                "item_id": d_angle["id"],
            },
            "count_sources": count_sources,
        }
    )
    kind_txt = "螺栓孔" if family == "flange" else "均布通孔"
    draft.summary = (
        f"Ø{_fmt(ODv)}×{_fmt(Tv)} mm {'法兰' if family == 'flange' else '圆盘'}，中心通孔 Ø{_fmt(borev)}，"
        f"{cnt}×Ø{_fmt(BDv)} {kind_txt}均布在 Ø{_fmt(PCDv)} 分度圆上（首孔 0° 由极坐标阵列约定推导）"
    )
    return draft


def _map_shaft(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]]) -> _Draft:
    draft = _Draft("shaft", "shaft", "阶梯轴")
    TL = roles.get("total_length")
    CL = roles.get("center_step_length")
    LL = roles.get("left_step_length")
    RL = roles.get("right_step_length")
    CD = roles.get("center_d")
    ED = roles.get("end_d")
    missing = []
    if not TL:
        missing.append("total_length（总长）")
    if not CL:
        missing.append("center_step_length（中段长）")
    if not CD:
        missing.append("center_diameter / middle_d（中段直径）")
    if not ED:
        missing.append("end_diameters / end_d（端部直径）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法唯一确定阶梯轴。")
        return draft

    TLv, CLv, CDv, EDv = float(TL["value"]), float(CL["value"]), float(CD["value"]), float(ED["value"])

    # end diameter must cover both ends (2×Ø...) or be declared plural ("end_diameters")
    end_counts = _dim_counts_for(dims, EDv, kinds=("diameter",))
    plural_name = str(ED["raw_name"]).endswith("s")
    if end_counts:
        if len(set(end_counts)) > 1:
            draft.question(f"Ø{_fmt(EDv)} 标注重数不一致：{sorted(set(end_counts))}。")
        if end_counts[0] != 2:
            draft.question(
                f"端部直径标注为 {end_counts[0]}×Ø{_fmt(EDv)}：阶梯轴有 2 个端部，需明确另一端直径（是否同为 Ø{_fmt(EDv)}）。"
            )
    elif not plural_name:
        draft.question(f"端部直径只有单值 Ø{_fmt(EDv)}，未说明另一端端部直径（标注应为 2×Ø{_fmt(EDv)}）。")

    # left / centre / right segment lengths: the missing end is a total-length remainder
    LLv: float | None = None
    RLv: float | None = None
    left_derivation: str | None = None
    right_derivation: str | None = None
    if LL is not None and RL is None:
        LLv = float(LL["value"])
        RLv = TLv - LLv - CLv
        right_derivation = (
            f"right_step_length = total_length - left_step_length - center_step_length = "
            f"{_fmt(TLv)} - {_fmt(LLv)} - {_fmt(CLv)} = {_fmt(RLv)} mm"
        )
    elif RL is not None and LL is None:
        RLv = float(RL["value"])
        LLv = TLv - RLv - CLv
        left_derivation = (
            f"left_step_length = total_length - right_step_length - center_step_length = "
            f"{_fmt(TLv)} - {_fmt(RLv)} - {_fmt(CLv)} = {_fmt(LLv)} mm"
        )
    elif LL is not None and RL is not None:
        LLv, RLv = float(LL["value"]), float(RL["value"])
        if abs(TLv - LLv - CLv - RLv) > _DIM_TOL:
            draft.question(
                f"段长不闭合：total_length={_fmt(TLv)} ≠ left_step_length+center_step_length+right_step_length="
                f"{_fmt(LLv + CLv + RLv)}。"
            )
    else:
        # Neither end step length is given: symmetric ends would be an ASSUMPTION, not a remainder.
        half = (TLv - CLv) / 2.0
        draft.question(
            f"两端台阶长度均未标注：仅有 total_length={_fmt(TLv)} 与 center_step_length={_fmt(CLv)}。"
            f"若假设两端对称则各为 (total_length - center_step_length)/2 = {_fmt(half)} mm，"
            f"但对称性未被图纸/参数说明，不能唯一确定。"
        )
    if CLv >= TLv:
        draft.question(f"center_step_length={_fmt(CLv)} ≥ total_length={_fmt(TLv)}。")
    if LLv is not None and LLv <= _DIM_TOL:
        draft.question(f"左端台阶长度 left_step_length={_fmt(LLv)} ≤ 0，几何不成立。")
    if RLv is not None and RLv <= _DIM_TOL:
        draft.question(f"右端台阶长度 right_step_length={_fmt(RLv)} ≤ 0，几何不成立。")

    if LLv is None or RLv is None:
        # Neither end step length is bound: keep the read parameters for accounting,
        # but do not fabricate segment placement.
        draft.add_direct(TL, description="阶梯轴总长（沿 X）")
        draft.add_direct(CL, description="中段长度（沿 X）")
        draft.add_direct(CD, description="中段直径")
        draft.add_direct(ED, description="两端直径")
        draft.summary = f"总长 {_fmt(TLv)} mm 阶梯轴：两端台阶长度未标注，无法唯一确定（not ready）"
        return draft

    pTL = draft.add_direct(TL, description="阶梯轴总长（沿 X）")
    pCL = draft.add_direct(CL, description="中段长度（沿 X）")
    pCD = draft.add_direct(CD, description="中段直径")
    pED = draft.add_direct(ED, description="两端直径")
    if LL is not None:
        pLL = draft.add_direct(LL, description="左端台阶长度（沿 X）")
    else:
        pLL = draft.add_derived_param(
            "left_step_length", LLv, "mm", "左端台阶长度（由总长余量推导）", left_derivation or ""
        )
    if RL is not None:
        pRL = draft.add_direct(RL, description="右端台阶长度（沿 X）")
    else:
        pRL = draft.add_derived_param(
            "right_step_length", RLv, "mm", "右端台阶长度（由总长余量推导）", right_derivation or ""
        )

    if right_derivation:
        draft.add_derived_item("F3", "right_step_length_mm", _clean_num(RLv), "mm", right_derivation)
    if left_derivation:
        draft.add_derived_item("F1", "left_step_length_mm", _clean_num(LLv), "mm", left_derivation)
    spans = [
        [0, _clean_num(LLv)],
        [_clean_num(LLv), _clean_num(LLv + CLv)],
        [_clean_num(TLv - RLv), _clean_num(TLv)],
    ]
    draft.add_derived_item(
        "F1,F2,F3",
        "segment_spans_x_mm",
        spans,
        "mm",
        "x-spans from the left end: left=[0, left_step_length], "
        "center=[left_step_length, left_step_length+center_step_length], "
        "right=[total_length-right_step_length, total_length] = "
        f"[0,{_fmt(LLv)}], [{_fmt(LLv)},{_fmt(LLv + CLv)}], [{_fmt(TLv - RLv)},{_fmt(TLv)}] mm",
    )
    equal_ends = abs(LLv - RLv) <= _DIM_TOL
    sym_txt = (
        f"left_step_length ({_fmt(LLv)}) == right_step_length ({_fmt(RLv)}) → both end segments have equal length "
        f"(remainder arithmetic, no symmetry assumption); end diameter Ø{_fmt(EDv)} covers both ends"
        if equal_ends
        else f"left_step_length ({_fmt(LLv)}) ≠ right_step_length ({_fmt(RLv)}): asymmetric shaft "
        f"(derived by remainder arithmetic, no symmetry assumption); end diameter Ø{_fmt(EDv)} covers both ends"
    )
    draft.add_derived_item("F1,F3", "end_segment_symmetry", bool(equal_ends), "bool", sym_txt)

    # features: F1 left, F2 centre, F3 right (coaxial, axis x)
    f1: dict[str, Any] = {
        "id": "F1",
        "type": "cylinder",
        "axis": "x",
        "params": {"diameter": {"param": pED["name"]}, "height": {"param": pLL["name"]}},
        "derived": bool(left_derivation),
        "placement": {"x_start": 0, "x_end": _clean_num(LLv), "derived": bool(left_derivation)},
    }
    if left_derivation:
        f1["derivation"] = left_derivation
        f1["placement"]["derivation"] = left_derivation
    draft.features.append(f1)
    draft.features.append(
        {
            "id": "F2",
            "type": "cylinder",
            "axis": "x",
            "params": {"diameter": {"param": pCD["name"]}, "height": {"param": pCL["name"]}},
            "derived": True,
            "derivation": (
                f"centre segment axial offset derived from the left step: x = left_step_length .. "
                f"left_step_length + center_step_length = {_fmt(LLv)}..{_fmt(LLv + CLv)} mm"
            ),
            "placement": {
                "x_start": _clean_num(LLv),
                "x_end": _clean_num(LLv + CLv),
                "derived": True,
                "derivation": f"x_start = left_step_length = {_fmt(LLv)}; x_end = left_step_length + center_step_length = {_fmt(LLv + CLv)}",
            },
        }
    )
    r3 = right_derivation or f"right_step_length = {_fmt(RLv)} mm given directly"
    draft.features.append(
        {
            "id": "F3",
            "type": "cylinder",
            "axis": "x",
            "params": {"diameter": {"param": pED["name"]}, "height": {"param": pRL["name"]}},
            "derived": True,
            "derivation": (
                f"{r3}; placed at x = total_length - right_step_length .. total_length = "
                f"{_fmt(TLv - RLv)}..{_fmt(TLv)} mm"
            ),
            "placement": {
                "x_start": _clean_num(TLv - RLv),
                "x_end": _clean_num(TLv),
                "derived": True,
                "derivation": f"x_start = total_length - right_step_length = {_fmt(TLv - RLv)}; x_end = total_length = {_fmt(TLv)}",
            },
        }
    )
    draft.summary = (
        f"总长 {_fmt(TLv)} mm 阶梯轴：中段 Ø{_fmt(CDv)}×{_fmt(CLv)} mm，左端 Ø{_fmt(EDv)}×{_fmt(LLv)} mm"
        + (f"，右端 Ø{_fmt(EDv)}×{_fmt(RLv)} mm（余量推导）" if right_derivation else f"，右端 Ø{_fmt(EDv)}×{_fmt(RLv)} mm")
    )
    return draft


def _map_bushing(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]]) -> _Draft:
    draft = _Draft("bushing", "bushing", "法兰轴套")
    FD = roles.get("flange_d")
    FT = roles.get("flange_thickness")
    OD = roles.get("outer_d")
    bore = roles.get("inner_d")
    TH = roles.get("height") or roles.get("total_length")
    missing = []
    if not FD:
        missing.append("flange_diameter（法兰外径）")
    if not FT:
        missing.append("flange_thickness（法兰厚度）")
    if not OD:
        missing.append("outer_diameter / body_diameter（管身外径）")
    if not bore:
        missing.append("inner_diameter / bore_diameter（中心通孔直径）")
    if not TH:
        missing.append("total_height / total_length（总高）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法唯一确定法兰轴套。")
        return draft

    FDv, FTv, ODv, borev, THv = (
        float(FD["value"]),
        float(FT["value"]),
        float(OD["value"]),
        float(bore["value"]),
        float(TH["value"]),
    )
    body_len = THv - FTv
    if body_len <= _DIM_TOL:
        draft.question(f"total_height={_fmt(THv)} ≤ flange_thickness={_fmt(FTv)}：无法得到正长度的管身。")
    if borev >= ODv - _DIM_TOL:
        draft.question(f"inner_diameter={_fmt(borev)} ≥ 管身外径={_fmt(ODv)}。")
    if FDv < ODv - _DIM_TOL:
        draft.question(f"法兰外径 {_fmt(FDv)} < 管身外径 {_fmt(ODv)}：法兰几何不成立。")
    if borev >= FDv - _DIM_TOL:
        draft.question(f"inner_diameter={_fmt(borev)} ≥ 法兰外径={_fmt(FDv)}。")

    pFD = draft.add_direct(FD, description="法兰外径")
    pFT = draft.add_direct(FT, description="法兰厚度")
    pOD = draft.add_direct(OD, description="管身外径")
    pBore = draft.add_direct(bore, description="中心通孔直径")
    pTH = draft.add_direct(TH, description="从底面算总高（含法兰）")

    bl_deriv = (
        f"body_length = total_height - flange_thickness = {_fmt(THv)} - {_fmt(FTv)} = {_fmt(body_len)} mm"
    )
    pBL = draft.add_derived_param("body_length", body_len, "mm", "管身长度（总高减去法兰厚度）", bl_deriv)
    d_bl = draft.add_derived_item("F2", "body_length_mm", _clean_num(body_len), "mm", bl_deriv)
    draft.add_derived_item(
        "F1,F2",
        "axial_spans_z_mm",
        {"flange": [0, _clean_num(FTv)], "body": [_clean_num(FTv), _clean_num(THv)]},
        "mm",
        f"flange placed at one end z=[0, flange_thickness]=[0,{_fmt(FTv)}]; "
        f"body z=[flange_thickness, total_height]=[{_fmt(FTv)},{_fmt(THv)}] "
        f"(body_length = total_height - flange_thickness = {_fmt(body_len)} mm)",
    )
    draft.add_derived_item(
        "F2",
        "bore_through_length_mm",
        _clean_num(THv),
        "mm",
        f"inner_diameter is a through bore across flange+body: bore_length = total_height = {_fmt(THv)} mm",
    )

    draft.features.append(
        {
            "id": "F1",
            "type": "cylinder",
            "params": {"diameter": {"param": pFD["name"]}, "height": {"param": pFT["name"]}},
            "axis": "z",
            "derived": True,
            "derivation": f"flange axial placement: z = 0 .. flange_thickness = 0..{_fmt(FTv)} mm (one end of the coaxial stack)",
            "placement": {"z_start": 0, "z_end": _clean_num(FTv), "derived": True, "derivation": "z_start=0, z_end=flange_thickness"},
        }
    )
    draft.features.append(
        {
            "id": "F2",
            "type": "tube",
            "params": {
                "outer_diameter": {"param": pOD["name"]},
                "inner_diameter": {"param": pBore["name"]},
                "height": {"param": pBL["name"]},
            },
            "axis": "z",
            "derived": True,
            "derivation": (
                f"body_length = total_height - flange_thickness = {_fmt(THv)} - {_fmt(FTv)} = {_fmt(body_len)} mm; "
                f"body z = flange_thickness .. total_height = {_fmt(FTv)}..{_fmt(THv)} mm"
            ),
            "placement": {
                "z_start": _clean_num(FTv),
                "z_end": _clean_num(THv),
                "derived": True,
                "derivation": f"z_start = flange_thickness = {_fmt(FTv)}; z_end = total_height = {_fmt(THv)}",
                "item_id": d_bl["id"],
            },
        }
    )
    draft.summary = (
        f"管身 Ø{_fmt(ODv)} mm、总高 {_fmt(THv)} mm（从底面算）；一端法兰 Ø{_fmt(FDv)}×{_fmt(FTv)} mm；"
        f"中心 Ø{_fmt(borev)} 通孔贯穿全件；管身长 = total_height - flange_thickness = {_fmt(body_len)} mm（推导）"
    )
    return draft


def _map_counterbore_plate(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]]) -> _Draft:
    draft = _Draft("counterbore_plate", "counterbored_plate", "带沉孔连接板")
    L = roles.get("length")
    W = roles.get("width")
    T = roles.get("thickness")
    HD = roles.get("hole_d")
    CBD = roles.get("counterbore_d")
    CBDEP = roles.get("counterbore_depth")
    missing = []
    if not L:
        missing.append("length（板长）")
    if not W:
        missing.append("width（板宽）")
    if not T:
        missing.append("thickness（板厚）")
    if not HD:
        missing.append("hole_diameter / hole_dia（通孔直径）")
    if not CBD:
        missing.append("counterbore_diameter / counterbore_dia（沉孔直径）")
    if not CBDEP:
        missing.append("counterbore_depth（沉孔深度）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法唯一确定沉孔板。")
        return draft

    Lv, Wv, Tv, HDv, CBDv, CBDEPv = (
        float(L["value"]),
        float(W["value"]),
        float(T["value"]),
        float(HD["value"]),
        float(CBD["value"]),
        float(CBDEP["value"]),
    )
    counts = _dim_counts_for(dims, HDv, kinds=("diameter",))
    if not counts:
        draft.question(f"通孔数量未从标注 multiplicity 读出（缺少如 '2×Ø{_fmt(HDv)}' 的孔数标注）。")
        n_holes = None
    else:
        if len(set(counts)) > 1:
            draft.question(f"Ø{_fmt(HDv)} 标注重数不一致：{sorted(set(counts))}。")
        n_holes = counts[0]

    if CBDv <= HDv + _DIM_TOL:
        draft.question(f"counterbore_diameter={_fmt(CBDv)} ≤ hole_diameter={_fmt(HDv)}：沉孔应大于通孔。")
    if CBDEPv <= 0 or CBDEPv >= Tv - _DIM_TOL:
        draft.question(f"counterbore_depth={_fmt(CBDEPv)} 必须在 (0, thickness={_fmt(Tv)}) 内。")

    pL = draft.add_direct(L, description="板长 X")
    pW = draft.add_direct(W, description="板宽 Y")
    pT = draft.add_direct(T, description="板厚 Z")
    pHD = draft.add_direct(HD, description="通孔直径")
    pCBD = draft.add_direct(CBD, description="沉孔直径")
    pCBDEP = draft.add_direct(CBDEP, description="沉孔深度（自上表面）")

    # hole positions: explicit params OR a verifiable symmetric quarter-span layout
    hx1, hx2, hy = roles.get("hole_x1"), roles.get("hole_x2"), roles.get("hole_y")
    x1 = x2 = y = None
    coords_deriv = ""
    if hx1 is not None and hx2 is not None and hy is not None:
        x1, x2, y = float(hx1["value"]), float(hx2["value"]), float(hy["value"])
        px1 = draft.add_direct(hx1, description="通孔 X 坐标 1")
        px2 = draft.add_direct(hx2, description="通孔 X 坐标 2")
        py = draft.add_direct(hy, description="通孔 Y 坐标")
        coords_deriv = "hole coordinates read directly from explicit parameters"
        draft.add_derived_item("F2", "hole_centres_xy_mm", [[_clean_num(x1), _clean_num(y)], [_clean_num(x2), _clean_num(y)]], "mm", coords_deriv)
    elif n_holes == 2:
        # Candidate symmetric quarter-span layout: x = length/4 and 3·length/4, y = width/2.
        cand_x1, cand_x2, cand_y = Lv / 4.0, 3.0 * Lv / 4.0, Wv / 2.0
        direct_known = [Lv, Wv, Tv, HDv, CBDv, CBDEPv]
        unbound = _account_dimensions(dims, direct_known)
        cand_vals = sorted([cand_x1, cand_x2, cand_y])
        got_vals = sorted(float(d["value_mm"]) for d in unbound)
        ok = len(got_vals) == 3 and all(abs(a - b) <= _DIM_TOL for a, b in zip(cand_vals, got_vals))
        ok = ok and all(d["kind"] in ("length", "unknown", "other") for d in unbound)
        if ok:
            x1, x2, y = cand_x1, cand_x2, cand_y
            d_x1 = draft.add_derived_item(
                "F2",
                "hole_x1_mm",
                _clean_num(x1),
                "mm",
                f"hole_x1 = length/4 = {_fmt(Lv)}/4 = {_fmt(x1)} mm (symmetric quarter-span layout; matches unbound drawing dim)",
            )
            d_x2 = draft.add_derived_item(
                "F2",
                "hole_x2_mm",
                _clean_num(x2),
                "mm",
                f"hole_x2 = 3·length/4 = 3·{_fmt(Lv)}/4 = {_fmt(x2)} mm (symmetric about plate centre x=length/2={_fmt(Lv / 2)}; matches unbound drawing dim)",
            )
            d_y = draft.add_derived_item(
                "F2",
                "hole_y_mm",
                _clean_num(y),
                "mm",
                f"hole_y = width/2 = {_fmt(Wv)}/2 = {_fmt(y)} mm (holes centred on the width mid-line; matches unbound drawing dim)",
            )
            coords_deriv = (
                f"hole centres derived from the symmetric quarter-span layout: "
                f"x1 = length/4 = {_fmt(x1)} mm, x2 = 3·length/4 = {_fmt(x2)} mm, y = width/2 = {_fmt(y)} mm; "
                f"the three unbound length dimensions {_fmt(got_vals[0])}/{_fmt(got_vals[1])}/{_fmt(got_vals[2])} mm match this layout 1:1"
            )
            px1 = draft.add_derived_param("hole_x1", x1, "mm", "通孔 X 坐标 1（对称四分位推导）", d_x1["derivation"])
            px2 = draft.add_derived_param("hole_x2", x2, "mm", "通孔 X 坐标 2（对称四分位推导）", d_x2["derivation"])
            py = draft.add_derived_param("hole_y", y, "mm", "通孔 Y 坐标（宽度中线推导）", d_y["derivation"])
            draft.add_derived_item(
                "F2",
                "hole_centres_xy_mm",
                [[_clean_num(x1), _clean_num(y)], [_clean_num(x2), _clean_num(y)]],
                "mm",
                f"centres = (hole_x1, hole_y) and (hole_x2, hole_y) = ({_fmt(x1)},{_fmt(y)}), ({_fmt(x2)},{_fmt(y)}) mm (bbox-min-corner frame)",
            )
        else:
            got_txt = "、".join(_fmt(v) for v in got_vals) if got_vals else "无"
            draft.question(
                f"通孔坐标未绑定：缺少 hole_x1/hole_x2/hole_y 参数；未绑定裸尺寸 [{got_txt}] mm 与对称四分位布局 "
                f"(length/4={_fmt(cand_x1)}, 3·length/4={_fmt(cand_x2)}, width/2={_fmt(cand_y)}) 不一致，无法推导孔位。"
            )
    else:
        draft.question(
            f"通孔数量为 {n_holes}（≠2）且缺少显式孔坐标参数（hole_x1/hole_x2/hole_y）：无法唯一确定孔位。"
        )

    # geometry feasibility of the resolved hole layout
    if x1 is not None and x2 is not None and y is not None:
        big = max(HDv, CBDv)
        for lab, cx, cy in (("hole1", x1, y), ("hole2", x2, y)):
            if cx - big / 2.0 < -_DIM_TOL or cx + big / 2.0 > Lv + _DIM_TOL:
                draft.question(f"{lab} 中心 x={_fmt(cx)} 距边不足 {_fmt(big / 2)} mm（板长 {_fmt(Lv)}）。")
            if cy - big / 2.0 < -_DIM_TOL or cy + big / 2.0 > Wv + _DIM_TOL:
                draft.question(f"{lab} 中心 y={_fmt(cy)} 距边不足 {_fmt(big / 2)} mm（板宽 {_fmt(Wv)}）。")
        if abs(x2 - x1) < big - _DIM_TOL:
            draft.question(f"两孔中心距 |x2-x1|={_fmt(abs(x2 - x1))} < 沉孔直径 {_fmt(big)}：孔重叠。")

    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pT["name"]},
            },
            "derived": False,
        }
    )
    if x1 is not None and x2 is not None and y is not None:
        draft.features.append(
            {
                "id": "F2",
                "type": "counterbored_hole",
                "params": {
                    "diameter": {"param": pHD["name"]},
                    "counterbore_diameter": {"param": pCBD["name"]},
                    "counterbore_depth": {"param": pCBDEP["name"]},
                },
                "positions": {
                    "kind": "explicit_xy",
                    "points": [
                        {"x": {"param": px1["name"]}, "y": {"param": py["name"]}},
                        {"x": {"param": px2["name"]}, "y": {"param": py["name"]}},
                    ],
                },
                "axis": "z",
                "count": 2,
                "count_source": f"dimension multiplicity '2×Ø{_fmt(HDv)}' (count=2)",
                "derived": True,
                "derivation": coords_deriv or "hole coordinates derived",
                "derived_coordinates": {
                    "frame": "bbox_min_corner",
                    "unit": "mm",
                    "points_xy": [[_clean_num(x1), _clean_num(y)], [_clean_num(x2), _clean_num(y)]],
                    "derived": True,
                    "derivation": coords_deriv,
                },
            }
        )
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Tv)} mm 连接板，2 个 Ø{_fmt(HDv)} 通孔（位置 {coords_deriv or '未确定'}），"
        f"上表面各 Ø{_fmt(CBDv)} 深 {_fmt(CBDEPv)} mm 沉孔"
    )
    return draft


def _map_heat_sink(
    roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], desc: str = ""
) -> _Draft:
    draft = _Draft("heat_sink", "heat_sink", "散热底座（矩形底板 + 线性鳍片阵列）")
    clar = _clar_markers(desc)
    L = roles.get("length")
    W = roles.get("width")
    TH = roles.get("height")
    BH = roles.get("base_height")
    FP = roles.get("fin_pitch")
    FG = roles.get("fin_gap")
    FW = roles.get("fin_thickness")
    FC = roles.get("fin_count")
    FL = roles.get("fin_length")
    FH = roles.get("fin_height")

    missing = []
    if not L:
        missing.append("length / base_length（底板长）")
    if not W:
        missing.append("width / base_width（底板宽）")
    if not TH:
        missing.append("total_height（总高）")
    if not BH:
        missing.append("base_height（底板厚）")
    if not FP and not FG:
        missing.append("fin_spacing / fin_pitch（鳍片间距）")
    if not FW:
        missing.append("fin_thickness（鳍片厚）")
    if missing:
        draft.question("缺少必要参数：" + "、".join(missing) + "，无法确定散热底座几何。")
        return draft

    Lv, Wv, THv, BHv, FWv = (
        float(L["value"]),
        float(W["value"]),
        float(TH["value"]),
        float(BH["value"]),
        float(FW["value"]),
    )
    # Slot-vs-pitch semantics: an explicit "pitch"/"中心距" name means centre-to-centre;
    # a bare "spacing" is ambiguous between centre pitch and clear gap.  A user
    # clarification (fin_gap = clear gap, source=user_clarification) resolves the
    # ambiguity explicitly: centre pitch = gap + fin thickness.
    gap_mode = FG is not None and FP is None
    gap_v = 0.0
    if gap_mode:
        gap_v = float(FG["value"])
        FPv = gap_v + FWv
        pitch_name = "fin_gap"
        pitch_is_explicit = True
        draft.used_params.add(str(FG["raw_name"]))
    else:
        FPv = float(FP["value"])
        pitch_name = str(FP["raw_name"]).lower()
        pitch_is_explicit = ("pitch" in pitch_name) or ("center" in pitch_name) or ("center_to_center" in pitch_name)
    if FP is not None and FG is not None:
        draft.question("fin_pitch 与 fin_gap 同时给出：间距语义冲突，无法确定阵列中心距。")
    desc_l = (desc or "").lower()
    centered_declared = (
        any(t in desc_l for t in ("centered", "centre", "center", "symmetric", "居中", "对称"))
        or clar.get("centered") == "true"
    )
    if clar.get("centered") == "from_edge":
        draft.question("鳍片阵列从一侧边缘起排：起始偏移量未给出，无法唯一确定阵列位置（本演示仅支持居中对称 centered=true）。")
    if clar.get("orient") not in (None, "x_full_length_array_y"):
        draft.question("鳍片排布方向/宽度不是「沿 X 全长、沿 Y 阵列」：本演示的 build123d 生成器仅支持该方向。")
    unique_ok = bool(pitch_is_explicit and centered_declared and FC is not None and FL is not None and not draft.questions)

    pL = draft.add_direct(L, description="底板长 X")
    pW = draft.add_direct(W, description="底板宽 Y")
    pTH = draft.add_direct(TH, description="总高 Z（含底板）")
    pBH = draft.add_direct(BH, description="底板厚 Z")
    if gap_mode:
        pFG = draft.add_direct(FG, description="鳍片净间隙 gap（用户澄清：fin_spacing 为净间隙）")
        gap_deriv = (
            f"fin_pitch = fin_gap + fin_thickness = {_fmt(gap_v)} + {_fmt(FWv)} = {_fmt(FPv)} mm "
            f"(user clarification: fin_spacing is the clear gap, centre pitch = gap + thickness)"
        )
        pFP = draft.add_derived_param("fin_pitch", FPv, "mm", "鳍片中心距 pitch（= 净间隙 gap + 鳍片厚）", gap_deriv)
        draft.add_derived_item("F2", "fin_pitch_mm", _clean_num(FPv), "mm", gap_deriv)
    else:
        pFP = draft.add_direct(
            FP,
            description="鳍片中心距 pitch（相邻鳍片中心到中心）" if pitch_is_explicit else "鳍片间距（中心距或净间隙语义未定）",
        )
    pFW = draft.add_direct(FW, description="单片鳍片厚")

    # fin count: named parameter and/or the multiplicity of the fin-thickness dimension
    dim_counts = _dim_counts_for(dims, FWv)
    cnt: int | None = None
    if FC is not None:
        cnt = int(round(float(FC["value"])))
        draft.used_params.add(str(FC["raw_name"]))
        # fin_count is kept as a v2 parameter so its provenance (drawing vs
        # user_clarification) is explicit; v1 downgrade skips unit=count because
        # the count lives inside the box_array positions in v1.0.
        pFC = draft.add_direct(FC, description="鳍片数量（片）", unit="count")
    elif dim_counts:
        cnt = dim_counts[0]

    if FH is not None:
        fin_h = float(FH["value"])
        pFH = draft.add_direct(FH, description="鳍片高度 Z")
    else:
        fin_h = THv - BHv

    if not unique_ok:
        if fin_h <= _DIM_TOL:
            draft.question(f"total_height={_fmt(THv)} ≤ base_height={_fmt(BHv)}：鳍片高度不为正。")
        else:
            draft.add_derived_item(
                "F2",
                "fin_height_mm",
                _clean_num(fin_h),
                "mm",
                f"fin_height = total_height - base_height = {_fmt(THv)} - {_fmt(BHv)} = {_fmt(fin_h)} mm "
                f"(assumes total_height is the overall height including the base)",
            )
            draft.question(
                f"total_height={_fmt(THv)} mm 是否为含 {_fmt(BHv)} mm 底板的整体高度（据此推导鳍片高 = {_fmt(fin_h)} mm）？"
            )
        if FC is None:
            if cnt is not None:
                draft.question(
                    f"鳍片数量仅来自标注重数 count={cnt}（value={_fmt(FWv)} 与 fin_thickness 匹配），"
                    f"没有命名参数 fin_count：需确认鳍片数量。"
                )
            else:
                draft.question("鳍片数量未给出（缺少 fin_count 参数或标注重数）：无法确定鳍片阵列的实例数。")
        if cnt is not None and cnt >= 1 and not gap_mode:
            span_pitch = (cnt - 1) * FPv + FWv
            span_gap = cnt * FWv + (cnt - 1) * FPv
            margin_pitch = (Wv - span_pitch) / 2.0
            margin_gap = (Wv - span_gap) / 2.0
            draft.question(
                f"{FP['raw_name']}={_fmt(FPv)} mm 语义不唯一：是相邻鳍片中心距（pitch）还是净间隙（gap）？"
                f"若 {cnt} 片×{_fmt(FWv)} mm 居中于 {_fmt(Wv)} mm 宽度：pitch 解释总占宽 {_fmt(span_pitch)} mm（每侧边距 {_fmt(margin_pitch)} mm），"
                f"gap 解释总占宽 {_fmt(span_gap)} mm（每侧边距 {_fmt(margin_gap)} mm）——两种几何不同。"
            )
        if clar.get("centered") != "from_edge":
            draft.question(f"鳍片阵列在底板 {_fmt(Wv)} mm 宽度上的定位未说明：居中对称（centered=true）还是从一侧边缘起排？")
        if FL is None:
            draft.question(f"鳍片长度未给出（无 fin_length 参数）：鳍片是否沿底板全长 {_fmt(Lv)} mm（X 方向）贯通布置？")
        if clar.get("orient") != "x_full_length_array_y":
            draft.question(
                f"鳍片沿哪个方向排布（X 还是 Y）以及鳍片是否与底板同宽：参数仅给出 length={_fmt(Lv)}、width={_fmt(Wv)}，两者相等时尤难区分。"
            )
        draft.features.append(
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": pL["name"]},
                    "width": {"param": pW["name"]},
                    "height": {"param": pBH["name"]},
                },
                "derived": False,
            }
        )
        draft.summary = (
            f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(THv)} mm 散热底座：底板厚 {_fmt(BHv)} mm，"
            f"鳍片厚 {_fmt(FWv)} mm、间距 {_fmt(FPv)} mm（数量/间距语义/定位未唯一确定 → not ready）"
        )
        return draft

    # ---- uniquely determined heat sink path (explicit pitch + fin_count + fin_length + centered)
    FLv = float(FL["value"])
    if cnt is None or cnt < 1:
        draft.question("鳍片数量无效：缺少 fin_count 参数。")
    if fin_h <= _DIM_TOL:
        draft.question(f"total_height={_fmt(THv)} ≤ base_height={_fmt(BHv)}：鳍片高度不为正。")
    if cnt is not None and cnt >= 1:
        span = (cnt - 1) * FPv + FWv
        if FPv < FWv - _DIM_TOL:
            draft.question(f"fin_pitch={_fmt(FPv)} < fin_thickness={_fmt(FWv)}：相邻鳍片重叠。")
        if span > Wv + _DIM_TOL:
            draft.question(f"鳍片阵列跨度 (count-1)·pitch+thickness = {_fmt(span)} > width={_fmt(Wv)}：超出底板。")
    if FLv > Lv + _DIM_TOL:
        draft.question(f"fin_length={_fmt(FLv)} > length={_fmt(Lv)}：鳍片超出底板。")
    if draft.questions:
        return draft

    pFL = draft.add_direct(FL, description="单片鳍片长 X")
    if FH is None:
        fh_deriv = (
            f"fin_height = total_height - base_height = {_fmt(THv)} - {_fmt(BHv)} = {_fmt(fin_h)} mm"
        )
        d_fh = draft.add_derived_item("F2", "fin_height_mm", _clean_num(fin_h), "mm", fh_deriv)
        pFH = draft.add_derived_param("fin_height", fin_h, "mm", "鳍片高度（总高减底板厚推导）", fh_deriv)
    else:
        fh_deriv = "fin_height given directly"
    span = (cnt - 1) * FPv + FWv
    ys_centred = [_clean_num(-(span / 2.0) + FWv / 2.0 + i * FPv) for i in range(int(cnt))] if cnt else []
    ys_corner = [_clean_num(Wv / 2.0 + y) for y in ys_centred]
    array_deriv = (
        f"fin array centred on base width {_fmt(Wv)}: offset_i = -((count-1)·pitch + thickness)/2 + thickness/2 + i·pitch = "
        + "、".join(_fmt(v) for v in ys_centred)
        + f" mm about the width mid-line (centred frame); bbox-min-corner frame y_i = width/2 + offset_i = "
        + "、".join(_fmt(v) for v in ys_corner)
        + f" mm (count={cnt}, pitch={_fmt(FPv)}); fin_height = {_fmt(fin_h)} mm"
    )
    d_arr = draft.add_derived_item(
        "F2",
        "fin_centres_y_mm",
        {"centred_frame": ys_centred, "corner_frame": ys_corner},
        "mm",
        array_deriv,
    )
    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pBH["name"]},
            },
            "derived": False,
        }
    )
    fc_is_user = str(FC.get("source") or "") == "user_clarification"
    f2_feature = {
        "id": "F2",
        "type": "box_array",
        "params": {
            "length": {"param": pFL["name"]},
            "width": {"param": pFW["name"]},
            "height": {"param": pFH["name"]},
        },
        "positions": {
            "kind": "linear_array",
            "axis": "y",
            "count": int(cnt),
            "pitch_param": pFP["name"],
            "centered": True,
        },
        "derived": True,
        "derivation": array_deriv,
        "derived_coordinates": {
            "centres_y_centred_mm": ys_centred,
            "centres_y_corner_mm": ys_corner,
            "derived": True,
            "derivation": array_deriv,
            "item_id": d_arr["id"],
        },
        "count_sources": [
            f"parameter {FC['raw_name']}={cnt}"
            + (" (人工确认 user_clarification)" if fc_is_user else " (图纸提取 drawing)")
        ],
    }
    if fc_is_user:
        f2_feature["count_provenance"] = "user_clarification"
    draft.features.append(f2_feature)
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(THv)} mm 散热底座：底板厚 {_fmt(BHv)} mm，"
        f"{cnt} 片 {_fmt(FLv)}×{_fmt(FWv)}×{_fmt(fin_h)} mm 鳍片沿 Y 以中心距 {_fmt(FPv)} mm 居中排布"
    )
    return draft


def _map_bracket(
    roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], desc: str = ""
) -> _Draft:
    clar = _clar_markers(desc)
    draft = _Draft("bracket", "bracket", "多视图 L 形支架（未唯一确定）")
    L = roles.get("length")
    W = roles.get("width")
    T = roles.get("thickness")
    HD = roles.get("hole_d")
    BT = roles.get("base_thickness")
    PT = roles.get("plate_thickness")
    THt = roles.get("height")  # total_height (vertical plate overall height)
    HX1 = roles.get("hole_x1")
    HX2 = roles.get("hole_x2")
    HY = roles.get("hole_y")
    UHZ = roles.get("upper_hole_z")
    UHY1 = roles.get("upper_hole_y1")
    UHY2 = roles.get("upper_hole_y2")

    clarified_mode = (
        any(x is not None for x in (BT, PT, THt, HX1, HX2, HY, UHZ, UHY1, UHY2)) or bool(clar)
    )
    if not clarified_mode:
        # ---- original unresolved path (verbatim; never ready) -------------
        t_dims = [d for d in dims if d["kind"] == "thickness"]
        if len(t_dims) >= 2:
            vals = "、".join(_fmt(d["value_mm"]) for d in sorted(t_dims, key=lambda x: x["value_mm"]))
            draft.question(
                f"图纸含 {len(t_dims)} 条厚度标注（{vals} mm，kind=thickness）但只有单一 thickness 参数"
                + (f"={_fmt(T['value'])} mm" if T else "")
                + "：无法区分底板厚度与竖板厚度（重复/未区分厚度标注）。"
            )
        if HD is not None:
            hc = _dim_counts_for(dims, float(HD["value"]), kinds=("diameter",))
            n_txt = f"{hc[0]}×" if hc else ""
            draft.question(
                f"孔面归属不明：标注 {n_txt}Ø{_fmt(HD['value'])} 通孔分布在俯视图与侧视图（底板 + 竖板）两个面，"
                f"但预测未给出孔坐标参数，也未区分孔轴方向（底板 z 向 vs 竖板 y 向），无法确定每个孔属于哪个面。"
            )
            draft.question(
                "缺少孔位参数（如 hole_offset / hole_x1, hole_x2, hole_y / upper_hole_z）与竖板参数（total_height、plate_thickness）："
                "无法确定 L 形两板的尺寸、相对位置与 4 个孔的坐标。"
            )
        if L and W and T:
            pL = draft.add_direct(L, description="底板/支架长度 X（候选）")
            pW = draft.add_direct(W, description="底板宽度 Y（候选）")
            pT = draft.add_direct(T, description="底板厚度 Z（候选，厚度归属未定）")
            if HD is not None:
                draft.add_direct(HD, description="通孔直径（候选，孔面归属/坐标未定）")
            draft.features.append(
                {
                    "id": "F1",
                    "type": "box",
                    "params": {
                        "length": {"param": pL["name"]},
                        "width": {"param": pW["name"]},
                        "height": {"param": pT["name"]},
                    },
                    "derived": False,
                }
            )
        draft.summary = (
            f"{_fmt(L['value']) if L else '?'}×{_fmt(W['value']) if W else '?'}×{_fmt(T['value']) if T else '?'} mm 候选底板；"
            f"多视图 L 形支架的厚度归属、孔面归属与裸尺寸未绑定 → not ready"
        )
        return draft

    # ---- clarified path (only reachable after explicit user answers) ------
    draft.title = "L 形支架（底板 + 竖板 + 4×通孔，用户澄清后）"
    draft.clarified = True
    if BT is None or PT is None:
        draft.question("L 形支架厚度归属仍未确认：需提供 base_thickness 与 plate_thickness。")
    if THt is None:
        draft.question("竖板总高 total_height 未确认。")
    if HD is None:
        draft.question("通孔直径 hole_diameter 缺失。")
    if HX1 is None or HX2 is None or HY is None:
        draft.question("底板孔位未确认：需提供 hole_x1 / hole_x2 / hole_y。")
    if UHZ is None or UHY1 is None or UHY2 is None:
        draft.question("竖板孔位未确认：需提供 upper_hole_z / upper_hole_y1 / upper_hole_y2。")
    if clar.get("faces") != "base2_z_plate2_y":
        draft.question("孔面归属未确认：需选择「底面 2 孔沿 Z 向贯穿底板 + 竖板 2 孔沿 X 向贯穿竖板厚度」。")
    if clar.get("bare_dims") != "bound":
        draft.question("裸尺寸绑定未确认：需确认未绑定裸尺寸已逐一绑定到参数。")
    if not L or not W:
        draft.question("缺少底板外形尺寸 overall_length / overall_width。")
    if draft.questions:
        return draft

    Lv, Wv = float(L["value"]), float(W["value"])
    BTv, PTv, THv = float(BT["value"]), float(PT["value"]), float(THt["value"])
    hd = float(HD["value"])
    r = hd / 2.0
    x1, x2, hy = float(HX1["value"]), float(HX2["value"]), float(HY["value"])
    uhz, uhy1, uhy2 = float(UHZ["value"]), float(UHY1["value"]), float(UHY2["value"])
    if BTv <= _DIM_TOL or PTv <= _DIM_TOL:
        draft.question("板厚必须为正：base_thickness / plate_thickness > 0。")
    if THv <= BTv + _DIM_TOL:
        draft.question(f"total_height={_fmt(THv)} 必须 > base_thickness={_fmt(BTv)}（否则竖板不高于底板）。")
    if PTv >= Lv - _DIM_TOL:
        draft.question(f"plate_thickness={_fmt(PTv)} 必须 < overall_length={_fmt(Lv)}。")
    if hd <= _DIM_TOL:
        draft.question("hole_diameter 必须 > 0。")
    if not draft.questions:
        for nm, val in (("hole_x1", x1), ("hole_x2", x2)):
            if val - r < PTv - _DIM_TOL or val + r > Lv + _DIM_TOL:
                draft.question(f"{nm}={_fmt(val)} 处 Ø{_fmt(hd)} 孔越界：须在竖板右侧 (plate_thickness+半径) 与底板右端之间。")
        if hy - r < -_DIM_TOL or hy + r > Wv + _DIM_TOL:
            draft.question(f"hole_y={_fmt(hy)} 处 Ø{_fmt(hd)} 孔超出底板宽度 {_fmt(Wv)}。")
        if abs(x1 - x2) < hd - _DIM_TOL:
            draft.question(f"底板两孔 hole_x1={_fmt(x1)} 与 hole_x2={_fmt(x2)} 水平间距 < Ø{_fmt(hd)}：两孔重叠。")
        for nm, val in (("upper_hole_y1", uhy1), ("upper_hole_y2", uhy2)):
            if val - r < -_DIM_TOL or val + r > Wv + _DIM_TOL:
                draft.question(f"{nm}={_fmt(val)} 处 Ø{_fmt(hd)} 孔超出竖板宽度 {_fmt(Wv)}。")
        if abs(uhy1 - uhy2) < hd - _DIM_TOL:
            draft.question(f"竖板两孔 upper_hole_y1={_fmt(uhy1)} 与 upper_hole_y2={_fmt(uhy2)} 间距 < Ø{_fmt(hd)}：两孔重叠。")
        if uhz - r < BTv - _DIM_TOL or uhz + r > THv + _DIM_TOL:
            draft.question(f"upper_hole_z={_fmt(uhz)} 处 Ø{_fmt(hd)} 孔越出竖板高度（须在 base_thickness={_fmt(BTv)} 与 total_height={_fmt(THv)} 之间）。")
    if draft.questions:
        return draft

    pL = draft.add_direct(L, description="底板长 X（overall_length，含竖板）")
    pW = draft.add_direct(W, description="底板/竖板宽 Y（overall_width）")
    pBT = draft.add_direct(BT, description="底板厚度 Z")
    pPT = draft.add_direct(PT, description="竖板厚度 X")
    pTH = draft.add_direct(THt, description="竖板总高 Z（含底板）")
    pHD = draft.add_direct(HD, description="通孔直径（4×Ø）")
    pHX1 = draft.add_direct(HX1, description="底板左孔 X 坐标")
    pHX2 = draft.add_direct(HX2, description="底板右孔 X 坐标")
    pHY = draft.add_direct(HY, description="底板孔 Y 坐标")
    pUHZ = draft.add_direct(UHZ, description="竖板孔中心 Z 高度")
    pUHY1 = draft.add_direct(UHY1, description="竖板孔 1 Y 坐标")
    pUHY2 = draft.add_direct(UHY2, description="竖板孔 2 Y 坐标")

    base_hole_deriv = (
        f"底板 2×Ø{_fmt(hd)} 通孔（Z 向贯穿底板）：孔心 = (hole_x1, hole_y) = ({_fmt(x1)}, {_fmt(hy)})、"
        f"(hole_x2, hole_y) = ({_fmt(x2)}, {_fmt(hy)})；孔面归属 = 底面（用户确认）"
    )
    plate_hole_deriv = (
        f"竖板 2×Ø{_fmt(hd)} 通孔（沿 X 向贯穿竖板厚度 {_fmt(PTv)} mm）：x 恒为 plate_thickness/2 = {_fmt(PTv / 2.0)}；"
        f"(y, z) = ({_fmt(uhy1)}, {_fmt(uhz)})、({_fmt(uhy2)}, {_fmt(uhz)})（用户确认 upper_hole_y1/y2 与 upper_hole_z）"
    )
    draft.add_derived_item("F3", "base_hole_centres_xy_mm", [[_clean_num(x1), _clean_num(hy)], [_clean_num(x2), _clean_num(hy)]], "mm", base_hole_deriv)
    draft.add_derived_item("F4", "plate_hole_centres_yz_mm", [[_clean_num(uhy1), _clean_num(uhz)], [_clean_num(uhy2), _clean_num(uhz)]], "mm", plate_hole_deriv)
    draft.add_derived_item(
        "F1/F2",
        "bbox_mm",
        [_clean_num(Lv), _clean_num(Wv), _clean_num(THv)],
        "mm",
        f"bbox = max(overall_length={_fmt(Lv)}, plate_thickness={_fmt(PTv)}) × overall_width={_fmt(Wv)} × total_height={_fmt(THv)}",
    )
    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pBT["name"]},
            },
            "derived": False,
        }
    )
    draft.features.append(
        {
            "id": "F2",
            "type": "box",
            "params": {
                "length": {"param": pPT["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pTH["name"]},
            },
            "derived": True,
            "derivation": f"竖板立于底板左端 x∈[0, plate_thickness={_fmt(PTv)}]，与底板共享最小角 (0,0,0)，总高 total_height={_fmt(THv)}（含底板）",
        }
    )
    draft.features.append(
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": pHD["name"]}},
            "positions": {
                "kind": "explicit_xy",
                "points": [
                    {"x": {"param": pHX1["name"]}, "y": {"param": pHY["name"]}},
                    {"x": {"param": pHX2["name"]}, "y": {"param": pHY["name"]}},
                ],
            },
            "axis": "z",
            "derived": True,
            "derivation": base_hole_deriv,
        }
    )
    draft.features.append(
        {
            "id": "F4",
            "type": "through_hole",
            "params": {"diameter": {"param": pHD["name"]}},
            "positions": {
                "kind": "explicit_xy",
                "points": [
                    {"x": {"param": pUHY1["name"]}, "y": {"param": pUHZ["name"]}},
                    {"x": {"param": pUHY2["name"]}, "y": {"param": pUHZ["name"]}},
                ],
            },
            "axis": "x",
            "derived": True,
            "derivation": plate_hole_deriv,
        }
    )
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(THv)} mm L 形支架：底板厚 {_fmt(BTv)} mm、左端竖板厚 {_fmt(PTv)} mm；"
        f"底板 2×Ø{_fmt(hd)}（Z 向）+ 竖板 2×Ø{_fmt(hd)}（X 向）通孔（用户澄清后唯一确定）"
    )
    return draft


def _map_enclosure(
    roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], desc: str = ""
) -> _Draft:
    clar = _clar_markers(desc)
    draft = _Draft("enclosure", "enclosure", "矩形壳体（开口/封闭与底厚未说明）")
    L = roles.get("length")
    W = roles.get("width")
    H = roles.get("height")
    WT = roles.get("wall_thickness")
    HD = roles.get("hole_d")
    HO = roles.get("hole_offset")
    BT = roles.get("bottom_thickness")
    TT = roles.get("top_thickness")
    if not L or not W or not H or not WT:
        draft.question("缺少必要参数：length / width / height / wall_thickness，无法确定壳体外形与壁厚。")
        return draft
    Lv, Wv, Hv, WTv = float(L["value"]), float(W["value"]), float(H["value"]), float(WT["value"])

    clarified_mode = (BT is not None) or (TT is not None) or bool(clar)
    if not clarified_mode:
        # ---- original unresolved path (verbatim; never ready) -------------
        draft.question("未说明外壳顶部是开口（open-top）还是封闭（closed）壳体：预测中没有 open/closed 参数或描述。")
        draft.question(
            f"底板厚度未单独给出：wall_thickness={_fmt(WTv)} mm 是否同时作为底板厚度？（决定内腔深度与 C5 壁厚判定）"
        )
        if HD is not None:
            hc = _dim_counts_for(dims, float(HD["value"]), kinds=("diameter",))
            n_txt = f"{hc[0]}×" if hc else ""
            pos_txt = f"，孔心距边 hole_offset={_fmt(HO['value'])} mm" if HO is not None else ""
            draft.question(
                f"{n_txt}Ø{_fmt(HD['value'])} 通孔所在面与贯穿方向未绑定：是否位于底面并沿 z 向贯穿{pos_txt}？"
            )
        draft.question(
            f"内腔是否按 wall_thickness={_fmt(WTv)} mm 等厚内缩（内腔长宽 = length−2·wall_thickness × width−2·wall_thickness）？"
        )
        pL = draft.add_direct(L, description="外形长 X")
        pW = draft.add_direct(W, description="外形宽 Y")
        pH = draft.add_direct(H, description="外形高 Z")
        pWT = draft.add_direct(WT, description="壁厚（底板厚度是否相同未说明）")
        if HO is not None:
            draft.add_direct(HO, description="孔心距相邻两边距离（孔所在面未定）")
        if HD is not None:
            draft.add_direct(HD, description="通孔直径（孔所在面未定）")
        draft.features.append(
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": pL["name"]},
                    "width": {"param": pW["name"]},
                    "height": {"param": pH["name"]},
                },
                "derived": False,
            }
        )
        draft.summary = (
            f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Hv)} mm 壳体，壁厚 {_fmt(WTv)} mm；"
            f"开口/封闭状态、底板厚度与孔所在面未说明 → not ready"
        )
        return draft

    # ---- clarified path (only reachable after explicit user answers) ------
    draft.title = "矩形壳体（用户澄清后）"
    draft.clarified = True
    top_choice = clar.get("top") if clar.get("top") in ("open_top", "closed") else None
    if top_choice is None:
        draft.question("仍未确认：外壳顶部是开口（open-top）还是封闭（closed）。")
    if BT is None:
        draft.question("仍未确认：底板厚度 bottom_thickness（是否等于 wall_thickness）。")
    if clar.get("holes") != "bottom_z":
        draft.question("仍未确认：通孔所在面/贯穿方向（本演示支持：底面 4 角、沿 Z 向贯穿、孔心距边 hole_offset）。")
    if clar.get("cavity") != "uniform_inset":
        draft.question("仍未确认：内腔是否按 wall_thickness 等厚内缩（内腔长宽 = length−2·wall_thickness × width−2·wall_thickness）。")
    if HD is None or HO is None:
        draft.question("缺少通孔直径 hole_diameter 或孔心距边 hole_offset：无法布置底面四角通孔。")
    if draft.questions:
        return draft

    BTv = float(BT["value"])
    TTv = float(TT["value"]) if TT is not None else (WTv if top_choice == "closed" else 0.0)
    if top_choice == "closed" and TTv <= _DIM_TOL:
        draft.question("封闭（closed）壳体的顶壁厚 top_thickness 必须 > 0。")
    if top_choice == "open_top" and abs(TTv) > _DIM_TOL:
        draft.question("开口（open-top）壳体的顶壁厚应为 0。")
    if BTv <= _DIM_TOL or BTv >= Hv - _DIM_TOL:
        draft.question(f"bottom_thickness={_fmt(BTv)} 必须 > 0 且 < height={_fmt(Hv)}。")
    if 2.0 * WTv >= min(Lv, Wv) - _DIM_TOL:
        draft.question(f"2·wall_thickness={_fmt(2 * WTv)} 必须 < min(length, width)={_fmt(min(Lv, Wv))}。")
    inner_L = Lv - 2.0 * WTv
    inner_W = Wv - 2.0 * WTv
    cavity_h = Hv - BTv - TTv
    if cavity_h <= _DIM_TOL:
        draft.question(
            f"内腔高 cavity_height = height − bottom_thickness − top_thickness = {_fmt(cavity_h)} ≤ 0：请检查底板/顶壁厚度。"
        )
    hd = float(HD["value"])
    ho = float(HO["value"])
    hr = hd / 2.0
    if ho - hr < -_DIM_TOL or ho + hr > min(Lv, Wv) + _DIM_TOL:
        draft.question(f"hole_offset={_fmt(ho)} 处 Ø{_fmt(hd)} 孔超出壳体底面 {_fmt(Lv)}×{_fmt(Wv)}。")
    if 2.0 * ho + hd > min(Lv, Wv) + _DIM_TOL:
        draft.question(f"2·hole_offset + Ø = {_fmt(2 * ho + hd)} > min(length, width)={_fmt(min(Lv, Wv))}：四角孔重叠或越界。")
    if draft.questions:
        return draft

    pL = draft.add_direct(L, description="外形长 X")
    pW = draft.add_direct(W, description="外形宽 Y")
    pH = draft.add_direct(H, description="外形高 Z")
    pWT = draft.add_direct(WT, description="侧壁厚（wall_thickness）")
    pBT = draft.add_direct(BT, description="底板厚度 Z")
    if TT is not None:
        pTT = draft.add_direct(TT, description="顶壁厚度 Z（封闭=wall_thickness，开口=0）")
    else:
        pTT = draft.add_derived_param(
            "top_thickness",
            TTv,
            "mm",
            "顶壁厚度 Z（封闭=wall_thickness，开口=0）",
            f"top_thickness = {'wall_thickness' if top_choice == 'closed' else '0'} = {_fmt(TTv)} mm",
        )
    pHD = draft.add_direct(HD, description="底面通孔直径（4×Ø）")
    pHO = draft.add_direct(HO, description="孔心距相邻两边距离")

    inner_l_deriv = f"inner_length = length - 2·wall_thickness = {_fmt(Lv)} - 2·{_fmt(WTv)} = {_fmt(inner_L)} mm"
    inner_w_deriv = f"inner_width = width - 2·wall_thickness = {_fmt(Wv)} - 2·{_fmt(WTv)} = {_fmt(inner_W)} mm"
    cav_h_deriv = (
        f"cavity_height = height - bottom_thickness - top_thickness = {_fmt(Hv)} - {_fmt(BTv)} - {_fmt(TTv)} = {_fmt(cavity_h)} mm"
    )
    pIL = draft.add_derived_param("inner_length", inner_L, "mm", "内腔长 X（等厚内缩）", inner_l_deriv)
    pIW = draft.add_derived_param("inner_width", inner_W, "mm", "内腔宽 Y（等厚内缩）", inner_w_deriv)
    pCH = draft.add_derived_param("cavity_height", cavity_h, "mm", "内腔高 Z", cav_h_deriv)
    draft.add_derived_item("F1", "inner_length_mm", _clean_num(inner_L), "mm", inner_l_deriv)
    draft.add_derived_item("F1", "inner_width_mm", _clean_num(inner_W), "mm", inner_w_deriv)
    draft.add_derived_item("F1", "cavity_height_mm", _clean_num(cavity_h), "mm", cav_h_deriv)
    hole_deriv = (
        f"底面 4×Ø{_fmt(hd)} 通孔（Z 向贯穿底板 {_fmt(BTv)} mm）：孔心 = (hole_offset, hole_offset)、"
        f"(length−hole_offset, hole_offset)、(hole_offset, width−hole_offset)、(length−hole_offset, width−hole_offset) "
        f"= ({_fmt(ho)}, {_fmt(ho)})、({_fmt(Lv - ho)}, {_fmt(ho)})、({_fmt(ho)}, {_fmt(Wv - ho)})、({_fmt(Lv - ho)}, {_fmt(Wv - ho)})"
    )
    draft.add_derived_item("F3", "hole_centres_xy_mm", [[_clean_num(ho), _clean_num(ho)], [_clean_num(Lv - ho), _clean_num(ho)], [_clean_num(ho), _clean_num(Wv - ho)], [_clean_num(Lv - ho), _clean_num(Wv - ho)]], "mm", hole_deriv)
    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pH["name"]},
            },
            "derived": False,
        }
    )
    # Hollow cavity: PartSpec v1.0 has no cavity feature type, so the cavity is
    # carried by the derived parameters inner_length / inner_width /
    # cavity_height / bottom_thickness / top_thickness; the build generator
    # reads the enclosure convention from part_type + those parameters.
    draft.features.append(
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": pHD["name"]}},
            "positions": {"kind": "corners", "inset_param": pHO["name"]},
            "axis": "z",
            "derived": True,
            "derivation": hole_deriv,
        }
    )
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Hv)} mm {'开口（open-top）' if top_choice == 'open_top' else '封闭（closed）'}壳体："
        f"侧壁厚 {_fmt(WTv)} mm，底板厚 {_fmt(BTv)} mm，顶壁厚 {_fmt(TTv)} mm，"
        f"内腔 {_fmt(inner_L)}×{_fmt(inner_W)}×{_fmt(cavity_h)} mm；底面 4×Ø{_fmt(hd)} 通孔（孔心距边 {_fmt(ho)} mm）"
    )
    return draft


def _map_bridge_block(
    roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]], desc: str = ""
) -> _Draft:
    clar = _clar_markers(desc)
    draft = _Draft("bridge_block", "bridge_block", "带槽桥接块（槽位/坐标未绑定）")
    L = roles.get("length")
    W = roles.get("width")
    H = roles.get("height")
    HD = roles.get("hole_d")
    CS = roles.get("cutout_size")
    CL = roles.get("cutout_length")
    CW = roles.get("cutout_width")
    CX = roles.get("cutout_x")
    CY = roles.get("cutout_y")
    HX1 = roles.get("hole_x1")
    HX2 = roles.get("hole_x2")
    HY1 = roles.get("hole_y")  # hole_y1
    HY2 = roles.get("hole_y2")
    if not L or not W or not H:
        draft.question("缺少必要参数：length / width / height，无法确定桥接块外形。")
        return draft
    Lv, Wv, Hv = float(L["value"]), float(W["value"]), float(H["value"])

    clarified_mode = (
        any(x is not None for x in (CL, CW, CX, CY, HX1, HX2, HY1, HY2)) or bool(clar)
    )
    if not clarified_mode:
        # ---- original unresolved path (verbatim; never ready) -------------
        if CS is not None:
            draft.question(
                f"中心通槽位置未绑定：cutout_size={_fmt(CS['value'])} mm 只给出边长，没有 cutout_x / cutout_y 参数或居中声明；"
                f"槽中心是否位于板中心 (length/2={_fmt(Lv / 2)}, width/2={_fmt(Wv / 2)})？"
            )
            draft.question(
                f"通槽形状/方向未说明：cutout_size={_fmt(CS['value'])} mm 是 20×20 正方形截面沿高度 z 向贯穿，还是单方向矩形槽？"
            )
        if CL is not None or CW is not None:
            draft.question("槽的边长/宽度参数不完整或槽轴方向未说明。")
        if HD is not None:
            hc = _dim_counts_for(dims, float(HD["value"]), kinds=("diameter",))
            n_txt = f"{hc[0]}×" if hc else ""
            draft.question(
                f"{n_txt}Ø{_fmt(HD['value'])} 通孔坐标未绑定：预测没有 hole_x1/hole_x2/hole_y/hole_offset 参数，"
                f"图中裸尺寸无法唯一对应到孔中心坐标。"
            )
        pL = draft.add_direct(L, description="块长 X（候选）")
        pW = draft.add_direct(W, description="块宽 Y（候选）")
        pH = draft.add_direct(H, description="块高 Z（候选）")
        if CS is not None:
            draft.add_direct(CS, description="中心方形通槽边长（位置未绑定）")
        if HD is not None:
            draft.add_direct(HD, description="通孔直径（坐标未绑定）")
        draft.features.append(
            {
                "id": "F1",
                "type": "box",
                "params": {
                    "length": {"param": pL["name"]},
                    "width": {"param": pW["name"]},
                    "height": {"param": pH["name"]},
                },
                "derived": False,
            }
        )
        draft.summary = (
            f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Hv)} mm 桥接块候选外形；通槽位置/形状与孔坐标未绑定 → not ready"
        )
        return draft

    # ---- clarified path (only reachable after explicit user answers) ------
    draft.title = "桥接块（通槽 + 4×通孔，用户澄清后）"
    draft.clarified = True
    if CX is None or CY is None:
        draft.question("通槽中心未确认：需提供 cutout_x / cutout_y（或确认居中 = length/2, width/2）。")
    if CL is None or CW is None or clar.get("shape") != "square_through_z":
        draft.question("通槽形状/方向未确认：需确认正方形截面沿 Z 向贯穿（cutout_length = cutout_width = cutout_size）。")
    if HX1 is None or HX2 is None or HY1 is None or HY2 is None or HD is None:
        draft.question("通孔坐标未确认：需提供 hole_x1 / hole_x2 / hole_y1 / hole_y2（及 hole_diameter）。")
    if clar.get("bare_dims") != "bound":
        draft.question("裸尺寸绑定未确认：需确认未绑定裸尺寸已逐一绑定到参数。")
    if draft.questions:
        return draft

    cw, cl = float(CW["value"]), float(CL["value"])
    cx, cy = float(CX["value"]), float(CY["value"])
    hd = float(HD["value"])
    r = hd / 2.0
    x1, x2 = float(HX1["value"]), float(HX2["value"])
    y1, y2 = float(HY1["value"]), float(HY2["value"])
    if cw <= _DIM_TOL or cl <= _DIM_TOL:
        draft.question("通槽边长 cutout_length / cutout_width 必须 > 0。")
    if CS is not None and (abs(cw - float(CS["value"])) > _DIM_TOL or abs(cl - float(CS["value"])) > _DIM_TOL):
        draft.question(
            f"通槽 cutout_length={_fmt(cl)} / cutout_width={_fmt(cw)} 与图纸 cutout_size={_fmt(float(CS['value']))} 不一致：非正方形通槽未在本演示支持。"
        )
    if cx - cl / 2.0 < -_DIM_TOL or cx + cl / 2.0 > Lv + _DIM_TOL:
        draft.question(f"通槽 X 范围 [{_fmt(cx - cl / 2.0)}, {_fmt(cx + cl / 2.0)}] 超出块长 {_fmt(Lv)}。")
    if cy - cw / 2.0 < -_DIM_TOL or cy + cw / 2.0 > Wv + _DIM_TOL:
        draft.question(f"通槽 Y 范围 [{_fmt(cy - cw / 2.0)}, {_fmt(cy + cw / 2.0)}] 超出块宽 {_fmt(Wv)}。")
    if hd <= _DIM_TOL:
        draft.question("hole_diameter 必须 > 0。")
    if not draft.questions:
        for nm, x, y in (("hole_x1/hole_y1", x1, y1), ("hole_x2/hole_y1", x2, y1), ("hole_x1/hole_y2", x1, y2), ("hole_x2/hole_y2", x2, y2)):
            if x - r < -_DIM_TOL or x + r > Lv + _DIM_TOL or y - r < -_DIM_TOL or y + r > Wv + _DIM_TOL:
                draft.question(f"{nm} = ({_fmt(x)}, {_fmt(y)}) 处 Ø{_fmt(hd)} 孔超出块外形 {_fmt(Lv)}×{_fmt(Wv)}。")
            dx = max(cx - cl / 2.0 - x, 0.0, x - (cx + cl / 2.0))
            dy = max(cy - cw / 2.0 - y, 0.0, y - (cy + cw / 2.0))
            if (dx * dx + dy * dy) ** 0.5 < r - _DIM_TOL:
                draft.question(f"{nm} = ({_fmt(x)}, {_fmt(y)}) 处 Ø{_fmt(hd)} 孔与中心通槽重叠。")
        pairs = (
            (("hole_x1/hole_y1", x1, y1), ("hole_x2/hole_y1", x2, y1)),
            (("hole_x1/hole_y1", x1, y1), ("hole_x1/hole_y2", x1, y2)),
            (("hole_x1/hole_y1", x1, y1), ("hole_x2/hole_y2", x2, y2)),
            (("hole_x2/hole_y1", x2, y1), ("hole_x1/hole_y2", x1, y2)),
            (("hole_x2/hole_y1", x2, y1), ("hole_x2/hole_y2", x2, y2)),
            (("hole_x1/hole_y2", x1, y2), ("hole_x2/hole_y2", x2, y2)),
        )
        for (na, ax, ay), (nb, bx, by) in pairs:
            if ((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5 < hd - _DIM_TOL:
                draft.question(f"{na} 与 {nb} 两孔中心距 < Ø{_fmt(hd)}：两孔重叠。")
    if draft.questions:
        return draft

    pL = draft.add_direct(L, description="块长 X（overall_length）")
    pW = draft.add_direct(W, description="块宽 Y（overall_width）")
    pH = draft.add_direct(H, description="块高 Z（overall_height）")
    pCL = draft.add_direct(CL, description="通槽长 X（正方形截面边长）")
    pCW = draft.add_direct(CW, description="通槽宽 Y（正方形截面边长）")
    pCX = draft.add_direct(CX, description="通槽中心 X")
    pCY = draft.add_direct(CY, description="通槽中心 Y")
    if CS is not None:
        pCS = draft.add_direct(CS, description="图标注 cutout_size（正方形通槽边长）")
    pHD = draft.add_direct(HD, description="通孔直径（4×Ø）")
    pHX1 = draft.add_direct(HX1, description="左列孔 X 坐标")
    pHX2 = draft.add_direct(HX2, description="右列孔 X 坐标")
    pHY1 = draft.add_direct(HY1, description="下排孔 Y 坐标")
    pHY2 = draft.add_direct(HY2, description="上排孔 Y 坐标")

    slot_deriv = (
        f"通槽中心 = (cutout_x, cutout_y) = ({_fmt(cx)}, {_fmt(cy)})；截面 cutout_length×cutout_width = "
        f"{_fmt(cl)}×{_fmt(cw)} mm，沿 Z 向贯穿块高 {_fmt(Hv)} mm（{clar.get('shape')}）"
    )
    hole_deriv = (
        f"4×Ø{_fmt(hd)} 通孔（Z 向贯穿）：孔心 = (hole_x1, hole_y1) = ({_fmt(x1)}, {_fmt(y1)})、"
        f"(hole_x2, hole_y1) = ({_fmt(x2)}, {_fmt(y1)})、(hole_x1, hole_y2) = ({_fmt(x1)}, {_fmt(y2)})、"
        f"(hole_x2, hole_y2) = ({_fmt(x2)}, {_fmt(y2)})"
    )
    draft.add_derived_item("F2", "slot_centre_xy_mm", [_clean_num(cx), _clean_num(cy)], "mm", slot_deriv)
    draft.add_derived_item("F3", "hole_centres_xy_mm", [[_clean_num(x1), _clean_num(y1)], [_clean_num(x2), _clean_num(y1)], [_clean_num(x1), _clean_num(y2)], [_clean_num(x2), _clean_num(y2)]], "mm", hole_deriv)
    draft.features.append(
        {
            "id": "F1",
            "type": "box",
            "params": {
                "length": {"param": pL["name"]},
                "width": {"param": pW["name"]},
                "height": {"param": pH["name"]},
            },
            "derived": False,
        }
    )
    draft.features.append(
        {
            "id": "F2",
            "type": "through_slot",
            "params": {"length": {"param": pCL["name"]}, "width": {"param": pCW["name"]}},
            "positions": {"kind": "explicit_xy", "points": [{"x": {"param": pCX["name"]}, "y": {"param": pCY["name"]}}]},
            "axis": "z",
            "derived": True,
            "derivation": slot_deriv,
        }
    )
    draft.features.append(
        {
            "id": "F3",
            "type": "through_hole",
            "params": {"diameter": {"param": pHD["name"]}},
            "positions": {
                "kind": "explicit_xy",
                "points": [
                    {"x": {"param": pHX1["name"]}, "y": {"param": pHY1["name"]}},
                    {"x": {"param": pHX2["name"]}, "y": {"param": pHY1["name"]}},
                    {"x": {"param": pHX1["name"]}, "y": {"param": pHY2["name"]}},
                    {"x": {"param": pHX2["name"]}, "y": {"param": pHY2["name"]}},
                ],
            },
            "axis": "z",
            "derived": True,
            "derivation": hole_deriv,
        }
    )
    draft.summary = (
        f"{_fmt(Lv)}×{_fmt(Wv)}×{_fmt(Hv)} mm 桥接块：{_fmt(cl)}×{_fmt(cw)} mm 方形通槽沿 Z 贯穿（槽中心 {_fmt(cx)}, {_fmt(cy)}）；"
        f"4×Ø{_fmt(hd)} 通孔位于 ({_fmt(x1)}, {_fmt(y1)})、({_fmt(x2)}, {_fmt(y1)})、({_fmt(x1)}, {_fmt(y2)})、({_fmt(x2)}, {_fmt(y2)})（用户澄清后唯一确定）"
    )
    return draft


def _map_unknown(roles: Mapping[str, dict[str, Any]], dims: Sequence[Mapping[str, Any]]) -> _Draft:
    draft = _Draft("unknown", "custom", "未识别几何族")
    draft.question(
        "参数/尺寸语义无法归入受支持的几何族（plate / flange / disk / shaft / bushing / heat_sink / counterbore_plate）："
        "请补充零件类型说明（part_description）或绑定参数名（长度/宽度/厚度/孔径等）。"
    )
    return draft


# ---------------------------------------------------------------------------
# Public core mapping function (no image_id accepted by design)
# ---------------------------------------------------------------------------
def map_dimensions_and_parameters(
    parameters: Sequence[Mapping[str, Any]] | None,
    dimensions: Sequence[Mapping[str, Any]] | None = None,
    *,
    part_description: str | None = None,
    evidence: Sequence[Mapping[str, Any]] | None = None,
    input_mode: str | None = None,
) -> DrawingToSpecResult:
    """Map drawing-read parameters + dimensions to enriched v2 and downgraded v1.

    Order-independent.  There is deliberately NO ``image_id`` / filename
    parameter here: classification, readiness, features and open_questions rely
    strictly on parameter/dimension semantics.
    """
    params = _normalize_parameters(parameters)
    dims = _normalize_dimensions(dimensions)
    desc = str(part_description or "").strip()

    ev_list, ev_map = _build_evidence(evidence)
    first_ev = ev_list[0]["id"]

    # Attach remapped evidence refs to the normalised parameters.
    for p in params:
        raw_ref = p.get("evidence_ref")
        p["evidence_ref"] = ev_map.get(raw_ref, first_ev) if isinstance(raw_ref, str) else first_ev

    # ---- role binding (semantic only) ------------------------------------
    roles: dict[str, dict[str, Any]] = {}
    role_questions: list[str] = []
    unknown_params: list[str] = []
    for p in params:
        role = _role_for_param(p["raw_name"])
        p["role"] = role
        if role == "unknown":
            unknown_params.append(p["raw_name"])
            continue
        if role in roles:
            other = roles[role]["raw_name"]
            role_questions.append(
                f"参数语义冲突：{other!r} 与 {p['raw_name']!r} 都映射到角色 {role}，无法区分哪个是图纸标注值。"
            )
            continue
        roles[role] = p

    # Context-aware role disambiguation: a rectangular plate whose holes are
    # named bolt_hole_diameter / bolt_hole_count (no PCD, no outer_d, no
    # hole_d) uses the bolt_hole_* names as a naming drift for the generic
    # plate corner-hole roles. Flange/disk shapes carry pcd/outer_d and are
    # untouched by this branch.
    if (
        "pcd" not in roles
        and "outer_d" not in roles
        and "hole_d" not in roles
        and "bolt_d" in roles
        and "length" in roles
        and "width" in roles
    ):
        roles["hole_d"] = roles.pop("bolt_d")
        if "bolt_count" in roles:
            roles["hole_count"] = roles.pop("bolt_count")

    family = _classify(roles, dims, desc)

    # ---- family mapping ---------------------------------------------------
    if family == "plate":
        draft = _map_plate(roles, dims)
    elif family in ("flange", "disk"):
        draft = _map_flange_disk(roles, dims, family)
    elif family == "shaft":
        draft = _map_shaft(roles, dims)
    elif family == "bushing":
        draft = _map_bushing(roles, dims)
    elif family == "counterbore_plate":
        draft = _map_counterbore_plate(roles, dims)
    elif family == "heat_sink":
        draft = _map_heat_sink(roles, dims, desc)
    elif family == "bracket":
        draft = _map_bracket(roles, dims, desc)
    elif family == "enclosure":
        draft = _map_enclosure(roles, dims, desc)
    elif family == "bridge_block":
        draft = _map_bridge_block(roles, dims, desc)
    else:
        draft = _map_unknown(roles, dims)

    questions: list[str] = []
    for q in role_questions:
        if q not in questions:
            questions.append(q)
    for q in draft.questions:
        if q not in questions:
            questions.append(q)

    # Families that may become ready only after an explicit user clarification
    # (bracket / enclosure / bridge_block) are strict about unused/unknown
    # parameters only once the clarified path was taken.
    strict_family = family in _READY_FAMILIES or (family in _CLARIFIABLE and bool(getattr(draft, "clarified", False)))

    # unknown parameters / unconsumed parameters (strict for only the ready-capable families)
    if unknown_params:
        if strict_family:
            questions.append("存在未识别语义的参数：" + "、".join(sorted(unknown_params)) + "，无法映射到几何特征。")
    if strict_family and draft.params:
        unused = [p["raw_name"] for p in params if p["raw_name"] not in draft.used_params]
        if unused:
            questions.append("存在未被几何映射消费的参数：" + "、".join(sorted(set(unused))) + "。")

    # ---- dimension accounting (1:1 multiset) -----------------------------
    # Every mapped parameter counts as a known linear quantity, plus derived
    # linear parameters; remaining claimed dimensions must be explained 1:1.
    known_linear = [
        float(p["value"])
        for p in params
        if p.get("role") not in (None, "unknown") and p.get("role") not in _COUNT_ROLES and p.get("role") not in _DEG_ROLES
    ]
    known_linear.extend(float(p["value"]) for p in draft.params if p.get("derived") and p.get("unit") == "mm")
    known_linear.extend(draft.known_linear)
    unbound = _account_dimensions(dims, known_linear)
    if unbound:
        questions.append(
            f"存在 {len(unbound)} 条未绑定裸尺寸：{_format_unbound(unbound)} mm（无法一一对应到任何参数或推导量）。"
        )

    ready = bool((family in _READY_FAMILIES or (family in _CLARIFIABLE and bool(getattr(draft, "clarified", False)))) and not questions)

    # ---- assemble enriched PartSpec v2 ------------------------------------
    pname_set = {p["name"] for p in draft.params}
    all_param_names = sorted(pname_set)
    # count-unit parameters are skipped by the v1 downgrade (the count lives in
    # the feature positions), so assumptions must not reference them
    linear_param_names = sorted(p["name"] for p in draft.params if p.get("unit") != "count")
    user_names = sorted(p["name"] for p in draft.params if p.get("source") == "user_clarification")
    derived_names = sorted(p["name"] for p in draft.params if p.get("derived") is True)
    drawing_names = sorted(
        p["name"]
        for p in draft.params
        if p.get("source") != "user_clarification" and p.get("derived") is not True
    )

    # assumptions: min_wall default + provenance + derived summary
    assumptions: list[dict[str, Any]] = []
    assumptions.append(
        {
            "id": "A1",
            "text": "未指定最小壁厚要求，采用默认 min_wall=1.0 mm（次要默认约束，留痕不阻塞）",
            "source": "ai_default",
            "affects": ["min_wall"],
        }
    )
    if all_param_names:
        if user_names:
            a2_text = (
                "L3 图纸映射 + 用户澄清：图纸提取参数（provenance=drawing / source=image_estimate）："
                + "、".join(drawing_names)
                + "；人工确认参数（provenance=user_clarification / source=user_clarification / confirmed=true）："
                + "、".join(user_names)
                + "。用户确认值绝未伪装成图纸提取值；推导量公式见 derived_items。"
            )
        else:
            a2_text = (
                "L3 图纸映射：参数值取自图纸读取（image_estimate）并经几何语义/唯一性门禁接受为名义尺寸，"
                "未经用户逐项确认；推导量的公式见 derived_items。"
            )
        assumptions.append(
            {
                "id": "A2",
                "text": a2_text[:500],
                "source": "user" if user_names else "ai_default",
                "affects": ([n for n in (user_names + drawing_names) if n in linear_param_names] if user_names else list(linear_param_names)),
            }
        )
    if draft.derived:
        ref_ids: list[str] = []
        for f in draft.features:
            fid = f.get("id")
            if fid and any(str(d.get("target", "")).find(fid) >= 0 for d in draft.derived):
                ref_ids.append(fid)
        for p in draft.params:
            if p.get("derived") and any(p["name"] in str(d.get("target", "")) for d in draft.derived):
                ref_ids.append(p["name"])
        for rel in sorted({str(d.get("target", "")) for d in draft.derived}):
            for part in rel.split(","):
                part = part.strip()
                if part in {f.get("id") for f in draft.features} or part in pname_set:
                    ref_ids.append(part)
        ref_ids = sorted(set(r for r in ref_ids if r in pname_set or r in {f.get("id") for f in draft.features}))
        summary_bits = []
        for d in draft.derived:
            vtxt = _fmt(d["value"]) if not isinstance(d["value"], (list, dict)) else str(d["value"])
            summary_bits.append(f"{d['id']} {d['target']}.{d['field']}={vtxt}")
        txt = "推导量（derived=true）：" + "；".join(summary_bits)
        if len(txt) > 500:
            txt = txt[:497] + "..."
        if ref_ids:
            assumptions.append({"id": "A3", "text": txt, "source": "ai_default", "affects": ref_ids})

    constraints = [
        {"id": "min_wall", "kind": "min_wall", "value": 1.0, "unit": "mm", "source": "ai_default", "confirmed": False}
    ]

    spec_v2: dict[str, Any] = {
        "schema_version": "2.0",
        "input_mode": input_mode if input_mode in ("text", "image", "text_and_image") else "image",
        "part_type": draft.part_type,
        "title": draft.title,
        "summary": draft.summary or draft.title,
        "geometry_family": family,
        "ready": ready,
        "open_questions": list(questions),
        "parameters": sorted(draft.params, key=lambda p: p["name"]),
        "constraints": constraints,
        "features": draft.features,
        "assumptions": assumptions,
        "derived_items": draft.derived,
        "evidence": ev_list,
        "clarified": bool(getattr(draft, "clarified", False) or user_names),
        "provenance": {
            "drawing": drawing_names,
            "user_clarification": user_names,
            "derived": derived_names,
            "labels": {
                "drawing": "图纸提取 (drawing)",
                "user_clarification": "人工确认 (user_clarification)",
                "derived": "推导 (derived, 公式见 derived_items)",
            },
        },
    }

    spec_v1 = downgrade_enriched_v2_to_v1(spec_v2) if ready else None
    return DrawingToSpecResult(
        geometry_family=family,
        ready=ready,
        open_questions=list(questions),
        spec_v2=spec_v2,
        spec_v1=spec_v1,
        derived_items=list(draft.derived),
    )


def map_prediction_record(record: Mapping[str, Any]) -> DrawingToSpecResult:
    """Map one drawing-reading prediction record (as in the fixtures JSON)."""
    if not isinstance(record, Mapping):
        raise TypeError("prediction record must be a mapping")
    spec = record.get("spec") if isinstance(record.get("spec"), Mapping) else record
    params = spec.get("parameters") if isinstance(spec.get("parameters"), Sequence) else []
    dims = record.get("claimed_dims") if isinstance(record.get("claimed_dims"), Sequence) else []
    raw_evidence = spec.get("evidence") if isinstance(spec.get("evidence"), Sequence) else []
    desc = spec.get("part_description") or record.get("part_description")
    image_id = record.get("image_id")
    input_mode = spec.get("input_mode") if isinstance(spec.get("input_mode"), str) else None
    # provenance passthrough only: fill missing evidence image ids from the record
    evidence = []
    for ev in raw_evidence:
        if not isinstance(ev, Mapping):
            continue
        item = dict(ev)
        if not item.get("image_id") and isinstance(image_id, str):
            item["image_id"] = image_id
        evidence.append(item)
    return map_dimensions_and_parameters(
        params,
        dims,
        part_description=desc if isinstance(desc, str) else None,
        evidence=evidence,
        input_mode=input_mode,
    )


# ---------------------------------------------------------------------------
# v2 -> v1 downgrade (strict v1.0 PartSpec)
# ---------------------------------------------------------------------------
def downgrade_enriched_v2_to_v1(enriched_v2: Mapping[str, Any]) -> dict[str, Any] | None:
    """Strip L3 enrichment and emit a strict PartSpec v1.0 document.

    Returns ``None`` when ``ready`` is not true (never downgrades an ambiguous
    drawing).  Critical parameters accepted by the L3 uniqueness gate become
    ``source=user, confirmed=true`` (the same convention as the existing
    ``ais.spec.v2_compat.downgrade_v2_to_v1`` for accepted image estimates),
    with provenance recorded in ``assumptions``.  The result is intended to pass
    the untouched ``ais.spec.validate_spec``.
    """
    if not isinstance(enriched_v2, Mapping) or not enriched_v2.get("ready"):
        return None

    params: list[dict[str, Any]] = []
    for p in enriched_v2.get("parameters") or []:
        if not isinstance(p, Mapping):
            continue
        if p.get("unit") == "count":
            continue  # counts live inside feature positions in v1.0
        unit = p.get("unit") if p.get("unit") in ("mm", "deg") else "mm"
        val = p.get("value")
        lo = p.get("min")
        hi = p.get("max")
        params.append(
            {
                "name": str(p.get("name")),
                "value": val,
                "unit": unit,
                "min": float(lo) if _is_num(lo) else 0.0,
                "max": float(hi) if _is_num(hi) else max(float(val) * 10.0, 100.0),
                "description": str(p.get("description") or p.get("name")),
                "source": "user",
                "confirmed": True,
                "criticality": p.get("criticality") if p.get("criticality") in ("critical", "secondary") else "critical",
            }
        )
    params.sort(key=lambda r: r["name"])

    features: list[dict[str, Any]] = []
    for f in enriched_v2.get("features") or []:
        if not isinstance(f, Mapping):
            continue
        if f.get("type") not in _V1_FEATURE_TYPES:
            # enrichment-only annotation (e.g. enclosure_cavity) — not a PartSpec v1.0 feature type
            continue
        clean: dict[str, Any] = {"id": f.get("id"), "type": f.get("type"), "params": copy.deepcopy(f.get("params") or {})}
        if "positions" in f and f.get("positions") is not None:
            clean["positions"] = copy.deepcopy(f["positions"])
        if "axis" in f and f.get("axis") in ("x", "y", "z"):
            clean["axis"] = f["axis"]
        features.append(clean)

    constraints: list[dict[str, Any]] = []
    for c in enriched_v2.get("constraints") or []:
        if not isinstance(c, Mapping):
            continue
        constraints.append(
            {
                "id": c.get("id"),
                "kind": c.get("kind"),
                "value": c.get("value"),
                "unit": c.get("unit"),
                "source": c.get("source") if c.get("source") in ("user", "ai_default") else "ai_default",
                "confirmed": bool(c.get("confirmed")),
            }
        )

    assumptions: list[dict[str, Any]] = []
    for a in enriched_v2.get("assumptions") or []:
        if not isinstance(a, Mapping):
            continue
        assumptions.append(
            {
                "id": a.get("id"),
                "text": str(a.get("text"))[:500],
                "source": a.get("source") if a.get("source") in ("user", "ai_default") else "ai_default",
                "affects": list(a.get("affects") or []),
            }
        )

    v1: dict[str, Any] = {
        "schema_version": "1.0",
        "part_type": enriched_v2.get("part_type") or "custom",
        "title": str(enriched_v2.get("title") or "L3 mapped part")[:120],
        "summary": str(enriched_v2.get("summary") or "")[:1000],
        "parameters": params,
        "constraints": constraints,
        "features": features,
        "assumptions": assumptions,
        "open_questions": [],
    }
    return v1
