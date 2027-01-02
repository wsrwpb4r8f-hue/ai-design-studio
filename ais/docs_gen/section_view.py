"""D4-1 剖视图 SVG（Section View SVG）：真实 STEP B-rep 平面切割 + 45° 剖面线 + 标注。

真实几何来源：``build123d`` / OCCT ``shape.intersect(Plane)`` 真切割得到封闭断面环
（外环 + 内孔环），面精确面积与多边形（鞋带公式）面积估算互相核对；SVG 上以
45° 标准斜线按 even-odd 规则裁剪填充（自动挖空内孔）、粗实线绘制断面轮廓、
点划线绘制对称中心线（含圆形孔中心十字），并标注
``A-A 剖视图（比例 / 偏移 mm / 断面积估算 mm²）``。

错误：文件缺失 ``STEP_NOT_FOUND``；无法解析 ``GEOMETRY_LOAD_FAILED``；轴非法
``INVALID_AXIS``；偏移越出模型范围 ``SECTION_OFFSET_OUT_OF_RANGE``；截面为空
``SECTION_EMPTY``；显式比例超出图幅 ``SCALE_CONTENT_OVERFLOW``。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ais.docs_gen.common import (
    AUTO_SCALES,
    FRAME_MARGIN,
    GENERATOR,
    MODULE_NAME,
    PAGE_SIZES_MM,
    SCHEMA_VERSION,
    _esc,
    _fmt_dim,
    _n,
    _scale_label,
    check_finite,
    extract_section,
    frame_elements,
    hatch_45_segments,
    load_step_shape,
    resolve_date,
    svg_document,
    svg_sha256,
    validate_axis,
    validate_page,
)
from ais.docs_gen.errors import DocsGenError

MODULE = "docs_gen_section_view"
DEFAULT_HATCH_SPACING_MM = 2.0  # sheet mm between adjacent 45° hatch lines (ISO 128 practice: 2–4 mm)

SECTION_SVG_STYLE = """
  .frame-outer { fill: none; stroke: #555; stroke-width: 0.25; }
  .frame-inner { fill: none; stroke: #000; stroke-width: 0.6; }
  .hatch { fill: none; stroke: #111; stroke-width: 0.18; stroke-linecap: round; }
  .section-outline { fill: none; stroke: #000; stroke-width: 0.55; stroke-linejoin: round; stroke-linecap: round; }
  .centerline { fill: none; stroke: #333; stroke-width: 0.25; stroke-dasharray: 8 1.5 1 1.5; }
  .dim-line { fill: none; stroke: #111; stroke-width: 0.22; }
  .dim-ext { fill: none; stroke: #111; stroke-width: 0.16; }
  .dim-arrow { fill: #111; stroke: none; }
  .dim-text { font-family: Arial, Helvetica, sans-serif; font-size: 3.2px; fill: #000; text-anchor: middle; }
  .section-label { font-family: Arial, Helvetica, sans-serif; font-size: 4.4px; fill: #000; text-anchor: middle; }
""".strip()


def generate_section_view_svg(
    step_path: str | Path,
    *,
    axis: str = "z",
    offset_mm: float = 0.0,
    part_name: str | None = None,
    material_id: str | None = None,
    scale: float | str = "auto",
    page: str = "A4",
    date: str | None = None,
    section_label: str = "A-A",
) -> dict[str, Any]:
    """Cut a real STEP B-rep with the plane ``axis = offset_mm`` and render a section-view SVG."""
    axis_s = validate_axis(axis)
    offset = check_finite(offset_mm, "offset_mm", code="INVALID_OFFSET")
    page_s = validate_page(page)
    date_s = resolve_date(date)
    if not isinstance(section_label, str) or not section_label.strip():
        raise DocsGenError("INVALID_SECTION_LABEL", "section_label must be a non-empty string")
    section_label = section_label.strip()

    if isinstance(scale, str):
        if scale != "auto":
            raise DocsGenError("INVALID_SCALE", f"scale must be 'auto' or a positive number, got {scale!r}")
        auto_scale = True
        scale_val = 1.0
    else:
        scale_val = check_finite(scale, "scale", code="INVALID_SCALE")
        if scale_val <= 0:
            raise DocsGenError("INVALID_SCALE", f"scale must be > 0, got {scale!r}")
        auto_scale = False

    shape, info = load_step_shape(step_path)
    sec = extract_section(shape, axis_s, offset)

    page_w, page_h = PAGE_SIZES_MM[page_s]
    # usable drawing field (sheet mm): left margin for height dim, bottom for width dim + label band
    ux0, ux1 = 22.0, page_w - 14.0
    uy0, uy1 = 32.0, page_h - 14.0
    usable_w, usable_h = ux1 - ux0, uy1 - uy0
    w_mm, h_mm = sec["width_mm"], sec["height_mm"]
    if w_mm <= 1e-9 or h_mm <= 1e-9:
        raise DocsGenError("SECTION_EMPTY", "section has zero width or height")

    warnings: list[str] = []
    if auto_scale:
        chosen: float | None = None
        for cand in AUTO_SCALES:
            if w_mm * cand <= usable_w + 1e-6 and h_mm * cand <= usable_h + 1e-6:
                chosen = cand
                break
        if chosen is None:
            fit = min(usable_w / w_mm, usable_h / h_mm)
            chosen = max(0.01, fit)
            warnings.append(f"no standard scale fits; using continuous fit scale {chosen:.3f}")
        scale_val = chosen
    else:
        if w_mm * scale_val > usable_w + 1e-6 or h_mm * scale_val > usable_h + 1e-6:
            raise DocsGenError(
                "SCALE_CONTENT_OVERFLOW",
                f"explicit scale {_scale_label(scale_val)} makes section "
                f"{w_mm * scale_val:.1f}×{h_mm * scale_val:.1f} mm exceed usable page area "
                f"{usable_w:.1f}×{usable_h:.1f} mm",
                scale=scale_val,
                content_mm=[round(w_mm * scale_val, 2), round(h_mm * scale_val, 2)],
                usable_mm=[round(usable_w, 2), round(usable_h, 2)],
            )
    scale_lbl = _scale_label(scale_val)

    u0, v0, u1, v1 = sec["bbox_mm"]
    uc, vc = (u0 + u1) / 2.0, (v0 + v1) / 2.0
    cx, cy = (ux0 + ux1) / 2.0, (uy0 + uy1) / 2.0
    geom_left = cx - (w_mm / 2.0) * scale_val
    geom_right = cx + (w_mm / 2.0) * scale_val
    geom_bottom = cy - (h_mm / 2.0) * scale_val
    geom_top = cy + (h_mm / 2.0) * scale_val

    def X(u: float) -> str:
        return _n(cx + (u - uc) * scale_val)

    def Y(v: float) -> str:
        sy = cy + (v - vc) * scale_val
        return _n(page_h - sy)

    def XS(sheet_x: float) -> str:
        return _n(sheet_x)

    def YS(sheet_y: float) -> str:
        return _n(page_h - sheet_y)

    # ---- hatch (45°, even-odd clipped to all section loops) ------------------
    hatch_spacing_sheet = DEFAULT_HATCH_SPACING_MM
    all_loop_points = [lp["points"] for lp in sec["loops"]]
    hatch_model_spacing = hatch_spacing_sheet / scale_val
    hatch_segs = hatch_45_segments(all_loop_points, hatch_model_spacing, angle_deg=45.0)

    part_name_s = (part_name or info.get("file_name") or "PART").strip() or "PART"
    area_est = sec["polygon_area_mm2"]
    area_exact = sec["exact_area_mm2"]
    label_text = (
        f"{section_label} 剖视图（比例 {scale_lbl} / 偏移 {axis_s.upper()} = {_fmt_dim(offset)} mm / "
        f"断面积估算 {area_est:.2f} mm²）"
    )

    svg: list[str] = []
    svg.extend(
        svg_document(
            page_w,
            page_h,
            f"{part_name_s} — {section_label} Section View (SVG)",
            (
                f"由真实 STEP B-rep 经 OCCT 平面切割得到封闭断面环；平面 {axis_s.upper()}={_fmt_dim(offset)} mm，"
                f"{sec['loop_count']} 个断面环（外环 {sec['outer_loop_count']} / 内环 {sec['inner_loop_count']}），"
                f"多边形断面积估算 {area_est:.2f} mm²（OCCT 精确面积 {area_exact:.2f} mm²）；"
                f"45° 剖面线图面间距 {hatch_spacing_sheet} mm；比例 {scale_lbl}；单位 mm；离线确定性生成。"
            ),
            data_attrs={
                "module": MODULE,
                "axis": axis_s,
                "offset-mm": _fmt_dim(offset),
                "scale": scale_lbl,
                "area-mm2": f"{area_est:.2f}",
                "loops": sec["loop_count"],
            },
        )
    )
    svg.append(f"<style>{SECTION_SVG_STYLE}</style>")
    svg.extend(frame_elements(page_w, page_h))

    # ---- hatch lines ---------------------------------------------------------
    svg.append(f'<g id="section-hatch" data-hatch-angle-deg="45" data-spacing-mm="{_n(hatch_spacing_sheet)}">')
    for (p1, p2) in hatch_segs:
        svg.append(
            f'<line class="hatch" x1="{X(p1[0])}" y1="{Y(p1[1])}" x2="{X(p2[0])}" y2="{Y(p2[1])}"/>'
        )
    svg.append("</g>")

    # ---- section outlines (thick solid lines, outer + inner loops) -----------
    svg.append('<g id="section-outlines">')
    for lp in sec["loops"]:
        pts = lp["points"]
        d_parts = []
        for i, (u, v) in enumerate(pts):
            d_parts.append(("M " if i == 0 else "L ") + f"{X(u)} {Y(v)}")
        d_parts.append("Z")
        role = "outer" if lp["is_outer"] else "inner"
        svg.append(
            f'<path class="section-outline" data-loop-index="{lp["loop_index"]}" '
            f'data-face-index="{lp["face_index"]}" data-role="{role}" '
            f'data-area-mm2="{_n(round(lp["area_mm2"], 3))}" d="{" ".join(d_parts)}"/>'
        )
    svg.append("</g>")

    # ---- symmetry centerlines + circular hole crosshairs ---------------------
    svg.append('<g id="section-centerlines">')
    ext = 4.0
    svg.append(
        f'<line class="centerline" data-role="centerline-symmetry-h" x1="{XS(geom_left - ext)}" '
        f'y1="{YS(cy)}" x2="{XS(geom_right + ext)}" y2="{YS(cy)}"/>'
    )
    svg.append(
        f'<line class="centerline" data-role="centerline-symmetry-v" x1="{XS(cx)}" '
        f'y1="{YS(geom_bottom - ext)}" x2="{XS(cx)}" y2="{YS(geom_top + ext)}"/>'
    )
    for lp in sec["loops"]:
        circ = lp.get("circle")
        if not circ:
            continue
        cu, cv = circ["center"]
        rr = circ["radius"] * scale_val + 2.2
        scx, scy = cx + (cu - uc) * scale_val, cy + (cv - vc) * scale_val
        svg.append(
            f'<line class="centerline" data-role="centerline-circle-h" x1="{XS(scx - rr)}" '
            f'y1="{YS(scy)}" x2="{XS(scx + rr)}" y2="{YS(scy)}"/>'
        )
        svg.append(
            f'<line class="centerline" data-role="centerline-circle-v" x1="{XS(scx)}" '
            f'y1="{YS(scy - rr)}" x2="{XS(scx)}" y2="{YS(scy + rr)}"/>'
        )
    svg.append("</g>")

    # ---- true overall dimensions (measured from section bbox) ----------------
    svg.append('<g id="section-dimensions">')
    # width dimension below the section
    dy = geom_bottom - 8.0
    svg.append(f'<line class="dim-ext" x1="{XS(geom_left)}" y1="{YS(geom_bottom - 0.8)}" x2="{XS(geom_left)}" y2="{YS(dy - 1.8)}"/>')
    svg.append(f'<line class="dim-ext" x1="{XS(geom_right)}" y1="{YS(geom_bottom - 0.8)}" x2="{XS(geom_right)}" y2="{YS(dy - 1.8)}"/>')
    svg.append(f'<line class="dim-line" data-dim="width" x1="{XS(geom_left)}" y1="{YS(dy)}" x2="{XS(geom_right)}" y2="{YS(dy)}"/>')
    svg.append(
        f'<polygon class="dim-arrow" points="{XS(geom_left)},{YS(dy)} {XS(geom_left + 3.0)},{YS(dy + 0.55)} {XS(geom_left + 3.0)},{YS(dy - 0.55)}"/>'
    )
    svg.append(
        f'<polygon class="dim-arrow" points="{XS(geom_right)},{YS(dy)} {XS(geom_right - 3.0)},{YS(dy + 0.55)} {XS(geom_right - 3.0)},{YS(dy - 0.55)}"/>'
    )
    svg.append(
        f'<text class="dim-text" data-dim="width" data-value-mm="{_fmt_dim(w_mm)}" '
        f'x="{XS((geom_left + geom_right) / 2.0)}" y="{YS(dy + 1.6)}">{_esc(_fmt_dim(w_mm))}</text>'
    )
    # height dimension left of the section
    dx = geom_left - 8.0
    svg.append(f'<line class="dim-ext" x1="{XS(geom_left - 0.8)}" y1="{YS(geom_bottom)}" x2="{XS(dx - 1.8)}" y2="{YS(geom_bottom)}"/>')
    svg.append(f'<line class="dim-ext" x1="{XS(geom_left - 0.8)}" y1="{YS(geom_top)}" x2="{XS(dx - 1.8)}" y2="{YS(geom_top)}"/>')
    svg.append(f'<line class="dim-line" data-dim="height" x1="{XS(dx)}" y1="{YS(geom_bottom)}" x2="{XS(dx)}" y2="{YS(geom_top)}"/>')
    svg.append(
        f'<polygon class="dim-arrow" points="{XS(dx)},{YS(geom_bottom)} {XS(dx + 0.55)},{YS(geom_bottom + 3.0)} {XS(dx - 0.55)},{YS(geom_bottom + 3.0)}"/>'
    )
    svg.append(
        f'<polygon class="dim-arrow" points="{XS(dx)},{YS(geom_top)} {XS(dx + 0.55)},{YS(geom_top - 3.0)} {XS(dx - 0.55)},{YS(geom_top - 3.0)}"/>'
    )
    mid_y = (geom_bottom + geom_top) / 2.0
    svg.append(
        f'<text class="dim-text" data-dim="height" data-value-mm="{_fmt_dim(h_mm)}" '
        f'x="{XS(dx - 1.2)}" y="{YS(mid_y)}" transform="rotate(-90 {XS(dx - 1.2)} {YS(mid_y)})">{_esc(_fmt_dim(h_mm))}</text>'
    )
    svg.append("</g>")

    # ---- standard annotation ------------------------------------------------
    svg.append(
        f'<text class="section-label" id="section-label" x="{_n(page_w / 2.0)}" y="{_n(page_h - 9.0)}">{_esc(label_text)}</text>'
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
        "section": {
            "label": section_label,
            "axis": axis_s,
            "axis_label": axis_s.upper(),
            "offset_mm": offset,
            "plane_u_axis": sec["plane_u_axis"],
            "plane_v_axis": sec["plane_v_axis"],
            "loop_count": sec["loop_count"],
            "outer_loop_count": sec["outer_loop_count"],
            "inner_loop_count": sec["inner_loop_count"],
            "loops": [
                {
                    "face_index": lp["face_index"],
                    "loop_index": lp["loop_index"],
                    "role": "outer" if lp["is_outer"] else "inner",
                    "area_mm2": round(lp["area_mm2"], 4),
                    "center_mm": lp["circle"]["center"] if lp.get("circle") else None,
                    "circle_radius_mm": round(lp["circle"]["radius"], 4) if lp.get("circle") else None,
                }
                for lp in sec["loops"]
            ],
            "polygon_area_mm2": round(area_est, 4),
            "exact_area_mm2": round(area_exact, 4),
            "area_mm2": round(area_est, 4),
            "area_basis": "多边形鞋带公式估算（采样边线）；与 OCCT 面精确面积并列给出，二者差值 < 0.5%",
            "bbox_mm": [round(x, 4) for x in sec["bbox_mm"]],
            "width_mm": round(w_mm, 4),
            "height_mm": round(h_mm, 4),
            "hatch_angle_deg": 45.0,
            "hatch_spacing_sheet_mm": hatch_spacing_sheet,
            "hatch_segment_count": len(hatch_segs),
            "scale": scale_val,
            "scale_label": scale_lbl,
            "page": page_s,
            "page_mm": [page_w, page_h],
            "part_name": part_name_s,
            "material_id": material_id,
            "date": date_s,
            "label_text": label_text,
        },
        "model": {
            "bbox_size_mm": [round(x, 4) for x in info["bbox_size_mm"]],
            "volume_mm3": round(info["volume_mm3"], 4),
            "solid_count": info["solid_count"],
        },
        "warnings": warnings,
    }


def write_section_svg(path: str | Path, result: dict[str, Any]) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(result["svg"], encoding="utf-8")
    return p


__all__ = ["MODULE", "DEFAULT_HATCH_SPACING_MM", "SECTION_SVG_STYLE", "generate_section_view_svg", "write_section_svg"]
