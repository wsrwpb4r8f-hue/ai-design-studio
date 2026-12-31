#!/usr/bin/env python3
"""Phase 2c benchmark — large-assembly per-frame rebuild + GLB export cost.

Scope (handoff #131-3, based on facts probed in docs/PHASE2_RESEARCH.md §4.1):

  * A build123d 0.15.0 assembly is ``Compound(children=[...])``.  Moving a
    child (``RevoluteJoint.attach(angle=...)`` / ``LinearJoint.attach(position=...)``)
    does NOT update an already-built parent ``Compound`` — the ``Compound``
    must be rebuilt every frame before anything is exported from it.
  * ``export_gltf(asm, path, binary=True)`` writes a GLB with one node per
    child (name = ``label``), node transform = the child's location, mesh in
    part-local coordinates, and **no animation tracks** (``animations=0``).

For assembly sizes 10 / 30 / 50 parts this script really builds parametric
build123d solids (``Box`` + boolean ``Cylinder`` boss / hole, base plate with
mounting bores), attaches them with real ``RevoluteJoint`` (hinge arms) and
``LinearJoint`` (exploding sliders), and measures:

  1. Initial geometry build time and peak memory (``tracemalloc`` + RSS).
  2. Per-frame pose update + parent ``Compound`` rebuild time (median / p95
     over >= 10 frames), asserting that every adjacent frame's pose signature
     md5 and the assembly bounding box really change, and asserting that a
     stale (non-rebuilt) ``Compound`` does not follow the motion.
  3. ``export_gltf`` (binary GLB) time and file size, once with one fresh
     B-rep per part ("no reuse") and once with ``copy.copy`` instances that
     share one ``TopoDS_TShape`` ("duplicate reuse").
  4. The derived comparison "offline per-frame rebuild + export" vs "export
     one static GLB once + Three.js drives node matrices / keyframes",
     including the theoretical FPS ceilings (CPU) and the streaming bandwidth
     that a per-frame GLB would need.

Everything is measured for real on the host CPU; the client-side Three.js
per-frame cost is an explicit *estimate* (this sandbox has no browser/GPU)
and is labelled as such in docs/PHASE2C_ASSEMBLY_BENCH.md.

Only the Python standard library, ``build123d`` and (for GLB inspection)
``pygltflib`` are used.  Nothing in ``ais/`` is imported or modified.

Usage (from the repository root, with the project venv):

    .venv/bin/python scripts/bench_assembly_rebuild.py \\
        --parts 10,30,50 --frames 12 --export-repeats 7 \\
        --workdir /workspace/.scratch/phase2c-bench

The script runs one isolated subprocess per assembly size (clean RSS /
tracemalloc per size) and aggregates the raw numbers into
``<workdir>/results.json`` (override with ``--out``).
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

# ---------------------------------------------------------------------------
# Benchmark geometry constants (millimetres / degrees)
# ---------------------------------------------------------------------------
CELL_MM = 110.0            # grid pitch: one moving part per cell, no overlap at rest
BASE_THICKNESS_MM = 8.0
BASE_MARGIN_MM = 24.0
EXPLODE_RANGE_MM = 50.0    # LinearJoint travel of the exploding sliders
SWEEP_DEG = 90.0           # hinge angle sweep, -45 deg .. +45 deg
SLIDER_EVERY = 5           # every 5th moving part is a LinearJoint slider

# Parametric part dimension sets (the "spec" of the two moving part types)
ARM_PARAMS = {
    "length": 48.0,
    "width": 12.0,
    "thickness": 5.0,
    "boss_diameter": 14.0,
    "hole_diameter": 6.0,
}
SLIDER_PARAMS = {
    "width": 18.0,
    "height": 10.0,
    "pin_diameter": 8.0,
    "pin_height": 6.0,
    "hole_diameter": 4.0,
}
BASE_HOLE_DIAMETER = 8.0


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear-interpolated percentile (same definition as numpy.percentile)."""
    if not sorted_values:
        raise ValueError("empty sample")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = (len(sorted_values) - 1) * q
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)


def _stats(samples_ms: list[float]) -> dict:
    s = sorted(samples_ms)
    return {
        "samples_ms": [round(x, 4) for x in samples_ms],
        "n": len(samples_ms),
        "min_ms": round(s[0], 4),
        "median_ms": round(statistics.median(s), 4),
        "p95_ms": round(_percentile(s, 0.95), 4),
        "max_ms": round(s[-1], 4),
        "mean_ms": round(statistics.fmean(s), 4),
    }


