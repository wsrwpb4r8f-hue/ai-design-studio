"""D4-2 局部放大图 SVG（Detail View SVG）：选定圆心与半径自动截取并放大（2:1 / 4:1 …）。

真实几何来源：主视图（front / top / right / iso，真实 HLR 投影边线）或剖视图（真实 OCCT
平面切割断面环）。几何在模型坐标下**数学裁剪**到选定圆盘内（线段-圆盘解析求交），
放大后所有路径坐标均落在放大圆框内、绝不越界；放大圆框、虚线引出标注 ``I (2:1)`` 与
**真实尺寸标注**（标注值为模型真实 mm，图面长度 = 真实值 × 放大倍数）全部按实测绘制。

错误：半径/倍数/圆心非法 ``INVALID_RADIUS`` / ``INVALID_SCALE`` / ``INVALID_CENTER``；
视向非法 ``INVALID_VIEW``；圆内无几何 ``DETAIL_EMPTY``（含几何包围盒供调整）；
放大后超出最大图幅 ``DETAIL_TOO_LARGE``。
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Sequence

from ais.docs_gen.common import (
    GENERATOR,
    MODULE_NAME,
    PAGE_ORDER,
    PAGE_SIZES_MM,
    SCHEMA_VERSION,
    VIEW_NAMES,
    _esc,
    _fmt_dim,
    _n,
    _scale_label,
    _text_width,
    check_finite,
    extract_section,
    frame_elements,
    load_step_shape,
    project_edges,
    resolve_date,
    svg_document,
    svg_sha256,
    validate_page,
)
from ais.docs_gen.errors import DocsGenError

MODULE = "docs_gen_detail_view"
DETAIL_HATCH_NOTE = "局部放大图内部几何已完成圆盘裁剪；标注尺寸为模型真实 mm（图面长度 = 真实值 × 放大倍数）"

DETAIL_SVG_STYLE = """
  .frame-outer { fill: none; stroke: #555; stroke-width: 0.25; }
  .frame-inner { fill: none; stroke: #000; stroke-width: 0.6; }
  .detail-visible { fill: none; stroke: #000; stroke-width: 0.4; stroke-linecap: round; stroke-linejoin: round; }
  .detail-hidden { fill: none; stroke: #666; stroke-width: 0.22; stroke-dasharray: 2.2 1.2; stroke-linecap: round; }
  .detail-frame { fill: #fff; fill-opacity: 0; stroke: #000; stroke-width: 0.6; }
  .centerline { fill: none; stroke: #333; stroke-width: 0.25; stroke-dasharray: 8 1.5 1 1.5; }
  .leader { fill: none; stroke: #000; stroke-width: 0.25; stroke-dasharray: 2.2 1.2; }
  .leader-dot { fill: #000; stroke: none; }
  .detail-label { font-family: Arial, Helvetica, sans-serif; font-size: 4.6px; font-weight: bold; fill: #000; }
  .dim-line { fill: none; stroke: #111; stroke-width: 0.22; }
  .dim-ext { fill: none; stroke: #111; stroke-width: 0.16; }
  .dim-arrow { fill: #111; stroke: none; }
  .dim-text { font-family: Arial, Helvetica, sans-serif; font-size: 3.2px; fill: #000; text-anchor: middle; }
  .detail-caption { font-family: Arial, Helvetica, sans-serif; font-size: 3.2px; fill: #333; text-anchor: middle; }
""".strip()


def _prepare_polylines(
    raw: Sequence[Sequence[tuple[float, float]]], *, force_closed: bool = False
) -> list[tuple[list[tuple[float, float]], bool]]:
    """Drop duplicated closing points and flag closed polylines (``force_closed`` for section loops)."""
    out: list[tuple[list[tuple[float, float]], bool]] = []
    for pl in raw:
        pts = [(float(x), float(y)) for x, y in pl]
        if len(pts) < 2:
            continue
        closed = bool(force_closed)
        if len(pts) > 2 and math.hypot(pts[0][0] - pts[-1][0], pts[0][1] - pts[-1][1]) <= 1e-6:
            pts = pts[:-1]
            closed = True
        if len(pts) >= 2:
            out.append((pts, closed))
    return out


def _clip_segment_to_disk(
    a: tuple[float, float], b: tuple[float, float], cx: float, cy: float, r: float
) -> tuple[float, float] | None:
    """Analytic segment–disk intersection: returns parameter interval [lo, hi] within the disk."""
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    fx, fy = ax - cx, ay - cy
    qa = dx * dx + dy * dy
    if qa <= 1e-18:
        return None
    qc = fx * fx + fy * fy - r * r
    qb = 2.0 * (fx * dx + fy * dy)
    disc = qb * qb - 4.0 * qa * qc
    if disc < 0.0:
        return None
    sq = math.sqrt(max(disc, 0.0))
    t1 = (-qb - sq) / (2.0 * qa)
    t2 = (-qb + sq) / (2.0 * qa)
    lo = max(0.0, t1)
    hi = min(1.0, t2)
    if hi - lo <= 1e-12:
        return None
    return (lo, hi)


def _clip_polyline(
    pts: Sequence[tuple[float, float]], closed: bool, cx: float, cy: float, r: float
) -> list[list[tuple[float, float]]]:
    """Clip a polyline to the disk, returning contiguous runs (model coordinates)."""
    n = len(pts)
    seg_count = n if closed else n - 1
    runs: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and len(cur) >= 2:
            runs.append(cur)
        cur = None

    for i in range(seg_count):
        a = pts[i]
        b = pts[(i + 1) % n]
        iv = _clip_segment_to_disk(a, b, cx, cy, r)
        if iv is None:
            _flush()
            continue
        lo, hi = iv
        p_lo = (a[0] + lo * (b[0] - a[0]), a[1] + lo * (b[1] - a[1]))
        p_hi = (a[0] + hi * (b[0] - a[0]), a[1] + hi * (b[1] - a[1]))
        if cur is not None and lo <= 1e-9 and math.hypot(cur[-1][0] - p_lo[0], cur[-1][1] - p_lo[1]) <= 1e-6:
            cur.append(p_hi)
        else:
            _flush()
            cur = [p_lo, p_hi]
        if hi < 1.0 - 1e-9:
            _flush()
    _flush()
    if closed and len(runs) >= 2:
        first, last = runs[0], runs[-1]
        if math.hypot(first[0][0] - last[-1][0], first[0][1] - last[-1][1]) <= 1e-6:
            runs[0] = last[:-1] + first
            runs.pop()
    return runs


def generate_detail_view_svg(
    step_path: str | Path,
    *,
    radius_mm: float,
    center: Sequence[float] | None = None,
    magnification: float = 2.0,
    label: str = "I",
    view: str = "front",
    section_axis: str | None = None,
    section_offset_mm: float = 0.0,
    include_hidden: bool = False,
    part_name: str | None = None,
    page: str = "A4",
    date: str | None = None,
) -> dict[str, Any]:
    """Generate a magnified detail-view SVG clipped to a circle from a real projected view or section."""
    radius = check_finite(radius_mm, "radius_mm", code="INVALID_RADIUS")
    if radius <= 0:
        raise DocsGenError("INVALID_RADIUS", f"radius_mm must be > 0, got {radius_mm!r}", field="radius_mm")
    mag = check_finite(magnification, "magnification", code="INVALID_SCALE")
    if mag <= 0:
        raise DocsGenError("INVALID_SCALE", f"magnification must be > 0, got {magnification!r}", field="magnification")
    if not isinstance(label, str) or not label.strip():
        raise DocsGenError("INVALID_LABEL", "label must be a non-empty string")
    label = label.strip()
    page_s = validate_page(page)
    date_s = resolve_date(date)

    shape, info = load_step_shape(step_path)

    # ---- source geometry in model (u, v) coordinates -------------------------
    if section_axis is not None:
        sec = extract_section(shape, section_axis, section_offset_mm)
        polylines = _prepare_polylines([lp["points"] for lp in sec["loops"]], force_closed=True)
        source_meta: dict[str, Any] = {
            "kind": "section",
            "section_axis": sec["axis"],
            "section_offset_mm": sec["offset_mm"],
            "plane_u_axis": sec["plane_u_axis"],
            "plane_v_axis": sec["plane_v_axis"],
        }
        geom_bbox = list(sec["bbox_mm"])
    else:
        if view not in VIEW_NAMES:
            raise DocsGenError("INVALID_VIEW", f"view must be one of {list(VIEW_NAMES)}, got {view!r}", field="view")
        proj = project_edges(shape, view, include_hidden=include_hidden)
        polylines = _prepare_polylines(proj["visible"] + proj["hidden"])
        source_meta = {"kind": "view", "view": view, "include_hidden": bool(include_hidden)}
        geom_bbox = list(proj["bbox_mm"])

    if not polylines:
        raise DocsGenError("PROJECTION_FAILED", "source geometry has no drawable edges")

    if center is None:
        cu = (geom_bbox[0] + geom_bbox[2]) / 2.0
        cv = (geom_bbox[1] + geom_bbox[3]) / 2.0
    else:
        if isinstance(center, (str, bytes)) or not isinstance(center, Sequence) or len(center) != 2:
            raise DocsGenError("INVALID_CENTER", "center must be [u, v] in the source view/section coordinate frame")
        cu = check_finite(center[0], "center[0]", code="INVALID_CENTER")
        cv = check_finite(center[1], "center[1]", code="INVALID_CENTER")

    # ---- mathematical clipping to the circle (model coordinates) -------------
    clipped_runs: list[list[tuple[float, float]]] = []
    visible_runs = 0
    for pts, closed in polylines:
        for run in _clip_polyline(pts, closed, cu, cv, radius):
            if len(run) >= 2:
                clipped_runs.append(run)
    if not clipped_runs:
        raise DocsGenError(
            "DETAIL_EMPTY",
            f"detail circle (center=({_fmt_dim(cu)}, {_fmt_dim(cv)}), r={_fmt_dim(radius)} mm) does not intersect "
            f"any geometry; source geometry bbox is [{geom_bbox[0]:.2f}, {geom_bbox[1]:.2f}, "
            f"{geom_bbox[2]:.2f}, {geom_bbox[3]:.2f}] mm",
            center_mm=[cu, cv],
            radius_mm=radius,
            geometry_bbox_mm=[round(x, 4) for x in geom_bbox],
        )
    # collapse the two projected kinds (visible+hidden) into runs for path emission
    all_pts = [pt for run in clipped_runs for pt in run]
    cu0 = min(p[0] for p in all_pts)
    cv0 = min(p[1] for p in all_pts)
    cu1 = max(p[0] for p in all_pts)
    cv1 = max(p[1] for p in all_pts)
    width_mm = cu1 - cu0
    height_mm = cv1 - cv0
    visible_runs = len(clipped_runs)

    # ---- page / magnification fit -------------------------------------------
    r_sheet = radius * mag
    margin_x, margin_top, margin_bottom = 20.0, 16.0, 30.0
    start_idx = PAGE_ORDER.index(page_s)
    chosen_page: str | None = None
    for cand in PAGE_ORDER[start_idx:]:
        pw, ph = PAGE_SIZES_MM[cand]
        if 2.0 * r_sheet + 2.0 * margin_x <= pw + 1e-6 and 2.0 * r_sheet + margin_top + margin_bottom <= ph + 1e-6:
            chosen_page = cand
            break
    if chosen_page is None:
        raise DocsGenError(
            "DETAIL_TOO_LARGE",
            f"magnified detail circle Ø{2.0 * r_sheet:.1f} mm (radius {radius} mm × {mag}) does not fit the largest page A2",
            frame_radius_sheet_mm=round(r_sheet, 3),
            radius_mm=radius,
            magnification=mag,
        )
    page_w, page_h = PAGE_SIZES_MM[chosen_page]
    cx = page_w / 2.0
    cy = (page_h + margin_bottom - margin_top) / 2.0
    ratio_lbl = _scale_label(mag)

    def PX(u: float) -> str:
        return _n(cx + (u - cu) * mag)

    def PY(v: float) -> str:
        sy = cy + (v - cv) * mag
        return _n(page_h - sy)

    def XS(sheet_x: float) -> str:
        return _n(sheet_x)

    def YS(sheet_y: float) -> str:
        return _n(page_h - sheet_y)

    part_name_s = (part_name or info.get("file_name") or "PART").strip() or "PART"
    label_text = f"{label} ({ratio_lbl})"

    svg: list[str] = []
    svg.extend(
        svg_document(
            page_w,
            page_h,
            f"{part_name_s} — Detail {label_text} (SVG)",
            (
                f"局部放大图 {label_text}：圆心 ({_fmt_dim(cu, 3)}, {_fmt_dim(cv, 3)}) mm，半径 {_fmt_dim(radius, 3)} mm，"
                f"放大 {ratio_lbl}；源几何 {source_meta}; 内部几何已数学裁剪到圆盘内；"
                f"真实尺寸标注 {_fmt_dim(width_mm, 3)} × {_fmt_dim(height_mm, 3)} mm（图面长度 = 真实值 × 放大倍数）；"
                f"单位 mm；离线确定性生成。"
            ),
            data_attrs={
                "module": MODULE,
                "label": label,
                "magnification": ratio_lbl,
                "center-mm": f"{_fmt_dim(cu, 3)},{_fmt_dim(cv, 3)}",
                "radius-mm": _fmt_dim(radius, 3),
                "width-mm": _fmt_dim(width_mm, 3),
                "height-mm": _fmt_dim(height_mm, 3),
                "page": chosen_page,
            },
        )
    )
    svg.append(f"<style>{DETAIL_SVG_STYLE}</style>")
    svg.extend(frame_elements(page_w, page_h))

    svg.append(f'<defs><clipPath id="detail-clip"><circle cx="{_n(cx)}" cy="{YS(cy)}" r="{_n(r_sheet)}"/></clipPath></defs>')

    # ---- clipped geometry (pre-clipped mathematically; also under clipPath) ---
    svg.append(f'<g id="detail-geometry" clip-path="url(#detail-clip)">')
    for idx, run in enumerate(clipped_runs):
        is_closed = len(run) > 2 and math.hypot(run[0][0] - run[-1][0], run[0][1] - run[-1][1]) <= 1e-6
        pts = run[:-1] if is_closed else run
        d_parts = [("M " if k == 0 else "L ") + f"{PX(u)} {PY(v)}" for k, (u, v) in enumerate(pts)]
        if is_closed:
            d_parts.append("Z")
        svg.append(
            f'<path class="detail-visible" data-edge-index="{idx}" data-closed="{str(is_closed).lower()}" '
            f'd="{" ".join(d_parts)}"/>'
        )
    svg.append("</g>")

    # ---- magnified circle frame ---------------------------------------------
    svg.append(
        f'<circle class="detail-frame" id="detail-frame" cx="{_n(cx)}" cy="{YS(cy)}" r="{_n(r_sheet)}"/>'
    )

    # ---- centerlines through circle center -----------------------------------
    svg.append('<g id="detail-centerlines">')
    cl_ext = 3.0
    svg.append(
        f'<line class="centerline" data-role="centerline-h" x1="{XS(cx - r_sheet - cl_ext)}" y1="{YS(cy)}" '
        f'x2="{XS(cx + r_sheet + cl_ext)}" y2="{YS(cy)}"/>'
    )
    svg.append(
        f'<line class="centerline" data-role="centerline-v" x1="{XS(cx)}" y1="{YS(cy - r_sheet - cl_ext)}" '
        f'x2="{XS(cx)}" y2="{YS(cy + r_sheet + cl_ext)}"/>'
    )
    svg.append("</g>")

    # ---- dashed leader + label "I (2:1)" -------------------------------------
    ang = math.radians(45.0)
    lw = _text_width(label_text, 4.6)
    start_x = cx + r_sheet * math.cos(ang)
    start_y = cy + r_sheet * math.sin(ang)
    elbow_x = cx + (r_sheet + 8.0) * math.cos(ang)
    elbow_y = cy + (r_sheet + 8.0) * math.sin(ang)
    anchor = "start"
    if elbow_x + 8.0 + lw > page_w - 9.0:
        # mirror to upper-left if the right side runs off the page
        anchor = "end"
        start_x = cx - r_sheet * math.cos(ang)
        start_y = cy + r_sheet * math.sin(ang)
        elbow_x = cx - (r_sheet + 8.0) * math.cos(ang)
        elbow_y = cy + (r_sheet + 8.0) * math.sin(ang)
        shelf_x = elbow_x - 8.0
        text_x = shelf_x - 0.8
    else:
        shelf_x = elbow_x + 8.0
        text_x = shelf_x + 0.8
    svg.append('<g id="detail-leader">')
    svg.append(f'<circle class="leader-dot" cx="{XS(start_x)}" cy="{YS(start_y)}" r="0.7"/>')
    svg.append(f'<line class="leader" x1="{XS(start_x)}" y1="{YS(start_y)}" x2="{XS(elbow_x)}" y2="{YS(elbow_y)}"/>')
    svg.append(f'<line class="leader" x1="{XS(elbow_x)}" y1="{YS(elbow_y)}" x2="{XS(shelf_x)}" y2="{YS(elbow_y)}"/>')
    svg.append(
        f'<text class="detail-label" id="detail-label" data-label="{_esc(label)}" data-magnification="{_esc(ratio_lbl)}" '
        f'x="{XS(text_x)}" y="{YS(elbow_y + 1.5)}" text-anchor="{anchor}">{_esc(label_text)}</text>'
    )
    svg.append("</g>")

    # ---- true-size dimensions (value = real model mm; drawn span = value × magnification) ---
    svg.append('<g id="detail-dimensions">')
    x0s = cx + (cu0 - cu) * mag
    x1s = cx + (cu1 - cu) * mag
    y0s = cy + (cv0 - cv) * mag
    y1s = cy + (cv1 - cv) * mag
    if width_mm > 1e-6:
        dy = cy - r_sheet - 7.0
        svg.append(f'<line class="dim-line" data-dim="width" data-value-mm="{_fmt_dim(width_mm, 3)}" '
                   f'data-span-mm="{_fmt_dim(x1s - x0s, 3)}" x1="{XS(x0s)}" y1="{YS(dy)}" x2="{XS(x1s)}" y2="{YS(dy)}"/>')
        svg.append(
            f'<polygon class="dim-arrow" points="{XS(x0s)},{YS(dy)} {XS(x0s + 3.0)},{YS(dy + 0.55)} {XS(x0s + 3.0)},{YS(dy - 0.55)}"/>'
        )
        svg.append(
            f'<polygon class="dim-arrow" points="{XS(x1s)},{YS(dy)} {XS(x1s - 3.0)},{YS(dy + 0.55)} {XS(x1s - 3.0)},{YS(dy - 0.55)}"/>'
        )
        svg.append(
            f'<text class="dim-text" data-dim="width" data-value-mm="{_fmt_dim(width_mm, 3)}" '
            f'x="{XS((x0s + x1s) / 2.0)}" y="{YS(dy + 1.6)}">{_esc(_fmt_dim(width_mm))}</text>'
        )
    if height_mm > 1e-6:
        dx = cx - r_sheet - 7.0
        svg.append(f'<line class="dim-line" data-dim="height" data-value-mm="{_fmt_dim(height_mm, 3)}" '
                   f'data-span-mm="{_fmt_dim(y1s - y0s, 3)}" x1="{XS(dx)}" y1="{YS(y0s)}" x2="{XS(dx)}" y2="{YS(y1s)}"/>')
        svg.append(
            f'<polygon class="dim-arrow" points="{XS(dx)},{YS(y0s)} {XS(dx + 0.55)},{YS(y0s + 3.0)} {XS(dx - 0.55)},{YS(y0s + 3.0)}"/>'
        )
        svg.append(
            f'<polygon class="dim-arrow" points="{XS(dx)},{YS(y1s)} {XS(dx + 0.55)},{YS(y1s - 3.0)} {XS(dx - 0.55)},{YS(y1s - 3.0)}"/>'
        )
        mid_y = (y0s + y1s) / 2.0
        svg.append(
            f'<text class="dim-text" data-dim="height" data-value-mm="{_fmt_dim(height_mm, 3)}" '
            f'x="{XS(dx - 1.2)}" y="{YS(mid_y)}" transform="rotate(-90 {XS(dx - 1.2)} {YS(mid_y)})">{_esc(_fmt_dim(height_mm))}</text>'
        )
    svg.append("</g>")

    caption = (
        f"局部放大图 {label_text} · 圆心 ({_fmt_dim(cu, 2)}, {_fmt_dim(cv, 2)}) mm · 半径 {_fmt_dim(radius, 2)} mm · "
        f"标注为真实尺寸 mm（图面 = 真实值 × 放大倍数）"
    )
    svg.append(
        f'<text class="detail-caption" id="detail-caption" x="{_n(page_w / 2.0)}" y="{_n(page_h - 9.0)}">{_esc(caption)}</text>'
    )
    svg.append("</svg>")
    svg_str = "\n".join(svg) + "\n"

    return {
        "ok": True,
        "module": MODULE,
        "generator": GENERATOR,
        "schema_version": SCHEMA_VERSION,
        "svg": svg_str,
        "svg_bytes": len(svg_str.encode("utf-8")),
        "svg_sha256": svg_sha256(svg_str),
        "detail": {
            "label": label,
            "label_text": label_text,
            "magnification": float(mag),
            "scale_label": ratio_lbl,
            "center_mm": [round(cu, 4), round(cv, 4)],
            "radius_mm": round(radius, 4),
            "frame_radius_sheet_mm": round(r_sheet, 4),
            "source": source_meta,
            "clipped_path_count": visible_runs,
            "clipped_segment_count": sum(len(run) - 1 for run in clipped_runs),
            "geometry_bbox_mm": [round(x, 4) for x in geom_bbox],
            "clipped_bbox_mm": [round(cu0, 4), round(cv0, 4), round(cu1, 4), round(cv1, 4)],
            "dimensions_mm": {"width": round(width_mm, 4), "height": round(height_mm, 4)},
            "page": chosen_page,
            "page_mm": [page_w, page_h],
            "part_name": part_name_s,
            "date": date_s,
            "note": DETAIL_HATCH_NOTE,
        },
        "model": {
            "bbox_size_mm": [round(x, 4) for x in info["bbox_size_mm"]],
            "volume_mm3": round(info["volume_mm3"], 4),
            "solid_count": info["solid_count"],
        },
        "warnings": [],
    }


def write_detail_svg(path: str | Path, result: dict[str, Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(result["svg"], encoding="utf-8")
    return p


__all__ = ["MODULE", "DETAIL_SVG_STYLE", "generate_detail_view_svg", "write_detail_svg"]
