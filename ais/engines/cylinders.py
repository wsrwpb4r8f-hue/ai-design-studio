"""Cylindrical-face analysis: hole / boss classification and half-face merging.

OCCT often splits a single logical cylinder (a hole, boss or counterbore) into
several cylindrical faces — for example two half-cylinder faces joined along
two seams, or the upper/lower halves of a hole intersected by a mid-plane.
Each OCCT face is first classified by the sign of ``normal · radial``:

    hole (concave): normal · radial < 0   (surface normal points toward axis)
    boss (convex):  normal · radial > 0   (surface normal points away from axis)

Faces are then grouped by the *canonical* cylinder identity
``(kind, diameter, axis_direction, axis_point_perp)`` and consecutive axial
spans are merged. The merged angular coverage is
``sum(area) / (π * diameter * span_length)``; a full cylinder has coverage
≈ 1.0 even when it was assembled from two half faces (0.5 + 0.5).

This module is pure Python (no OCCT dependency) so the merge logic is unit
testable with synthetic descriptors.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Iterable

TOL = 1e-3


@dataclass
class CylinderFace:
    kind: str  # "hole" | "boss"
    diameter: float
    axis_dir: tuple[float, float, float]
    axis_point: tuple[float, float, float]
    span_start: float
    span_end: float
    area: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MergedCylinder:
    kind: str
    diameter: float
    axis_dir: tuple[float, float, float]
    center: tuple[float, float, float]
    span_start: float
    span_end: float
    length: float
    area: float
    face_count: int
    angular_coverage: float
    merged_faces: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["axis_dir"] = list(self.axis_dir)
        d["center"] = list(self.center)
        d["span"] = [self.span_start, self.span_end]
        return d


def _norm(v: Iterable[float]) -> tuple[float, float, float]:
    x, y, z = (float(c) for c in v)
    n = math.sqrt(x * x + y * y + z * z)
    if n < 1e-12:
        return (0.0, 0.0, 1.0)
    return (x / n, y / n, z / n)


def canonical_axis(direction: Iterable[float], point: Iterable[float]) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """Canonicalize axis direction sign and project point to the plane ⊥ axis through origin.

    The same physical axis line always maps to the same (dir, center):
    direction sign is fixed so its first non-zero component is positive, and
    the point is projected perpendicular to the direction (the axial
    coordinate is dropped).
    """
    d = _norm(direction)
    for c in d:
        if abs(c) > 1e-9:
            if c < 0:
                d = (-d[0], -d[1], -d[2])
            break
    p = [float(c) for c in point]
    t = p[0] * d[0] + p[1] * d[1] + p[2] * d[2]
    center = (p[0] - t * d[0], p[1] - t * d[1], p[2] - t * d[2])
    return d, center


def axis_name(direction: Iterable[float], tol: float = 1e-6) -> str:
    """Return 'x' | 'y' | 'z' when the axis is aligned with a coordinate axis, else 'other'."""
    d = _norm(direction)
    for i, name in enumerate("xyz"):
        if abs(abs(d[i]) - 1.0) <= tol:
            return name
    return "other"


def _face_key(f: CylinderFace) -> tuple:
    d, center = canonical_axis(f.axis_dir, f.axis_point)
    return (
        f.kind,
        round(f.diameter, 4),
        tuple(round(c, 4) for c in d),
        tuple(round(c, 3) for c in center),
    )


def merge_cylinder_faces(faces: Iterable[CylinderFace], tol: float = TOL) -> list[MergedCylinder]:
    """Group OCCT cylinder faces by canonical identity and merge adjacent spans."""
    groups: dict[tuple, list[CylinderFace]] = {}
    for f in faces:
        groups.setdefault(_face_key(f), []).append(f)

    merged: list[MergedCylinder] = []
    for key, group in groups.items():
        d, center = canonical_axis(group[0].axis_dir, group[0].axis_point)
        # Merge axial intervals that overlap or touch within tol.
        ordered = sorted(group, key=lambda f: (f.span_start, f.span_end))
        clusters: list[list[CylinderFace]] = []
        for f in ordered:
            if clusters and f.span_start <= max(c.span_end for c in clusters[-1]) + tol:
                clusters[-1].append(f)
            else:
                clusters.append([f])
        for cluster in clusters:
            s0 = min(c.span_start for c in cluster)
            s1 = max(c.span_end for c in cluster)
            length = max(s1 - s0, 0.0)
            area = sum(c.area for c in cluster)
            diameter = cluster[0].diameter
            coverage = 0.0
            if length > 1e-9 and diameter > 1e-9:
                coverage = area / (math.pi * diameter * length)
            merged.append(
                MergedCylinder(
                    kind=cluster[0].kind,
                    diameter=round(diameter, 6),
                    axis_dir=d,
                    center=center,
                    span_start=s0,
                    span_end=s1,
                    length=length,
                    area=area,
                    face_count=len(cluster),
                    angular_coverage=min(1.0, coverage),
                    merged_faces=len(cluster) > 1,
                )
            )
    # Deterministic ordering
    merged.sort(key=lambda m: (m.kind, m.diameter, tuple(round(c, 4) for c in m.center), m.span_start))
    return merged


def assemble_holes(merged: Iterable[MergedCylinder], coverage_min: float = 0.98) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Split merged cylinders into full holes (with counterbore assembly), bosses and fillets.

    Returns ``(holes, bosses, fillets)`` where fillets are partial convex
    cylindrical faces (e.g. R5 corner fillets with angular coverage ~0.25).
    """
    holes_raw: list[MergedCylinder] = []
    bosses: list[dict[str, Any]] = []
    fillets: list[dict[str, Any]] = []

    for m in merged:
        full = m.angular_coverage >= coverage_min
        if m.kind == "hole" and full:
            holes_raw.append(m)
        elif m.kind == "boss" and full:
            bosses.append(
                {
                    "diameter": m.diameter,
                    "center": list(m.center),
                    "axis_dir": list(m.axis_dir),
                    "span": [m.span_start, m.span_end],
                    "length": m.length,
                    "face_count": m.face_count,
                    "angular_coverage": m.angular_coverage,
                    "merged_faces": m.merged_faces,
                }
            )
        elif m.kind == "boss":
            fillets.append(
                {
                    "radius": round(m.diameter / 2.0, 6),
                    "axis_dir": list(m.axis_dir),
                    "center": list(m.center),
                    "angular_coverage": m.angular_coverage,
                    "face_count": m.face_count,
                }
            )
    # Concave partial faces (slot ends, fillets on holes) are reported as fillets too,
    # but kept out of the hole list because they are not full cylinders.
    for m in merged:
        if m.kind == "hole" and m.angular_coverage < coverage_min:
            fillets.append(
                {
                    "radius": round(m.diameter / 2.0, 6),
                    "axis_dir": list(m.axis_dir),
                    "center": list(m.center),
                    "angular_coverage": m.angular_coverage,
                    "face_count": m.face_count,
                    "concave": True,
                }
            )

    # Group coaxial full holes; combine coaxial tiers into a counterbored hole.
    coaxial: dict[tuple, list[MergedCylinder]] = {}
    for m in holes_raw:
        key = (tuple(round(c, 4) for c in m.axis_dir), tuple(round(c, 3) for c in m.center))
        coaxial.setdefault(key, []).append(m)

    holes: list[dict[str, Any]] = []
    for key, group in coaxial.items():
        if len(group) == 1:
            m = group[0]
            holes.append(
                {
                    "diameter": m.diameter,
                    "center": list(m.center),
                    "axis_dir": list(m.axis_dir),
                    "span": [m.span_start, m.span_end],
                    "length": m.length,
                    "face_count": m.face_count,
                    "angular_coverage": m.angular_coverage,
                    "merged_faces": m.merged_faces,
                    "counterbore": None,
                }
            )
            continue
        tiers = sorted(group, key=lambda m: -m.diameter)
        # Adjacent tiers: largest diameter is the counterbore sitting at one end.
        adjacent = all(
            tiers[i + 1].span_start <= tiers[i].span_end + TOL and tiers[i].span_end <= tiers[i + 1].span_end + TOL
            for i in range(len(tiers) - 1)
        ) or all(
            tiers[i].span_start >= tiers[i + 1].span_start - TOL and tiers[i].span_start <= tiers[i + 1].span_end + TOL
            for i in range(len(tiers) - 1)
        )
        if adjacent and tiers[0].diameter > tiers[-1].diameter:
            small = tiers[-1]
            big = tiers[0]
            holes.append(
                {
                    "diameter": small.diameter,
                    "center": list(small.center),
                    "axis_dir": list(small.axis_dir),
                    "span": [min(m.span_start for m in group), max(m.span_end for m in group)],
                    "length": max(m.span_end for m in group) - min(m.span_start for m in group),
                    "face_count": sum(m.face_count for m in group),
                    "angular_coverage": min(m.angular_coverage for m in group),
                    "merged_faces": any(m.merged_faces for m in group),
                    "counterbore": {
                        "diameter": big.diameter,
                        "depth": big.length,
                        "span": [big.span_start, big.span_end],
                    },
                }
            )
        else:
            for m in group:
                holes.append(
                    {
                        "diameter": m.diameter,
                        "center": list(m.center),
                        "axis_dir": list(m.axis_dir),
                        "span": [m.span_start, m.span_end],
                        "length": m.length,
                        "face_count": m.face_count,
                        "angular_coverage": m.angular_coverage,
                        "merged_faces": m.merged_faces,
                        "counterbore": None,
                    }
                )

    holes.sort(key=lambda h: (axis_name(h["axis_dir"]), round(h["diameter"], 4), tuple(round(c, 3) for c in h["center"])))
    bosses.sort(key=lambda b: (round(b["diameter"], 4), tuple(round(c, 3) for c in b["center"])))
    return holes, bosses, fillets