def _proc_status_kb(field: str) -> float | None:
    """Read a field such as VmRSS / VmHWM (kB) from /proc/self/status."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith(field + ":"):
                    return float(line.split()[1])
    except OSError:
        return None
    return None


def _peak_rss_kb() -> float | None:
    try:
        import resource  # Unix only
    except ImportError:  # pragma: no cover - Windows
        return None
    usage = resource.getrusage(resource.RUSAGE_SELF)
    # Linux reports kB, macOS reports bytes
    if sys.platform == "darwin":
        return usage.ru_maxrss / 1024.0
    return float(usage.ru_maxrss)


def _kb_to_mib(kb: float | None) -> float | None:
    return None if kb is None else round(kb / 1024.0, 2)


def _bbox_list(shape) -> list[float]:
    bb = shape.bounding_box()
    return [
        round(bb.min.X, 4), round(bb.min.Y, 4), round(bb.min.Z, 4),
        round(bb.max.X, 4), round(bb.max.Y, 4), round(bb.max.Z, 4),
    ]


# ---------------------------------------------------------------------------
# Assembly construction (real build123d 0.15.0 parametric solids)
# ---------------------------------------------------------------------------
def grid_layout(n_parts: int) -> dict:
    """Deterministic grid layout for ``n_parts`` (1 base plate + n_parts-1 movers)."""
    if n_parts < 2:
        raise ValueError("need at least 2 parts (1 base plate + movers)")
    cols = int(math.ceil(math.sqrt(n_parts)))
    rows = int(math.ceil(n_parts / cols))
    base_x = cols * CELL_MM + BASE_MARGIN_MM
    base_y = rows * CELL_MM + BASE_MARGIN_MM
    positions = []
    kinds = []
    for i in range(n_parts):
        x = (i % cols - (cols - 1) / 2.0) * CELL_MM
        y = (i // cols - (rows - 1) / 2.0) * CELL_MM
        positions.append((x, y))
        if i == 0:
            kinds.append("base_plate")
        elif i % SLIDER_EVERY == 0:
            kinds.append("slider")
        else:
            kinds.append("arm")
    return {
        "cols": cols,
        "rows": rows,
        "cell_mm": CELL_MM,
        "base_mm": [base_x, base_y, BASE_THICKNESS_MM],
        "positions_mm": positions,
        "kinds": kinds,
        "n_arms": sum(1 for k in kinds if k == "arm"),
        "n_sliders": sum(1 for k in kinds if k == "slider"),
    }


def make_base_plate(bx: float, by: float, thick: float):
    """Base plate Box with four corner mounting bores (boolean cut)."""
    from build123d import Box, Cylinder, Pos

    plate = Box(bx, by, thick)
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            plate = plate - Pos(
                sx * (bx / 2.0 - 12.0), sy * (by / 2.0 - 12.0), 0.0
            ) * Cylinder(BASE_HOLE_DIAMETER / 2.0, thick * 3.0)
    plate.label = "base_plate"
    return plate


def make_arm(idx: int, params: dict, label: str | None = None):
    """Hinged arm: Box + cylindrical boss at the pivot end - through hole.

    Local origin = arm box centre.  The hinge pivot sits at
    ``(0, -length/2, 0)`` in part-local coordinates (returned with the shape).
    """
    from build123d import Box, Cylinder, Pos

    length = params["length"]
    width = params["width"]
    thick = params["thickness"]
    boss_d = params["boss_diameter"]
    hole_d = params["hole_diameter"]

    part = Box(width, length, thick)
    pivot = (0.0, -length / 2.0, 0.0)
    part = part + Pos(*pivot) * Cylinder(boss_d / 2.0, thick * 1.6)
    part = part - Pos(*pivot) * Cylinder(hole_d / 2.0, thick * 3.0)
    part.label = label or f"arm_{idx:02d}"
    return part, pivot


def make_slider(idx: int, params: dict, label: str | None = None):
    """Exploding slider: Box + top locating pin - through bore.

    Local origin = box centre; the mount point is the bottom face centre
    ``(0, 0, -height/2)``.  Returned with the shape.
    """
    from build123d import Box, Cylinder, Pos

    width = params["width"]
    height = params["height"]
    pin_d = params["pin_diameter"]
    pin_h = params["pin_height"]
    hole_d = params["hole_diameter"]

    part = Box(width, width, height)
    part = part + Pos(0.0, 0.0, height / 2.0 + pin_h / 2.0) * Cylinder(pin_d / 2.0, pin_h)
    part = part - Pos(0.0, 0.0, pin_h / 2.0) * Cylinder(hole_d / 2.0, height + pin_h + 4.0)
    part.label = label or f"slider_{idx:02d}"
    return part, (0.0, 0.0, -height / 2.0)


def build_assembly(n_parts: int, reuse: bool) -> dict:
    """Build the full assembly + joints.

    ``reuse=False``: every moving part is built from its own parametric
    primitives (own B-rep / own ``TopoDS_TShape`` per instance).
    ``reuse=True``: one arm template and one slider template are built once,
    every instance is ``copy.copy(template)`` (shares the ``TopoDS_TShape``,
    only the ``Location`` differs) — the "duplicate reuse" case.
    """
    from build123d import Axis, Box, Compound, LinearJoint, Location, RevoluteJoint, RigidJoint

    layout = grid_layout(n_parts)
    bx, by, bt = layout["base_mm"]
    positions = layout["positions_mm"]
    kinds = layout["kinds"]

    # --- geometry ---------------------------------------------------------
    t_geom0 = time.perf_counter()
    base = make_base_plate(bx, by, bt)
    parts = [base]

    if reuse:
        arm_tpl, arm_pivot = make_arm(0, ARM_PARAMS, label="arm_template")
        slider_tpl, slider_mount = make_slider(0, SLIDER_PARAMS, label="slider_template")
        for i in range(1, n_parts):
            # NOTE: copies keep the template's identity location here; joints
            # are bound while every part sits at its local origin (a RigidJoint
            # is defined in part-local coordinates), then attach() places it.
            if kinds[i] == "slider":
                p = copy.copy(slider_tpl)
                p.label = f"slider_{i:02d}"
            else:
                p = copy.copy(arm_tpl)
                p.label = f"arm_{i:02d}"
            parts.append(p)
    else:
        for i in range(1, n_parts):
            if kinds[i] == "slider":
                p, _ = make_slider(i, SLIDER_PARAMS)
            else:
                p, _ = make_arm(i, ARM_PARAMS)
            parts.append(p)

    geometry_ms = (time.perf_counter() - t_geom0) * 1000.0

    # --- joints -----------------------------------------------------------
    # Joints are attached to the shapes after all copies exist so a template
    # never carries another instance's joint dictionary.
    arm_pivot = (0.0, -ARM_PARAMS["length"] / 2.0, 0.0)
    slider_mount = (0.0, 0.0, -SLIDER_PARAMS["height"] / 2.0)
    t_joint0 = time.perf_counter()
    movers: list[dict] = []
    for i in range(1, n_parts):
        x, y = positions[i]
        p = parts[i]
        if kinds[i] == "slider":
            RigidJoint(f"mount_{i:02d}", to_part=p, joint_location=Location(slider_mount))
            LinearJoint(
                f"slide_{i:02d}",
                to_part=base,
                axis=Axis((x, y, bt / 2.0), (0, 0, 1)),
                linear_range=(0.0, EXPLODE_RANGE_MM + 10.0),
            )
            movers.append({"index": i, "label": p.label, "kind": "slider", "joint": f"slide_{i:02d}",
                           "part_joint": f"mount_{i:02d}", "pivot_mm": [x, y, bt / 2.0]})
        else:
            RigidJoint(f"pivot_{i:02d}", to_part=p, joint_location=Location(arm_pivot))
            RevoluteJoint(
                f"hinge_{i:02d}",
                to_part=base,
                axis=Axis((x, y, bt / 2.0), (0, 0, 1)),
                angular_range=(-180.0, 180.0),
            )
            movers.append({"index": i, "label": p.label, "kind": "arm", "joint": f"hinge_{i:02d}",
                           "part_joint": f"pivot_{i:02d}", "pivot_mm": [x, y, bt / 2.0]})
    joints_ms = (time.perf_counter() - t_joint0) * 1000.0

    return {
        "layout": layout,
        "base": base,
        "parts": parts,
        "movers": movers,
        "geometry_ms": geometry_ms,
        "joints_ms": joints_ms,
        "total_build_ms": geometry_ms + joints_ms,
        "reuse": reuse,
    }


def pose_frame(k: int, frames: int) -> tuple[float, float]:
    """Frame k pose: hinge angle (deg) and slider explode offset (mm)."""
    f = k / (frames - 1) if frames > 1 else 0.0
    angle_deg = -SWEEP_DEG / 2.0 + SWEEP_DEG * f
    explode_mm = EXPLODE_RANGE_MM * f
    return angle_deg, explode_mm


def attach_pose(asm: dict, angle_deg: float, explode_mm: float) -> None:
    """Apply one pose: every RevoluteJoint.attach + LinearJoint.attach."""
    base = asm["base"]
    parts = asm["parts"]
    joints = base.joints
    for m in asm["movers"]:
        p = parts[m["index"]]
        if m["kind"] == "slider":
            joints[m["joint"]].attach(p.joints[m["part_joint"]], position=explode_mm)
        else:
            joints[m["joint"]].attach(p.joints[m["part_joint"]], angle=angle_deg)


def pose_signature(parts: list) -> str:
    """md5 over every part's bounding box + centre of mass (motion detector)."""
    h = hashlib.md5()
    for p in parts:
        bb = p.bounding_box()
        c = p.center()
        h.update(
            (
                f"{p.label}|{bb.min.X:.4f},{bb.min.Y:.4f},{bb.min.Z:.4f}"
                f"|{bb.max.X:.4f},{bb.max.Y:.4f},{bb.max.Z:.4f}"
                f"|{c.X:.4f},{c.Y:.4f},{c.Z:.4f};"
            ).encode("ascii")
        )
    return h.hexdigest()


