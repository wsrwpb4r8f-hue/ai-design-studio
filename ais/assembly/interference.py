"""Phase 3 第一棒：装配体真实干涉检查（Assembly Interference Check）。

两级真实检测，零假数值：

  阶段 1 —— 包围盒预筛（AABB Broad Phase）
      对每个零件加载真实几何（STEP 优先，缺 STEP 时可用 STL 网格）并施加刚体变换
      ``p_world = Rz @ Ry @ Rx @ p_local + t``（先绕全局 X、Y、Z 轴依次旋转
      ``rotation_deg``，再按 ``translation`` 平移）。把世界坐标系 AABB 两两比较：
      在任一坐标轴上分离超过接触容差（0.05 mm）的零件对直接记录
      ``broad_phase="clear"`` 并给出轴向最小间隙 ``aabb_min_gap_mm``，**不执行**
      精确 B-rep 求交（``narrow_phase_executed=False``）。

  阶段 2 —— 精确 B-rep 求交（Narrow Phase）
      对 AABB 重叠/接触的零件对，使用真实 STEP B-rep（``build123d.import_step``）
      施加同一刚体变换后：
        * ``inter = shape_A & shape_B``，真实求交体积 ``overlap_volume_mm3``
          （> 1e-3 mm³ 判为 ``interference``）；
        * 有干涉时输出穿透深度估计 ``penetration_depth_mm`` = 求交实体包围盒的
          最小轴向跨度，以及交集包围盒 ``overlap_bbox``；
        * 无穿透（体积 ≤ 1e-3 mm³）时计算最小距离 ``min_clearance_mm =
          shape_A.distance(shape_B)``（OCCT BRepExtrema）：≤ 0.05 mm 判 ``contact``，
          否则 ``clear``。

诚实降级（绝不报 0 干涉冒充通过）：
  * 任一零件缺 STEP（只给 STL、文件不存在、STEP 无法解析）→ 该零件对
    ``status="unavailable"`` 并写明原因（若 STL/网格能给出 AABB，仍记录预筛结果）；
  * 求交或距离计算抛错 → ``status="unavailable"`` 并写明异常。
  * 汇总只在「零干涉且零 unavailable」时给出 ``result="pass"``。

#455 写死口径（UI 与后端报告一致，不改判定行为）：
  * ``CONTACT_TOLERANCE_MM = 0.05``（mm）：B-rep 最小距离 ≤ 0.05 mm 记为 ``contact``
    （贴合或容差内微间隙，不是干涉），> 0.05 mm 记为 ``clear``；
  * ``contact`` 的 ``min_clearance_mm`` 保留接口原始真值，**绝不钳成 0**：例如 40 mm 长
    基准件平移 +40.03 mm 时报告 ``min_clearance_mm = 0.03``（不是 0、也不是 0.05）；
    报告 ``tolerances.contact_tolerance_mm`` 同步给出 0.05。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

# --------------------------------------------------------------------------- #
# Tolerances / constants (documented in the report)
# --------------------------------------------------------------------------- #
OVERLAP_VOLUME_THRESHOLD_MM3 = 1e-3  # > this → real interference
CONTACT_TOLERANCE_MM = 0.05  # min clearance ≤ this → contact; raw gap (e.g. 0.03) is reported as-is, never clamped to 0
AABB_TOLERANCE_MM = CONTACT_TOLERANCE_MM  # AABB candidate when axis gap ≤ this
ROTATION_ORDER = "Rz @ Ry @ Rx (rotate about global X, then Y, then Z; then translate)"


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _vec3(v: Any, name: str) -> list[float]:
    if not isinstance(v, (list, tuple)) or len(v) != 3 or not all(_is_num(x) for x in v):
        raise ValueError(f"{name} must be a list of 3 finite numbers, got {v!r}")
    return [float(x) for x in v]


def _r(x: float, nd: int = 4) -> float:
    v = round(float(x), nd)
    return 0.0 if v == 0 else v


@dataclass
class AssemblyPart:
    """One part instance in an assembly.

    ``transform`` is ``{"translation": [x, y, z], "rotation_deg": [rx, ry, rz]}``.
    Rotation order: rotate about global X, then Y, then Z, then translate
    (``p_world = Rz @ Ry @ Rx @ p_local + t``).
    """

    part_id: str
    name: str = ""
    step_path: str | None = None
    stl_path: str | None = None
    transform: dict[str, list[float]] = field(
        default_factory=lambda: {"translation": [0.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]}
    )
    material_id: str | None = None
    quantity: int = 1
    part_number: str | None = None
    spec_notes: str = ""

    @classmethod
    def from_dict(cls, data: "Mapping[str, Any] | AssemblyPart") -> "AssemblyPart":
        if isinstance(data, cls):
            return data
        if not isinstance(data, Mapping):
            raise ValueError(f"part entry must be an object or AssemblyPart, got {type(data).__name__}")
        part_id = data.get("part_id")
        if not isinstance(part_id, str) or not part_id.strip():
            raise ValueError("part_id is required and must be a non-empty string")
        part_id = part_id.strip()

        raw_t = data.get("transform")
        if raw_t is None:
            transform = {"translation": [0.0, 0.0, 0.0], "rotation_deg": [0.0, 0.0, 0.0]}
        elif isinstance(raw_t, Mapping):
            transform = {
                "translation": _vec3(raw_t.get("translation", [0.0, 0.0, 0.0]), "transform.translation"),
                "rotation_deg": _vec3(raw_t.get("rotation_deg", [0.0, 0.0, 0.0]), "transform.rotation_deg"),
            }
        else:
            raise ValueError("transform must be an object with translation / rotation_deg lists")

        def _opt_str(key: str) -> str | None:
            v = data.get(key)
            if v is None:
                return None
            if not isinstance(v, str):
                raise ValueError(f"{key} must be a string or null, got {v!r}")
            v = v.strip()
            return v or None

        qty = data.get("quantity", 1)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 1:
            raise ValueError(f"quantity must be a positive integer, got {qty!r}")

        name = data.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("name must be a string")
        notes = data.get("spec_notes", "")
        if notes is None:
            notes = ""
        if not isinstance(notes, str):
            raise ValueError("spec_notes must be a string")

        return cls(
            part_id=part_id,
            name=(name or "").strip() or part_id,
            step_path=_opt_str("step_path"),
            stl_path=_opt_str("stl_path"),
            transform=transform,
            material_id=_opt_str("material_id"),
            quantity=qty,
            part_number=_opt_str("part_number"),
            spec_notes=notes,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "part_id": self.part_id,
            "name": self.name,
            "step_path": self.step_path,
            "stl_path": self.stl_path,
            "transform": {
                "translation": list(self.transform["translation"]),
                "rotation_deg": list(self.transform["rotation_deg"]),
            },
            "material_id": self.material_id,
            "quantity": int(self.quantity),
            "part_number": self.part_number,
            "spec_notes": self.spec_notes,
        }


def normalize_parts(parts: Sequence["AssemblyPart | Mapping[str, Any]"] | None) -> list[AssemblyPart]:
    if parts is None:
        raise ValueError("parts is required (list of part objects)")
    if isinstance(parts, (str, bytes, Mapping)):
        raise ValueError("parts must be a list of part objects")
    out: list[AssemblyPart] = []
    seen: set[str] = set()
    for item in parts:
        p = AssemblyPart.from_dict(item)
        if p.part_id in seen:
            raise ValueError(f"duplicate part_id {p.part_id!r}")
        seen.add(p.part_id)
        out.append(p)
    if not out:
        raise ValueError("parts must contain at least one part")
    return out


# --------------------------------------------------------------------------- #
# Real geometry loading (build123d / OCCT B-rep; STL fallback only for AABB)
# --------------------------------------------------------------------------- #
def _apply_transform_bd(shape: Any, transform: Mapping[str, Sequence[float]]) -> Any:
    """Rotate about global X, Y, Z then translate (p_world = Rz@Ry@Rx@p + t)."""
    from build123d import Axis, Vector

    rx, ry, rz = (float(x) for x in transform["rotation_deg"])
    tx, ty, tz = (float(x) for x in transform["translation"])
    s = shape
    if abs(rx) > 1e-12:
        s = s.rotate(Axis.X, rx)
    if abs(ry) > 1e-12:
        s = s.rotate(Axis.Y, ry)
    if abs(rz) > 1e-12:
        s = s.rotate(Axis.Z, rz)
    if abs(tx) > 1e-12 or abs(ty) > 1e-12 or abs(tz) > 1e-12:
        s = s.translate(Vector(tx, ty, tz))
    return s


def _bd_bbox(shape: Any) -> list[float]:
    bb = shape.bounding_box()
    return [float(bb.min.X), float(bb.min.Y), float(bb.min.Z), float(bb.max.X), float(bb.max.Y), float(bb.max.Z)]


def _stl_world_bbox(stl_path: str, transform: Mapping[str, Sequence[float]]) -> tuple[list[float] | None, str | None]:
    """Exact AABB of transformed STL mesh vertices (mesh geometry only, no B-rep)."""
    try:
        import numpy as np
        import trimesh

        mesh = trimesh.load(stl_path, force="mesh")
        verts = getattr(mesh, "vertices", None)
        if verts is None or len(verts) == 0:
            return None, f"STL {stl_path!r} contains no vertices"
        rx, ry, rz = (math.radians(float(a)) for a in transform["rotation_deg"])
        tx, ty, tz = (float(x) for x in transform["translation"])
        # R = Rz @ Ry @ Rx
        cx, sx = math.cos(rx), math.sin(rx)
        cy, sy = math.cos(ry), math.sin(ry)
        cz, sz = math.cos(rz), math.sin(rz)
        Rx = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]], dtype=float)
        Ry = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]], dtype=float)
        Rz = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]], dtype=float)
        R = Rz @ Ry @ Rx
        world = np.asarray(verts, dtype=float) @ R.T + np.array([tx, ty, tz], dtype=float)
        mn = world.min(axis=0)
        mx = world.max(axis=0)
        return [float(mn[0]), float(mn[1]), float(mn[2]), float(mx[0]), float(mx[1]), float(mx[2])], None
    except Exception as exc:  # pragma: no cover - malformed STL edge case
        return None, f"STL load failed: {type(exc).__name__}: {exc}"


def _load_part_geometry(part: AssemblyPart) -> dict[str, Any]:
    """Load real geometry for one part and compute its world AABB.

    Returns a dict with:
      shape (build123d shape or None), geometry_source ("step"|"stl"|None),
      aabb ([xmin..zmax] or None), volume_mm3 (float or None), reason (str or None)
    """
    info: dict[str, Any] = {
        "shape": None,
        "geometry_source": None,
        "aabb": None,
        "volume_mm3": None,
        "reason": None,
    }
    step_raw = part.step_path
    if step_raw:
        step_p = Path(step_raw)
        if not step_p.is_file():
            info["reason"] = f"STEP file not found: {step_raw}"
        else:
            try:
                from build123d import import_step

                shape = import_step(str(step_p))
                solids = list(shape.solids())
                faces = list(shape.faces())
                if not solids and not faces:
                    raise ValueError("STEP contains no solids/faces (invalid or empty STEP)")
                shape = _apply_transform_bd(shape, part.transform)
                vol = sum(float(s.volume) for s in solids) if solids else 0.0
                info["shape"] = shape
                info["geometry_source"] = "step"
                info["aabb"] = _bd_bbox(shape)
                info["volume_mm3"] = vol
            except Exception as exc:
                info["reason"] = f"STEP import failed for {step_raw!r}: {type(exc).__name__}: {exc}"

    if info["aabb"] is None and part.stl_path:
        stl_p = Path(part.stl_path)
        if not stl_p.is_file():
            msg = f"STL file not found: {part.stl_path}"
            info["reason"] = f"{info['reason']}; {msg}" if info["reason"] else msg
        else:
            aabb, err = _stl_world_bbox(str(stl_p), part.transform)
            if aabb is not None:
                info["aabb"] = aabb
                info["geometry_source"] = "stl"
                if info["reason"] is None:
                    info["reason"] = "STEP B-rep not provided (STL mesh only): narrow-phase B-rep intersection unavailable"
            else:
                info["reason"] = f"{info['reason']}; {err}" if info["reason"] else err

    if info["aabb"] is None and info["reason"] is None:
        info["reason"] = "no STEP or STL geometry provided"
    return info


# --------------------------------------------------------------------------- #
# Pair checks
# --------------------------------------------------------------------------- #
def _aabb_axis_gaps(a: Sequence[float], b: Sequence[float]) -> list[float]:
    """Per-axis positive separation gaps (0 when projections overlap/touch)."""
    gaps: list[float] = []
    for i in range(3):
        sep = max(a[i] - b[3 + i], b[i] - a[3 + i])
        gaps.append(float(sep) if sep > 0 else 0.0)
    return gaps


def _aabb_overlaps_or_touches(gaps: Sequence[float], tol: float) -> bool:
    """Candidate when every axis gap is within the contact tolerance."""
    return all(g <= tol + 1e-12 for g in gaps)


def _pair_result(pa: AssemblyPart, pb: AssemblyPart, ga: Mapping[str, Any], gb: Mapping[str, Any]) -> dict[str, Any]:
    pair: dict[str, Any] = {
        "part_a": pa.part_id,
        "part_b": pb.part_id,
        "part_a_name": pa.name,
        "part_b_name": pb.name,
        "part_a_number": pa.part_number,
        "part_b_number": pb.part_number,
        "aabb_a": ga.get("aabb"),
        "aabb_b": gb.get("aabb"),
        "broad_phase": None,
        "aabb_min_gap_mm": None,
        "aabb_axis_gaps_mm": None,
        "narrow_phase_executed": False,
        "status": None,
        "overlap_volume_mm3": None,
        "penetration_depth_mm": None,
        "overlap_bbox": None,
        "min_clearance_mm": None,
        "method": None,
        "reason": None,
    }

    if ga["aabb"] is None or gb["aabb"] is None:
        reasons = []
        if ga["aabb"] is None:
            reasons.append(f"{pa.part_id}: {ga.get('reason') or 'geometry unavailable'}")
        if gb["aabb"] is None:
            reasons.append(f"{pb.part_id}: {gb.get('reason') or 'geometry unavailable'}")
        pair.update(
            {
                "broad_phase": "unavailable",
                "status": "unavailable",
                "method": "none (geometry unavailable)",
                "reason": "; ".join(reasons),
            }
        )
        return pair

    gaps = _aabb_axis_gaps(ga["aabb"], gb["aabb"])
    pair["aabb_axis_gaps_mm"] = [_r(g) for g in gaps]
    separated = not _aabb_overlaps_or_touches(gaps, AABB_TOLERANCE_MM)
    shape_a = ga.get("shape")
    shape_b = gb.get("shape")
    if separated:
        pos = [g for g in gaps if g > 0]
        pair["broad_phase"] = "clear"
        pair["aabb_min_gap_mm"] = _r(min(pos)) if pos else None
        if shape_a is not None and shape_b is not None:
            pair.update(
                {
                    "status": "clear",
                    "method": "AABB broad phase only (precise narrow phase skipped: world AABBs separated)",
                }
            )
            return pair
        # Strict honesty: a part without STEP B-rep never passes as plain "clear".
        reasons = []
        if shape_a is None:
            reasons.append(f"{pa.part_id}: {ga.get('reason') or 'no STEP B-rep'}")
        if shape_b is None:
            reasons.append(f"{pb.part_id}: {gb.get('reason') or 'no STEP B-rep'}")
        pair.update(
            {
                "status": "unavailable",
                "method": "AABB broad phase only (world AABBs separated; STEP B-rep missing, narrow phase skipped)",
                "reason": "; ".join(reasons),
            }
        )
        return pair

    pair["broad_phase"] = "overlap"
    if shape_a is None or shape_b is None:
        reasons = []
        if shape_a is None:
            reasons.append(f"{pa.part_id}: {ga.get('reason') or 'no STEP B-rep'}")
        if shape_b is None:
            reasons.append(f"{pb.part_id}: {gb.get('reason') or 'no STEP B-rep'}")
        pair.update(
            {
                "status": "unavailable",
                "method": "none (AABB overlap/touch but STEP B-rep missing)",
                "reason": "; ".join(reasons),
            }
        )
        return pair

    # ---- Narrow phase: REAL B-rep boolean intersection ----------------------
    try:
        inter = shape_a & shape_b
        solids = list(inter.solids()) if inter is not None else []
        overlap_vol = sum(float(s.volume) for s in solids)
        if overlap_vol < 0:
            overlap_vol = 0.0
        if overlap_vol > OVERLAP_VOLUME_THRESHOLD_MM3:
            bb = inter.bounding_box()
            size = [float(bb.max.X - bb.min.X), float(bb.max.Y - bb.min.Y), float(bb.max.Z - bb.min.Z)]
            pair.update(
                {
                    "narrow_phase_executed": True,
                    "status": "interference",
                    "overlap_volume_mm3": _r(overlap_vol, 4),
                    "penetration_depth_mm": _r(min(size), 4),
                    "overlap_bbox": {
                        "min": [_r(bb.min.X), _r(bb.min.Y), _r(bb.min.Z)],
                        "max": [_r(bb.max.X), _r(bb.max.Y), _r(bb.max.Z)],
                        "size": [_r(s) for s in size],
                    },
                    "method": "OCCT B-rep boolean intersection (build123d A & B); penetration_depth = min axial span of overlap bbox",
                }
            )
            return pair
        # No positive-volume overlap → real minimum distance
        dist = float(shape_a.distance(shape_b))
        status = "contact" if dist <= CONTACT_TOLERANCE_MM else "clear"
        pair.update(
            {
                "narrow_phase_executed": True,
                "status": status,
                "overlap_volume_mm3": _r(overlap_vol, 6),
                "penetration_depth_mm": None,
                "min_clearance_mm": _r(dist, 4),
                "method": (
                    "OCCT B-rep boolean intersection (zero-volume overlap) + BRepExtrema minimum distance"
                    " (build123d Shape.distance)"
                ),
                "reason": (
                    "touching/no-penetration: real B-rep distance ≤ contact tolerance 0.05 mm"
                    if status == "contact"
                    else None
                ),
            }
        )
        return pair
    except Exception as exc:
        pair.update(
            {
                "narrow_phase_executed": False,
                "status": "unavailable",
                "method": "failed during OCCT B-rep narrow phase",
                "reason": f"B-rep intersection/distance failed: {type(exc).__name__}: {exc}",
            }
        )
        return pair


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def check_interference(parts: Sequence["AssemblyPart | Mapping[str, Any]"]) -> dict[str, Any]:
    """Run two-stage real assembly interference detection.

    Raises
    ------
    ValueError
        Missing/empty part list, duplicate part_id, or invalid transform/quantity.
    """
    norm = normalize_parts(parts)
    geoms: dict[str, dict[str, Any]] = {}
    part_meta: list[dict[str, Any]] = []
    for p in norm:
        g = _load_part_geometry(p)
        geoms[p.part_id] = g
        aabb = g["aabb"]
        world_bbox_size = (
            [_r(aabb[3] - aabb[0]), _r(aabb[4] - aabb[1]), _r(aabb[5] - aabb[2])] if aabb is not None else None
        )
        part_meta.append(
            {
                **p.to_dict(),
                "geometry_source": g["geometry_source"],
                "geometry_available": g["aabb"] is not None,
                "geometry_reason": g["reason"],
                "world_aabb": {
                    "min": [_r(aabb[0]), _r(aabb[1]), _r(aabb[2])] if aabb is not None else None,
                    "max": [_r(aabb[3]), _r(aabb[4]), _r(aabb[5])] if aabb is not None else None,
                    "size": world_bbox_size,
                },
                "volume_mm3": _r(g["volume_mm3"], 4) if g["volume_mm3"] is not None else None,
            }
        )

    pairs: list[dict[str, Any]] = []
    for i in range(len(norm)):
        for j in range(i + 1, len(norm)):
            pa, pb = norm[i], norm[j]
            pairs.append(_pair_result(pa, pb, geoms[pa.part_id], geoms[pb.part_id]))

    counts = {"interference": 0, "contact": 0, "clear": 0, "unavailable": 0}
    for pr in pairs:
        counts[pr["status"]] = counts.get(pr["status"], 0) + 1
    interference_pairs = [[pr["part_a"], pr["part_b"]] for pr in pairs if pr["status"] == "interference"]
    unavailable_pairs = [[pr["part_a"], pr["part_b"]] for pr in pairs if pr["status"] == "unavailable"]
    aabb_pruned = sum(1 for pr in pairs if pr["broad_phase"] == "clear")
    narrow_executed = sum(1 for pr in pairs if pr["narrow_phase_executed"])

    warnings: list[str] = []
    if len(norm) < 2:
        warnings.append("装配体少于 2 个零件，未形成任何零件对（pair_count=0）")
    for pr in pairs:
        if pr["status"] == "unavailable":
            warnings.append(f"零件对 {pr['part_a']} ↔ {pr['part_b']} 无法精确判定：{pr['reason']}")

    if counts["interference"] > 0:
        result = "interference"
    elif counts["unavailable"] > 0:
        result = "incomplete"
    else:
        result = "pass"

    return {
        "schema_version": "1.0",
        "module": "assembly_interference",
        "title": "装配体真实干涉检查（AABB 预筛 + OCCT B-rep 求交 / 最小距离）",
        "disclaimer": (
            "干涉体积来自真实 build123d/OCCT B-rep 布尔求交，间隙来自真实 B-rep 最小距离；"
            "缺 STEP 或求交失败的零件对诚实标 unavailable，不计入通过。"
        ),
        "tolerances": {
            "overlap_volume_threshold_mm3": OVERLAP_VOLUME_THRESHOLD_MM3,
            "contact_tolerance_mm": CONTACT_TOLERANCE_MM,
            "aabb_candidate_tolerance_mm": AABB_TOLERANCE_MM,
            "rotation_order": ROTATION_ORDER,
        },
        "parts": part_meta,
        "pairs": pairs,
        "summary": {
            "part_count": len(norm),
            "pair_count": len(pairs),
            "counts": counts,
            "interference_count": counts["interference"],
            "contact_count": counts["contact"],
            "clear_count": counts["clear"],
            "unavailable_count": counts["unavailable"],
            "aabb_pruned_count": aabb_pruned,
            "narrow_phase_executed_count": narrow_executed,
            "interference_pairs": interference_pairs,
            "unavailable_pairs": unavailable_pairs,
            "interference_free": counts["interference"] == 0,
            "complete": counts["unavailable"] == 0,
            "result": result,
            "passed": result == "pass",
            "warnings": warnings,
        },
    }


__all__ = [
    "AABB_TOLERANCE_MM",
    "AssemblyPart",
    "CONTACT_TOLERANCE_MM",
    "OVERLAP_VOLUME_THRESHOLD_MM3",
    "ROTATION_ORDER",
    "check_interference",
    "normalize_parts",
]
