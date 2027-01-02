"""D4 工程文档补齐：共享底层工具（SVG 基础、真实几何截面 / 投影、剖面线、知识库指标提取）。

红线：
  * 所有几何数字均来自真实 STEP B-rep（build123d / OCCT ``shape.intersect(Plane)`` 真切割、
    ``drawing_view`` 真实 HLR 投影边线）或真实网格实测，零手写假数值；
  * 零新依赖、零外呼、零密钥、零本机路径。
"""

from __future__ import annotations

import hashlib
import math
from datetime import date as _date
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape as _xml_escape

from ais.docs_gen.errors import DocsGenError

SCHEMA_VERSION = "1.0"
MODULE_NAME = "engineering_docs"
GENERATOR = "ai-design-studio docs_gen"

SVG_NS = "http://www.w3.org/2000/svg"

PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
}
PAGE_ORDER: tuple[str, ...] = ("A4", "A3", "A2")

# ISO 5455 / GB/T 14690 常用制图比例（从大到小），自动排版取能放下的最大者
AUTO_SCALES: tuple[float, ...] = (
    5.0, 4.0, 2.5, 2.0, 1.5, 1.0, 2.0 / 3.0, 0.5, 0.4, 1.0 / 3.0, 0.25, 0.2, 0.1, 0.05,
)

FRAME_OUTER_MARGIN = 5.0
FRAME_MARGIN = 10.0

AXES: tuple[str, ...] = ("x", "y", "z")

# 与 ais.assembly.drawing_svg.VIEW_AXES 同口径（只读复用其投影约定，不修改该文件）
VIEW_AXES: dict[str, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    "front": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
    "top": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "right": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "iso": ((1.0, -1.0, 1.0), (0.0, 0.0, 1.0)),
}
VIEW_NAMES: tuple[str, ...] = ("front", "top", "right", "iso")

# 截面平面定义：法向 z_dir 与局部 x 轴 x_dir；局部 2D 坐标 (u, v) = (x_dir, y_dir) 投影
_SECTION_PLANES: dict[str, dict[str, Any]] = {
    "z": {"z_dir": (0.0, 0.0, 1.0), "x_dir": (1.0, 0.0, 0.0), "labels": ("X", "Y")},
    "x": {"z_dir": (1.0, 0.0, 0.0), "x_dir": (0.0, 1.0, 0.0), "labels": ("Y", "Z")},
    "y": {"z_dir": (0.0, -1.0, 0.0), "x_dir": (1.0, 0.0, 0.0), "labels": ("X", "Z")},
}


# --------------------------------------------------------------------------- #
# 基础格式化 / 校验
# --------------------------------------------------------------------------- #
def _esc(s: Any) -> str:
    return _xml_escape(str(s), {'"': "&quot;", "'": "&apos;"})


def _n(v: float) -> str:
    """Format a coordinate compactly (up to 3 decimals, no -0)."""
    r = round(float(v), 3)
    if r == 0:
        r = 0.0
    s = f"{r:.3f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def _fmt_dim(v: float, nd: int = 2) -> str:
    """Format a measured dimension: integer when within 0.005, else ``nd`` decimals trimmed."""
    v = float(v)
    if abs(v - round(v)) < 0.005:
        return str(int(round(v)))
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def _scale_label(scale: float) -> str:
    if abs(scale - 1.0) < 1e-9:
        return "1:1"
    if scale > 1.0:
        if abs(scale - 1.5) < 1e-6:
            return "3:2"
        if abs(scale - round(scale)) < 1e-6:
            return f"{int(round(scale))}:1"
        return f"{scale:.2f}".rstrip("0").rstrip(".") + ":1"
    denom = 1.0 / scale
    if abs(denom - round(denom)) < 1e-6:
        return f"1:{int(round(denom))}"
    return f"1:{denom:.2f}".rstrip("0").rstrip(".")


def _text_width(text: str, font_size: float) -> float:
    """Conservative text width estimate in sheet mm (CJK = 1 em, Latin/digits = 0.58 em)."""
    return sum(font_size * (1.0 if ord(ch) > 0x2E80 else 0.58) for ch in str(text))


