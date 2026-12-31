"""Hardcoded C1-C5 self-check assertions (docs/ARCHITECTURE.md §6.2).

Hardcoded in code, never configurable off, thresholds immutable:

  C1  solid closed / manifold / valid   (gate)  solid.is_valid + shell.is_manifold
                                                 + solid.volume > 0 + STL watertight
                                                 (NEVER uses ``is_closed`` — 1D only)
  C2  volume & bounding box             (gate)  bbox each axis ≤ 0.01 mm; volume
                                                 analytic ≤ 0.5% else step-vs-model ≤1e-6
  C3  key dimensions B-rep measured     (gate)  bbox dims + fillet radius etc ≤ 0.01 mm
  C4  holes: count / diameter / centre  (gate)  ≤ 0.01 mm after merging half faces
  C5  minimum wall thickness            (gate)  DECLARED wall thickness from PartSpec
                                                 measured exactly on B-rep ≤ 0.01 mm;
                                                 not_applicable when spec declares none
  C5-approx  arbitrary-shape min wall   (warning ONLY, approximate=True) raycast
             sampling; never a gate, never triggers repair, never in pass rate.
"""

from __future__ import annotations

import math
import re
from typing import Any

from ais.checks import wall_thickness as _wall_approx
from ais.checks.analytic import analytic_volume
from ais.engines.base import CheckResult, MeasurementReport, ValidationReport

TOL_LINEAR_MM = 0.01
TOL_VOLUME_ANALYTIC = 0.005  # 0.5 %
TOL_VOLUME_SANITY = 1e-6
DECLARED_WALL_PARAM_NAMES = ("wall_thickness",)

AXIS_VECTORS = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}

# Parameter names that declare the *overall* axial extent of a coaxial body
# (e.g. total_length, overall_length, full_height). When a coaxial cylinder/tube
# height references such a parameter, the spec uses the "envelope + details"
# notation (P05/P07 reference specs); otherwise coaxial cylinders are assumed
# to be stacked end-to-end (sum of heights, e.g. stepped shaft 20 + 60 + 20).
_TOTAL_EXTENT_NAME_RE = re.compile(
    r"^(?:(?:total|overall|full|whole|part|shaft|axle|envelope|complete)_?(?:length|len|height))$"
)


def _res(vref: Any, pmap: dict[str, float]) -> float:
    if isinstance(vref, dict):
        if "param" in vref:
            return float(pmap[vref["param"]])
        if "literal" in vref:
            return float(vref["literal"])
    raise TypeError(f"invalid ValueRef: {vref!r}")


def _spec_parts(spec: dict[str, Any]) -> dict[str, Any]:
    pmap = {p["name"]: float(p["value"]) for p in spec.get("parameters", [])}
    features = spec.get("features", [])
    boxes: list[dict[str, Any]] = []
    box_arrays: list[dict[str, Any]] = []
    cyls: list[dict[str, Any]] = []
    cyl: dict[str, Any] | None = None
    for f in features:
        fp = f.get("params", {})
        if f["type"] == "box":
            boxes.append(
                {
                    "id": f["id"],
                    "L": _res(fp["length"], pmap),
                    "W": _res(fp["width"], pmap),
                    "H": _res(fp["height"], pmap),
                    "height_ref": fp.get("height"),
                }
            )
        elif f["type"] == "box_array":
            pos = f.get("positions", {}) or {}
            pitch_param = pos.get("pitch_param")
            pitch = pmap.get(pitch_param) if pitch_param is not None else None
            box_arrays.append(
                {
                    "id": f["id"],
                    "L": _res(fp["length"], pmap),
                    "W": _res(fp["width"], pmap),
                    "H": _res(fp["height"], pmap),
                    "count": int(pos.get("count", 1) or 1),
                    "axis": pos.get("axis", "z"),
                    "pitch": float(pitch) if pitch is not None else None,
                    "centered": bool(pos.get("centered", True)),
                }
            )
        elif f["type"] in ("cylinder", "tube"):
            dkey = "outer_diameter" if f["type"] == "tube" else "diameter"
            entry = {
                "id": f["id"],
                "type": f["type"],
                "D": _res(fp[dkey], pmap),
                "H": _res(fp["height"], pmap),
                "inner": _res(fp["inner_diameter"], pmap) if f["type"] == "tube" else None,
                "axis": f.get("axis", "z"),
                "height_ref": fp["height"],
            }
            cyls.append(entry)
            if cyl is None:
                cyl = entry
    return {"pmap": pmap, "features": features, "boxes": boxes, "cyl": cyl, "cyls": cyls, "box_arrays": box_arrays}


def _is_total_extent_ref(vref: Any) -> bool:
    """True when a height ValueRef points at an overall-length parameter."""
    return isinstance(vref, dict) and "param" in vref and bool(_TOTAL_EXTENT_NAME_RE.match(str(vref["param"])))


def _coaxial_axial_extent(group: list[dict[str, Any]]) -> float:
    """Axial length of coaxial cylinder/tube features on one axis.

    PartSpec v1.0 has no axial-offset field, so two notations are possible:

    * **stacked segments** (default): the segment heights add end-to-end along
      the axis, e.g. a stepped shaft 20 + 60 + 20 = 100 mm. Taking ``max(H)``
      here was the P05 false positive (it expected 60 mm for a 100 mm shaft).
    * **declared envelope + details**: one feature's height directly references
      an overall-length parameter (total_length / overall_length / full_height
      ...), as in the P05/P07 reference specs; that parameter IS the axial
      envelope and the other coaxial features are details inside it.

    Heuristic limit: the envelope form is recognised by the parameter NAME of
    the height reference (the only structural cue PartSpec v1.0 carries). A
    spec that stacks segments while naming one of them ``total_length`` would
    be read as an envelope; a spec that overlaps a flange inside an unnamed
    envelope without a ``total_*`` parameter would be read as stacked.
    """
    heights = [float(c["H"]) for c in group]
    if len(group) == 1:
        return heights[0]
    declared = [float(c["H"]) for c in group if _is_total_extent_ref(c.get("height_ref"))]
    if declared:
        return max(declared)
    return sum(heights)


