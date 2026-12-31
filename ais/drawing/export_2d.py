"""Phase 2b prototype: 2D engineering drawing export with a REAL DXF annotation layer.

Pipeline (single call, pure CPU, no new Python packages)::

    build123d part (or PartSpec dict -> P01 mounting-plate solid)
      -> build123d native projection
           drawing_view()  front / top / right / isometric
           section()       cut on the mid-YZ plane -> drawing_view() projected to XY
      -> sheet layout (A3/A4/A2 landscape; first-angle GB/T or third-angle)
         at 1:1 by default
      -> geometry exported by build123d ``ExportDXF`` (AC1027, ``$INSUNITS=4`` mm)
      -> reopened with ezdxf (MIT) to add the real annotation layer:
           * DIMENSION entities on layer ``DIMENSIONS``:
               - linear: overall length, overall width, thickness, hole inset
               - diameter: smallest hole in the top view
             The measured value is taken from the projected geometry by the
             DIMENSION itself (``get_measurement()``), NOT a hard-coded string.
           * TEXT / MTEXT entities on layer ``TITLE_BLOCK``:
               part number, title, unit ``mm``, scale, projection standard,
               general notes (assembled into a notes block right above the
               native build123d title block)
           * view labels as TEXT on layer ``ANNOTATION`` (ISOMETRIC VIEW,
             SECTION A-A)
           * one real HATCH entity on layer ``HATCH`` covering the section cut
             face: standard ``ANSI31`` metal section pattern (45° lines,
             3.175 mm pitch at scale 1.0, ACI 8), boundary built from the
             projected cut edges (lines / arcs, exact edge paths). Nested
             loops in the cut face are emitted as inner island paths
             (``hatch_style=NORMAL``); a cut that splits into disjoint faces
             yields one EXTERNAL path per face in the same HATCH.
      -> optional SVG (ezdxf SVGBackend) and PDF / PNG
         (ezdxf matplotlib backend; matplotlib is an optional dependency and is
         skipped gracefully with a reason when it is not installed)

Known limitations (MVP, documented honestly):
  * Only the P01 ``mounting_plate`` PartSpec is built from a spec dict here;
    pass any build123d shape via ``part=`` for other geometry.
  * The section hatch covers the cut face boundary only: build123d 0.15.0 has
    no Hatch primitive, so the single ezdxf HATCH is generated from the
    projected ``section()`` edges of the fixed mid-YZ cut plane below.
  * The section plane is fixed to the part's mid-YZ plane (x = bbox centre).
  * Scaled drawings (``scale != 1``) set ``DIMLFAC = 1/scale`` so the DXF
    displays true values; geometric measurements read from the DXF are in
    sheet millimetres (``value_true = measurement / scale``).
  * DXF TEXT/MTEXT are ASCII only in this MVP: the default ``Standard`` style
    points at ``txt`` (no CJK glyphs), so ezdxf silently falls back to
    LiberationSans and a Chinese string renders as tofu boxes. The evaluated
    font options (OFL TTF vs SHX big font) and the recommended path are in
    ``docs/PHASE2B_CJK_FONT_RESEARCH.md`` (the SVG renderer also turns text
    into outline paths, so SVG has no ``<text>`` elements).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date as _date
from pathlib import Path
from typing import Any, Literal

try:  # pragma: no cover - depends on environment
    import build123d as bd

    BUILD123D_AVAILABLE = True
except Exception:  # pragma: no cover
    bd = None  # type: ignore[assignment]
    BUILD123D_AVAILABLE = False

try:  # pragma: no cover - depends on environment
    import ezdxf

    EZDXF_AVAILABLE = True
except Exception:  # pragma: no cover
    ezdxf = None  # type: ignore[assignment]
    EZDXF_AVAILABLE = False


# --------------------------------------------------------------------------- #
# Public constants
# --------------------------------------------------------------------------- #

DXF_VERSION = "AC1027"  # AutoCAD 2013 (research §3.3)
INSUNITS_MM = 4  # DXF $INSUNITS code for millimetres

LAYER_SHEET = "SHEET"
LAYER_VISIBLE = "VISIBLE"
LAYER_HIDDEN = "HIDDEN"
LAYER_SECTION = "SECTION"
LAYER_DIMENSIONS = "DIMENSIONS"
LAYER_TITLE_BLOCK = "TITLE_BLOCK"
LAYER_ANNOTATION = "ANNOTATION"
LAYER_HATCH = "HATCH"

REQUIRED_LAYERS = (
    LAYER_SHEET,
    LAYER_VISIBLE,
    LAYER_HIDDEN,
    LAYER_SECTION,
    LAYER_DIMENSIONS,
    LAYER_TITLE_BLOCK,
    LAYER_ANNOTATION,
    LAYER_HATCH,
)

DIMSTYLE_NAME = "AIS_MM"

# Section hatching: ANSI31 is the standard 45° metal section pattern; with the
# metric DXF header (``$MEASUREMENT=1``) ezdxf's ISO definition gives a 3.175 mm
# line pitch at pattern scale 1.0. ``pattern_angle`` is the extra rotation on
# top of the definition's own 45°. ACI 8 = dark grey thin continuous lines.
HATCH_PATTERN = "ANSI31"
HATCH_PATTERN_SCALE = 1.0
HATCH_PATTERN_ANGLE = 0.0
HATCH_COLOR = 8
HATCH_LINE_WEIGHT = 13  # DXF lineweight code 13 = 0.13 mm

# Sheet geometry constants (landscape page, build123d TechnicalDrawing box).
PAGE_SIZES: dict[str, tuple[float, float]] = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
}
_MARGIN = 5.0  # TechnicalDrawing.margin
_NOMINAL_TEXT_SIZE = 10.0  # TechnicalDrawing(nominal_text_size=10)
_NOTES_HEIGHT = 32.0  # notes / title-information block above the native title block
_DIM_OFFSET = 12.0  # dimension line distance from the measured edge (sheet mm)
_VIEW_LABEL_OFFSET = 6.0  # label baseline below the view bbox (sheet mm)


class DrawingError(RuntimeError):
    """Raised when a drawing cannot be produced as requested."""


class OptionalDependencyError(DrawingError):
    """Raised when a required optional dependency is missing for an explicit request."""


# --------------------------------------------------------------------------- #
# Options / result dataclasses
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DrawingOptions:
    """Caller-facing options for :func:`export_drawing`."""

    part_number: str = "AIS-0001"
    title: str | None = None  # ASCII title; derived from spec when None
    designer: str = "AI Design Studio"
    date: str | None = None  # ISO date string; today when None
    projection: Literal["first", "third"] = "first"  # GB/T first angle default
    scale: float = 1.0  # sheet mm per model mm
    page: str = "A3"
    formats: tuple[str, ...] = ("dxf", "svg", "pdf")
    basename: str = "drawing"
    include_iso: bool = True
    include_section: bool = True
    gap: float = 25.0  # spacing between views on the sheet (mm)


@dataclass
class DrawingResult:
    """What :func:`export_drawing` produced (paths + verified DXF inventory)."""

    out_dir: Path
    files: dict[str, Path] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    dimensions: list[dict[str, Any]] = field(default_factory=list)
    texts: list[dict[str, str]] = field(default_factory=list)
    views: dict[str, dict[str, Any]] = field(default_factory=dict)
    hatches: list[dict[str, Any]] = field(default_factory=list)
    scale: float = 1.0
    projection: str = "first"
    page: str = "A3"
    part_number: str = ""
    title: str = ""
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "out_dir": str(self.out_dir),
            "files": {k: str(v) for k, v in self.files.items()},
            "skipped": dict(self.skipped),
            "dimensions": self.dimensions,
            "texts": self.texts,
            "views": self.views,
            "hatches": self.hatches,
            "scale": self.scale,
            "projection": self.projection,
            "page": self.page,
            "part_number": self.part_number,
            "title": self.title,
            "warnings": list(self.warnings),
        }


# --------------------------------------------------------------------------- #
# PartSpec -> solid (MVP: P01 mounting plate)
# --------------------------------------------------------------------------- #


def build_solid_from_spec(spec: dict[str, Any]):
    """Build a build123d solid from a PartSpec dict.

    Phase 2b MVP supports ``part_type == "mounting_plate"`` (the P01 reference
    part): rectangular plate, 4 corner through-holes, optional corner fillets.
    Geometry mirrors ``tests/parts/scripts/P01.py``.
    """
    if not BUILD123D_AVAILABLE:  # pragma: no cover
        raise OptionalDependencyError("build123d is not importable in this environment")
    if not isinstance(spec, dict):
        raise DrawingError("spec must be a PartSpec dict")
    part_type = str(spec.get("part_type") or "")
    params = {
        str(p.get("name")): float(p.get("value"))
        for p in (spec.get("parameters") or [])
        if isinstance(p, dict) and p.get("name") is not None
    }
    if part_type != "mounting_plate":
        raise DrawingError(
            f"export_2d MVP only builds PartSpec part_type='mounting_plate' (got {part_type!r}); "
            "pass a build123d shape via part= for other geometry"
        )
    required = ("length", "width", "thickness", "hole_d", "hole_inset")
    missing = [k for k in required if k not in params]
    if missing:
        raise DrawingError(f"mounting_plate spec is missing parameter(s): {missing}")

    length = params["length"]
    width = params["width"]
    thickness = params["thickness"]
    hole_d = params["hole_d"]
    inset = params["hole_inset"]
    fillet_r = params.get("corner_r", 0.0)

    with bd.BuildPart() as bp:
        with bd.BuildSketch():
            bd.Rectangle(length, width)
            with bd.Locations(
                (inset - length / 2, inset - width / 2),
                (length - inset - length / 2, inset - width / 2),
                (inset - length / 2, width - inset - width / 2),
                (length - inset - length / 2, width - inset - width / 2),
            ):
                bd.Circle(hole_d / 2, mode=bd.Mode.SUBTRACT)
        bd.extrude(amount=thickness)
        if fillet_r > 0:
            bd.fillet(bp.edges().filter_by(bd.Axis.Z), radius=fillet_r)
    return bp.part


def _default_title(spec: dict[str, Any] | None) -> str:
    """ASCII title for the sheet (CJK strings are not renderable in this MVP)."""
    if spec:
        title = str(spec.get("title") or "").strip()
        if title and title.isascii():
            return title.upper()
        part_type = str(spec.get("part_type") or "").strip()
        if part_type:
            return part_type.replace("_", " ").upper()
    return "PART"


def _scale_label(scale: float) -> str:
    if abs(scale - 1.0) < 1e-9:
        return "1:1"
    if scale < 1.0:
        return f"1:{1.0 / scale:g}"
    return f"{scale:g}:1"


def _projection_label(projection: str) -> str:
    if projection == "third":
        return "THIRD ANGLE (ASME Y14.3)"
    return "FIRST ANGLE (GB/T 14692)"


# --------------------------------------------------------------------------- #
# Geometry helpers (build123d)
# --------------------------------------------------------------------------- #


def _bbox_of_edges(edges: list[Any]) -> tuple[float, float, float, float] | None:
    if not edges:
        return None
    bb = bd.Curve(list(edges)).bounding_box()
    return (float(bb.min.X), float(bb.min.Y), float(bb.max.X), float(bb.max.Y))


def _scale_edges(edges: list[Any], scale: float) -> list[Any]:
    if abs(scale - 1.0) < 1e-12:
        return list(edges)
    return [e.scale(scale) for e in edges]


def _recentre_edges(edges: list[Any]) -> list[Any]:
    """Move a projected view so that its visible bbox is centred on the origin."""
    if not edges:
        return []
    bb = _bbox_of_edges(edges)
    if bb is None:
        return []
    cx = (bb[0] + bb[2]) / 2.0
    cy = (bb[1] + bb[3]) / 2.0
    if abs(cx) < 1e-12 and abs(cy) < 1e-12:
        return list(edges)
    return [bd.Pos(-cx, -cy) * e for e in edges]


def _project_view(part: Any, direction: tuple[float, float, float], up: tuple[float, float, float]):
    """build123d native ``drawing_view`` -> (visible edges, hidden edges)."""
    center = part.bounding_box().center()
    viewpoint = center + bd.Vector(*direction) * 1000.0
    out = part.drawing_view(viewpoint, up, look_at=center)
    return list(out.visible), list(out.hidden)


def _project_section(part: Any):
    """Cut at the part's mid-YZ plane, then project that sketch onto XY.

    ``section()`` returns edges lying in the YZ plane; feeding them directly
    to a 2D exporter raises "Exporting non-planar shape to 2D format", so the
    sketch is passed through ``drawing_view`` along +X first (research §3.1).
    """
    center = part.bounding_box().center()
    try:
        sec = bd.section(part, section_by=bd.Plane.YZ.offset(float(center.X)))
    except Exception as exc:  # pragma: no cover - defensive
        raise DrawingError(f"section() failed on Plane.YZ: {exc}") from exc
    edges = list(sec.edges())
    if not edges:
        return [], []
    sc = sec.bounding_box().center()
    out = sec.drawing_view(sc + bd.Vector(1, 0, 0) * 1000.0, (0, 0, 1), look_at=sc)
    return list(out.visible), list(out.hidden)


def _layout_views(sizes: dict[str, tuple[float, float]], projection: str, gap: float) -> dict[str, tuple[float, float]]:
    """Relative view centres for a first-angle (GB/T) or third-angle layout."""
    pos: dict[str, tuple[float, float]] = {}
    fw, fh = sizes["front"]
    tw, th = sizes["top"]
    rw, rh = sizes["right"]
    pos["front"] = (0.0, 0.0)
    if projection == "third":
        pos["top"] = (0.0, fh / 2.0 + gap + th / 2.0)  # top view above front
        pos["right"] = (fw / 2.0 + gap + rw / 2.0, 0.0)  # right view to the right
    else:  # first angle (GB/T)
        pos["top"] = (0.0, -(fh / 2.0 + gap + th / 2.0))  # top view below front
        pos["right"] = (-(fw / 2.0 + gap + rw / 2.0), 0.0)  # right view to the left

    def _bounds(names):
        xs0 = min(pos[n][0] - sizes[n][0] / 2.0 for n in names)
        ys0 = min(pos[n][1] - sizes[n][1] / 2.0 for n in names)
        xs1 = max(pos[n][0] + sizes[n][0] / 2.0 for n in names)
        ys1 = max(pos[n][1] + sizes[n][1] / 2.0 for n in names)
        return xs0, ys0, xs1, ys1

    gx0, gy0, gx1, gy1 = _bounds(["front", "top", "right"])
    col_x = gx1 + gap
    col_bottom = gy1
    if "iso" in sizes:
        iw, ih = sizes["iso"]
        ix = col_x + iw / 2.0
        iy = gy1 - ih / 2.0  # top aligned with the orthographic group
        pos["iso"] = (ix, iy)
        col_x = ix
        col_bottom = iy - ih / 2.0
    if "section" in sizes:
        sw, sh = sizes["section"]
        pos["section"] = (col_x, col_bottom - gap - sh / 2.0)
    return pos


def _find_smallest_hole(edges: list[Any], bbox: tuple[float, float, float, float]) -> dict[str, Any] | None:
    """Find the smallest cylindrical hole circle in a projected view (top view).

    Corner-fillet circles are tangent to the view bbox boundary, so circles
    touching the bbox edge are skipped; among the rest the smallest radius wins.
    Values come from the projected geometry (sheet millimetres).
    """
    xmin, ymin, xmax, ymax = bbox
    cands: list[tuple[float, float, float]] = []
    for e in edges:
        if e.geom_type != bd.GeomType.CIRCLE:
            continue
        r = float(e.radius)
        c = e.arc_center
        cx, cy = float(c.X), float(c.Y)
        tol = 0.01
        if (
            abs((cx - r) - xmin) < tol
            or abs((cx + r) - xmax) < tol
            or abs((cy - r) - ymin) < tol
            or abs((cy + r) - ymax) < tol
        ):
            continue  # tangent to the view boundary -> fillet, not a hole
        cands.append((r, cx, cy))
    if not cands:
        return None
    # Smallest radius wins (holes are smaller than corner fillets); among ties
    # prefer the right-most, lowest hole so the diameter leader can point right,
    # outside the plate where no other dimension sits.
    min_r = min(c[0] for c in cands)
    same = [c for c in cands if abs(c[0] - min_r) < 1e-6]
    same.sort(key=lambda t: (-t[1], t[2]))
    r, cx, cy = same[0]
    return {"radius": r, "center": (cx, cy), "count": len(cands)}


# --------------------------------------------------------------------------- #
# Section HATCH boundary paths (real ezdxf HATCH entity on layer HATCH)
# --------------------------------------------------------------------------- #

_HATCH_CHAIN_TOL = 1e-3  # sheet mm, endpoint matching tolerance when chaining cut edges
_HATCH_ARC_SAMPLES = 24  # segments per arc/circle when reducing a loop to a polygon


def _xy(point: Any) -> tuple[float, float]:
    return float(point.X), float(point.Y)


def _edge_endpoints_xy(edge: Any) -> tuple[tuple[float, float], tuple[float, float]]:
    return _xy(edge.start_point()), _xy(edge.end_point())


def _edge_point_xy(edge: Any, t: float) -> tuple[float, float]:
    return _xy(edge.position_at(t))


def _chain_section_loops(
    edges: list[Any], *, tol: float = _HATCH_CHAIN_TOL
) -> tuple[list[list[tuple[Any, bool]]], int]:
    """Chain unordered 2-D projected section edges into closed loops.

    Returns ``(loops, open_edges)``. Each loop is a list of ``(edge, reversed)``
    pairs in traversal order. An edge that is closed on its own (a full circle,
    start == end) becomes a one-edge loop. ``open_edges`` counts the edges that
    could not be chained into a closed loop.
    """
    loops: list[list[tuple[Any, bool]]] = []
    pending: list[tuple[Any, tuple[float, float], tuple[float, float]]] = []
    for edge in edges:
        p0, p1 = _edge_endpoints_xy(edge)
        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) <= tol:
            loops.append([(edge, False)])
        else:
            pending.append((edge, p0, p1))

    open_edges = 0
    while pending:
        edge, p0, p1 = pending.pop(0)
        loop: list[tuple[Any, bool]] = [(edge, False)]
        start, cur = p0, p1
        while math.hypot(cur[0] - start[0], cur[1] - start[1]) > tol:
            match: tuple[int, bool] | None = None
            for i, (_e2, a2, b2) in enumerate(pending):
                if math.hypot(b2[0] - cur[0], b2[1] - cur[1]) <= tol:
                    match = (i, True)  # edge end == cur -> traverse reversed: b2 -> a2
                    break
                if math.hypot(a2[0] - cur[0], a2[1] - cur[1]) <= tol:
                    match = (i, False)  # edge start == cur -> traverse forward: a2 -> b2
                    break
            if match is None:
                open_edges += len(loop)  # dead end: not a closed loop
                break
            idx, rev = match
            e2, a2, b2 = pending.pop(idx)
            loop.append((e2, rev))
            cur = a2 if rev else b2
        else:
            loops.append(loop)
    return loops, open_edges


def _loop_polygon(loop: list[tuple[Any, bool]]) -> list[tuple[float, float]]:
    """Reduce a loop to a closed polygon (no repeated closing point)."""
    pts: list[tuple[float, float]] = []
    for edge, rev in loop:
        if edge.geom_type == bd.GeomType.LINE:
            ts = [0.0, 1.0]
        else:
            ts = [i / _HATCH_ARC_SAMPLES for i in range(_HATCH_ARC_SAMPLES + 1)]
        if rev:
            ts = [1.0 - t for t in reversed(ts)]
        seg = [_edge_point_xy(edge, t) for t in ts]
        pts.extend(seg[:-1])  # drop the end point: it is the next edge's start
    return pts


def _polygon_signed_area(points: list[tuple[float, float]]) -> float:
    n = len(points)
    if n < 3:
        return 0.0
    s = 0.0
    for i in range(n):
        x0, y0 = points[i]
        x1, y1 = points[(i + 1) % n]
        s += x0 * y1 - x1 * y0
    return 0.5 * s


def _polygon_centroid(points: list[tuple[float, float]]) -> tuple[float, float]:
    n = len(points)
    a = _polygon_signed_area(points)
    if n == 0:
        return (0.0, 0.0)
    if abs(a) < 1e-12:
        return (sum(p[0] for p in points) / n, sum(p[1] for p in points) / n)
    cx = cy = 0.0
    for i in range(n):
        x0, y0 = points[i]
        x1, y1 = points[(i + 1) % n]
        cross = x0 * y1 - x1 * y0
        cx += (x0 + x1) * cross
        cy += (y0 + y1) * cross
    return (cx / (6.0 * a), cy / (6.0 * a))


def _point_in_polygon(point: tuple[float, float], polygon: list[tuple[float, float]]) -> bool:
    x, y = point
    inside = False
    n = len(polygon)
    for i in range(n):
        x0, y0 = polygon[i]
        x1, y1 = polygon[(i + 1) % n]
        if (y0 > y) != (y1 > y):
            x_cross = x0 + (y - y0) * (x1 - x0) / (y1 - y0)
            if x_cross > x:
                inside = not inside
    return inside


def _add_hatch_loop_path(hatch: Any, loop: list[tuple[Any, bool]], flags: int) -> None:
    """Append one closed boundary path to a HATCH (exact edges, or polyline fallback)."""
    exact = all(edge.geom_type in (bd.GeomType.LINE, bd.GeomType.CIRCLE) for edge, _ in loop)
    if not exact:
        # Ellipse / spline cut edges: flatten the loop into a closed polyline path.
        hatch.paths.add_polyline_path(_loop_polygon(loop), is_closed=True, flags=flags)
        return
    path = hatch.paths.add_edge_path(flags=flags)
    for edge, rev in loop:
        if edge.geom_type == bd.GeomType.LINE:
            p0, p1 = _edge_endpoints_xy(edge)
            path.add_line(p1 if rev else p0, p0 if rev else p1)
            continue
        # Circular edge: a full circle or an arc segment.
        cx, cy = _xy(edge.arc_center)
        r = float(edge.radius)
        p0, p1 = _edge_endpoints_xy(edge)
        if math.hypot(p1[0] - p0[0], p1[1] - p0[1]) <= _HATCH_CHAIN_TOL:
            # Full circle: DXF arc edges cannot span 360°, so use two half arcs.
            path.add_arc((cx, cy), r, 0.0, 180.0, ccw=True)
            path.add_arc((cx, cy), r, 180.0, 360.0, ccw=True)
            continue
        a0 = math.degrees(math.atan2(p0[1] - cy, p0[0] - cx)) % 360.0
        a1 = math.degrees(math.atan2(p1[1] - cy, p1[0] - cx)) % 360.0
        mid = _edge_point_xy(edge, 0.5)
        am = math.degrees(math.atan2(mid[1] - cy, mid[0] - cx)) % 360.0
        ccw = ((am - a0) % 360.0) <= ((a1 - a0) % 360.0) + 1e-6
        if rev:
            a0, a1 = a1, a0
            ccw = not ccw
        if ccw:
            sweep = (a1 - a0) % 360.0
            path.add_arc((cx, cy), r, a0, a0 + sweep, ccw=True)
        else:
            sweep = (a0 - a1) % 360.0
            path.add_arc((cx, cy), r, a1, a1 + sweep, ccw=False)


def _add_section_hatch(
    msp: Any,
    section_edges: list[Any],
    *,
    warnings: list[str] | None = None,
) -> dict[str, Any] | None:
    """Add one real DXF HATCH entity covering the section cut face(s).

    Boundary loops come from the projected section edges. A loop nested inside
    another loop is an island (cavity in the cut face) and gets a DEFAULT inner
    path; every outer loop gets an EXTERNAL path. ``hatch_style = NORMAL`` (0)
    makes CAD viewers treat the inner loops as unhatched holes (even-odd rule).
    """
    from ezdxf.lldxf.const import (
        BOUNDARY_PATH_DEFAULT,
        BOUNDARY_PATH_EXTERNAL,
        HATCH_STYLE_NORMAL,
    )

    if not section_edges:
        return None
    loops, open_edges = _chain_section_loops(section_edges)
    if open_edges and warnings is not None:
        warnings.append(
            f"section hatch: {open_edges} cut edge(s) did not close into a loop; "
            "only closed loops are hatched"
        )
    if not loops:
        if warnings is not None:
            warnings.append("section hatch skipped: no closed boundary loop found")
        return None

    polygons = [_loop_polygon(loop) for loop in loops]
    areas = [abs(_polygon_signed_area(poly)) for poly in polygons]
    centroids = [_polygon_centroid(poly) for poly in polygons]
    is_island = [
        any(
            j != i and areas[j] > areas[i] + 1e-9 and _point_in_polygon(centroids[i], polygons[j])
            for j in range(len(loops))
        )
        for i in range(len(loops))
    ]

    hatch = msp.add_hatch(color=HATCH_COLOR, dxfattribs={"layer": LAYER_HATCH})
    hatch.set_pattern_fill(
        HATCH_PATTERN,
        color=HATCH_COLOR,
        angle=HATCH_PATTERN_ANGLE,
        scale=HATCH_PATTERN_SCALE,
        style=HATCH_STYLE_NORMAL,
    )
    hatch.dxf.pattern_double = 0
    for loop, island in zip(loops, is_island):
        flags = BOUNDARY_PATH_DEFAULT if island else BOUNDARY_PATH_EXTERNAL
        _add_hatch_loop_path(hatch, loop, flags)

    net_area = sum(-a if island else a for a, island in zip(areas, is_island))
    return {
        "layer": LAYER_HATCH,
        "pattern_name": HATCH_PATTERN,
        "pattern_scale": float(HATCH_PATTERN_SCALE),
        "pattern_angle": float(HATCH_PATTERN_ANGLE),
        "paths": len(loops),
        "islands": sum(1 for island in is_island if island),
        "area_sheet_mm2": round(net_area, 4),
    }


# --------------------------------------------------------------------------- #
# ezdxf annotation layer (real DIMENSION / TEXT / MTEXT entities)
# --------------------------------------------------------------------------- #


def _dim_text(block: Any) -> str:
    """Text rendered inside a DIMENSION geometry block (%%c -> Ø)."""
    if block is None:
        return ""
    out = []
    for e in block:
        if e.dxftype() == "MTEXT":
            out.append(str(e.plain_text()))
        elif e.dxftype() == "TEXT":
            out.append(str(e.dxf.text))
    txt = " ".join(out)
    return txt.replace("%%c", "Ø").replace("%%C", "Ø")


def _add_linear_dim(
    doc: Any,
    msp: Any,
    dims: list[dict[str, Any]],
    *,
    name: str,
    p1: tuple[float, float],
    p2: tuple[float, float],
    base: tuple[float, float],
    angle: float,
    scale: float,
) -> None:
    override: dict[str, Any] = {"dimdec": 2, "dimlfac": 1.0 / scale}
    # Very short dimensions (e.g. the 8 mm plate thickness) cannot fit arrows
    # and text between the extension lines: move the text beside the dimension
    # line (DIMTMOVE=2) so it stays readable.
    span = abs(p2[0] - p1[0]) if abs(angle) < 1e-9 else abs(p2[1] - p1[1])
    location = None
    if span < 9.0:
        override["dimtmove"] = 2
        if abs(angle - 90.0) < 1e-9:
            sign = 1.0 if base[0] >= p1[0] else -1.0
            location = (base[0] + sign * 6.0, (p1[1] + p2[1]) / 2.0)
        else:
            sign = 1.0 if base[1] >= p1[1] else -1.0
            location = ((p1[0] + p2[0]) / 2.0, base[1] + sign * 5.0)
    dim = msp.add_linear_dim(
        base=base,
        p1=p1,
        p2=p2,
        angle=angle,
        location=location,
        text_rotation=0.0 if location is not None else None,
        dimstyle=DIMSTYLE_NAME,
        override=override,
        dxfattribs={"layer": LAYER_DIMENSIONS},
    )
    dim.render()
    ent = dim.dimension
    meas = float(ent.get_measurement())
    blk = doc.blocks.get(ent.dxf.geometry) if ent.dxf.hasattr("geometry") else None
    dims.append(
        {
            "name": name,
            "kind": "linear",
            "dimtype": int(ent.dxf.dimtype) & 7,
            "layer": ent.dxf.layer,
            "measurement": round(meas, 4),
            "value_true": round(meas / scale, 4),
            "text": _dim_text(blk),
        }
    )


def _add_title_block(
    msp: Any,
    box: tuple[float, float, float, float],
    *,
    part_number: str,
    title: str,
    scale_label: str,
    projection_label: str,
) -> None:
    """Draw the notes / title-information block (lines + real TEXT / MTEXT)."""
    x0, y0, x1, y1 = box
    attribs = {"layer": LAYER_TITLE_BLOCK}
    row_notes = y1 - 11.0
    row_mid = y1 - 22.0

    # Frame + row dividers
    for a, b in (
        ((x0, y0), (x1, y0)),
        ((x1, y0), (x1, y1)),
        ((x1, y1), (x0, y1)),
        ((x0, y1), (x0, y0)),
        ((x0, row_notes), (x1, row_notes)),
        ((x0, row_mid), (x1, row_mid)),
    ):
        msp.add_line(a, b, dxfattribs=attribs)

    # Top row: general notes as MTEXT
    notes = (
        "NOTES:\\P"
        "1. ALL DIMENSIONS ARE IN MILLIMETRES.  "
        "2. GENERAL TOLERANCE: ISO 2768-m.  "
        "3. DO NOT SCALE DRAWING."
    )
    mt = msp.add_mtext(notes, dxfattribs={"layer": LAYER_TITLE_BLOCK, "char_height": 2.2})
    mt.set_location((x0 + 3.0, y1 - 2.0), attachment_point=1)  # TOP_LEFT

    # Middle row: part number + title
    y_text_mid = (row_notes + row_mid) / 2.0 - 1.3
    sep_mid = x0 + 78.0
    msp.add_line((sep_mid, row_notes), (sep_mid, row_mid), dxfattribs=attribs)
    t_part = msp.add_text(f"PART NO: {part_number}", height=3.5, dxfattribs={"layer": LAYER_TITLE_BLOCK})
    t_part.set_placement((x0 + 3.0, y_text_mid))
    t_title = msp.add_text(f"TITLE: {title}", height=3.5, dxfattribs={"layer": LAYER_TITLE_BLOCK})
    t_title.set_placement((sep_mid + 3.0, y_text_mid))

    # Bottom row: unit / scale / projection standard
    y_text_bot = (row_mid + y0) / 2.0 - 1.2
    sep_b1 = x0 + 36.0
    sep_b2 = x0 + 80.0
    msp.add_line((sep_b1, row_mid), (sep_b1, y0), dxfattribs=attribs)
    msp.add_line((sep_b2, row_mid), (sep_b2, y0), dxfattribs=attribs)
    t_unit = msp.add_text("UNIT: mm", height=3.0, dxfattribs={"layer": LAYER_TITLE_BLOCK})
    t_unit.set_placement((x0 + 3.0, y_text_bot))
    t_scale = msp.add_text(f"SCALE: {scale_label}", height=3.0, dxfattribs={"layer": LAYER_TITLE_BLOCK})
    t_scale.set_placement((sep_b1 + 3.0, y_text_bot))
    t_proj = msp.add_text(f"PROJECTION: {projection_label}", height=3.0, dxfattribs={"layer": LAYER_TITLE_BLOCK})
    t_proj.set_placement((sep_b2 + 3.0, y_text_bot))


def _add_view_labels(msp: Any, views_final: dict[str, dict[str, Any]]) -> None:
    from ezdxf.enums import TextEntityAlignment

    for name, label in (("iso", "ISOMETRIC VIEW"), ("section", "SECTION A-A")):
        if name not in views_final:
            continue
        x0, y0, x1, _y1 = views_final[name]["bbox"]
        t = msp.add_text(label, height=3.0, dxfattribs={"layer": LAYER_ANNOTATION})
        t.set_placement(((x0 + x1) / 2.0, y0 - _VIEW_LABEL_OFFSET), align=TextEntityAlignment.MIDDLE_CENTER)


def _annotate_dxf(
    dxf_path: Path,
    views_final: dict[str, dict[str, Any]],
    *,
    geom: dict[str, Any],
    part_number: str,
    title: str,
    scale: float,
    projection_label: str,
    scale_label: str,
    section_edges: list[Any] | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    doc = ezdxf.readfile(str(dxf_path))
    msp = doc.modelspace()
    warnings: list[str] = []

    # Metric header first: the ISO ANSI31 pattern definition (3.175 mm pitch)
    # is selected from $MEASUREMENT when the hatch pattern is created below.
    doc.header["$INSUNITS"] = INSUNITS_MM
    doc.header["$MEASUREMENT"] = 1  # metric

    for lname, color in (
        (LAYER_DIMENSIONS, 1),
        (LAYER_TITLE_BLOCK, 7),
        (LAYER_ANNOTATION, 7),
        (LAYER_HATCH, HATCH_COLOR),
    ):
        if lname not in doc.layers:
            doc.layers.add(lname, color=color)
    doc.layers.get(LAYER_HATCH).dxf.lineweight = HATCH_LINE_WEIGHT

    dim_attribs = {
        "dimtxt": 3.5,  # text height
        "dimasz": 2.5,  # arrow size
        "dimexo": 1.5,  # extension line offset from geometry
        "dimexe": 1.5,  # extension beyond dimension line
        "dimgap": 1.0,
        "dimtad": 1,  # text above dimension line
        "dimdec": 2,
        "dimlunit": 2,  # decimal
        "dimlfac": 1.0 / scale,  # display true value on scaled sheets
        "dimtxsty": "Standard",
        "dimclrd": 0,
        "dimclre": 0,
        "dimclrt": 0,
        "dimdle": 1.0,
        "dimdli": 3.8,
    }
    doc.dimstyles.add(DIMSTYLE_NAME, dxfattribs=dim_attribs)

    dims: list[dict[str, Any]] = []
    tb = views_final["top"]["bbox"]
    fb = views_final["front"]["bbox"]

    # 1) overall length - top view, below the view
    _add_linear_dim(
        doc, msp, dims, name="length",
        p1=(tb[0], tb[1]), p2=(tb[2], tb[1]),
        base=((tb[0] + tb[2]) / 2.0, tb[1] - _DIM_OFFSET), angle=0.0, scale=scale,
    )
    # 2) overall width - top view, left of the view
    _add_linear_dim(
        doc, msp, dims, name="width",
        p1=(tb[0], tb[1]), p2=(tb[0], tb[3]),
        base=(tb[0] - _DIM_OFFSET, (tb[1] + tb[3]) / 2.0), angle=90.0, scale=scale,
    )
    # 3) thickness - front view, right of the view
    _add_linear_dim(
        doc, msp, dims, name="thickness",
        p1=(fb[2], fb[1]), p2=(fb[2], fb[3]),
        base=(fb[2] + _DIM_OFFSET, (fb[1] + fb[3]) / 2.0), angle=90.0, scale=scale,
    )
    # 4) hole diameter + 5) hole inset (distance from the plate edge to the hole axis)
    hole = views_final["top"].get("hole")
    if hole:
        hx, hy = hole["center"]
        r = hole["radius"]
        # Leader points to the right of the top view, outside the plate, where
        # no other dimension sits (text location override + DIMTMOVE=1 leader).
        dim = msp.add_diameter_dim(
            center=(hx, hy), radius=r, angle=0.0,
            location=(tb[2] + 10.0, hy),
            dimstyle=DIMSTYLE_NAME,
            override={"dimdec": 2, "dimlfac": 1.0 / scale, "dimtmove": 1},
            dxfattribs={"layer": LAYER_DIMENSIONS},
        )
        dim.render()
        ent = dim.dimension
        meas = float(ent.get_measurement())
        blk = doc.blocks.get(ent.dxf.geometry) if ent.dxf.hasattr("geometry") else None
        dims.append(
            {
                "name": "hole_diameter",
                "kind": "diameter",
                "dimtype": int(ent.dxf.dimtype) & 7,
                "layer": ent.dxf.layer,
                "measurement": round(meas, 4),
                "value_true": round(meas / scale, 4),
                "text": _dim_text(blk),
            }
        )
        # 5) hole inset: distance from the NEARER vertical plate edge to the hole axis
        if (hx - tb[0]) <= (tb[2] - hx):
            ip1, ip2 = (tb[0], tb[3]), (hx, tb[3])
        else:
            ip1, ip2 = (hx, tb[3]), (tb[2], tb[3])
        _add_linear_dim(
            doc, msp, dims, name="hole_inset",
            p1=ip1, p2=ip2,
            base=((ip1[0] + ip2[0]) / 2.0, tb[3] + _DIM_OFFSET), angle=0.0, scale=scale,
        )
    else:
        warnings.append("no hole circle detected in the top view -> diameter/inset dims skipped")

    _add_title_block(
        msp, geom["notes_box"],
        part_number=part_number, title=title,
        scale_label=scale_label, projection_label=projection_label,
    )
    _add_view_labels(msp, views_final)
    _add_section_hatch(msp, section_edges or [], warnings=warnings)

    doc.header["$INSUNITS"] = INSUNITS_MM
    doc.header["$MEASUREMENT"] = 1  # metric
    doc.saveas(str(dxf_path))
    return dims, warnings


# --------------------------------------------------------------------------- #
# Optional render backends (DXF -> SVG / PDF / PNG via ezdxf.addons.drawing)
# --------------------------------------------------------------------------- #


def _render_svg(dxf_path: Path, svg_path: Path, page_wh: tuple[float, float]) -> None:
    from ezdxf.addons.drawing import Frontend, RenderContext, config, layout
    from ezdxf.addons.drawing.svg import SVGBackend

    doc = ezdxf.readfile(str(dxf_path))
    cfg = config.Configuration(
        background_policy=config.BackgroundPolicy.WHITE,
        color_policy=config.ColorPolicy.BLACK,
    )
    backend = SVGBackend()
    Frontend(RenderContext(doc), backend, config=cfg).draw_layout(doc.modelspace(), finalize=True)
    svg = backend.get_string(layout.Page(page_wh[0], page_wh[1], layout.Units.mm))
    svg_path.write_text(svg, encoding="utf-8")


def _render_matplotlib(dxf_path: Path, out_dir: Path, basename: str, page_wh: tuple[float, float], want_pdf: bool, want_png: bool) -> dict[str, Path]:
    """Render the final DXF with the ezdxf matplotlib backend (optional dependency)."""
    import matplotlib

    if "matplotlib.pyplot" not in sys.modules:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.addons.drawing import Frontend, RenderContext, config
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend

    doc = ezdxf.readfile(str(dxf_path))
    cfg = config.Configuration(
        background_policy=config.BackgroundPolicy.WHITE,
        color_policy=config.ColorPolicy.BLACK,
    )
    fig = plt.figure(figsize=(page_wh[0] / 25.4, page_wh[1] / 25.4))
    ax = fig.add_axes((0, 0, 1, 1))
    try:
        Frontend(RenderContext(doc), MatplotlibBackend(ax), config=cfg).draw_layout(doc.modelspace(), finalize=True)
        produced: dict[str, Path] = {}
        if want_pdf:
            pdf_path = out_dir / f"{basename}.pdf"
            fig.savefig(str(pdf_path), format="pdf")
            produced["pdf"] = pdf_path
        if want_png:
            png_path = out_dir / f"{basename}.png"
            fig.savefig(str(png_path), format="png", dpi=150)
            produced["png"] = png_path
        return produced
    finally:
        plt.close(fig)


# --------------------------------------------------------------------------- #
# DXF read-back summary (what actually landed in the file)
# --------------------------------------------------------------------------- #


def summarize_dxf(path: str | Path) -> dict[str, Any]:
    """Read a DXF with ezdxf and report its header, layers, DIMENSIONs, TEXTs and HATCHes."""
    if not EZDXF_AVAILABLE:  # pragma: no cover
        raise OptionalDependencyError("ezdxf is not importable in this environment")
    from ezdxf import path as dxfpath
    from ezdxf.lldxf.const import BOUNDARY_PATH_EXTERNAL, BOUNDARY_PATH_OUTERMOST

    doc = ezdxf.readfile(str(path))
    msp = doc.modelspace()
    counts = Counter(e.dxftype() for e in msp)
    dims = []
    for e in msp.query("DIMENSION"):
        meas = float(e.get_measurement())
        blk_name = e.dxf.get("geometry") if e.dxf.hasattr("geometry") else None
        blk = doc.blocks.get(blk_name) if blk_name else None
        dims.append(
            {
                "dimtype": int(e.dxf.dimtype) & 7,
                "layer": str(e.dxf.layer),
                "measurement": round(meas, 4),
                "text": _dim_text(blk),
                "style": str(e.dxf.get("dimstyle", "")),
            }
        )
    texts = []
    for e in msp.query("TEXT MTEXT"):
        texts.append(
            {
                "type": e.dxftype(),
                "layer": str(e.dxf.layer),
                "text": str(e.dxf.text) if e.dxftype() == "TEXT" else str(e.plain_text()),
            }
        )
    hatches = []
    for h in msp.query("HATCH"):
        path_flags: list[int] = []
        bbox = [math.inf, math.inf, -math.inf, -math.inf]
        net_area = 0.0
        for bp in h.paths:
            flags = int(bp.path_type_flags)
            path_flags.append(flags)
            boundary = dxfpath.from_hatch_boundary_path(bp)
            pts = list(boundary.flattening(0.01))
            if len(pts) < 2:
                continue
            xs = [float(v.x) for v in pts]
            ys = [float(v.y) for v in pts]
            bbox = [
                min(bbox[0], min(xs)),
                min(bbox[1], min(ys)),
                max(bbox[2], max(xs)),
                max(bbox[3], max(ys)),
            ]
            area = abs(_polygon_signed_area(list(zip(xs, ys))))
            if flags & (BOUNDARY_PATH_EXTERNAL | BOUNDARY_PATH_OUTERMOST):
                net_area += area
            else:
                net_area -= area  # island / cavity loop
        hatches.append(
            {
                "layer": str(h.dxf.layer),
                "pattern_name": str(h.dxf.pattern_name),
                "pattern_scale": round(float(h.dxf.get("pattern_scale", 1.0)), 6),
                "pattern_angle": round(float(h.dxf.get("pattern_angle", 0.0)), 6),
                "pattern_lines": len(h.pattern.lines) if h.pattern is not None else 0,
                "hatch_style": int(h.dxf.get("hatch_style", 0)),
                "color": int(h.dxf.get("color", 256)),
                "solid_fill": bool(int(h.dxf.get("solid_fill", 0))),
                "path_count": len(path_flags),
                "path_flags": path_flags,
                "bbox": [round(v, 3) for v in bbox],
                "area": round(net_area, 4),
            }
        )
    return {
        "dxfversion": str(doc.dxfversion),
        "insunits": doc.header.get("$INSUNITS"),
        "layers": sorted(str(layer.dxf.name) for layer in doc.layers),
        "layer_entity_counts": dict(Counter(str(e.dxf.layer) for e in msp)),
        "entity_counts": dict(counts),
        "dimensions": dims,
        "texts": texts,
        "hatches": hatches,
    }


# --------------------------------------------------------------------------- #
# Main entry point
# --------------------------------------------------------------------------- #


def export_drawing(
    part: Any | None = None,
    spec: dict[str, Any] | None = None,
    *,
    out_dir: str | Path,
    options: DrawingOptions | None = None,
) -> DrawingResult:
    """Export a 2D engineering drawing (DXF + SVG + optional PDF/PNG) for a part.

    Args:
        part: build123d shape (Part/Solid/Compound). When omitted, ``spec`` is
            used to build the P01 mounting plate solid.
        spec: PartSpec dict (also used to derive the default ASCII title).
        out_dir: output directory (created if missing).
        options: :class:`DrawingOptions`; defaults to A3, first-angle, 1:1.
    """
    if not BUILD123D_AVAILABLE:  # pragma: no cover
        raise OptionalDependencyError("build123d is not importable in this environment")
    if not EZDXF_AVAILABLE:  # pragma: no cover
        raise OptionalDependencyError("ezdxf is not importable in this environment")
    opts = options or DrawingOptions()

    # ---- validate options -------------------------------------------------
    if opts.projection not in ("first", "third"):
        raise DrawingError(f"projection must be 'first' or 'third', got {opts.projection!r}")
    if opts.page not in PAGE_SIZES:
        raise DrawingError(f"unsupported page {opts.page!r}; expected one of {sorted(PAGE_SIZES)}")
    if opts.scale <= 0:
        raise DrawingError("scale must be > 0")
    known = {"dxf", "svg", "pdf", "png"}
    formats = tuple(dict.fromkeys(str(f).lower() for f in opts.formats))
    unknown = [f for f in formats if f not in known]
    if unknown:
        raise DrawingError(f"unsupported format(s): {unknown}; known: {sorted(known)}")
    if "dxf" not in formats:
        raise DrawingError("'dxf' is required in formats: SVG/PDF/PNG are rendered from the DXF")
    if part is None and spec is None:
        raise DrawingError("export_drawing needs either part=<build123d shape> or spec=<PartSpec dict>")
    if part is None:
        part = build_solid_from_spec(spec)  # type: ignore[arg-type]

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    warnings: list[str] = []

    title = (opts.title or _default_title(spec)).strip() or "PART"
    if not title.isascii():
        warnings.append("non-ASCII title replaced because the MVP renderer has no CJK glyphs")
        title = _default_title(spec)
    if opts.date:
        try:
            design_date = _date.fromisoformat(opts.date)
        except ValueError as exc:
            raise DrawingError(f"invalid date {opts.date!r}; expected ISO YYYY-MM-DD") from exc
    else:
        design_date = _date.today()

    scale = float(opts.scale)
    gap = float(opts.gap)

    # ---- native build123d projections -------------------------------------
    raw: dict[str, dict[str, list[Any]]] = {}
    for name, direction, up in (
        ("front", (0, -1, 0), (0, 0, 1)),
        ("top", (0, 0, 1), (0, 1, 0)),
        ("right", (1, 0, 0), (0, 0, 1)),
    ):
        vis, hid = _project_view(part, direction, up)
        raw[name] = {"vis": vis, "hid": hid}
    if opts.include_iso:
        vis, hid = _project_view(part, (1, -1, 1), (0, 0, 1))
        raw["iso"] = {"vis": vis, "hid": hid}
    if opts.include_section:
        vis, hid = _project_section(part)
        raw["section"] = {"vis": vis, "hid": hid}

    # scale -> recentre on origin -> measure view size from the visible bbox
    centred: dict[str, dict[str, list[Any]]] = {}
    sizes: dict[str, tuple[float, float]] = {}
    for name, data in raw.items():
        vis = _recentre_edges(_scale_edges(data["vis"], scale))
        hid = _recentre_edges(_scale_edges(data["hid"], scale))
        centred[name] = {"vis": vis, "hid": hid}
        bb = _bbox_of_edges(vis)
        if bb is None:
            raise DrawingError(f"view {name!r} produced no visible edges for this part")
        sizes[name] = (bb[2] - bb[0], bb[3] - bb[1])

    # ---- sheet geometry ----------------------------------------------------
    page_w, page_h = PAGE_SIZES[opts.page]
    frame_w = page_w - 2 * _MARGIN - 2 * _NOMINAL_TEXT_SIZE
    frame_h = 2 * frame_w / 3.0
    # build123d TechnicalDrawing's built-in title block occupies the right half
    # of the bottom quarter of the frame: x in [0, frame_w/2], y in [-frame_h/2, -frame_h/4].
    tb_top = -frame_h / 4.0
    notes_box = (2.0, tb_top + 2.0, frame_w / 2.0 - 2.0, tb_top + 2.0 + _NOTES_HEIGHT)
    band_x0, band_x1 = -frame_w / 2.0 + 6.0, frame_w / 2.0 - 6.0
    band_y0, band_y1 = notes_box[3] + 6.0, frame_h / 2.0 - 6.0  # avoid the notes block

    rel = _layout_views(sizes, opts.projection, gap)
    rx0 = min(rel[n][0] - sizes[n][0] / 2.0 for n in rel)
    rx1 = max(rel[n][0] + sizes[n][0] / 2.0 for n in rel)
    ry0 = min(rel[n][1] - sizes[n][1] / 2.0 for n in rel)
    ry1 = max(rel[n][1] + sizes[n][1] / 2.0 for n in rel)
    content_w, content_h = rx1 - rx0, ry1 - ry0
    if content_w > (band_x1 - band_x0) or content_h > (band_y1 - band_y0):
        raise DrawingError(
            f"views need {content_w:.1f} x {content_h:.1f} mm but page {opts.page} leaves "
            f"{band_x1 - band_x0:.1f} x {band_y1 - band_y0:.1f} mm; use a larger page or a smaller scale"
        )
    tx = (band_x0 + band_x1) / 2.0 - (rx0 + rx1) / 2.0
    ty = (band_y0 + band_y1) / 2.0 - (ry0 + ry1) / 2.0

    # ---- place geometry on the sheet --------------------------------------
    placed: dict[str, dict[str, list[Any]]] = {}
    views_final: dict[str, dict[str, Any]] = {}
    for name, data in centred.items():
        cx, cy = rel[name][0] + tx, rel[name][1] + ty
        vis = [bd.Pos(cx, cy) * e for e in data["vis"]]
        hid = [bd.Pos(cx, cy) * e for e in data["hid"]]
        placed[name] = {"vis": vis, "hid": hid, "center": (cx, cy)}
        bb = _bbox_of_edges(vis)
        assert bb is not None
        views_final[name] = {"bbox": [round(v, 3) for v in bb], "center": [round(cx, 3), round(cy, 3)]}
    hole = _find_smallest_hole(placed["top"]["vis"], _bbox_of_edges(placed["top"]["vis"]))  # type: ignore[arg-type]
    if hole:
        views_final["top"]["hole"] = {"center": [round(hole["center"][0], 3), round(hole["center"][1], 3)], "radius": round(hole["radius"], 3), "count": hole["count"]}
    # sanity: views must not overlap each other after placement
    names = list(views_final)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            a, b = views_final[names[i]]["bbox"], views_final[names[j]]["bbox"]
            ox = min(a[2], b[2]) - max(a[0], b[0])
            oy = min(a[3], b[3]) - max(a[1], b[1])
            if ox > 1e-6 and oy > 1e-6:
                warnings.append(f"views {names[i]} and {names[j]} overlap on the sheet")

    # ---- native sheet frame + title block (build123d TechnicalDrawing) -----
    td_scale = scale if scale >= 1.0 else 1.0 / scale
    if abs(td_scale - round(td_scale)) < 1e-9:
        td_scale = int(round(td_scale))
    if scale > 1.0:
        warnings.append(
            f"scale {_scale_label(scale)}: TechnicalDrawing prints '1:{td_scale}' in its built-in "
            "title block; the TITLE_BLOCK layer TEXT shows the correct scale"
        )
    sheet = bd.TechnicalDrawing(
        designed_by=opts.designer,
        design_date=design_date,
        page_size=bd.PageSize[opts.page],
        title=title,
        sub_title="Unit: mm",
        drawing_number=opts.part_number,
        sheet_number=1,
        drawing_scale=td_scale,
        nominal_text_size=_NOMINAL_TEXT_SIZE,
        line_width=0.25,
    )

    # ---- DXF geometry (build123d ExportDXF, AC1027 / mm) -------------------
    dxf_path = out / f"{opts.basename}.dxf"
    exporter = bd.ExportDXF(version=DXF_VERSION, unit=bd.Unit.MM, line_weight=0.25)
    exporter.add_layer(LAYER_SHEET, color="black", line_weight=0.25)
    exporter.add_layer(LAYER_VISIBLE, color="black", line_weight=0.35)
    exporter.add_layer(LAYER_HIDDEN, color="gray", line_type=bd.LineType.DASHED, line_weight=0.18)
    exporter.add_layer(LAYER_SECTION, color="blue", line_weight=0.35)
    exporter.add_shape(sheet, layer=LAYER_SHEET)

    visible_edges = []
    hidden_edges = []
    for name, data in placed.items():
        if name == "section":
            continue
        visible_edges.extend(data["vis"])
        hidden_edges.extend(data["hid"])
    if visible_edges:
        exporter.add_shape(bd.ShapeList(visible_edges), layer=LAYER_VISIBLE)
    if hidden_edges:
        exporter.add_shape(bd.ShapeList(hidden_edges), layer=LAYER_HIDDEN)
    if "section" in placed and placed["section"]["vis"]:
        exporter.add_shape(bd.ShapeList(placed["section"]["vis"]), layer=LAYER_SECTION)
    exporter.write(str(dxf_path))

    # ---- real ezdxf annotation layer: DIMENSION + TEXT / MTEXT -------------
    dims, ann_warnings = _annotate_dxf(
        dxf_path,
        views_final,
        geom={"notes_box": notes_box},
        part_number=opts.part_number,
        title=title,
        scale=scale,
        projection_label=_projection_label(opts.projection),
        scale_label=_scale_label(scale),
        section_edges=placed.get("section", {}).get("vis"),
    )
    warnings.extend(ann_warnings)

    # ---- read back what actually landed in the DXF -------------------------
    summary = summarize_dxf(dxf_path)

    result = DrawingResult(
        out_dir=out,
        files={"dxf": dxf_path},
        dimensions=dims,
        texts=summary["texts"],
        views=views_final,
        hatches=summary["hatches"],
        scale=scale,
        projection=opts.projection,
        page=opts.page,
        part_number=opts.part_number,
        title=title,
        warnings=warnings,
    )

    # ---- optional renders --------------------------------------------------
    if "svg" in formats:
        svg_path = out / f"{opts.basename}.svg"
        try:
            _render_svg(dxf_path, svg_path, (page_w, page_h))
            result.files["svg"] = svg_path
        except Exception as exc:  # pragma: no cover - backend specific
            result.skipped["svg"] = f"SVG render failed: {exc}"

    want_pdf = "pdf" in formats
    want_png = "png" in formats
    if want_pdf or want_png:
        try:
            import matplotlib  # noqa: F401
        except Exception:
            reason = "matplotlib is not installed (optional dependency for PDF/PNG)"
            if want_pdf:
                result.skipped["pdf"] = reason
            if want_png:
                result.skipped["png"] = reason
        else:
            try:
                produced = _render_matplotlib(
                    dxf_path, out, opts.basename, (page_w, page_h), want_pdf=want_pdf, want_png=want_png
                )
                result.files.update(produced)
            except Exception as exc:  # pragma: no cover - backend specific
                reason = f"matplotlib render failed: {exc}"
                if want_pdf:
                    result.skipped["pdf"] = reason
                if want_png:
                    result.skipped["png"] = reason

    return result


# --------------------------------------------------------------------------- #
# CLI: python -m ais.drawing.export_2d --spec tests/parts/P01.json --out DIR
# --------------------------------------------------------------------------- #


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a 2D engineering drawing (DXF/SVG/PDF) for P01.")
    parser.add_argument("--spec", default="tests/parts/P01.json", help="PartSpec JSON path")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--part-number", default="AIS-P01")
    parser.add_argument("--title", default=None)
    parser.add_argument("--projection", choices=("first", "third"), default="first")
    parser.add_argument("--scale", type=float, default=1.0)
    parser.add_argument("--page", choices=sorted(PAGE_SIZES), default="A3")
    parser.add_argument("--formats", default="dxf,svg,pdf,png")
    parser.add_argument("--basename", default="drawing")
    args = parser.parse_args(argv)

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    opts = DrawingOptions(
        part_number=args.part_number,
        title=args.title,
        projection=args.projection,
        scale=args.scale,
        page=args.page,
        formats=tuple(f.strip() for f in args.formats.split(",") if f.strip()),
        basename=args.basename,
    )
    res = export_drawing(spec=spec, out_dir=args.out, options=opts)
    print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