def check_finite(value: Any, field: str, *, code: str = "INVALID_NUMBER") -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DocsGenError(code, f"{field} must be a finite number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise DocsGenError(code, f"{field} must be a finite number, got {value!r}")
    return f


def validate_axis(axis: Any) -> str:
    if not isinstance(axis, str) or axis.strip().lower() not in AXES:
        raise DocsGenError(
            "INVALID_AXIS",
            f"axis must be one of ['x', 'y', 'z'], got {axis!r}",
            field="axis",
            allowed=list(AXES),
        )
    return axis.strip().lower()


def validate_page(page: Any, *, code: str = "INVALID_PAGE") -> str:
    if not isinstance(page, str) or page not in PAGE_SIZES_MM:
        raise DocsGenError(
            code,
            f"unsupported page {page!r}; expected one of {sorted(PAGE_SIZES_MM)}",
            field="page",
            allowed=sorted(PAGE_SIZES_MM),
        )
    return page


def resolve_date(date: str | None) -> str:
    """Return ISO date string; ``None`` uses today's date (same convention as drawing_svg)."""
    if date is None:
        return _date.today().isoformat()
    if not isinstance(date, str):
        raise DocsGenError("INVALID_DATE", f"date must be an ISO YYYY-MM-DD string, got {type(date).__name__}")
    try:
        d = _date.fromisoformat(date.strip())
    except ValueError:
        raise DocsGenError("INVALID_DATE", f"invalid date {date!r}; expected ISO YYYY-MM-DD", field="date") from None
    return d.isoformat()


def svg_sha256(svg: str) -> str:
    return hashlib.sha256(svg.encode("utf-8")).hexdigest()


def svg_document(width_mm: float, height_mm: float, title: str, desc: str, *, data_attrs: Mapping[str, Any] | None = None) -> list[str]:
    """SVG header lines (XML declaration, root element, title, desc)."""
    attrs = f' data-generator="{_esc(GENERATOR)}"'
    if data_attrs:
        for k, v in data_attrs.items():
            attrs += f' data-{_esc(k)}="{_esc(v)}"'
    return [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="{SVG_NS}" width="{_n(width_mm)}mm" height="{_n(height_mm)}mm" '
            f'viewBox="0 0 {_n(width_mm)} {_n(height_mm)}"{attrs}>'
        ),
        f"<title>{_esc(title)}</title>",
        f"<desc>{_esc(desc)}</desc>",
    ]


def frame_elements(page_w: float, page_h: float) -> list[str]:
    """Outer thin frame + inner thick frame (sheet coordinates, y-up → SVG y-down)."""
    out = []
    om = FRAME_OUTER_MARGIN
    out.append(
        f'<rect class="frame-outer" x="{_n(om)}" y="{_n(om)}" width="{_n(page_w - 2 * om)}" '
        f'height="{_n(page_h - 2 * om)}"/>'
    )
    m = FRAME_MARGIN
    out.append(
        f'<rect class="frame-inner" x="{_n(m)}" y="{_n(m)}" width="{_n(page_w - 2 * m)}" '
        f'height="{_n(page_h - 2 * m)}"/>'
    )
    return out


# --------------------------------------------------------------------------- #
# 真实几何加载
# --------------------------------------------------------------------------- #
def load_step_shape(step_path: Any) -> tuple[Any, dict[str, Any]]:
    """Load a STEP B-rep via build123d and return ``(shape, info)``.

    File missing → ``STEP_NOT_FOUND``; unparsable / no B-rep → ``GEOMETRY_LOAD_FAILED``.
    Error messages only carry the basename (never a full local path).
    """
    if isinstance(step_path, Path):
        p = step_path
    elif isinstance(step_path, str) and step_path.strip():
        p = Path(step_path)
    else:
        raise DocsGenError("STEP_NOT_FOUND", "step_path is required and must be a non-empty path string")
    if not p.is_file():
        raise DocsGenError("STEP_NOT_FOUND", f"STEP file not found: {p.name}")
    try:
        from build123d import import_step

        shape = import_step(str(p))
    except Exception as exc:  # noqa: BLE001 - 解析异常统一映射
        raise DocsGenError(
            "GEOMETRY_LOAD_FAILED",
            f"failed to load STEP {p.name!r}: {type(exc).__name__}",
        ) from None
    solids = list(shape.solids()) if hasattr(shape, "solids") else []
    faces = list(shape.faces()) if hasattr(shape, "faces") else []
    if not solids and not faces:
        raise DocsGenError("GEOMETRY_LOAD_FAILED", f"STEP {p.name!r} contains no B-rep faces/solids")
    info = shape_info(shape)
    info["file_name"] = p.name
    return shape, info


