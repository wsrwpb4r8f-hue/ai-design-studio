#!/usr/bin/env python3
"""L3 end-to-end runner: drawing predictions -> PartSpec v2 -> v1 -> real build123d sandbox build.

For every prediction record in the drawing-reading fixtures JSON this runner:

1. maps ``parameters + claimed_dims`` through ``ais.pipeline.drawing_to_spec``
   (generic family mapper + strict readiness gate + derived provenance);
2. for every ``ready=true`` item runs the untouched ``ais.spec.validate_spec``
   on the downgraded PartSpec v1.0;
3. for every ``ready=true`` item builds the part for real inside the
   ``build123d 0.15`` sandbox via ``ais.pipeline.run_part`` (STEP/STL export,
   B-rep re-read, C1–C4 gates), using the deterministic family-aware script
   generator below (stepped shaft / flanged bushing are built as their true
   stepped geometry, not an envelope union);
4. writes a report JSON with the three counts strictly separated:
   ``ready_count/total``, ``build_pass_count/ready_count`` and the verbatim
   ``open_questions`` of every ``ready=false`` drawing.

Zero LLM calls, zero network, zero ground-truth peeking (only the predictions
JSON is read).

Usage:
    .venv/bin/python scripts/l3_drawing_e2e.py \
        --predictions /workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json \
        --out /workspace/downloads/public-drawing-fixtures-2026-12-31/l3-e2e-report-2026-12-31.json
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ais.pipeline.drawing_to_spec import (  # noqa: E402
    DrawingToSpecResult,
    map_prediction_record,
)
from ais.spec import validate_spec  # noqa: E402

REPORT_SCHEMA = "ais-drawing-l3-e2e-report-v1"
DEFAULT_PREDICTIONS = Path(
    "/workspace/downloads/public-drawing-fixtures-2026-12-31/predictions-repacked-evref-adapted.json"
)
DEFAULT_OUT = Path("/workspace/downloads/public-drawing-fixtures-2026-12-31/l3-e2e-report-2026-12-31.json")


# ---------------------------------------------------------------------------
# Deterministic family-aware build123d 0.15 script generator (L3 build only)
# ---------------------------------------------------------------------------
def _fmt(v: Any) -> str:
    f = float(v)
    if abs(f - round(f)) < 1e-9:
        return str(int(round(f)))
    return f"{f:.4f}".rstrip("0").rstrip(".")


def _rv(vref: Mapping[str, Any], pmap: Mapping[str, float]) -> float:
    if "param" in vref:
        return float(pmap[vref["param"]])
    if "literal" in vref:
        return float(vref["literal"])
    raise ValueError(f"invalid ValueRef: {vref!r}")


def _pmap(v1_spec: Mapping[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for p in v1_spec.get("parameters") or []:
        if isinstance(p, Mapping) and isinstance(p.get("name"), str) and p.get("unit") in ("mm", "deg"):
            out[p["name"]] = float(p["value"])
    return out


def generate_build123d_script(v1_spec: Mapping[str, Any]) -> str:
    """Deterministic v1 PartSpec -> build123d 0.15 script for the L3 build.

    Conventions are read from the v1 features themselves (never hardcoded):
      * box parts (mounting_plate / counterbored_plate): box MIN-aligned at the
        origin; corner / explicit_xy holes and counterbores cut in the bbox-min
        corner frame; corner fillet on the vertical (Z) edges.
      * flange / disk: tube centred at the origin (z), through bore + polar
        bolt-hole array.
      * shaft: coaxial cylinders (axis x) stacked end-to-end from x=0 in feature
        order — the true stepped solid (left end / centre / right end).
      * bushing: coaxial cylinder/tube features (axis z) stacked end-to-end
        from z=0 in feature order (flange then body); tube inner diameter is
        cut as a through bore across the full stacked length.
      * heat_sink: base box + box_array linear fins on top of the base.
    """
    pmap = _pmap(v1_spec)
    features = [f for f in (v1_spec.get("features") or []) if isinstance(f, Mapping)]
    part_type = str(v1_spec.get("part_type") or "custom")

    lines: list[str] = [
        "from build123d import *",
        "import math",
        "",
        "PARAMS = " + json.dumps({k: pmap[k] for k in sorted(pmap)}, ensure_ascii=True),
        "",
        "",
        "def build(params):",
        "    with BuildPart() as bp:",
    ]

    def add(code: str) -> None:
        lines.append("        " + code)

    def add2(code: str) -> None:
        lines.append("            " + code)

    boxes = [f for f in features if f.get("type") == "box"]

    # ---- box-based parts: plate / counterbore_plate -----------------------
    if part_type in ("mounting_plate", "counterbored_plate"):
        if not boxes:
            raise ValueError(f"{part_type}: missing base box feature")
        bp_ = boxes[0].get("params") or {}
        L = _rv(bp_["length"], pmap)
        W = _rv(bp_["width"], pmap)
        H = _rv(bp_["height"], pmap)
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(H)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        for f in features:
            ftype = f.get("type")
            fp = f.get("params") or {}
            pos = f.get("positions") or {}
            d = _rv(fp["diameter"], pmap) if "diameter" in fp else None
            if ftype == "through_hole" and pos.get("kind") == "corners":
                inset = pmap[pos["inset_param"]]
                pts = [(inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)]
                for px, py in pts:
                    add(f"with Locations(({_fmt(px)}, {_fmt(py)}, {_fmt(H / 2)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(H + 4)}, mode=Mode.SUBTRACT)")
            elif ftype == "counterbored_hole" and pos.get("kind") == "explicit_xy":
                cbd = _rv(fp["counterbore_diameter"], pmap)
                depth = _rv(fp["counterbore_depth"], pmap)
                for pt in pos.get("points") or []:
                    px = _rv(pt["x"], pmap)
                    py = _rv(pt["y"], pmap)
                    add(f"with Locations(({_fmt(px)}, {_fmt(py)}, {_fmt(H / 2)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(H + 4)}, mode=Mode.SUBTRACT)")
                for pt in pos.get("points") or []:
                    px = _rv(pt["x"], pmap)
                    py = _rv(pt["y"], pmap)
                    add(f"with Locations(({_fmt(px)}, {_fmt(py)}, {_fmt(H - depth / 2 + 0.5)})):")
                    add2(f"Cylinder({_fmt(cbd / 2)}, {_fmt(depth + 1)}, mode=Mode.SUBTRACT)")
            elif ftype == "through_hole" and pos.get("kind") == "explicit_xy":
                for pt in pos.get("points") or []:
                    px = _rv(pt["x"], pmap)
                    py = _rv(pt["y"], pmap)
                    add(f"with Locations(({_fmt(px)}, {_fmt(py)}, {_fmt(H / 2)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(H + 4)}, mode=Mode.SUBTRACT)")
        for f in features:
            if f.get("type") == "corner_fillet":
                r = _rv((f.get("params") or {})["radius"], pmap)
                if r > 0:
                    add(f"fillet(bp.edges().filter_by(Axis.Z), radius={_fmt(r)})")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- flange / disk: centred tube + polar bolt holes -------------------
    if part_type in ("flange", "disk"):
        tubes = [f for f in features if f.get("type") == "tube"]
        if not tubes:
            raise ValueError(f"{part_type}: missing tube feature")
        tp = tubes[0].get("params") or {}
        od = _rv(tp["outer_diameter"], pmap)
        bore = _rv(tp["inner_diameter"], pmap)
        h = _rv(tp["height"], pmap)
        add(f"Cylinder({_fmt(od / 2)}, {_fmt(h)})")
        add(f"Cylinder({_fmt(bore / 2)}, {_fmt(h + 4)}, mode=Mode.SUBTRACT)")
        for f in features:
            if f.get("type") != "through_hole":
                continue
            pos = f.get("positions") or {}
            if pos.get("kind") != "polar_array":
                raise ValueError(f"{part_type}: unsupported hole positions {pos.get('kind')!r}")
            d = _rv((f.get("params") or {})["diameter"], pmap)
            count = int(pos["count"])
            pcd = pmap[pos["pcd_param"]]
            start = pmap[pos["start_angle_param"]]
            add(f"for i in range({count}):")
            add2(f"a = math.radians({_fmt(start)} + 360.0 * i / {count})")
            add2(
                f"with Locations(({_fmt(pcd / 2)} * math.cos(a), {_fmt(pcd / 2)} * math.sin(a), 0)):"
            )
            lines.append("                " + f"Cylinder({_fmt(d / 2)}, {_fmt(h + 4)}, mode=Mode.SUBTRACT)")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- shaft: coaxial cylinders along x, stacked end-to-end ------------
    if part_type == "shaft":
        cyls = [f for f in features if f.get("type") == "cylinder" and str(f.get("axis", "z")).lower() == "x"]
        if not cyls:
            raise ValueError("shaft: missing axis-x cylinder features")
        cursor = 0.0
        for f in cyls:
            fp = f.get("params") or {}
            d = _rv(fp["diameter"], pmap)
            h = _rv(fp["height"], pmap)
            add(f"with Locations(({_fmt(cursor + h / 2)}, 0, 0)):")
            add2(f"Cylinder({_fmt(d / 2)}, {_fmt(h)}, rotation=(0, 90, 0))")
            cursor += h
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- bushing: coaxial cylinder/tube stacked along z from z=0 ----------
    if part_type == "bushing":
        coax = [f for f in features if f.get("type") in ("cylinder", "tube") and str(f.get("axis", "z")).lower() == "z"]
        if not coax:
            raise ValueError("bushing: missing coaxial z features")
        cursor = 0.0
        bore = None
        for f in coax:
            fp = f.get("params") or {}
            if f.get("type") == "tube":
                d = _rv(fp["outer_diameter"], pmap)
                bore = _rv(fp["inner_diameter"], pmap)
            else:
                d = _rv(fp["diameter"], pmap)
            h = _rv(fp["height"], pmap)
            add(f"with Locations((0, 0, {_fmt(cursor + h / 2)})):")
            add2(f"Cylinder({_fmt(d / 2)}, {_fmt(h)})")
            cursor += h
        if bore is not None:
            add(f"with Locations((0, 0, {_fmt(cursor / 2)})):")
            add2(f"Cylinder({_fmt(bore / 2)}, {_fmt(cursor + 4)}, mode=Mode.SUBTRACT)")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- heat_sink: base box + linear fin array ---------------------------
    if part_type == "heat_sink":
        if not boxes:
            raise ValueError("heat_sink: missing base box")
        bp_ = boxes[0].get("params") or {}
        L = _rv(bp_["length"], pmap)
        W = _rv(bp_["width"], pmap)
        BH = _rv(bp_["height"], pmap)
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(BH)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        for f in features:
            if f.get("type") != "box_array":
                continue
            fp = f.get("params") or {}
            FL = _rv(fp["length"], pmap)
            FW = _rv(fp["width"], pmap)
            FH = _rv(fp["height"], pmap)
            pos = f.get("positions") or {}
            axis = str(pos.get("axis", "y")).lower()
            count = int(pos["count"])
            pitch = pmap[pos["pitch_param"]]
            centered = bool(pos.get("centered", True))
            cx, cy = L / 2.0, W / 2.0
            add(f"for i in range({count}):")
            if centered:
                add2(f"off = (i - ({count} - 1) / 2.0) * {_fmt(pitch)}")
            else:
                add2(f"off = i * {_fmt(pitch)}")
            if axis == "x":
                add2(f"with Locations(({_fmt(cx)} + off, {_fmt(cy)}, {_fmt(BH)})):")
            else:
                add2(f"with Locations(({_fmt(cx)}, {_fmt(cy)} + off, {_fmt(BH)})):")
            lines.append(
                "                "
                + f"Box({_fmt(FL)}, {_fmt(FW)}, {_fmt(FH)}, align=(Align.CENTER, Align.CENTER, Align.MIN))"
            )
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- bracket: base box + vertical plate box + z holes + x holes -------
    if part_type == "bracket":
        if len(boxes) < 2:
            raise ValueError("bracket: requires base box and vertical plate box features")
        base_ = boxes[0].get("params") or {}
        plate_ = boxes[1].get("params") or {}
        L = _rv(base_["length"], pmap)
        W = _rv(base_["width"], pmap)
        BT = _rv(base_["height"], pmap)
        PT = _rv(plate_["length"], pmap)
        TH = _rv(plate_["height"], pmap)
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(BT)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        add(f"Box({_fmt(PT)}, {_fmt(W)}, {_fmt(TH)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        for f in features:
            if f.get("type") != "through_hole":
                continue
            fp = f.get("params") or {}
            pos = f.get("positions") or {}
            if pos.get("kind") != "explicit_xy":
                raise ValueError("bracket: through_hole must use explicit_xy positions")
            d = _rv(fp["diameter"], pmap)
            axis = str(f.get("axis", "z")).lower()
            for pt in pos.get("points") or []:
                pu = _rv(pt["x"], pmap)
                pv = _rv(pt["y"], pmap)
                if axis == "z":
                    add(f"with Locations(({_fmt(pu)}, {_fmt(pv)}, {_fmt(TH / 2.0)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(TH + 4)}, mode=Mode.SUBTRACT)")
                elif axis == "x":
                    add(f"with Locations(({_fmt(PT / 2.0)}, {_fmt(pu)}, {_fmt(pv)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(PT + 4)}, rotation=(0, 90, 0), mode=Mode.SUBTRACT)")
                else:
                    raise ValueError(f"bracket: unsupported hole axis {axis!r}")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- enclosure: outer box + hollow cavity + bottom corner holes --------
    if part_type == "enclosure":
        if not boxes:
            raise ValueError("enclosure: missing base box feature")
        bp_ = boxes[0].get("params") or {}
        L = _rv(bp_["length"], pmap)
        W = _rv(bp_["width"], pmap)
        H = _rv(bp_["height"], pmap)
        t = pmap["wall_thickness"]
        bottom = pmap.get("bottom_thickness", t)
        top = pmap.get("top_thickness", 0.0)
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(H)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        inner_l = L - 2.0 * t
        inner_w = W - 2.0 * t
        cut_h = (H - bottom + 1.0) if top <= 1e-9 else (H - bottom - top)
        add(f"with Locations(({_fmt(t)}, {_fmt(t)}, {_fmt(bottom)})):")
        add2(
            f"Box({_fmt(inner_l)}, {_fmt(inner_w)}, {_fmt(cut_h)}, align=(Align.MIN, Align.MIN, Align.MIN), mode=Mode.SUBTRACT)"
        )
        for f in features:
            if f.get("type") != "through_hole":
                continue
            fp = f.get("params") or {}
            pos = f.get("positions") or {}
            if pos.get("kind") != "corners":
                raise ValueError("enclosure: through_hole must use corners positions")
            d = _rv(fp["diameter"], pmap)
            inset = pmap[pos["inset_param"]]
            pts = [(inset, inset), (L - inset, inset), (inset, W - inset), (L - inset, W - inset)]
            for px, py in pts:
                add(f"with Locations(({_fmt(px)}, {_fmt(py)}, {_fmt(bottom / 2.0)})):")
                add2(f"Cylinder({_fmt(d / 2)}, {_fmt(bottom + 2)}, mode=Mode.SUBTRACT)")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    # ---- bridge_block: box + square through slot + corner holes -------------
    if part_type == "bridge_block":
        if not boxes:
            raise ValueError("bridge_block: missing base box feature")
        bp_ = boxes[0].get("params") or {}
        L = _rv(bp_["length"], pmap)
        W = _rv(bp_["width"], pmap)
        H = _rv(bp_["height"], pmap)
        add(f"Box({_fmt(L)}, {_fmt(W)}, {_fmt(H)}, align=(Align.MIN, Align.MIN, Align.MIN))")
        for f in features:
            ftype = f.get("type")
            fp = f.get("params") or {}
            pos = f.get("positions") or {}
            if ftype == "through_slot":
                sl = _rv(fp["length"], pmap)
                sw = _rv(fp["width"], pmap)
                if pos.get("kind") != "explicit_xy":
                    raise ValueError("bridge_block: through_slot must use explicit_xy positions")
                for pt in pos.get("points") or []:
                    cx = _rv(pt["x"], pmap)
                    cy = _rv(pt["y"], pmap)
                    add(f"with Locations(({_fmt(cx)}, {_fmt(cy)}, {_fmt(H / 2.0)})):")
                    add2(f"Box({_fmt(sl)}, {_fmt(sw)}, {_fmt(H + 4)}, mode=Mode.SUBTRACT)")
            elif ftype == "through_hole":
                if str(f.get("axis", "z")).lower() != "z":
                    raise ValueError("bridge_block: through_hole axis must be z")
                d = _rv(fp["diameter"], pmap)
                if pos.get("kind") != "explicit_xy":
                    raise ValueError("bridge_block: through_hole must use explicit_xy positions")
                for pt in pos.get("points") or []:
                    cx = _rv(pt["x"], pmap)
                    cy = _rv(pt["y"], pmap)
                    add(f"with Locations(({_fmt(cx)}, {_fmt(cy)}, {_fmt(H / 2.0)})):")
                    add2(f"Cylinder({_fmt(d / 2)}, {_fmt(H + 4)}, mode=Mode.SUBTRACT)")
        lines += ["    return bp.part", ""]
        return "\n".join(lines)

    raise ValueError(f"unsupported part_type for L3 build script: {part_type!r}")


# ---------------------------------------------------------------------------
# L3 evaluation of one prediction record
# ---------------------------------------------------------------------------
def evaluate_prediction(
    record: Mapping[str, Any],
    *,
    artifact_root: Path,
    sandbox_config: Any | None = None,
) -> dict[str, Any]:
    res: DrawingToSpecResult = map_prediction_record(record)
    image_id = record.get("image_id")
    entry: dict[str, Any] = {
        "image_id": image_id,
        "geometry_family": res.geometry_family,
        "part_type": res.spec_v2.get("part_type"),
        "title": res.spec_v2.get("title"),
        "summary": res.spec_v2.get("summary"),
        "ready": res.ready,
        "derived_items": res.derived_items,
        "open_questions": list(res.open_questions),
        "validate_spec_ok": None,
        "validate_spec_structural_errors": [],
        "validate_spec_semantic_errors": [],
        "build_pass": None,
        "build_ok": None,
        "step_ok": None,
        "gates": None,
        "bbox": None,
        "volume": None,
        "solid_count": None,
        "shape_valid": None,
        "shells_manifold": None,
        "error": None,
    }
    if not res.ready or res.spec_v1 is None:
        return entry

    v1 = res.spec_v1
    structural, sem = validate_spec(v1)
    entry["validate_spec_ok"] = bool(not structural and sem.ok and not sem.blocks_codegen)
    entry["validate_spec_structural_errors"] = list(structural)
    entry["validate_spec_semantic_errors"] = [f"[{e.code}] {e.path}: {e.message}" for e in sem.errors]
    if not entry["validate_spec_ok"]:
        entry["build_pass"] = False
        entry["error"] = "validate_spec failed"
        return entry

    try:
        script = generate_build123d_script(v1)
    except Exception as exc:  # pragma: no cover - defensive
        entry["build_pass"] = False
        entry["error"] = f"script_generation_error: {type(exc).__name__}: {exc}"
        return entry
    entry["script_sha256"] = hashlib.sha256(script.encode("utf-8")).hexdigest()

    from ais.pipeline import run_part  # local import keeps module load light

    safe_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(image_id or "item"))
    adir = artifact_root / safe_id
    adir.mkdir(parents=True, exist_ok=True)
    try:
        runres = run_part(v1, script, artifact_dir=adir, sandbox_config=sandbox_config)
    except Exception as exc:  # pragma: no cover - defensive
        entry["build_pass"] = False
        entry["build_ok"] = False
        entry["error"] = f"{type(exc).__name__}: {exc}"
        return entry

    build_ok = bool(runres.build.get("ok"))
    step_ok = bool(runres.step_validation and runres.step_validation.get("ok"))
    gates = {c.get("id"): c.get("status") for c in runres.checks}
    gate_fail = [cid for cid in ("C1", "C2", "C3", "C4") if gates.get(cid) != "pass"]
    build_pass = bool(build_ok and step_ok and not gate_fail)
    m = runres.measurement or {}
    entry.update(
        {
            "build_pass": build_pass,
            "build_ok": build_ok,
            "step_ok": step_ok,
            "gates": gates,
            "bbox": [round(float(x), 6) for x in (m.get("bbox_size") or [])] or None,
            "volume": round(float(m["volume"]), 6) if m.get("volume") is not None else None,
            "solid_count": m.get("solid_count"),
            "shape_valid": m.get("shape_valid"),
            "shells_manifold": m.get("shells_manifold"),
            "error": None
            if build_pass
            else (runres.build.get("message") or runres.build.get("error_code") or "gate failure"),
        }
    )
    return entry


# ---------------------------------------------------------------------------
# Report builder / CLI
# ---------------------------------------------------------------------------
def build_l3_report(predictions_path: Path, *, artifact_root: Path, sandbox_config: Any | None = None) -> dict[str, Any]:
    raw_bytes = Path(predictions_path).read_bytes()
    pred_sha = hashlib.sha256(raw_bytes).hexdigest()
    doc = json.loads(raw_bytes.decode("utf-8"))
    predictions = doc.get("predictions") if isinstance(doc, Mapping) else doc
    if not isinstance(predictions, Sequence):
        raise ValueError("predictions JSON must contain a 'predictions' list")

    per_image = [evaluate_prediction(rec, artifact_root=artifact_root, sandbox_config=sandbox_config) for rec in predictions]
    total = len(per_image)
    ready_items = [p for p in per_image if p["ready"]]
    ready_count = len(ready_items)
    build_pass_count = sum(1 for p in ready_items if p["build_pass"] is True)
    validate_pass_count = sum(1 for p in ready_items if p["validate_spec_ok"] is True)
    not_ready = [p for p in per_image if not p["ready"]]

    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA,
        "generated_at": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scoring_only": True,
        "llm_calls": 0,
        "note": (
            "L3 end-to-end only: drawing dimensions/parameters -> features -> enriched PartSpec v2 -> "
            "v1 downgrade -> untouched validate_spec + real build123d 0.15 sandbox build. "
            "L1/L2 are not re-scored here. Three counts are strictly separated."
        ),
        "predictions_file": str(predictions_path),
        "predictions_sha256": pred_sha,
        "total": total,
        "ready_count": ready_count,
        "ready_fraction": f"{ready_count}/{total}",
        "build_pass_count": build_pass_count,
        "build_pass_fraction": f"{build_pass_count}/{ready_count}",
        "validate_spec_pass_count": validate_pass_count,
        "not_ready_count": len(not_ready),
        "three_part_counts": {
            "ready_count/total": f"{ready_count}/{total}",
            "build_pass_count/ready_count": f"{build_pass_count}/{ready_count}",
            "ready_count": ready_count,
            "total": total,
            "build_pass_count": build_pass_count,
        },
        "per_image": per_image,
        "not_ready_open_questions": {str(p["image_id"]): list(p["open_questions"]) for p in not_ready},
    }
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="L3 drawing->PartSpec end-to-end runner (real build123d sandbox build)")
    parser.add_argument("--predictions", default=str(DEFAULT_PREDICTIONS))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    parser.add_argument("--artifacts-dir", default=None, help="optional directory to keep STEP/STL artifacts")
    args = parser.parse_args(argv)

    predictions_path = Path(args.predictions)
    out_path = Path(args.out)

    from ais.sandbox import SandboxConfig

    tmp_ctx = None
    if args.artifacts_dir:
        artifact_root = Path(args.artifacts_dir)
        artifact_root.mkdir(parents=True, exist_ok=True)
    else:
        tmp_ctx = tempfile.TemporaryDirectory(prefix="ais-l3-e2e-")
        artifact_root = Path(tmp_ctx.name) / "artifacts"
        artifact_root.mkdir(parents=True, exist_ok=True)

    sandbox_config = SandboxConfig(wall_seconds=60.0, cpu_seconds=40, workdir_root=str(artifact_root / "_sandbox"))
    try:
        report = build_l3_report(predictions_path, artifact_root=artifact_root, sandbox_config=sandbox_config)
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    report_sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
    sidecar = out_path.with_name(out_path.name + ".sha256")
    sidecar.write_text(f"{report_sha}  {out_path.name}\n", encoding="utf-8")

    print(f"L3 report: {out_path}")
    print(f"  ready_count/total = {report['ready_fraction']}")
    print(f"  build_pass_count/ready_count = {report['build_pass_fraction']}")
    print(f"  report sha256 = {report_sha}")
    for p in report["per_image"]:
        if p["ready"]:
            print(
                f"  [ready] {p['image_id']} {p['geometry_family']} validate={p['validate_spec_ok']} "
                f"build={p['build_pass']} bbox={p['bbox']} volume={p['volume']} solids={p['solid_count']} err={p['error']}"
            )
        else:
            print(f"  [NOT ready] {p['image_id']} {p['geometry_family']} open_questions={len(p['open_questions'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