def measure_frames(asm: dict, n_frames: int) -> dict:
    """Measure per-frame pose update + Compound rebuild for ``n_frames`` poses."""
    from build123d import Compound

    parts = asm["parts"]
    per_frame: list[dict] = []
    stale_asm = None
    stale_bbox0 = None
    stale_bbox_after_pose_change = None
    stale_bbox_after_rebuild = None
    stale_children_after_rebuild = None
    stale_differs_from_rebuilt_frame1 = None
    signatures: list[str] = []
    bboxes: list[list[float]] = []
    sig_ms: list[float] = []

    for k in range(n_frames):
        angle_deg, explode_mm = pose_frame(k, n_frames)

        t0 = time.perf_counter()
        attach_pose(asm, angle_deg, explode_mm)
        pose_ms = (time.perf_counter() - t0) * 1000.0

        if k == 1 and stale_asm is not None:
            # The frame-0 Compound has NOT been rebuilt after this pose change:
            # it must still describe the frame-0 geometry.
            stale_bbox_after_pose_change = _bbox_list(stale_asm)

        t0 = time.perf_counter()
        asm_compound = Compound(label="assembly", children=parts)
        rebuild_ms = (time.perf_counter() - t0) * 1000.0

        if k == 0:
            # Keep the first frame's Compound around as the "stale" object.
            stale_asm = asm_compound
            stale_bbox0 = _bbox_list(stale_asm)
        elif k == 1:
            # Building a new parent Compound re-parents the shared children, so
            # the old Compound is left with no children (and a stale / remnant
            # kernel shape): retaining an old Compound is not supported.
            stale_children_after_rebuild = len(stale_asm.children)
            stale_bbox_after_rebuild = _bbox_list(stale_asm)
            rebuilt_bbox1 = _bbox_list(asm_compound)
            stale_differs_from_rebuilt_frame1 = (
                stale_bbox_after_pose_change != rebuilt_bbox1
            )

        t0 = time.perf_counter()
        sig = pose_signature(parts)
        sig_ms.append((time.perf_counter() - t0) * 1000.0)
        sig_bbox = _bbox_list(asm_compound)

        signatures.append(sig)
        bboxes.append(sig_bbox)
        per_frame.append(
            {
                "frame": k,
                "angle_deg": round(angle_deg, 6),
                "explode_mm": round(explode_mm, 6),
                "pose_ms": round(pose_ms, 4),
                "rebuild_ms": round(rebuild_ms, 4),
                "frame_ms": round(pose_ms + rebuild_ms, 4),
                "pose_md5": sig,
                "asm_bbox_mm": sig_bbox,
            }
        )

    # ---- assertions: the pose really moved every frame -------------------
    adjacent_md5_distinct = all(
        signatures[i] != signatures[i + 1] for i in range(len(signatures) - 1)
    )
    adjacent_bbox_distinct = all(
        bboxes[i] != bboxes[i + 1] for i in range(len(bboxes) - 1)
    )
    if not adjacent_md5_distinct:
        raise AssertionError("pose md5 did not change between adjacent frames")
    if not adjacent_bbox_distinct:
        raise AssertionError("assembly bounding box did not change between adjacent frames")

    # ---- pitfall control: a non-rebuilt Compound does not follow the pose ----
    stale_unchanged = stale_bbox_after_pose_change == stale_bbox0
    stale_differs_from_last = stale_bbox_after_pose_change != bboxes[-1]
    if not stale_unchanged:
        raise AssertionError("stale Compound unexpectedly followed a child pose change")

    pose_stats = _stats([f["pose_ms"] for f in per_frame])
    rebuild_stats = _stats([f["rebuild_ms"] for f in per_frame])
    frame_stats = _stats([f["frame_ms"] for f in per_frame])

    return {
        "n_frames": n_frames,
        "sweep": {"angle_deg": [-SWEEP_DEG / 2.0, SWEEP_DEG / 2.0],
                  "explode_mm": [0.0, EXPLODE_RANGE_MM]},
        "pose_ms": pose_stats,
        "rebuild_ms": rebuild_stats,
        "frame_ms": frame_stats,
        "signature_compute_ms": _stats(sig_ms),
        "per_frame": per_frame,
        "all_adjacent_md5_distinct": adjacent_md5_distinct,
        "all_adjacent_bbox_distinct": adjacent_bbox_distinct,
        "stale_compound_unchanged_by_pose_change": stale_unchanged,
        "stale_compound_differs_from_rebuilt_frame1": stale_differs_from_rebuilt_frame1,
        "stale_compound_bbox_after_pose_change_mm": stale_bbox_after_pose_change,
        "stale_compound_bbox_after_rebuild_mm": stale_bbox_after_rebuild,
        "stale_compound_children_after_rebuild": stale_children_after_rebuild,
        "stale_bbox_equals_frame0": stale_bbox_after_pose_change == stale_bbox0,
        "stale_bbox_differs_from_last_frame": stale_differs_from_last,
        "stale_bbox_mm": stale_bbox_after_pose_change,
        "last_frame_bbox_mm": bboxes[-1],
    }