def shape_info(shape: Any) -> dict[str, Any]:
    """Real B-rep measurements: bbox, volume, surface area, solid / face counts."""
    solids = list(shape.solids())
    faces = list(shape.faces())
    volume = sum(float(s.volume) for s in solids) if solids else 0.0
    try:
        area = float(shape.area)
    except Exception:  # pragma: no cover - 防御
        area = 0.0
    bb = shape.bounding_box()
    bmin = [float(bb.min.X), float(bb.min.Y), float(bb.min.Z)]
    bmax = [float(bb.max.X), float(bb.max.Y), float(bb.max.Z)]
    size = [bmax[i] - bmin[i] for i in range(3)]
    return {
        "bbox_min_mm": bmin,
        "bbox_max_mm": bmax,
        "bbox_size_mm": size,
        "volume_mm3": volume,
        "surface_area_mm2": area,
        "solid_count": len(solids),
        "face_count": len(faces),
    }


# --------------------------------------------------------------------------- #
# 边线采样
# --------------------------------------------------------------------------- #
def sample_edge_points_3d(edge: Any) -> list[tuple[float, float, float]]:
    """Sample an OCCT edge into 3D polyline points (real geometry, no hand-drawing)."""
    import build123d as bd

    gt = edge.geom_type
    if gt == bd.GeomType.LINE:
        ts = [0.0, 1.0]
    elif gt == bd.GeomType.CIRCLE:
        p0 = edge.position_at(0.0)
        p1 = edge.position_at(1.0)
        closed = math.hypot(float(p0.X - p1.X), math.hypot(float(p0.Y - p1.Y), float(p0.Z - p1.Z))) < 1e-6
        ts = [i / 96.0 for i in range(97)] if closed else [i / 48.0 for i in range(49)]
    else:
        ts = [i / 32.0 for i in range(33)]
    pts: list[tuple[float, float, float]] = []
    for t in ts:
        p = edge.position_at(t)
        pts.append((float(p.X), float(p.Y), float(p.Z)))
    return pts


def _uv_of_point(axis: str, p: Sequence[float]) -> tuple[float, float]:
    if axis == "z":
        return (float(p[0]), float(p[1]))
    if axis == "x":
        return (float(p[1]), float(p[2]))
    return (float(p[0]), float(p[2]))  # axis == "y"


def _signed_area(pts: Sequence[tuple[float, float]]) -> float:
    n = len(pts)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return 0.5 * s


def _bbox_of_points(pts: Sequence[tuple[float, float]]) -> tuple[float, float, float, float]:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (min(xs), min(ys), max(xs), max(ys))


def _detect_circle(pts: Sequence[tuple[float, float]]) -> dict[str, Any] | None:
    """Detect whether a sampled closed loop is a full circle (within 1% radius spread)."""
    if len(pts) < 16:
        return None
    n = len(pts)
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    rs = [math.hypot(p[0] - cx, p[1] - cy) for p in pts]
    r_mean = sum(rs) / n
    if r_mean < 1e-6:
        return None
    spread = max(abs(r - r_mean) for r in rs) / r_mean
    if spread > 0.01:
        return None
    # angular coverage: consecutive sample angles must span the full turn
    angles = sorted(math.atan2(p[1] - cy, p[0] - cx) for p in pts)
    gaps = [angles[i + 1] - angles[i] for i in range(len(angles) - 1)]
    gaps.append(angles[0] + 2 * math.pi - angles[-1])
    if max(gaps) > math.radians(30.0):
        return None
    return {"center": [cx, cy], "radius": r_mean}


# --------------------------------------------------------------------------- #
# 真实平面切割（STEP B-rep → 封闭断面环）
# --------------------------------------------------------------------------- #
def _wire_to_polyline(axis: str, wire: Any) -> list[tuple[float, float]]:
    """Sample a wire's edges into one ordered closed/open 2D polyline in section (u,v)."""
    edges = list(wire.edges())
    pieces: list[list[tuple[float, float]]] = []
    for e in edges:
        pts3 = sample_edge_points_3d(e)
        pieces.append([_uv_of_point(axis, p) for p in pts3])
    if not pieces:
        return []
    tol = 1e-3
    out: list[tuple[float, float]] = list(pieces[0])
    for piece in pieces[1:]:
        if math.hypot(out[-1][0] - piece[0][0], out[-1][1] - piece[0][1]) <= tol:
            out.extend(piece[1:])
        elif math.hypot(out[-1][0] - piece[-1][0], out[-1][1] - piece[-1][1]) <= tol:
            out.extend(list(reversed(piece))[1:])
        else:
            # non-contiguous piece (should not happen for a valid wire): append as-is
            out.extend(piece)
    # close loop: drop duplicated closing point
    if len(out) > 1 and math.hypot(out[0][0] - out[-1][0], out[0][1] - out[-1][1]) <= tol:
        out = out[:-1]
    return out


