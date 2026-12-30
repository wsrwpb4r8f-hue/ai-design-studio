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
from typing import Any

from ais.checks import wall_thickness as _wall_approx
from ais.checks.analytic import analytic_volume
from ais.engines.base import CheckResult, MeasurementReport, ValidationReport

TOL_LINEAR_MM = 0.01
TOL_VOLUME_ANALYTIC = 0.005  # 0.5 %
TOL_VOLUME_SANITY = 1e-6
DECLARED_WALL_PARAM_NAMES = ("wall_thickness",)

AXIS_VECTORS = {"x": (1.0, 0.0, 0.0), "y": (0.0, 1.0, 0.0), "z": (0.0, 0.0, 1.0)}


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
                }
            )
        elif f["type"] == "box_array":
            box_arrays.append(
                {
                    "id": f["id"],
                    "L": _res(fp["length"], pmap),
                    "W": _res(fp["width"], pmap),
                    "H": _res(fp["height"], pmap),
                    "count": int(f.get("positions", {}).get("count", 1)),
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
            }
            cyls.append(entry)
            if cyl is None:
                cyl = entry
    return {"pmap": pmap, "features": features, "boxes": boxes, "cyl": cyl, "cyls": cyls, "box_arrays": box_arrays}


def expected_bbox(spec: dict[str, Any]) -> tuple[list[float], str]:
    """Nominal bbox from PartSpec + base kind ('box' | 'cylinder' | 'tube')."""
    info = _spec_parts(spec)
    if info["boxes"]:
        arrays = info.get("box_arrays") or []
        L = max([b["L"] for b in info["boxes"]] + [a["L"] for a in arrays])
        W = max([b["W"] for b in info["boxes"]] + [a["W"] for a in arrays])
        # A box_array (e.g. fins) is stacked on top of the base box.
        H = max(b["H"] for b in info["boxes"]) + (max(a["H"] for a in arrays) if arrays else 0.0)
        return [L, W, H], "box"
    if info["cyls"]:
        # Outer envelope across all coaxial cylinder/tube features (flange bushing,
        # stepped shaft); a single cylinder/tube keeps the original [D, D, H].
        D = max(c["D"] for c in info["cyls"])
        H = max(c["H"] for c in info["cyls"])
        axis = info["cyls"][0].get("axis", "z")
        if axis == "x":
            return [H, D, D], info["cyls"][0]["type"]
        if axis == "y":
            return [D, H, D], info["cyls"][0]["type"]
        return [D, D, H], info["cyls"][0]["type"]
    return [0.0, 0.0, 0.0], "unknown"


def expected_holes(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Derive expected hole descriptors (diameter, axis, plane coords, origin rule).

    Coordinate convention (docs/ROADMAP.md §3.1): for box-based parts, hole
    coordinates of ``corners`` / ``explicit_xy`` are relative to the bbox min
    corner; for cylinder/tube parts, ``polar_array`` coordinates and the bore
    centre are relative to the axis (bbox centre in the perpendicular plane).
    """
    info = _spec_parts(spec)
    pmap = info["pmap"]
    out: list[dict[str, Any]] = []
    for f in info["features"]:
        ftype = f["type"]
        fp = f.get("params", {})
        if ftype == "tube" and info["cyl"] and info["cyl"]["inner"] is not None:
            inner = float(info["cyl"]["inner"])
            if inner > 0:
                axis = f.get("axis", "z")
                out.append(
                    {
                        "label": f"{f['id']}:bore",
                        "diameter": inner,
                        "axis": axis,
                        "u": 0.0,
                        "v": 0.0,
                        "origin": "center",
                        "counterbore": None,
                    }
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
                    out.append(
                        {"label": f"{f['id']}:hole{i + 1}", "diameter": d, "axis": axis, "u": u, "v": v, "origin": "corner", "counterbore": cb}
                    )
            elif kind == "polar_array":
                pcd = float(pmap[pos["pcd_param"]])
                start = float(pmap[pos["start_angle_param"]])
                count = int(pos["count"])
                for i in range(count):
                    a = math.radians(start) + 2 * math.pi * i / count
                    out.append(
                        {
                            "label": f"{f['id']}:hole{i + 1}",
                            "diameter": d,
                            "axis": axis,
                            "u": pcd / 2 * math.cos(a),
                            "v": pcd / 2 * math.sin(a),
                            "origin": "center",
                            "counterbore": cb,
                        }
                    )
            elif kind == "explicit_xy":
                for i, pt in enumerate(pos["points"]):
                    out.append(
                        {
                            "label": f"{f['id']}:hole{i + 1}",
                            "diameter": d,
                            "axis": axis,
                            "u": _res(pt["x"], pmap),
                            "v": _res(pt["y"], pmap),
                            "origin": "corner",
                            "counterbore": cb,
                        }
                    )
    return out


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
    nom_bbox, _base = expected_bbox(spec)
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
        message="; ".join(reasons) if reasons else "bbox matches nominal on all axes; volume sanity passed",
        details={"bbox_deltas": bbox_deltas, "bbox_ok": bbox_ok, "volume_ok": vol_ok},
    )


def check_c3(spec: dict[str, Any], measurement: MeasurementReport) -> CheckResult:
    info = _spec_parts(spec)
    pmap = info["pmap"]
    nom_bbox, base = expected_bbox(spec)
    items: list[dict[str, Any]] = []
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
        elif f["type"] in ("cylinder", "tube") and info["cyl"] and info["cyl"]["id"] == f["id"]:
            # Single tube/cylinder diameter: compare measured full boss cylinder diameters
            d_nom = info["cyl"]["D"]
            full_bosses = [b["diameter"] for b in measurement.bosses]
            if full_bosses:
                # Compare against the measured boss diameter closest to nominal
                # (multi-step shafts / flanged bushings expose several diameters).
                measured_d = min(full_bosses, key=lambda d: abs(d - d_nom))
                items.append({"label": f"{f['id']}.diameter", "nominal": d_nom, "measured": measured_d, "delta": abs(measured_d - d_nom)})
            else:
                items.append({"label": f"{f['id']}.diameter", "nominal": d_nom, "measured": None, "delta": None})

    missing = [it for it in items if it["delta"] is None]
    bad = [it for it in items if it["delta"] is not None and it["delta"] > TOL_LINEAR_MM + 1e-12]
    reasons = []
    for it in missing:
        reasons.append(f"{it['label']}: could not measure (nominal {it['nominal']})")
    for it in bad:
        reasons.append(f"{it['label']}: measured {it['measured']} vs nominal {it['nominal']} (Δ={it['delta']:.6f} > {TOL_LINEAR_MM})")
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
        message="; ".join(reasons) if reasons else f"all {len(items)} key dimensions within 0.01 mm",
        details={"items": items, "max_delta": max((it["delta"] for it in items if it["delta"] is not None), default=None)},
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