def measure_export(asm: dict, path: Path, repeats: int) -> dict:
    """Time ``export_gltf(..., binary=True)``: 1 warm-up + ``repeats`` samples."""
    from build123d import Compound, export_gltf

    asm_compound = Compound(label="assembly", children=asm["parts"])
    t0 = time.perf_counter()
    export_gltf(asm_compound, str(path), binary=True)
    warmup_ms = (time.perf_counter() - t0) * 1000.0
    warmup_size = path.stat().st_size

    samples = []
    sizes = []
    returns = []
    for _ in range(repeats):
        t0 = time.perf_counter()
        ok = export_gltf(asm_compound, str(path), binary=True)
        samples.append((time.perf_counter() - t0) * 1000.0)
        sizes.append(path.stat().st_size)
        returns.append(bool(ok))

    out = _stats(samples)
    out.update(
        {
            "warmup_ms": round(warmup_ms, 4),
            "warmup_size_bytes": warmup_size,
            "size_bytes": sizes[0],
            "size_kib": round(sizes[0] / 1024.0, 2),
            "size_mib": round(sizes[0] / (1024.0 * 1024.0), 4),
            "sizes_identical_across_repeats": len(set(sizes)) == 1,
            "export_return_all_true": all(returns),
            "path": str(path),
        }
    )
    return out