def _envelope_assumption(code: str, axis: str, message: str, *, conservative: bool) -> dict[str, Any]:
    """Structured marker for an envelope reading that is not exact.

    ``conservative=True`` means the value is the strict reading of an ambiguous
    PartSpec (the gate will refuse a smaller envelope instead of silently
    accepting it); ``False`` records a modelling convention that the spec
    format cannot express (e.g. boxes sharing the min corner in X/Y).
    """
    return {"code": code, "axis": axis, "message": message, "conservative": bool(conservative)}


def _box_envelope(info: dict[str, Any]) -> tuple[list[float], list[dict[str, Any]]]:
    """Box / box_array envelope with explicit assumption records (#131-1).

    Determinable pieces (exact):

    * single ``box``: (length, width, height).
    * ``box_array``: the array extent along ``positions.axis`` is exactly
      ``(count - 1) * pitch + size_along_axis``; each array sits on top of the
      base box (fins convention, P09), so Z adds the array's local Z extent.
      A ``centered=true`` array is symmetric about the part centre on its axis,
      so the axis envelope is ``max(base_extent, span)``; a ``centered=false``
      array starts at the origin and extends +axis, so its reach is the full
      span from the origin (conservative: no start-offset field exists).

    Ambiguous pieces (recorded in ``assumptions``, never silently maxed):

    * multiple ``box`` with a height referencing a ``total_*`` parameter:
      that parameter is the declared Z envelope (m3-v2 "envelope + details"
      notation, P02 L-bracket); other boxes are details inside it.
    * multiple ``box`` without offset field and without a ``total_*`` height:
      Z is read as axial stacking ``sum(height)`` (same default as coaxial
      cylinder/tube stacking). This is a **conservative boundary**: the old
      ``max(height)`` let a squished stacked model pass (false positive).
    * X/Y of multiple boxes: ``max(length)`` / ``max(width)`` under the
      shared-min-corner convention; PartSpec v1.0 has no box offset field, so
      this is always flagged.
    """
    boxes = info["boxes"]
    arrays = info.get("box_arrays") or []
    assumptions: list[dict[str, Any]] = []

    if boxes:
        Ls = [float(b["L"]) for b in boxes]
        Ws = [float(b["W"]) for b in boxes]
        Hs = [float(b["H"]) for b in boxes]
        L = max(Ls)
        W = max(Ws)
        if len(boxes) == 1:
            H = Hs[0]
        else:
            declared = [float(b["H"]) for b in boxes if _is_total_extent_ref(b.get("height_ref"))]
            if declared:
                H = max(declared)
                assumptions.append(
                    _envelope_assumption(
                        "BOX_DECLARED_TOTAL_HEIGHT",
                        "Z",
                        f"multi-box: Z envelope={H:g} mm comes from a declared total-extent height parameter; other boxes are details inside it",
                        conservative=False,
                    )
                )
            else:
                H = sum(Hs)
                assumptions.append(
                    _envelope_assumption(
                        "MULTI_BOX_Z_STACKED",
                        "Z",
                        f"multi-box (no offset field, no total_* height): Z read as stacked sum(height)={H:g} mm "
                        f"(conservative boundary; shared-min-corner reading would be {max(Hs):g} mm)",
                        conservative=True,
                    )
                )
            if any(abs(v - Ls[0]) > 1e-9 for v in Ls):
                assumptions.append(
                    _envelope_assumption(
                        "MULTI_BOX_SHARED_MIN_CORNER_X",
                        "X",
                        f"multi-box: X envelope=max(length)={L:g} mm assumes boxes share the min corner in X "
                        "(PartSpec v1.0 has no box offset field)",
                        conservative=False,
                    )
                )
            if any(abs(v - Ws[0]) > 1e-9 for v in Ws):
                assumptions.append(
                    _envelope_assumption(
                        "MULTI_BOX_SHARED_MIN_CORNER_Y",
                        "Y",
                        f"multi-box: Y envelope=max(width)={W:g} mm assumes boxes share the min corner in Y "
                        "(PartSpec v1.0 has no box offset field)",
                        conservative=False,
                    )
                )
    else:
        L = W = H = 0.0

    if arrays:
        if len(arrays) > 1:
            assumptions.append(
                _envelope_assumption(
                    "MULTI_BOX_ARRAY_COPLANAR",
                    "Z",
                    "multiple box_array features: each array is treated as sitting on the base top; Z takes the tallest one",
                    conservative=False,
                )
            )
        z_extra = 0.0
        for a in arrays:
            axis = a.get("axis") if a.get("axis") in ("x", "y", "z") else "z"
            count = max(1, int(a.get("count") or 1))
            pitch = a.get("pitch")
            centered = bool(a.get("centered", True))
            size_along = {"x": float(a["L"]), "y": float(a["W"]), "z": float(a["H"])}[axis]
            if count > 1 and pitch is None:
                span = size_along
                assumptions.append(
                    _envelope_assumption(
                        "BOX_ARRAY_PITCH_UNRESOLVED",
                        axis.upper(),
                        f"box_array {a['id']}: pitch parameter could not be resolved; extent falls back to a single item",
                        conservative=False,
                    )
                )
            else:
                span = (count - 1) * float(pitch or 0.0) + size_along
            sx = span if axis == "x" else float(a["L"])
            sy = span if axis == "y" else float(a["W"])
            sz_local = span if axis == "z" else float(a["H"])
            L = max(L, sx)
            W = max(W, sy)
            z_extra = max(z_extra, sz_local)
            if count > 1 and axis in ("x", "y") and not centered:
                assumptions.append(
                    _envelope_assumption(
                        "BOX_ARRAY_ORIGIN_ANCHORED",
                        axis.upper(),
                        f"box_array {a['id']}: centered=false, first instance assumed anchored at the origin and extending +{axis}; "
                        f"reach=(count-1)*pitch+size={span:g} mm (PartSpec v1.0 has no array start-offset field)",
                        conservative=True,
                    )
                )
            if count > 1 and axis == "z":
                assumptions.append(
                    _envelope_assumption(
                        "BOX_ARRAY_Z_STACKED",
                        "Z",
                        f"box_array {a['id']}: axis=z, array stacked above the base top, Z extent=(count-1)*pitch+height={span:g} mm",
                        conservative=True,
                    )
                )
        H = H + z_extra

    return [L, W, H], assumptions