def extract_section(shape: Any, axis: Any, offset_mm: Any) -> dict[str, Any]:
    """Real planar section of a STEP B-rep at ``axis`` coordinate ``offset_mm``.

    Returns closed section loops (outer + inner hole loops per face), exact OCCT face
    area and polygon (shoelace) area estimate, bounding box and circular-loop detection.
    """
    axis_s = validate_axis(axis)
    offset = check_finite(offset_mm, "offset_mm", code="INVALID_OFFSET")
    info = shape_info(shape)
    ax_idx = {"x": 0, "y": 1, "z": 2}[axis_s]
    lo = info["bbox_min_mm"][ax_idx]
    hi = info["bbox_max_mm"][ax_idx]
    tol = 1e-6
    if offset < lo - tol or offset > hi + tol:
        raise DocsGenError(
            "SECTION_OFFSET_OUT_OF_RANGE",
            f"offset {_fmt_dim(offset)} mm is outside the model extent along {axis_s.upper()} "
            f"[{_fmt_dim(lo, 3)}, {_fmt_dim(hi, 3)}] mm",
            axis=axis_s,
            offset_mm=offset,
            available_range_mm=[round(lo, 4), round(hi, 4)],
        )
    # clamp tiny float overshoot at the exact bbox boundary
    offset_eff = min(max(offset, lo), hi)
    spec = _SECTION_PLANES[axis_s]
    z_dir = spec["z_dir"]
    x_dir = spec["x_dir"]
    origin = [0.0, 0.0, 0.0]
    origin[ax_idx] = offset_eff

    import build123d as bd

    plane = bd.Plane(origin=tuple(origin), x_dir=x_dir, z_dir=z_dir)
    try:
        res = shape.intersect(plane)
    except Exception as exc:  # noqa: BLE001
        raise DocsGenError("SECTION_FAILED", f"OCCT plane section failed: {type(exc).__name__}") from None
    faces = [f for f in (list(res) if res is not None else []) if hasattr(f, "wires")]
    if not faces:
        raise DocsGenError(
            "SECTION_EMPTY",
            f"plane {axis_s.upper()} = {_fmt_dim(offset_eff)} mm does not intersect the solid",
            axis=axis_s,
            offset_mm=offset,
            available_range_mm=[round(lo, 4), round(hi, 4)],
        )

    face_entries: list[dict[str, Any]] = []
    for f in faces:
        wires = list(f.wires())
        wire_polys: list[tuple[list[tuple[float, float]], float]] = []
        for w in wires:
            poly = _wire_to_polyline(axis_s, w)
            if len(poly) < 3:
                continue
            signed = _signed_area(poly)
            if abs(signed) <= 1e-9:
                continue
            wire_polys.append((poly, signed))
        if not wire_polys:
            continue
        outer_idx = max(range(len(wire_polys)), key=lambda i: abs(wire_polys[i][1]))
        loops: list[dict[str, Any]] = []
        poly_area = 0.0
        for i, (poly, signed) in enumerate(wire_polys):
            is_outer = i == outer_idx
            a = abs(signed)
            poly_area += a if is_outer else -a
            bb = _bbox_of_points(poly)
            loops.append(
                {
                    "points": poly,
                    "is_outer": is_outer,
                    "area_mm2": a,
                    "bbox_mm": [bb[0], bb[1], bb[2], bb[3]],
                    "circle": _detect_circle(poly),
                }
            )
        # deterministic order: outer first, then inner loops by descending area then centroid
        inners = sorted(
            [lp for lp in loops if not lp["is_outer"]],
            key=lambda lp: (-round(lp["area_mm2"], 4), round(lp["bbox_mm"][0], 3), round(lp["bbox_mm"][1], 3)),
        )
        outer = [lp for lp in loops if lp["is_outer"]]
        ordered = outer + inners
        bb = _bbox_of_points([p for lp in ordered for p in lp["points"]])
        face_entries.append(
            {
                "area_exact_mm2": float(f.area),
                "area_polygon_mm2": poly_area,
                "loops": ordered,
                "bbox_mm": [bb[0], bb[1], bb[2], bb[3]],
            }
        )

    if not face_entries:
        raise DocsGenError(
            "SECTION_EMPTY",
            f"plane {axis_s.upper()} = {_fmt_dim(offset_eff)} mm produced no closed section loops",
            axis=axis_s,
            offset_mm=offset,
            available_range_mm=[round(lo, 4), round(hi, 4)],
        )
    # deterministic ordering of faces
    face_entries.sort(
        key=lambda fe: (
            -round(fe["area_exact_mm2"], 4),
            round(fe["bbox_mm"][0], 3),
            round(fe["bbox_mm"][1], 3),
        )
    )
    exact_area = 0.0
    poly_total = 0.0
    all_loops: list[dict[str, Any]] = []
    for fi, fe in enumerate(face_entries):
        exact_area += fe["area_exact_mm2"]
        poly_total += fe["area_polygon_mm2"]
        for li, lp in enumerate(fe["loops"]):
            lp2 = dict(lp)
            lp2["face_index"] = fi
            lp2["loop_index"] = li
            all_loops.append(lp2)
    bb = _bbox_of_points([p for lp in all_loops for p in lp["points"]])
    return {
        "axis": axis_s,
        "axis_label": axis_s.upper(),
        "offset_mm": offset,
        "offset_effective_mm": offset_eff,
        "plane_u_axis": spec["labels"][0],
        "plane_v_axis": spec["labels"][1],
        "faces": face_entries,
        "loops": all_loops,
        "loop_count": len(all_loops),
        "outer_loop_count": sum(1 for lp in all_loops if lp["is_outer"]),
        "inner_loop_count": sum(1 for lp in all_loops if not lp["is_outer"]),
        "exact_area_mm2": exact_area,
        "polygon_area_mm2": poly_total,
        "bbox_mm": [bb[0], bb[1], bb[2], bb[3]],
        "width_mm": bb[2] - bb[0],
        "height_mm": bb[3] - bb[1],
        "center_mm": [(bb[0] + bb[2]) / 2.0, (bb[1] + bb[3]) / 2.0],
    }