def glb_stats(path: Path) -> dict:
    """Inspect a GLB with pygltflib (nodes / meshes / dedupe / animations)."""
    stats: dict = {"available": False}
    try:
        from pygltflib import GLTF2
    except Exception as exc:  # pragma: no cover - optional tool
        stats["error"] = f"pygltflib unavailable: {exc}"
        return stats

    g = GLTF2().load(str(path))
    nodes = g.nodes or []
    meshes = g.meshes or []
    accessors = g.accessors or []

    pos_refs = []
    idx_refs = []
    primitives = 0
    logical_triangles = 0
    for m in meshes:
        for prim in m.primitives:
            primitives += 1
            pos_refs.append(prim.attributes.POSITION)
            if prim.indices is not None:
                idx_refs.append(prim.indices)
                logical_triangles += accessors[prim.indices].count // 3

    stored_triangles = 0
    seen_idx = set()
    for ai in idx_refs:
        if ai not in seen_idx:
            seen_idx.add(ai)
            stored_triangles += accessors[ai].count // 3

    nodes_with_transform = sum(
        1
        for n in nodes
        if any(x is not None for x in (n.translation, n.rotation, n.scale, n.matrix))
    )
    node_names = [n.name for n in nodes]
    mesh_names = [m.name for m in meshes]

    stats.update(
        {
            "available": True,
            "size_bytes": path.stat().st_size,
            "nodes": len(nodes),
            "node_names": node_names,
            "meshes": len(meshes),
            "mesh_names": mesh_names[:12],
            "mesh_names_all_distinct": len(set(mesh_names)) == len(mesh_names),
            "primitives": primitives,
            "position_accessor_refs": len(pos_refs),
            "unique_position_accessors": len(set(pos_refs)),
            "unique_index_accessors": len(set(idx_refs)),
            "logical_triangles": logical_triangles,
            "stored_triangles": stored_triangles,
            "geometry_dedupe_factor": round(len(pos_refs) / max(1, len(set(pos_refs))), 2),
            "animations": len(g.animations or []),
            "skins": len(g.skins or []),
            "nodes_with_transform": nodes_with_transform,
            "buffer_bytes": sum(b.byteLength for b in (g.buffers or [])),
        }
    )
    return stats


# ---------------------------------------------------------------------------
# Single-size run (executed in its own subprocess for clean RSS/tracemalloc)
# ---------------------------------------------------------------------------
def run_single(n_parts: int, n_frames: int, repeats: int, workdir: Path) -> dict:
    import build123d as bd

    workdir.mkdir(parents=True, exist_ok=True)
    rss_before_kb = _proc_status_kb("VmRSS")
    hwm_before_kb = _proc_status_kb("VmHWM") or _peak_rss_kb()

    # ---- 1) unique-geometry build (fresh B-rep per part) -----------------
    tracemalloc.start()
    t0 = time.perf_counter()
    asm_unique = build_assembly(n_parts, reuse=False)
    unique_wall_ms = (time.perf_counter() - t0) * 1000.0
    cur_b, peak_b = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    rss_after_unique_kb = _proc_status_kb("VmRSS")
    hwm_after_unique_kb = _proc_status_kb("VmHWM") or _peak_rss_kb()
    unique_build = {
        "geometry_ms": round(asm_unique["geometry_ms"], 3),
        "joints_ms": round(asm_unique["joints_ms"], 3),
        "total_ms": round(asm_unique["total_build_ms"], 3),
        "wall_ms_including_tracemalloc_overhead": round(unique_wall_ms, 3),
        "tracemalloc_peak_bytes": int(peak_b),
        "tracemalloc_peak_mib": round(peak_b / (1024.0 * 1024.0), 3),
        "tracemalloc_current_bytes": int(cur_b),
        "rss_before_build_mib": _kb_to_mib(rss_before_kb),
        "rss_after_build_mib": _kb_to_mib(rss_after_unique_kb),
        "rss_delta_mib": (
            None
            if (rss_before_kb is None or rss_after_unique_kb is None)
            else round((rss_after_unique_kb - rss_before_kb) / 1024.0, 2)
        ),
        "peak_rss_hwm_before_build_mib": _kb_to_mib(hwm_before_kb),
        "peak_rss_hwm_after_build_mib": _kb_to_mib(hwm_after_unique_kb),
        "peak_rss_hwm_delta_mib": (
            None
            if (hwm_before_kb is None or hwm_after_unique_kb is None)
            else round((hwm_after_unique_kb - hwm_before_kb) / 1024.0, 2)
        ),
    }

    # ---- 2) reused-TShape build (copy.copy instances) --------------------
    asm_reuse = build_assembly(n_parts, reuse=True)
    reuse_build = {
        "geometry_ms": round(asm_reuse["geometry_ms"], 3),
        "joints_ms": round(asm_reuse["joints_ms"], 3),
        "total_ms": round(asm_reuse["total_build_ms"], 3),
    }

    # ---- 3) frame loop: pose update + Compound rebuild -------------------
    frames_unique = measure_frames(asm_unique, n_frames)
    frames_reuse = measure_frames(asm_reuse, n_frames)

    # ---- 4) export_gltf (GLB): no reuse vs reused ------------------------
    glb_u_path = workdir / f"assembly_{n_parts:02d}_unique.glb"
    glb_r_path = workdir / f"assembly_{n_parts:02d}_reuse.glb"
    export_unique = measure_export(asm_unique, glb_u_path, repeats)
    export_reuse = measure_export(asm_reuse, glb_r_path, repeats)

    glb_u = glb_stats(glb_u_path)
    glb_r = glb_stats(glb_r_path)

    labels_u = sorted(p.label for p in asm_unique["parts"])
    for glb in (glb_u, glb_r):
        if glb.get("available"):
            # every part is a child node named after its label; the root node
            # is the assembly Compound itself (label "assembly")
            names = sorted(
                n for n in glb.get("node_names", []) if n and n != "assembly"
            )
            glb["node_names_match_part_labels"] = names == labels_u

    transforms_match = None
    if glb_u.get("available") and glb_r.get("available"):
        # same final pose exported two ways: per-node transforms must be
        # identical (only the geometry storage differs: dedupe vs not).
        from pygltflib import GLTF2

        def _transforms(path: Path) -> dict:
            g = GLTF2().load(str(path))
            out = {}
            for n in g.nodes:
                if not n.name or n.name == "assembly":
                    continue
                t = tuple(round(v, 6) for v in (n.translation or []))
                r = tuple(round(v, 6) for v in (n.rotation or []))
                out[n.name] = (t, r)
            return out

        transforms_match = _transforms(glb_u_path) == _transforms(glb_r_path)
    glb_u["node_transforms_match_reuse"] = transforms_match
    glb_r["node_transforms_match_unique"] = transforms_match

    peak_rss_full_kb = _peak_rss_kb()

    return {
        "n_parts": n_parts,
        "layout": {
            "cols": asm_unique["layout"]["cols"],
            "rows": asm_unique["layout"]["rows"],
            "cell_mm": asm_unique["layout"]["cell_mm"],
            "base_mm": asm_unique["layout"]["base_mm"],
            "n_arms": asm_unique["layout"]["n_arms"],
            "n_sliders": asm_unique["layout"]["n_sliders"],
        },
        "part_params": {"arm": ARM_PARAMS, "slider": SLIDER_PARAMS,
                        "base_hole_diameter": BASE_HOLE_DIAMETER},
        "build_unique": unique_build,
        "build_reuse": reuse_build,
        "frames_unique": frames_unique,
        "frames_reuse": frames_reuse,
        "export_unique": export_unique,
        "export_reuse": export_reuse,
        "glb_unique": glb_u,
        "glb_reuse": glb_r,
        "peak_rss_full_run_mib": _kb_to_mib(peak_rss_full_kb),
        "build123d": getattr(bd, "__version__", "unknown"),
    }


