"""Phase 3 第一棒：自动二维工程图 SVG（真实 B-rep 投影三视图 + 自动尺寸标注 + 标题栏）。

零假渲染、零假数值：
  * 三视图（正视 Front / 俯视 Top / 右视 Right，可选等轴测 Isometric）全部由真实
    STEP B-rep 经 ``build123d.drawing_view``（OCCT HLRBRep 消隐）投影得到真实
    visible / hidden 边线，再离散成 SVG 路径；不是手写死矩形。
  * 总尺寸（长 / 宽 / 高）来自投影边线包围盒实测（与模型 bbox 互相核对），
    尺寸线 / 尺寸界线 / 实心箭头 / 数值全部按实测值绘制。
  * 标题栏写名称、图号、材料、体积、重量（给材料才计算，否则写 N/A 不编数）、
    比例、日期、单位 mm、投影法。
  * A3 排版（2027-01-01 polish）：自动从 ISO/GB 标准比例序列里选最大可放下者；
    以「视图 + 标签 + 尺寸」的实际 ink 矩形做碰撞检测，保证零重叠、零越界、
    避开标题栏（距图框/标题栏 6 mm 净距）；标题栏分级排版，长文字自动缩字号。
  * 文件不存在抛 FileNotFoundError；不可解析 / 无可见边线抛 DrawingSvgError(ValueError)。
"""

from __future__ import annotations

import math
from datetime import date as _date
from pathlib import Path
from typing import Any, Mapping, Sequence
from xml.sax.saxutils import escape as _xml_escape


class DrawingSvgError(ValueError):
    """STEP 无法解析 / 投影失败 / 参数非法（API 映射为 422）。"""


PAGE_SIZES_MM: dict[str, tuple[float, float]] = {
    "A4": (297.0, 210.0),
    "A3": (420.0, 297.0),
    "A2": (594.0, 420.0),
}

PROJECTION_LABELS = {
    "third": "Third-angle (第三角法, ISO-E)",
    "first": "First-angle (第一角法, GB/T)",
}

VIEW_LABELS = {
    "front": "Front View",
    "top": "Top View",
    "right": "Right View",
    "iso": "Isometric View",
}