def expected_bbox_envelope(spec: dict[str, Any]) -> dict[str, Any]:
    """Nominal bbox plus derivation metadata (``expected_bbox`` with assumptions).

    Returns ``{"bbox", "base", "exact", "conservative", "assumptions"}``:

    * ``exact``: every axis was derived without any assumption marker.
    * ``conservative``: at least one ambiguous reading uses the strict
      (no-false-positive) boundary instead of the lenient ``max``.
    * ``assumptions``: list of ``{code, axis, message, conservative}`` records;
      ``check_c2`` / ``check_c3`` copy them into their ``details`` and append
      an ``ENVELOPE ASSUMPTION`` note to the check message, so nothing is
      silently maxed.
    """
    info = _spec_parts(spec)
    if info["boxes"]:
        bbox, assumptions = _box_envelope(info)
        return {
            "bbox": bbox,
            "base": "box",
            "exact": not assumptions,
            "conservative": any(a["conservative"] for a in assumptions),
            "assumptions": assumptions,
        }
    if info["cyls"]:
        groups: dict[str, list[dict[str, Any]]] = {"x": [], "y": [], "z": []}
        for c in info["cyls"]:
            axis = c.get("axis", "z")
            groups[axis if axis in groups else "z"].append(c)
        extent = {"x": 0.0, "y": 0.0, "z": 0.0}
        assumptions = []
        for axis, group in groups.items():
            if not group:
                continue
            d_max = max(float(c["D"]) for c in group)
            axial = _coaxial_axial_extent(group)
            if len(group) > 1 and not any(_is_total_extent_ref(c.get("height_ref")) for c in group):
                # Default stacked reading of multi-segment coaxial cylinder/tube:
                # PartSpec v1.0 has no axial-offset field, so heights are summed
                # end-to-end. Values are unchanged; the reading is recorded as a
                # conservative (no-false-positive) boundary instead of being silent.
                heights = [float(c["H"]) for c in group]
                assumptions.append(
                    _envelope_assumption(
                        "CYL_COAXIAL_Z_STACKED",
                        axis.upper(),
                        f"{len(group)} coaxial {info['cyls'][0]['type']} features on {axis.upper()} axis "
                        f"(no offset field, no total_* height): axial envelope read as stacked "
                        f"sum(height)={axial:g} mm (conservative boundary; max(height) would be {max(heights):g} mm)",
                        conservative=True,
                    )
                )
            for ax in ("x", "y", "z"):
                extent[ax] = max(extent[ax], axial if ax == axis else d_max)
        return {
            "bbox": [extent["x"], extent["y"], extent["z"]],
            "base": info["cyls"][0]["type"],
            "exact": not assumptions,
            "conservative": any(a["conservative"] for a in assumptions),
            "assumptions": assumptions,
        }
    return {"bbox": [0.0, 0.0, 0.0], "base": "unknown", "exact": False, "conservative": False, "assumptions": []}


def expected_bbox(spec: dict[str, Any]) -> tuple[list[float], str]:
    """Nominal bbox from PartSpec + base kind ('box' | 'cylinder' | 'tube').

    Box / box_array envelopes are computed in ``_box_envelope``; call
    ``expected_bbox_envelope`` when the assumption markers are needed.
    """
    env = expected_bbox_envelope(spec)
    return env["bbox"], env["base"]


def _envelope_note(env: dict[str, Any]) -> str:
    if not env.get("assumptions"):
        return ""
    return " | ENVELOPE ASSUMPTION: " + "; ".join(f"[{a['code']}] {a['message']}" for a in env["assumptions"])


# Tolerance for coalescing expected holes that describe one physical bore
# (#185): radial axis-line distance, diameter difference, axial continuity.
COAXIAL_HOLE_MERGE_TOL_MM = 0.05


def _coaxial_axial_intervals(cyls: list[dict[str, Any]]) -> dict[str, tuple[float, float]]:
    """Axial interval ``[z0, z1]`` of each coaxial cylinder/tube feature.

    PartSpec v1.0 has no axial-offset field, so the two readings of
    ``_coaxial_axial_extent`` are applied per axis direction:

    * **declared envelope + details**: when a feature's height references a
      ``total_*`` parameter, that value is the axial envelope ``[0, E]`` and
      the other coaxial features are details anchored at the envelope start
      ``[0, H]`` (P05/P07 reference notation, e.g. the P07 flange lives at
      z = 0..6 inside the 40 mm tube).
    * **stacked segments** (default): features stack end-to-end in feature
      order, ``[cursor, cursor + H]``. A solid ``cylinder`` advances the
      cursor too, so two same-axis tubes separated by a solid segment keep a
      real axial gap between their bores.
    """
    by_axis: dict[str, list[dict[str, Any]]] = {}
    for c in cyls:
        axis = c.get("axis", "z")
        by_axis.setdefault(axis if axis in ("x", "y", "z") else "z", []).append(c)
    intervals: dict[str, tuple[float, float]] = {}
    for group in by_axis.values():
        declared = [float(c["H"]) for c in group if _is_total_extent_ref(c.get("height_ref"))]
        if declared:
            env = max(declared)
            for c in group:
                intervals[c["id"]] = (0.0, max(0.0, min(float(c["H"]), env)))
        else:
            cursor = 0.0
            for c in group:
                h = float(c["H"])
                intervals[c["id"]] = (cursor, cursor + h)
                cursor += h
    return intervals