# ---------------------------------------------------------------------------
# Derived comparison numbers (offline per-frame pipeline vs static GLB)
# ---------------------------------------------------------------------------
def derive(case: dict) -> dict:
    fu = case["frames_unique"]
    fr = case["frames_reuse"]
    eu = case["export_unique"]
    er = case["export_reuse"]
    gu = case["glb_unique"]
    gr = case["glb_reuse"]

    frame_med = fu["frame_ms"]["median_ms"]
    frame_p95 = fu["frame_ms"]["p95_ms"]
    pose_med = fu["pose_ms"]["median_ms"]
    rebuild_med = fu["rebuild_ms"]["median_ms"]
    export_u_med = eu["median_ms"]
    export_u_p95 = eu["p95_ms"]
    export_r_med = er["median_ms"]

    # offline per-frame rebuild + export pipeline (server CPU, this host)
    offline_med = frame_med + export_u_med
    offline_p95 = frame_p95 + export_u_p95
    fps_offline_med = 1000.0 / offline_med if offline_med > 0 else None
    fps_offline_p95 = 1000.0 / offline_p95 if offline_p95 > 0 else None

    # viewport-only path: pose update + Compound rebuild, no export
    fps_rebuild_only = 1000.0 / frame_med if frame_med > 0 else None

    # using the reused-TShape GLB (smaller) for the offline stream as well
    offline_reuse_med = pose_med + rebuild_med + export_r_med
    fps_offline_reuse_med = 1000.0 / offline_reuse_med if offline_reuse_med > 0 else None

    size_u = eu["size_bytes"]
    size_r = er["size_bytes"]

    def download_s(size_bytes: int, mbps: float) -> float:
        return round(size_bytes * 8.0 / (mbps * 1e6), 4)

    def stream_mbps(size_bytes: int, fps: float) -> float:
        return round(size_bytes * 8.0 * fps / 1e6, 2)

    derived = {
        "offline_per_frame_pipeline_ms_median": round(offline_med, 3),
        "offline_per_frame_pipeline_ms_p95": round(offline_p95, 3),
        "offline_fps_ceiling_cpu_median": round(fps_offline_med, 3),
        "offline_fps_ceiling_cpu_p95": round(fps_offline_p95, 3),
        "offline_reuse_glb_pipeline_ms_median": round(offline_reuse_med, 3),
        "offline_reuse_glb_fps_ceiling_cpu_median": round(fps_offline_reuse_med, 3),
        "rebuild_only_fps_ceiling_cpu": round(fps_rebuild_only, 2),
        "export_share_of_offline_frame_pct": round(100.0 * export_u_med / offline_med, 2),
        "export_time_share_unique_vs_reuse": round(export_u_med / export_r_med, 3),
        "size_ratio_unique_over_reuse": round(size_u / size_r, 3),
        "glb_unique_mib": round(size_u / (1024.0 * 1024.0), 4),
        "glb_reuse_mib": round(size_r / (1024.0 * 1024.0), 4),
        "per_frame_glb_bytes_unique": size_u,
        "per_frame_glb_bytes_reuse": size_r,
        "static_glb_reuse_download_s": {
            "10mbps": download_s(size_r, 10.0),
            "50mbps": download_s(size_r, 50.0),
            "100mbps": download_s(size_r, 100.0),
        },
        "per_frame_stream_mbps_unique": {
            "30fps": stream_mbps(size_u, 30.0),
            "60fps": stream_mbps(size_u, 60.0),
        },
        "per_frame_stream_mbps_reuse": {
            "30fps": stream_mbps(size_r, 30.0),
            "60fps": stream_mbps(size_r, 60.0),
        },
        "bandwidth_limited_fps_unique": {
            "10mbps": round(10e6 / (size_u * 8.0), 3),
            "50mbps": round(50e6 / (size_u * 8.0), 3),
            "100mbps": round(100e6 / (size_u * 8.0), 3),
        },
        "bandwidth_limited_fps_reuse": {
            "10mbps": round(10e6 / (size_r * 8.0), 3),
            "50mbps": round(50e6 / (size_r * 8.0), 3),
            "100mbps": round(100e6 / (size_r * 8.0), 3),
        },
        "frames_reuse_rebuild_ms_median": fr["rebuild_ms"]["median_ms"],
        "frames_reuse_pose_ms_median": fr["pose_ms"]["median_ms"],
        "glb_animations_unique": gu.get("animations"),
        "glb_animations_reuse": gr.get("animations"),
        "glb_geometry_dedupe_factor_unique": gu.get("geometry_dedupe_factor"),
        "glb_geometry_dedupe_factor_reuse": gr.get("geometry_dedupe_factor"),
    }
    return derived