# --------------------------------------------------------------------------- #
# 45° 标准剖面线（even-odd 配对，自动挖空内环）
# --------------------------------------------------------------------------- #
def hatch_45_segments(
    loops: Sequence[Sequence[tuple[float, float]]],
    spacing_mm: float,
    *,
    angle_deg: float = 45.0,
    max_lines: int = 4000,
) -> list[tuple[tuple[float, float], tuple[float, float]]]:
    """Clip 45° parallel hatch lines (y = x + d) to the even-odd interior of ``loops``.

    ``loops`` are closed polygons (no repeated closing point). Works for multiple
    disjoint outer loops plus hole loops because pairing is even-odd in x order.
    """
    if not (isinstance(spacing_mm, (int, float)) and not isinstance(spacing_mm, bool) and math.isfinite(float(spacing_mm)) and float(spacing_mm) > 0):
        raise DocsGenError("INVALID_SCALE", "hatch spacing must be a positive finite number")
    if abs(float(angle_deg) - 45.0) > 1e-9:
        raise DocsGenError("INVALID_HATCH_ANGLE", "only the standard 45° section hatch angle is supported")
    cleaned: list[list[tuple[float, float]]] = []
    for loop in loops:
        pts = [(float(x), float(y)) for x, y in loop]
        if len(pts) >= 3:
            cleaned.append(pts)
    if not cleaned:
        return []
    ds = [y - x for loop in cleaned for (x, y) in loop]
    d_min, d_max = min(ds), max(ds)
    step = float(spacing_mm) * math.sqrt(2.0)
    # deterministic grid anchored at d = 0
    m = math.ceil(d_min / step - 1e-12)
    d = m * step
    if d_max - d_min > step * max_lines:
        raise DocsGenError(
            "HATCH_TOO_MANY_LINES",
            f"hatch spacing {spacing_mm} mm would need too many lines; increase spacing",
        )
    segs: list[tuple[tuple[float, float], tuple[float, float]]] = []
    eps = 1e-9
    while d <= d_max + eps:
        xs: list[float] = []
        for loop in cleaned:
            n = len(loop)
            for i in range(n):
                x1, y1 = loop[i]
                x2, y2 = loop[(i + 1) % n]
                f1 = (y1 - x1) - d
                f2 = (y2 - x2) - d
                if (f1 <= 0.0 < f2) or (f2 <= 0.0 < f1):
                    t = f1 / (f1 - f2)
                    xs.append(x1 + t * (x2 - x1))
        xs.sort()
        for i in range(0, len(xs) - 1, 2):
            xa, xb = xs[i], xs[i + 1]
            if xb - xa > 1e-7:
                segs.append(((xa, xa + d), (xb, xb + d)))
        d += step
    return segs