def _hole_axis_point(desc: dict[str, Any], bbox: list[float]) -> tuple[float, float]:
    """Perpendicular (plane) coordinates of a hole's axis line.

    Expected-hole u/v are stored either relative to the axis / bbox centre
    (``origin == "center"``) or to the bbox min corner (``origin == "corner"``).
    Both frames are converted to the same absolute frame so radial distance
    between two descriptors can be compared.
    """
    axis = desc["axis"]
    if axis == "z":
        idx = (0, 1)
    elif axis == "y":
        idx = (0, 2)
    elif axis == "x":
        idx = (1, 2)
    else:
        raise ValueError(axis)
    if desc["origin"] == "center":
        return (float(bbox[idx[0]]) / 2.0 + float(desc["u"]), float(bbox[idx[1]]) / 2.0 + float(desc["v"]))
    return (float(desc["u"]), float(desc["v"]))


def _axial_overlap_or_contiguous(
    a: tuple[float, float] | None, b: tuple[float, float] | None, tol: float
) -> bool:
    """True when two axial intervals overlap or touch within ``tol``.

    ``None`` marks a through hole (spans the whole axis), so it overlaps any
    interval on the same axis line.
    """
    if a is None or b is None:
        return True
    return a[0] <= b[1] + tol and b[0] <= a[1] + tol


def _counterbores_compatible(a: dict[str, Any] | None, b: dict[str, Any] | None, tol: float) -> bool:
    if a is None or b is None:
        return True
    return abs(float(a["diameter"]) - float(b["diameter"])) <= tol and abs(float(a["depth"]) - float(b["depth"])) <= tol


def _dedupe_coaxial_holes(
    entries: list[tuple[dict[str, Any], tuple[float, float] | None]], bbox: list[float]
) -> list[dict[str, Any]]:
    """Merge expected-hole descriptors for the same physical bore (#185).

    Two descriptors merge only when ALL three conditions hold:

    1. same axis line: same axis direction and radial distance of the axis
       lines <= ``COAXIAL_HOLE_MERGE_TOL_MM``;
    2. same diameter: difference <= tolerance;
    3. axial intervals overlap or are contiguous (touching within tolerance).

    Distinct-position holes, stepped coaxial bores with different diameters,
    and coaxial same-diameter bores with a clear axial gap therefore stay
    separate. Merged descriptors keep the first feature's label/u/v/origin;
    the axial interval is the union of the cluster (``None`` when one member
    is a through hole).
    """
    tol = COAXIAL_HOLE_MERGE_TOL_MM
    clusters: list[dict[str, Any]] = []
    for desc, interval in entries:
        xy = _hole_axis_point(desc, bbox)
        target = None
        for cl in clusters:
            if cl["desc"]["axis"] != desc["axis"]:
                continue
            if math.hypot(cl["xy"][0] - xy[0], cl["xy"][1] - xy[1]) > tol:
                continue
            if abs(float(cl["desc"]["diameter"]) - float(desc["diameter"])) > tol:
                continue
            if not _axial_overlap_or_contiguous(cl["interval"], interval, tol):
                continue
            if not _counterbores_compatible(cl["counterbore"], desc["counterbore"], tol):
                continue
            target = cl
            break
        if target is None:
            clusters.append(
                {
                    "desc": dict(desc),
                    "xy": xy,
                    "interval": interval,
                    "counterbore": desc["counterbore"],
                }
            )
        else:
            if target["interval"] is not None and interval is not None:
                target["interval"] = (
                    min(target["interval"][0], interval[0]),
                    max(target["interval"][1], interval[1]),
                )
            else:
                target["interval"] = None
            if target["counterbore"] is None and desc["counterbore"] is not None:
                target["counterbore"] = desc["counterbore"]
                target["desc"]["counterbore"] = desc["counterbore"]
    return [cl["desc"] for cl in clusters]