def _fmt(x, nd=2) -> str:
    if x is None:
        return "n/a"
    if isinstance(x, (int, float)):
        return f"{x:,.{nd}f}"
    return str(x)


def markdown_summary(cases: dict) -> str:
    lines = []
    lines.append(
        "| 件数 N | 初次构建 ms | 峰值内存 MiB (tracemalloc) | 峰值 RSS MiB | "
        "姿态更新 ms (中位) | Compound 重建 ms (中位) | 单帧合计 ms (中位 / p95) | "
        "export_gltf 不复用 ms (中位) / MiB | export_gltf 复用 ms (中位) / MiB | "
        "离线每帧管线 FPS 上限 (中位) |"
    )
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for n in sorted(cases, key=int):
        c = cases[n]
        d = c["derived"]
        fu = c["frames_unique"]
        bu = c["build_unique"]
        eu = c["export_unique"]
        er = c["export_reuse"]
        lines.append(
            f"| {n} | {_fmt(bu['total_ms'], 1)} | {_fmt(bu['tracemalloc_peak_mib'], 2)} | "
            f"{_fmt(c['peak_rss_full_run_mib'], 1)} | {_fmt(fu['pose_ms']['median_ms'], 2)} | "
            f"{_fmt(fu['rebuild_ms']['median_ms'], 2)} | "
            f"{_fmt(fu['frame_ms']['median_ms'], 2)} / {_fmt(fu['frame_ms']['p95_ms'], 2)} | "
            f"{_fmt(eu['median_ms'], 1)} / {_fmt(d['glb_unique_mib'], 2)} | "
            f"{_fmt(er['median_ms'], 1)} / {_fmt(d['glb_reuse_mib'], 2)} | "
            f"{_fmt(d['offline_fps_ceiling_cpu_median'], 2)} |"
        )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Pivot-origin probe (evidence for the Three.js static-GLB driving recipe)