# --------------------------------------------------------------------------- #
# 真实 HLR 投影边线（front / top / right / iso）
# --------------------------------------------------------------------------- #
def _sample_edge_2d(edge: Any) -> list[tuple[float, float]]:
    import build123d as bd

    gt = edge.geom_type
    if gt == bd.GeomType.LINE:
        ts = [0.0, 1.0]
    elif gt == bd.GeomType.CIRCLE:
        p0 = edge.position_at(0.0)
        p1 = edge.position_at(1.0)
        closed = math.hypot(float(p0.X - p1.X), float(p0.Y - p1.Y)) < 1e-6
        ts = [i / 96.0 for i in range(97)] if closed else [i / 48.0 for i in range(49)]
    else:
        ts = [i / 32.0 for i in range(33)]
    out: list[tuple[float, float]] = []
    for t in ts:
        p = edge.position_at(t)
        out.append((float(p.X), float(p.Y)))
    return out


def project_edges(shape: Any, view: Any, *, include_hidden: bool = False) -> dict[str, Any]:
    """Real HLR projected edge polylines (via build123d.drawing_view) for a named view."""
    if not isinstance(view, str) or view not in VIEW_AXES:
        raise DocsGenError(
            "INVALID_VIEW",
            f"view must be one of {list(VIEW_NAMES)}, got {view!r}",
            field="view",
            allowed=list(VIEW_NAMES),
        )
    import build123d as bd

    direction, up = VIEW_AXES[view]
    center = shape.bounding_box().center()
    viewpoint = center + bd.Vector(*direction) * 1000.0
    try:
        out = shape.drawing_view(viewpoint, up, look_at=center)
    except Exception as exc:  # noqa: BLE001
        raise DocsGenError("PROJECTION_FAILED", f"HLR projection failed for view {view!r}: {type(exc).__name__}") from None
    visible = [_sample_edge_2d(e) for e in list(out.visible)]
    hidden = [_sample_edge_2d(e) for e in list(out.hidden)] if include_hidden else []
    visible = [p for p in visible if len(p) >= 2]
    hidden = [p for p in hidden if len(p) >= 2]
    if not visible:
        raise DocsGenError("PROJECTION_FAILED", f"view {view!r} produced no visible projected edges")
    all_pts = [pt for pl in visible + hidden for pt in pl]
    bb = _bbox_of_points(all_pts)
    return {
        "view": view,
        "visible": visible,
        "hidden": hidden,
        "bbox_mm": [bb[0], bb[1], bb[2], bb[3]],
        "visible_edge_count": len(visible),
        "hidden_edge_count": len(hidden),
    }


# --------------------------------------------------------------------------- #
# 知识库机检指标提取（只从真实几何实测 / 声明参数 / 调用方显式值，绝不猜测）
# --------------------------------------------------------------------------- #
def _spec_params(part_spec: Mapping[str, Any] | None) -> dict[str, float]:
    out: dict[str, float] = {}
    if not isinstance(part_spec, Mapping):
        return out
    params = part_spec.get("parameters")
    if isinstance(params, Sequence) and not isinstance(params, (str, bytes)):
        for item in params:
            if not isinstance(item, Mapping):
                continue
            name = item.get("name")
            val = item.get("value")
            if isinstance(name, str) and name.strip() and not isinstance(val, bool) and isinstance(val, (int, float)):
                f = float(val)
                if math.isfinite(f) and f > 0:
                    out[name.strip()] = f
    elif isinstance(params, Mapping):
        for name, val in params.items():
            if isinstance(name, str) and not isinstance(val, bool) and isinstance(val, (int, float)):
                f = float(val)
                if math.isfinite(f) and f > 0:
                    out[name.strip()] = f
    return out