def expected_holes(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive expected hole descriptors (diameter, axis, plane coords, origin rule).

    Coordinate convention (docs/ROADMAP.md §3.1): for box-based parts, hole
    coordinates of ``corners`` / ``explicit_xy`` are relative to the bbox min
    corner; for cylinder/tube parts, ``polar_array`` coordinates and the bore
    centre are relative to the axis (bbox centre in the perpendicular plane).

    Coaxial tube bores that describe one physical hole are coalesced per #185
    (``_dedupe_coaxial_holes``): P07's body tube + flange tube both sharing
    ``bore_d`` yield a single expected bore instead of two.
    """
    info = _spec_parts(spec)
    pmap = info["pmap"]
    intervals = _coaxial_axial_intervals(info["cyls"])
    tubes = {c["id"]: c for c in info["cyls"] if c["type"] == "tube"}
    raw: list[tuple[dict[str, Any], tuple[float, float] | None]] = []
    for f in info["features"]:
        ftype = f["type"]
        fp = f.get("params", {})
        if ftype == "tube":
            tube = tubes.get(f["id"])
            inner = None if tube is None else tube.get("inner")
            if inner is not None and float(inner) > 0:
                axis = f.get("axis", "z")
                raw.append(
                    (
                        {
                            "label": f"{f['id']}:bore",
                            "diameter": float(inner),
                            "axis": axis,
                            "u": 0.0,
                            "v": 0.0,
                            "origin": "center",
                            "counterbore": None,
                        },
                        intervals.get(f["id"]),
                    )
                )
        if ftype in ("through_hole", "counterbored_hole"):
            d = _res(fp["diameter"], pmap)
            cb = None
            if ftype == "counterbored_hole":
                cb = {
                    "diameter": _res(fp["counterbore_diameter"], pmap),
                    "depth": _res(fp["counterbore_depth"], pmap),
                }
            axis = f.get("axis", "z")
            pos = f.get("positions", {})
            kind = pos.get("kind")
            if kind == "corners":
                box = info["boxes"][0]
                inset = float(pmap[pos["inset_param"]])
                pts = [
                    (inset, inset),
                    (box["L"] - inset, inset),
                    (inset, box["W"] - inset),
                    (box["L"] - inset, box["W"] - inset),
                ]
                for i, (u, v) in enumerate(pts):
                    raw.append(
                        (
                            {"label": f"{f['id']}:hole{i + 1}", "diameter": d, "axis": axis, "u": u, "v": v, "origin": "corner", "counterbore": cb},
                            None,
                        )
                    )
            elif kind == "polar_array":
                pcd = float(pmap[pos["pcd_param"]])
                start = float(pmap[pos["start_angle_param"]])
                count = int(pos["count"])
                for i in range(count):
                    a = math.radians(start) + 2 * math.pi * i / count
                    raw.append(
                        (
                            {
                                "label": f"{f['id']}:hole{i + 1}",
                                "diameter": d,
                                "axis": axis,
                                "u": pcd / 2 * math.cos(a),
                                "v": pcd / 2 * math.sin(a),
                                "origin": "center",
                                "counterbore": cb,
                            },
                            None,
                        )
                    )
            elif kind == "explicit_xy":
                for i, pt in enumerate(pos["points"]):
                    raw.append(
                        (
                            {
                                "label": f"{f['id']}:hole{i + 1}",
                                "diameter": d,
                                "axis": axis,
                                "u": _res(pt["x"], pmap),
                                "v": _res(pt["y"], pmap),
                                "origin": "corner",
                                "counterbore": cb,
                            },
                            None,
                        )
                    )
    bbox, _ = expected_bbox(spec)
    return _dedupe_coaxial_holes(raw, bbox)


def _plane_coords(center: list[float], axis: str, bbox_min: list[float], bbox_max: list[float], origin: str) -> tuple[float, float]:
    if axis == "z":
        idx = (0, 1)
    elif axis == "y":
        idx = (0, 2)
    elif axis == "x":
        idx = (1, 2)
    else:
        raise ValueError(axis)
    if origin == "center":
        ref = [(bbox_min[i] + bbox_max[i]) / 2.0 for i in idx]
    else:  # corner
        ref = [bbox_min[i] for i in idx]
    return center[idx[0]] - ref[0], center[idx[1]] - ref[1]


def _axis_matches(axis: str, measured_dir: list[float], tol: float = 1e-6) -> bool:
    if axis not in AXIS_VECTORS:
        return False
    exp = AXIS_VECTORS[axis]
    # measured directions are canonicalized (first non-zero positive) so same sign for x/y/z
    dot = sum(exp[i] * measured_dir[i] for i in range(3))
    return abs(dot - 1.0) <= tol


def check_c1(
    spec: dict[str, Any],
    measurement: MeasurementReport,
    stl_validation: ValidationReport | None = None,
    expected_solid_count: int = 1,
) -> CheckResult:
    reasons: list[str] = []
    if measurement.solid_count != expected_solid_count:
        reasons.append(f"solid_count={measurement.solid_count} != {expected_solid_count}")
    if not measurement.shape_valid:
        reasons.append("shape.is_valid is False")
    if not measurement.shells_manifold or measurement.shell_count == 0:
        reasons.append("shell.is_manifold is False or no shells")
    if not (measurement.volume > 0):
        reasons.append(f"volume={measurement.volume} <= 0")
    stl_ok = None
    if stl_validation is not None:
        stl_ok = bool(stl_validation.ok)
        if not stl_ok:
            reasons.extend(stl_validation.errors)
    status = "pass" if not reasons else "fail"
    return CheckResult(
        id="C1",
        title="实体封闭有效 (valid + manifold + volume>0 + STL watertight)",
        status=status,
        severity="gate",
        expected={"solid_count": expected_solid_count, "valid": True, "manifold": True, "volume_gt_0": True, "stl_watertight": True},
        actual={
            "solid_count": measurement.solid_count,
            "is_valid": measurement.shape_valid,
            "is_manifold": measurement.shells_manifold,
            "shell_count": measurement.shell_count,
            "volume": round(measurement.volume, 6),
            "stl_ok": stl_ok,
        },
        tolerance=None,
        method="STEP re-read: solid.is_valid + shell.is_manifold + solid.volume>0 (NOT is_closed); STL: trimesh is_watertight + is_winding_consistent + faces>0",
        approximate=False,
        message="; ".join(reasons) if reasons else "solid valid, manifold shells, volume > 0, STL watertight with consistent winding",
        details={"stl_errors": list(stl_validation.errors) if stl_validation else []},
    )


def check_c2(
    spec: dict[str, Any],
    measurement: MeasurementReport,
    model_volume: float | None = None,
    analytic_volume_override: float | None = None,
) -> CheckResult:
    env = expected_bbox_envelope(spec)
    nom_bbox = env["bbox"]
    bbox_deltas = [abs(measurement.bbox_size[i] - nom_bbox[i]) for i in range(3)]
    bbox_ok = all(d <= TOL_LINEAR_MM + 1e-12 for d in bbox_deltas)

    analytic = analytic_volume_override if analytic_volume_override is not None else analytic_volume(spec)
    vol_info: dict[str, Any] = {"measured": round(measurement.volume, 6)}
    vol_ok = True
    vol_method = "not_applicable"
    if analytic is not None and analytic > 0:
        rel = abs(measurement.volume - analytic) / analytic
        vol_info.update({"analytic": round(analytic, 6), "rel_error": rel, "tolerance": TOL_VOLUME_ANALYTIC, "mode": "analytic"})
        vol_method = "STEP volume vs analytic formula (≤0.5%)"
        vol_ok = rel <= TOL_VOLUME_ANALYTIC
    elif model_volume is not None and model_volume > 0:
        rel = abs(measurement.volume - model_volume) / model_volume
        vol_info.update({"model_volume": round(model_volume, 6), "rel_error": rel, "tolerance": TOL_VOLUME_SANITY, "mode": "sanity"})
        vol_method = "STEP volume vs modelling-object volume (sanity, rel < 1e-6)"
        vol_ok = rel <= TOL_VOLUME_SANITY
    else:
        vol_info["mode"] = "no reference volume"
        vol_method = "bbox only (no reference volume provided)"

    reasons = []
    if not bbox_ok:
        reasons.append(
            "bbox mismatch: "
            + ", ".join(f"{ax}={measurement.bbox_size[i]:.4f} vs {nom_bbox[i]:.4f}" for i, ax in enumerate("XYZ"))
        )
    if not vol_ok:
        reasons.append(f"volume mismatch: measured={measurement.volume:.4f} {vol_info}")
    return CheckResult(
        id="C2",
        title="体积与包围盒",
        status="pass" if not reasons else "fail",
        severity="gate",
        expected={"bbox": nom_bbox, "volume": analytic if analytic is not None else ("~model_volume" if model_volume else None)},
        actual={"bbox": [round(v, 6) for v in measurement.bbox_size], "volume": round(measurement.volume, 6), "volume_check": vol_info},
        tolerance=TOL_LINEAR_MM,
        method=f"STEP re-read bounding_box().size (≤0.01 mm); {vol_method}",
        approximate=False,
        message=("; ".join(reasons) if reasons else "bbox matches nominal on all axes; volume sanity passed") + _envelope_note(env),
        details={
            "bbox_deltas": bbox_deltas,
            "bbox_ok": bbox_ok,
            "volume_ok": vol_ok,
            "envelope_exact": env["exact"],
            "envelope_conservative": env["conservative"],
            "envelope_assumptions": env["assumptions"],
        },
    )


def _match_cylinder_bosses(
    cyls: list[dict[str, Any]], bosses: list[dict[str, Any]]
) -> list[dict[str, Any] | None]:
    """One-to-one nearest matching of cylinder/tube outer diameters to bosses.

    Returns one record per expected feature (same order as ``cyls``):

    * ``{"boss_index", "boss", "delta", "shared": False}`` when a distinct
      measured boss (full convex cylindrical face) was assigned;
    * ``{"boss_index", "boss", "delta", "shared": True}`` when a feature
      reuses an already-assigned boss of the same diameter (stacked
      equal-diameter segments coalesce into one measured cylindrical face);
    * ``None`` when no measured boss can cover the feature.

    Pairs are assigned greedily in ascending diameter delta so distinct nominal
    diameters get distinct measured bosses: a wrong secondary diameter can no
    longer hide behind the primary feature's boss. Only after that one-to-one
    pass may an unmatched feature share a boss whose diameter is within
    ``TOL_LINEAR_MM`` of its nominal (one physical face, several spec segments);
    a non-matching boss is never reused.
    """
    bd = [float(b["diameter"]) for b in bosses]
    out: list[dict[str, Any] | None] = [None] * len(cyls)
    pairs = sorted(
        (abs(float(c["D"]) - bd[j]), i, j) for i, c in enumerate(cyls) for j in range(len(bd))
    )
    used_f: set[int] = set()
    used_b: set[int] = set()
    for delta, i, j in pairs:
        if i in used_f or j in used_b:
            continue
        used_f.add(i)
        used_b.add(j)
        out[i] = {"boss_index": j, "boss": bosses[j], "delta": delta, "shared": False}
    for i, c in enumerate(cyls):
        if out[i] is not None:
            continue
        d_nom = float(c["D"])
        cand = [j for j in range(len(bd)) if abs(bd[j] - d_nom) <= TOL_LINEAR_MM + 1e-12]
        if cand:
            j = min(cand, key=lambda k: abs(bd[k] - d_nom))
            out[i] = {"boss_index": j, "boss": bosses[j], "delta": abs(bd[j] - d_nom), "shared": True}
    return out


def check_c3(spec: dict[str, Any], measurement: MeasurementReport) -> CheckResult:
    info = _spec_parts(spec)
    pmap = info["pmap"]
    env = expected_bbox_envelope(spec)
    nom_bbox, base = env["bbox"], env["base"]
    items: list[dict[str, Any]] = []
    cyl_boss_matches = _match_cylinder_bosses(info["cyls"], measurement.bosses)
    cyl_index = {c["id"]: idx for idx, c in enumerate(info["cyls"])}
    for i, ax in enumerate("XYZ"):
        items.append(
            {
                "label": f"bbox.{ax}",
                "nominal": nom_bbox[i],
                "measured": measurement.bbox_size[i],
                "delta": abs(measurement.bbox_size[i] - nom_bbox[i]),
            }
        )
    # Fillet radii: convex partial cylindrical faces (e.g. R5 corner fillets)
    for f in info["features"]:
        if f["type"] == "corner_fillet":
            r_nom = _res(f["params"]["radius"], pmap)
            if r_nom <= 0:
                continue
            radii = measurement.fillet_radii
            if not radii:
                items.append({"label": f"{f['id']}.fillet_radius", "nominal": r_nom, "measured": None, "delta": None})
            else:
                worst = max(abs(r - r_nom) for r in radii)
                items.append(
                    {
                        "label": f"{f['id']}.fillet_radius",
                        "nominal": r_nom,
                        "measured": round(sorted(set(round(r, 4) for r in radii))[0] if len(set(round(r, 4) for r in radii)) == 1 else radii[0], 4),
                        "measured_radii": [round(r, 4) for r in radii],
                        "face_count": measurement.fillet_face_count,
                        "delta": worst,
                    }
                )
        elif f["type"] in ("cylinder", "tube") and f["id"] in cyl_index:
            # Every cylinder/tube feature's outer diameter is a key dimension
            # (previously only the first feature was checked; secondary stepped
            # diameters were a blind spot).
            idx = cyl_index[f["id"]]
            d_nom = float(info["cyls"][idx]["D"])
            match = cyl_boss_matches[idx]
            if match is not None:
                item = {
                    "label": f"{f['id']}.diameter",
                    "nominal": d_nom,
                    "measured": match["boss"]["diameter"],
                    "delta": match["delta"],
                }
                if match["shared"]:
                    item["shared_boss"] = True
                items.append(item)
            elif idx == 0:
                # Existing single-feature semantics for the primary cylinder/tube:
                # its outer diameter must be measurable or C3 fails.
                items.append({"label": f"{f['id']}.diameter", "nominal": d_nom, "measured": None, "delta": None})
            else:
                # Secondary diameter with insufficient measured bosses (e.g. the
                # outer face merged into another body / no full cylindrical face
                # left): record explicitly for audit instead of fabricating a
                # delta or false-killing the part.
                items.append(
                    {
                        "label": f"{f['id']}.diameter",
                        "nominal": d_nom,
                        "measured": None,
                        "delta": None,
                        "not_measured": True,
                        "note": "no measured boss diameter available for this secondary cylinder/tube feature; recorded for audit, not gated",
                    }
                )

    missing = [it for it in items if it["delta"] is None and not it.get("not_measured")]
    not_measured = [it for it in items if it.get("not_measured")]
    bad = [it for it in items if it["delta"] is not None and it["delta"] > TOL_LINEAR_MM + 1e-12]
    reasons = []
    for it in missing:
        reasons.append(f"{it['label']}: could not measure (nominal {it['nominal']})")
    for it in bad:
        reasons.append(f"{it['label']}: measured {it['measured']} vs nominal {it['nominal']} (Δ={it['delta']:.6f} > {TOL_LINEAR_MM})")
    not_measured_note = ""
    if not_measured:
        not_measured_note = " | NOT MEASURED: " + "; ".join(
            f"{it['label']} (nominal {it['nominal']}) not gated, recorded for audit" for it in not_measured
        )
    return CheckResult(
        id="C3",
        title="关键尺寸 B-rep 实测偏差 (≤0.01 mm)",
        status="pass" if not reasons else "fail",
        severity="gate",
        expected={it["label"]: it["nominal"] for it in items},
        actual={it["label"]: it.get("measured") for it in items},
        tolerance=TOL_LINEAR_MM,
        method="STEP re-read B-rep exact measurement (bbox + cylindrical faces)",
        approximate=False,
        message=("; ".join(reasons) if reasons else f"all {len(items)} key dimensions within 0.01 mm") + not_measured_note + _envelope_note(env),
        details={
            "items": items,
            "max_delta": max((it["delta"] for it in items if it["delta"] is not None), default=None),
            "not_measured": [it["label"] for it in not_measured],
            "envelope_exact": env["exact"],
            "envelope_conservative": env["conservative"],
            "envelope_assumptions": env["assumptions"],
        },
    )


def check_c4(spec: dict[str, Any], measurement: MeasurementReport) -> CheckResult:
    expected = expected_holes(spec)
    bmin, bmax = measurement.bbox_min, measurement.bbox_max
    measured: list[dict[str, Any]] = []
    for h in measurement.holes:
        axis = h.get("axis_name") or "other"
        if axis not in AXIS_VECTORS:
            continue  # non-axis-aligned hole not comparable in this 2D convention
        measured.append(
            {
                "diameter": h["diameter"],
                "axis": axis,
                "axis_dir": h["axis_dir"],
                "center3d": h["center"],
                "origin_center_uv": _plane_coords(h["center"], axis, bmin, bmax, "center"),
                "origin_corner_uv": _plane_coords(h["center"], axis, bmin, bmax, "corner"),
                "counterbore": h.get("counterbore"),
                "face_count": h.get("face_count"),
                "merged_faces": h.get("merged_faces", False),
            }
        )

    used: set[int] = set()
    mismatches: list[str] = []
    matched: list[dict[str, Any]] = []
    for e in expected:
        best_idx = None
        best_dist = None
        for idx, m in enumerate(measured):
            if idx in used:
                continue
            if m["axis"] != e["axis"]:
                continue
            if not _axis_matches(e["axis"], m["axis_dir"]):
                continue
            u, v = m["origin_center_uv"] if e["origin"] == "center" else m["origin_corner_uv"]
            du, dv = abs(u - e["u"]), abs(v - e["v"])
            dd = abs(m["diameter"] - e["diameter"])
            dist = max(du, dv, dd)
            if dist <= TOL_LINEAR_MM + 1e-12 and (best_dist is None or dist < best_dist):
                best_idx, best_dist = idx, dist
        if best_idx is None:
            mismatches.append(f"missing/mismatched hole {e['label']}: expected Ø{e['diameter']} {e['axis']}-axis at ({e['u']:.3f},{e['v']:.3f}) [{e['origin']} frame]")
            continue
        used.add(best_idx)
        m = measured[best_idx]
        # counterbore check
        if e["counterbore"] is not None:
            cb = m["counterbore"]
            if cb is None:
                mismatches.append(f"{e['label']}: expected counterbore Ø{e['counterbore']['diameter']} depth {e['counterbore']['depth']} but none detected")
            else:
                if abs(cb["diameter"] - e["counterbore"]["diameter"]) > TOL_LINEAR_MM + 1e-12:
                    mismatches.append(f"{e['label']}: counterbore Ø{cb['diameter']} != Ø{e['counterbore']['diameter']}")
                if abs(cb["depth"] - e["counterbore"]["depth"]) > TOL_LINEAR_MM + 1e-12:
                    mismatches.append(f"{e['label']}: counterbore depth {cb['depth']} != {e['counterbore']['depth']}")
        elif e["counterbore"] is None and m["counterbore"] is not None:
            mismatches.append(f"{e['label']}: unexpected counterbore detected {m['counterbore']}")
        matched.append({"expected": e["label"], "measured": m})
    extra = [m for idx, m in enumerate(measured) if idx not in used]
    for m in extra:
        mismatches.append(f"unexpected extra hole Ø{m['diameter']:.3f} {m['axis']}-axis at {m['center3d']}")

    measured_count = len(measured)
    return CheckResult(
        id="C4",
        title="孔位与孔径实测 (合并半圆面; ≤0.01 mm)",
        status="pass" if not mismatches else "fail",
        severity="gate",
        expected={"count": len(expected), "holes": [{"label": e["label"], "diameter": e["diameter"], "axis": e["axis"], "u": round(e["u"], 4), "v": round(e["v"], 4)} for e in expected]},
        actual={"count": measured_count, "holes": [{"diameter": round(m["diameter"], 4), "axis": m["axis"], "center3d": [round(c, 4) for c in m["center3d"]], "counterbore": m["counterbore"]} for m in measured]},
        tolerance=TOL_LINEAR_MM,
        method="STEP re-read cylindrical faces → canonical (kind, diameter, axis_dir, axis_point) merge (half faces summed) → hole/boss by normal·radial sign → compare diameter & centre",
        approximate=False,
        message="; ".join(mismatches) if mismatches else f"{len(expected)} hole(s) match count, diameter and position within 0.01 mm",
        details={"matched": matched, "mismatches": mismatches},
    )


def _declared_wall_thickness(spec: dict[str, Any]) -> float | None:
    for p in spec.get("parameters", []):
        if p["name"] in DECLARED_WALL_PARAM_NAMES and p.get("unit") == "mm":
            return float(p["value"])
    return None


def _min_wall_constraint(spec: dict[str, Any]) -> float | None:
    vals = [float(c["value"]) for c in spec.get("constraints", []) if c.get("kind") == "min_wall" and c.get("unit") == "mm"]
    return min(vals) if vals else None


def check_c5_declared(spec: dict[str, Any], measurement: MeasurementReport) -> CheckResult:
    declared = _declared_wall_thickness(spec)
    if declared is None:
        return CheckResult(
            id="C5",
            title="最小壁厚 — 声明壁厚精确测量 (未声明 → not_applicable)",
            status="not_applicable",
            severity="gate",
            expected=None,
            actual=None,
            tolerance=TOL_LINEAR_MM,
            method="B-rep exact wall thickness (only when PartSpec declares wall_thickness)",
            approximate=False,
            message="PartSpec declares no wall_thickness parameter; C5 gate is not applicable (approximate raycast is reported separately as C5-approx warning only)",
            details={"declared": None},
        )
    wall = measurement.wall or {}
    candidates: list[tuple[str, float]] = []
    if wall.get("min_radial_wall") is not None:
        candidates.append(("radial", float(wall["min_radial_wall"])))
    if wall.get("min_planar_wall") is not None:
        candidates.append(("planar", float(wall["min_planar_wall"])))
    if not candidates:
        return CheckResult(
            id="C5",
            title="最小壁厚 — 声明壁厚精确测量",
            status="fail",
            severity="gate",
            expected=declared,
            actual=None,
            tolerance=TOL_LINEAR_MM,
            method="B-rep exact planar/radial face measurement (STEP re-read)",
            approximate=False,
            message=f"declared wall_thickness={declared} could not be measured on the B-rep",
            details={"declared": declared, "wall": wall},
        )
    kind, measured = min(candidates, key=lambda kv: kv[1])
    delta = abs(measured - declared)
    ok = delta <= TOL_LINEAR_MM + 1e-12
    return CheckResult(
        id="C5",
        title="最小壁厚 — 声明壁厚精确测量 (≤0.01 mm)",
        status="pass" if ok else "fail",
        severity="gate",
        expected=declared,
        actual=round(measured, 6),
        tolerance=TOL_LINEAR_MM,
        method=f"B-rep exact {kind} wall measurement (STEP re-read)",
        approximate=False,
        message=(
            f"declared wall {declared} mm measured {measured:.4f} mm ({kind})"
            if ok
            else f"declared wall {declared} mm but measured {measured:.4f} mm ({kind}), Δ={delta:.4f} > {TOL_LINEAR_MM} mm"
        ),
        details={"declared": declared, "measured": measured, "measure_method": kind, "wall": wall},
    )


def check_c5_approx(spec: dict[str, Any], stl_path: str | None) -> CheckResult:
    min_wall = _min_wall_constraint(spec)
    if not stl_path:
        return CheckResult(
            id="C5-approx",
            title="最小壁厚近似（仅 warning，非合格门）",
            status="not_applicable",
            severity="warning",
            expected=min_wall,
            actual=None,
            method=_wall_approx.METHOD_NAME,
            approximate=True,
            message="no STL provided for approximate raycast sampling",
            details={"approximate": True},
        )
    approx = _wall_approx.approximate_min_wall(stl_path)
    value = approx.get("value")
    below = min_wall is not None and value is not None and value < min_wall
    if value is None:
        msg = "approximate raycast produced no measurement (warning only, not a gate)"
    elif below:
        msg = f"approximate min wall {value} mm < min_wall constraint {min_wall} mm — WARNING ONLY (approximate, not a gate, does not trigger repair)"
    else:
        msg = f"approximate min wall {value} mm >= min_wall constraint {min_wall} mm — WARNING ONLY (approximate, not a gate)"
    return CheckResult(
        id="C5-approx",
        title="最小壁厚近似（仅 warning，非合格门）",
        status="warning",
        severity="warning",
        expected={"min_wall_constraint": min_wall},
        actual=value,
        tolerance=None,
        method=approx.get("method", _wall_approx.METHOD_NAME),
        approximate=True,
        message=msg,
        details={**approx, "min_wall_constraint": min_wall, "below_constraint": bool(below), "is_gate": False},
    )


def run_checks(
    spec: dict[str, Any],
    measurement: MeasurementReport,
    *,
    stl_path: str | None = None,
    stl_validation: ValidationReport | None = None,
    model_volume: float | None = None,
    analytic_volume_override: float | None = None,
    expected_solid_count: int = 1,
    include_approx: bool = True,
) -> list[CheckResult]:
    """Run the hardcoded C1-C5 checks (plus the C5-approx warning-only estimate)."""
    results = [
        check_c1(spec, measurement, stl_validation, expected_solid_count),
        check_c2(spec, measurement, model_volume=model_volume, analytic_volume_override=analytic_volume_override),
        check_c3(spec, measurement),
        check_c4(spec, measurement),
        check_c5_declared(spec, measurement),
    ]
    if include_approx:
        results.append(check_c5_approx(spec, stl_path))
    return results


def gate_failures(checks: list[CheckResult]) -> list[CheckResult]:
    return [c for c in checks if c.severity == "gate" and c.status == "fail"]


def all_gates_pass(checks: list[CheckResult]) -> bool:
    return not gate_failures(checks)


def checks_summary(checks: list[CheckResult]) -> dict[str, Any]:
    gates = [c for c in checks if c.severity == "gate"]
    warnings = [c for c in checks if c.severity == "warning"]
    return {
        "passed": all_gates_pass(checks),
        "hard_gates": {c.id: c.status for c in gates},
        "warnings": {c.id: c.status for c in warnings},
        "failures": [c.id for c in gate_failures(checks)],
        "warning_ids": [c.id for c in warnings],
        "approximate_warning_ids": [c.id for c in warnings if c.approximate],
    }