# (viewpoint direction, up vector) for each orthographic view
VIEW_AXES: dict[str, tuple[tuple[float, float, float], tuple[float, float, float]]] = {
    "front": ((0.0, -1.0, 0.0), (0.0, 0.0, 1.0)),
    "top": ((0.0, 0.0, 1.0), (0.0, 1.0, 0.0)),
    "right": ((1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    "iso": ((1.0, -1.0, 1.0), (0.0, 0.0, 1.0)),
}

# ISO 5455 / GB/T 14690 preferred drawing scales, largest first. Auto layout picks the
# largest scale whose complete drawing (views + labels + dimensions) fits the sheet.
AUTO_SCALES = (
    5.0, 4.0, 2.5, 2.0, 1.5, 1.0, 2.0 / 3.0, 0.5, 0.4, 1.0 / 3.0, 0.25, 0.2, 0.1, 0.05,
)

FRAME_OUTER_MARGIN = 5.0
FRAME_MARGIN = 10.0
TITLE_W = 180.0
TITLE_H = 56.0
TITLE_TITLE_ROW_H = 16.0  # first row: part name / drawing number
TITLE_ROW_H = 10.0  # each of the 4 data rows (16 + 4*10 = 56)
TITLE_PAD = 2.6  # inner cell padding (sheet mm)
LAYOUT_CLEARANCE = 6.0  # min clearance (sheet mm) to frame and title block
VIEW_GAP = 12.0  # fixed sheet mm between orthographic views (third-angle)
VIEW_GAP_FIRST_V = 18.0  # first-angle: gap below front must clear its length dimension band
VIEW_GAP_FIRST_H = 20.0  # first-angle: gap left of front must clear its height dimension band
ISO_GAP = 12.0  # sheet mm between orthographic group and isometric view
ISO_GAP_BELOW = 18.0  # below the group: clears the front length dimension
DIM_OFFSET = 12.0  # sheet mm from view edge to dimension line
EXT_GAP = 1.5  # sheet mm gap between part edge and extension line start
EXT_OVERSHOOT = 2.0  # sheet mm extension past dimension line
ARROW_LEN = 3.0
ARROW_HALF_W = 0.55
LABEL_FONT = 3.6
LABEL_DROP = 5.0  # sheet mm from view bottom edge to view-label baseline
DIM_FONT = 3.2
DIM_TEXT_GAP = 2.0  # sheet mm from horizontal dimension line up to text baseline
DIM_TEXT_SIDE = 2.2  # sheet mm from vertical dimension line to rotated text baseline

SVG_STYLE = """
  .frame-outer { fill: none; stroke: #555; stroke-width: 0.25; }
  .frame-inner { fill: none; stroke: #000; stroke-width: 0.6; }
  .title-block { fill: none; stroke: #000; stroke-width: 0.4; }
  .title-divider { fill: none; stroke: #000; stroke-width: 0.2; }
  .visible { fill: none; stroke: #000; stroke-width: 0.35; stroke-linecap: round; stroke-linejoin: round; }
  .hidden { fill: none; stroke: #666; stroke-width: 0.2; stroke-dasharray: 2.2 1.2; stroke-linecap: round; }
  .dim-line { fill: none; stroke: #111; stroke-width: 0.22; }
  .dim-ext { fill: none; stroke: #111; stroke-width: 0.16; }
  .dim-arrow { fill: #111; stroke: none; }
  .dim-text { font-family: Arial, Helvetica, sans-serif; font-size: 3.2px; fill: #000; text-anchor: middle; }
  .view-label { font-family: Arial, Helvetica, sans-serif; font-size: 3.6px; fill: #000; text-anchor: middle; letter-spacing: 0.2px; }
  .tb-label { font-family: Arial, Helvetica, sans-serif; font-size: 2.4px; fill: #555; letter-spacing: 0.1px; }
  .tb-value { font-family: Arial, Helvetica, sans-serif; font-size: 3.4px; fill: #000; }
  .tb-title { font-family: Arial, Helvetica, sans-serif; font-size: 5.2px; font-weight: bold; fill: #000; }
  .tb-dno { font-family: Arial, Helvetica, sans-serif; font-size: 4.0px; font-weight: bold; fill: #000; }
  .note-text { font-family: Arial, Helvetica, sans-serif; font-size: 2.5px; fill: #555; }
""".strip()


def _esc(s: Any) -> str:
    return _xml_escape(str(s), {'"': "&quot;", "'": "&apos;"})


def _n(v: float) -> str:
    """Format a coordinate compactly (up to 3 decimals, no -0)."""
    r = round(float(v), 3)
    if r == 0:
        r = 0.0
    s = f"{r:.3f}".rstrip("0").rstrip(".")
    return s if s not in ("-0", "") else "0"


def _fmt_dim(v: float) -> str:
    """Format a dimension value: integer when within 0.005, else 2 decimals trimmed."""
    if abs(v - round(v)) < 0.005:
        return str(int(round(v)))
    return f"{v:.2f}".rstrip("0").rstrip(".")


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


def _project_view(shape: Any, view: str) -> tuple[list[Any], list[Any]]:
    """Real HLR projection via build123d.drawing_view (OCCT HLRBRep)."""
    import build123d as bd

    direction, up = VIEW_AXES[view]
    center = shape.bounding_box().center()
    viewpoint = center + bd.Vector(*direction) * 1000.0
    out = shape.drawing_view(viewpoint, up, look_at=center)
    return list(out.visible), list(out.hidden)


def _edges_bbox(edges: Sequence[Any]) -> tuple[float, float, float, float] | None:
    """Exact 2D bbox of projected OCCT edges (uses OCCT Curve.bounding_box)."""
    if not edges:
        return None
    import build123d as bd

    bb = bd.Curve(list(edges)).bounding_box()
    return (float(bb.min.X), float(bb.min.Y), float(bb.max.X), float(bb.max.Y))


def _sample_edge_points(edge: Any) -> list[tuple[float, float]]:
    """Sample a projected edge into 2D polyline points (real geometry, no hand-drawing)."""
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
    pts: list[tuple[float, float]] = []
    for t in ts:
        p = edge.position_at(t)
        pts.append((float(p.X), float(p.Y)))
    return pts


def _path_d(pts: Sequence[tuple[float, float]], cx: float, cy: float, scale: float, page_h: float) -> str:
    """Build an SVG path d string from projected points placed at sheet centre (cx, cy)."""
    parts: list[str] = []
    for i, (x, y) in enumerate(pts):
        sx = cx + x * scale
        sy = page_h - (cy + y * scale)
        parts.append(("M " if i == 0 else "L ") + f"{_n(sx)} {_n(sy)}")
    return " ".join(parts)


def _text_width(text: str, font_size: float) -> float:
    """Conservative text width estimate in sheet mm (CJK = 1 em, Latin/digits = 0.58 em)."""
    return sum(font_size * (1.0 if ord(ch) > 0x2E80 else 0.58) for ch in str(text))


def _rects_overlap(a: Sequence[float], b: Sequence[float], eps: float = 0.05) -> bool:
    return a[0] < b[2] - eps and a[2] > b[0] + eps and a[1] < b[3] - eps and a[3] > b[1] + eps


def _fit_font_size(text: str, base_size: float, max_width: float, min_size: float = 1.8) -> float:
    """Shrink a title-block text just enough that its estimated width fits its cell."""
    w = _text_width(text, base_size)
    if w <= max_width or w <= 0:
        return base_size
    size = base_size * max_width / w
    return round(max(min_size, size), 2)


def _ortho_layout(scaled_sizes: Mapping[str, tuple[float, float]], projection: str) -> tuple[dict[str, tuple[float, float, float, float]], tuple[float, float, float, float]]:
    """Sheet-mm rectangles of front/top/right views relative to the front view centre (0, 0).

    Gaps are fixed sheet millimetres (not model mm scaled), so labels and dimension
    bands stay readable and never collide regardless of the chosen scale.
    """
    fw, fh = scaled_sizes["front"]
    tw, th = scaled_sizes["top"]
    rw, rh = scaled_sizes["right"]
    gv = VIEW_GAP_FIRST_V if projection == "first" else VIEW_GAP
    gh = VIEW_GAP_FIRST_H if projection == "first" else VIEW_GAP
    # never let the front/right view labels collide below narrow views
    lf_half = _text_width(VIEW_LABELS["front"], LABEL_FONT) / 2.0
    lr_half = _text_width(VIEW_LABELS["right"], LABEL_FONT) / 2.0
    gh = max(gh, max(0.0, lf_half - fw / 2.0) + max(0.0, lr_half - rw / 2.0) + 4.0)

    views: dict[str, tuple[float, float, float, float]] = {}
    views["front"] = (-fw / 2.0, -fh / 2.0, fw / 2.0, fh / 2.0)
    if projection == "third":
        top_c = (0.0, fh / 2.0 + gv + th / 2.0)
        right_c = (fw / 2.0 + gh + rw / 2.0, 0.0)
        cell = (fw / 2.0 + gh, fh / 2.0 + gv, fw / 2.0 + gh + rw, fh / 2.0 + gv + th)
    else:  # first-angle (GB/T): top below front, right left of front
        top_c = (0.0, -(fh / 2.0 + gv + th / 2.0))
        right_c = (-(fw / 2.0 + gh + rw / 2.0), 0.0)
        cell = (-(fw / 2.0 + gh + rw), -(fh / 2.0 + gv + th), -(fw / 2.0 + gh), -(fh / 2.0 + gv))
    views["top"] = (top_c[0] - tw / 2.0, top_c[1] - th / 2.0, top_c[0] + tw / 2.0, top_c[1] + th / 2.0)
    views["right"] = (right_c[0] - rw / 2.0, right_c[1] - rh / 2.0, right_c[0] + rw / 2.0, right_c[1] + rh / 2.0)
    return views, cell


def _iso_variants(
    scaled_sizes: Mapping[str, tuple[float, float]],
    projection: str,
    ortho: Mapping[str, tuple[float, float, float, float]],
    cell: tuple[float, float, float, float],
) -> list[tuple[str, tuple[float, float, float, float]]]:
    """Candidate isometric-view rectangles around/inside the orthographic group."""
    gx0 = min(ortho[n][0] for n in ("front", "top", "right"))
    gy0 = min(ortho[n][1] for n in ("front", "top", "right"))
    gx1 = max(ortho[n][2] for n in ("front", "top", "right"))
    gy1 = max(ortho[n][3] for n in ("front", "top", "right"))
    iw, ih = scaled_sizes["iso"]
    out: list[tuple[str, tuple[float, float, float, float]]] = []

    def add(name: str, x0: float, y0: float) -> None:
        out.append((name, (x0, y0, x0 + iw, y0 + ih)))

    # Inside the free corner of the orthographic zone when it fits (e.g. a square
    # flange: isometric sits above the right view, right of the top view).
    if iw <= (cell[2] - cell[0]) + 1e-6 and ih <= (cell[3] - cell[1]) + 1e-6:
        cx = (cell[0] + cell[2]) / 2.0 - iw / 2.0
        cy = (cell[3] - ih) if projection == "third" else cell[1]
        add("cell", cx, cy)
    add("right-top", gx1 + ISO_GAP, gy1 - ih)
    add("right-bottom", gx1 + ISO_GAP, gy0)
    add("left-top", gx0 - ISO_GAP - iw, gy1 - ih)
    add("left-bottom", gx0 - ISO_GAP - iw, gy0)
    add("above-center", (gx0 + gx1) / 2.0 - iw / 2.0, gy1 + ISO_GAP)
    add("above-left", gx0, gy1 + ISO_GAP)
    add("above-right", gx1 - iw, gy1 + ISO_GAP)
    add("below-center", (gx0 + gx1) / 2.0 - iw / 2.0, gy0 - ISO_GAP_BELOW - ih)
    add("below-left", gx0, gy0 - ISO_GAP_BELOW - ih)
    add("below-right", gx1 - iw, gy0 - ISO_GAP_BELOW - ih)
    return out


def _annotation_rects(
    views: Mapping[str, tuple[float, float, float, float]],
    dim_values: Mapping[str, float],
) -> list[tuple[str, list[tuple[float, float, float, float]]]]:
    """Conservative ink rectangles of views, view labels and the three dimensions.

    Used only for collision-free layout planning; the SVG geometry itself is drawn
    from the same constants (DIM_OFFSET, EXT_*, ARROW_*, fonts).
    """
    items: list[tuple[str, list[tuple[float, float, float, float]]]] = []
    for name, r in views.items():
        items.append(("view:" + name, [r]))
    for name, r in views.items():
        w = _text_width(VIEW_LABELS[name], LABEL_FONT)
        base = r[1] - LABEL_DROP
        cx = (r[0] + r[2]) / 2.0
        items.append(("label:" + name, [(cx - w / 2.0, base - 0.25 * LABEL_FONT, cx + w / 2.0, base + 0.80 * LABEL_FONT)]))

    def h_rects(x0: float, x1: float, edge_y: float, tval: str) -> list[tuple[float, float, float, float]]:
        dy = edge_y - DIM_OFFSET
        w = _text_width(tval, DIM_FONT)
        cx = (x0 + x1) / 2.0
        base = dy + DIM_TEXT_GAP
        return [
            (x0 - 0.1, dy - EXT_OVERSHOOT, x0 + 0.1, edge_y - EXT_GAP),
            (x1 - 0.1, dy - EXT_OVERSHOOT, x1 + 0.1, edge_y - EXT_GAP),
            (x0, dy - 0.11, x1, dy + 0.11),
            (x0, dy - ARROW_HALF_W, x0 + ARROW_LEN, dy + ARROW_HALF_W),
            (x1 - ARROW_LEN, dy - ARROW_HALF_W, x1, dy + ARROW_HALF_W),
            (cx - w / 2.0, base - 0.25 * DIM_FONT, cx + w / 2.0, base + 0.80 * DIM_FONT),
        ]

    def v_rects(y0: float, y1: float, edge_x: float, tval: str) -> list[tuple[float, float, float, float]]:
        dx = edge_x - DIM_OFFSET
        tx = dx - DIM_TEXT_SIDE
        cy = (y0 + y1) / 2.0
        w = _text_width(tval, DIM_FONT)
        return [
            (dx - EXT_OVERSHOOT, y0 - 0.1, edge_x - EXT_GAP, y0 + 0.1),
            (dx - EXT_OVERSHOOT, y1 - 0.1, edge_x - EXT_GAP, y1 + 0.1),
            (dx - 0.11, y0, dx + 0.11, y1),
            (dx - ARROW_HALF_W, y0, dx + ARROW_HALF_W, y0 + ARROW_LEN),
            (dx - ARROW_HALF_W, y1 - ARROW_LEN, dx + ARROW_HALF_W, y1),
            (tx - 0.80 * DIM_FONT, cy - w / 2.0, tx + 0.25 * DIM_FONT, cy + w / 2.0),
        ]

    fb = views["front"]
    tb = views["top"]
    items.append(("dim:length", h_rects(fb[0], fb[2], fb[1], _fmt_dim(dim_values["length"]))))
    items.append(("dim:height", v_rects(fb[1], fb[3], fb[0], _fmt_dim(dim_values["height"]))))
    items.append(("dim:width", v_rects(tb[1], tb[3], tb[0], _fmt_dim(dim_values["width"]))))
    return items


def _try_placement(
    items: Sequence[tuple[str, list[tuple[float, float, float, float]]]],
    page_w: float,
    page_h: float,
) -> tuple[float, float, float] | None:
    """Find a collision-free translation for the drawing inside the frame.

    Returns ``(score, tx, ty)`` or ``None``. Constraints: every ink rectangle stays
    inside the inner frame with LAYOUT_CLEARANCE, never enters the title-block zone
    (grown by the same clearance), and no two elements overlap (zero view/view, view/
    label, dim/view, label/label, dim/dim overlaps). The score prefers a composition
    centred in the free drawing field; the L-shaped area beside/above the title block
    is usable because collisions are checked per element, not by a bounding box.
    """
    safe_x0 = FRAME_MARGIN + LAYOUT_CLEARANCE
    safe_x1 = page_w - FRAME_MARGIN - LAYOUT_CLEARANCE
    safe_y0 = FRAME_MARGIN + LAYOUT_CLEARANCE
    safe_y1 = page_h - FRAME_MARGIN - LAYOUT_CLEARANCE
    title_x0 = page_w - FRAME_MARGIN - TITLE_W
    title_y1 = FRAME_MARGIN + TITLE_H
    forbidden = (title_x0 - LAYOUT_CLEARANCE, FRAME_MARGIN, page_w, title_y1 + LAYOUT_CLEARANCE)
    all_rects = [r for _, rs in items for r in rs]
    xs0 = min(r[0] for r in all_rects)
    ys0 = min(r[1] for r in all_rects)
    xs1 = max(r[2] for r in all_rects)
    ys1 = max(r[3] for r in all_rects)
    if xs1 - xs0 > safe_x1 - safe_x0 + 1e-6 or ys1 - ys0 > safe_y1 - safe_y0 + 1e-6:
        return None
    x_offsets = [
        safe_x0 - xs0,
        (safe_x0 + safe_x1) / 2.0 - (xs0 + xs1) / 2.0,
        safe_x1 - xs1,
        (title_x0 - LAYOUT_CLEARANCE) - xs1,
    ]
    y_offsets = [
        safe_y0 - ys0,
        (safe_y0 + safe_y1) / 2.0 - (ys0 + ys1) / 2.0,
        safe_y1 - ys1,
        (title_y1 + LAYOUT_CLEARANCE) - ys0,
    ]
    best: tuple[float, float, float] | None = None
    base_rects = all_rects
    for tx in x_offsets:
        trial_y = list(y_offsets)
        # If a block sits under the title-block x-range, allow shifting just enough
        # upward so every such element clears the title-block zone.
        for r in base_rects:
            if r[2] + tx > forbidden[0] and r[0] + tx < forbidden[2]:
                trial_y.append(forbidden[3] - r[1])
        for ty in trial_y:
            moved = [(k, [(r[0] + tx, r[1] + ty, r[2] + tx, r[3] + ty) for r in rs]) for k, rs in items]
            ok = True
            for _k, rs in moved:
                for r in rs:
                    if (
                        r[0] < safe_x0 - 1e-6 or r[2] > safe_x1 + 1e-6
                        or r[1] < safe_y0 - 1e-6 or r[3] > safe_y1 + 1e-6
                        or _rects_overlap(r, forbidden)
                    ):
                        ok = False
                        break
                if not ok:
                    break
            if not ok:
                continue
            for i in range(len(moved)):
                _ki, ri = moved[i]
                for j in range(i + 1, len(moved)):
                    _kj, rj = moved[j]
                    if any(_rects_overlap(a, b) for a in ri for b in rj):
                        ok = False
                        break
                if not ok:
                    break
            if not ok:
                continue
            cx = (xs0 + xs1) / 2.0 + tx
            cy = (ys0 + ys1) / 2.0 + ty
            score = -math.hypot(cx - (safe_x0 + safe_x1) / 2.0, cy - (safe_y0 + safe_y1) / 2.0)
            if best is None or score > best[0] + 1e-9:
                best = (score, tx, ty)
    return best

def generate_drawing_svg(
    step_path: str | Path,
    *,
    part_name: str | None = None,
    material: str | None = None,
    material_id: str | None = None,
    scale: float | str = "auto",
    drawing_number: str | None = None,
    projection: str = "third",
    include_iso: bool = True,
    date: str | None = None,
    page: str = "A3",
) -> dict[str, Any]:
    """Generate a real 2D engineering drawing SVG from a STEP B-rep file.

    Returns a structured dict with ``svg`` (string), ``svg_bytes``, ``views``,
    ``dimensions``, ``view_projection_method`` and title-block metadata.
    """
    if projection not in ("first", "third"):
        raise DrawingSvgError(f"projection must be 'first' or 'third', got {projection!r}")
    if page not in PAGE_SIZES_MM:
        raise DrawingSvgError(f"unsupported page {page!r}; expected one of {sorted(PAGE_SIZES_MM)}")
    if isinstance(scale, str):
        if scale != "auto":
            raise DrawingSvgError(f"scale must be 'auto' or a positive number, got {scale!r}")
        auto_scale = True
        scale_val = 1.0
    elif isinstance(scale, bool) or not isinstance(scale, (int, float)) or not math.isfinite(float(scale)) or float(scale) <= 0:
        raise DrawingSvgError(f"scale must be 'auto' or a positive number, got {scale!r}")
    else:
        auto_scale = False
        scale_val = float(scale)

    p = Path(step_path)
    if not p.is_file():
        raise FileNotFoundError(f"STEP file not found: {step_path}")

    # ---- load real B-rep ----------------------------------------------------
    try:
        import build123d as bd
        from build123d import import_step

        shape = import_step(str(p))
    except Exception as exc:
        raise DrawingSvgError(f"failed to load STEP {str(step_path)!r}: {type(exc).__name__}: {exc}") from exc

    solids = list(shape.solids())
    if not solids and not list(shape.faces()):
        raise DrawingSvgError(f"STEP {str(step_path)!r} contains no B-rep faces/solids")
    volume = sum(float(s.volume) for s in solids) if solids else 0.0
    try:
        area = float(shape.area)
    except Exception:  # pragma: no cover - defensive
        area = 0.0
    bb3 = shape.bounding_box()
    bbox_size = [float(bb3.max.X - bb3.min.X), float(bb3.max.Y - bb3.min.Y), float(bb3.max.Z - bb3.min.Z)]

    # ---- material / mass ----------------------------------------------------
    warnings: list[str] = []
    material_name: str | None = material
    mass_g: float | None = None
    mass_range: list[float] | None = None
    density: float | None = None
    if material_id:
        from ais.engineering.materials import get_material

        mat = get_material(material_id)
        if mat is None:
            raise DrawingSvgError(f"unknown material_id {material_id!r}; see ais.engineering.materials")
        material_name = mat["name"]
        density = float(mat["density_g_cm3"])
        vol_cm3 = volume / 1000.0
        mass_g = vol_cm3 * density
        lo, hi = mat.get("density_range_g_cm3", [density, density])
        mass_range = [vol_cm3 * float(lo), vol_cm3 * float(hi)]
    if not material_name:
        material_name = "—"

    if date:
        try:
            design_date = _date.fromisoformat(date)
        except ValueError as exc:
            raise DrawingSvgError(f"invalid date {date!r}; expected ISO YYYY-MM-DD") from exc
    else:
        design_date = _date.today()

    title_name = (part_name or p.stem or "PART").strip() or "PART"
    drawing_no = (drawing_number or "AIS-3D-0001").strip()
    page_w, page_h = PAGE_SIZES_MM[page]

    # ---- real HLR projections ----------------------------------------------
    view_names = ["front", "top", "right"] + (["iso"] if include_iso else [])
    raw: dict[str, dict[str, Any]] = {}
    sizes: dict[str, tuple[float, float]] = {}
    for name in view_names:
        vis, hid = _project_view(shape, name)
        all_edges = vis + hid
        bb = _edges_bbox(all_edges) or _edges_bbox(vis)
        if not vis or bb is None:
            raise DrawingSvgError(f"view {name!r} produced no visible projected edges for this STEP")
        w, h = bb[2] - bb[0], bb[3] - bb[1]
        sizes[name] = (w, h)
        raw[name] = {"vis": vis, "hid": hid, "model_bbox": bb}

    # ---- layout & scale selection ------------------------------------------
    dim_values = {
        "length": float(sizes["front"][0]),
        "height": float(sizes["front"][1]),
        "width": float(sizes["top"][1]),
    }

    def _plan_at(scale_try: float) -> tuple[dict[str, tuple[float, float, float, float]], float, float] | None:
        """Try one scale: pick the best collision-free iso placement and sheet translation."""
        scaled = {n: (sizes[n][0] * scale_try, sizes[n][1] * scale_try) for n in view_names}
        ortho, cell = _ortho_layout(scaled, projection)
        if "iso" in scaled:
            variants = []
            for _kind, iso_rect in _iso_variants(scaled, projection, ortho, cell):
                views = dict(ortho)
                views["iso"] = iso_rect
                variants.append(views)
        else:
            variants = [dict(ortho)]
        best: tuple[float, dict[str, tuple[float, float, float, float]], float, float] | None = None
        for views in variants:
            items = _annotation_rects(views, dim_values)
            placement = _try_placement(items, page_w, page_h)
            if placement is None:
                continue
            score, tx, ty = placement
            if best is None or score > best[0] + 1e-9:
                best = (score, views, tx, ty)
        if best is None:
            return None
        return best[1], best[2], best[3]

    def _fallback_plan(scale_try: float) -> tuple[dict[str, tuple[float, float, float, float]], float, float, float, float]:
        """Best-effort layout when no collision-free plan exists (centred above the title block)."""
        scaled = {n: (sizes[n][0] * scale_try, sizes[n][1] * scale_try) for n in view_names}
        ortho, cell = _ortho_layout(scaled, projection)
        views = dict(ortho)
        if "iso" in scaled:
            iso_variants = _iso_variants(scaled, projection, ortho, cell)
            views["iso"] = next((rect for kind, rect in iso_variants if kind == "right-top"), iso_variants[0][1])
        items = _annotation_rects(views, dim_values)
        all_rects = [r for _, rs in items for r in rs]
        bx0 = min(r[0] for r in all_rects)
        by0 = min(r[1] for r in all_rects)
        bx1 = max(r[2] for r in all_rects)
        by1 = max(r[3] for r in all_rects)
        usable_x0 = FRAME_MARGIN + 6.0
        usable_x1 = page_w - FRAME_MARGIN - 6.0
        usable_y0 = FRAME_MARGIN + TITLE_H + 8.0
        usable_y1 = page_h - FRAME_MARGIN - 6.0
        tx = (usable_x0 + usable_x1) / 2.0 - (bx0 + bx1) / 2.0
        ty = (usable_y0 + usable_y1) / 2.0 - (by0 + by1) / 2.0
        return views, tx, ty, bx1 - bx0, by1 - by0

    usable_w = (page_w - FRAME_MARGIN - 6.0) - (FRAME_MARGIN + 6.0)
    usable_h = (page_h - FRAME_MARGIN - 6.0) - (FRAME_MARGIN + TITLE_H + 8.0)
    scale_source = "explicit"
    plan: tuple[dict[str, tuple[float, float, float, float]], float, float] | None = None
    if auto_scale:
        for cand in AUTO_SCALES:
            plan = _plan_at(cand)
            if plan is not None:
                scale_val = cand
                break
        scale_source = "auto"
        if plan is None:
            # No standard scale fits: fall back to a continuous fit scale.
            _v, _tx, _ty, cw05, ch05 = _fallback_plan(0.05)
            fit = min(usable_w / cw05, usable_h / ch05) * 0.05
            scale_val = max(0.01, math.floor(fit * 100.0) / 100.0)
            plan = _plan_at(scale_val) or _fallback_plan(scale_val)[:3]
    else:
        plan = _plan_at(scale_val)
        if plan is None:
            fb_views, fb_tx, fb_ty, content_w, content_h = _fallback_plan(scale_val)
            plan = (fb_views, fb_tx, fb_ty)
            if content_w > usable_w + 1e-6 or content_h > usable_h + 1e-6:
                warnings.append(
                    f"explicit scale {_scale_label(scale_val)} makes content {content_w:.1f}×"
                    f"{content_h:.1f} mm exceed usable page area {usable_w:.1f}×{usable_h:.1f} mm"
                )

    views_rel, tx, ty = plan
    placed: dict[str, dict[str, Any]] = {}
    for name in view_names:
        r = views_rel[name]
        sb = (r[0] + tx, r[1] + ty, r[2] + tx, r[3] + ty)
        scx = (sb[0] + sb[2]) / 2.0
        scy = (sb[1] + sb[3]) / 2.0
        bb = raw[name]["model_bbox"]
        placed[name] = {"cx": scx, "cy": scy, "sheet_bbox": sb, "rel_cx": (bb[0] + bb[2]) / 2.0, "rel_cy": (bb[1] + bb[3]) / 2.0}

    # ---- SVG assembly -------------------------------------------------------
    def X(x: float) -> str:
        return _n(x)

    def Y(y: float) -> str:
        return _n(page_h - y)

    def line(x1: float, y1: float, x2: float, y2: float, cls: str, extra: str = "") -> str:
        return (
            f'<line class="{cls}" x1="{X(x1)}" y1="{Y(y1)}" x2="{X(x2)}" y2="{Y(y2)}"'
            + (f" {extra}" if extra else "")
            + "/>"
        )

    svg_parts: list[str] = []
    svg_parts.append('<?xml version="1.0" encoding="UTF-8"?>')
    svg_parts.append(
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{_n(page_w)}mm" height="{_n(page_h)}mm" '
        f'viewBox="0 0 {_n(page_w)} {_n(page_h)}" data-generator="ai-design-studio phase3 drawing_svg">'
    )
    svg_parts.append(f"<title>{_esc(title_name)} — 2D Engineering Drawing (SVG)</title>")
    svg_parts.append(
        "<desc>Generated from real STEP B-rep via build123d drawing_view (OCCT HLRBRep); "
        "visible/hidden edges projected and dimensions measured from projected geometry. Units: mm.</desc>"
    )
    svg_parts.append(f"<style>{SVG_STYLE}</style>")

    # frame
    svg_parts.append(
        f'<rect class="frame-outer" x="{X(FRAME_OUTER_MARGIN)}" y="{Y(page_h - FRAME_OUTER_MARGIN)}" '
        f'width="{X(page_w - 2 * FRAME_OUTER_MARGIN)}" height="{X(page_h - 2 * FRAME_OUTER_MARGIN)}"/>'
    )
    svg_parts.append(
        f'<rect class="frame-inner" x="{X(FRAME_MARGIN)}" y="{Y(page_h - FRAME_MARGIN)}" '
        f'width="{X(page_w - 2 * FRAME_MARGIN)}" height="{X(page_h - 2 * FRAME_MARGIN)}"/>'
    )

    # views (real projected edges → SVG paths)
    views_meta: list[dict[str, Any]] = []
    total_vis_edges = 0
    total_hid_edges = 0
    for name in view_names:
        data = raw[name]
        info = placed[name]
        scx, scy = info["cx"], info["cy"]
        # Re-centre projected local coordinates on the placed sheet centre
        # local edge coords are already relative to model origin; sheet = scx + (x - rel_cx)*scale
        rel_cx, rel_cy = info["rel_cx"], info["rel_cy"]

        def mk_path(edge: Any, cls: str, idx: int) -> str:
            pts = _sample_edge_points(edge)
            d_parts = []
            for k, (x, y) in enumerate(pts):
                sx = scx + (x - rel_cx) * scale_val
                sy = scy + (y - rel_cy) * scale_val
                d_parts.append(("M " if k == 0 else "L ") + f"{X(sx)} {Y(sy)}")
            gt = str(getattr(edge, "geom_type", "")).split(".")[-1]
            return (
                f'<path class="{cls}" data-edge-index="{idx}" data-geom-type="{_esc(gt)}" '
                f'd="{" ".join(d_parts)}"/>'
            )

        vis_svg = [mk_path(e, "visible", i) for i, e in enumerate(data["vis"])]
        hid_svg = [mk_path(e, "hidden", i) for i, e in enumerate(data["hid"])]
        types: dict[str, int] = {}
        for e in data["vis"]:
            k = str(getattr(e, "geom_type", "")).split(".")[-1]
            types[k] = types.get(k, 0) + 1
        seg_count = 0
        for e in data["vis"]:
            pts = _sample_edge_points(e)
            seg_count += max(0, len(pts) - 1)

        label = VIEW_LABELS[name]
        sb = info["sheet_bbox"]
        label_y = sb[1] - LABEL_DROP  # below each view
        svg_parts.append(f'<g id="view-{name}" data-view="{name}" class="view">')
        svg_parts.append(f'<g class="edges-visible">' + "".join(vis_svg) + "</g>")
        if hid_svg and name != "iso":
            svg_parts.append(f'<g class="edges-hidden">' + "".join(hid_svg) + "</g>")
        svg_parts.append(
            f'<text class="view-label" x="{X((sb[0] + sb[2]) / 2.0)}" y="{Y(label_y)}">{_esc(label)}</text>'
        )
        svg_parts.append("</g>")

        total_vis_edges += len(data["vis"])
        total_hid_edges += len(data["hid"])
        views_meta.append(
            {
                "name": name,
                "label": label,
                "direction": list(VIEW_AXES[name][0]),
                "up": list(VIEW_AXES[name][1]),
                "visible_edge_count": len(data["vis"]),
                "hidden_edge_count": len(data["hid"]),
                "visible_edge_types": types,
                "polyline_segment_count": seg_count,
                "projected_bbox_mm": [round(sizes[name][0], 4), round(sizes[name][1], 4)],
                "projected_bbox_sheet_mm": [
                    round(sizes[name][0] * scale_val, 4),
                    round(sizes[name][1] * scale_val, 4),
                ],
                "bbox_sheet_mm": [round(v, 4) for v in sb],
                "center_sheet_mm": [round(scx, 4), round(scy, 4)],
            }
        )

        # sanity: projected bbox vs model bbox along view axes
        if name != "iso":
            if name == "front":
                exp = (bbox_size[0], bbox_size[2])
            elif name == "top":
                exp = (bbox_size[0], bbox_size[1])
            else:
                exp = (bbox_size[1], bbox_size[2])
            for got, want, ax in zip(sizes[name], exp, ("u", "v")):
                if want > 1e-6 and abs(got - want) / want > 1e-3:
                    warnings.append(
                        f"view {name} projected extent {got:.3f} mm differs from model bbox {want:.3f} mm ({ax})"
                    )

    # ---- automatic real dimensions (length / width / height) ---------------
    dims_svg: list[str] = []
    dims_meta: list[dict[str, Any]] = []

    def add_h_dim(dim_id: str, label: str, view: str, x0: float, x1: float, edge_y: float, value_mm: float) -> None:
        dim_y = edge_y - DIM_OFFSET
        al = min(ARROW_LEN, max(1.0, abs(x1 - x0) * 0.35))
        ext1 = line(x0, edge_y - EXT_GAP, x0, dim_y - EXT_OVERSHOOT, "dim-ext")
        ext2 = line(x1, edge_y - EXT_GAP, x1, dim_y - EXT_OVERSHOOT, "dim-ext")
        dl = line(x0, dim_y, x1, dim_y, "dim-line")
        a1 = (
            f'<polygon class="dim-arrow" points="{X(x0)},{Y(dim_y)} {X(x0 + al)},{Y(dim_y + ARROW_HALF_W)} '
            f'{X(x0 + al)},{Y(dim_y - ARROW_HALF_W)}"/>'
        )
        a2 = (
            f'<polygon class="dim-arrow" points="{X(x1)},{Y(dim_y)} {X(x1 - al)},{Y(dim_y + ARROW_HALF_W)} '
            f'{X(x1 - al)},{Y(dim_y - ARROW_HALF_W)}"/>'
        )
        tval = _fmt_dim(value_mm)
        txt = (
            f'<text class="dim-text" x="{X((x0 + x1) / 2.0)}" y="{Y(dim_y + DIM_TEXT_GAP)}" '
            f'data-dim-id="{dim_id}">{_esc(tval)}</text>'
        )
        dims_svg.append(f'<g class="dimension" data-dim-id="{dim_id}" data-value-mm="{_n(value_mm)}">' + ext1 + ext2 + dl + a1 + a2 + txt + "</g>")
        dims_meta.append(
            {
                "id": dim_id,
                "label": label,
                "view": view,
                "orientation": "horizontal",
                "value_mm": round(float(value_mm), 4),
                "value_text": tval,
                "unit": "mm",
                "sheet_extent_mm": round(float(x1 - x0), 4),
                "measured_from": "projected visible+hidden edge bbox (OCCT Curve.bounding_box)",
            }
        )

    def add_v_dim(dim_id: str, label: str, view: str, y0: float, y1: float, edge_x: float, value_mm: float) -> None:
        dim_x = edge_x - DIM_OFFSET
        al = min(ARROW_LEN, max(1.0, abs(y1 - y0) * 0.35))
        ext1 = line(edge_x - EXT_GAP, y0, dim_x - EXT_OVERSHOOT, y0, "dim-ext")
        ext2 = line(edge_x - EXT_GAP, y1, dim_x - EXT_OVERSHOOT, y1, "dim-ext")
        dl = line(dim_x, y0, dim_x, y1, "dim-line")
        a1 = (
            f'<polygon class="dim-arrow" points="{X(dim_x)},{Y(y0)} {X(dim_x + ARROW_HALF_W)},{Y(y0 + al)} '
            f'{X(dim_x - ARROW_HALF_W)},{Y(y0 + al)}"/>'
        )
        a2 = (
            f'<polygon class="dim-arrow" points="{X(dim_x)},{Y(y1)} {X(dim_x + ARROW_HALF_W)},{Y(y1 - al)} '
            f'{X(dim_x - ARROW_HALF_W)},{Y(y1 - al)}"/>'
        )
        tval = _fmt_dim(value_mm)
        tx, ty = dim_x - DIM_TEXT_SIDE, (y0 + y1) / 2.0
        txt = (
            f'<text class="dim-text" x="{X(tx)}" y="{Y(ty)}" text-anchor="middle" '
            f'transform="rotate(-90 {X(tx)} {Y(ty)})" data-dim-id="{dim_id}">{_esc(tval)}</text>'
        )
        dims_svg.append(f'<g class="dimension" data-dim-id="{dim_id}" data-value-mm="{_n(value_mm)}">' + ext1 + ext2 + dl + a1 + a2 + txt + "</g>")
        dims_meta.append(
            {
                "id": dim_id,
                "label": label,
                "view": view,
                "orientation": "vertical",
                "value_mm": round(float(value_mm), 4),
                "value_text": tval,
                "unit": "mm",
                "sheet_extent_mm": round(float(y1 - y0), 4),
                "measured_from": "projected visible+hidden edge bbox (OCCT Curve.bounding_box)",
            }
        )

    fb = placed["front"]["sheet_bbox"]
    tb = placed["top"]["sheet_bbox"]
    length_mm = (fb[2] - fb[0]) / scale_val
    height_mm = (fb[3] - fb[1]) / scale_val
    width_mm = (tb[3] - tb[1]) / scale_val
    add_h_dim("length", "总长 L (X)", "front", fb[0], fb[2], fb[1], length_mm)
    add_v_dim("height", "总高 H (Z)", "front", fb[1], fb[3], fb[0], height_mm)
    add_v_dim("width", "总宽 W (Y)", "top", tb[1], tb[3], tb[0], width_mm)

    svg_parts.append('<g id="dimensions">' + "".join(dims_svg) + "</g>")

    # ---- title block --------------------------------------------------------
    tb_x1 = page_w - FRAME_MARGIN
    tb_x0 = tb_x1 - TITLE_W
    tb_y0 = FRAME_MARGIN
    tb_y1 = FRAME_MARGIN + TITLE_H
    tb_col0_w = TITLE_W * 0.56
    tb_col1_w = TITLE_W - tb_col0_w
    svg_parts.append('<g id="title-block">')
    svg_parts.append(
        f'<rect class="title-block" x="{X(tb_x0)}" y="{Y(tb_y1)}" width="{X(TITLE_W)}" height="{X(TITLE_H)}"/>'
    )
    # title band [tb_y1 - TITLE_TITLE_ROW_H, tb_y1] + 4 data rows of TITLE_ROW_H
    for r in range(1, 5):
        yy = tb_y0 + r * TITLE_ROW_H
        svg_parts.append(line(tb_x0, yy, tb_x1, yy, "title-divider"))
    svg_parts.append(line(tb_x0 + tb_col0_w, tb_y0, tb_x0 + tb_col0_w, tb_y1, "title-divider"))

    volume_cm3 = volume / 1000.0

    def tb_text(
        x: float,
        baseline_y: float,
        cls: str,
        text: str,
        max_width: float | None = None,
        base_size: float | None = None,
        anchor: str = "start",
    ) -> str:
        """Place title-block text with its baseline at y (y-up); shrink font to fit its cell."""
        style = ""
        if max_width is not None and base_size is not None:
            fitted = _fit_font_size(text, base_size, max_width)
            if fitted < base_size - 1e-6:
                style = f' style="font-size:{_n(fitted)}px"'
        return (
            f'<text class="{cls}" x="{X(x)}" y="{Y(baseline_y)}"'
            + (f' text-anchor="{anchor}"' if anchor != "start" else "")
            + style
            + f'>{_esc(text)}</text>'
        )

    # Row 1 (title band): part name (left) + drawing number (right)
    band1_bottom = tb_y1 - TITLE_TITLE_ROW_H
    svg_parts.append(
        tb_text(tb_x0 + TITLE_PAD, band1_bottom + 10.4, "tb-title", title_name,
                max_width=tb_col0_w - 2 * TITLE_PAD, base_size=5.2)
    )
    svg_parts.append(tb_text(tb_x0 + TITLE_PAD, band1_bottom + 4.5, "tb-label", "PART NAME / 名称"))
    svg_parts.append(
        tb_text(tb_x0 + tb_col0_w + TITLE_PAD, band1_bottom + 11.2, "tb-dno", drawing_no,
                max_width=tb_col1_w - 2 * TITLE_PAD, base_size=4.0)
    )
    svg_parts.append(tb_text(tb_x0 + tb_col0_w + TITLE_PAD, band1_bottom + 4.5, "tb-label", "DRAWING NO. / 图号"))

    def cell(row: int, col: int, label: str, value: str) -> None:
        """Data row 1..4 top→bottom: value on the upper line, caption below."""
        cx = tb_x0 + (0.0 if col == 0 else tb_col0_w) + TITLE_PAD
        cell_w = (tb_col0_w if col == 0 else tb_col1_w) - 2 * TITLE_PAD
        band_bottom = tb_y1 - TITLE_TITLE_ROW_H - row * TITLE_ROW_H
        svg_parts.append(
            tb_text(cx, band_bottom + TITLE_ROW_H * 0.70, "tb-value", value,
                    max_width=cell_w, base_size=3.4)
        )
        svg_parts.append(tb_text(cx, band_bottom + TITLE_ROW_H * 0.29, "tb-label", label))

    mass_text = f"{mass_g:.2f} g" if mass_g is not None else "N/A (no material_id)"
    cell(1, 0, "MATERIAL / 材料", str(material_name))
    cell(1, 1, "VOLUME / 体积", f"{volume_cm3:.2f} cm³ ({volume:.1f} mm³)")
    cell(2, 0, "MASS / 重量", mass_text)
    cell(2, 1, "SCALE / 比例", _scale_label(scale_val))
    cell(3, 0, "PROJECTION / 投影", PROJECTION_LABELS[projection])
    cell(3, 1, "DATE / 日期", design_date.isoformat())
    cell(4, 0, "UNITS / 单位", "mm")
    cell(4, 1, "SHEET / 图幅", f"{page} ({_n(page_w)}×{_n(page_h)} mm)")

    svg_parts.append("</g>")
    svg_parts.append("</svg>")
    svg = "\n".join(svg_parts) + "\n"

    view_projection_method = (
        "build123d.drawing_view (OCCT HLRBRep hidden-line removal) on real STEP B-rep; "
        "projected visible/hidden edges sampled into SVG polyline paths "
        "(visible = solid black, hidden = dashed grey); dimensions measured from the "
        "projected OCCT Curve bounding box (not hard-coded)"
    )

    return {
        "ok": True,
        "schema_version": "1.0",
        "module": "drawing_svg",
        "title": "自动二维工程图 SVG（真实 B-rep 投影三视图 + 自动尺寸 + 标题栏）",
        "part_name": title_name,
        "drawing_number": drawing_no,
        "material_id": material_id,
        "material_name": material_name,
        "density_g_cm3": density,
        "mass_g": round(mass_g, 4) if mass_g is not None else None,
        "mass_range_g": [round(mass_range[0], 4), round(mass_range[1], 4)] if mass_range else None,
        "date": design_date.isoformat(),
        "units": "mm",
        "page": page,
        "page_size_mm": [page_w, page_h],
        "scale": scale_val,
        "scale_label": _scale_label(scale_val),
        "scale_source": scale_source,
        "projection": projection,
        "projection_label": PROJECTION_LABELS[projection],
        "view_projection_method": view_projection_method,
        "views": views_meta,
        "dimensions": dims_meta,
        "visible_edge_count_total": total_vis_edges,
        "hidden_edge_count_total": total_hid_edges,
        "geometry": {
            "step_path": str(p),
            "source": "step OCC import (build123d.import_step)",
            "volume_mm3": round(volume, 4),
            "surface_area_mm2": round(area, 4),
            "bbox_size_mm": [round(v, 4) for v in bbox_size],
            "solid_count": len(solids),
        },
        "title_block": {
            "part_name": title_name,
            "drawing_number": drawing_no,
            "material": str(material_name),
            "volume_cm3": round(volume_cm3, 4),
            "mass_g": round(mass_g, 4) if mass_g is not None else None,
            "scale": _scale_label(scale_val),
            "date": design_date.isoformat(),
            "units": "mm",
            "projection": PROJECTION_LABELS[projection],
            "page": page,
        },
        "warnings": warnings,
        "svg": svg,
        "svg_bytes": len(svg.encode("utf-8")),
    }


def write_svg_file(svg_or_result: "str | Mapping[str, Any]", path: str | Path) -> Path:
    """Write the SVG string (or a generate_drawing_svg() result's ``svg``) to disk."""
    svg = svg_or_result["svg"] if isinstance(svg_or_result, Mapping) else svg_or_result
    if not isinstance(svg, str):
        raise TypeError("expected an SVG string or a result dict with a string 'svg'")
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(svg, encoding="utf-8")
    return out


__all__ = [
    "DrawingSvgError",
    "PAGE_SIZES_MM",
    "PROJECTION_LABELS",
    "VIEW_AXES",
    "VIEW_LABELS",
    "generate_drawing_svg",
    "write_svg_file",
]
