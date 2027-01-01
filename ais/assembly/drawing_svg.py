"""Phase 3 第一棒：自动二维工程图 SVG（真实 B-rep 投影三视图 + 自动尺寸标注 + 标题栏）。

零假渲染、零假数值：
  * 三视图（正视 Front / 俯视 Top / 右视 Right，可选等轴测 Isometric）全部由真实
    STEP B-rep 经 ``build123d.drawing_view``（OCCT HLRBRep 消隐）投影得到真实
    visible / hidden 边线，再离散成 SVG 路径；不是手写死矩形。
  * 总尺寸（长 / 宽 / 高）来自投影边线包围盒实测（与模型 bbox 互相核对），
    尺寸线 / 尺寸界线 / 实心箭头 / 数值全部按实测值绘制。
  * 标题栏写名称、图号、材料、体积、重量（给材料才计算，否则写 N/A 不编数）、
    比例、日期、单位 mm、投影法。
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

AUTO_SCALES = (5.0, 2.0, 1.0, 0.5, 0.4, 0.25, 0.2, 0.1, 0.05)

FRAME_OUTER_MARGIN = 5.0
FRAME_MARGIN = 10.0
TITLE_W = 180.0
TITLE_H = 52.0
TITLE_TITLE_ROW_H = 13.5  # first row: part name / drawing number
VIEW_GAP = 30.0  # model mm between orthographic view centres at scale 1
DIM_OFFSET = 14.0  # sheet mm from view edge to dimension line
EXT_GAP = 1.5  # sheet mm gap between part edge and extension line start
EXT_OVERSHOOT = 2.0  # sheet mm extension past dimension line
ARROW_LEN = 3.0
ARROW_HALF_W = 0.55
LABEL_FONT = 3.6
DIM_FONT = 3.2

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
  .tb-label { font-family: Arial, Helvetica, sans-serif; font-size: 2.5px; fill: #555; }
  .tb-value { font-family: Arial, Helvetica, sans-serif; font-size: 3.2px; fill: #000; }
  .tb-title { font-family: Arial, Helvetica, sans-serif; font-size: 4.6px; font-weight: bold; fill: #000; }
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
        inv = 1.0 / scale
        if abs(scale - round(scale)) < 1e-6:
            return f"{int(round(scale))}:1"
        return f"{scale:.2f}:1"
    denom = 1.0 / scale
    if abs(denom - round(denom)) < 1e-6:
        return f"1:{int(round(denom))}"
    return f"1:{denom:.2f}"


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


def _layout_centers(
    sizes: Mapping[str, tuple[float, float]], projection: str, gap: float
) -> dict[str, tuple[float, float]]:
    """Relative view centres (model mm, y-up) for first-angle or third-angle layout."""
    pos: dict[str, tuple[float, float]] = {}
    fw, fh = sizes["front"]
    tw, th = sizes["top"]
    rw, rh = sizes["right"]
    pos["front"] = (0.0, 0.0)
    if projection == "third":
        pos["top"] = (0.0, fh / 2.0 + gap + th / 2.0)  # top view above front
        pos["right"] = (fw / 2.0 + gap + rw / 2.0, 0.0)  # right view to the right
    else:  # first-angle (GB/T)
        pos["top"] = (0.0, -(fh / 2.0 + gap + th / 2.0))  # top view below front
        pos["right"] = (-(fw / 2.0 + gap + rw / 2.0), 0.0)  # right view to the left

    def _bounds(names: Sequence[str]) -> tuple[float, float, float, float]:
        x0 = min(pos[n][0] - sizes[n][0] / 2.0 for n in names)
        y0 = min(pos[n][1] - sizes[n][1] / 2.0 for n in names)
        x1 = max(pos[n][0] + sizes[n][0] / 2.0 for n in names)
        y1 = max(pos[n][1] + sizes[n][1] / 2.0 for n in names)
        return x0, y0, x1, y1

    gx0, gy0, gx1, gy1 = _bounds(["front", "top", "right"])
    if "iso" in sizes:
        iw, ih = sizes["iso"]
        ix = gx1 + gap + iw / 2.0
        iy = gy1 - ih / 2.0  # top-aligned with orthographic group
        pos["iso"] = (ix, iy)
    return pos


def _content_bounds(
    pos: Mapping[str, tuple[float, float]], sizes: Mapping[str, tuple[float, float]]
) -> tuple[float, float, float, float]:
    x0 = min(pos[n][0] - sizes[n][0] / 2.0 for n in pos)
    y0 = min(pos[n][1] - sizes[n][1] / 2.0 for n in pos)
    x1 = max(pos[n][0] + sizes[n][0] / 2.0 for n in pos)
    y1 = max(pos[n][1] + sizes[n][1] / 2.0 for n in pos)
    return x0, y0, x1, y1


# Padding around the raw views (model mm at scale 0.5.., treated in "content units"):
# left: room for vertical dims, bottom: room for horizontal dim + view label,
# right/top: label room.
PAD_LEFT = 26.0
PAD_BOTTOM = 26.0
PAD_RIGHT = 14.0
PAD_TOP = 12.0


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
    pos = _layout_centers(sizes, projection, VIEW_GAP)
    cx0, cy0, cx1, cy1 = _content_bounds(pos, sizes)
    content_w = (cx1 - cx0) + PAD_LEFT + PAD_RIGHT
    content_h = (cy1 - cy0) + PAD_BOTTOM + PAD_TOP

    # usable area inside frame, above the title block band
    usable_x0 = FRAME_MARGIN + 6.0
    usable_x1 = page_w - FRAME_MARGIN - 6.0
    usable_y0 = FRAME_MARGIN + TITLE_H + 8.0
    usable_y1 = page_h - FRAME_MARGIN - 6.0
    avail_w = usable_x1 - usable_x0
    avail_h = usable_y1 - usable_y0

    scale_source = "explicit"
    if auto_scale:
        chosen: float | None = None
        for cand in AUTO_SCALES:
            if content_w * cand <= avail_w and content_h * cand <= avail_h:
                chosen = cand
                break
        if chosen is None:
            fit = min(avail_w / content_w, avail_h / content_h)
            chosen = max(0.01, math.floor(fit * 100.0) / 100.0)
        scale_val = chosen
        scale_source = "auto"
    else:
        if content_w * scale_val > avail_w + 1e-6 or content_h * scale_val > avail_h + 1e-6:
            warnings.append(
                f"explicit scale {_scale_label(scale_val)} makes content {content_w * scale_val:.1f}×"
                f"{content_h * scale_val:.1f} mm exceed usable page area {avail_w:.1f}×{avail_h:.1f} mm"
            )

    # centre expanded content bbox inside usable area (sheet mm, y-up)
    exp_w = content_w * scale_val
    exp_h = content_h * scale_val
    target_cx = (usable_x0 + usable_x1) / 2.0
    target_cy = (usable_y0 + usable_y1) / 2.0
    # expanded bbox centre in relative units:
    rel_exp_cx = ((cx0 - PAD_LEFT) + (cx1 + PAD_RIGHT)) / 2.0
    rel_exp_cy = ((cy0 - PAD_BOTTOM) + (cy1 + PAD_TOP)) / 2.0
    shift_x = target_cx - rel_exp_cx * scale_val
    shift_y = target_cy - rel_exp_cy * scale_val

    placed: dict[str, dict[str, Any]] = {}
    for name in view_names:
        rcx, rcy = pos[name]
        scx = shift_x + rcx * scale_val
        scy = shift_y + rcy * scale_val
        bb = raw[name]["model_bbox"]
        # sheet-space bbox (y-up)
        sb = (
            scx + (bb[0] - (bb[0] + bb[2]) / 2.0) * scale_val,
            scy + (bb[1] - (bb[1] + bb[3]) / 2.0) * scale_val,
            scx + (bb[2] - (bb[0] + bb[2]) / 2.0) * scale_val,
            scy + (bb[3] - (bb[1] + bb[3]) / 2.0) * scale_val,
        )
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
        label_y = sb[1] - 6.0  # below each view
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
        ext1 = line(x0, edge_y - EXT_GAP, x0, dim_y - EXT_OVERSHOOT, "dim-ext")
        ext2 = line(x1, edge_y - EXT_GAP, x1, dim_y - EXT_OVERSHOOT, "dim-ext")
        dl = line(x0, dim_y, x1, dim_y, "dim-line")
        a1 = (
            f'<polygon class="dim-arrow" points="{X(x0)},{Y(dim_y)} {X(x0 + ARROW_LEN)},{Y(dim_y + ARROW_HALF_W)} '
            f'{X(x0 + ARROW_LEN)},{Y(dim_y - ARROW_HALF_W)}"/>'
        )
        a2 = (
            f'<polygon class="dim-arrow" points="{X(x1)},{Y(dim_y)} {X(x1 - ARROW_LEN)},{Y(dim_y + ARROW_HALF_W)} '
            f'{X(x1 - ARROW_LEN)},{Y(dim_y - ARROW_HALF_W)}"/>'
        )
        tval = _fmt_dim(value_mm)
        txt = (
            f'<text class="dim-text" x="{X((x0 + x1) / 2.0)}" y="{Y(dim_y)}" dy="-1" '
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
        ext1 = line(edge_x - EXT_GAP, y0, dim_x - EXT_OVERSHOOT, y0, "dim-ext")
        ext2 = line(edge_x - EXT_GAP, y1, dim_x - EXT_OVERSHOOT, y1, "dim-ext")
        dl = line(dim_x, y0, dim_x, y1, "dim-line")
        a1 = (
            f'<polygon class="dim-arrow" points="{X(dim_x)},{Y(y0)} {X(dim_x + ARROW_HALF_W)},{Y(y0 + ARROW_LEN)} '
            f'{X(dim_x - ARROW_HALF_W)},{Y(y0 + ARROW_LEN)}"/>'
        )
        a2 = (
            f'<polygon class="dim-arrow" points="{X(dim_x)},{Y(y1)} {X(dim_x + ARROW_HALF_W)},{Y(y1 - ARROW_LEN)} '
            f'{X(dim_x - ARROW_HALF_W)},{Y(y1 - ARROW_LEN)}"/>'
        )
        tval = _fmt_dim(value_mm)
        tx, ty = dim_x - 1.6, (y0 + y1) / 2.0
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
    tx1 = page_w - FRAME_MARGIN
    tx0 = tx1 - TITLE_W
    ty0 = FRAME_MARGIN
    ty1 = FRAME_MARGIN + TITLE_H
    svg_parts.append('<g id="title-block">')
    svg_parts.append(
        f'<rect class="title-block" x="{X(tx0)}" y="{Y(ty1)}" width="{X(TITLE_W)}" height="{X(TITLE_H)}"/>'
    )
    row_h = (TITLE_H - TITLE_TITLE_ROW_H) / 4.0
    for r in range(4):
        yy = ty1 - TITLE_TITLE_ROW_H - r * row_h
        svg_parts.append(line(tx0, yy, tx1, yy, "title-divider"))
    svg_parts.append(line(tx0 + TITLE_W * 0.55, ty1 - TITLE_TITLE_ROW_H, tx0 + TITLE_W * 0.55, ty0, "title-divider"))

    volume_cm3 = volume / 1000.0

    def tb_text(x: float, baseline_y: float, cls: str, text: str, anchor: str = "start") -> str:
        """Place text with its baseline at y (y-up drawing coordinates)."""
        return (
            f'<text class="{cls}" x="{X(x)}" y="{Y(baseline_y)}"'
            + (f' text-anchor="{anchor}"' if anchor != "start" else "")
            + f">{_esc(text)}</text>"
        )

    # Row 1: title + drawing number (title band: [ty1 - TITLE_TITLE_ROW_H, ty1])
    svg_parts.append(tb_text(tx0 + 2.0, ty1 - 9.4, "tb-label", "PART NAME / 名称"))
    svg_parts.append(tb_text(tx0 + 2.0, ty1 - 4.0, "tb-title", title_name))
    svg_parts.append(tb_text(tx0 + TITLE_W * 0.55 + 2.0, ty1 - 9.4, "tb-label", "DRAWING NO. / 图号"))
    svg_parts.append(tb_text(tx0 + TITLE_W * 0.55 + 2.0, ty1 - 4.4, "tb-value", drawing_no))

    def cell(row: int, col: int, label: str, value: str) -> None:
        cx = tx0 + (0.0 if col == 0 else TITLE_W * 0.55) + 2.0
        band_bottom = ty1 - TITLE_TITLE_ROW_H - row * row_h
        svg_parts.append(tb_text(cx, band_bottom + row_h * 0.32, "tb-label", label))
        svg_parts.append(tb_text(cx, band_bottom + row_h * 0.72, "tb-value", value))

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
