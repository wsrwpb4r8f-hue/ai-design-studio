"""Build123dAdapter — Phase 1 CAD engine adapter (build123d 0.15.0 + nanocct 8.0.2.2).

Design rules (brief + docs/ARCHITECTURE.md §4, §6.2):
  * Validity / watertightness of a solid is checked with
    ``solid.is_valid`` + ``shell.is_manifold`` + ``solid.volume > 0``.
    **NEVER** use ``is_closed`` for solids — it is a 1D (wire/edge) property.
  * Measurement is done by RE-READING the exported STEP (B-rep), not from the
    in-memory modelling object.
  * Cylindrical faces are canonicalised and merged (OCCT may split one logical
    hole into two half-cylinder faces) — see ais/engines/cylinders.py.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Literal

from ais.engines import cylinders as cyl
from ais.engines.base import (
    ENGINE_UNAVAILABLE,
    BuildResult,
    MeasurementReport,
    ParamSpec,
    ValidationReport,
)
from ais.sandbox.static_check import static_check_params

try:  # pragma: no cover - engine availability depends on environment
    import build123d as _b3d  # type: ignore

    ENGINE_AVAILABLE = True
    ENGINE_VERSION = getattr(_b3d, "__version__", "unknown")
except Exception:  # pragma: no cover
    _b3d = None
    ENGINE_AVAILABLE = False
    ENGINE_VERSION = "unavailable"


def _val(x: Any) -> bool:
    """Read a build123d bool property that might be exposed as callable in some versions."""
    return bool(x() if callable(x) else x)


def _vec(v: Any) -> tuple[float, float, float]:
    return (float(v.X), float(v.Y), float(v.Z))


def _cyl_face_descriptors(shape) -> list[cyl.CylinderFace]:
    from build123d import GeomType

    faces = shape.faces().filter_by(GeomType.CYLINDER)
    out: list[cyl.CylinderFace] = []
    for f in faces:
        axis = f.axis_of_rotation
        p = np_tuple(axis.position)
        d = np_tuple(axis.direction)
        d_canon, _center = cyl.canonical_axis(d, p)
        n = f.normal_at()
        c = f.center()
        cv = (float(c.X), float(c.Y), float(c.Z))
        # radial vector from axis (through p) to face centre, perpendicular to d
        t = (cv[0] - p[0]) * d_canon[0] + (cv[1] - p[1]) * d_canon[1] + (cv[2] - p[2]) * d_canon[2]
        radial = (
            cv[0] - p[0] - t * d_canon[0],
            cv[1] - p[1] - t * d_canon[1],
            cv[2] - p[2] - t * d_canon[2],
        )
        dot = float(n.X) * radial[0] + float(n.Y) * radial[1] + float(n.Z) * radial[2]
        kind = "hole" if dot < 0 else "boss"
        # Axial extent: project the face bounding box corners onto the canonical axis.
        bb = f.bounding_box()
        xs = (float(bb.min.X), float(bb.max.X))
        ys = (float(bb.min.Y), float(bb.max.Y))
        zs = (float(bb.min.Z), float(bb.max.Z))
        projs = [x * d_canon[0] + y * d_canon[1] + z * d_canon[2] for x in xs for y in ys for z in zs]
        out.append(
            cyl.CylinderFace(
                kind=kind,
                diameter=2.0 * float(f.radius),
                axis_dir=d_canon,
                axis_point=p,
                span_start=min(projs),
                span_end=max(projs),
                area=float(f.area),
            )
        )
    return out


def np_tuple(v: Any) -> tuple[float, float, float]:
    return (float(v.X), float(v.Y), float(v.Z))


def _planar_wall_measurements(shape, bbox_min, bbox_max) -> list[dict[str, Any]]:
    """Exact B-rep planar wall thickness candidates (axis-aligned faces)."""
    from build123d import GeomType

    # Collect axis-aligned planar faces: normal direction -> list of plane coordinates
    faces_by_dir: dict[tuple[int, int, int], list[float]] = {}
    for f in shape.faces().filter_by(GeomType.PLANE):
        try:
            n = f.normal_at()
        except Exception:
            continue
        nv = (float(n.X), float(n.Y), float(n.Z))
        # snap to an axis
        for i in range(3):
            if abs(abs(nv[i]) - 1.0) < 1e-6 and all(abs(nv[j]) < 1e-6 for j in range(3) if j != i):
                key = [0, 0, 0]
                key[i] = 1 if nv[i] > 0 else -1
                c = f.center()
                coord = float((c.X, c.Y, c.Z)[i])
                faces_by_dir.setdefault(tuple(key), []).append(coord)
                break

    dirs = {"+X": (1, 0, 0), "-X": (-1, 0, 0), "+Y": (0, 1, 0), "-Y": (0, -1, 0), "+Z": (0, 0, 1), "-Z": (0, 0, -1)}
    out: list[dict[str, Any]] = []
    for name, d in dirs.items():
        ax = next(i for i in range(3) if d[i] != 0)
        lo, hi = float(bbox_min[ax]), float(bbox_max[ax])
        extent = hi - lo
        if extent <= 1e-9:
            continue
        # faces whose outward normal is the opposite direction (inner face of this side)
        coords = faces_by_dir.get((-d[0], -d[1], -d[2]))
        if not coords:
            continue
        if d[ax] > 0:
            # outer face at hi with normal +axis; inner face is normal -axis at highest coord < hi
            inner = [c for c in coords if c < hi - 1e-6]
            if not inner:
                continue
            t = hi - max(inner)
        else:
            # outer face at lo with normal -axis; inner face is normal +axis at lowest coord > lo
            inner = [c for c in coords if c > lo + 1e-6]
            if not inner:
                continue
            t = min(inner) - lo
        if 1e-4 < t < 0.5 * extent - 1e-9:
            out.append({"axis": "xyz"[ax], "direction": name, "thickness": round(t, 6)})
    return out


class Build123dAdapter:
    name = "build123d"
    version = ENGINE_VERSION
    capabilities = {
        "step": True,
        "stl": True,
        "dxf": True,
        "3mf": False,
        "render_png": False,
    }

    def __init__(self, sandbox_config: Any | None = None):
        if sandbox_config is None:
            from ais.sandbox.base import SandboxConfig

            sandbox_config = SandboxConfig.from_env()
        self.sandbox_config = sandbox_config

    # -- build -------------------------------------------------------------
    def build(self, script: str, params: dict[str, Any], workdir: str) -> BuildResult:
        """Execute the script in the sandbox and export STEP + STL into ``workdir``."""
        if not ENGINE_AVAILABLE:
            return BuildResult(ok=False, error_code=ENGINE_UNAVAILABLE, message="build123d is not installed")
        from ais.sandbox.linux import LinuxSandboxBackend

        backend = LinuxSandboxBackend(self.sandbox_config)
        sres = backend.run(script, params, artifact_dir=workdir)
        return BuildResult(
            ok=sres.ok,
            error_code=sres.error_code,
            message=sres.message,
            traceback_excerpt=sres.traceback_excerpt,
            step_path=sres.step_path,
            stl_path=sres.stl_path,
            model_volume=sres.model_volume,
            model_area=sres.model_area,
            model_bbox_size=sres.model_bbox_size,
            duration_s=sres.duration_s,
            raw_result=sres.result,
        )

    # -- measure -----------------------------------------------------------
    def measure(self, step_path: str) -> MeasurementReport:
        """Re-read the exported STEP and measure exact B-rep properties."""
        from build123d import import_step

        shape = import_step(step_path)
        solids = list(shape.solids())
        solid_count = len(solids)
        shape_valid = bool(solids) and all(_val(s.is_valid) for s in solids)
        shells = [sh for s in solids for sh in s.shells()]
        shell_count = len(shells)
        shells_manifold = bool(shells) and all(_val(sh.is_manifold) for sh in shells)
        volume = float(sum(float(s.volume) for s in solids))
        area = float(sum(float(s.area) for s in solids))
        bb = shape.bounding_box()
        bmin = [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)]
        bmax = [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)]
        bsize = [bmax[i] - bmin[i] for i in range(3)]

        descriptors = _cyl_face_descriptors(shape)
        merged = cyl.merge_cylinder_faces(descriptors)
        holes, bosses, fillets = cyl.assemble_holes(merged)
        for h in holes:
            h["axis_name"] = cyl.axis_name(h["axis_dir"])
        for b in bosses:
            b["axis_name"] = cyl.axis_name(b["axis_dir"])

        fillet_radii: list[float] = []
        fillet_face_count = 0
        for f in fillets:
            if not f.get("concave", False):
                fillet_radii.append(float(f["radius"]))
                fillet_face_count += int(f.get("face_count", 1))

        # Exact wall-thickness candidates from B-rep (used only for DECLARED wall thickness C5 gate)
        radial_walls: list[dict[str, Any]] = []
        for boss in bosses:
            for hole in holes:
                if cyl.axis_name(boss["axis_dir"]) != cyl.axis_name(hole["axis_dir"]):
                    continue
                same_axis = (
                    max(abs(boss["center"][i] - hole["center"][i]) for i in range(3)) < 1e-3
                    and abs(abs(sum(boss["axis_dir"][i] * hole["axis_dir"][i] for i in range(3))) - 1.0) < 1e-6
                )
                if same_axis and boss["diameter"] > hole["diameter"]:
                    radial_walls.append(
                        {
                            "outer_diameter": boss["diameter"],
                            "inner_diameter": hole["diameter"],
                            "thickness": round((boss["diameter"] - hole["diameter"]) / 2.0, 6),
                            "axis": boss["axis_dir"],
                        }
                    )
        planar_walls = _planar_wall_measurements(shape, bmin, bmax)
        wall = {
            "radial_walls": radial_walls,
            "planar_walls": planar_walls,
            "min_radial_wall": min((w["thickness"] for w in radial_walls), default=None),
            "min_planar_wall": min((w["thickness"] for w in planar_walls), default=None),
        }

        notes: list[str] = []
        for m in merged:
            if m.merged_faces:
                notes.append(
                    f"merged {m.face_count} OCCT cylinder faces into one {m.kind} d={m.diameter:.3f} (coverage={m.angular_coverage:.3f})"
                )

        return MeasurementReport(
            step_path=step_path,
            solid_count=solid_count,
            shape_valid=shape_valid,
            shell_count=shell_count,
            shells_manifold=shells_manifold,
            volume=volume,
            area=area,
            bbox_min=bmin,
            bbox_max=bmax,
            bbox_size=bsize,
            cylinders=[m.to_dict() for m in merged],
            holes=holes,
            bosses=bosses,
            fillet_radii=fillet_radii,
            fillet_face_count=fillet_face_count,
            wall=wall,
            notes=notes,
        )

    # -- export ------------------------------------------------------------
    def export(self, step_path: str, formats: list[str], workdir: str) -> dict[str, str]:
        from build123d import export_stl, import_step

        os.makedirs(workdir, exist_ok=True)
        out: dict[str, str] = {}
        shape = None
        if "step" in formats:
            dst = os.path.join(workdir, "part.step")
            if os.path.abspath(dst) != os.path.abspath(step_path):
                shutil.copy2(step_path, dst)
            out["step"] = dst
        if "stl" in formats:
            shape = import_step(step_path)
            dst = os.path.join(workdir, "part.stl")
            export_stl(shape, dst, tolerance=0.05, angular_tolerance=0.2)
            out["stl"] = dst
        if "dxf" in formats:  # pragma: no cover - optional, not part of M1 tests
            try:
                import ezdxf  # type: ignore

                dst = os.path.join(workdir, "part.dxf")
                doc = ezdxf.new("R2010")
                doc.saveas(dst)
                out["dxf"] = dst
            except Exception as exc:
                raise RuntimeError(f"DXF export requires projection logic in M4: {exc}")
        return out

    # -- validate ----------------------------------------------------------
    def validate(self, artifact_path: str, kind: Literal["step", "stl", "dxf"]) -> ValidationReport:
        errors: list[str] = []
        details: dict[str, Any] = {}
        if not os.path.exists(artifact_path):
            return ValidationReport(kind=kind, path=artifact_path, ok=False, errors=["file does not exist"])
        size = os.path.getsize(artifact_path)
        details["size_bytes"] = size
        if size <= 0:
            return ValidationReport(kind=kind, path=artifact_path, ok=False, errors=["file is empty"])

        if kind == "step":
            with open(artifact_path, "rb") as fh:
                head = fh.read(64).lstrip(b"\xef\xbb\xbf \t\r\n")
            if not head.startswith(b"ISO-10303-21;"):
                errors.append("STEP header does not start with ISO-10303-21;")
            details["header_ok"] = head.startswith(b"ISO-10303-21;")
            details["max_size_ok"] = size <= 64 * 1024 * 1024
            if size > 64 * 1024 * 1024:
                errors.append("STEP file exceeds 64 MiB size limit")
            if not errors:
                try:
                    from build123d import import_step

                    shape = import_step(artifact_path)
                    solids = list(shape.solids())
                    details["solids"] = len(solids)
                    details["valid"] = bool(solids) and all(_val(s.is_valid) for s in solids)
                    details["volume"] = float(sum(float(s.volume) for s in solids))
                    if len(solids) == 0:
                        errors.append("STEP re-read produced 0 solids")
                    if not details["valid"]:
                        errors.append("STEP re-read solid is not valid")
                    if details["volume"] <= 0:
                        errors.append("STEP re-read volume <= 0")
                except Exception as exc:  # pragma: no cover
                    errors.append(f"STEP re-read failed: {type(exc).__name__}: {exc}")
        elif kind == "stl":
            try:
                import trimesh  # type: ignore

                mesh = trimesh.load(artifact_path, force="mesh")
                details["faces"] = int(len(mesh.faces))
                details["vertices"] = int(len(mesh.vertices))
                details["watertight"] = bool(mesh.is_watertight)
                details["winding_consistent"] = bool(mesh.is_winding_consistent)
                details["volume"] = float(mesh.volume)
                if len(mesh.faces) == 0:
                    errors.append("STL has 0 faces")
                if not mesh.is_watertight:
                    errors.append("STL is not watertight")
                if not mesh.is_winding_consistent:
                    errors.append("STL winding is not consistent")
                if mesh.volume <= 0:
                    errors.append("STL volume <= 0")
            except Exception as exc:
                errors.append(f"STL load failed: {type(exc).__name__}: {exc}")
        elif kind == "dxf":
            try:
                import ezdxf  # type: ignore

                doc = ezdxf.readfile(artifact_path)
                n = len(list(doc.modelspace()))
                details["entities"] = n
                if n == 0:
                    errors.append("DXF has 0 entities")
            except Exception as exc:
                errors.append(f"DXF read failed: {type(exc).__name__}: {exc}")
        else:
            errors.append(f"unknown artifact kind {kind!r}")

        return ValidationReport(kind=kind, path=artifact_path, ok=not errors, errors=errors, details=details)

    # -- param schema ------------------------------------------------------
    def param_schema(self, script: str) -> list[ParamSpec]:
        defaults = static_check_params(script) or {}
        out = []
        for k, v in defaults.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out.append(ParamSpec(name=str(k), default=float(v)))
        return out

    # -- preview -----------------------------------------------------------
    def render_preview(self, stl_path: str, out_png: str) -> bool:
        """Headless PNG rendering is not implemented in Phase 1 (browser three.js preview)."""
        return False