# ---------------------------------------------------------------------------
def pivot_origin_probe(workdir: Path) -> dict:
    """Compare GLB node transforms for a centred arm vs a pivot-reorigined arm.

    The default build123d part origin is the geometry centre, so the exported
    glTF node translation is the *part centre* and its rotation turns around
    the part centre.  If the part geometry is re-origined so the joint pivot
    sits at the local origin, the node translation equals the hinge point and
    the node rotation equals the joint angle — Three.js can then drive the
    node quaternion/position directly without pivot groups.
    """
    from build123d import (
        Axis, Box, Compound, Cylinder, Location, Pos,
        RevoluteJoint, RigidJoint, export_gltf,
    )

    workdir.mkdir(parents=True, exist_ok=True)
    hinge_xyz = (60.0, 20.0, 4.0)
    angle_deg = 30.0

    def _node_record(glb_path: Path, name: str) -> dict:
        from pygltflib import GLTF2

        g = GLTF2().load(str(glb_path))
        for n in g.nodes:
            if n.name == name:
                q = n.rotation or [0.0, 0.0, 0.0, 1.0]
                ang = 2.0 * math.degrees(math.acos(max(-1.0, min(1.0, q[3]))))
                t = n.translation or [0.0, 0.0, 0.0]
                return {
                    "node": name,
                    "translation_mm": [round(x * 1000.0, 3) for x in t],
                    "rotation_quat": [round(x, 6) for x in q],
                    "rotation_angle_deg": round(ang, 3),
                }
        return {"node": name, "missing": True}

    out: dict = {"hinge_world_mm": list(hinge_xyz), "joint_angle_deg": angle_deg}

    # --- A) default origin (part centroid at local origin) ---------------
    base = Box(200, 200, 8)
    base.label = "base_plate"
    arm = Box(12, 48, 5)
    arm = arm + Pos(0, -24, 0) * Cylinder(7, 8)
    arm = arm - Pos(0, -24, 0) * Cylinder(3, 15)
    arm.label = "arm_centered"
    RevoluteJoint("hinge_base", to_part=base, axis=Axis(hinge_xyz, (0, 0, 1)),
                  angular_range=(-180, 180))
    RigidJoint("pivot", to_part=arm, joint_location=Location((0, -24, 0)))
    base.joints["hinge_base"].attach(arm.joints["pivot"], angle=angle_deg)
    asm = Compound(label="assembly", children=[base, arm])
    path_a = workdir / "probe_pivot_centered.glb"
    export_gltf(asm, str(path_a), binary=True)
    out["centered"] = _node_record(path_a, "arm_centered")

    # --- B) pivot re-origined (hinge pivot at local origin) ---------------
    base2 = Box(200, 200, 8)
    base2.label = "base_plate"
    arm2 = Pos(0, 24, 0) * Box(12, 48, 5)
    arm2 = arm2 + Pos(0, 7, 0) * Cylinder(7, 8)
    arm2 = arm2 - Pos(0, 7, 0) * Cylinder(3, 15)
    arm2.label = "arm_pivoted"
    RevoluteJoint("hinge_base", to_part=base2, axis=Axis(hinge_xyz, (0, 0, 1)),
                  angular_range=(-180, 180))
    RigidJoint("pivot", to_part=arm2, joint_location=Location((0, 0, 0)))
    base2.joints["hinge_base"].attach(arm2.joints["pivot"], angle=angle_deg)
    asm2 = Compound(label="assembly", children=[base2, arm2])
    path_b = workdir / "probe_pivot_reorigined.glb"
    export_gltf(asm2, str(path_b), binary=True)
    out["reorigined"] = _node_record(path_b, "arm_pivoted")

    c_t = out["centered"].get("translation_mm", [0, 0, 0])
    r_t = out["reorigined"].get("translation_mm", [0, 0, 0])
    out["centered_translation_equals_hinge"] = all(
        abs(c_t[i] - hinge_xyz[i]) < 1e-2 for i in range(3)
    )
    out["reorigined_translation_equals_hinge"] = all(
        abs(r_t[i] - hinge_xyz[i]) < 1e-2 for i in range(3)
    )
    out["reorigined_node_rotation_equals_joint_angle"] = (
        abs(out["reorigined"].get("rotation_angle_deg", -1) - angle_deg) < 1e-2
    )
    return out


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _meta() -> dict:
    meta = {
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "command": " ".join([Path(sys.executable).name, *sys.argv]),
    }
    meta["cpu_model"] = None
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("model name"):
                    meta["cpu_model"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    memtotal = _proc_status_kb("MemTotal")
    if memtotal is not None:
        meta["mem_total_mib"] = round(memtotal / 1024.0, 1)
    try:
        import build123d as bd

        meta["build123d"] = getattr(bd, "__version__", "unknown")
    except Exception as exc:  # pragma: no cover
        meta["build123d"] = f"unavailable: {exc}"
    for mod in ("nanocct", "trimesh", "pygltflib", "numpy"):
        try:
            m = __import__(mod)
            meta[mod] = getattr(m, "__version__", "installed")
        except Exception:
            meta[mod] = None
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--parts", default="10,30,50", help="comma separated assembly sizes")
    parser.add_argument("--frames", type=int, default=12, help="frames per size (>=10)")
    parser.add_argument("--export-repeats", type=int, default=7, help="export_gltf timed repeats")
    parser.add_argument(
        "--workdir",
        default=os.path.join(tempfile.gettempdir(), "ais-phase2c-bench"),
        help="directory for temporary GLB/JSON artifacts",
    )
    parser.add_argument("--out", default=None, help="results JSON path (default <workdir>/results.json)")
    parser.add_argument("--single", type=int, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--single-out", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    workdir = Path(args.workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    if args.single is not None:
        if args.frames < 10:
            raise SystemExit("--frames must be >= 10")
        result = run_single(args.single, args.frames, args.export_repeats, workdir)
        out = Path(args.single_out) if args.single_out else workdir / f"single_{args.single}.json"
        out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        return 0

    if args.frames < 10:
        raise SystemExit("--frames must be >= 10 (at least 10 frames required)")
    if args.export_repeats < 1:
        raise SystemExit("--export-repeats must be >= 1")

    sizes = [int(x) for x in args.parts.split(",") if x.strip()]
    cases: dict[str, dict] = {}
    for n in sizes:
        sub_out = workdir / f"single_{n}.json"
        cmd = [
            sys.executable,
            os.path.abspath(__file__),
            "--single", str(n),
            "--frames", str(args.frames),
            "--export-repeats", str(args.export_repeats),
            "--workdir", str(workdir),
            "--single-out", str(sub_out),
        ]
        print(f"[bench] running N={n} ...", flush=True)
        proc = subprocess.run(cmd, check=False)
        if proc.returncode != 0:
            raise SystemExit(f"subprocess for N={n} failed with exit code {proc.returncode}")
        case = json.loads(sub_out.read_text(encoding="utf-8"))
        case["derived"] = derive(case)
        cases[str(n)] = case

    results = {
        "benchmark": "phase2c-assembly-rebuild",
        "meta": _meta(),
        "config": {
            "parts": sizes,
            "frames": args.frames,
            "export_repeats": args.export_repeats,
            "workdir": str(workdir),
        },
        "estimates_note": (
            "All CPU timings, sizes and memory numbers are measured on this host. "
            "The Three.js client-side per-frame cost is an ESTIMATE (no browser/GPU "
            "in this sandbox); see docs/PHASE2C_ASSEMBLY_BENCH.md."
        ),
        "pivot_origin_probe": pivot_origin_probe(workdir),
        "cases": cases,
    }
    out_path = Path(args.out) if args.out else workdir / "results.json"
    out_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print()
    print(markdown_summary(cases))
    print()
    print(f"results JSON: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
