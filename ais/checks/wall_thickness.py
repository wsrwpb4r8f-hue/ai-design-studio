"""C5 approximate minimum wall thickness — WARNING ONLY, NOT a gate.

Samples points on the STL surface and casts a ray inward (along the inverted
face normal); the nearest hit distance is the local thickness. This is a
heuristic estimate:

  * ``approximate: true`` is always set;
  * ``status: warning`` / ``severity: warning`` — it never fails a part,
    never triggers repair and never counts towards pass rates;
  * may miss local thin walls smaller than the sampling spacing and is NOT an
    analytical lower bound (exact rolling-ball / medial-axis thickness is a
    Phase 3+ engineering check).

The ray/triangle intersection (Möller–Trumbore) is implemented in pure NumPy
because ``rtree`` is not installed in this sandbox (trimesh's own ray module
requires it); trimesh is only used to load the mesh and sample its surface.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

METHOD_NAME = "raycast-sampling@0.5mm"


def _min_hit_distance(origin: np.ndarray, direction: np.ndarray, tris: np.ndarray) -> float | None:
    v0 = tris[:, 0, :]
    e1 = tris[:, 1, :] - v0
    e2 = tris[:, 2, :] - v0
    pvec = np.cross(direction, e2)
    det = np.einsum("ij,ij->i", e1, pvec)
    mask = np.abs(det) > 1e-12
    if not np.any(mask):
        return None
    inv = np.zeros_like(det)
    inv[mask] = 1.0 / det[mask]
    tvec = origin - v0
    u = np.einsum("ij,ij->i", tvec, pvec) * inv
    qvec = np.cross(tvec, e1)
    v = np.einsum("j,ij->i", direction, qvec) * inv
    t = np.einsum("ij,ij->i", e2, qvec) * inv
    valid = mask & (u >= -1e-9) & (u <= 1 + 1e-9) & (v >= -1e-9) & (u + v <= 1 + 1e-9) & (t > 1e-6)
    if not np.any(valid):
        return None
    return float(np.min(t[valid]))


def approximate_min_wall(
    stl_path: str,
    *,
    max_samples: int = 320,
    seed: int = 0,
    target_spacing: float = 0.5,
) -> dict[str, Any]:
    """Estimate minimum wall thickness from an STL mesh (APPROXIMATE, warning only)."""
    import trimesh  # type: ignore

    mesh = trimesh.load(stl_path, force="mesh")
    if not isinstance(mesh, trimesh.Trimesh) or len(mesh.faces) == 0:
        return {
            "value": None,
            "method": METHOD_NAME,
            "approximate": True,
            "samples": 0,
            "note": "mesh has no faces",
        }
    tris = np.asarray(mesh.triangles, dtype=float)
    area = float(mesh.area)
    nominal_by_spacing = int(math.ceil(area / (target_spacing * target_spacing))) if area > 0 else max_samples
    n_samples = max(16, min(max_samples, nominal_by_spacing))
    points, face_idx = trimesh.sample.sample_surface(mesh, n_samples, seed=seed)
    normals = np.asarray(mesh.face_normals, dtype=float)[face_idx]
    eps = 1e-4
    thicknesses: list[float] = []
    for p, n in zip(points, normals):
        # inward direction = -normal; start slightly inside to skip the origin face
        direction = -n
        origin = p + direction * eps
        t = _min_hit_distance(origin, direction, tris)
        if t is not None and math.isfinite(t):
            thicknesses.append(t + eps)
    if not thicknesses:
        return {
            "value": None,
            "method": METHOD_NAME,
            "approximate": True,
            "samples": 0,
            "note": "no inward ray hits",
        }
    arr = np.asarray(thicknesses)
    return {
        "value": round(float(arr.min()), 4),
        "median": round(float(np.median(arr)), 4),
        "method": METHOD_NAME,
        "approximate": True,
        "samples": len(thicknesses),
        "requested_samples": n_samples,
        "nominal_spacing": round(math.sqrt(area / len(thicknesses)), 4) if area > 0 else None,
        "mesh_area": round(area, 4),
        "note": "approximate surface-sampling raycast; may miss local thin walls smaller than sampling spacing; NOT an engineering-grade lower bound; warning only, not a gate",
    }
