"""PartSpec v1.0 semantic validation layer (docs/ARCHITECTURE.md §3.1.2).

Rules S1-S12 cannot be expressed in JSON Schema: uniqueness, referential
integrity, unit consistency, value ranges, geometric feasibility, and the
critical/unconfirmed ``ai_default`` code-generation gate.

Output: ``SemanticResult`` with ``errors`` (SemanticIssue[]), ``warnings``
(SemanticIssue[]) and ``blocks_codegen`` (bool). Any error blocks codegen;
a non-empty blocking critical gate also blocks codegen without being an error.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Literal

EPS = 1e-9


@dataclass
class SemanticIssue:
    code: str
    message: str
    path: str = "$"
    severity: Literal["error", "warning"] = "error"

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "path": self.path, "severity": self.severity}

    def __str__(self) -> str:  # pragma: no cover - formatting helper
        return f"[{self.code}] {self.path}: {self.message}"


@dataclass
class SemanticResult:
    errors: list[SemanticIssue] = field(default_factory=list)
    warnings: list[SemanticIssue] = field(default_factory=list)
    blocks_codegen: bool = False

    def add(self, code: str, message: str, path: str = "$") -> None:
        self.errors.append(SemanticIssue(code=code, message=message, path=path, severity="error"))
        self.blocks_codegen = True

    def warn(self, code: str, message: str, path: str = "$") -> None:
        self.warnings.append(SemanticIssue(code=code, message=message, path=path, severity="warning"))

    @property
    def ok(self) -> bool:
        return not self.errors

    @property
    def ready_for_codegen(self) -> bool:
        return not self.errors and not self.blocks_codegen

    def error_codes(self) -> list[str]:
        return [e.code for e in self.errors]

    def warning_codes(self) -> list[str]:
        return [w.code for w in self.warnings]

    def to_dict(self) -> dict[str, Any]:
        return {
            "errors": [e.to_dict() for e in self.errors],
            "warnings": [w.to_dict() for w in self.warnings],
            "blocks_codegen": self.blocks_codegen,
        }


def _resolve(vref: Any, params: dict[str, dict], res: SemanticResult, path: str) -> float | None:
    if not isinstance(vref, dict):
        res.add("UNRESOLVED_VALUE", "not a ValueRef object", path)
        return None
    if "param" in vref:
        name = vref["param"]
        if name not in params:
            res.add("DANGLING_REF", f"references unknown parameter {name!r}", path)
            return None
        try:
            return float(params[name]["value"])
        except Exception:
            res.add("UNRESOLVED_VALUE", f"parameter {name!r} value is not numeric", path)
            return None
    if "literal" in vref:
        val = vref["literal"]
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            res.add("UNRESOLVED_VALUE", f"literal is not numeric: {val!r}", path)
            return None
        return float(val)
    res.add("UNRESOLVED_VALUE", "ValueRef has neither 'param' nor 'literal'", path)
    return None


def box_z_envelope(doc: dict[str, Any]) -> float:
    """Z envelope (0..Z) of a box-based PartSpec, aligned with ``ais.checks.assertions``.

    Single source of truth: the same ``_is_total_extent_ref`` regex and the same
    box-stacking rule as ``ais.checks.assertions._box_envelope``:

    * single ``box``: its own height;
    * multiple ``box`` with a declared total-extent height (``total_*`` /
      ``overall_*`` ... parameter whose name matches the assertions regex): the
      declared envelope (max of the declared heights);
    * multiple ``box`` without a declared total height: axial stacking
      ``sum(height)`` (``MULTI_BOX_Z_STACKED``), NOT ``max(height)``;
    * each ``box_array`` sits on top of that envelope (``axis=z``: its span
      ``(count - 1) * pitch + height``; otherwise its own height), max over arrays.
    """
    from ais.checks.assertions import _is_total_extent_ref

    pmap: dict[str, Any] = {}
    for p in doc.get("parameters", []) or []:
        if isinstance(p, dict) and p.get("name") is not None:
            pmap[p.get("name")] = p.get("value")

    def _num(v: Any) -> float:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return 0.0
        return float(v)

    def _val(vref: Any) -> float:
        if not isinstance(vref, dict):
            return 0.0
        if "param" in vref:
            return _num(pmap.get(vref["param"]))
        if "literal" in vref:
            return _num(vref["literal"])
        return 0.0

    features = doc.get("features", []) or []
    boxes = [f for f in features if isinstance(f, dict) and f.get("type") == "box"]
    heights = [_val((b.get("params") or {}).get("height")) for b in boxes]
    if len(boxes) == 1:
        z = heights[0]
    elif len(boxes) > 1:
        declared = [
            heights[i]
            for i, b in enumerate(boxes)
            if _is_total_extent_ref((b.get("params") or {}).get("height"))
        ]
        z = max(declared) if declared else sum(heights)
    else:
        z = 0.0

    z_extra = 0.0
    for f in features:
        if not isinstance(f, dict) or f.get("type") != "box_array":
            continue
        fp = f.get("params") or {}
        L = _val(fp.get("length"))
        W = _val(fp.get("width"))
        H = _val(fp.get("height"))
        pos = f.get("positions") or {}
        axis = pos.get("axis") if pos.get("axis") in ("x", "y", "z") else "z"
        count = max(1, int(pos.get("count") or 1))
        pitch_param = pos.get("pitch_param")
        pitch_val = pmap.get(pitch_param) if pitch_param is not None else None
        pitch = float(pitch_val) if isinstance(pitch_val, (int, float)) and not isinstance(pitch_val, bool) else None
        size_along = {"x": L, "y": W, "z": H}[axis]
        if count > 1 and pitch is not None:
            span = (count - 1) * pitch + size_along
        else:
            span = size_along
        sz_local = span if axis == "z" else H
        z_extra = max(z_extra, sz_local)
    return z + z_extra


def semantic_validate(doc: dict[str, Any]) -> SemanticResult:
    """Run S1-S12 on a structurally-valid PartSpec document."""
    res = SemanticResult()

    params_list = doc.get("parameters", [])
    constraints_list = doc.get("constraints", [])
    features = doc.get("features", [])
    assumptions = doc.get("assumptions", [])
    questions = doc.get("open_questions", [])

    params = {p.get("name"): p for p in params_list}
    constraints = {c.get("id"): c for c in constraints_list}
    feature_ids = {f.get("id") for f in features}
    assumption_ids = {a.get("id") for a in assumptions}

    # ---- S1: unique ids ---------------------------------------------------
    def _unique(items: list[dict], key: str, label: str) -> None:
        seen: set = set()
        for it in items:
            k = it.get(key)
            if k in seen:
                res.add("DUPLICATE_ID", f"duplicate {key}={k!r} in {label}", f"$.{label}")
            seen.add(k)

    _unique(params_list, "name", "parameters")
    _unique(features, "id", "features")
    _unique(constraints_list, "id", "constraints")
    _unique(assumptions, "id", "assumptions")
    _unique(questions, "id", "open_questions")

    # ---- S4 ranges + S11 source/confirmed consistency + S12 trace ---------
    touched_by_assumptions = {ref for a in assumptions for ref in a.get("affects", [])}

    for p in params_list:
        name = p.get("name")
        path = f"$.parameters[{name}]"
        lo, hi, val = p.get("min"), p.get("max"), p.get("value")
        if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) and lo >= hi:
            res.add("BAD_RANGE", f"parameter {name}: min({lo}) >= max({hi})", path)
        if isinstance(val, (int, float)) and isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
            if not (lo - EPS <= val <= hi + EPS):
                res.add("VALUE_OUT_OF_RANGE", f"parameter {name}: value={val} outside [{lo}, {hi}]", path)
        if p.get("source") == "user" and p.get("confirmed") is not True:
            res.add("CONFIRMATION_INCONSISTENT", f"parameter {name}: source=user requires confirmed=true", path)
        if p.get("source") == "ai_default" and p.get("confirmed") is True:
            res.add(
                "CONFIRMATION_INCONSISTENT",
                f"parameter {name}: confirmed default must be converted to source=user, confirmed=true",
                path,
            )
        if p.get("source") == "ai_default" and p.get("confirmed") is False:
            if p.get("criticality") == "secondary":
                res.warn(
                    "AI_DEFAULT_USED",
                    f"secondary parameter {name}={val}{p.get('unit')} uses AI default (traced, non-blocking)",
                    path,
                )
                if name not in touched_by_assumptions:
                    res.warn(
                        "MISSING_ASSUMPTION_TRACE",
                        f"secondary AI default parameter {name} is not recorded in any assumption.affects",
                        path,
                    )
            elif p.get("criticality") == "critical":
                # S10 handled below (needs open question)
                pass

    for c in constraints_list:
        cid = c.get("id")
        path = f"$.constraints[{cid}]"
        kind, val, unit = c.get("kind"), c.get("value"), c.get("unit")
        if kind == "min_wall" and isinstance(val, (int, float)) and val <= 0:
            res.add("VALUE_OUT_OF_RANGE", f"constraint {cid}: min_wall must be > 0", path)
        if kind == "clearance" and isinstance(val, (int, float)) and val < 0:
            res.add("VALUE_OUT_OF_RANGE", f"constraint {cid}: clearance must be >= 0", path)
        if kind == "max_aspect_ratio" and isinstance(val, (int, float)) and val <= 0:
            res.add("VALUE_OUT_OF_RANGE", f"constraint {cid}: max_aspect_ratio must be > 0", path)
        expect_unit = {"min_wall": "mm", "clearance": "mm", "max_aspect_ratio": "ratio"}.get(kind)
        if expect_unit and unit != expect_unit:
            res.add("UNIT_MISMATCH", f"constraint {cid}: kind={kind} requires unit={expect_unit}, got {unit}", path)
        if c.get("source") == "user" and c.get("confirmed") is not True:
            res.add("CONFIRMATION_INCONSISTENT", f"constraint {cid}: source=user requires confirmed=true", path)
        if c.get("source") == "ai_default" and c.get("confirmed") is True:
            res.add(
                "CONFIRMATION_INCONSISTENT",
                f"constraint {cid}: confirmed default must be converted to source=user, confirmed=true",
                path,
            )
        if c.get("source") == "ai_default" and c.get("confirmed") is False:
            res.warn("AI_DEFAULT_USED", f"constraint {cid}={val}{unit} uses AI default (traced, non-blocking)", path)
            if cid not in touched_by_assumptions:
                res.warn(
                    "MISSING_ASSUMPTION_TRACE",
                    f"AI default constraint {cid} is not recorded in any assumption.affects",
                    path,
                )

    # ---- S2/S3/S9: references, units, resolvability -----------------------
    MM_SLOTS = {
        "box": {"length", "width", "height"},
        "cylinder": {"diameter", "height"},
        "tube": {"outer_diameter", "inner_diameter", "height"},
        "through_hole": {"diameter"},
        "counterbored_hole": {"diameter", "counterbore_diameter", "counterbore_depth"},
        "through_slot": {"length", "width"},
        "corner_fillet": {"radius"},
        "box_array": {"length", "width", "height"},
    }

    def _check_param_unit(name: str | None, expect: str, where: str) -> dict | None:
        if name not in params:
            res.add("DANGLING_REF", f"references unknown parameter {name!r}", where)
            return None
        p = params[name]
        if p.get("unit") != expect:
            res.add("UNIT_MISMATCH", f"parameter {name!r} must have unit={expect}, got {p.get('unit')}", where)
        return p

    base_box: dict[str, Any] | None = None
    base_cyl: dict[str, Any] | None = None
    resolved: dict[str, dict[str, float | None]] = {}

    for f in features:
        fid = f.get("id")
        ftype = f.get("type")
        fp = f.get("params", {}) or {}
        rvals: dict[str, float | None] = {}
        for slot, vref in fp.items():
            val = _resolve(vref, params, res, f"$.features[{fid}].params.{slot}")
            rvals[slot] = val
            if slot in MM_SLOTS.get(ftype, set()):
                if isinstance(vref, dict) and "param" in vref:
                    _check_param_unit(vref["param"], "mm", f"$.features[{fid}].params.{slot}")
        resolved[fid] = rvals

        if ftype == "box" and base_box is None:
            L, W, H = rvals.get("length"), rvals.get("width"), rvals.get("height")
            if L is not None and W is not None and H is not None:
                base_box = {"L": L, "W": W, "H": H, "id": fid}
        if ftype in ("cylinder", "tube") and base_cyl is None:
            dkey = "outer_diameter" if ftype == "tube" else "diameter"
            D, H = rvals.get(dkey), rvals.get("height")
            inner = rvals.get("inner_diameter") if ftype == "tube" else None
            if D is not None and H is not None:
                base_cyl = {"D": D, "H": H, "inner": inner, "id": fid, "type": ftype}

    # ---- S5-S9: geometry feasibility --------------------------------------
    holes: list[dict[str, Any]] = []

    for f in features:
        fid = f.get("id")
        ftype = f.get("type")
        rv = resolved.get(fid, {})
        pos = f.get("positions")

        # S7 corner fillet radius
        if ftype == "corner_fillet":
            r = rv.get("radius")
            if r is not None and r < 0:
                res.add("VALUE_OUT_OF_RANGE", f"fillet radius {r} < 0", f"$.features[{fid}].params.radius")
            if r is not None and base_box is not None:
                limit = 0.5 * min(base_box["L"], base_box["W"])
                if r > limit + EPS:
                    res.add(
                        "FILLET_TOO_LARGE",
                        f"fillet radius {r} > min(length,width)/2 = {limit}",
                        f"$.features[{fid}].params.radius",
                    )

        if ftype not in ("through_hole", "counterbored_hole", "through_slot"):
            continue

        if ftype == "through_slot":
            sl, sw = rv.get("length"), rv.get("width")
            d = max(sl or 0.0, sw or 0.0)
        else:
            d = rv.get("diameter")
            if ftype == "counterbored_hole":
                cb_d, cb_depth = rv.get("counterbore_diameter"), rv.get("counterbore_depth")
                if d is not None and cb_d is not None:
                    if cb_d <= d + EPS:
                        res.add(
                            "HOLE_TOO_LARGE",
                            f"counterbore diameter {cb_d} must be > through diameter {d}",
                            f"$.features[{fid}].params.counterbore_diameter",
                        )
                    d = max(d, cb_d)
                if cb_depth is not None and cb_depth <= 0:
                    res.add("VALUE_OUT_OF_RANGE", f"counterbore_depth {cb_depth} must be > 0", f"$.features[{fid}]")
            # S5 diameter < min(L,W) for box base
            if d is not None and base_box is not None and d >= min(base_box["L"], base_box["W"]) - EPS:
                res.add(
                    "HOLE_TOO_LARGE",
                    f"hole diameter {d} >= min(length,width) = {min(base_box['L'], base_box['W'])}",
                    f"$.features[{fid}]",
                )

        if d is None or not isinstance(pos, dict):
            continue
        kind = pos.get("kind")
        axis = f.get("axis", "z")

        if kind == "corners":
            if not base_box:
                res.add("UNRESOLVED_VALUE", "corners positions require a box base feature", f"$.features[{fid}]")
                continue
            ip = _check_param_unit(pos.get("inset_param"), "mm", f"$.features[{fid}].positions.inset_param")
            if not ip:
                continue
            inset = float(ip["value"])
            L, W = base_box["L"], base_box["W"]
            if inset < d / 2 - EPS:
                res.add("HOLE_OUT_OF_BOUNDS", f"inset={inset} < d/2={d / 2}", f"$.features[{fid}]")
            if 2 * inset + d > min(L, W) + EPS:
                res.add(
                    "HOLE_OUT_OF_BOUNDS",
                    f"2*inset + d = {2 * inset + d} > min(length,width) = {min(L, W)}",
                    f"$.features[{fid}]",
                )
            for cx, cy in ((inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)):
                holes.append({"x": cx, "y": cy, "d": d, "feature": fid, "axis": axis})

        elif kind == "polar_array":
            if not base_cyl and not base_box:
                res.add("UNRESOLVED_VALUE", "polar_array requires cylinder/tube or box base", f"$.features[{fid}]")
                continue
            pp = _check_param_unit(pos.get("pcd_param"), "mm", f"$.features[{fid}].positions.pcd_param")
            ap = _check_param_unit(pos.get("start_angle_param"), "deg", f"$.features[{fid}].positions.start_angle_param")
            count = int(pos.get("count", 0))
            if not pp or not ap:
                continue
            pcd = float(pp["value"])
            start = float(ap["value"])
            if base_cyl:
                outer = base_cyl["D"]
                if pcd + d > outer + EPS:
                    res.add("HOLE_OUT_OF_BOUNDS", f"pcd + d = {pcd + d} > outer diameter {outer}", f"$.features[{fid}]")
                if pcd - d < -EPS:
                    res.add("HOLE_OUT_OF_BOUNDS", f"pcd - d = {pcd - d} < 0", f"$.features[{fid}]")
                if base_cyl.get("inner") is not None and pcd - d < base_cyl["inner"] - EPS:
                    res.add(
                        "HOLE_OUT_OF_BOUNDS",
                        f"hole inner edge {pcd - d} intrudes into center bore {base_cyl['inner']}",
                        f"$.features[{fid}]",
                    )
            elif base_box:
                if pcd + d > min(base_box["L"], base_box["W"]) + EPS:
                    res.add("HOLE_TOO_LARGE", f"pcd + d exceeds min(length,width)", f"$.features[{fid}]")
            if count >= 2:
                chord = pcd * abs(math.sin(math.pi / count))
                if chord < d - EPS:
                    res.add("HOLE_OVERLAP", f"adjacent hole spacing {chord:.3f} < hole diameter {d}", f"$.features[{fid}]")

            for i in range(count):
                a = math.radians(start) + 2 * math.pi * i / count
                holes.append({"x": pcd / 2 * math.cos(a), "y": pcd / 2 * math.sin(a), "d": d, "feature": fid, "axis": axis})

        elif kind == "explicit_xy":
            if not base_box:
                res.add("UNRESOLVED_VALUE", "explicit_xy positions require a box base feature", f"$.features[{fid}]")
                continue
            L, W = base_box["L"], base_box["W"]
            # explicit_xy coordinates live in the plane perpendicular to the
            # feature axis (schema XYPoint): axis=z -> (x,y) ranges (L,W);
            # axis=y -> (x,z) ranges (L,Z_extent); axis=x -> (y,z) ranges
            # (W,Z_extent). Z_extent uses the same Z-envelope rule as
            # ais.checks.assertions._box_envelope: declared total_* height if
            # present, otherwise stacked sum(height) for multiple boxes
            # (MULTI_BOX_Z_STACKED) -- e.g. 8 mm base + 52 mm plate = 60, not 52.
            z_extent = box_z_envelope(doc)
            if axis == "y":
                L, W = base_box["L"], z_extent
            elif axis == "x":
                L, W = base_box["W"], z_extent
            for i, pt in enumerate(pos.get("points", [])):
                cx = _resolve(pt.get("x"), params, res, f"$.features[{fid}].points[{i}].x")
                cy = _resolve(pt.get("y"), params, res, f"$.features[{fid}].points[{i}].y")
                if isinstance(pt.get("x"), dict) and "param" in pt["x"]:
                    _check_param_unit(pt["x"]["param"], "mm", f"$.features[{fid}].points[{i}].x")
                if isinstance(pt.get("y"), dict) and "param" in pt["y"]:
                    _check_param_unit(pt["y"]["param"], "mm", f"$.features[{fid}].points[{i}].y")
                if cx is None or cy is None:
                    continue
                if cx - d / 2 < -EPS or cx + d / 2 > L + EPS or cy - d / 2 < -EPS or cy + d / 2 > W + EPS:
                    res.add(
                        "HOLE_OUT_OF_BOUNDS",
                        f"hole center ({cx},{cy}) closer than d/2={d / 2} to edge (extent {L}x{W})",
                        f"$.features[{fid}].points[{i}]",
                    )
                holes.append({"x": cx, "y": cy, "d": d, "feature": fid, "axis": axis})

        elif kind == "linear_array":
            # Holes do not use linear_array (only box_array does)
            res.add("UNRESOLVED_VALUE", "hole features cannot use linear_array positions", f"$.features[{fid}]")

    # S8: no overlapping holes (same axis/plane)
    for i in range(len(holes)):
        for j in range(i + 1, len(holes)):
            a, b = holes[i], holes[j]
            if a.get("axis", "z") != b.get("axis", "z"):
                continue
            dist = ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** 0.5
            need = (a["d"] + b["d"]) / 2
            if dist < need - EPS:
                res.add(
                    "HOLE_OVERLAP",
                    f"{a['feature']} and {b['feature']} overlap: center distance {dist:.3f} < {need:.3f}",
                    "$.features",
                )

    # S2: assumptions.affects references exist
    for a in assumptions:
        for ref in a.get("affects", []):
            if ref not in params and ref not in constraints and ref not in feature_ids:
                res.add("DANGLING_REF", f"assumption {a.get('id')}: affects references unknown {ref!r}", f"$.assumptions[{a.get('id')}]")

    # S2: open_questions target exists
    pools = {"parameter": set(params), "constraint": set(constraints), "assumption": assumption_ids}
    for q in questions:
        pool = pools.get(q.get("target_kind"), set())
        if q.get("target_id") not in pool:
            res.add(
                "DANGLING_REF",
                f"open_question {q.get('id')}: target {q.get('target_kind')}:{q.get('target_id')!r} does not exist",
                f"$.open_questions[{q.get('id')}]",
            )

    # ---- S10: critical unconfirmed ai_default blocks codegen --------------
    for p in params_list:
        name = p.get("name")
        if p.get("source") == "ai_default" and p.get("criticality") == "critical" and p.get("confirmed") is False:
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
                    "MISSING_OPEN_QUESTION",
                    f"parameter {name}: unconfirmed critical ai_default has no blocking open question",
                    f"$.parameters[{name}]",
                )
            else:
                res.blocks_codegen = True
                res.warn(
                    "BLOCKED_UNCONFIRMED_CRITICAL",
                    f"parameter {name}: critical ai_default awaits user confirmation (blocks codegen)",
                    f"$.parameters[{name}]",
                )

    # ---- S11: resolved questions must match confirmed parameters ----------
    for q in questions:
        if q.get("status") == "resolved" and q.get("target_kind") == "parameter":
            tgt = params.get(q.get("target_id"))
            if tgt is not None and tgt.get("confirmed") is not True:
                res.add(
                    "CONFIRMATION_INCONSISTENT",
                    f"open_question {q.get('id')} is resolved but parameter {tgt.get('name')} is still confirmed=false",
                    f"$.open_questions[{q.get('id')}]",
                )

    # ---- B1: blocking open question on an already user-confirmed parameter --
    # Stale bookkeeping only: a blocking/open question whose target parameter is
    # already source=user + confirmed=true is downgraded to a warning and never
    # blocks codegen. Unconfirmed critical ai_default parameters still block via
    # S10 above (they can never be source=user + confirmed=true).
    for q in questions:
        if q.get("status") != "open" or q.get("blocking") is not True:
            continue
        if q.get("target_kind") != "parameter":
            continue
        tgt = params.get(q.get("target_id"))
        if tgt is None:
            continue
        if tgt.get("source") == "user" and tgt.get("confirmed") is True:
            res.warn(
                "OPEN_QUESTION_ON_CONFIRMED_PARAM",
                f"open_question {q.get('id')} is blocking/open but parameter {tgt.get('name')} is already "
                "source=user, confirmed=true; downgraded to warning (not blocking)",
                f"$.open_questions[{q.get('id')}]",
            )

    return res
