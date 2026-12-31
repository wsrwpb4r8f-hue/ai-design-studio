#!/usr/bin/env python3
"""Phase 2c minimal demo generator: static GLB + Three.js pivot manifest.

Builds one small, real ``build123d 0.15.0`` assembly and exports it as a
*static* binary glTF (``demo.glb``) exactly once, together with
``assembly.json`` describing how the browser drives each node.

It implements the three design constraints fixed by review ``#134``
(backed by ``docs/PHASE2C_ASSEMBLY_BENCH.md``):

1. **Static GLB exported once** — the front end rotates/translates nodes in
   Three.js; there is no per-frame ``export_gltf`` round trip.
2. **Front-end binding is strictly by ``node.name``** — never by
   ``mesh.name``.  Reusing one arm geometry with ``copy.copy(template)``
   (shared ``TopoDS_TShape``) makes build123d's glTF exporter name *both*
   arm meshes after the last instance (``arm_b``); only ``node.name`` stays
   distinct (``arm_a`` / ``arm_b``).
3. **Every moving part's local origin sits exactly on its joint pivot** —
   so the node's ``translation`` is the pivot point and its ``rotation`` is
   the joint angle; the front end only has to set
   ``node.quaternion.setFromAxisAngle(axis, angleRad)`` and
   ``node.position`` for the explode/linear offsets — no extra pivot Group.

Assembly (millimetres, assembly Z-up, base plate centred on the origin):

* ``base``     — 200 x 140 x 8 mm plate with four Ø8 corner mounting holes.
* ``arm_a``    — revolute arm at hinge ``(-55, -35, 7)`` mm, axis +Z,
                  range -90..+90 deg.  Geometry: 70 mm blade + Ø18 boss +
                  Ø8 pivot bore + Ø5 tip bore; local origin = pivot.
* ``arm_b``    — second revolute arm at hinge ``(55, -35, 7)`` mm.  It is
                  ``copy.copy(arm_tpl)`` of the same template as ``arm_a``
                  (TShape dedupe, same buffer accessors in the GLB).
* ``slider_a`` — linear slider mounted at ``(0, -50, 4)`` mm, axis +Z,
                  range 0..60 mm.  Geometry: 24 x 24 x 10 mm body + Ø8
                  locating pin + Ø4 centre bore; local origin = bottom-face
                  centre (the mount point).

Outputs (written next to this script unless ``--out-dir`` is given):

* ``demo.glb``       — static binary glTF, ``animations == []``.
* ``assembly.json``  — manifest with ``bind_by: "node.name"``, ``units: "mm"``,
                       and one record per node.

Usage::

    .venv/bin/python demos/phase2c_assembly/generate_demo.py
    .venv/bin/python demos/phase2c_assembly/generate_demo.py --verify-only

Nothing in ``ais/`` is imported or modified; no third-party dependency beyond
the repository's existing ``build123d 0.15.0`` and ``pygltflib`` is used.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

SCHEMA_VERSION = "phase2c-demo/1.0"

# ---------------------------------------------------------------------------
# Assembly specification (millimetres / degrees, assembly Z-up)
# ---------------------------------------------------------------------------
BASE_MM = (200.0, 140.0, 8.0)
BASE_TOP_Z = BASE_MM[2] / 2.0                       # 4.0 mm
BASE_HOLE_D = 8.0
BASE_HOLE_INSET = 14.0                              # from each plate edge

ARM_LENGTH = 70.0
ARM_WIDTH = 14.0
ARM_THICK = 6.0
ARM_BOSS_D = 18.0
ARM_HOLE_D = 8.0
ARM_TIP_HOLE_D = 5.0
ARM_TIP_HOLE_Y = 60.0

SLIDER_W = 24.0
SLIDER_H = 10.0
SLIDER_PIN_D = 8.0
SLIDER_PIN_H = 6.0
SLIDER_BORE_D = 4.0

# Revolute hinges sit at the arm's mid-plane so the arm rotates flat above
# the plate (plate top 4 mm + half the 6 mm arm thickness = 7 mm).
ARM_HINGE_Z = BASE_TOP_Z + ARM_THICK / 2.0          # 7.0 mm
HINGE_A_MM = (-55.0, -35.0, ARM_HINGE_Z)
HINGE_B_MM = (55.0, -35.0, ARM_HINGE_Z)
REVOLUTE_RANGE_DEG = (-90.0, 90.0)

SLIDER_MOUNT_MM = (0.0, -50.0, BASE_TOP_Z)
LINEAR_RANGE_MM = (0.0, 60.0)

ARM_EXPLODE_MM = (0.0, 0.0, 25.0)
SLIDER_EXPLODE_MM = (0.0, 0.0, 25.0)

COORD_NOTE = (
    "assembly.json 的坐标/轴/范围均在装配坐标系中给出（Z-up，单位 mm）；"
    "demo.glb 的节点 translation 为 glTF 米制且仍处于父节点 assembly 的 "
    "Z-up 空间（根节点 assembly 带 [-0.7071068,0,0,0.7071068] 的 Z-up→Y-up "
    "四元数）。前端换算：node.position = rest_position / 1000，线性位移 "
    "= axis * value_mm / 1000，爆炸位移 = explode_vector * factor / 1000"
    "（explode_vector 为 factor=1 时的毫米位移）。旋转对子节点自身四元数施加："
    "node.quaternion.copy(restQuat).multiply(setFromAxisAngle(axis, angleRad))。"
)


def node_specs() -> list[dict]:
    """The single source of truth for both the manifest and the verifier."""
    return [
        {
            "name": "base",
            "kind": "base",
            "label": "带孔底板 200×140×8 mm（4×Ø8 角孔）",
            "pivot_local_origin": True,
            "joint_type": "fixed",
            "axis": None,
            "range": None,
            "unit": None,
            "rest_position": [0.0, 0.0, 0.0],
            "rest_value": 0.0,
            "explode_vector": [0.0, 0.0, 0.0],
            "pivot_world": [0.0, 0.0, 0.0],
        },
        {
            "name": "arm_a",
            "kind": "arm",
            "label": "摆臂 A（RevoluteJoint，绕 +Z 铰接）",
            "pivot_local_origin": True,
            "joint_type": "revolute",
            "axis": [0.0, 0.0, 1.0],
            "range": [REVOLUTE_RANGE_DEG[0], REVOLUTE_RANGE_DEG[1]],
            "unit": "deg",
            "rest_position": [round(v, 6) for v in HINGE_A_MM],
            "rest_value": 0.0,
            "explode_vector": [round(v, 6) for v in ARM_EXPLODE_MM],
            "pivot_world": [round(v, 6) for v in HINGE_A_MM],
        },
        {
            "name": "arm_b",
            "kind": "arm",
            "label": "摆臂 B（RevoluteJoint，与 arm_a 共用 TShape 几何模板）",
            "pivot_local_origin": True,
            "joint_type": "revolute",
            "axis": [0.0, 0.0, 1.0],
            "range": [REVOLUTE_RANGE_DEG[0], REVOLUTE_RANGE_DEG[1]],
            "unit": "deg",
            "rest_position": [round(v, 6) for v in HINGE_B_MM],
            "rest_value": 0.0,
            "explode_vector": [round(v, 6) for v in ARM_EXPLODE_MM],
            "pivot_world": [round(v, 6) for v in HINGE_B_MM],
        },
        {
            "name": "slider_a",
            "kind": "slider",
            "label": "滑块 A（LinearJoint，沿 +Z 平移 0..60 mm）",
            "pivot_local_origin": True,
            "joint_type": "linear",
            "axis": [0.0, 0.0, 1.0],
            "range": [LINEAR_RANGE_MM[0], LINEAR_RANGE_MM[1]],
            "unit": "mm",
            "rest_position": [round(v, 6) for v in SLIDER_MOUNT_MM],
            "rest_value": 0.0,
            "explode_vector": [round(v, 6) for v in SLIDER_EXPLODE_MM],
            "pivot_world": [round(v, 6) for v in SLIDER_MOUNT_MM],
        },
    ]


# ---------------------------------------------------------------------------
# Real build123d 0.15.0 geometry — local origin of movers == joint pivot
# ---------------------------------------------------------------------------
def make_base():
    """200 x 140 x 8 mm plate centred on the origin, four Ø8 corner bores."""
    from build123d import Box, Cylinder, Pos

    bx, by, bt = BASE_MM
    plate = Box(bx, by, bt)
    for sx in (-1.0, 1.0):
        for sy in (-1.0, 1.0):
            plate = plate - Pos(
                sx * (bx / 2.0 - BASE_HOLE_INSET),
                sy * (by / 2.0 - BASE_HOLE_INSET),
                0.0,
            ) * Cylinder(BASE_HOLE_D / 2.0, bt * 4.0)
    plate.label = "base"
    return plate


def make_arm_template():
    """Arm whose local origin (0,0,0) is the hinge pivot.

    Blade runs 0..+70 mm on +Y; Ø18 boss and Ø8 pivot bore are centred on
    the origin so the part-local origin is exactly the hinge axis point.
    """
    from build123d import Box, Cylinder, Pos

    arm = Pos(0.0, ARM_LENGTH / 2.0, 0.0) * Box(ARM_WIDTH, ARM_LENGTH, ARM_THICK)
    arm = arm + Cylinder(ARM_BOSS_D / 2.0, ARM_THICK)
    arm = arm - Cylinder(ARM_HOLE_D / 2.0, ARM_THICK * 3.0)
    arm = arm - Pos(0.0, ARM_TIP_HOLE_Y, 0.0) * Cylinder(
        ARM_TIP_HOLE_D / 2.0, ARM_THICK * 3.0
    )
    arm.label = "arm_template"
    return arm


def make_slider():
    """Slider whose local origin (0,0,0) is the bottom-face centre mount."""
    from build123d import Box, Cylinder, Pos

    body = Pos(0.0, 0.0, SLIDER_H / 2.0) * Box(SLIDER_W, SLIDER_W, SLIDER_H)
    pin = Pos(0.0, 0.0, SLIDER_H + SLIDER_PIN_H / 2.0) * Cylinder(
        SLIDER_PIN_D / 2.0, SLIDER_PIN_H
    )
    slider = body + pin
    slider = slider - Pos(0.0, 0.0, SLIDER_H / 2.0 + SLIDER_PIN_H / 2.0) * Cylinder(
        SLIDER_BORE_D / 2.0, SLIDER_H + SLIDER_PIN_H + 2.0
    )
    slider.label = "slider_a"
    return slider


def build_assembly():
    """Build base + two reused arms + slider with real build123d joints."""
    from build123d import (
        Axis,
        Compound,
        LinearJoint,
        Location,
        RevoluteJoint,
        RigidJoint,
    )

    base = make_base()

    # One arm template -> shared TopoDS_TShape; copy.copy keeps the local
    # origin (pivot) and gives each instance its own label / joints dict.
    arm_template = make_arm_template()
    arm_a = copy.copy(arm_template)
    arm_a.label = "arm_a"
    arm_b = copy.copy(arm_template)
    arm_b.label = "arm_b"

    slider = make_slider()

    # RigidJoint at the part-local origin == the pivot by construction.
    for arm, hinge in ((arm_a, HINGE_A_MM), (arm_b, HINGE_B_MM)):
        RigidJoint("pivot", to_part=arm, joint_location=Location((0.0, 0.0, 0.0)))
        RevoluteJoint(
            f"hinge_{arm.label}",
            to_part=base,
            axis=Axis(hinge, (0.0, 0.0, 1.0)),
            angular_range=REVOLUTE_RANGE_DEG,
        )

    RigidJoint("mount", to_part=slider, joint_location=Location((0.0, 0.0, 0.0)))
    LinearJoint(
        "slide_slider_a",
        to_part=base,
        axis=Axis(SLIDER_MOUNT_MM, (0.0, 0.0, 1.0)),
        linear_range=LINEAR_RANGE_MM,
    )

    # Rest pose: angle 0 deg on both hinges, position 0 mm on the slider.
    base.joints["hinge_arm_a"].attach(arm_a.joints["pivot"], angle=0.0)
    base.joints["hinge_arm_b"].attach(arm_b.joints["pivot"], angle=0.0)
    base.joints["slide_slider_a"].attach(slider.joints["mount"], position=0.0)

    # Only this single current Compound is created (a new one would steal the
    # children from the old one — see docs/PHASE2C_ASSEMBLY_BENCH.md).
    return Compound(label="assembly", children=[base, arm_a, arm_b, slider])


# ---------------------------------------------------------------------------
# Export + manifest
# ---------------------------------------------------------------------------
def build_manifest() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "glb_file": "demo.glb",
        "bind_by": "node.name",
        "units": "mm",
        "glb_units": "m",
        "root_node": "assembly",
        "coord_note": COORD_NOTE,
        "generator": "demos/phase2c_assembly/generate_demo.py",
        "geometry_template": {
            "template_part": "arm_template",
            "reused_by": ["arm_a", "arm_b"],
            "dedupe": "copy.copy(template) shares TopoDS_TShape; GLB meshes share buffer accessors",
            "bind_warning": (
                "build123d 0.15.0 names every mesh of the shared template after the "
                "last instance (both arm meshes are named 'arm_b'); node.name remains "
                "unique, so front-end lookup MUST use node.name via getObjectByName."
            ),
        },
        "nodes": node_specs(),
    }


def write_outputs(out_dir: Path) -> dict:
    from build123d import export_gltf

    out_dir.mkdir(parents=True, exist_ok=True)
    glb_path = out_dir / "demo.glb"
    manifest_path = out_dir / "assembly.json"

    asm = build_assembly()
    ok = export_gltf(asm, str(glb_path), binary=True)
    if not ok:
        raise RuntimeError("export_gltf returned False")

    manifest = build_manifest()
    manifest["glb_bytes"] = glb_path.stat().st_size
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return manifest


# ---------------------------------------------------------------------------
# Read-back verification with pygltflib
# ---------------------------------------------------------------------------
def _mm(v_m: list[float] | None) -> list[float]:
    return [round(float(x) * 1000.0, 6) for x in (v_m or [0.0, 0.0, 0.0])]


def verify_outputs(out_dir: Path) -> dict:
    """Read demo.glb back with pygltflib and check the manifest contract."""
    from pygltflib import GLTF2

    glb_path = out_dir / "demo.glb"
    manifest_path = out_dir / "assembly.json"
    g = GLTF2().load(str(glb_path))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    errors: list[str] = []
    by_name: dict[str, list] = {}
    for idx, n in enumerate(g.nodes):
        by_name.setdefault(n.name, []).append((idx, n))

    node_report: list[dict] = []
    for spec in manifest["nodes"]:
        name = spec["name"]
        matches = by_name.get(name, [])
        if len(matches) != 1:
            errors.append(f"node {name!r}: expected exactly 1 GLB node, got {len(matches)}")
            node_report.append({"name": name, "missing_or_duplicate": len(matches)})
            continue
        node_index, n = matches[0]
        t_mm = _mm(n.translation)
        rest = spec["rest_position"]
        delta = [round(t_mm[i] - rest[i], 6) for i in range(3)]
        if max(abs(d) for d in delta) > 1e-3:
            errors.append(f"node {name!r}: translation {t_mm} mm != rest_position {rest} mm")
        q = n.rotation or [0.0, 0.0, 0.0, 1.0]
        if abs(abs(q[3]) - 1.0) > 1e-6:
            errors.append(f"node {name!r}: rest rotation is not identity: {q}")
        mesh = g.meshes[n.mesh] if n.mesh is not None else None
        accessors = None
        if mesh is not None:
            accessors = sorted(
                {p.attributes.POSITION for p in mesh.primitives}
                | {p.indices for p in mesh.primitives if p.indices is not None}
            )
        node_report.append(
            {
                "name": name,
                "node_index": node_index,
                "translation_mm": t_mm,
                "translation_glb_m": [round(x, 6) for x in (n.translation or [0, 0, 0])],
                "manifest_rest_mm": rest,
                "pivot_delta_mm": delta,
                "rotation_quat": [round(x, 8) for x in q],
                "mesh_index": n.mesh,
                "mesh_name": mesh.name if mesh is not None else None,
                "accessor_signature": accessors,
            }
        )

    if manifest.get("bind_by") != "node.name":
        errors.append("manifest bind_by != 'node.name'")
    if not all(spec.get("pivot_local_origin") is True for spec in manifest["nodes"]):
        errors.append("not every manifest node has pivot_local_origin=True")
    if len(g.animations) != 0:
        errors.append(f"expected animations == [], got {len(g.animations)}")

    # Reuse evidence: arm_a and arm_b reference meshes with identical accessors,
    # while their mesh names are both overwritten to the last instance's name.
    rep = {r["name"]: r for r in node_report if "accessor_signature" in r}
    reuse: dict = {}
    if "arm_a" in rep and "arm_b" in rep:
        a, b = rep["arm_a"], rep["arm_b"]
        reuse = {
            "arm_a_mesh_name": a["mesh_name"],
            "arm_b_mesh_name": b["mesh_name"],
            "mesh_name_overwritten": a["mesh_name"] == b["mesh_name"] == "arm_b",
            "same_accessors": a["accessor_signature"] == b["accessor_signature"],
            "shared_accessor_count": len(a["accessor_signature"] or []),
        }
        if not reuse["same_accessors"]:
            errors.append("arm_a / arm_b meshes do not share accessors (TShape dedupe missing)")
        if not reuse["mesh_name_overwritten"]:
            errors.append(
                "expected both shared arm meshes to be named 'arm_b' (mesh.name overwrite quirk)"
            )

    root = next((n for n in g.nodes if n.name == "assembly"), None)
    root_rotation = [round(x, 6) for x in root.rotation] if root is not None and root.rotation else None
    if root is None or root_rotation is None:
        errors.append("root node 'assembly' with Z-up->Y-up rotation missing")

    report = {
        "ok": not errors,
        "glb_file": glb_path.name,
        "glb_bytes": glb_path.stat().st_size,
        "glb_nodes": [n.name for n in g.nodes],
        "glb_node_count": len(g.nodes),
        "glb_mesh_count": len(g.meshes),
        "glb_mesh_names": [m.name for m in g.meshes],
        "glb_animations": len(g.animations),
        "root_node_rotation": root_rotation,
        "bind_by": manifest.get("bind_by"),
        "nodes": node_report,
        "reuse_evidence": reuse,
        "errors": errors,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out-dir",
        default=str(HERE),
        help="output directory for demo.glb and assembly.json (default: this folder)",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="only read back the existing demo.glb + assembly.json and verify",
    )
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir)

    if not args.verify_only:
        manifest = write_outputs(out_dir)
        print(
            f"[generate_demo] wrote {out_dir / 'demo.glb'} "
            f"({manifest['glb_bytes']} bytes) and {out_dir / 'assembly.json'}"
        )

    report = verify_outputs(out_dir)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report["ok"]:
        print("[generate_demo] VERIFICATION FAILED", file=sys.stderr)
        return 1
    print("[generate_demo] VERIFICATION OK (static GLB, node.name binding, pivot origins)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