def derive_kb_metrics(
    *,
    part_spec: Mapping[str, Any] | None = None,
    geometry: Mapping[str, Any] | None = None,
    overrides: Mapping[str, Any] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Derive honest engineering-KB metric inputs from real geometry and/or declared params.

    Returns ``(metrics, sources)`` where each metric key maps to a short text source
    (``geometry:...`` / ``spec:...`` / ``caller``). Only positive finite numbers are kept.
    """
    metrics: dict[str, float] = {}
    sources: dict[str, str] = {}

    def put(key: str, val: Any, src: str) -> None:
        if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
            return
        f = float(val)
        if math.isfinite(f) and f > 0:
            metrics[key] = round(f, 4)
            sources[key] = src

    geom = geometry if isinstance(geometry, Mapping) else {}
    if geom.get("status") == "ok":
        bbox = geom.get("bbox_size_mm")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 3:
            for k, v in zip(("bbox_x_mm", "bbox_y_mm", "bbox_z_mm"), bbox):
                put(k, v, "geometry:bbox_size_mm")
        holes = geom.get("holes")
        if isinstance(holes, (list, tuple)) and holes:
            diams: list[float] = []
            lens: list[float] = []
            h_diams: list[float] = []
            for h in holes:
                if not isinstance(h, Mapping):
                    continue
                d = h.get("diameter")
                if isinstance(d, (int, float)) and not isinstance(d, bool) and float(d) > 0:
                    diams.append(float(d))
                ln = h.get("length")
                if not (isinstance(ln, (int, float)) and not isinstance(ln, bool)):
                    span = h.get("span")
                    if isinstance(span, (list, tuple)) and len(span) == 2 and all(
                        isinstance(x, (int, float)) and not isinstance(x, bool) for x in span
                    ):
                        ln = abs(float(span[1]) - float(span[0]))
                if isinstance(ln, (int, float)) and not isinstance(ln, bool) and float(ln) > 0:
                    lens.append(float(ln))
                axis_name = str(h.get("axis_name") or "").lower()
                axis_dir = h.get("axis_dir")
                if axis_name in ("x", "y") or (
                    axis_name == "" and isinstance(axis_dir, (list, tuple)) and len(axis_dir) == 3
                    and abs(float(axis_dir[2])) < 0.1
                ):
                    if isinstance(d, (int, float)) and not isinstance(d, bool) and float(d) > 0:
                        h_diams.append(float(d))
            if diams:
                put("hole_diameter_mm", min(diams), "geometry:holes_min_diameter")
            if lens:
                put("hole_depth_mm", max(lens), "geometry:holes_max_depth")
            if h_diams:
                put("horizontal_hole_diameter_mm", min(h_diams), "geometry:horizontal_holes_min_diameter")
        radii = geom.get("fillet_radii")
        if isinstance(radii, (list, tuple)):
            rr = [float(r) for r in radii if isinstance(r, (int, float)) and not isinstance(r, bool) and float(r) > 0]
            if rr:
                put("internal_corner_radius_mm", min(rr), "geometry:fillet_radii_min")
        wall = geom.get("wall")
        if isinstance(wall, Mapping):
            cands = [
                float(wall[k])
                for k in ("min_planar_wall", "min_radial_wall")
                if isinstance(wall.get(k), (int, float)) and not isinstance(wall.get(k), bool) and float(wall[k]) > 0
            ]
            if cands:
                put("wall_thickness_mm", min(cands), "geometry:measured_wall")

    params = _spec_params(part_spec)
    if params:
        def first(keys: Sequence[str]) -> tuple[float | None, str | None]:
            for k in keys:
                if k in params:
                    return params[k], f"spec:parameters.{k}"
            return None, None

        v, s = first(("wall_thickness", "wall_thickness_mm", "wall_mm", "wall"))
        if v is None:
            # thickness-like declared params: use the minimum declared plate/section thickness
            cands = [
                (params[k], k)
                for k in ("base_thickness", "plate_thickness", "thickness", "sheet_thickness", "plate_t")
                if k in params
            ]
            if cands:
                v = min(c[0] for c in cands)
                s = f"spec:parameters.{min(cands, key=lambda c: c[0])[1]}"
        def put_spec(key: str, val: Any, src: str) -> None:
            # measured geometry values are authoritative; declared params only fill missing keys
            if key in metrics:
                return
            put(key, val, src)

        if v is not None:
            put_spec("wall_thickness_mm", v, s or "spec")
        v, s = first(("hole_diameter", "hole_diameter_mm", "hole_d", "hole_dia"))
        if v is None:
            cands = [(params[k], k) for k in ("hole_d", "bore_d", "bolt_d", "pilot_d") if k in params]
            if cands:
                v = min(c[0] for c in cands)
                s = f"spec:parameters.{min(cands, key=lambda c: c[0])[1]}"
        if v is not None:
            put_spec("hole_diameter_mm", v, s or "spec")
        v, s = first(("internal_corner_radius", "internal_corner_radius_mm", "corner_r", "fillet_r", "fillet_radius"))
        if v is not None:
            put_spec("internal_corner_radius_mm", v, s or "spec")
        v, s = first(("hole_center_to_edge", "hole_center_to_edge_mm", "hole_inset", "edge_distance"))
        if v is not None:
            put_spec("hole_center_to_edge_mm", v, s or "spec")
        # through-hole depth: declared thickness-like param (only when holes exist / declared)
        v, s = first(("hole_depth", "hole_depth_mm", "bore_depth", "pocket_depth", "pocket_depth_mm"))
        if v is not None:
            put_spec("hole_depth_mm", v, s or "spec")
        elif "hole_diameter_mm" in metrics and "wall_thickness_mm" in metrics and "hole_depth_mm" not in metrics:
            put_spec("hole_depth_mm", metrics["wall_thickness_mm"], sources.get("wall_thickness_mm", "spec") + " (through-hole thickness)")
        v, s = first(("pocket_min_width", "pocket_min_width_mm"))
        if v is not None:
            put_spec("pocket_min_width_mm", v, s or "spec")
        for key in (
            "bridge_span_mm",
            "snap_fit_clearance_mm",
            "layer_height_mm",
            "first_layer_chamfer_mm",
            "smallest_pin_diameter_mm",
            "perimeter_count",
            "edge_chamfer_mm",
            "thread_depth_mm",
            "thread_nominal_d_mm",
            "bend_radius_mm",
            "sheet_thickness_mm",
            "hole_to_bend_distance_mm",
            "flange_height_mm",
            "flange_width_mm",
            "printed_clearance_per_side_mm",
            "fastener_nominal_d_mm",
            "clearance_hole_d_mm",
        ):
            if key in params:
                put_spec(key, params[key], f"spec:parameters.{key}")

    if isinstance(overrides, Mapping):
        for k, v in overrides.items():
            if v is None:
                continue
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise DocsGenError(
                    "INVALID_METRIC",
                    f"metric {k!r} must be a positive finite number, got {type(v).__name__}",
                    field=str(k),
                )
            f = float(v)
            if not math.isfinite(f) or f <= 0:
                raise DocsGenError("INVALID_METRIC", f"metric {k!r} must be > 0 and finite, got {v!r}", field=str(k))
            metrics[str(k)] = round(f, 4)
            sources[str(k)] = "caller"

    return dict(sorted(metrics.items())), sources


def kb_categories_for_process(process: str | None) -> list[str] | None:
    """Map a process id to KB categories: process category + assembly_fit; None = all."""
    if process == "fdm_3d_print":
        return ["fdm_3d_print", "assembly_fit"]
    if process == "cnc_milling":
        return ["cnc_milling", "assembly_fit"]
    if process == "sheet_metal":
        return ["sheet_metal", "assembly_fit"]
    return None


def resolve_process_label(process: str | None) -> str:
    return {
        "fdm_3d_print": "FDM 3D 打印",
        "cnc_milling": "CNC 铣削",
        "sheet_metal": "钣金",
        "auto": "自动（按材料典型工艺）",
    }.get(str(process or "auto"), str(process))


__all__ = [
    "AUTO_SCALES",
    "AXES",
    "FRAME_MARGIN",
    "FRAME_OUTER_MARGIN",
    "GENERATOR",
    "MODULE_NAME",
    "PAGE_ORDER",
    "PAGE_SIZES_MM",
    "SCHEMA_VERSION",
    "SVG_NS",
    "VIEW_AXES",
    "VIEW_NAMES",
    "_bbox_of_points",
    "_esc",
    "_fmt_dim",
    "_n",
    "_scale_label",
    "_signed_area",
    "_text_width",
    "check_finite",
    "derive_kb_metrics",
    "extract_section",
    "frame_elements",
    "hatch_45_segments",
    "kb_categories_for_process",
    "load_step_shape",
    "project_edges",
    "resolve_date",
    "resolve_process_label",
    "sample_edge_points_3d",
    "shape_info",
    "svg_document",
    "svg_sha256",
    "validate_axis",
    "validate_page",
]
